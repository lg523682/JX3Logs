"""三层战斗报告体系引擎：灭团/拉脱主因自动归因、分 Boss 跨波次汇总与整本总体战报（纯内存核心层）。

严格对齐 docs/01_产品与技术架构开发总纲.md 第 3.12 节与 docs/03 第 2.4 节统计口径：
1. 严禁丢弃 WIPE / RESET_WIPE 拉脱波次，全部介入分析并生成客观中性的主因诊断；
2. 跨波次团队失误 / 首死 / 误开拉脱默认全波次累计（含灭团与拉脱，同时支持按需切换口径）；
3. 跨波次输出/治疗均值严格按有效战斗时长加权平均（杜绝 10 秒误开拉脱扭曲正常 DPS/HPS 均值）；
4. 全程文案保持绝对客观中性，严禁出现侮辱性词汇；支持传入 anon_name_map 输出零泄露匿名报告。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Literal

from app.core.analyzers.buffs import BuffAnalysisResult
from app.core.analyzers.death import DeathAnalysisResult
from app.core.analyzers.healing import HealingAnalysisResult
from app.core.analyzers.mechanics import MechanicsAnalysisResult
from app.core.analyzers.mitigation import MitigationAnalysisResult
from app.core.analyzers.scoring import FightScoringResult
from app.core.analyzers.tank import TankAnalysisResult
from app.core.engine.counterfactual import CounterfactualResult
from app.core.engine.outer_marginal import OuterMarginalResult
from app.core.metadata import PatchMetadata
from app.core.parser.types import ParsedFight, PullOutcome

WipeCauseCategory = Literal[
    "EARLY_PULL_RESET",
    "MECHANIC_FAILURE",
    "DEATH_CASCADE",
    "ENRAGE_DPS_SHORTFALL",
]

_WIPE_CAUSE_LABELS: dict[WipeCauseCategory, str] = {
    "EARLY_PULL_RESET": "误开拉脱 / 提前开怪",
    "MECHANIC_FAILURE": "关键机制失误灭团",
    "DEATH_CASCADE": "减员连锁灭团",
    "ENRAGE_DPS_SHORTFALL": "DPS 不足狂暴",
}

_MECHANIC_DEATH_TAGS = frozenset({"可规避伤害致死", "机制秒杀", "驱散超时"})
_DEFAULT_ENRAGE_HINT_MS = 420_000


def _format_mmss(duration_ms: int) -> str:
    total_s = max(0, duration_ms // 1000)
    minutes, seconds = divmod(total_s, 60)
    return f"{minutes:02d}:{seconds:02d}"


def _display_player(
    player_id: int | None,
    raw_name: str,
    anon_name_map: Mapping[int, str] | None,
) -> str:
    if anon_name_map is not None:
        if player_id is not None and player_id in anon_name_map:
            return anon_name_map[player_id]
        if raw_name:
            return "匿名侠士"
        return ""
    return raw_name


@dataclass(frozen=True, slots=True)
class WipeRootCause:
    """单次灭团或误开拉脱波次的结构化主因诊断。"""

    category: WipeCauseCategory
    label: str
    summary: str
    first_puller_id: int | None = None
    first_puller_name: str = ""
    first_death_player_id: int | None = None
    first_death_player_name: str = ""
    first_death_skill_id: int | None = None
    first_death_tags: tuple[str, ...] = ()
    missed_interrupt_count: int = 0
    wrong_dispel_count: int = 0
    boss_hp_left_pct: float = 100.0
    duration_ms: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "category": self.category,
            "label": self.label,
            "summary": self.summary,
            "first_puller_id": self.first_puller_id,
            "first_puller_name": self.first_puller_name,
            "first_death_player_id": self.first_death_player_id,
            "first_death_player_name": self.first_death_player_name,
            "first_death_skill_id": self.first_death_skill_id,
            "first_death_tags": list(self.first_death_tags),
            "missed_interrupt_count": self.missed_interrupt_count,
            "wrong_dispel_count": self.wrong_dispel_count,
            "boss_hp_left_pct": self.boss_hp_left_pct,
            "duration_ms": self.duration_ms,
        }


def diagnose_wipe_root_cause(
    fight: ParsedFight,
    *,
    death_result: DeathAnalysisResult | None = None,
    mechanics_result: MechanicsAnalysisResult | None = None,
    anon_name_map: Mapping[int, str] | None = None,
    enrage_hint_ms: int = _DEFAULT_ENRAGE_HINT_MS,
) -> WipeRootCause | None:
    """对 WIPE / RESET_WIPE 波次执行客观中性的主因自动归因；KILL 波次返回 None。"""
    if fight.pull_outcome == "KILL" or fight.is_kill:
        return None

    puller_display = _display_player(
        fight.first_puller_id,
        fight.first_puller_name,
        anon_name_map,
    )

    first_death = death_result.deaths[0] if (death_result and death_result.deaths) else None
    first_death_pid = first_death.player_id if first_death is not None else None
    first_death_name = (
        _display_player(first_death.player_id, first_death.player_name, anon_name_map)
        if first_death is not None
        else ""
    )
    first_death_skill_id = first_death.killing_skill_id if first_death is not None else None
    first_death_tags = first_death.diagnosis_tags if first_death is not None else ()

    missed_interrupts = len(mechanics_result.missed_interrupts) if mechanics_result else 0
    wrong_dispels = (
        sum(1 for d in mechanics_result.dispel_records if d.is_wrong_dispel)
        if mechanics_result
        else 0
    )

    # 1. 误开拉脱 / 提前开怪
    if fight.pull_outcome == "RESET_WIPE" or fight.is_reset_wipe:
        who = f"先手触发者 {puller_display}，" if puller_display else ""
        sec = fight.duration_ms / 1000.0
        summary = f"{who}开怪后 {sec:.1f}s 内拉脱重置（首领剩余血量 {fight.boss_hp_left_pct:.1f}%）"
        return WipeRootCause(
            category="EARLY_PULL_RESET",
            label=_WIPE_CAUSE_LABELS["EARLY_PULL_RESET"],
            summary=summary,
            first_puller_id=None if anon_name_map is not None else fight.first_puller_id,
            first_puller_name=puller_display,
            first_death_player_id=None if anon_name_map is not None else first_death_pid,
            first_death_player_name=first_death_name,
            first_death_skill_id=first_death_skill_id,
            first_death_tags=first_death_tags,
            missed_interrupt_count=missed_interrupts,
            wrong_dispel_count=wrong_dispels,
            boss_hp_left_pct=fight.boss_hp_left_pct,
            duration_ms=fight.duration_ms,
        )

    # 2. 关键机制失误灭团（漏断 / 误驱散 / 机制类首死）
    has_mech_death = bool(set(first_death_tags) & _MECHANIC_DEATH_TAGS)
    if missed_interrupts > 0 or wrong_dispels > 0 or has_mech_death:
        reasons: list[str] = []
        if missed_interrupts > 0:
            reasons.append(f"漏断 {missed_interrupts} 次")
        if wrong_dispels > 0:
            reasons.append(f"误驱散 {wrong_dispels} 次")
        if has_mech_death and first_death_name:
            tag_text = "、".join(first_death_tags)
            reasons.append(f"首死 {first_death_name}（{tag_text}）")
        summary = (
            f"关键机制失误引发灭团：{'；'.join(reasons)}（剩余血量 {fight.boss_hp_left_pct:.1f}%）"
        )
        return WipeRootCause(
            category="MECHANIC_FAILURE",
            label=_WIPE_CAUSE_LABELS["MECHANIC_FAILURE"],
            summary=summary,
            first_puller_id=None if anon_name_map is not None else fight.first_puller_id,
            first_puller_name=puller_display,
            first_death_player_id=None if anon_name_map is not None else first_death_pid,
            first_death_player_name=first_death_name,
            first_death_skill_id=first_death_skill_id,
            first_death_tags=first_death_tags,
            missed_interrupt_count=missed_interrupts,
            wrong_dispel_count=wrong_dispels,
            boss_hp_left_pct=fight.boss_hp_left_pct,
            duration_ms=fight.duration_ms,
        )

    # 3. 减员连锁灭团（非狂暴线前出现首死）
    if first_death is not None and fight.duration_ms < enrage_hint_ms:
        death_time_str = _format_mmss(first_death.death_time_ms)
        tags_str = "、".join(first_death_tags) if first_death_tags else "承伤阵亡"
        summary = (
            f"{death_time_str} 出现首死 {first_death_name}（{tags_str}），"
            f"后续引发减员连锁灭团（剩余血量 {fight.boss_hp_left_pct:.1f}%）"
        )
        return WipeRootCause(
            category="DEATH_CASCADE",
            label=_WIPE_CAUSE_LABELS["DEATH_CASCADE"],
            summary=summary,
            first_puller_id=None if anon_name_map is not None else fight.first_puller_id,
            first_puller_name=puller_display,
            first_death_player_id=None if anon_name_map is not None else first_death_pid,
            first_death_player_name=first_death_name,
            first_death_skill_id=first_death_skill_id,
            first_death_tags=first_death_tags,
            missed_interrupt_count=missed_interrupts,
            wrong_dispel_count=wrong_dispels,
            boss_hp_left_pct=fight.boss_hp_left_pct,
            duration_ms=fight.duration_ms,
        )

    # 4. DPS 不足狂暴 / 输出缺口
    summary = (
        f"战斗持续 {_format_mmss(fight.duration_ms)} 仍未击杀，"
        f"首领剩余血量 {fight.boss_hp_left_pct:.1f}%，存在输出缺口或触及狂暴线"
    )
    return WipeRootCause(
        category="ENRAGE_DPS_SHORTFALL",
        label=_WIPE_CAUSE_LABELS["ENRAGE_DPS_SHORTFALL"],
        summary=summary,
        first_puller_id=None if anon_name_map is not None else fight.first_puller_id,
        first_puller_name=puller_display,
        first_death_player_id=None if anon_name_map is not None else first_death_pid,
        first_death_player_name=first_death_name,
        first_death_skill_id=first_death_skill_id,
        first_death_tags=first_death_tags,
        missed_interrupt_count=missed_interrupts,
        wrong_dispel_count=wrong_dispels,
        boss_hp_left_pct=fight.boss_hp_left_pct,
        duration_ms=fight.duration_ms,
    )


@dataclass(frozen=True, slots=True)
class FightAnalysisBundle:
    """单波次战斗的完整分析结果聚合包（用于跨波次分 Boss 与整本总体聚合）。"""

    fight: ParsedFight
    cf_result: CounterfactualResult
    om_result: OuterMarginalResult
    death_result: DeathAnalysisResult | None = None
    healing_result: HealingAnalysisResult | None = None
    mitigation_result: MitigationAnalysisResult | None = None
    buff_result: BuffAnalysisResult | None = None
    mechanics_result: MechanicsAnalysisResult | None = None
    tank_result: TankAnalysisResult | None = None
    scoring_result: FightScoringResult | None = None
    wipe_root_cause: WipeRootCause | None = None


@dataclass(frozen=True, slots=True)
class PullTimelineCard:
    """分 Boss 时间轴单波次卡片摘要（覆盖击杀、灭团与拉脱）。"""

    sequence_index: int
    pull_number: int
    boss_index: int
    boss_name: str
    pull_outcome: PullOutcome
    is_kill: bool
    is_reset_wipe: bool
    duration_ms: int
    active_duration_ms: int
    boss_hp_left_pct: float
    max_phase_reached: str
    total_raid_dps: float
    first_puller_name: str
    wipe_root_cause: WipeRootCause | None
    top_contributor_name: str
    top_contributor_metric: str
    top_mistake_player_name: str
    top_mistake_metric: str


@dataclass(frozen=True, slots=True)
class AggregatedContributorEntry:
    """跨波次/整本「团队贡献大」总榜条目（输出与治疗均值严格按有效战斗时长加权）。"""

    player_key: str
    player_name: str
    kungfu_id: int
    role: str
    fights_participated: int
    weighted_duration_ms: int
    weighted_rdps: float
    weighted_ndps: float
    weighted_omdps: float
    weighted_ehps: float
    total_lifesaving_heals: int
    total_mitigated_dmg: float
    total_lifesaving_mitigations: int
    total_interrupts: int
    total_valid_dispels: int
    avg_weighted_score: float


@dataclass(frozen=True, slots=True)
class AggregatedMistakeEntry:
    """跨波次/整本「失误多（复盘重点关注）」总榜条目（默认含全部灭团与拉脱波次累计）。"""

    player_key: str
    player_name: str
    kungfu_id: int
    role: str
    fights_counted: int
    avoidable_hits: int
    avoidable_dmg: int
    first_death_count: int
    total_death_count: int
    early_pull_reset_count: int
    ot_count: int
    wrong_dispel_count: int
    total_issue_weight: float


@dataclass(frozen=True, slots=True)
class MvpSpotlight:
    """整本自动评选的客观数据 MVP 荣誉项。"""

    title: str
    player_name: str
    kungfu_id: int
    role: str
    reason: str


@dataclass(frozen=True, slots=True)
class BossSummaryReport:
    """第二层：分 Boss 分卷汇总战报（含全部击杀/灭团/拉脱波次与跨波次聚合）。"""

    boss_index: int
    boss_id: int
    boss_name: str
    is_killed: bool
    kill_count: int
    wipe_count: int
    reset_wipe_count: int
    total_pulls: int
    best_hp_left_pct: float
    fastest_kill_ms: int | None
    active_combat_ms: int
    wipe_and_reset_ms: int
    include_wipes: bool
    include_reset_wipes: bool
    pulls: tuple[PullTimelineCard, ...]
    contributor_board: tuple[AggregatedContributorEntry, ...]
    mistake_board: tuple[AggregatedMistakeEntry, ...]
    wipe_cause_counts: dict[str, int]


@dataclass(frozen=True, slots=True)
class BossOverviewCard:
    """整本总体战报中的老 1 ~ 老 N 一言过本卡片。"""

    boss_index: int
    boss_id: int
    boss_name: str
    is_killed: bool
    kill_count: int
    wipe_count: int
    reset_wipe_count: int
    best_hp_left_pct: float
    fastest_kill_ms: int | None
    status_note: str


@dataclass(frozen=True, slots=True)
class WholeRaidSummaryReport:
    """第一层：整本总体战斗报告（上传完成后默认落脚页数据与文字战报）。"""

    raid_id: int
    raid_name: str
    difficulty: str
    is_anonymous: bool
    include_wipes: bool
    include_reset_wipes: bool
    bosses_killed: int
    total_bosses: int
    progress_label: str
    total_pulls: int
    kill_pulls: int
    wipe_pulls: int
    reset_wipe_pulls: int
    total_elapsed_ms: int
    active_combat_ms: int
    wipe_and_reset_ms: int
    downtime_ms: int
    boss_cards: tuple[BossOverviewCard, ...]
    boss_summaries: tuple[BossSummaryReport, ...]
    contributor_board: tuple[AggregatedContributorEntry, ...]
    mistake_board: tuple[AggregatedMistakeEntry, ...]
    dps_mvp: MvpSpotlight | None
    healer_mvp: MvpSpotlight | None
    tank_mvp: MvpSpotlight | None
    overall_star: MvpSpotlight | None
    wipe_cause_counts: dict[str, int]
    headline: str
    one_sentence_summary: str
    full_text_report: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _filter_bundles(
    bundles: Sequence[FightAnalysisBundle],
    *,
    include_wipes: bool,
    include_reset_wipes: bool,
) -> list[FightAnalysisBundle]:
    selected: list[FightAnalysisBundle] = []
    for bundle in bundles:
        outcome = bundle.fight.pull_outcome
        if outcome == "KILL":
            selected.append(bundle)
        elif outcome == "RESET_WIPE":
            if include_reset_wipes:
                selected.append(bundle)
        else:
            if include_wipes:
                selected.append(bundle)
    return selected


class _PlayerAggBucket:
    """单名玩家跨波次统计累加桶（按有效时长加权均值 + 全波次失误累计）。"""

    def __init__(self, key: str, name: str, kungfu_id: int, role: str) -> None:
        self.key = key
        self.name = name
        self.kungfu_id = kungfu_id
        self.role = role
        self.fights_participated = 0
        self.weighted_duration_ms = 0
        self.rdps_ms_sum = 0.0
        self.ndps_ms_sum = 0.0
        self.omdps_ms_sum = 0.0
        self.ehps_ms_sum = 0.0
        self.score_ms_sum = 0.0
        self.score_weight_ms = 0
        self.lifesaving_heals = 0
        self.mitigated_dmg = 0.0
        self.lifesaving_mitigations = 0
        self.interrupts = 0
        self.valid_dispels = 0

        # 失误全波次累计
        self.avoidable_hits = 0
        self.avoidable_dmg = 0
        self.first_death_count = 0
        self.total_death_count = 0
        self.early_pull_reset_count = 0
        self.ot_count = 0
        self.wrong_dispel_count = 0


def _aggregate_boards(
    bundles: Sequence[FightAnalysisBundle],
    *,
    anon_name_map: Mapping[int, str] | None = None,
) -> tuple[tuple[AggregatedContributorEntry, ...], tuple[AggregatedMistakeEntry, ...]]:
    """按科学跨波次口径聚合贡献榜（有效时长加权）与失误榜（全波次累计）。"""
    buckets: dict[str, _PlayerAggBucket] = {}

    for bundle in bundles:
        fight = bundle.fight
        # 权重：使用有效战斗时长（最小 1000ms 防 0 除）；短时拉脱自然拥有极小权重，绝不拉偏均值
        eff_weight_ms = max(1_000, fight.active_duration_ms or fight.duration_ms)

        om_by_pid = {m.player_id: m for m in bundle.om_result.player_metrics}
        heal_by_pid = (
            {h.player_id: h for h in bundle.healing_result.healers}
            if bundle.healing_result is not None
            else {}
        )
        mit_by_pid = (
            {m.player_id: m for m in bundle.mitigation_result.provider_summaries}
            if bundle.mitigation_result is not None
            else {}
        )
        avoid_by_pid = (
            {a.player_id: a for a in bundle.mechanics_result.avoidable_board}
            if bundle.mechanics_result is not None
            else {}
        )
        intr_by_pid = (
            {i.player_id: i.success_count for i in bundle.mechanics_result.interrupt_summaries}
            if bundle.mechanics_result is not None
            else {}
        )
        disp_valid_by_pid = (
            {d.player_id: d.valid_dispel_count for d in bundle.mechanics_result.dispel_summaries}
            if bundle.mechanics_result is not None
            else {}
        )
        disp_wrong_by_pid = (
            {d.player_id: d.wrong_dispel_count for d in bundle.mechanics_result.dispel_summaries}
            if bundle.mechanics_result is not None
            else {}
        )
        first_death_pid = (
            bundle.death_result.deaths[0].player_id
            if bundle.death_result is not None and bundle.death_result.deaths
            else None
        )
        death_counts: dict[int, int] = defaultdict(int)
        if bundle.death_result is not None:
            for d in bundle.death_result.deaths:
                death_counts[d.player_id] += 1

        ot_counts_by_tank: dict[int, int] = defaultdict(int)
        if bundle.tank_result is not None:
            for ot in bundle.tank_result.ot_events:
                if ot.expected_tank_id is not None:
                    ot_counts_by_tank[ot.expected_tank_id] += 1

        for player in fight.players:
            display_name = _display_player(player.player_id, player.name, anon_name_map)
            # 匿名模式下使用稳定匿名标签作为聚合键；实名模式下使用角色名（跨场次一致）
            agg_key = display_name if anon_name_map is not None else player.name
            bucket = buckets.get(agg_key)
            if bucket is None:
                bucket = _PlayerAggBucket(
                    key=agg_key,
                    name=display_name,
                    kungfu_id=player.kungfu_id,
                    role=player.role,
                )
                buckets[agg_key] = bucket

            bucket.fights_participated += 1
            bucket.weighted_duration_ms += eff_weight_ms

            om_m = om_by_pid.get(player.player_id)
            if om_m is not None:
                bucket.rdps_ms_sum += om_m.rdps * eff_weight_ms
                bucket.ndps_ms_sum += om_m.ndps * eff_weight_ms
                bucket.omdps_ms_sum += om_m.omdps * eff_weight_ms

            heal_m = heal_by_pid.get(player.player_id)
            if heal_m is not None:
                bucket.ehps_ms_sum += heal_m.ehps * eff_weight_ms
                bucket.lifesaving_heals += heal_m.lifesaving_heal_count

            mit_m = mit_by_pid.get(player.player_id)
            if mit_m is not None:
                bucket.mitigated_dmg += mit_m.total_mitigated_dmg
                bucket.lifesaving_mitigations += mit_m.lifesaving_mitigation_count

            bucket.interrupts += intr_by_pid.get(player.player_id, 0)
            bucket.valid_dispels += disp_valid_by_pid.get(player.player_id, 0)

            if bundle.scoring_result is not None:
                card = bundle.scoring_result.scores_by_player.get(player.player_id)
                if card is not None:
                    bucket.score_ms_sum += card.total_score * eff_weight_ms
                    bucket.score_weight_ms += eff_weight_ms

            # 失误全波次累计（包含所有灭团与误开拉脱）
            avoid_m = avoid_by_pid.get(player.player_id)
            if avoid_m is not None:
                bucket.avoidable_hits += avoid_m.hit_count
                bucket.avoidable_dmg += avoid_m.total_damage

            if first_death_pid == player.player_id:
                bucket.first_death_count += 1
            bucket.total_death_count += death_counts.get(player.player_id, 0)

            if (
                fight.pull_outcome == "RESET_WIPE" or fight.is_reset_wipe
            ) and fight.first_puller_id == player.player_id:
                bucket.early_pull_reset_count += 1

            bucket.ot_count += ot_counts_by_tank.get(player.player_id, 0)
            bucket.wrong_dispel_count += disp_wrong_by_pid.get(player.player_id, 0)

    contributors: list[AggregatedContributorEntry] = []
    mistakes: list[AggregatedMistakeEntry] = []

    for b in buckets.values():
        denom = max(1, b.weighted_duration_ms)
        avg_score = round(b.score_ms_sum / b.score_weight_ms, 2) if b.score_weight_ms > 0 else 0.0
        contributors.append(
            AggregatedContributorEntry(
                player_key=b.key,
                player_name=b.name,
                kungfu_id=b.kungfu_id,
                role=b.role,
                fights_participated=b.fights_participated,
                weighted_duration_ms=b.weighted_duration_ms,
                weighted_rdps=round(b.rdps_ms_sum / denom, 2),
                weighted_ndps=round(b.ndps_ms_sum / denom, 2),
                weighted_omdps=round(b.omdps_ms_sum / denom, 2),
                weighted_ehps=round(b.ehps_ms_sum / denom, 2),
                total_lifesaving_heals=b.lifesaving_heals,
                total_mitigated_dmg=round(b.mitigated_dmg, 2),
                total_lifesaving_mitigations=b.lifesaving_mitigations,
                total_interrupts=b.interrupts,
                total_valid_dispels=b.valid_dispels,
                avg_weighted_score=avg_score,
            )
        )

        issue_weight = round(
            b.avoidable_hits * 2.0
            + b.first_death_count * 6.0
            + b.early_pull_reset_count * 5.0
            + b.ot_count * 5.0
            + b.wrong_dispel_count * 5.0
            + b.total_death_count * 1.0,
            2,
        )
        mistakes.append(
            AggregatedMistakeEntry(
                player_key=b.key,
                player_name=b.name,
                kungfu_id=b.kungfu_id,
                role=b.role,
                fights_counted=b.fights_participated,
                avoidable_hits=b.avoidable_hits,
                avoidable_dmg=b.avoidable_dmg,
                first_death_count=b.first_death_count,
                total_death_count=b.total_death_count,
                early_pull_reset_count=b.early_pull_reset_count,
                ot_count=b.ot_count,
                wrong_dispel_count=b.wrong_dispel_count,
                total_issue_weight=issue_weight,
            )
        )

    contributors.sort(
        key=lambda c: (c.avg_weighted_score, c.weighted_rdps, c.weighted_ehps),
        reverse=True,
    )
    mistakes.sort(
        key=lambda m: (
            m.total_issue_weight,
            m.first_death_count,
            m.early_pull_reset_count,
            m.avoidable_hits,
            m.avoidable_dmg,
        ),
        reverse=True,
    )
    return tuple(contributors), tuple(mistakes)


def _build_pull_card(
    seq_idx: int,
    bundle: FightAnalysisBundle,
    *,
    anon_name_map: Mapping[int, str] | None = None,
) -> PullTimelineCard:
    fight = bundle.fight
    if fight.pull_outcome == "KILL":
        cause: WipeRootCause | None = None
    elif anon_name_map is not None or bundle.wipe_root_cause is None:
        # 匿名模式下强制按 anon_name_map 重新生成归因，绝不复用实名 wipe_root_cause
        cause = diagnose_wipe_root_cause(
            fight,
            death_result=bundle.death_result,
            mechanics_result=bundle.mechanics_result,
            anon_name_map=anon_name_map,
        )
    else:
        cause = bundle.wipe_root_cause

    # 本把贡献第 1（优先取综合加权评分最高，否则取 rDPS 最高）
    top_contrib_name = ""
    top_contrib_metric = ""
    if bundle.scoring_result is not None and bundle.scoring_result.scores_by_player:
        best_card = max(
            bundle.scoring_result.scores_by_player.values(),
            key=lambda c: c.total_score,
        )
        top_contrib_name = _display_player(
            best_card.player_id, best_card.player_name, anon_name_map
        )
        top_contrib_metric = f"评分 {best_card.total_score:.1f} ({best_card.grade})"
    elif bundle.om_result.player_metrics:
        best_om = max(bundle.om_result.player_metrics, key=lambda m: m.rdps)
        top_contrib_name = _display_player(best_om.player_id, best_om.name, anon_name_map)
        top_contrib_metric = f"rDPS {best_om.rdps:,.0f}"

    # 本把失误第 1（先看误开拉脱触发者 / 可规避犯错 / 首死）
    top_mistake_name = ""
    top_mistake_metric = ""
    if (fight.pull_outcome == "RESET_WIPE" or fight.is_reset_wipe) and fight.first_puller_name:
        top_mistake_name = _display_player(
            fight.first_puller_id, fight.first_puller_name, anon_name_map
        )
        top_mistake_metric = "先手触发拉脱"
    elif bundle.mechanics_result is not None and bundle.mechanics_result.avoidable_board:
        top_av = bundle.mechanics_result.avoidable_board[0]
        top_mistake_name = _display_player(top_av.player_id, top_av.player_name, anon_name_map)
        top_mistake_metric = f"可规避中招 {top_av.hit_count} 次"
    elif bundle.death_result is not None and bundle.death_result.deaths:
        fd = bundle.death_result.deaths[0]
        top_mistake_name = _display_player(fd.player_id, fd.player_name, anon_name_map)
        top_mistake_metric = "本把首死"

    return PullTimelineCard(
        sequence_index=seq_idx,
        pull_number=fight.pull_number,
        boss_index=fight.boss_index,
        boss_name=fight.boss_name,
        pull_outcome=fight.pull_outcome,
        is_kill=fight.is_kill,
        is_reset_wipe=fight.is_reset_wipe,
        duration_ms=fight.duration_ms,
        active_duration_ms=fight.active_duration_ms,
        boss_hp_left_pct=fight.boss_hp_left_pct,
        max_phase_reached=fight.max_phase_reached,
        total_raid_dps=round(bundle.cf_result.total_raid_dps, 2),
        first_puller_name=_display_player(
            fight.first_puller_id, fight.first_puller_name, anon_name_map
        ),
        wipe_root_cause=cause,
        top_contributor_name=top_contrib_name,
        top_contributor_metric=top_contrib_metric,
        top_mistake_player_name=top_mistake_name,
        top_mistake_metric=top_mistake_metric,
    )


def build_boss_summary(
    bundles: Sequence[FightAnalysisBundle],
    *,
    include_wipes: bool = True,
    include_reset_wipes: bool = True,
    anon_name_map: Mapping[int, str] | None = None,
) -> BossSummaryReport:
    """生成第二层「分 Boss 分卷汇总战报」（全波次时间轴 + 时长加权贡献 + 累计失误）。"""
    if not bundles:
        raise ValueError("build_boss_summary 至少需要 1 场战斗分析包")

    ordered = sorted(bundles, key=lambda b: (b.fight.started_unix_ts, b.fight.pull_number))
    head = ordered[0].fight

    kill_bundles = [b for b in ordered if b.fight.pull_outcome == "KILL"]
    reset_bundles = [b for b in ordered if b.fight.pull_outcome == "RESET_WIPE"]
    wipe_bundles = [b for b in ordered if b.fight.pull_outcome == "WIPE"]

    best_hp = (
        0.0 if kill_bundles else min((b.fight.boss_hp_left_pct for b in ordered), default=100.0)
    )
    fastest_kill = min((b.fight.duration_ms for b in kill_bundles), default=None)

    active_combat_ms = sum(b.fight.active_duration_ms or b.fight.duration_ms for b in kill_bundles)
    wipe_and_reset_ms = sum(b.fight.duration_ms for b in wipe_bundles) + sum(
        b.fight.duration_ms for b in reset_bundles
    )

    pull_cards: list[PullTimelineCard] = []
    cause_counts: dict[str, int] = defaultdict(int)
    for idx, b in enumerate(ordered, start=1):
        card = _build_pull_card(idx, b, anon_name_map=anon_name_map)
        pull_cards.append(card)
        if card.wipe_root_cause is not None:
            cause_counts[card.wipe_root_cause.label] += 1

    filtered = _filter_bundles(
        ordered,
        include_wipes=include_wipes,
        include_reset_wipes=include_reset_wipes,
    )
    contributors, mistakes = _aggregate_boards(filtered, anon_name_map=anon_name_map)

    return BossSummaryReport(
        boss_index=head.boss_index,
        boss_id=head.boss_id,
        boss_name=head.boss_name,
        is_killed=bool(kill_bundles),
        kill_count=len(kill_bundles),
        wipe_count=len(wipe_bundles),
        reset_wipe_count=len(reset_bundles),
        total_pulls=len(ordered),
        best_hp_left_pct=round(best_hp, 2),
        fastest_kill_ms=fastest_kill,
        active_combat_ms=active_combat_ms,
        wipe_and_reset_ms=wipe_and_reset_ms,
        include_wipes=include_wipes,
        include_reset_wipes=include_reset_wipes,
        pulls=tuple(pull_cards),
        contributor_board=contributors,
        mistake_board=mistakes,
        wipe_cause_counts=dict(cause_counts),
    )


def _pick_mvp(
    entries: Sequence[AggregatedContributorEntry],
    *,
    role: str | None,
    title: str,
) -> MvpSpotlight | None:
    candidates = [e for e in entries if role is None or e.role == role]
    if not candidates:
        return None
    if role == "DPS":
        top = max(candidates, key=lambda c: (c.avg_weighted_score, c.weighted_rdps))
        reason = (
            f"加权均分 {top.avg_weighted_score:.1f} · "
            f"时长加权 rDPS {top.weighted_rdps:,.0f} / omDPS {top.weighted_omdps:,.0f}"
        )
    elif role == "HEALER":
        top = max(
            candidates,
            key=lambda c: (c.avg_weighted_score, c.weighted_ehps, c.total_lifesaving_heals),
        )
        reason = (
            f"加权均分 {top.avg_weighted_score:.1f} · "
            f"时长加权 eHPS {top.weighted_ehps:,.0f} · 救命治疗 {top.total_lifesaving_heals} 次"
        )
    elif role == "TANK":
        top = max(
            candidates,
            key=lambda c: (c.avg_weighted_score, c.total_mitigated_dmg, c.weighted_omdps),
        )
        reason = (
            f"加权均分 {top.avg_weighted_score:.1f} · "
            f"团队减伤 {top.total_mitigated_dmg:,.0f} · 打断 {top.total_interrupts} 次"
        )
    else:
        top = max(
            candidates,
            key=lambda c: (c.avg_weighted_score, c.weighted_omdps, c.weighted_rdps),
        )
        reason = (
            f"综合加权均分 {top.avg_weighted_score:.1f} · "
            f"参与 {top.fights_participated} 波次表现稳定"
        )

    return MvpSpotlight(
        title=title,
        player_name=top.player_name,
        kungfu_id=top.kungfu_id,
        role=top.role,
        reason=reason,
    )


def build_whole_raid_summary(
    bundles: Sequence[FightAnalysisBundle],
    *,
    metadata: PatchMetadata | None = None,
    include_wipes: bool = True,
    include_reset_wipes: bool = True,
    anon_name_map: Mapping[int, str] | None = None,
) -> WholeRaidSummaryReport:
    """生成第一层「整本总体战斗报告」（总览、耗时拆解、贡献/失误总榜、MVP 与中性文字战报）。"""
    if not bundles:
        raise ValueError("build_whole_raid_summary 至少需要 1 场战斗分析包")

    ordered = sorted(bundles, key=lambda b: (b.fight.started_unix_ts, b.fight.boss_index))
    first_fight = ordered[0].fight

    # 识别该副本总首领数
    total_bosses = len({b.fight.boss_index for b in ordered})
    if metadata is not None:
        for raid in metadata.raid_registry.raids:
            if raid.raid_id == first_fight.raid_id:
                total_bosses = len(raid.bosses)
                break

    # 按首领序号分组构建第二层分 Boss 汇总
    by_boss: dict[int, list[FightAnalysisBundle]] = defaultdict(list)
    for b in ordered:
        by_boss[b.fight.boss_index].append(b)

    boss_summaries: list[BossSummaryReport] = []
    boss_cards: list[BossOverviewCard] = []
    total_cause_counts: dict[str, int] = defaultdict(int)

    for boss_idx in sorted(by_boss.keys()):
        bs = build_boss_summary(
            by_boss[boss_idx],
            include_wipes=include_wipes,
            include_reset_wipes=include_reset_wipes,
            anon_name_map=anon_name_map,
        )
        boss_summaries.append(bs)
        for label, cnt in bs.wipe_cause_counts.items():
            total_cause_counts[label] += cnt

        if bs.is_killed and bs.fastest_kill_ms is not None:
            status_note = (
                f"击杀 {_format_mmss(bs.fastest_kill_ms)}"
                f"（灭团 {bs.wipe_count} / 拉脱 {bs.reset_wipe_count}）"
            )
        else:
            status_note = (
                f"最佳 {bs.best_hp_left_pct:.1f}%"
                f"（灭团 {bs.wipe_count} / 拉脱 {bs.reset_wipe_count}）"
            )

        boss_cards.append(
            BossOverviewCard(
                boss_index=bs.boss_index,
                boss_id=bs.boss_id,
                boss_name=bs.boss_name,
                is_killed=bs.is_killed,
                kill_count=bs.kill_count,
                wipe_count=bs.wipe_count,
                reset_wipe_count=bs.reset_wipe_count,
                best_hp_left_pct=bs.best_hp_left_pct,
                fastest_kill_ms=bs.fastest_kill_ms,
                status_note=status_note,
            )
        )

    bosses_killed = sum(1 for bs in boss_summaries if bs.is_killed)
    progress_label = (
        f"{bosses_killed}/{total_bosses} 全通"
        if bosses_killed >= total_bosses and total_bosses > 0
        else f"{bosses_killed}/{total_bosses} 开荒中"
    )

    kill_pulls = sum(bs.kill_count for bs in boss_summaries)
    wipe_pulls = sum(bs.wipe_count for bs in boss_summaries)
    reset_wipe_pulls = sum(bs.reset_wipe_count for bs in boss_summaries)
    total_pulls = len(ordered)

    active_combat_ms = sum(bs.active_combat_ms for bs in boss_summaries)
    wipe_and_reset_ms = sum(bs.wipe_and_reset_ms for bs in boss_summaries)
    combat_total_ms = sum(b.fight.duration_ms for b in ordered)

    earliest_start_ms = min(b.fight.started_unix_ts * 1000 for b in ordered)
    latest_end_ms = max(b.fight.started_unix_ts * 1000 + b.fight.duration_ms for b in ordered)
    total_elapsed_ms = max(combat_total_ms, latest_end_ms - earliest_start_ms)
    downtime_ms = max(0, total_elapsed_ms - combat_total_ms)

    # 按所选口径聚合整本贡献榜与失误榜
    filtered = _filter_bundles(
        ordered,
        include_wipes=include_wipes,
        include_reset_wipes=include_reset_wipes,
    )
    contributor_board, mistake_board = _aggregate_boards(
        filtered,
        anon_name_map=anon_name_map,
    )

    dps_mvp = _pick_mvp(contributor_board, role="DPS", title="整本 DPS MVP")
    healer_mvp = _pick_mvp(contributor_board, role="HEALER", title="整本治疗 MVP")
    tank_mvp = _pick_mvp(contributor_board, role="TANK", title="整本坦克 MVP")
    overall_star = _pick_mvp(contributor_board, role=None, title="全团团队贡献之星")

    headline = (
        f"【JX3Logs 整本复盘】{first_fight.raid_name} · {progress_label} | "
        f"总波次 {total_pulls}（击杀 {kill_pulls} / 灭团 {wipe_pulls} / 拉脱 {reset_wipe_pulls}）"
    )

    hardest_boss = max(
        boss_summaries,
        key=lambda bs: (bs.wipe_count + bs.reset_wipe_count, not bs.is_killed),
    )
    hardest_note = (
        f"主要卡点为老{hardest_boss.boss_index} {hardest_boss.boss_name}"
        f"（灭团 {hardest_boss.wipe_count} 次、拉脱 {hardest_boss.reset_wipe_count} 次）"
        if (hardest_boss.wipe_count + hardest_boss.reset_wipe_count) > 0
        else "各首领推进顺畅，无明显卡点"
    )
    elapsed_str = _format_mmss(total_elapsed_ms)
    active_str = _format_mmss(active_combat_ms)
    wipe_str = _format_mmss(wipe_and_reset_ms)
    one_sentence_summary = (
        f"本次 {first_fight.raid_name} 进度 {progress_label}，总历时 {elapsed_str}"
        f"（有效战斗 {active_str} / 灭团拉脱 {wipe_str}），"
        f"{hardest_note}。"
    )

    # 拼装适配 QQ / YY / KOOK 复制的中性文字战报
    lines: list[str] = [headline, one_sentence_summary, ""]
    lines.append("【老 1 ~ 老 N 进度一览】")
    for card in boss_cards:
        lines.append(f"  - 老{card.boss_index} {card.boss_name}：{card.status_note}")

    lines.append("")
    lines.append("【整本团队贡献 MVP（时长加权）】")
    for spotlight in (dps_mvp, healer_mvp, tank_mvp):
        if spotlight is not None:
            lines.append(f"  - {spotlight.title}：{spotlight.player_name}（{spotlight.reason}）")

    lines.append("")
    lines.append("【整本复盘重点关注 Top3（含灭团与拉脱波次累计）】")
    top_issues = [m for m in mistake_board if m.total_issue_weight > 0][:3]
    if top_issues:
        for idx, item in enumerate(top_issues, start=1):
            lines.append(
                f"  {idx}. {item.player_name}：可规避中招 {item.avoidable_hits} 次 / "
                f"首死 {item.first_death_count} 次 / 误开拉脱 {item.early_pull_reset_count} 次 / "
                f"OT {item.ot_count} 次 / 误驱散 {item.wrong_dispel_count} 次"
            )
    else:
        lines.append("  全员机制执行良好，无显著失误记录。")

    if total_cause_counts:
        lines.append("")
        lines.append("【灭团与拉脱主因统计】")
        for label, cnt in sorted(total_cause_counts.items(), key=lambda kv: kv[1], reverse=True):
            lines.append(f"  - {label}：{cnt} 次")

    return WholeRaidSummaryReport(
        raid_id=first_fight.raid_id,
        raid_name=first_fight.raid_name,
        difficulty=first_fight.difficulty,
        is_anonymous=anon_name_map is not None,
        include_wipes=include_wipes,
        include_reset_wipes=include_reset_wipes,
        bosses_killed=bosses_killed,
        total_bosses=total_bosses,
        progress_label=progress_label,
        total_pulls=total_pulls,
        kill_pulls=kill_pulls,
        wipe_pulls=wipe_pulls,
        reset_wipe_pulls=reset_wipe_pulls,
        total_elapsed_ms=total_elapsed_ms,
        active_combat_ms=active_combat_ms,
        wipe_and_reset_ms=wipe_and_reset_ms,
        downtime_ms=downtime_ms,
        boss_cards=tuple(boss_cards),
        boss_summaries=tuple(boss_summaries),
        contributor_board=contributor_board,
        mistake_board=mistake_board,
        dps_mvp=dps_mvp,
        healer_mvp=healer_mvp,
        tank_mvp=tank_mvp,
        overall_star=overall_star,
        wipe_cause_counts=dict(total_cause_counts),
        headline=headline,
        one_sentence_summary=one_sentence_summary,
        full_text_report="\n".join(lines),
    )
