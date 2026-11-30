"""T / 治疗 / DPS 分职责个人贡献加权评分引擎（纯内存核心层）。

严格对齐 docs/01_产品与技术架构开发总纲.md 第 3.10 节：
- 统一加权公式：Score_i = clamp_[0,100](sum_m w_{R,m} * S_{i,m} - min(P_penalty, max_penalty_cap))
- 支持官方默认/开荒保命/竞速伐木预设及任意合法自定义权重（校验非负且总和严格等于 1.0）；
- 支持团内相对基准（RAID_RELATIVE）与全站同心法基准（GLOBAL_KUNGFU，样本不足自动平滑回退）；
- 100% 透明可解释：输出 4 维雷达图得分与逐项加减分账单，文案严格保持客观中性。
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Mapping
from dataclasses import dataclass

from app.core.analyzers.buffs import BuffAnalysisResult
from app.core.analyzers.death import DeathAnalysisResult
from app.core.analyzers.healing import HealingAnalysisResult
from app.core.analyzers.mechanics import MechanicsAnalysisResult
from app.core.analyzers.mitigation import MitigationAnalysisResult
from app.core.analyzers.rotation import RotationAnalysisResult
from app.core.analyzers.tank import TankAnalysisResult
from app.core.engine.counterfactual import CounterfactualResult
from app.core.engine.outer_marginal import OuterMarginalResult
from app.core.metadata import (
    BenchmarkMode,
    GradeThresholds,
    PatchMetadata,
    RoleType,
    ScoringPreset,
    load_patch_metadata,
)
from app.core.parser.types import ParsedFight, ResolvedPlayer

GLOBAL_PARSE_MIN_SAMPLES = 20


@dataclass(frozen=True, slots=True)
class GlobalParseContext:
    """全站同心法 Parse 参考上下文（用于 GLOBAL_KUNGFU 基准模式）。"""

    rdps_parse: float | None = None
    ehps_parse: float | None = None
    sample_count: int = 0


@dataclass(frozen=True, slots=True)
class RadarDimensionScore:
    """四维能力雷达图单个维度得分（0~100）。"""

    key: str
    label: str
    weight: float
    score: float
    weighted_contribution: float


@dataclass(frozen=True, slots=True)
class ScoreBreakdownItem:
    """透明可解释的逐项加减分账单条目（文案严格客观中性）。"""

    dimension_key: str
    reason: str
    raw_metric: str
    score_impact: float


@dataclass(frozen=True, slots=True)
class PlayerScoreCard:
    """单个参战成员的个人贡献加权评分卡。"""

    player_id: int
    player_name: str
    kungfu_id: int
    role: RoleType
    benchmark_mode_used: BenchmarkMode
    fallback_to_raid_relative: bool
    raw_weighted_score: float
    raw_penalty: float
    applied_penalty: float
    total_score: float
    grade: str  # "S" | "A" | "B" | "C" | "D"
    is_role_mvp: bool
    radar_dimensions: tuple[RadarDimensionScore, ...]
    breakdown: tuple[ScoreBreakdownItem, ...]


@dataclass(frozen=True, slots=True)
class FightScoringResult:
    """整场 T / 治疗 / DPS 三职责独立评分结果。"""

    preset_key: str
    preset_name: str
    benchmark_mode: BenchmarkMode
    max_penalty_cap: float
    dps_rankings: tuple[PlayerScoreCard, ...]
    healer_rankings: tuple[PlayerScoreCard, ...]
    tank_rankings: tuple[PlayerScoreCard, ...]
    scores_by_player: dict[int, PlayerScoreCard]


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def _resolve_grade(score: float, thresholds: GradeThresholds) -> str:
    if score >= thresholds.S:
        return "S"
    if score >= thresholds.A:
        return "A"
    if score >= thresholds.B:
        return "B"
    if score >= thresholds.C:
        return "C"
    return "D"


def _normalize_raid_relative(value: float, peer_values: list[float]) -> float:
    """团内相对稳健映射至 [0, 100]（同组最大值映射 96~100，中位数约 80，防单人垄断失真）。"""
    positive_peers = [v for v in peer_values if v > 0.0]
    if not positive_peers or value <= 0.0:
        return 0.0
    max_val = max(positive_peers)
    median_val = statistics.median(positive_peers)
    if max_val <= 1e-9:
        return 75.0
    if len(positive_peers) == 1:
        return 85.0
    if value >= median_val:
        span = max(max_val - median_val, 1e-9)
        ratio = (value - median_val) / span
        return _clamp(80.0 + 20.0 * ratio)
    ratio = value / max(median_val, 1e-9)
    return _clamp(20.0 + 60.0 * ratio)


def _validate_and_resolve_weights(
    preset: ScoringPreset,
    custom_weights: Mapping[RoleType, Mapping[str, float]] | None,
) -> dict[RoleType, dict[str, tuple[str, float]]]:
    """解析并严格校验三职责权重字典（要求非负、维度 key 匹配且总和严格等于 1.0）。"""
    resolved: dict[RoleType, dict[str, tuple[str, float]]] = {}
    roles: tuple[RoleType, ...] = ("DPS", "HEALER", "TANK")

    for role in roles:
        preset_dims = preset.role_weights.for_role(role)
        expected_keys = {d.key for d in preset_dims}
        label_map = {d.key: d.label for d in preset_dims}

        if custom_weights is not None and role in custom_weights:
            override = custom_weights[role]
            unknown_keys = set(override.keys()) - expected_keys
            if unknown_keys:
                raise ValueError(f"职责 {role} 包含未知评分维度: {sorted(unknown_keys)}")
            missing_keys = expected_keys - set(override.keys())
            if missing_keys:
                raise ValueError(f"职责 {role} 缺少必需评分维度: {sorted(missing_keys)}")
            for k, w in override.items():
                if not math.isfinite(w) or w < 0.0:
                    raise ValueError(f"职责 {role} 维度 {k} 权重必须为非负有限数值，收到 {w}")
            total_w = sum(override.values())
            if not math.isclose(total_w, 1.0, rel_tol=0.0, abs_tol=1e-6):
                raise ValueError(f"职责 {role} 自定义权重之和必须等于 1.0，实际为 {total_w:.9f}")
            resolved[role] = {
                d.key: (label_map[d.key], float(override[d.key])) for d in preset_dims
            }
        else:
            resolved[role] = {d.key: (d.label, float(d.weight)) for d in preset_dims}

    return resolved


def score_fight_participants(
    fight: ParsedFight,
    cf_result: CounterfactualResult,
    om_result: OuterMarginalResult,
    *,
    metadata: PatchMetadata | None = None,
    death_result: DeathAnalysisResult | None = None,
    healing_result: HealingAnalysisResult | None = None,
    mitigation_result: MitigationAnalysisResult | None = None,
    buff_result: BuffAnalysisResult | None = None,
    mechanics_result: MechanicsAnalysisResult | None = None,
    rotation_result: RotationAnalysisResult | None = None,
    tank_result: TankAnalysisResult | None = None,
    preset_key: str = "official_default",
    benchmark_mode: BenchmarkMode | None = None,
    custom_weights: Mapping[RoleType, Mapping[str, float]] | None = None,
    global_parse_by_player: Mapping[int, GlobalParseContext] | None = None,
) -> FightScoringResult:
    """执行 T / 治疗 / DPS 三职责独立加权评分，产出雷达图与透明加减分账单。"""
    meta = metadata or load_patch_metadata("2026_s2_v130")
    preset = meta.preset_by_key.get(preset_key)
    if preset is None:
        raise ValueError(f"未找到评分预设: {preset_key!r}")

    effective_mode: BenchmarkMode = benchmark_mode or preset.default_benchmark_mode
    weights_by_role = _validate_and_resolve_weights(preset, custom_weights)
    cap = float(preset.max_penalty_cap)
    thresholds = meta.scoring_presets.grade_thresholds

    # 构建 O(1) 上游指标索引
    om_by_id = {m.player_id: m for m in om_result.player_metrics}
    avoid_by_id = (
        {e.player_id: e for e in mechanics_result.avoidable_board} if mechanics_result else {}
    )
    int_by_id = (
        {s.player_id: s for s in mechanics_result.interrupt_summaries} if mechanics_result else {}
    )
    disp_by_id = (
        {s.player_id: s for s in mechanics_result.dispel_summaries} if mechanics_result else {}
    )
    heal_by_id = {h.player_id: h for h in healing_result.healers} if healing_result else {}
    mit_by_id = (
        {s.player_id: s for s in mitigation_result.provider_summaries} if mitigation_result else {}
    )
    align_by_id = {a.player_id: a for a in buff_result.burst_alignments} if buff_result else {}
    prep_by_id = {p.player_id: p for p in buff_result.prep_audits} if buff_result else {}
    rot_by_id = rotation_result.reports_by_player if rotation_result else {}
    tank_smooth_by_id = {s.tank_id: s for s in tank_result.tank_smoothness} if tank_result else {}

    # 按玩家聚合转火延迟与有效伤
    add_delays_by_player: dict[int, list[int]] = {}
    add_over_grace_by_player: dict[int, list[int]] = {}
    if mechanics_result:
        for wave in mechanics_result.priority_add_waves:
            for ps in wave.player_stats:
                add_delays_by_player.setdefault(ps.player_id, []).append(ps.response_delay_ms)
                add_over_grace_by_player.setdefault(ps.player_id, []).append(ps.over_grace_ms)

    # 按玩家统计死亡次数（用于坦克无低级倒 T 判定）
    deaths_by_player: dict[int, int] = {}
    if death_result:
        for d in death_result.deaths:
            deaths_by_player[d.player_id] = deaths_by_player.get(d.player_id, 0) + 1

    # 按坦克统计其责任下的 OT 次数
    ot_by_tank: dict[int, int] = {}
    if tank_result:
        for ot in tank_result.ot_events:
            if ot.expected_tank_id is not None:
                ot_by_tank[ot.expected_tank_id] = ot_by_tank.get(ot.expected_tank_id, 0) + 1

    # 同职责分布列表（供团内相对基准标准化）
    dps_rdps_peers = [
        om_by_id[p.player_id].rdps
        for p in fight.players
        if p.role == "DPS" and p.player_id in om_by_id
    ]
    dps_omdps_peers = [
        om_by_id[p.player_id].omdps
        for p in fight.players
        if p.role == "DPS" and p.player_id in om_by_id
    ]
    healer_ehps_peers = [
        heal_by_id[p.player_id].combined_ehps
        for p in fight.players
        if p.role == "HEALER" and p.player_id in heal_by_id
    ]
    healer_mit_peers = [
        mit_by_id[p.player_id].total_mitigated_dmg
        for p in fight.players
        if p.role == "HEALER" and p.player_id in mit_by_id
    ]
    tank_rdps_peers = [
        om_by_id[p.player_id].rdps
        for p in fight.players
        if p.role == "TANK" and p.player_id in om_by_id
    ]

    cards_by_role: dict[RoleType, list[PlayerScoreCard]] = {"DPS": [], "HEALER": [], "TANK": []}

    for player in fight.players:
        pid = player.player_id
        role = player.role
        role_w = weights_by_role[role]
        parse_ctx = global_parse_by_player.get(pid) if global_parse_by_player else None

        if role == "DPS":
            dim_scores, breakdown, raw_pen, mode_used, fell_back = _score_dps_player(
                player=player,
                om_metric=om_by_id.get(pid),
                dps_rdps_peers=dps_rdps_peers,
                dps_omdps_peers=dps_omdps_peers,
                avoid_entry=avoid_by_id.get(pid),
                int_summary=int_by_id.get(pid),
                add_delays=add_delays_by_player.get(pid, []),
                add_over_graces=add_over_grace_by_player.get(pid, []),
                align_entry=align_by_id.get(pid),
                rot_report=rot_by_id.get(pid),
                prep_entry=prep_by_id.get(pid),
                effective_mode=effective_mode,
                parse_ctx=parse_ctx,
            )
        elif role == "HEALER":
            dim_scores, breakdown, raw_pen, mode_used, fell_back = _score_healer_player(
                player=player,
                om_metric=om_by_id.get(pid),
                heal_summary=heal_by_id.get(pid),
                mit_summary=mit_by_id.get(pid),
                disp_summary=disp_by_id.get(pid),
                avoid_entry=avoid_by_id.get(pid),
                healer_ehps_peers=healer_ehps_peers,
                healer_mit_peers=healer_mit_peers,
                effective_mode=effective_mode,
                parse_ctx=parse_ctx,
            )
        else:
            dim_scores, breakdown, raw_pen, mode_used, fell_back = _score_tank_player(
                player=player,
                om_metric=om_by_id.get(pid),
                mit_summary=mit_by_id.get(pid),
                int_summary=int_by_id.get(pid),
                avoid_entry=avoid_by_id.get(pid),
                prep_entry=prep_by_id.get(pid),
                smoothness=tank_smooth_by_id.get(pid),
                buff_result=buff_result,
                tank_rdps_peers=tank_rdps_peers,
                ot_count=ot_by_tank.get(pid, 0),
                death_count=deaths_by_player.get(pid, 0),
                effective_mode=effective_mode,
                parse_ctx=parse_ctx,
            )

        radar_dims: list[RadarDimensionScore] = []
        raw_weighted = 0.0
        for dim_key, (dim_label, weight) in role_w.items():
            s_val = _clamp(dim_scores.get(dim_key, 75.0))
            contrib = weight * s_val
            raw_weighted += contrib
            radar_dims.append(
                RadarDimensionScore(
                    key=dim_key,
                    label=dim_label,
                    weight=weight,
                    score=round(s_val, 4),
                    weighted_contribution=round(contrib, 4),
                )
            )

        applied_pen = min(max(0.0, raw_pen), cap)
        if raw_pen > cap:
            breakdown.append(
                ScoreBreakdownItem(
                    dimension_key="penalty_cap",
                    reason=(
                        f"专项扣分触发上限保护（原计 -{raw_pen:.1f} 分，已封顶至 -{cap:.1f} 分）"
                    ),
                    raw_metric=f"cap={cap:.1f}",
                    score_impact=round(raw_pen - cap, 2),
                )
            )

        final_score = _clamp(raw_weighted - applied_pen)
        grade = _resolve_grade(final_score, thresholds)

        cards_by_role[role].append(
            PlayerScoreCard(
                player_id=pid,
                player_name=player.name,
                kungfu_id=player.kungfu_id,
                role=role,
                benchmark_mode_used=mode_used,
                fallback_to_raid_relative=fell_back,
                raw_weighted_score=round(raw_weighted, 4),
                raw_penalty=round(raw_pen, 4),
                applied_penalty=round(applied_pen, 4),
                total_score=round(final_score, 4),
                grade=grade,
                is_role_mvp=False,
                radar_dimensions=tuple(radar_dims),
                breakdown=tuple(breakdown),
            )
        )

    # 每职责排序并标注 MVP（第一名）
    final_by_role: dict[RoleType, tuple[PlayerScoreCard, ...]] = {}
    scores_by_player: dict[int, PlayerScoreCard] = {}
    for role in ("DPS", "HEALER", "TANK"):
        sorted_cards = sorted(
            cards_by_role[role],
            key=lambda c: (c.total_score, c.raw_weighted_score),
            reverse=True,
        )
        tagged: list[PlayerScoreCard] = []
        for idx, card in enumerate(sorted_cards):
            updated = PlayerScoreCard(
                player_id=card.player_id,
                player_name=card.player_name,
                kungfu_id=card.kungfu_id,
                role=card.role,
                benchmark_mode_used=card.benchmark_mode_used,
                fallback_to_raid_relative=card.fallback_to_raid_relative,
                raw_weighted_score=card.raw_weighted_score,
                raw_penalty=card.raw_penalty,
                applied_penalty=card.applied_penalty,
                total_score=card.total_score,
                grade=card.grade,
                is_role_mvp=(idx == 0),
                radar_dimensions=card.radar_dimensions,
                breakdown=card.breakdown,
            )
            tagged.append(updated)
            scores_by_player[updated.player_id] = updated
        final_by_role[role] = tuple(tagged)

    # 仅保留参数引用满足签名校验（cf_result 可用于后续全团基线拓展）
    _ = cf_result.total_raid_dps

    return FightScoringResult(
        preset_key=preset.preset_key,
        preset_name=preset.name,
        benchmark_mode=effective_mode,
        max_penalty_cap=cap,
        dps_rankings=final_by_role["DPS"],
        healer_rankings=final_by_role["HEALER"],
        tank_rankings=final_by_role["TANK"],
        scores_by_player=scores_by_player,
    )


# ---------------------------------------------------------------------------
# 三大职责独立评分管线实现
# ---------------------------------------------------------------------------


def _score_dps_player(
    *,
    player: ResolvedPlayer,
    om_metric: object,
    dps_rdps_peers: list[float],
    dps_omdps_peers: list[float],
    avoid_entry: object,
    int_summary: object,
    add_delays: list[int],
    add_over_graces: list[int],
    align_entry: object,
    rot_report: object,
    prep_entry: object,
    effective_mode: BenchmarkMode,
    parse_ctx: GlobalParseContext | None,
) -> tuple[dict[str, float], list[ScoreBreakdownItem], float, BenchmarkMode, bool]:
    from app.core.analyzers.buffs import BurstAlignmentEntry, PrepAuditEntry
    from app.core.analyzers.mechanics import AvoidableBoardEntry, PlayerInterruptSummary
    from app.core.analyzers.rotation import PlayerRotationReport
    from app.core.engine.outer_marginal import PlayerMarginalMetrics

    breakdown: list[ScoreBreakdownItem] = []
    raw_penalty = 0.0
    mode_used: BenchmarkMode = effective_mode
    fell_back = False

    # 1. 核心输出与阵容贡献（rDPS 2/3 + omDPS 1/3）
    rdps_val = om_metric.rdps if isinstance(om_metric, PlayerMarginalMetrics) else 0.0
    omdps_val = om_metric.omdps if isinstance(om_metric, PlayerMarginalMetrics) else 0.0
    om_norm = _normalize_raid_relative(omdps_val, dps_omdps_peers)

    if effective_mode == "GLOBAL_KUNGFU":
        if (
            parse_ctx is not None
            and parse_ctx.sample_count >= GLOBAL_PARSE_MIN_SAMPLES
            and parse_ctx.rdps_parse is not None
        ):
            rdps_norm = _clamp(parse_ctx.rdps_parse)
            breakdown.append(
                ScoreBreakdownItem(
                    dimension_key="output_contribution",
                    reason=f"全站同心法 rDPS 分位 {parse_ctx.rdps_parse:.1f}%",
                    raw_metric=f"rDPS={rdps_val:,.0f}, parse={parse_ctx.rdps_parse:.1f}",
                    score_impact=round(rdps_norm, 2),
                )
            )
        else:
            mode_used = "RAID_RELATIVE"
            fell_back = True
            rdps_norm = _normalize_raid_relative(rdps_val, dps_rdps_peers)
            breakdown.append(
                ScoreBreakdownItem(
                    dimension_key="output_contribution",
                    reason="全站同心法样本不足，已平滑回退至团内相对基准",
                    raw_metric=f"samples={parse_ctx.sample_count if parse_ctx else 0}",
                    score_impact=round(rdps_norm, 2),
                )
            )
    else:
        rdps_norm = _normalize_raid_relative(rdps_val, dps_rdps_peers)
        breakdown.append(
            ScoreBreakdownItem(
                dimension_key="output_contribution",
                reason=f"团内输出贡献（rDPS {rdps_val:,.0f} / omDPS {omdps_val:,.0f}）",
                raw_metric=f"rDPS={rdps_val:,.0f}",
                score_impact=round((2.0 / 3.0) * rdps_norm + (1.0 / 3.0) * om_norm, 2),
            )
        )
    output_score = _clamp((2.0 / 3.0) * rdps_norm + (1.0 / 3.0) * om_norm)

    # 2. 机制执行与犯错控制
    mech_score = 92.0
    if isinstance(avoid_entry, AvoidableBoardEntry) and avoid_entry.hit_count > 0:
        deduct = min(50.0, avoid_entry.hit_count * 10.0)
        mech_score -= deduct
        breakdown.append(
            ScoreBreakdownItem(
                dimension_key="mechanics_execution",
                reason=(
                    f"可规避技能命中 {avoid_entry.hit_count} 次"
                    f"（总承伤 {avoid_entry.total_damage:,}）"
                ),
                raw_metric=f"hits={avoid_entry.hit_count}",
                score_impact=-round(deduct, 2),
            )
        )
        if avoid_entry.caused_death_count > 0:
            pen = avoid_entry.caused_death_count * 6.0
            raw_penalty += pen
            breakdown.append(
                ScoreBreakdownItem(
                    dimension_key="mechanics_execution",
                    reason=f"可规避伤害关联阵亡 {avoid_entry.caused_death_count} 次（专项扣分）",
                    raw_metric=f"avoidable_deaths={avoid_entry.caused_death_count}",
                    score_impact=-round(pen, 2),
                )
            )
    if add_delays:
        avg_delay = sum(add_delays) / len(add_delays)
        avg_over = sum(add_over_graces) / len(add_over_graces)
        if avg_over <= 0.0:
            mech_score += 6.0
            breakdown.append(
                ScoreBreakdownItem(
                    dimension_key="mechanics_execution",
                    reason=f"优先目标转火及时（平均响应 {avg_delay:.0f}ms）",
                    raw_metric=f"delay_ms={avg_delay:.0f}",
                    score_impact=6.0,
                )
            )
        else:
            delay_deduct = min(20.0, (avg_over / 500.0) * 4.0)
            mech_score -= delay_deduct
            breakdown.append(
                ScoreBreakdownItem(
                    dimension_key="mechanics_execution",
                    reason=f"优先目标转火偏慢（超出宽限 {avg_over:.0f}ms）",
                    raw_metric=f"over_grace_ms={avg_over:.0f}",
                    score_impact=-round(delay_deduct, 2),
                )
            )
    if isinstance(int_summary, PlayerInterruptSummary) and int_summary.success_count > 0:
        bonus = min(8.0, int_summary.success_count * 4.0)
        mech_score += bonus
        breakdown.append(
            ScoreBreakdownItem(
                dimension_key="mechanics_execution",
                reason=f"成功执行关键打断 {int_summary.success_count} 次",
                raw_metric=f"interrupts={int_summary.success_count}",
                score_impact=round(bonus, 2),
            )
        )
    mech_score = _clamp(mech_score)

    # 3. 爆发协同与手法质量
    synergy_parts: list[float] = []
    if isinstance(align_entry, BurstAlignmentEntry) and align_entry.has_burst_data:
        synergy_parts.append(align_entry.alignment_score)
        breakdown.append(
            ScoreBreakdownItem(
                dimension_key="synergy_and_rotation",
                reason=f"个人爆发与团队大增益对齐度 {align_entry.alignment_score:.1f}%",
                raw_metric=f"align={align_entry.alignment_score:.1f}%",
                score_impact=round(align_entry.alignment_score, 2),
            )
        )
    if isinstance(rot_report, PlayerRotationReport):
        gcd_score = _clamp(100.0 - rot_report.gcd_idle_pct * 2.0)
        synergy_parts.append(gcd_score)
        if rot_report.dot_diagnostics:
            avg_dot = sum(d.effective_uptime_pct for d in rot_report.dot_diagnostics) / len(
                rot_report.dot_diagnostics
            )
            synergy_parts.append(_clamp(avg_dot))
        if rot_report.crit_luck.total_hits >= 10 and abs(rot_report.crit_luck.z_score) > 1.5:
            breakdown.append(
                ScoreBreakdownItem(
                    dimension_key="synergy_and_rotation",
                    reason=(
                        f"会心统计学提示：{rot_report.crit_luck.luck_rating}"
                        f"（Z={rot_report.crit_luck.z_score:+.2f}，仅作运气参考不额外扣分）"
                    ),
                    raw_metric=f"z={rot_report.crit_luck.z_score:+.2f}",
                    score_impact=0.0,
                )
            )
    synergy_score = _clamp(sum(synergy_parts) / len(synergy_parts) if synergy_parts else 80.0)

    # 4. 生存与战前准备
    surv_score = _clamp(player.active_alive_ratio * 100.0)
    if isinstance(prep_entry, PrepAuditEntry) and prep_entry.consumable_status in (
        "MISSING_AT_PULL",
        "MISSING_ON_DEATH_CHECK",
    ):
        surv_score = _clamp(surv_score - 12.0)
        breakdown.append(
            ScoreBreakdownItem(
                dimension_key="survival_and_prep",
                reason="战前准备核查提示缺少配置消耗品",
                raw_metric=prep_entry.consumable_status,
                score_impact=-12.0,
            )
        )
    if player.active_alive_ratio < 0.50:
        raw_penalty += 8.0
        breakdown.append(
            ScoreBreakdownItem(
                dimension_key="survival_and_prep",
                reason=f"有效存活占比偏低（{player.active_alive_ratio * 100:.1f}%，触发专项扣分）",
                raw_metric=f"alive_ratio={player.active_alive_ratio:.3f}",
                score_impact=-8.0,
            )
        )

    return (
        {
            "output_contribution": output_score,
            "mechanics_execution": mech_score,
            "synergy_and_rotation": synergy_score,
            "survival_and_prep": surv_score,
        },
        breakdown,
        raw_penalty,
        mode_used,
        fell_back,
    )


def _score_healer_player(
    *,
    player: ResolvedPlayer,
    om_metric: object,
    heal_summary: object,
    mit_summary: object,
    disp_summary: object,
    avoid_entry: object,
    healer_ehps_peers: list[float],
    healer_mit_peers: list[float],
    effective_mode: BenchmarkMode,
    parse_ctx: GlobalParseContext | None,
) -> tuple[dict[str, float], list[ScoreBreakdownItem], float, BenchmarkMode, bool]:
    from app.core.analyzers.healing import HealerSummary
    from app.core.analyzers.mechanics import AvoidableBoardEntry, PlayerDispelSummary
    from app.core.analyzers.mitigation import PlayerMitigationSummary
    from app.core.engine.outer_marginal import PlayerMarginalMetrics

    breakdown: list[ScoreBreakdownItem] = []
    raw_penalty = 0.0
    mode_used: BenchmarkMode = effective_mode
    fell_back = False

    # 1. 关键治疗质量（35%）
    if isinstance(heal_summary, HealerSummary):
        crit_score = (
            65.0
            + min(20.0, heal_summary.lifesaving_heal_count * 10.0)
            + min(10.0, heal_summary.burst_phase_heal_share * 25.0)
            + min(5.0, heal_summary.tank_heal_share * 15.0)
        )
        if heal_summary.lifesaving_heal_count > 0:
            breakdown.append(
                ScoreBreakdownItem(
                    dimension_key="critical_healing",
                    reason=f"贡献反事实救命治疗 {heal_summary.lifesaving_heal_count} 次",
                    raw_metric=f"lifesaving={heal_summary.lifesaving_heal_count}",
                    score_impact=round(min(20.0, heal_summary.lifesaving_heal_count * 10.0), 2),
                )
            )
        crit_score = _clamp(crit_score)

        # 2. 有效治疗与溢出效率（20%）
        if effective_mode == "GLOBAL_KUNGFU":
            if (
                parse_ctx is not None
                and parse_ctx.sample_count >= GLOBAL_PARSE_MIN_SAMPLES
                and parse_ctx.ehps_parse is not None
            ):
                ehps_norm = _clamp(parse_ctx.ehps_parse)
            else:
                mode_used = "RAID_RELATIVE"
                fell_back = True
                ehps_norm = _normalize_raid_relative(heal_summary.combined_ehps, healer_ehps_peers)
                breakdown.append(
                    ScoreBreakdownItem(
                        dimension_key="effective_healing_efficiency",
                        reason="全站同心法治疗样本不足，已平滑回退至团内相对基准",
                        raw_metric=f"samples={parse_ctx.sample_count if parse_ctx else 0}",
                        score_impact=round(ehps_norm, 2),
                    )
                )
        else:
            ehps_norm = _normalize_raid_relative(heal_summary.combined_ehps, healer_ehps_peers)
        overheal_penalty = max(0.0, (heal_summary.overheal_pct - 45.0) * 0.5)
        eff_score = _clamp(ehps_norm - overheal_penalty)
    else:
        crit_score = 60.0
        eff_score = 60.0

    # 3. 减伤与团队增益贡献（25%）
    mit_score = 72.0
    if isinstance(mit_summary, PlayerMitigationSummary):
        mit_score = _normalize_raid_relative(mit_summary.total_mitigated_dmg, healer_mit_peers)
        mit_score += min(15.0, mit_summary.lifesaving_mitigation_count * 8.0)
        if mit_summary.wasted_cast_count > 0:
            mit_score -= min(15.0, mit_summary.wasted_cast_count * 5.0)
        if mit_summary.overlap_wasted_ms > 0:
            mit_score -= min(10.0, (mit_summary.overlap_wasted_ms / 1000.0) * 1.5)
    if isinstance(om_metric, PlayerMarginalMetrics) and om_metric.rdps > 0.0:
        mit_score += 8.0
    mit_score = _clamp(mit_score)

    # 4. 驱散、机制与生存（20%）
    disp_score = _clamp(player.active_alive_ratio * 90.0 + 10.0)
    if isinstance(disp_summary, PlayerDispelSummary):
        if disp_summary.valid_dispel_count > 0:
            disp_score = _clamp(disp_score + min(10.0, disp_summary.valid_dispel_count * 3.0))
        if disp_summary.wrong_dispel_count > 0:
            pen = disp_summary.wrong_dispel_count * 10.0
            raw_penalty += pen
            disp_score = _clamp(disp_score - min(40.0, disp_summary.wrong_dispel_count * 20.0))
            breakdown.append(
                ScoreBreakdownItem(
                    dimension_key="dispel_mechanics_survival",
                    reason=f"发生误驱散 {disp_summary.wrong_dispel_count} 次（触发专项扣分）",
                    raw_metric=f"wrong_dispel={disp_summary.wrong_dispel_count}",
                    score_impact=-round(pen, 2),
                )
            )
    if isinstance(avoid_entry, AvoidableBoardEntry) and avoid_entry.hit_count > 0:
        disp_score = _clamp(disp_score - min(35.0, avoid_entry.hit_count * 10.0))

    return (
        {
            "critical_healing": crit_score,
            "effective_healing_efficiency": eff_score,
            "mitigation_and_raid_buffs": mit_score,
            "dispel_mechanics_survival": disp_score,
        },
        breakdown,
        raw_penalty,
        mode_used,
        fell_back,
    )


def _score_tank_player(
    *,
    player: ResolvedPlayer,
    om_metric: object,
    mit_summary: object,
    int_summary: object,
    avoid_entry: object,
    prep_entry: object,
    smoothness: object,
    buff_result: BuffAnalysisResult | None,
    tank_rdps_peers: list[float],
    ot_count: int,
    death_count: int,
    effective_mode: BenchmarkMode,
    parse_ctx: GlobalParseContext | None,
) -> tuple[dict[str, float], list[ScoreBreakdownItem], float, BenchmarkMode, bool]:
    from app.core.analyzers.buffs import PrepAuditEntry
    from app.core.analyzers.mechanics import AvoidableBoardEntry, PlayerInterruptSummary
    from app.core.analyzers.mitigation import PlayerMitigationSummary
    from app.core.analyzers.tank import TankDamageSmoothness
    from app.core.engine.outer_marginal import PlayerMarginalMetrics

    breakdown: list[ScoreBreakdownItem] = []
    raw_penalty = 0.0
    mode_used: BenchmarkMode = effective_mode
    fell_back = False

    # 1. 团队增益与边际贡献（35%）
    rdps_val = om_metric.rdps if isinstance(om_metric, PlayerMarginalMetrics) else 0.0
    if effective_mode == "GLOBAL_KUNGFU":
        if (
            parse_ctx is not None
            and parse_ctx.sample_count >= GLOBAL_PARSE_MIN_SAMPLES
            and parse_ctx.rdps_parse is not None
        ):
            buff_score = _clamp(parse_ctx.rdps_parse)
        else:
            mode_used = "RAID_RELATIVE"
            fell_back = True
            buff_score = _normalize_raid_relative(rdps_val, tank_rdps_peers)
            breakdown.append(
                ScoreBreakdownItem(
                    dimension_key="raid_buffs_and_marginal",
                    reason="全站同心法坦克样本不足，已平滑回退至团内相对基准",
                    raw_metric=f"samples={parse_ctx.sample_count if parse_ctx else 0}",
                    score_impact=round(buff_score, 2),
                )
            )
    else:
        buff_score = _normalize_raid_relative(rdps_val, tank_rdps_peers)
    if buff_result and buff_result.target_debuff_uptimes:
        avg_debuff = sum(c.effective_uptime_pct for c in buff_result.target_debuff_uptimes) / len(
            buff_result.target_debuff_uptimes
        )
        buff_score = _clamp(0.7 * buff_score + 0.3 * avg_debuff)

    # 2. 仇恨控制与机制执行（30%）
    threat_score = 95.0
    if ot_count > 0:
        threat_score = _clamp(threat_score - ot_count * 25.0)
        pen = ot_count * 8.0
        raw_penalty += pen
        breakdown.append(
            ScoreBreakdownItem(
                dimension_key="threat_and_mechanics",
                reason=f"非换 T 窗口发生 OT 失控 {ot_count} 次（触发专项扣分）",
                raw_metric=f"ot_count={ot_count}",
                score_impact=-round(pen, 2),
            )
        )
    if isinstance(int_summary, PlayerInterruptSummary) and int_summary.success_count > 0:
        threat_score = _clamp(threat_score + min(5.0, int_summary.success_count * 2.5))

    # 3. 生存与承伤平滑度（25%）
    smooth_score = 90.0
    if isinstance(smoothness, TankDamageSmoothness):
        # CV 越低越平稳，CV > 1.0 时线性扣分
        smooth_score = _clamp(100.0 - max(0.0, smoothness.spike_index_cv - 0.5) * 20.0)
    if death_count > 0:
        smooth_score = _clamp(smooth_score - death_count * 25.0)
        raw_penalty += death_count * 5.0
    if (
        isinstance(mit_summary, PlayerMitigationSummary)
        and mit_summary.lifesaving_mitigation_count > 0
    ):
        smooth_score = _clamp(smooth_score + 5.0)

    # 4. 犯错控制与战前准备（10%）
    prep_score = 95.0
    if isinstance(avoid_entry, AvoidableBoardEntry) and avoid_entry.hit_count > 0:
        prep_score = _clamp(prep_score - avoid_entry.hit_count * 15.0)
    if isinstance(prep_entry, PrepAuditEntry) and prep_entry.formation_drop_count > 0:
        prep_score = _clamp(prep_score - prep_entry.formation_drop_count * 10.0)

    return (
        {
            "raid_buffs_and_marginal": buff_score,
            "threat_and_mechanics": threat_score,
            "survival_and_smoothness": smooth_score,
            "mechanics_and_prep": prep_score,
        },
        breakdown,
        raw_penalty,
        mode_used,
        fell_back,
    )
