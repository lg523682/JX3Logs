"""坦克专项分析器（OT 追踪、主副 T 强仇衔接链、DTPS 平滑度与尖刺承伤，纯内存核心层）。"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
import polars as pl

from app.core.metadata import PatchMetadata
from app.core.parser.types import CanonicalEventType, ResolvedPlayer

_EVT_DAMAGE = int(CanonicalEventType.DAMAGE)
_EVT_BUFF_ADD = int(CanonicalEventType.BUFF_ADD)
_EVT_BUFF_REFRESH = int(CanonicalEventType.BUFF_REFRESH)
_EVT_BUFF_REMOVE = int(CanonicalEventType.BUFF_REMOVE)
_EVT_CAST_START = int(CanonicalEventType.CAST_START)
_EVT_DEATH = int(CanonicalEventType.DEATH)


@dataclass(frozen=True, slots=True)
class TankOtEvent:
    """非换 T 窗口内的 Boss 普攻 OT 失控事件。"""

    start_ms: int
    end_ms: int
    duration_ms: int
    victim_id: int
    victim_name: str
    expected_tank_id: int | None
    expected_tank_name: str
    hit_count: int
    damage_taken: int


@dataclass(frozen=True, slots=True)
class TauntChainEntry:
    """主/副 T 强仇技能或主扛接手衔接时间轴条目。"""

    ts_ms: int
    tank_id: int
    tank_name: str
    event_kind: str  # "TAUNT_CAST" | "AGGRO_TAKEOVER"
    skill_id: int


@dataclass(frozen=True, slots=True)
class TankSpikeMoment:
    """主 T 单次高额尖刺承伤瞬间（关联受击当时减伤/护盾状态）。"""

    ts_ms: int
    frame: int
    source_id: int
    skill_id: int
    raw_val: int
    eff_val: int
    absorb_val: int
    active_mitigation_buff_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class TankDamageSmoothness:
    """单名坦克的承伤平滑度与 DTPS 统计。"""

    tank_id: int
    tank_name: str
    kungfu_id: int
    total_damage_taken: int
    mean_dtps: float
    std_dtps: float
    spike_index_cv: float
    p95_dtps: float
    p99_dtps: float
    dtps_per_second: tuple[int, ...]
    top_spikes: tuple[TankSpikeMoment, ...]


@dataclass(frozen=True, slots=True)
class TankAnalysisResult:
    """整场坦克专项复盘汇总结果。"""

    main_tank_id: int | None
    main_tank_name: str
    ot_events: tuple[TankOtEvent, ...]
    taunt_chain: tuple[TauntChainEntry, ...]
    tank_smoothness: tuple[TankDamageSmoothness, ...]


def _in_swap_windows(ts_ms: int, swap_windows_ms: Sequence[tuple[int, int]]) -> bool:
    return any(s <= ts_ms <= e for s, e in swap_windows_ms)


def analyze_tank(
    events: pl.DataFrame,
    players: Sequence[ResolvedPlayer],
    metadata: PatchMetadata,
    *,
    boss_id: int,
    fight_duration_ms: int,
    start_ms: int | None = None,
    end_ms: int | None = None,
    tank_swap_windows_ms: Sequence[tuple[int, int]] = (),
    taunt_skill_ids: frozenset[int] = frozenset(),
    ot_merge_gap_ms: int = 4_000,
    top_spike_count: int = 5,
) -> TankAnalysisResult:
    """分析非换 T 窗口 OT 失控、主副 T 衔接链与主 T 承伤平滑度/尖刺状态。"""
    eff_start = 0 if start_ms is None else max(0, start_ms)
    eff_end = fight_duration_ms if end_ms is None else max(eff_start, end_ms)

    player_by_id = {p.player_id: p for p in players}
    player_ids = set(player_by_id.keys())
    tank_players = [p for p in players if p.role == "TANK"]
    tank_ids = {p.player_id for p in tank_players}

    if events.height == 0 or not players:
        return TankAnalysisResult(
            main_tank_id=tank_players[0].player_id if tank_players else None,
            main_tank_name=tank_players[0].name if tank_players else "",
            ot_events=(),
            taunt_chain=(),
            tank_smoothness=(),
        )

    encounter = metadata.get_encounter(boss_id)
    auto_attack_skills = (
        frozenset(encounter.melee_auto_attack_skill_ids) if encounter is not None else frozenset()
    )
    mit_buff_ids = frozenset(
        b.buff_id for b in metadata.buff_registry.buffs if b.mitigation_channel is not None
    )

    frames = events["frame"].to_list()
    ts_list = events["ts_ms"].to_list()
    etypes = events["event_type"].to_list()
    sources = events["source_id"].to_list()
    targets = events["target_id"].to_list()
    skills = events["skill_id"].to_list()
    raw_vals = events["raw_val"].to_list()
    eff_vals = events["eff_val"].to_list()
    absorb_vals = events["absorb_val"].to_list()

    # 维护坦克活跃减伤池 + 普攻主扛切换 + OT 命中列表 + 按秒承伤序列
    active_mit: dict[int, set[int]] = {tid: set() for tid in tank_ids}
    tank_auto_hits: dict[int, int] = defaultdict(int)
    current_expected_tank: int | None = tank_players[0].player_id if tank_players else None

    taunt_chain: list[TauntChainEntry] = []
    # 原始 OT 命中：(ts, victim_id, expected_tank_id, dmg)
    raw_ot_hits: list[tuple[int, int, int | None, int]] = []

    total_secs = max(1, math.ceil(max(1, eff_end - eff_start) / 1000.0))
    tank_sec_dmg: dict[int, list[int]] = {tid: [0] * total_secs for tid in tank_ids}
    tank_spikes: dict[int, list[TankSpikeMoment]] = {tid: [] for tid in tank_ids}

    for idx in range(events.height):
        ts = int(ts_list[idx])
        if ts > eff_end:
            break
        et = int(etypes[idx])
        src = int(sources[idx])
        tgt = int(targets[idx])
        sk = int(skills[idx])

        if et in (_EVT_BUFF_ADD, _EVT_BUFF_REFRESH, _EVT_BUFF_REMOVE) and tgt in tank_ids:
            if sk in mit_buff_ids:
                if et == _EVT_BUFF_REMOVE:
                    active_mit[tgt].discard(sk)
                else:
                    active_mit[tgt].add(sk)
            continue

        if et == _EVT_DEATH and tgt in tank_ids:
            active_mit[tgt].clear()
            continue

        if ts < eff_start:
            continue

        if et == _EVT_CAST_START and src in tank_ids and sk in taunt_skill_ids:
            taunt_chain.append(
                TauntChainEntry(
                    ts_ms=ts,
                    tank_id=src,
                    tank_name=player_by_id[src].name,
                    event_kind="TAUNT_CAST",
                    skill_id=sk,
                )
            )
            continue

        if et != _EVT_DAMAGE or tgt not in player_ids:
            continue

        eff_d = max(0, int(eff_vals[idx]))
        raw_d = max(0, int(raw_vals[idx]))
        abs_d = max(0, int(absorb_vals[idx]))

        # 1. Boss 普攻目标监测：判断主副 T 换扛 vs 非 T OT 失控
        if src not in player_ids and sk in auto_attack_skills:
            if tgt in tank_ids:
                tank_auto_hits[tgt] += 1
                if current_expected_tank != tgt:
                    current_expected_tank = tgt
                    taunt_chain.append(
                        TauntChainEntry(
                            ts_ms=ts,
                            tank_id=tgt,
                            tank_name=player_by_id[tgt].name,
                            event_kind="AGGRO_TAKEOVER",
                            skill_id=sk,
                        )
                    )
            elif not _in_swap_windows(ts, tank_swap_windows_ms):
                raw_ot_hits.append((ts, tgt, current_expected_tank, eff_d))

        # 2. 坦克承伤曲线与尖刺记录
        if tgt in tank_ids and eff_d > 0:
            sec_idx = min(total_secs - 1, max(0, (ts - eff_start) // 1000))
            tank_sec_dmg[tgt][sec_idx] += eff_d
            tank_spikes[tgt].append(
                TankSpikeMoment(
                    ts_ms=ts,
                    frame=int(frames[idx]),
                    source_id=src,
                    skill_id=sk,
                    raw_val=raw_d,
                    eff_val=eff_d,
                    absorb_val=abs_d,
                    active_mitigation_buff_ids=tuple(sorted(active_mit[tgt])),
                )
            )

    # 3. 将连续的 OT 普攻命中聚合为 OT 失控事件区间
    ot_events: list[TankOtEvent] = []
    if raw_ot_hits:
        cur_start, cur_victim, cur_tank, cur_dmg = raw_ot_hits[0]
        cur_end = cur_start
        cur_hits = 1
        for ts, victim, exp_tank, dmg in raw_ot_hits[1:]:
            if victim == cur_victim and (ts - cur_end) <= ot_merge_gap_ms:
                cur_end = ts
                cur_dmg += dmg
                cur_hits += 1
            else:
                ot_events.append(
                    TankOtEvent(
                        start_ms=cur_start,
                        end_ms=cur_end,
                        duration_ms=max(0, cur_end - cur_start),
                        victim_id=cur_victim,
                        victim_name=player_by_id[cur_victim].name,
                        expected_tank_id=cur_tank,
                        expected_tank_name=player_by_id[cur_tank].name
                        if cur_tank in player_by_id
                        else "",
                        hit_count=cur_hits,
                        damage_taken=cur_dmg,
                    )
                )
                cur_start, cur_end, cur_victim, cur_tank, cur_dmg, cur_hits = (
                    ts,
                    ts,
                    victim,
                    exp_tank,
                    dmg,
                    1,
                )
        ot_events.append(
            TankOtEvent(
                start_ms=cur_start,
                end_ms=cur_end,
                duration_ms=max(0, cur_end - cur_start),
                victim_id=cur_victim,
                victim_name=player_by_id[cur_victim].name,
                expected_tank_id=cur_tank,
                expected_tank_name=player_by_id[cur_tank].name if cur_tank in player_by_id else "",
                hit_count=cur_hits,
                damage_taken=cur_dmg,
            )
        )

    # 4. 锁定主 T 并计算每位坦克的 DTPS 平滑度（均值、标准差、CV、P95、P99 与 Top 尖刺）
    main_tank_id: int | None = None
    if tank_auto_hits:
        main_tank_id = max(tank_auto_hits.items(), key=lambda kv: kv[1])[0]
    elif tank_players:
        main_tank_id = tank_players[0].player_id

    smoothness_list: list[TankDamageSmoothness] = []
    for tp in tank_players:
        tid = tp.player_id
        sec_arr = np.array(tank_sec_dmg[tid], dtype=np.float64)
        mean_val = float(np.mean(sec_arr)) if len(sec_arr) > 0 else 0.0
        std_val = float(np.std(sec_arr)) if len(sec_arr) > 0 else 0.0
        cv_val = (std_val / mean_val) if mean_val > 1e-6 else 0.0
        p95_val = float(np.percentile(sec_arr, 95)) if len(sec_arr) > 0 else 0.0
        p99_val = float(np.percentile(sec_arr, 99)) if len(sec_arr) > 0 else 0.0

        top_spikes = tuple(
            sorted(tank_spikes[tid], key=lambda s: s.eff_val, reverse=True)[:top_spike_count]
        )
        smoothness_list.append(
            TankDamageSmoothness(
                tank_id=tid,
                tank_name=tp.name,
                kungfu_id=tp.kungfu_id,
                total_damage_taken=int(np.sum(sec_arr)),
                mean_dtps=round(mean_val, 2),
                std_dtps=round(std_val, 2),
                spike_index_cv=round(cv_val, 4),
                p95_dtps=round(p95_val, 2),
                p99_dtps=round(p99_val, 2),
                dtps_per_second=tuple(tank_sec_dmg[tid]),
                top_spikes=top_spikes,
            )
        )
    smoothness_list.sort(
        key=lambda s: (s.tank_id == main_tank_id, s.total_damage_taken), reverse=True
    )

    return TankAnalysisResult(
        main_tank_id=main_tank_id,
        main_tank_name=player_by_id[main_tank_id].name if main_tank_id in player_by_id else "",
        ot_events=tuple(ot_events),
        taunt_chain=tuple(taunt_chain),
        tank_smoothness=tuple(smoothness_list),
    )
