"""Step 07 T / 治疗 / DPS 分职责个人贡献加权评分引擎验收单测。"""

from __future__ import annotations

import pytest

from app.core.analyzers import (
    BuffAnalysisResult,
    DeathAnalysisResult,
    GlobalParseContext,
    HealingAnalysisResult,
    MechanicsAnalysisResult,
    MitigationAnalysisResult,
    PlayerDispelSummary,
    RotationAnalysisResult,
    TankAnalysisResult,
    TankOtEvent,
    analyze_buffs,
    analyze_deaths,
    analyze_healing,
    analyze_mechanics,
    analyze_mitigation,
    analyze_rotations,
    analyze_tank,
    score_fight_participants,
)
from app.core.engine import (
    CounterfactualResult,
    OuterMarginalResult,
    compute_outer_marginal,
    prepare_fight_arrays,
    run_counterfactual_analysis,
)
from app.core.metadata import PatchMetadata, load_patch_metadata
from app.core.parser import ParsedFight, parse_log_source
from tests.fixtures.synthetic_jcl import generate_scenario_b_25man_kill

PATCH_VERSION = "2026_s2_v130"
INSULT_BLACKLIST = ("演员", "毒瘤", "混子", "坑货", "废物", "垃圾", "菜鸡", "蠢货")


def _run_full_scenario_b_pipeline() -> tuple[
    PatchMetadata,
    ParsedFight,
    CounterfactualResult,
    OuterMarginalResult,
    DeathAnalysisResult,
    HealingAnalysisResult,
    MitigationAnalysisResult,
    BuffAnalysisResult,
    MechanicsAnalysisResult,
    RotationAnalysisResult,
    TankAnalysisResult,
]:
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
    buffs = analyze_buffs(
        fight_b.events,
        fight_b.players,
        meta,
        fight_duration_ms=fight_b.duration_ms,
        invuln_intervals_ms=fight_b.invuln_intervals_ms,
    )
    mechanics = analyze_mechanics(
        fight_b.events,
        fight_b.players,
        meta,
        boss_id=fight_b.boss_id,
        fight_duration_ms=fight_b.duration_ms,
    )
    rotation = analyze_rotations(
        fight_b.events,
        fight_b.players,
        meta,
        fight_duration_ms=fight_b.duration_ms,
        invuln_intervals_ms=fight_b.invuln_intervals_ms,
    )
    tank = analyze_tank(
        fight_b.events,
        fight_b.players,
        meta,
        boss_id=fight_b.boss_id,
        fight_duration_ms=fight_b.duration_ms,
    )
    return meta, fight_b, cf, om, deaths, healing, mitigation, buffs, mechanics, rotation, tank


def test_role_scoring_presets_radar_and_total_score_consistency() -> None:
    """验证官方/开荒/竞速三套预设评分、三职责独立榜单、MVP 标注与雷达图加权和数学一致。"""
    meta, fight_b, cf, om, deaths, healing, mitigation, buffs, mechanics, rotation, tank = (
        _run_full_scenario_b_pipeline()
    )

    for preset_key in ("official_default", "progression_survival", "speedrun_farm"):
        res = score_fight_participants(
            fight_b,
            cf,
            om,
            metadata=meta,
            death_result=deaths,
            healing_result=healing,
            mitigation_result=mitigation,
            buff_result=buffs,
            mechanics_result=mechanics,
            rotation_result=rotation,
            tank_result=tank,
            preset_key=preset_key,
            benchmark_mode="RAID_RELATIVE",
        )

        # 三职责独立榜单人数精确匹配 19 DPS / 4 奶 / 2 T
        assert len(res.dps_rankings) == 19
        assert len(res.healer_rankings) == 4
        assert len(res.tank_rankings) == 2
        assert res.dps_rankings[0].is_role_mvp is True
        assert res.healer_rankings[0].is_role_mvp is True
        assert res.tank_rankings[0].is_role_mvp is True

        for card in res.scores_by_player.values():
            assert len(card.radar_dimensions) == 4
            assert 0.0 <= card.total_score <= 100.0
            assert card.grade in ("S", "A", "B", "C", "D")

            # 雷达图加权和严格等于 raw_weighted_score，减封顶扣分后严格等于 total_score
            radar_sum = sum(d.weight * d.score for d in card.radar_dimensions)
            assert abs(radar_sum - card.raw_weighted_score) < 1e-3
            expected_total = max(0.0, min(100.0, card.raw_weighted_score - card.applied_penalty))
            assert abs(expected_total - card.total_score) < 1e-3

            # 合规文案红线检查
            for item in card.breakdown:
                for banned in INSULT_BLACKLIST:
                    assert banned not in item.reason


