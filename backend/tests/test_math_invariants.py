"""CI 强制数学门禁测试（5 大反事实重演数学定律，误差严格 < 1e-6）。

严格对齐 docs/01_产品与技术架构开发总纲.md 第 2 章与第 7.1 节：
1. test_rdps_conservation：sum(rDPS) == sum(nDPS)
2. test_two_player_superadditivity：2 人团 imDPS_P + imDPS_B > F(T) 且 rDPS_P == pDPS_P
3. test_pure_dps_equivalence：无增益纯 DPS 满足 imDPS == omDPS == nDPS 且 rDPS == pDPS
4. test_redundant_buff_cancellation：2 人 100% 重叠不可叠加易伤时，移除单人增益边际损失为 0
5. test_swap_gain_identity：暴力重演 (T \\ {A}) U {V} 所得差值严格等于 imDPS_V(T') - omDPS_A
"""

from __future__ import annotations

import ast
import time
from pathlib import Path

import numpy as np

from app.core.engine import (
    brute_force_replay_swap_dps,
    compute_multiplier_from_agg,
    compute_outer_marginal,
    prepare_fight_arrays,
    run_counterfactual_analysis,
    simulate_roster_swap,
)
from app.core.engine.multipliers import (
    EFF_ATTACK_PCT,
    EFF_TARGET_DMG_TAKEN_PCT,
    SNAPSHOT_ON_CAST,
    STACK_RULE_MAX_ONLY,
    evaluate_active_instances_multiplier,
)
from app.core.metadata import load_patch_metadata
from app.core.parser import parse_log_source
from tests.fixtures.synthetic_jcl import (
    generate_scenario_a_minimal_duo,
    generate_scenario_b_25man_kill,
)

PATCH_VERSION = "2026_s2_v130"
FORBIDDEN_CORE_IMPORTS = frozenset({"fastapi", "sqlalchemy", "redis", "httpx", "starlette", "arq"})


def test_rdps_conservation() -> None:
    """定律 1：rDPS 严格守恒律 |sum(rDPS) - sum(nDPS)| < 1e-6 * F(T)。"""
    meta = load_patch_metadata(PATCH_VERSION)

    # 1) 场景 A（2 人极简团）
    sc_a = generate_scenario_a_minimal_duo(seed=42, metadata=meta)
    fight_a = parse_log_source(sc_a.jcl_text, metadata=meta)[0]
    prep_a = prepare_fight_arrays(fight_a, metadata=meta)
    res_a = run_counterfactual_analysis(prep_a)

    total_n_a = float(np.sum(res_a.ndps))
    total_r_a = float(np.sum(res_a.rdps))
    assert total_n_a > 0.0
    assert abs(total_r_a - total_n_a) < 1e-6 * total_n_a

    # 2) 场景 B（25 人多乘区混战击杀全程）
    sc_b = generate_scenario_b_25man_kill(seed=2026, metadata=meta)
    fight_b = parse_log_source(sc_b.jcl_text, metadata=meta)[0]
    prep_b = prepare_fight_arrays(fight_b, metadata=meta)
    res_b = run_counterfactual_analysis(prep_b)

    total_n_b = float(np.sum(res_b.ndps))
    total_r_b = float(np.sum(res_b.rdps))
    assert total_n_b > 0.0
    assert abs(total_r_b - total_n_b) < 1e-6 * total_n_b

    # 桑基归因矩阵总和与增益增量严格一致
    sankey_total = float(np.sum(res_b.credit_matrix_dps))
    buff_gain_total = float(np.sum(res_b.ndps - res_b.pdps))
    assert abs(sankey_total - buff_gain_total) < 1e-6 * total_n_b

    # 3) 任意时间切片（如献祭时间滑块 [60s, 150s]）同样严格守恒
    res_slice = run_counterfactual_analysis(prep_b, start_ms=60_000, end_ms=150_000)
    total_n_s = float(np.sum(res_slice.ndps))
    total_r_s = float(np.sum(res_slice.rdps))
    assert total_n_s > 0.0
    assert abs(total_r_s - total_n_s) < 1e-6 * total_n_s


