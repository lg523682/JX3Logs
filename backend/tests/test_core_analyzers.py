"""Step 05 四大核心复盘分析器（死亡/治疗/减伤/增益 + 缺血量积分）门禁单测。"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from app.core.analyzers import (
    analyze_buffs,
    analyze_deaths,
    analyze_healing,
    analyze_mitigation,
    reconstruct_hp_timeline,
)
from app.core.metadata import load_patch_metadata
from app.core.parser import parse_log_source
from tests.fixtures.synthetic_jcl import generate_scenario_b_25man_kill

PATCH_VERSION = "2026_s2_v130"
FORBIDDEN_CORE_IMPORTS = frozenset({"fastapi", "sqlalchemy", "redis", "httpx", "starlette", "arq"})
INSULT_BLACKLIST = ("演员", "毒瘤", "混子", "坑货", "废物", "垃圾", "菜鸡", "蠢货")


def test_hp_deficit_reconstruction_precision_and_heal_absorb_shield() -> None:
    """验证缺血量积分：满血溢出锚点、欠疗盾不误判满血、死亡帧零误差反向校准。"""
    meta = load_patch_metadata(PATCH_VERSION)
    # 玩家理论 max_hp=1_000_000，测试：
    # 1) 1s 溢出治疗（满血锚点 deficit=0）
    # 2) 2s 承伤 400k -> 剩余 600k
    # 3) 3s 治疗 200k（欠疗盾吸 120k + 有效 80k，eff+absorb_heal == raw，不误判满血！）
    #    此时真实剩余应为 680k
    # 4) 4s 承伤 480k -> 剩余 200k
    # 5) 5s 致死一击 raw=500k, eff=200k, overkill=300k -> 反向校准全段零误差
    jcl = "\n".join(
        [
            '0\t0\t1760000000\t1\tFIGHT_START\t{raid_id=202601,boss_id=139365,boss_name="史朝义"}',
            '0\t0\t1760000000\t6\tNPC_ENTER\t{id=950001,template_id=139365,name="史朝义",owner_id=0}',
            (
                "0\t0\t1760000000\t2\tPLAYER_ENTER\t"
                '{id=800001,name="血量受试者",server="梦江南",kungfu_id=10014,max_hp=1000000}'
            ),
            (
                "0\t0\t1760000000\t2\tPLAYER_ENTER\t"
                '{id=800002,name="奶妈测试",server="梦江南",kungfu_id=10626,max_hp=1100000}'
            ),
            # 1s 溢出治疗：满血锚点
            (
                "16\t1000\t1760000001\t21\tHEAL\t"
                "{source_id=800002,target_id=800001,skill_id=501,raw_val=100000,eff_val=20000}"
            ),
            # 2s 承伤 400k
            (
                "32\t2000\t1760000002\t21\tDAMAGE\t"
                "{source_id=950001,target_id=800001,skill_id=45516,raw_val=400000,eff_val=400000}"
            ),
            # 3s 欠疗盾吸收治疗（eff 80k + absorb_heal 120k == raw 200k -> 非满血溢出！）
            (
                "48\t3000\t1760000003\t21\tHEAL\t"
                "{source_id=800002,target_id=800001,skill_id=502,"
                "raw_val=200000,eff_val=80000,absorb_heal_val=120000}"
            ),
            # 4s 承伤 480k
            (
                "64\t4000\t1760000004\t21\tDAMAGE\t"
                "{source_id=950001,target_id=800001,skill_id=45539,raw_val=480000,eff_val=480000}"
            ),
            # 5s 致死一击
            (
                "80\t5000\t1760000005\t21\tDAMAGE\t"
                "{source_id=950001,target_id=800001,skill_id=45979,raw_val=500000,eff_val=200000}"
            ),
            (
                "80\t5000\t1760000005\t28\tDEATH\t"
                "{target_id=800001,killer_id=950001,killing_skill_id=45979,"
                "raw_val=500000,eff_val=200000,overkill=300000}"
            ),
            (
                "160\t10000\t1760000010\t1\tFIGHT_END\t"
                '{raid_id=202601,boss_id=139365,result="WIPE",boss_hp_left_pct=90,max_phase="P1"}'
            ),
        ]
    )

    fight = parse_log_source(jcl, metadata=meta)[0]
    hp_res = reconstruct_hp_timeline(fight.events, fight.players)

    timeline = hp_res.player_timelines[800001]
    assert hp_res.calibrated_max_hp[800001] == 1_000_000
    assert [(pt.ts_ms, pt.hp_after, pt.hp_deficit_after) for pt in timeline] == [
        (1000, 1_000_000, 0),  # 溢出满血锚点
        (2000, 600_000, 400_000),  # 承伤 400k
        (3000, 680_000, 320_000),  # 欠疗盾下有效 80k，未误重置为满血！
        (4000, 200_000, 800_000),  # 承伤 480k
        (5000, 0, 1_000_000),  # 致死伤害帧
        (5000, 0, 1_000_000),  # DEATH 事件帧
    ]
    assert hp_res.events_with_deficit["hp_deficit"].max() == 1_000_000


def test_death_recap_all_diagnosis_tags_and_battle_rez() -> None:
    """验证死亡回放、首死标记、战复追踪及全部 5 类客观中性死因标签准确命中。"""
    meta = load_patch_metadata(PATCH_VERSION)

    # 1. 场景 B 死亡与凤凰蛊战复追踪
    sc_b = generate_scenario_b_25man_kill(seed=2026, metadata=meta)
    fight_b = parse_log_source(sc_b.jcl_text, metadata=meta)[0]
    death_b = analyze_deaths(
        fight_b.events,
        fight_b.players,
        meta,
        boss_id=fight_b.boss_id,
        fight_duration_ms=fight_b.duration_ms,
    )
    assert death_b.total_deaths == 1
    first_death = death_b.deaths[0]
    assert first_death.death_order == 1
    assert first_death.is_first_death is True
    assert first_death.player_id == 200021
    assert first_death.overkill == 300_000
    assert "未开可用减伤" in first_death.diagnosis_tags
    assert "治疗断档" in first_death.diagnosis_tags
    assert first_death.battle_rez is not None
    assert first_death.battle_rez.rez_time_ms == 81_000
    assert first_death.battle_rez.survived_after_rez_ms == 99_000
    assert len(first_death.recap_events) >= 4

    # 2. 专项验证：机制秒杀 (999,999,999)、可规避伤害致死、驱散超时
    jcl_tags = "\n".join(
        [
            '0\t0\t1760000000\t1\tFIGHT_START\t{raid_id=202601,boss_id=139365,boss_name="史朝义"}',
            '0\t0\t1760000000\t6\tNPC_ENTER\t{id=950001,template_id=139365,name="史朝义",owner_id=0}',
            (
                "0\t0\t1760000000\t2\tPLAYER_ENTER\t"
                '{id=810001,name="玩家一",server="梦江南",kungfu_id=10014,max_hp=1100000}'
            ),
            (
                "0\t0\t1760000000\t2\tPLAYER_ENTER\t"
                '{id=810002,name="玩家二",server="梦江南",kungfu_id=10021,max_hp=1100000}'
            ),
            # 玩家一：10s 命中机制秒杀 999,999,999
            (
                "160\t10000\t1760000010\t28\tDEATH\t"
                "{target_id=810001,killer_id=950001,killing_skill_id=45706,"
                "raw_val=999999999,eff_val=1100000,overkill=998899999}"
            ),
            # 玩家二：12s 挂上需驱散 Debuff 刀气蚀体 (45982)，18s 踩可规避技能刃轮 (45526) 致死
            (
                "192\t12000\t1760000012\t13\tBUFF_ADD\t"
                "{source_id=950001,target_id=810002,buff_id=45982,stack=1,delete=false}"
            ),
            (
                "288\t18000\t1760000018\t21\tDAMAGE\t"
                "{source_id=950001,target_id=810002,skill_id=45526,"
                "raw_val=600000,eff_val=600000,is_avoidable=true}"
            ),
            (
                "288\t18000\t1760000018\t28\tDEATH\t"
                "{target_id=810002,killer_id=950001,killing_skill_id=45526,"
                "raw_val=600000,eff_val=500000,overkill=100000}"
            ),
            (
                "320\t20000\t1760000020\t1\tFIGHT_END\t"
                '{raid_id=202601,boss_id=139365,result="WIPE",boss_hp_left_pct=80,max_phase="P1"}'
            ),
        ]
    )
    fight_t = parse_log_source(jcl_tags, metadata=meta)[0]
    death_t = analyze_deaths(
        fight_t.events,
        fight_t.players,
        meta,
        boss_id=fight_t.boss_id,
        fight_duration_ms=fight_t.duration_ms,
    )
    assert death_t.total_deaths == 2
    assert "机制秒杀" in death_t.deaths[0].diagnosis_tags
    assert "可规避伤害致死" in death_t.deaths[1].diagnosis_tags
    assert "驱散超时" in death_t.deaths[1].diagnosis_tags

    # 合规红线：所有诊断标签均无任何侮辱性词汇
    for rec in (*death_b.deaths, *death_t.deaths):
        for tag in rec.diagnosis_tags:
            for banned in INSULT_BLACKLIST:
                assert banned not in tag


def test_healing_overheal_shield_absorb_heal_absorb_and_lifesaving() -> None:
    """验证治疗分析器的溢出拆解、护盾化解伤害、欠疗盾化解治疗与反事实救命治疗计数。"""
    meta = load_patch_metadata(PATCH_VERSION)
    sc_b = generate_scenario_b_25man_kill(seed=2026, metadata=meta)
    fight_b = parse_log_source(sc_b.jcl_text, metadata=meta)[0]

    heal_res = analyze_healing(
        fight_b.events,
        fight_b.players,
        meta,
        boss_id=fight_b.boss_id,
        fight_duration_ms=fight_b.duration_ms,
    )

    by_id = {h.player_id: h for h in heal_res.healers}
    # 灵素治疗（200006）：龙葵护盾吸收 250_000 伤害 + 欠疗盾化解治疗 120_000
    ls = by_id[200006]
    assert ls.shield_absorb_dmg == 250_000
    assert ls.heal_absorbed_by_shield == 120_000
    assert ls.combined_ehps > ls.ehps
    assert heal_res.total_shield_absorb_dmg == 250_000
    assert heal_res.total_heal_absorbed_by_shield == 120_000

    # 离经治疗（200003）：96.8s 对低血量惊羽（200018）有效大加 420k，扛过 98s 的 450k 伤害
    wh = by_id[200003]
    assert wh.low_hp_heal_count >= 1
    assert wh.low_hp_heal_amount >= 420_000
    assert wh.lifesaving_heal_count >= 1
    assert wh.lifesaving_heal_amount >= 420_000
    assert wh.tank_eff_heal > 0
    assert wh.overheal > 0
    assert len(wh.by_skill) > 0
    assert len(wh.by_target) > 0
    assert len(heal_res.high_pressure_windows_ms) >= 1


def test_mitigation_penetrate_zero_overlap_conflict_lifesaving_and_wasted() -> None:
    """验证穿透免伤归零、普通减伤取 max 反推、反事实保命减伤、空交与减伤顶掉重叠浪费。"""
    meta = load_patch_metadata(PATCH_VERSION)

    # 1. 场景 B 验证笑傲光阴 (40%) 与春泥护花 (45%) 重叠顶掉冲突、保命减伤与穿透排除
    sc_b = generate_scenario_b_25man_kill(seed=2026, metadata=meta)
    fight_b = parse_log_source(sc_b.jcl_text, metadata=meta)[0]
    mit_b = analyze_mitigation(
        fight_b.events,
        fight_b.players,
        meta,
        boss_id=fight_b.boss_id,
        fight_duration_ms=fight_b.duration_ms,
    )

    # 减伤顶掉冲突：笑傲光阴 [110s, 118s] 与春泥护花 [111s, 116s] 重叠 5000ms
    assert len(mit_b.overlap_conflicts) >= 1
    conflict = mit_b.overlap_conflicts[0]
    assert conflict.target_id == 200023
    assert conflict.overlap_start_ms == 111_000
    assert conflict.overlap_end_ms == 116_000
    assert conflict.overlap_duration_ms == 5_000
    assert conflict.dominant_buff_id == 122  # 春泥 45% 主导
    assert conflict.overridden_buff_id == 9544  # 笑傲 40% 被顶掉

    # 春泥主导反推免伤量 = 780_000 * (0.45 / 0.55) = 638_181.82
    # 受击前满血 1_150_000 -> 承伤后剩余 370_000 > 0，而 370_000 - 638_181.82 <= 0 -> 保命减伤！
    by_prov = {s.player_id: s for s in mit_b.provider_summaries}
    assert by_prov[200003].raid_mitigated_dmg == pytest.approx(780_000 * 0.45 / 0.55, rel=1e-4)
    assert by_prov[200003].lifesaving_mitigation_count >= 1
    # 笑傲光阴在 112s 被春泥顶掉且区间内未单独吸收其他伤害 -> 标记空交/被顶浪费
    assert by_prov[200011].overlap_wasted_ms == 5_000
    assert by_prov[200011].wasted_cast_count >= 1
    # 场景 B 中 72s/74s 等高压 AOE 存在无减伤空窗告警
    assert len(mit_b.uncovered_high_pressure_windows) >= 1

    # 2. 专项验证：穿透伤害（IS_PENETRATE）下普通减伤免伤严格归零且标记空交
    jcl_pen = "\n".join(
        [
            '0\t0\t1760000000\t1\tFIGHT_START\t{raid_id=202601,boss_id=139365,boss_name="史朝义"}',
            '0\t0\t1760000000\t6\tNPC_ENTER\t{id=950001,template_id=139365,name="史朝义",owner_id=0}',
            (
                "0\t0\t1760000000\t2\tPLAYER_ENTER\t"
                '{id=820001,name="坦克测试",server="梦江南",kungfu_id=10062,max_hp=2000000}'
            ),
            # 开启守如山 (367, 80% 普通减伤)，但期间只吃到穿透伤害 幽煞陨裂 (45708)
            (
                "16\t1000\t1760000001\t13\tBUFF_ADD\t"
                "{source_id=820001,target_id=820001,buff_id=367,stack=1,delete=false}"
            ),
            (
                "32\t2000\t1760000002\t21\tDAMAGE\t"
                "{source_id=950001,target_id=820001,skill_id=45708,"
                "raw_val=300000,eff_val=300000,is_penetrate=true}"
            ),
            (
                "80\t5000\t1760000005\t13\tBUFF_REMOVE\t"
                "{source_id=820001,target_id=820001,buff_id=367,stack=1,delete=true}"
            ),
            (
                "160\t10000\t1760000010\t1\tFIGHT_END\t"
                '{raid_id=202601,boss_id=139365,result="KILL",boss_hp_left_pct=0,max_phase="P1"}'
            ),
        ]
    )
    fight_p = parse_log_source(jcl_pen, metadata=meta)[0]
    mit_p = analyze_mitigation(
        fight_p.events,
        fight_p.players,
        meta,
        boss_id=fight_p.boss_id,
        fight_duration_ms=fight_p.duration_ms,
    )
    assert mit_p.total_mitigated_dmg == 0.0
    assert len(mit_p.intervals) == 1
    assert mit_p.intervals[0].mitigated_dmg == 0.0
    assert mit_p.intervals[0].penetrate_hits_during == 1
    assert mit_p.intervals[0].is_wasted is True


def test_buffs_effective_uptime_burst_alignment_and_consumable_no_false_positive() -> None:
    """验证剔除无敌/阵亡后的有效覆盖率、爆发对齐度评分与增量日志常驻小药防误判铁律。"""
    meta = load_patch_metadata(PATCH_VERSION)
    consumable_id = 99001

    # 100s 战斗，Boss 无敌期 [40s, 60s]（20s） -> Boss 有效时长 80s：
    # - 玩家 A (830001, 紫霞功, 全程存活，未触发小药事件)：
    #   - 吃秋肃 [0s, 60s] -> 扣除 [40s, 60s] 无敌后有效覆盖 40s / 80s = 50%
    #   - 团队大爆发 号令三军·三鼓 (10175) 窗口 [10s, 30s]
    #   - 个人大爆发 紫气东来 (2757) 窗口 [15s, 35s] -> 重合 15s / 20s = 75.0 分！
    # - 玩家 B (830002, 花间游, 50s 阵亡直至结束，未卸除小药)
    # - 玩家 C (830003, 冰心诀, 70s 续药触发小药 BUFF_ADD)
    jcl_buff = "\n".join(
        [
            '0\t0\t1760000000\t1\tFIGHT_START\t{raid_id=202601,boss_id=139360,boss_name="突利和顺"}',
            '0\t0\t1760000000\t6\tNPC_ENTER\t{id=900001,template_id=139360,name="突利和顺",owner_id=0}',
            (
                "0\t0\t1760000000\t2\tPLAYER_ENTER\t"
                '{id=830001,name="全程存活甲",server="梦江南",kungfu_id=10014,max_hp=1120000}'
            ),
            (
                "0\t0\t1760000000\t2\tPLAYER_ENTER\t"
                '{id=830002,name="中途阵亡乙",server="梦江南",kungfu_id=10021,max_hp=1100000}'
            ),
            (
                "0\t0\t1760000000\t2\tPLAYER_ENTER\t"
                '{id=830003,name="中途续药丙",server="梦江南",kungfu_id=10081,max_hp=1110000}'
            ),
            # Boss 无敌期 [40s, 60s]（invuln_buff_id=90001）
            (
                "640\t40000\t1760000040\t13\tBUFF_ADD\t"
                "{source_id=900001,target_id=900001,buff_id=90001,stack=1,delete=false}"
            ),
            (
                "960\t60000\t1760000060\t13\tBUFF_REMOVE\t"
                "{source_id=900001,target_id=900001,buff_id=90001,stack=1,delete=true}"
            ),
            # 目标易伤秋肃 [0s, 60s]
            (
                "0\t0\t1760000000\t13\tBUFF_ADD\t"
                "{source_id=830002,target_id=900001,buff_id=29294,stack=1,delete=false}"
            ),
            (
                "960\t60000\t1760000060\t13\tBUFF_REMOVE\t"
                "{source_id=830002,target_id=900001,buff_id=29294,stack=1,delete=true}"
            ),
            # 团队大增益号令三军·三鼓 [10s, 30s]
            (
                "160\t10000\t1760000010\t13\tBUFF_ADD\t"
                "{source_id=830002,target_id=830001,buff_id=10175,stack=1,delete=false}"
            ),
            (
                "480\t30000\t1760000030\t13\tBUFF_REMOVE\t"
                "{source_id=830002,target_id=830001,buff_id=10175,stack=1,delete=true}"
            ),
            # 紫霞功个人爆发 2757 [15s, 35s] -> 重合 15s / 20s = 75.0%
            (
                "240\t15000\t1760000015\t13\tBUFF_ADD\t"
                "{source_id=830001,target_id=830001,buff_id=2757,stack=1,delete=false}"
            ),
            (
                "560\t35000\t1760000035\t13\tBUFF_REMOVE\t"
                "{source_id=830001,target_id=830001,buff_id=2757,stack=1,delete=true}"
            ),
            # 玩家 B 50s 阵亡（落入无敌期内，有效存活分母为 [0s, 40s] = 40s）
            (
                "800\t50000\t1760000050\t28\tDEATH\t"
                "{target_id=830002,killer_id=900001,killing_skill_id=46429,"
                "raw_val=500000,eff_val=200000,overkill=300000}"
            ),
            # 玩家 C 70s 续药
            (
                f"1120\t70000\t1760000070\t13\tBUFF_ADD\t"
                f"{{source_id=830003,target_id=830003,buff_id={consumable_id},stack=1,delete=false}}"
            ),
            (
                "1600\t100000\t1760000100\t1\tFIGHT_END\t"
                '{raid_id=202601,boss_id=139360,result="KILL",boss_hp_left_pct=0,max_phase="P2"}'
            ),
        ]
    )

    fight = parse_log_source(jcl_buff, metadata=meta)[0]

    # 1. 纯增量模式（has_initial_buff_snapshot=False）防误判检查
    res_inc = analyze_buffs(
        fight.events,
        fight.players,
        meta,
        fight_duration_ms=fight.duration_ms,
        invuln_intervals_ms=fight.invuln_intervals_ms,
        has_initial_buff_snapshot=False,
        consumable_buff_ids=frozenset({consumable_id}),
    )

    assert res_inc.boss_active_duration_ms == 80_000
    assert res_inc.consumable_audit_mode == "OBSERVED_OR_DEATH_ONLY"

    # 秋肃 [0s, 60s] 扣除 [40s, 60s] 无敌后有效覆盖 40s / 80s = 50.0%
    qiusu_cell = next(c for c in res_inc.target_debuff_uptimes if c.buff_id == 29294)
    assert qiusu_cell.effective_uptime_ms == 40_000
    assert qiusu_cell.effective_uptime_pct == pytest.approx(50.0, abs=1e-6)

    # 爆发对齐度：15s / 20s = 75.0 分
    align_a = next(e for e in res_inc.burst_alignments if e.player_id == 830001)
    assert align_a.has_burst_data is True
    assert align_a.aligned_burst_ms == 15_000
    assert align_a.personal_burst_ms == 20_000
    assert align_a.alignment_score == pytest.approx(75.0, abs=1e-6)

    # 常驻小药防误判核心断言：
    prep_by_id = {p.player_id: p for p in res_inc.prep_audits}
    assert prep_by_id[830001].consumable_status == "UNOBSERVED_ALIVE"  # 严禁误报 MISSING！
    assert prep_by_id[830002].consumable_status == "MISSING_ON_DEATH_CHECK"  # 阵亡未卸除小药
    assert prep_by_id[830003].consumable_status == "CONFIRMED_PRESENT"  # 续药已证实

    # 2. 含初始快照模式（has_initial_buff_snapshot=True）才对未检测到者标记 MISSING_AT_PULL
    res_full = analyze_buffs(
        fight.events,
        fight.players,
        meta,
        fight_duration_ms=fight.duration_ms,
        invuln_intervals_ms=fight.invuln_intervals_ms,
        has_initial_buff_snapshot=True,
        consumable_buff_ids=frozenset({consumable_id}),
    )
    prep_full = {p.player_id: p for p in res_full.prep_audits}
    assert res_full.consumable_audit_mode == "FULL_INITIAL_SNAPSHOT"
    assert prep_full[830001].consumable_status == "MISSING_AT_PULL"
    assert prep_full[830003].consumable_status == "CONFIRMED_PRESENT"


def test_analyzers_package_has_zero_web_or_db_dependencies() -> None:
    """核心计算层纯洁性门禁：backend/app/core/analyzers/ 严禁导入 Web/ORM 框架。"""
    analyzers_dir = Path(__file__).resolve().parents[1] / "app" / "core" / "analyzers"
    py_files = sorted(analyzers_dir.rglob("*.py"))
    assert len(py_files) >= 6

    for py_path in py_files:
        tree = ast.parse(py_path.read_text(encoding="utf-8"))
        imported_roots: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_roots.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_roots.add(node.module.split(".")[0])
        leaked = imported_roots & FORBIDDEN_CORE_IMPORTS
        assert not leaked, f"{py_path.name} 违规导入 Web/DB 依赖: {leaked}"
