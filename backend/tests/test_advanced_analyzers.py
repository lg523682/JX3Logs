"""Step 06 团长工具箱（机制/战报）、个人循环体检与坦克专项分析器验收单测。"""

from __future__ import annotations

import json

import pytest

from app.core.analyzers import (
    FightAnalysisBundle,
    analyze_buffs,
    analyze_deaths,
    analyze_healing,
    analyze_mechanics,
    analyze_mitigation,
    analyze_rotations,
    analyze_tank,
    build_boss_summary,
    build_text_report_summary,
    build_whole_raid_summary,
    diagnose_wipe_root_cause,
    format_penalty_summary_text,
    score_fight_participants,
)
from app.core.engine import (
    compute_outer_marginal,
    prepare_fight_arrays,
    run_counterfactual_analysis,
)
from app.core.metadata import load_patch_metadata
from app.core.parser import parse_log_source
from tests.fixtures.synthetic_jcl import (
    generate_scenario_b_25man_kill,
    generate_scenario_c_multi_pull,
)

PATCH_VERSION = "2026_s2_v130"
INSULT_BLACKLIST = ("演员", "毒瘤", "混子", "坑货", "废物", "垃圾", "菜鸡", "蠢货")


def test_mechanics_avoidable_priority_adds_interrupts_and_dispels() -> None:
    """验证可规避犯错榜、罚款模板、转火延迟、打断/漏断与驱散明细。"""
    meta = load_patch_metadata(PATCH_VERSION)
    sc_b = generate_scenario_b_25man_kill(seed=2026, metadata=meta)
    fight_b = parse_log_source(sc_b.jcl_text, metadata=meta)[0]

    mech = analyze_mechanics(
        fight_b.events,
        fight_b.players,
        meta,
        boss_id=fight_b.boss_id,
        fight_duration_ms=fight_b.duration_ms,
        skill_penalty_weights={45526: 5.0},
    )

    # 1. 可规避伤害犯错榜（易筋近战二 200022 在 38s 命中刃轮 45526）
    assert len(mech.avoidable_board) == 1
    entry = mech.avoidable_board[0]
    assert entry.player_id == 200022
    assert entry.hit_count == 1
    assert entry.total_damage == 320_000
    assert entry.penalty_points == 5.0
    assert "易筋近战二" in mech.penalty_summary_text

    # 支持匿名导出罚款/复盘模板（不泄露真实名）
    anon_text = format_penalty_summary_text(mech.avoidable_board, name_map={200022: "易筋#2"})
    assert "易筋#2" in anon_text
    assert "易筋近战二" not in anon_text

    # 2. 优先转火小怪（煞将 139363）响应延迟与近/远程宽限区分
    assert len(mech.priority_add_waves) == 1
    wave = mech.priority_add_waves[0]
    assert wave.npc_template_id == 139363
    assert wave.add_name == "煞将"
    assert len(wave.player_stats) == 8
    # 检查近战 grace=1500ms vs 远程 grace=800ms
    by_range = {s.range_type for s in wave.player_stats}
    assert by_range == {"MELEE", "RANGED"}
    for stat in wave.player_stats:
        assert stat.grace_ms == (1500 if stat.range_type == "MELEE" else 800)
        assert stat.response_delay_ms >= 600

    # 3. 打断明细（40s 利刃 45525 被主 T 200001 以 850ms 延迟打断）
    assert len(mech.interrupt_records) == 1
    assert mech.interrupt_records[0].interrupter_id == 200001
    assert mech.interrupt_records[0].reaction_delay_ms == 850
    assert mech.interrupt_summaries[0].success_count == 1

    # 4. 驱散明细（42s 刀气蚀体 45982 由离经 200003 在 43.4s 驱散，延迟 1400ms）
    assert len(mech.dispel_records) == 1
    assert mech.dispel_records[0].dispeller_id == 200003
    assert mech.dispel_records[0].response_delay_ms == 1_400
    assert mech.dispel_records[0].is_wrong_dispel is False
    assert mech.dispel_summaries[0].valid_dispel_count == 1

    # 5. 专项验证：漏断告警（CAST_START 后未打断直接 CAST_SUCCESS）
    jcl_miss = "\n".join(
        [
            '0\t0\t1760000000\t1\tFIGHT_START\t{raid_id=202601,boss_id=139365,boss_name="史朝义"}',
            '0\t0\t1760000000\t6\tNPC_ENTER\t{id=950001,template_id=139365,name="史朝义",owner_id=0}',
            (
                "0\t0\t1760000000\t2\tPLAYER_ENTER\t"
                '{id=840001,name="主坦",server="梦江南",kungfu_id=10062,max_hp=2000000}'
            ),
            (
                "160\t10000\t1760000010\t19\tCAST_START\t"
                "{source_id=950001,target_id=840001,skill_id=45525}"
            ),
            (
                "208\t13000\t1760000013\t20\tCAST_SUCCESS\t"
                "{source_id=950001,target_id=840001,skill_id=45525}"
            ),
            (
                "320\t20000\t1760000020\t1\tFIGHT_END\t"
                '{raid_id=202601,boss_id=139365,result="WIPE",boss_hp_left_pct=90,max_phase="P1"}'
            ),
        ]
    )
    fight_m = parse_log_source(jcl_miss, metadata=meta)[0]
    mech_m = analyze_mechanics(
        fight_m.events,
        fight_m.players,
        meta,
        boss_id=fight_m.boss_id,
        fight_duration_ms=fight_m.duration_ms,
    )
    assert len(mech_m.missed_interrupts) == 1
    assert mech_m.missed_interrupts[0].skill_id == 45525


