"""增益有效覆盖率、爆发对齐度与战前准备防误判核查分析器（纯内存核心层）。

严格落实 05 文档发现四：
- 若输入日志不含进战初始 Buff 快照（如纯增量 Event 13 CSV），战前小药核查自动降级为
  OBSERVED_OR_DEATH_ONLY 模式，严禁对全程存活且未续药的玩家误报“未吃小药”。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

import polars as pl

from app.core.metadata import PatchMetadata
from app.core.parser.types import CanonicalEventType, ResolvedPlayer

_EVT_BUFF_ADD = int(CanonicalEventType.BUFF_ADD)
_EVT_BUFF_REFRESH = int(CanonicalEventType.BUFF_REFRESH)
_EVT_BUFF_REMOVE = int(CanonicalEventType.BUFF_REMOVE)
_EVT_DEATH = int(CanonicalEventType.DEATH)

ConsumableAuditMode = Literal["FULL_INITIAL_SNAPSHOT", "OBSERVED_OR_DEATH_ONLY"]
ConsumableAuditStatus = Literal[
    "CONFIRMED_PRESENT",
    "MISSING_AT_PULL",
    "MISSING_ON_DEATH_CHECK",
    "UNOBSERVED_ALIVE",
]


@dataclass(frozen=True, slots=True)
class BuffUptimeCell:
    """单个目标（玩家或首领）上某一 Buff 的有效覆盖率条目。"""

    buff_id: int
    buff_name: str
    category: str
    scope: str
    effective_uptime_ms: int
    active_denominator_ms: int
    effective_uptime_pct: float


@dataclass(frozen=True, slots=True)
class BurstAlignmentEntry:
    """单个 DPS 的个人爆发与团队大增益对齐度评分。"""

    player_id: int
    player_name: str
    kungfu_id: int
    personal_burst_ms: int
    aligned_burst_ms: int
    alignment_score: float  # 0.0 ~ 100.0
    has_burst_data: bool


@dataclass(frozen=True, slots=True)
class PrepAuditEntry:
    """单个玩家的战前准备核查（阵眼覆盖/掉阵与小药防误判状态）。"""

    player_id: int
    player_name: str
    party_id: int
    formation_uptime_pct: float
    formation_drop_count: int
    consumable_status: ConsumableAuditStatus
    observed_consumable_buff_ids: tuple[int, ...]
    audit_note: str


@dataclass(frozen=True, slots=True)
class BuffAnalysisResult:
    """整场增益有效覆盖、爆发对齐与战前准备核查结果。"""

    boss_active_duration_ms: int
    raid_burst_windows_ms: tuple[tuple[int, int], ...]
    consumable_audit_mode: ConsumableAuditMode
    # 目标易伤 Debuff 有效覆盖率（作用于 Boss）
    target_debuff_uptimes: tuple[BuffUptimeCell, ...]
    # 全团玩家 Buff 有效覆盖矩阵：player_id -> tuple[BuffUptimeCell, ...]
    player_buff_uptimes: dict[int, tuple[BuffUptimeCell, ...]]
    # DPS 爆发对齐度排行
    burst_alignments: tuple[BurstAlignmentEntry, ...]
    # 战前准备核查表
    prep_audits: tuple[PrepAuditEntry, ...]


def _merge_intervals(intervals: Sequence[tuple[int, int]]) -> tuple[tuple[int, int], ...]:
    valid = sorted((s, e) for s, e in intervals if e > s)
    if not valid:
        return ()
    merged: list[tuple[int, int]] = [valid[0]]
    for s, e in valid[1:]:
        ps, pe = merged[-1]
        if s <= pe:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return tuple(merged)


def _subtract_intervals(
    base: Sequence[tuple[int, int]],
    cutouts: Sequence[tuple[int, int]],
) -> tuple[tuple[int, int], ...]:
    """从有序区间集合 base 中精确扣除 cutouts 区间集合。"""
    current = list(_merge_intervals(base))
    cuts = _merge_intervals(cutouts)
    if not current or not cuts:
        return tuple(current)

    for c_start, c_end in cuts:
        nxt: list[tuple[int, int]] = []
        for b_start, b_end in current:
            if c_end <= b_start or c_start >= b_end:
                nxt.append((b_start, b_end))
            else:
                if b_start < c_start:
                    nxt.append((b_start, c_start))
                if c_end < b_end:
                    nxt.append((c_end, b_end))
        current = nxt
        if not current:
            break
    return tuple(current)


def _intersect_length(
    left: Sequence[tuple[int, int]],
    right: Sequence[tuple[int, int]],
) -> int:
    """计算两个已合并有序区间集合的交集总长度（毫秒）。"""
    a = _merge_intervals(left)
    b = _merge_intervals(right)
    i = 0
    j = 0
    total = 0
    while i < len(a) and j < len(b):
        s = max(a[i][0], b[j][0])
        e = min(a[i][1], b[j][1])
        if e > s:
            total += e - s
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return total


def _total_length(intervals: Sequence[tuple[int, int]]) -> int:
    return sum(e - s for s, e in _merge_intervals(intervals))


def analyze_buffs(
    events: pl.DataFrame,
    players: Sequence[ResolvedPlayer],
    metadata: PatchMetadata,
    *,
    fight_duration_ms: int,
    invuln_intervals_ms: Sequence[tuple[int, int]] = (),
    start_ms: int | None = None,
    end_ms: int | None = None,
    has_initial_buff_snapshot: bool = False,
    consumable_buff_ids: frozenset[int] = frozenset(),
) -> BuffAnalysisResult:
    """分析增益有效覆盖率、爆发对齐度与战前小药/阵眼核查（含增量日志防误判机制）。"""
    eff_start = 0 if start_ms is None else max(0, start_ms)
    eff_end = fight_duration_ms if end_ms is None else max(eff_start, end_ms)
    window_base = ((eff_start, eff_end),) if eff_end > eff_start else ()
    boss_active = _subtract_intervals(window_base, invuln_intervals_ms)
    boss_active_ms = _total_length(boss_active)
    audit_mode: ConsumableAuditMode = (
        "FULL_INITIAL_SNAPSHOT" if has_initial_buff_snapshot else "OBSERVED_OR_DEATH_ONLY"
    )

    if events.height == 0 or not players:
        return BuffAnalysisResult(
            boss_active_duration_ms=boss_active_ms,
            raid_burst_windows_ms=(),
            consumable_audit_mode=audit_mode,
            target_debuff_uptimes=(),
            player_buff_uptimes={},
            burst_alignments=(),
            prep_audits=(),
        )

    player_by_id = {p.player_id: p for p in players}
    player_ids = set(player_by_id.keys())
    formation_ids = metadata.formation_buff_ids()
    battle_rez_ids = metadata.battle_rez_buff_ids()

    meta_consumables = {
        b.buff_id for b in metadata.buff_registry.buffs if b.category == "CONSUMABLE"
    }
    all_consumable_ids = frozenset(meta_consumables | consumable_buff_ids)

    tracked_buffs = {
        b.buff_id: b
        for b in metadata.buff_registry.buffs
        if b.category
        in ("RAID_DAMAGE_BUFF", "PARTY_DAMAGE_BUFF", "TARGET_VULNERABILITY", "FORMATION")
    }
    raid_burst_buff_ids = frozenset(
        b.buff_id for b in metadata.buff_registry.buffs if b.is_burst_window
    )
    personal_burst_by_player: dict[int, frozenset[int]] = {}
    for p in players:
        kf = metadata.get_kungfu(p.kungfu_id)
        personal_burst_by_player[p.player_id] = (
            frozenset(kf.burst_buff_ids) if kf is not None else frozenset()
        )

    ts_list = events["ts_ms"].to_list()
    etypes = events["event_type"].to_list()
    sources = events["source_id"].to_list()
    targets = events["target_id"].to_list()
    skills = events["skill_id"].to_list()

    # 1. 逐行扫描构建：玩家阵亡区间、玩家各 Buff 区间、目标易伤区间、团队大爆发、个人爆发与小药观测
    death_open: dict[int, int] = {}
    dead_intervals: dict[int, list[tuple[int, int]]] = defaultdict(list)
    ever_died: set[int] = set()

    # player_buff_open[(pid, buff_id, provider_id)] = start_ts
    player_buff_open: dict[tuple[int, int, int], int] = {}
    player_buff_intervals: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
    formation_intervals: dict[int, list[tuple[int, int]]] = defaultdict(list)
    formation_drop_count: dict[int, int] = defaultdict(int)

    # target_debuff_open[(target_id, buff_id, provider_id)] = start_ts
    target_debuff_open: dict[tuple[int, int, int], int] = {}
    target_debuff_intervals: dict[int, list[tuple[int, int]]] = defaultdict(list)

    personal_burst_open: dict[tuple[int, int], int] = {}
    personal_burst_intervals: dict[int, list[tuple[int, int]]] = defaultdict(list)
    raid_burst_raw: list[tuple[int, int]] = []

    observed_consumables: dict[int, set[int]] = defaultdict(set)

    for idx in range(events.height):
        ts = int(ts_list[idx])
        if ts > eff_end:
            break
        et = int(etypes[idx])
        src = int(sources[idx])
        tgt = int(targets[idx])
        sk = int(skills[idx])

        if et == _EVT_DEATH and tgt in player_ids:
            ever_died.add(tgt)
            death_open.setdefault(tgt, ts)
            # 玩家阵亡自动卸除其身上所有 Buff 与个人爆发
            for key in [k for k in player_buff_open if k[0] == tgt]:
                s_ts = player_buff_open.pop(key)
                if ts > s_ts:
                    player_buff_intervals[(tgt, key[1])].append((s_ts, ts))
                    if key[1] in formation_ids:
                        formation_intervals[tgt].append((s_ts, ts))
                    if key[1] in raid_burst_buff_ids:
                        raid_burst_raw.append((s_ts, ts))
            for b_key in [k for k in personal_burst_open if k[0] == tgt]:
                s_ts = personal_burst_open.pop(b_key)
                if ts > s_ts:
                    personal_burst_intervals[tgt].append((s_ts, ts))
            continue

        if et not in (_EVT_BUFF_ADD, _EVT_BUFF_REFRESH, _EVT_BUFF_REMOVE):
            continue

        # 战复结束玩家阵亡离线状态
        if tgt in player_ids and et != _EVT_BUFF_REMOVE and sk in battle_rez_ids:
            d_start = death_open.pop(tgt, None)
            if d_start is not None and ts > d_start:
                dead_intervals[tgt].append((d_start, ts))

        # 小药/宴席观测（无论添加、刷新还是死亡卸除，只要在事件流中出现即证实已吃）
        if tgt in player_ids and sk in all_consumable_ids:
            observed_consumables[tgt].add(sk)

        # 个人大爆发窗口追踪
        if tgt in player_ids and sk in personal_burst_by_player.get(tgt, frozenset()):
            pb_key = (tgt, sk)
            if et == _EVT_BUFF_REMOVE:
                if pb_key in personal_burst_open:
                    s_ts = personal_burst_open.pop(pb_key)
                    if ts > s_ts:
                        personal_burst_intervals[tgt].append((s_ts, ts))
            else:
                personal_burst_open.setdefault(pb_key, ts)

        # 团队/小队/阵眼/易伤 Buff 追踪
        buff_meta = tracked_buffs.get(sk)
        if buff_meta is None:
            continue

        if buff_meta.scope == "TARGET_DEBUFF" and tgt not in player_ids:
            td_key = (tgt, sk, src)
            if et == _EVT_BUFF_REMOVE:
                if td_key in target_debuff_open:
                    s_ts = target_debuff_open.pop(td_key)
                    if ts > s_ts:
                        target_debuff_intervals[sk].append((s_ts, ts))
            else:
                target_debuff_open.setdefault(td_key, ts)
        elif tgt in player_ids:
            pb_u_key = (tgt, sk, src)
            if et == _EVT_BUFF_REMOVE:
                if pb_u_key in player_buff_open:
                    s_ts = player_buff_open.pop(pb_u_key)
                    if ts > s_ts:
                        player_buff_intervals[(tgt, sk)].append((s_ts, ts))
                        if sk in formation_ids:
                            formation_intervals[tgt].append((s_ts, ts))
                            # 非阵亡期间主动/意外卸除阵眼记为一次掉阵
                            if tgt not in death_open and ts < eff_end:
                                formation_drop_count[tgt] += 1
                        if sk in raid_burst_buff_ids:
                            raid_burst_raw.append((s_ts, ts))
            else:
                player_buff_open.setdefault(pb_u_key, ts)

    # 2. 战斗结束关闭所有仍在生效的区间
    for pid, d_start in death_open.items():
        if eff_end > d_start:
            dead_intervals[pid].append((d_start, eff_end))

    for (tgt, sk, _src), s_ts in player_buff_open.items():
        if eff_end > s_ts:
            player_buff_intervals[(tgt, sk)].append((s_ts, eff_end))
            if sk in formation_ids:
                formation_intervals[tgt].append((s_ts, eff_end))
            if sk in raid_burst_buff_ids:
                raid_burst_raw.append((s_ts, eff_end))

    for (_tgt, sk, _src), s_ts in target_debuff_open.items():
        if eff_end > s_ts:
            target_debuff_intervals[sk].append((s_ts, eff_end))

    for (tgt, _sk), s_ts in personal_burst_open.items():
        if eff_end > s_ts:
            personal_burst_intervals[tgt].append((s_ts, eff_end))

    # 3. 计算目标易伤 Debuff 有效覆盖率（剔除 Boss 无敌期）
    target_debuff_cells: list[BuffUptimeCell] = []
    for sk, ivs in sorted(target_debuff_intervals.items()):
        bm = tracked_buffs[sk]
        eff_ms = _intersect_length(ivs, boss_active)
        pct = (eff_ms / boss_active_ms * 100.0) if boss_active_ms > 0 else 0.0
        target_debuff_cells.append(
            BuffUptimeCell(
                buff_id=sk,
                buff_name=bm.name,
                category=bm.category,
                scope=bm.scope,
                effective_uptime_ms=eff_ms,
                active_denominator_ms=boss_active_ms,
                effective_uptime_pct=round(pct, 2),
            )
        )

    # 4. 计算每位玩家有效活跃时段（剔除 Boss 无敌期 + 自身阵亡期）与覆盖矩阵
    player_active_map: dict[int, tuple[tuple[int, int], ...]] = {}
    player_uptimes: dict[int, tuple[BuffUptimeCell, ...]] = {}

    for p in players:
        p_active = _subtract_intervals(boss_active, dead_intervals.get(p.player_id, ()))
        player_active_map[p.player_id] = p_active
        denom_ms = _total_length(p_active)

        cells: list[BuffUptimeCell] = []
        for (tgt_id, sk), ivs in sorted(player_buff_intervals.items()):
            if tgt_id != p.player_id:
                continue
            bm = tracked_buffs[sk]
            eff_ms = _intersect_length(ivs, p_active)
            pct = (eff_ms / denom_ms * 100.0) if denom_ms > 0 else 0.0
            cells.append(
                BuffUptimeCell(
                    buff_id=sk,
                    buff_name=bm.name,
                    category=bm.category,
                    scope=bm.scope,
                    effective_uptime_ms=eff_ms,
                    active_denominator_ms=denom_ms,
                    effective_uptime_pct=round(pct, 2),
                )
            )
        player_uptimes[p.player_id] = tuple(cells)

    # 5. 计算 DPS 爆发对齐度（0~100）
    raid_burst_windows = _merge_intervals(raid_burst_raw)
    burst_entries: list[BurstAlignmentEntry] = []
    for p in players:
        if p.role != "DPS":
            continue
        p_active = player_active_map[p.player_id]
        p_burst_ivs = _merge_intervals(personal_burst_intervals.get(p.player_id, ()))
        # 个人爆发时长也仅计入有效可攻击存活时段
        personal_ms = _intersect_length(p_burst_ivs, p_active)
        if personal_ms > 0 and raid_burst_windows:
            active_burst_raid = _merge_intervals(raid_burst_windows)
            aligned_ms = _intersect_length(p_burst_ivs, active_burst_raid)
            aligned_ms = min(aligned_ms, personal_ms)
            score = round((aligned_ms / personal_ms) * 100.0, 2)
            has_data = True
        else:
            aligned_ms = 0
            score = 0.0
            has_data = False

        burst_entries.append(
            BurstAlignmentEntry(
                player_id=p.player_id,
                player_name=p.name,
                kungfu_id=p.kungfu_id,
                personal_burst_ms=personal_ms,
                aligned_burst_ms=aligned_ms,
                alignment_score=score,
                has_burst_data=has_data,
            )
        )
    burst_entries.sort(key=lambda e: (e.has_burst_data, e.alignment_score), reverse=True)

    # 6. 战前准备核查（阵眼覆盖/掉阵 + 常驻小药防误判）
    prep_entries: list[PrepAuditEntry] = []
    for p in players:
        p_active = player_active_map[p.player_id]
        denom_ms = _total_length(p_active)
        form_ms = _intersect_length(formation_intervals.get(p.player_id, ()), p_active)
        form_pct = round((form_ms / denom_ms * 100.0) if denom_ms > 0 else 0.0, 2)
        obs_cons = tuple(sorted(observed_consumables.get(p.player_id, set())))

        if obs_cons:
            c_status: ConsumableAuditStatus = "CONFIRMED_PRESENT"
            note = "已观测到常驻增益或消耗品记录"
        elif has_initial_buff_snapshot:
            c_status = "MISSING_AT_PULL"
            note = "进战初始快照中未检测到配置消耗品"
        elif p.player_id in ever_died:
            c_status = "MISSING_ON_DEATH_CHECK"
            note = "阵亡卸除事件中未观测到配置消耗品"
        else:
            # 05 文档发现四核心铁律：纯增量日志严禁对全程存活未续药玩家误报“未吃小药”
            c_status = "UNOBSERVED_ALIVE"
            note = "增量日志模式：全程存活未触发续药/卸除事件，按规则不判定缺失"

        prep_entries.append(
            PrepAuditEntry(
                player_id=p.player_id,
                player_name=p.name,
                party_id=p.party_id,
                formation_uptime_pct=form_pct,
                formation_drop_count=formation_drop_count[p.player_id],
                consumable_status=c_status,
                observed_consumable_buff_ids=obs_cons,
                audit_note=note,
            )
        )

    return BuffAnalysisResult(
        boss_active_duration_ms=boss_active_ms,
        raid_burst_windows_ms=raid_burst_windows,
        consumable_audit_mode=audit_mode,
        target_debuff_uptimes=tuple(target_debuff_cells),
        player_buff_uptimes=player_uptimes,
        burst_alignments=tuple(burst_entries),
        prep_audits=tuple(prep_entries),
    )