def test_two_player_superadditivity() -> None:
    """定律 2：双人超可加性 imDPS_P + imDPS_B > F(T) 且 rDPS_P == pDPS_P。"""
    meta = load_patch_metadata(PATCH_VERSION)
    sc_a = generate_scenario_a_minimal_duo(seed=42, metadata=meta)
    fight_a = parse_log_source(sc_a.jcl_text, metadata=meta)[0]
    prep_a = prepare_fight_arrays(fight_a, metadata=meta)
    res_a = run_counterfactual_analysis(prep_a)

    # 索引 0 为纯输出，索引 1 为纯增益（0 直伤，全程提供秋肃 6% 易伤）
    p_idx = prep_a.player_id_to_idx[100001]
    b_idx = prep_a.player_id_to_idx[100002]

    f_total = res_a.total_raid_dps
    im_sum = float(res_a.imdps[p_idx] + res_a.imdps[b_idx])

    assert im_sum > f_total
    # 纯输出不提供增益：rDPS_P == pDPS_P 且 imDPS_P == nDPS_P
    assert abs(float(res_a.rdps[p_idx]) - float(res_a.pdps[p_idx])) < 1e-6
    assert abs(float(res_a.imdps[p_idx]) - float(res_a.ndps[p_idx])) < 1e-6
    # 纯增益 0 直伤：rDPS_B == imDPS_B == F(T) - pDPS_P
    expected_gain = f_total - float(res_a.pdps[p_idx])
    assert expected_gain > 0.0
    assert abs(float(res_a.rdps[b_idx]) - expected_gain) < 1e-6
    assert abs(float(res_a.imdps[b_idx]) - expected_gain) < 1e-6
    assert abs((im_sum - f_total) - expected_gain) < 1e-6


def test_pure_dps_equivalence() -> None:
    """定律 3：无外部增益的纯输出成员满足 imDPS == omDPS == nDPS 且 rDPS == pDPS。"""
    meta = load_patch_metadata(PATCH_VERSION)
    sc_b = generate_scenario_b_25man_kill(seed=2026, metadata=meta)
    fight_b = parse_log_source(sc_b.jcl_text, metadata=meta)[0]
    prep_b = prepare_fight_arrays(fight_b, metadata=meta)
    cf_b = run_counterfactual_analysis(prep_b)

    om_slot = compute_outer_marginal(
        prep_b, cf_b, mode="MEAN_VALID_DPS", party_strategy="SLOT_REPLACE"
    )
    om_raid = compute_outer_marginal(
        prep_b, cf_b, mode="MEAN_VALID_DPS", party_strategy="RAID_ONLY"
    )

    # 场景 B 中不提供任何阵眼/团队/小队/易伤增益的纯输出成员（例如第 20/22/23/24/25 号成员）
    pure_dps_ids = [200020, 200022, 200023, 200024, 200025]
    for pid in pure_dps_ids:
        idx = prep_b.player_id_to_idx[pid]
        ndps_val = float(cf_b.ndps[idx])
        pdps_val = float(cf_b.pdps[idx])
        rdps_val = float(cf_b.rdps[idx])
        imdps_val = float(cf_b.imdps[idx])
        omdps_slot_val = float(om_slot.omdps[idx])
        omdps_raid_val = float(om_raid.omdps[idx])

        assert ndps_val > 0.0
        assert abs(imdps_val - ndps_val) < 1e-6
        assert abs(omdps_slot_val - ndps_val) < 1e-6
        assert abs(omdps_raid_val - ndps_val) < 1e-6
        assert abs(rdps_val - pdps_val) < 1e-6

    # 对照：含全团大增益的辅助成员（相知 200011 庄周梦、主 T 200001 号令三军），omDPS > imDPS > nDPS
    xz_idx = prep_b.player_id_to_idx[200011]
    assert float(om_raid.omdps[xz_idx]) > float(cf_b.imdps[xz_idx]) > float(cf_b.ndps[xz_idx])
    assert float(om_slot.omdps[xz_idx]) > float(cf_b.imdps[xz_idx])