def test_rotation_gcd_idle_crit_zscore_and_core_dots() -> None:
    """验证 GCD 空转率与 >1.5s 长停顿、会心欧非 Z-score 与预计 DPS 差值、核心 DOT 覆盖与早补。"""
    meta = load_patch_metadata(PATCH_VERSION)

    # 构造 40s 战斗：
    # - 玩家 A（850001，花间游，理论会心 0.36，核心 DOT 666，haste=206 -> 23帧=1437.5ms）：
    #   - 连续出手但中途在 10s -> 15s 停顿 5000ms（产生 >1500ms 长停顿）；
    #   - 30 次伤害中 24 次会心（80% vs 36%，欧皇 Z > 1.5，理论 DPS 差值为负）；
    #   - 核心 DOT 666：0s 挂载 -> 2s 提前刷新（早补 1 次）-> 20s 断档（1 次）-> 30s 补挂至 40s
    # - 玩家 B（850002，紫霞功，理论会心 0.42）：30 次伤害中仅 3 次会心（10% vs 42%，偏非 Z < -1.5）
    lines = [
        '0\t0\t1760000000\t1\tFIGHT_START\t{raid_id=202601,boss_id=139360,boss_name="突利和顺"}',
        '0\t0\t1760000000\t6\tNPC_ENTER\t{id=900001,template_id=139360,name="突利和顺",owner_id=0}',
        (
            "0\t0\t1760000000\t2\tPLAYER_ENTER\t"
            '{id=850001,name="花间测试",server="梦江南",kungfu_id=10021,max_hp=1100000}'
        ),
        (
            "0\t0\t1760000000\t2\tPLAYER_ENTER\t"
            '{id=850002,name="紫霞测试",server="梦江南",kungfu_id=10014,max_hp=1120000}'
        ),
        # 核心 DOT 666：0s 上 -> 2s 早补 -> 20s 断档 -> 30s 补上（有效覆盖 30s / 40s = 75%）
        "0\t0\t1760000000\t13\tBUFF_ADD\t{source_id=850001,target_id=900001,buff_id=666,stack=1,delete=false}",
        "32\t2000\t1760000002\t13\tBUFF_REFRESH\t{source_id=850001,target_id=900001,buff_id=666,stack=1,delete=false}",
        "320\t20000\t1760000020\t13\tBUFF_REMOVE\t{source_id=850001,target_id=900001,buff_id=666,stack=1,delete=true}",
        "480\t30000\t1760000030\t13\tBUFF_ADD\t{source_id=850001,target_id=900001,buff_id=666,stack=1,delete=false}",
    ]

    # 玩家 A 施法点：0..10s 每 1.5s 一次，跳过 [10s, 15s] 制造 5s 长停顿，再 15..39s 每 1.5s 一次
    cast_ts_a = list(range(500, 10_500, 1_500)) + list(range(15_500, 39_500, 1_500))
    for ts in cast_ts_a:
        lines.append(
            f"{(ts * 16) // 1000}\t{ts}\t{1760000000 + ts // 1000}\t19\tCAST_START\t"
            "{source_id=850001,target_id=900001,skill_id=301}"
        )

    # 30 次伤害样本校验二项分布 Z-score
    for i in range(30):
        ts = 1_000 + i * 1_200
        frame = (ts * 16) // 1000
        unix_t = 1760000000 + ts // 1000
        a_crit = "true" if i < 24 else "false"
        b_crit = "true" if i < 3 else "false"
        lines.append(
            f"{frame}\t{ts}\t{unix_t}\t21\tDAMAGE\t"
            f"{{source_id=850001,target_id=900001,skill_id=301,raw_val=100000,eff_val=100000,is_crit={a_crit}}}"
        )
        lines.append(
            f"{frame}\t{ts}\t{unix_t}\t21\tDAMAGE\t"
            f"{{source_id=850002,target_id=900001,skill_id=302,raw_val=100000,eff_val=100000,is_crit={b_crit}}}"
        )

    lines.append(
        '640\t40000\t1760000040\t1\tFIGHT_END\t{raid_id=202601,boss_id=139360,result="KILL",boss_hp_left_pct=0,max_phase="P1"}'
    )

    fight = parse_log_source("\n".join(lines) + "\n", metadata=meta)[0]
    rot = analyze_rotations(
        fight.events,
        fight.players,
        meta,
        fight_duration_ms=fight.duration_ms,
        invuln_intervals_ms=fight.invuln_intervals_ms,
    )

    rep_a = rot.reports_by_player[850001]
    assert rep_a.theoretical_gcd_frames == 23
    assert rep_a.gcd_idle_pct > 0.0
    assert any(p.idle_ms >= 3_500 for p in rep_a.long_pauses)

    # 欧皇校验：24/30 = 80% vs 36% -> Z > 1.5 且理论 DPS 差值 < 0
    assert rep_a.crit_luck.total_hits == 30
    assert rep_a.crit_luck.crit_hits == 24
    assert rep_a.crit_luck.z_score > 1.5
    assert "欧皇" in rep_a.crit_luck.luck_rating
    assert rep_a.crit_luck.expected_dps_diff < 0.0

    # 核心 DOT 666 诊断：有效覆盖 75%，掉档 1 次，早补 1 次
    dot_666 = next(d for d in rep_a.dot_diagnostics if d.buff_id == 666)
    assert dot_666.effective_uptime_pct == pytest.approx(75.0, abs=1e-6)
    assert dot_666.drop_count == 1
    assert dot_666.early_refresh_count == 1

    # 脸黑校验：3/30 = 10% vs 42% -> Z < -1.5 且理论 DPS 差值 > 0
    rep_b = rot.reports_by_player[850002]
    assert rep_b.crit_luck.z_score < -1.5
    assert "偏非" in rep_b.crit_luck.luck_rating
    assert rep_b.crit_luck.expected_dps_diff > 0.0