def test_custom_weights_validation_and_live_rescoring() -> None:
    """验证自定义权重合法性校验（负值/和!=1/未知键抛错）与合法重算即时生效。"""
    meta, fight_b, cf, om, deaths, healing, mitigation, buffs, mechanics, rotation, tank = (
        _run_full_scenario_b_pipeline()
    )

    # 1. 权重之和不为 1.0 必须拒绝
    with pytest.raises(ValueError, match="权重之和必须等于 1.0"):
        score_fight_participants(
            fight_b,
            cf,
            om,
            metadata=meta,
            custom_weights={
                "DPS": {
                    "output_contribution": 0.5,
                    "mechanics_execution": 0.2,
                    "synergy_and_rotation": 0.2,
                    "survival_and_prep": 0.2,
                }
            },
        )

    # 2. 负数权重必须拒绝
    with pytest.raises(ValueError, match="非负"):
        score_fight_participants(
            fight_b,
            cf,
            om,
            metadata=meta,
            custom_weights={
                "DPS": {
                    "output_contribution": 1.1,
                    "mechanics_execution": -0.1,
                    "synergy_and_rotation": 0.0,
                    "survival_and_prep": 0.0,
                }
            },
        )

    # 3. 未知维度键必须拒绝
    with pytest.raises(ValueError, match="未知评分维度"):
        score_fight_participants(
            fight_b,
            cf,
            om,
            metadata=meta,
            custom_weights={"DPS": {"unknown_dim": 1.0}},
        )

    # 4. 合法自定义权重即时重算（把机制权重调到 0.70，踩红圈的 200022 分数应明显低于纯输出权重时）
    res_output_heavy = score_fight_participants(
        fight_b,
        cf,
        om,
        metadata=meta,
        mechanics_result=mechanics,
        custom_weights={
            "DPS": {
                "output_contribution": 0.85,
                "mechanics_execution": 0.05,
                "synergy_and_rotation": 0.05,
                "survival_and_prep": 0.05,
            }
        },
    )
    res_mech_heavy = score_fight_participants(
        fight_b,
        cf,
        om,
        metadata=meta,
        mechanics_result=mechanics,
        custom_weights={
            "DPS": {
                "output_contribution": 0.10,
                "mechanics_execution": 0.70,
                "synergy_and_rotation": 0.10,
                "survival_and_prep": 0.10,
            }
        },
    )
    assert res_mech_heavy.scores_by_player[200022].total_score != (
        res_output_heavy.scores_by_player[200022].total_score
    )


def test_global_kungfu_benchmark_and_low_sample_fallback() -> None:
    """验证 GLOBAL_KUNGFU 基准：样本充足采纳全站 Parse，样本不足平滑回退并显式标注。"""
    meta, fight_b, cf, om, *_rest = _run_full_scenario_b_pipeline()

    res = score_fight_participants(
        fight_b,
        cf,
        om,
        metadata=meta,
        benchmark_mode="GLOBAL_KUNGFU",
        global_parse_by_player={
            200007: GlobalParseContext(rdps_parse=98.5, sample_count=250),  # 样本充足
            200009: GlobalParseContext(rdps_parse=99.0, sample_count=5),  # 样本不足 -> 回退
        },
    )

    card_ok = res.scores_by_player[200007]
    assert card_ok.benchmark_mode_used == "GLOBAL_KUNGFU"
    assert card_ok.fallback_to_raid_relative is False
    assert any("全站同心法 rDPS 分位 98.5%" in b.reason for b in card_ok.breakdown)

    card_fb = res.scores_by_player[200009]
    assert card_fb.benchmark_mode_used == "RAID_RELATIVE"
    assert card_fb.fallback_to_raid_relative is True
    assert any("样本不足，已平滑回退" in b.reason for b in card_fb.breakdown)


def test_extreme_penalty_cap_for_repeated_ot_and_wrong_dispels() -> None:
    """验证极端多次 OT 与多次误驱散触发专项扣分时严格按 max_penalty_cap 封顶。"""
    meta, fight_b, cf, om, deaths, healing, mitigation, buffs, mechanics, rotation, tank = (
        _run_full_scenario_b_pipeline()
    )

    # 构造极端事故：主 T 发生 10 次 OT（原计 -80 分）、离经治疗发生 6 次误驱散（原计 -60 分）
    extreme_tank = TankAnalysisResult(
        main_tank_id=200001,
        main_tank_name="铁牢主坦",
        ot_events=tuple(
            TankOtEvent(
                start_ms=1000 * i,
                end_ms=1000 * i + 500,
                duration_ms=500,
                victim_id=200018,
                victim_name="惊羽远程一",
                expected_tank_id=200001,
                expected_tank_name="铁牢主坦",
                hit_count=1,
                damage_taken=200_000,
            )
            for i in range(10)
        ),
        taunt_chain=tank.taunt_chain,
        tank_smoothness=tank.tank_smoothness,
    )
    extreme_mech = MechanicsAnalysisResult(
        avoidable_board=mechanics.avoidable_board,
        priority_add_waves=mechanics.priority_add_waves,
        interrupt_records=mechanics.interrupt_records,
        missed_interrupts=mechanics.missed_interrupts,
        interrupt_summaries=mechanics.interrupt_summaries,
        dispel_records=mechanics.dispel_records,
        dispel_summaries=(
            PlayerDispelSummary(
                player_id=200003,
                player_name="离经治疗",
                valid_dispel_count=0,
                wrong_dispel_count=6,
                avg_response_delay_ms=0.0,
                targets_distribution={},
            ),
        ),
        penalty_summary_text=mechanics.penalty_summary_text,
    )

    res = score_fight_participants(
        fight_b,
        cf,
        om,
        metadata=meta,
        death_result=deaths,
        healing_result=healing,
        mitigation_result=mitigation,
        buff_result=buffs,
        mechanics_result=extreme_mech,
        rotation_result=rotation,
        tank_result=extreme_tank,
        preset_key="official_default",  # max_penalty_cap = 25.0
    )

    tank_card = res.scores_by_player[200001]
    healer_card = res.scores_by_player[200003]

    assert tank_card.raw_penalty == 80.0
    assert tank_card.applied_penalty == 25.0
    assert any("上限保护" in b.reason for b in tank_card.breakdown)

    assert healer_card.raw_penalty == 60.0
    assert healer_card.applied_penalty == 25.0
    assert any("上限保护" in b.reason for b in healer_card.breakdown)