def test_redundant_buff_cancellation() -> None:
    """定律 4：两名玩家 100% 重叠施加同一不可叠加易伤时，移除单人增益边际损失严格为 0。"""
    meta = load_patch_metadata(PATCH_VERSION)

    # 构造 3 人纯粹重叠日志：1 纯输出 (700001) + 2 名 100% 重叠施加秋肃 (29294) 的增益提供者
    jcl_lines = [
        '0\t0\t1760000000\t1\tFIGHT_START\t{raid_id=202601,boss_id=139360,boss_name="突利和顺"}',
        '0\t0\t1760000000\t6\tNPC_ENTER\t{id=900001,template_id=139360,name="突利和顺",owner_id=0}',
        '0\t0\t1760000000\t2\tPLAYER_ENTER\t{id=700001,name="纯输出",server="梦江南",kungfu_id=10014}',
        '0\t0\t1760000000\t2\tPLAYER_ENTER\t{id=700002,name="重叠增益甲",server="梦江南",kungfu_id=10447}',
        '0\t0\t1760000000\t2\tPLAYER_ENTER\t{id=700003,name="重叠增益乙",server="梦江南",kungfu_id=10447}',
        # 两名提供者从 0.5s 到 30s 100% 重叠维持不可叠加易伤秋肃 (29294)
        "8\t500\t1760000000\t13\tBUFF_ADD\t{source_id=700002,target_id=900001,buff_id=29294,stack=1,delete=false}",
        "8\t500\t1760000000\t13\tBUFF_ADD\t{source_id=700003,target_id=900001,buff_id=29294,stack=1,delete=false}",
    ]
    for ts_ms in range(2_000, 30_000, 2_000):
        frame = (ts_ms * 16) // 1000
        jcl_lines.append(
            f"{frame}\t{ts_ms}\t{1760000000 + ts_ms // 1000}\t21\tDAMAGE\t"
            "{source_id=700001,target_id=900001,skill_id=301,raw_val=212000,eff_val=212000}"
        )
    jcl_lines.append(
        '480\t30000\t1760000030\t1\tFIGHT_END\t{raid_id=202601,boss_id=139360,result="KILL",boss_hp_left_pct=0,max_phase="P1"}'
    )

    fight = parse_log_source("\n".join(jcl_lines) + "\n", metadata=meta)[0]
    prep = prepare_fight_arrays(fight, metadata=meta)
    cf = run_counterfactual_analysis(prep)

    idx_a = prep.player_id_to_idx[700002]
    idx_b = prep.player_id_to_idx[700003]

    # 100% 重叠不可叠加易伤：移除单人后另一人继续维持，边际损失严格为 0
    assert abs(float(cf.im_buff_loss_damage[idx_a])) < 1e-6
    assert abs(float(cf.im_buff_loss_damage[idx_b])) < 1e-6
    assert abs(float(cf.imdps[idx_a]) - float(cf.ndps[idx_a])) < 1e-6
    assert abs(float(cf.imdps[idx_b]) - float(cf.ndps[idx_b])) < 1e-6

    # rDPS 则按平分规则将 6% 易伤增益平分给甲乙，且严格守恒
    assert float(cf.rdps[idx_a]) > 0.0
    assert abs(float(cf.rdps[idx_a]) - float(cf.rdps[idx_b])) < 1e-6
    assert abs(float(np.sum(cf.rdps)) - float(np.sum(cf.ndps))) < 1e-6 * cf.total_raid_dps

    # 同时验证场景 B 中莫问甲/乙：在 [3s, 59s] 100% 重叠段莫问乙边际易伤损失为 0，
    # 而在 [61s, 89s] 莫问甲独占段，莫问甲具有严格正向边际贡献
    sc_b = generate_scenario_b_25man_kill(seed=2026, metadata=meta)
    fight_b = parse_log_source(sc_b.jcl_text, metadata=meta)[0]
    prep_b = prepare_fight_arrays(fight_b, metadata=meta)
    cf_overlap = run_counterfactual_analysis(prep_b, start_ms=3_000, end_ms=59_000)
    cf_solo = run_counterfactual_analysis(prep_b, start_ms=61_000, end_ms=89_000)

    mw_a = prep_b.player_id_to_idx[200012]
    mw_b = prep_b.player_id_to_idx[200013]
    assert abs(float(cf_overlap.im_buff_loss_damage[mw_a])) < 1e-6
    assert abs(float(cf_overlap.im_buff_loss_damage[mw_b])) < 1e-6
    assert float(cf_solo.im_buff_loss_damage[mw_a]) > 0.0
    assert abs(float(cf_solo.im_buff_loss_damage[mw_b])) < 1e-6