def test_tank_ot_tracking_taunt_chain_and_dtps_smoothness() -> None:
    """验证非换 T 窗口 OT 追踪、主副 T 衔接链及主 T DTPS 曲线、CV 与 Top 尖刺承伤。"""
    meta = load_patch_metadata(PATCH_VERSION)
    sc_b = generate_scenario_b_25man_kill(seed=2026, metadata=meta)
    fight_b = parse_log_source(sc_b.jcl_text, metadata=meta)[0]

    tank_res = analyze_tank(
        fight_b.events,
        fight_b.players,
        meta,
        boss_id=fight_b.boss_id,
        fight_duration_ms=fight_b.duration_ms,
    )

    # 主 T 自动锁定为铁牢主坦 (200001)
    assert tank_res.main_tank_id == 200001
    assert tank_res.main_tank_name == "铁牢主坦"

    # 46s & 47.5s 惊羽远程一 (200018) 连续吃 2 下 Boss 普攻 45607 -> 聚合为 1 次 OT 事件
    assert len(tank_res.ot_events) == 1
    ot = tank_res.ot_events[0]
    assert ot.victim_id == 200018
    assert ot.hit_count == 2
    assert ot.duration_ms == 1_500
    assert ot.damage_taken == 520_000
    assert ot.expected_tank_id == 200001

    # 主 T 承伤平滑度曲线、P95/P99、CV 与 Top 尖刺
    mt_smooth = tank_res.tank_smoothness[0]
    assert mt_smooth.tank_id == 200001
    assert mt_smooth.total_damage_taken > 0
    assert mt_smooth.mean_dtps > 0.0
    assert mt_smooth.spike_index_cv > 0.0
    assert mt_smooth.p99_dtps >= mt_smooth.p95_dtps >= mt_smooth.mean_dtps
    assert len(mt_smooth.dtps_per_second) == 180
    assert len(mt_smooth.top_spikes) == 5

    # 若将 [45s, 50s] 配置为合法换 T 窗口，则不误报 OT
    tank_res_swap = analyze_tank(
        fight_b.events,
        fight_b.players,
        meta,
        boss_id=fight_b.boss_id,
        fight_duration_ms=fight_b.duration_ms,
        tank_swap_windows_ms=((45_000, 50_000),),
    )
    assert len(tank_res_swap.ot_events) == 0


