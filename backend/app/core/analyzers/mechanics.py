"""团长机制与执行力分析器（犯错榜/转火延迟/打断/驱散，纯内存核心层）。

合规要求：
- 所有文案、扣分模板与告警标签严格保持客观中性，严禁出现侮辱性词汇。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import polars as pl

from app.core.metadata import PatchMetadata
from app.core.parser.types import CanonicalEventType, EventFlags, ResolvedPlayer

_EVT_DAMAGE = int(CanonicalEventType.DAMAGE)
_EVT_BUFF_ADD = int(CanonicalEventType.BUFF_ADD)
_EVT_BUFF_REFRESH = int(CanonicalEventType.BUFF_REFRESH)
_EVT_BUFF_REMOVE = int(CanonicalEventType.BUFF_REMOVE)
_EVT_CAST_START = int(CanonicalEventType.CAST_START)
_EVT_CAST_SUCCESS = int(CanonicalEventType.CAST_SUCCESS)
_EVT_CAST_INTERRUPT = int(CanonicalEventType.CAST_INTERRUPT)
_EVT_DEATH = int(CanonicalEventType.DEATH)
_EVT_UNIT_SPAWN = int(CanonicalEventType.UNIT_SPAWN)
_FLAG_IS_AVOIDABLE = int(EventFlags.IS_AVOIDABLE)


@dataclass(frozen=True, slots=True)
class AvoidableBoardEntry:
    """可规避伤害犯错榜单个成员条目。"""

    player_id: int
    player_name: str
    kungfu_id: int
    role: str
    hit_count: int
    total_damage: int
    caused_death_count: int
    hits_by_skill: dict[int, int]
    penalty_points: float


@dataclass(frozen=True, slots=True)
class PriorityAddPlayerStat:
    """单个 DPS 对某波次优先转火目标的响应延迟与有效伤占比。"""

    player_id: int
    player_name: str
    range_type: str  # "MELEE" | "RANGED"
    first_hit_ts_ms: int
    response_delay_ms: int
    grace_ms: int
    over_grace_ms: int
    effective_damage: int
    damage_share: float


@dataclass(frozen=True, slots=True)
class PriorityAddWave:
    """单只优先转火小怪的生命周期与全员转火表现。"""

    add_runtime_id: int
    npc_template_id: int
    add_name: str
    spawn_ts_ms: int
    attackable_ts_ms: int
    death_ts_ms: int | None
    total_damage: int
    player_stats: tuple[PriorityAddPlayerStat, ...]


@dataclass(frozen=True, slots=True)
class InterruptRecord:
    """单次成功打断记录。"""

    ts_ms: int
    skill_id: int
    interrupter_id: int
    interrupter_name: str
    reaction_delay_ms: int
    remaining_margin_ms: int


@dataclass(frozen=True, slots=True)
class MissedInterruptAlert:
    """漏断告警记录。"""

    cast_start_ts_ms: int
    skill_id: int
    source_id: int


@dataclass(frozen=True, slots=True)
class PlayerInterruptSummary:
    """按玩家聚合的打断明细。"""

    player_id: int
    player_name: str
    success_count: int
    avg_reaction_delay_ms: float


@dataclass(frozen=True, slots=True)
class DispelRecord:
    """单次驱散事件记录（含正常驱散与误驱散告警）。"""

    ts_ms: int
    buff_id: int
    buff_name: str
    dispeller_id: int
    dispeller_name: str
    target_id: int
    target_name: str
    response_delay_ms: int
    is_wrong_dispel: bool


@dataclass(frozen=True, slots=True)
class PlayerDispelSummary:
    """按玩家聚合的驱散统计。"""

    player_id: int
    player_name: str
    valid_dispel_count: int
    wrong_dispel_count: int
    avg_response_delay_ms: float
    targets_distribution: dict[int, int]


@dataclass(frozen=True, slots=True)
class MechanicsAnalysisResult:
    """团长机制与执行力分析汇总结果。"""

    avoidable_board: tuple[AvoidableBoardEntry, ...]
    priority_add_waves: tuple[PriorityAddWave, ...]
    interrupt_records: tuple[InterruptRecord, ...]
    missed_interrupts: tuple[MissedInterruptAlert, ...]
    interrupt_summaries: tuple[PlayerInterruptSummary, ...]
    dispel_records: tuple[DispelRecord, ...]
    dispel_summaries: tuple[PlayerDispelSummary, ...]
    penalty_summary_text: str


DEFAULT_SEVERITY_PENALTIES: dict[str, float] = {
    "LOW": 1.0,
    "MEDIUM": 2.0,
    "HIGH": 3.0,
    "FATAL": 5.0,
}


def format_penalty_summary_text(
    board: Sequence[AvoidableBoardEntry],
    *,
    unit_label: str = "分",
    name_map: Mapping[int, str] | None = None,
) -> str:
    """按中性客观模板导出团长复盘/扣分辅助汇总文本（支持匿名映射）。"""
    active = [entry for entry in board if entry.hit_count > 0]
    if not active:
        return "【机制复盘汇总】本场全员零可规避技能命中，机制规避表现良好。"

    lines = ["【机制复盘与可规避伤害汇总】"]
    for idx, entry in enumerate(active, start=1):
        display_name = (
            name_map.get(entry.player_id, entry.player_name) if name_map else entry.player_name
        )
        death_note = (
            f"（关联阵亡 {entry.caused_death_count} 次）" if entry.caused_death_count > 0 else ""
        )
        lines.append(
            f"{idx}. {display_name}：命中 {entry.hit_count} 次，承伤 {entry.total_damage:,}，"
            f"建议记分 {entry.penalty_points:.1f}{unit_label}{death_note}"
        )
    return "\n".join(lines)


def analyze_mechanics(
    events: pl.DataFrame,
    players: Sequence[ResolvedPlayer],
    metadata: PatchMetadata,
    *,
    boss_id: int,
    fight_duration_ms: int,
    start_ms: int | None = None,
    end_ms: int | None = None,
    skill_penalty_weights: Mapping[int, float] | None = None,
    default_cast_duration_ms: int = 3_000,
) -> MechanicsAnalysisResult:
    """执行机制犯错榜、优先转火延迟、打断与驱散全维度分析。"""
    eff_start = 0 if start_ms is None else max(0, start_ms)
    eff_end = fight_duration_ms if end_ms is None else max(eff_start, end_ms)

    if events.height == 0 or not players:
        return MechanicsAnalysisResult(
            avoidable_board=(),
            priority_add_waves=(),
            interrupt_records=(),
            missed_interrupts=(),
            interrupt_summaries=(),
            dispel_records=(),
            dispel_summaries=(),
            penalty_summary_text=format_penalty_summary_text(()),
        )

    player_by_id = {p.player_id: p for p in players}
    player_ids = set(player_by_id.keys())
    encounter = metadata.get_encounter(boss_id)

    avoidable_rules = (
        {r.skill_id: r for r in encounter.avoidable_skills} if encounter is not None else {}
    )
    priority_add_rules = (
        {r.npc_template_id: r for r in encounter.priority_adds} if encounter is not None else {}
    )
    interrupt_skill_ids = (
        frozenset(encounter.interrupt_skills) if encounter is not None else frozenset()
    )
    dispel_rules = {r.buff_id: r for r in encounter.dispel_debuffs} if encounter is not None else {}
    invuln_buff_ids = frozenset(encounter.invuln_buff_ids) if encounter is not None else frozenset()

    ts_list = events["ts_ms"].to_list()
    etypes = events["event_type"].to_list()
    sources = events["source_id"].to_list()
    targets = events["target_id"].to_list()
    skills = events["skill_id"].to_list()
    flags_list = events["flags"].to_list()
    raw_vals = events["raw_val"].to_list()
    eff_vals = events["eff_val"].to_list()

    # 预先提取每位玩家死亡时刻（用于判定可规避伤害致死关联：5s 内阵亡）
    death_times_by_player: dict[int, list[int]] = defaultdict(list)
    for idx in range(events.height):
        if int(etypes[idx]) == _EVT_DEATH and int(targets[idx]) in player_ids:
            death_times_by_player[int(targets[idx])].append(int(ts_list[idx]))

    # 1. 可规避伤害统计
    avoid_hits: dict[int, int] = defaultdict(int)
    avoid_dmg: dict[int, int] = defaultdict(int)
    avoid_deaths: dict[int, int] = defaultdict(int)
    avoid_by_skill: dict[int, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    avoid_points: dict[int, float] = defaultdict(float)

    # 2. 优先转火目标跟踪：add_runtime_id -> (template_id, spawn_ts, attackable_ts, death_ts)
    add_meta: dict[int, list[int | None]] = {}
    add_first_hit: dict[int, dict[int, int]] = defaultdict(dict)
    add_dmg_by_player: dict[int, dict[int, int]] = defaultdict(lambda: defaultdict(int))

    # 3. 打断跟踪：open_cast[(source_id, skill_id)] = cast_start_ts
    open_casts: dict[tuple[int, int], int] = {}
    interrupt_records: list[InterruptRecord] = []
    missed_interrupts: list[MissedInterruptAlert] = []
    interrupter_delays: dict[int, list[int]] = defaultdict(list)

    # 4. 驱散跟踪：open_debuff[(target_id, buff_id)] = attach_ts
    open_debuffs: dict[tuple[int, int], int] = {}
    dispel_records: list[DispelRecord] = []
    dispeller_valid_delays: dict[int, list[int]] = defaultdict(list)
    dispeller_wrong_cnt: dict[int, int] = defaultdict(int)
    dispeller_targets: dict[int, dict[int, int]] = defaultdict(lambda: defaultdict(int))

    for idx in range(events.height):
        ts = int(ts_list[idx])
        if ts > eff_end:
            break
        et = int(etypes[idx])
        src = int(sources[idx])
        tgt = int(targets[idx])
        sk = int(skills[idx])

        # 转火目标入场追踪（UNIT_SPAWN: raw_source_id=runtime_id, target_id=template_id）
        if et == _EVT_UNIT_SPAWN and tgt in priority_add_rules:
            add_runtime_id = int(events["raw_source_id"][idx])
            add_meta[add_runtime_id] = [tgt, ts, ts, None]
            continue

        # 维护小怪解除无敌时刻与驱散 Debuff 挂载/移除
        if et in (_EVT_BUFF_ADD, _EVT_BUFF_REFRESH, _EVT_BUFF_REMOVE):
            if et == _EVT_BUFF_REMOVE and tgt in add_meta and sk in invuln_buff_ids:
                add_meta[tgt][2] = ts
            if tgt in player_ids and sk in dispel_rules:
                d_key = (tgt, sk)
                if et == _EVT_BUFF_REMOVE:
                    attach_ts = open_debuffs.pop(d_key, None)
                    # 仅当移除源为玩家且在时间窗内记为一次主动驱散
                    if attach_ts is not None and src in player_ids and ts >= eff_start:
                        rule = dispel_rules[sk]
                        delay = max(0, ts - attach_ts)
                        is_wrong = rule.forbid_dispel
                        dispel_records.append(
                            DispelRecord(
                                ts_ms=ts,
                                buff_id=sk,
                                buff_name=rule.name,
                                dispeller_id=src,
                                dispeller_name=player_by_id[src].name,
                                target_id=tgt,
                                target_name=player_by_id[tgt].name,
                                response_delay_ms=delay,
                                is_wrong_dispel=is_wrong,
                            )
                        )
                        if is_wrong:
                            dispeller_wrong_cnt[src] += 1
                        else:
                            dispeller_valid_delays[src].append(delay)
                            dispeller_targets[src][tgt] += 1
                else:
                    open_debuffs.setdefault(d_key, ts)
            continue

        if et == _EVT_DEATH:
            if tgt in add_meta:
                add_meta[tgt][3] = ts
            if tgt in player_ids:
                for key in [k for k in open_debuffs if k[0] == tgt]:
                    open_debuffs.pop(key, None)
            continue

        if ts < eff_start:
            continue

        # 打断监控
        if et == _EVT_CAST_START and src not in player_ids and sk in interrupt_skill_ids:
            open_casts[(src, sk)] = ts
            continue
        if et == _EVT_CAST_INTERRUPT and sk in interrupt_skill_ids:
            cast_key = (tgt, sk)
            cast_ts = open_casts.pop(cast_key, None)
            delay = (
                int(raw_vals[idx])
                if int(raw_vals[idx]) > 0
                else (max(0, ts - cast_ts) if cast_ts is not None else 0)
            )
            margin = max(0, default_cast_duration_ms - delay)
            interrupter_name = player_by_id[src].name if src in player_by_id else f"Entity#{src}"
            interrupt_records.append(
                InterruptRecord(
                    ts_ms=ts,
                    skill_id=sk,
                    interrupter_id=src,
                    interrupter_name=interrupter_name,
                    reaction_delay_ms=delay,
                    remaining_margin_ms=margin,
                )
            )
            if src in player_ids:
                interrupter_delays[src].append(delay)
            continue
        if et == _EVT_CAST_SUCCESS and src not in player_ids and sk in interrupt_skill_ids:
            cast_ts = open_casts.pop((src, sk), None)
            if cast_ts is not None:
                missed_interrupts.append(
                    MissedInterruptAlert(cast_start_ts_ms=cast_ts, skill_id=sk, source_id=src)
                )
            continue

        if et != _EVT_DAMAGE:
            continue

        eff_d = max(0, int(eff_vals[idx]))
        # 若可打断技能直接产生了 Boss 对玩家伤害结算，判定为漏断
        if src not in player_ids and tgt in player_ids and (src, sk) in open_casts:
            cast_ts = open_casts.pop((src, sk))
            missed_interrupts.append(
                MissedInterruptAlert(cast_start_ts_ms=cast_ts, skill_id=sk, source_id=src)
            )

        # 可规避伤害统计
        if tgt in player_ids and (
            bool(int(flags_list[idx]) & _FLAG_IS_AVOIDABLE) or sk in avoidable_rules
        ):
            avoid_hits[tgt] += 1
            avoid_dmg[tgt] += eff_d
            avoid_by_skill[tgt][sk] += 1
            if skill_penalty_weights and sk in skill_penalty_weights:
                pts = float(skill_penalty_weights[sk])
            elif sk in avoidable_rules:
                pts = DEFAULT_SEVERITY_PENALTIES.get(avoidable_rules[sk].severity, 2.0)
            else:
                pts = 2.0
            avoid_points[tgt] += pts

            if any(ts <= d_ts <= ts + 5_000 for d_ts in death_times_by_player.get(tgt, ())):
                avoid_deaths[tgt] += 1

        # 优先转火伤害追踪
        if src in player_ids and tgt in add_meta and eff_d > 0:
            if src not in add_first_hit[tgt]:
                add_first_hit[tgt][src] = ts
            add_dmg_by_player[tgt][src] += eff_d

    # 构建可规避犯错榜（按扣分与承伤降序）
    board_entries: list[AvoidableBoardEntry] = []
    for pid in sorted(avoid_hits.keys()):
        p = player_by_id[pid]
        board_entries.append(
            AvoidableBoardEntry(
                player_id=pid,
                player_name=p.name,
                kungfu_id=p.kungfu_id,
                role=p.role,
                hit_count=avoid_hits[pid],
                total_damage=avoid_dmg[pid],
                caused_death_count=avoid_deaths[pid],
                hits_by_skill=dict(avoid_by_skill[pid]),
                penalty_points=round(avoid_points[pid], 2),
            )
        )
    board_entries.sort(key=lambda e: (e.penalty_points, e.total_damage), reverse=True)

    # 构建优先转火波次统计
    add_waves: list[PriorityAddWave] = []
    for add_id, meta_vals in sorted(add_meta.items(), key=lambda kv: int(kv[1][1] or 0)):
        tpl_id = int(meta_vals[0] or 0)
        spawn_ts = int(meta_vals[1] or 0)
        attackable_ts = int(meta_vals[2] or spawn_ts)
        death_ts = meta_vals[3]
        add_rule = priority_add_rules[tpl_id]
        dmg_map = add_dmg_by_player.get(add_id, {})
        total_add_dmg = sum(dmg_map.values())

        p_stats: list[PriorityAddPlayerStat] = []
        for pid, dmg_val in sorted(dmg_map.items(), key=lambda kv: kv[1], reverse=True):
            p = player_by_id[pid]
            kf = metadata.get_kungfu(p.kungfu_id)
            range_type = kf.range_type if kf is not None else "RANGED"
            grace = add_rule.melee_grace_ms if range_type == "MELEE" else add_rule.ranged_grace_ms
            first_ts = add_first_hit[add_id][pid]
            delay = max(0, first_ts - attackable_ts)
            p_stats.append(
                PriorityAddPlayerStat(
                    player_id=pid,
                    player_name=p.name,
                    range_type=range_type,
                    first_hit_ts_ms=first_ts,
                    response_delay_ms=delay,
                    grace_ms=grace,
                    over_grace_ms=max(0, delay - grace),
                    effective_damage=dmg_val,
                    damage_share=round(dmg_val / total_add_dmg, 4) if total_add_dmg > 0 else 0.0,
                )
            )
        add_waves.append(
            PriorityAddWave(
                add_runtime_id=add_id,
                npc_template_id=tpl_id,
                add_name=add_rule.name,
                spawn_ts_ms=spawn_ts,
                attackable_ts_ms=attackable_ts,
                death_ts_ms=death_ts,
                total_damage=total_add_dmg,
                player_stats=tuple(p_stats),
            )
        )

    # 聚合打断与驱散个人榜
    int_summaries = tuple(
        PlayerInterruptSummary(
            player_id=pid,
            player_name=player_by_id[pid].name,
            success_count=len(delays),
            avg_reaction_delay_ms=round(sum(delays) / len(delays), 1),
        )
        for pid, delays in sorted(
            interrupter_delays.items(), key=lambda kv: len(kv[1]), reverse=True
        )
    )

    dispeller_ids = sorted({*dispeller_valid_delays.keys(), *dispeller_wrong_cnt.keys()})
    disp_summaries = tuple(
        PlayerDispelSummary(
            player_id=pid,
            player_name=player_by_id[pid].name,
            valid_dispel_count=len(dispeller_valid_delays[pid]),
            wrong_dispel_count=dispeller_wrong_cnt[pid],
            avg_response_delay_ms=round(
                sum(dispeller_valid_delays[pid]) / len(dispeller_valid_delays[pid]), 1
            )
            if dispeller_valid_delays[pid]
            else 0.0,
            targets_distribution=dict(dispeller_targets[pid]),
        )
        for pid in dispeller_ids
    )

    return MechanicsAnalysisResult(
        avoidable_board=tuple(board_entries),
        priority_add_waves=tuple(add_waves),
        interrupt_records=tuple(interrupt_records),
        missed_interrupts=tuple(missed_interrupts),
        interrupt_summaries=int_summaries,
        dispel_records=tuple(dispel_records),
        dispel_summaries=disp_summaries,
        penalty_summary_text=format_penalty_summary_text(board_entries),
    )