def test_swap_gain_identity() -> None:
    """定律 5：暴力重演 F((T \\ {A}) U {V}) - F(T) 严格等于 imDPS_V(T') - omDPS_A。"""
    meta = load_patch_metadata(PATCH_VERSION)
    sc_b = generate_scenario_b_25man_kill(seed=2026, metadata=meta)
    fight_b = parse_log_source(sc_b.jcl_text, metadata=meta)[0]
    prep_b = prepare_fight_arrays(fight_b, metadata=meta)
    cf_b = run_counterfactual_analysis(prep_b)
    f_orig = cf_b.total_raid_dps

    # 覆盖 4 种模式组合：MEAN_VALID_DPS / CLONE_PLAYER x RAID_ONLY / SLOT_REPLACE
    test_configs: list[tuple[str, str, int | None]] = [
        ("MEAN_VALID_DPS", "RAID_ONLY", None),
        ("MEAN_VALID_DPS", "SLOT_REPLACE", None),
        ("CLONE_PLAYER", "RAID_ONLY", 200009),
        ("CLONE_PLAYER", "SLOT_REPLACE", 200009),
    ]

    for mode, strategy, clone_id in test_configs:
        om = compute_outer_marginal(
            prep_b,
            cf_b,
            mode=mode,  # type: ignore[arg-type]
            party_strategy=strategy,  # type: ignore[arg-type]
            clone_player_id=clone_id,
        )

        # 对全团全部 25 名成员（T / 奶 / 增益 / 阵眼 / 纯 DPS）逐一暴力重演验证恒等式
        for idx in range(prep_b.num_players):
            v_party_slot = -1 if strategy == "RAID_ONLY" else int(prep_b.player_party_slot[idx])
            brute_swap_dps = brute_force_replay_swap_dps(
                prep_b,
                remove_idx=idx,
                virtual_weights=om.virtual_weights,
                virtual_party_slot=v_party_slot,
            )
            brute_delta = brute_swap_dps - f_orig
            formula_delta = float(om.virtual_imdps_per_player[idx] - om.omdps[idx])

            assert abs(brute_delta - formula_delta) < 1e-6, (
                f"换人恒等式偏差超限: mode={mode}, strategy={strategy}, player_idx={idx}, "
                f"brute={brute_delta:.9f}, formula={formula_delta:.9f}"
            )
            assert abs(formula_delta - float(om.swap_delta_dps[idx])) < 1e-12