def test_summary_text_report_real_and_strict_anonymous_mode() -> None:
    """验证一键文字战报汇总器（实名模式完整性 + 匿名模式绝对零真实名泄露 + 中性文案）。"""
    meta = load_patch_metadata(PATCH_VERSION)
    sc_b = generate_scenario_b_25man_kill(seed=2026, metadata=meta)
    fight_b = parse_log_source(sc_b.jcl_text, metadata=meta)[0]

    prep = prepare_fight_arrays(fight_b, metadata=meta)
    cf = run_counterfactual_analysis(prep)
    om = compute_outer_marginal(prep, cf)
    deaths = analyze_deaths(
        fight_b.events,
        fight_b.players,
        meta,
        boss_id=fight_b.boss_id,
        fight_duration_ms=fight_b.duration_ms,
    )
    healing = analyze_healing(
        fight_b.events,
        fight_b.players,
        meta,
        boss_id=fight_b.boss_id,
        fight_duration_ms=fight_b.duration_ms,
    )
    mitigation = analyze_mitigation(
        fight_b.events,
        fight_b.players,
        meta,
        boss_id=fight_b.boss_id,
        fight_duration_ms=fight_b.duration_ms,
    )
    mechanics = analyze_mechanics(
        fight_b.events,
        fight_b.players,
        meta,
        boss_id=fight_b.boss_id,
        fight_duration_ms=fight_b.duration_ms,
    )

    # 1. 实名战报检查
    real_report = build_text_report_summary(
        fight_b,
        cf,
        om,
        death_result=deaths,
        healing_result=healing,
        mitigation_result=mitigation,
        mechanics_result=mechanics,
    )
    assert real_report.is_anonymous is False
    assert "史朝义" in real_report.headline
    assert len(real_report.top_rdps_lines) == 3
    assert "首死" in real_report.first_death_summary
    for banned in INSULT_BLACKLIST:
        assert banned not in real_report.full_text

    # 2. 真·匿名脱敏战报：绝对不包含 25 名玩家中任何一人的真实姓名子串
    anon_map = {p.player_id: f"匿名队员#{idx}" for idx, p in enumerate(fight_b.players, start=1)}
    anon_report = build_text_report_summary(
        fight_b,
        cf,
        om,
        death_result=deaths,
        healing_result=healing,
        mitigation_result=mitigation,
        mechanics_result=mechanics,
        anon_name_map=anon_map,
    )
    assert anon_report.is_anonymous is True
    assert "匿名脱敏模式" in anon_report.full_text
    assert "匿名队员#" in anon_report.full_text
    for player in fight_b.players:
        assert player.name not in anon_report.full_text, f"匿名战报泄露了真实角色名: {player.name}"


def test_raid_report_wipe_root_cause_weighted_dps_and_reset_wipe_mistakes() -> None:
    """验证灭团/拉脱归因、分 Boss 汇总、整本总体战报、时长加权均值防拉偏及匿名零泄露。"""
    meta = load_patch_metadata(PATCH_VERSION)
    sc_c = generate_scenario_c_multi_pull(seed=2026, metadata=meta)
    fights_c = parse_log_source(sc_c.jcl_text, metadata=meta)
    assert len(fights_c) == 4  # 老1拉脱 + 老1灭团 + 老1击杀 + 老2灭团

    bundles: list[FightAnalysisBundle] = []
    for f in fights_c:
        prep = prepare_fight_arrays(f, metadata=meta)
        cf = run_counterfactual_analysis(prep)
        om = compute_outer_marginal(prep, cf)
        deaths = analyze_deaths(
            f.events, f.players, meta, boss_id=f.boss_id, fight_duration_ms=f.duration_ms
        )
        healing = analyze_healing(
            f.events, f.players, meta, boss_id=f.boss_id, fight_duration_ms=f.duration_ms
        )
        mit = analyze_mitigation(
            f.events, f.players, meta, boss_id=f.boss_id, fight_duration_ms=f.duration_ms
        )
        buffs = analyze_buffs(
            f.events,
            f.players,
            meta,
            fight_duration_ms=f.duration_ms,
            invuln_intervals_ms=f.invuln_intervals_ms,
        )
        mech = analyze_mechanics(
            f.events, f.players, meta, boss_id=f.boss_id, fight_duration_ms=f.duration_ms
        )
        rot = analyze_rotations(
            f.events,
            f.players,
            meta,
            fight_duration_ms=f.duration_ms,
            invuln_intervals_ms=f.invuln_intervals_ms,
        )
        tank = analyze_tank(
            f.events, f.players, meta, boss_id=f.boss_id, fight_duration_ms=f.duration_ms
        )
        scores = score_fight_participants(
            f,
            cf,
            om,
            death_result=deaths,
            healing_result=healing,
            mitigation_result=mit,
            buff_result=buffs,
            mechanics_result=mech,
            rotation_result=rot,
            tank_result=tank,
            metadata=meta,
        )
        cause = diagnose_wipe_root_cause(f, death_result=deaths, mechanics_result=mech)
        bundles.append(
            FightAnalysisBundle(
                fight=f,
                cf_result=cf,
                om_result=om,
                death_result=deaths,
                healing_result=healing,
                mitigation_result=mit,
                buff_result=buffs,
                mechanics_result=mech,
                tank_result=tank,
                scoring_result=scores,
                wipe_root_cause=cause,
            )
        )

    # 1. 灭团/拉脱归因准确性验证
    assert bundles[0].wipe_root_cause is not None
    assert bundles[0].wipe_root_cause.category == "EARLY_PULL_RESET"
    assert bundles[0].wipe_root_cause.first_puller_name != ""
    assert bundles[1].wipe_root_cause is not None
    assert bundles[1].wipe_root_cause.category in {
        "DEATH_CASCADE",
        "MECHANIC_FAILURE",
        "ENRAGE_DPS_SHORTFALL",
    }
    assert bundles[2].wipe_root_cause is None  # 击杀波次无灭团归因
    assert bundles[3].wipe_root_cause is not None

    # 2. 分 Boss 汇总（老 1 含 1 击杀 + 1 灭团 + 1 误开拉脱）
    boss1_bundles = [b for b in bundles if b.fight.boss_index == 1]
    boss1_all = build_boss_summary(
        boss1_bundles,
        include_wipes=True,
        include_reset_wipes=True,
    )
    assert boss1_all.is_killed is True
    assert boss1_all.kill_count == 1
    assert boss1_all.wipe_count == 1
    assert boss1_all.reset_wipe_count == 1
    assert boss1_all.total_pulls == 3
    assert len(boss1_all.pulls) == 3

    # 拉脱先手触发者在含拉脱口径下必须记录 early_pull_reset_count == 1
    puller_name = bundles[0].fight.first_puller_name
    mistake_by_name_all = {m.player_name: m for m in boss1_all.mistake_board}
    assert mistake_by_name_all[puller_name].early_pull_reset_count == 1

    # 切换仅看击杀口径时，误开拉脱次数归零
    boss1_kill_only = build_boss_summary(
        boss1_bundles,
        include_wipes=False,
        include_reset_wipes=False,
    )
    mistake_by_name_kill = {m.player_name: m for m in boss1_kill_only.mistake_board}
    assert mistake_by_name_kill[puller_name].early_pull_reset_count == 0

    # 3. 严格验证跨波次 rDPS 为有效战斗时长加权平均（不被短时拉脱拉偏）
    sample_player = boss1_bundles[2].fight.players[0]
    expected_num = 0.0
    expected_den = 0.0
    for b in boss1_bundles:
        w = max(1_000, b.fight.active_duration_ms or b.fight.duration_ms)
        om_m = next(m for m in b.om_result.player_metrics if m.player_id == sample_player.player_id)
        expected_num += om_m.rdps * w
        expected_den += w
    contrib_by_name = {c.player_name: c for c in boss1_all.contributor_board}
    assert contrib_by_name[sample_player.name].weighted_rdps == pytest.approx(
        expected_num / expected_den, abs=0.05
    )

    # 4. 整本总体战斗报告（含实名与匿名零泄露检验）
    whole_real = build_whole_raid_summary(bundles, metadata=meta)
    assert whole_real.bosses_killed == 1
    assert whole_real.total_bosses == 5
    assert whole_real.total_pulls == 4
    assert whole_real.kill_pulls == 1
    assert whole_real.wipe_pulls == 2
    assert whole_real.reset_wipe_pulls == 1
    assert len(whole_real.boss_cards) == 2
    assert whole_real.overall_star is not None
    for banned in INSULT_BLACKLIST:
        assert banned not in whole_real.full_text_report

    all_real_players = {p.player_id: p.name for f in fights_c for p in f.players}
    anon_map = {pid: f"侠士#{idx}" for idx, pid in enumerate(sorted(all_real_players), start=1)}
    whole_anon = build_whole_raid_summary(bundles, metadata=meta, anon_name_map=anon_map)
    assert whole_anon.is_anonymous is True
    serialized_anon = json.dumps(whole_anon.to_dict(), ensure_ascii=False)
    for real_name in all_real_players.values():
        assert real_name not in serialized_anon
        assert real_name not in whole_anon.full_text_report