def test_round_table_crit_cap_and_snapshot_semantics() -> None:
    """验证圆桌会心挤压上界截断与 ON_CAST_SNAPSHOT 快照语义。"""
    # 1. 圆桌会心率上界挤压：基础会心 0.90 + 外部 +0.25 应截断在 1.00，而非 1.15
    m_capped = compute_multiplier_from_agg(
        base_final_atk=50_000.0,
        base_overcome=0.50,
        base_strain=0.60,
        base_crit_rate=0.90,
        base_crit_eff=2.0,
        base_target_def=0.25,
        max_crit_rate=1.0,
        max_crit_eff=3.0,
        add_atk_pct=0.0,
        add_atk_flat=0.0,
        add_overcome=0.0,
        add_strain=0.0,
        add_crit_rate=0.25,
        add_crit_eff=0.0,
        add_def_ignore=0.0,
        add_vuln=0.0,
        indep_prod=1.0,
        add_haste=0.0,
    )
    # 理论值：(1 + 1.0 * (2.0 - 1)) / (1 + 0.9 * (2.0 - 1)) = 2.0 / 1.9
    assert abs(m_capped - (2.0 / 1.9)) < 1e-12

    # 2. 直接验证 MAX_ONLY 规则：2 条相同冲突组效果实例取最大值不叠加
    slot_group = np.array([0, 1], dtype=np.int32)
    slot_max_stk = np.array([1, 1], dtype=np.int16)
    slot_eff = np.zeros((2, 11), dtype=np.float64)
    slot_eff[0, EFF_ATTACK_PCT] = 0.10
    slot_eff[1, EFF_TARGET_DMG_TAKEN_PCT] = 0.06
    g_rules = np.array([STACK_RULE_MAX_ONLY, STACK_RULE_MAX_ONLY], dtype=np.int8)

    # 2 个提供者同时挂 slot 0（+10% 攻击），倍率应为 1.10 而非 1.20
    m_dup = evaluate_active_instances_multiplier(
        2,
        np.array([0, 0], dtype=np.int32),
        np.array([1, 2], dtype=np.int32),
        np.array([1, 1], dtype=np.int16),
        -1,
        -1,
        -1,
        slot_group,
        slot_max_stk,
        slot_eff,
        g_rules,
        2,
        50_000.0,
        0.50,
        0.60,
        0.40,
        2.0,
        0.25,
        1.0,
        3.0,
    )
    assert abs(m_dup - 1.10) < 1e-12
    assert SNAPSHOT_ON_CAST == 1


def test_simulator_recalc_latency_under_200ms() -> None:
    """验证极速换人模拟器基于预聚合张量的重算耗时远低于 200ms SLO。"""
    meta = load_patch_metadata(PATCH_VERSION)
    sc_b = generate_scenario_b_25man_kill(seed=2026, metadata=meta)
    fight_b = parse_log_source(sc_b.jcl_text, metadata=meta)[0]
    prep_b = prepare_fight_arrays(fight_b, metadata=meta)

    # 首次预热（含 Numba JIT）
    cf_cached, _ = simulate_roster_swap(prep_b)

    t0 = time.perf_counter()
    _, om_1 = simulate_roster_swap(
        prep_b,
        cached_cf=cf_cached,
        mode="MEAN_VALID_DPS",
        party_strategy="SLOT_REPLACE",
        excluded_player_ids={200021, 200022},
    )
    _, om_2 = simulate_roster_swap(
        prep_b,
        cached_cf=cf_cached,
        mode="CLONE_PLAYER",
        party_strategy="RAID_ONLY",
        clone_player_id=200009,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert len(om_1.player_metrics) == 25
    assert len(om_2.player_metrics) == 25
    assert elapsed_ms < 200.0, f"换人模拟器重算耗时 {elapsed_ms:.2f}ms 超过 200ms SLO"


def test_engine_package_has_zero_web_or_db_dependencies() -> None:
    """核心计算层纯洁性门禁：backend/app/core/engine/ 严禁导入 Web/ORM 框架。"""
    engine_dir = Path(__file__).resolve().parents[1] / "app" / "core" / "engine"
    py_files = sorted(engine_dir.rglob("*.py"))
    assert len(py_files) >= 4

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
