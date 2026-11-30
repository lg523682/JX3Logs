"""个人循环体检分析器（GCD 空转/长停顿/会心欧非 Z-score/核心 DOT 覆盖，纯内存核心层）。"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import polars as pl

from app.core.analyzers.buffs import (
    _intersect_length,
    _merge_intervals,
    _subtract_intervals,
    _total_length,
)
from app.core.metadata import PatchMetadata
from app.core.parser.types import CanonicalEventType, EventFlags, ResolvedPlayer

_EVT_DAMAGE = int(CanonicalEventType.DAMAGE)
_EVT_HEAL = int(CanonicalEventType.HEAL)
_EVT_BUFF_ADD = int(CanonicalEventType.BUFF_ADD)
_EVT_BUFF_REFRESH = int(CanonicalEventType.BUFF_REFRESH)
_EVT_BUFF_REMOVE = int(CanonicalEventType.BUFF_REMOVE)
_EVT_CAST_START = int(CanonicalEventType.CAST_START)
_EVT_DEATH = int(CanonicalEventType.DEATH)
_FLAG_IS_CRIT = int(EventFlags.IS_CRIT)
_FLAG_IS_PERIODIC = int(EventFlags.IS_PERIODIC)


@dataclass(frozen=True, slots=True)
class LongIdlePause:
    """单次超过阈值（默认 1.5s）的 GCD 空转长停顿记录。"""

    start_ms: int
    end_ms: int
    idle_ms: int


@dataclass(frozen=True, slots=True)
class CritLuckDiagnostic:
    """会心欧非统计学校验（二项分布 Z-score 与理论 DPS 差值）。"""

    total_hits: int
    crit_hits: int
    actual_crit_rate: float
    expected_crit_rate: float
    z_score: float
    # 中性评级："会心偏高（欧皇）" | "符合期望（正常）" | "会心偏低（偏非）" | "样本偏少（参考）"
    luck_rating: str
    expected_dps_diff: float  # 若按理论会心率，本场预计 DPS 变化（正值代表实际偏低、理论更高）


@dataclass(frozen=True, slots=True)
class DotDiagnostic:
    """单个核心 DOT 的有效覆盖、断档与早补诊断。"""

    buff_id: int
    effective_uptime_ms: int
    active_denominator_ms: int
    effective_uptime_pct: float
    downtime_ms: int
    drop_count: int
    early_refresh_count: int


@dataclass(frozen=True, slots=True)
class PlayerRotationReport:
    """单个玩家的完整循环体检报告。"""

    player_id: int
    player_name: str
    kungfu_id: int
    role: str
    haste_rating: int
    theoretical_gcd_frames: int
    theoretical_gcd_ms: float
    active_duration_ms: int
    total_idle_ms: int
    gcd_idle_pct: float
    long_pauses: tuple[LongIdlePause, ...]
    crit_luck: CritLuckDiagnostic
    dot_diagnostics: tuple[DotDiagnostic, ...]


@dataclass(frozen=True, slots=True)
class RotationAnalysisResult:
    """整场全员循环体检结果集合。"""

    reports_by_player: dict[int, PlayerRotationReport]


def analyze_rotations(
    events: pl.DataFrame,
    players: Sequence[ResolvedPlayer],
    metadata: PatchMetadata,
    *,
    fight_duration_ms: int,
    invuln_intervals_ms: Sequence[tuple[int, int]] = (),
    start_ms: int | None = None,
    end_ms: int | None = None,
    long_pause_threshold_ms: int = 1_500,
    dot_early_refresh_window_ms: int = 4_000,
    channel_or_cc_intervals_by_player: Mapping[int, Sequence[tuple[int, int]]] | None = None,
) -> RotationAnalysisResult:
    """计算每位参战玩家的 GCD 空转率、长停顿清单、会心欧非 Z-score 与核心 DOT 覆盖。"""
    eff_start = 0 if start_ms is None else max(0, start_ms)
    eff_end = fight_duration_ms if end_ms is None else max(eff_start, end_ms)
    window_base = ((eff_start, eff_end),) if eff_end > eff_start else ()
    boss_active = _subtract_intervals(window_base, invuln_intervals_ms)

    if events.height == 0 or not players:
        return RotationAnalysisResult(reports_by_player={})

    player_by_id = {p.player_id: p for p in players}
    player_ids = set(player_by_id.keys())
    battle_rez_ids = metadata.battle_rez_buff_ids()
    logic_fps = float(metadata.level_constants.logic_fps)
    ms_per_frame = 1000.0 / logic_fps

    # 每位玩家心法配置的核心 DOT ID
    core_dots_by_player: dict[int, tuple[int, ...]] = {}
    for p in players:
        kf = metadata.get_kungfu(p.kungfu_id)
        core_dots_by_player[p.player_id] = kf.core_dot_buff_ids if kf is not None else ()

    ts_list = events["ts_ms"].to_list()
    etypes = events["event_type"].to_list()
    sources = events["source_id"].to_list()
    targets = events["target_id"].to_list()
    skills = events["skill_id"].to_list()
    flags_list = events["flags"].to_list()
    eff_vals = events["eff_val"].to_list()

    # 1. 逐行收集：死亡离线区间、主动出手时间序列、会心命中统计、核心 DOT 覆盖与刷新记录
    death_open: dict[int, int] = {}
    dead_intervals: dict[int, list[tuple[int, int]]] = defaultdict(list)

    cast_times: dict[int, list[int]] = defaultdict(list)
    active_action_times: dict[int, list[int]] = defaultdict(list)

    dmg_hits: dict[int, int] = defaultdict(int)
    crit_hits: dict[int, int] = defaultdict(int)
    total_eff_dmg: dict[int, int] = defaultdict(int)

    # dot_open[(caster_id, target_id, buff_id)] = last_add_or_refresh_ts
    dot_open: dict[tuple[int, int, int], int] = {}
    dot_intervals: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
    dot_drops: dict[tuple[int, int], int] = defaultdict(int)
    dot_early_refreshes: dict[tuple[int, int], int] = defaultdict(int)

    for idx in range(events.height):
        ts = int(ts_list[idx])
        if ts > eff_end:
            break
        et = int(etypes[idx])
        src = int(sources[idx])
        tgt = int(targets[idx])
        sk = int(skills[idx])

        if et == _EVT_DEATH and tgt in player_ids:
            death_open.setdefault(tgt, ts)
            continue

        if et in (_EVT_BUFF_ADD, _EVT_BUFF_REFRESH, _EVT_BUFF_REMOVE):
            if (
                tgt in player_ids
                and et != _EVT_BUFF_REMOVE
                and sk in battle_rez_ids
                and tgt in death_open
            ):
                d_start = death_open.pop(tgt)
                if ts > d_start:
                    dead_intervals[tgt].append((d_start, ts))
            # 核心 DOT 跟踪（由玩家施加在非玩家目标上）
            if (
                src in player_ids
                and tgt not in player_ids
                and sk in core_dots_by_player.get(src, ())
            ):
                d_key = (src, tgt, sk)
                if et == _EVT_BUFF_REMOVE:
                    if d_key in dot_open:
                        s_ts = dot_open.pop(d_key)
                        if ts > s_ts:
                            dot_intervals[(src, sk)].append((s_ts, ts))
                        if ts >= eff_start and ts < eff_end:
                            dot_drops[(src, sk)] += 1
                else:
                    if d_key in dot_open:
                        prev_ts = dot_open[d_key]
                        if ts >= eff_start and (ts - prev_ts) < dot_early_refresh_window_ms:
                            dot_early_refreshes[(src, sk)] += 1
                        if ts > prev_ts:
                            dot_intervals[(src, sk)].append((prev_ts, ts))
                        dot_open[d_key] = ts
                    else:
                        dot_open[d_key] = ts
            continue

        if ts < eff_start or src not in player_ids:
            continue

        if et == _EVT_CAST_START:
            cast_times[src].append(ts)
            active_action_times[src].append(ts)
        elif et == _EVT_DAMAGE:
            eff_d = max(0, int(eff_vals[idx]))
            flags = int(flags_list[idx])
            if eff_d > 0 and tgt not in player_ids:
                dmg_hits[src] += 1
                total_eff_dmg[src] += eff_d
                if bool(flags & _FLAG_IS_CRIT):
                    crit_hits[src] += 1
            if not bool(flags & _FLAG_IS_PERIODIC):
                active_action_times[src].append(ts)
        elif et == _EVT_HEAL and not bool(int(flags_list[idx]) & _FLAG_IS_PERIODIC):
            active_action_times[src].append(ts)

    for pid, d_start in death_open.items():
        if eff_end > d_start:
            dead_intervals[pid].append((d_start, eff_end))

    for (src, _tgt, sk), s_ts in dot_open.items():
        if eff_end > s_ts:
            dot_intervals[(src, sk)].append((s_ts, eff_end))

    # 2. 为每位玩家生成完整循环体检报告
    reports: dict[int, PlayerRotationReport] = {}
    for p in players:
        pid = p.player_id
        haste = p.stats.haste_rating
        gcd_frames = metadata.level_constants.resolve_gcd_frames(haste)
        gcd_ms = gcd_frames * ms_per_frame

        # 扣除 Boss 无敌、自身阵亡及读条/通道/被控窗口
        excluded_windows: list[tuple[int, int]] = list(dead_intervals.get(pid, ()))
        if channel_or_cc_intervals_by_player and pid in channel_or_cc_intervals_by_player:
            excluded_windows.extend(channel_or_cc_intervals_by_player[pid])

        p_active = _subtract_intervals(boss_active, excluded_windows)
        active_ms = _total_length(p_active)

        # 优先使用 CAST_START；若日志缺省 CAST_START 则使用主动非周期出手序列
        raw_actions = cast_times[pid] if len(cast_times[pid]) >= 2 else active_action_times[pid]
        sorted_actions = sorted(set(raw_actions))

        total_idle_ms = 0
        long_pauses: list[LongIdlePause] = []

        # 在每个连续有效活跃分段内统计相邻出手间的超出 GCD 空转时长
        for seg_start, seg_end in p_active:
            seg_actions = [t for t in sorted_actions if seg_start <= t <= seg_end]
            if not seg_actions:
                seg_idle = max(0, seg_end - seg_start - int(round(gcd_ms)))
                total_idle_ms += seg_idle
                if seg_idle > long_pause_threshold_ms:
                    long_pauses.append(
                        LongIdlePause(start_ms=seg_start, end_ms=seg_end, idle_ms=seg_idle)
                    )
                continue

            # 开段首击前延迟
            lead_gap = seg_actions[0] - seg_start
            lead_idle = max(0, int(round(lead_gap - gcd_ms)))
            if lead_idle > 0:
                total_idle_ms += lead_idle
                if lead_idle > long_pause_threshold_ms:
                    long_pauses.append(
                        LongIdlePause(start_ms=seg_start, end_ms=seg_actions[0], idle_ms=lead_idle)
                    )

            for prev_t, curr_t in zip(seg_actions, seg_actions[1:], strict=False):
                gap = curr_t - prev_t
                idle = max(0, int(round(gap - gcd_ms)))
                if idle > 0:
                    total_idle_ms += idle
                    if idle > long_pause_threshold_ms:
                        long_pauses.append(
                            LongIdlePause(start_ms=prev_t, end_ms=curr_t, idle_ms=idle)
                        )

            # 末击至段尾空转
            tail_gap = seg_end - seg_actions[-1]
            tail_idle = max(0, int(round(tail_gap - gcd_ms)))
            if tail_idle > 0:
                total_idle_ms += tail_idle
                if tail_idle > long_pause_threshold_ms:
                    long_pauses.append(
                        LongIdlePause(start_ms=seg_actions[-1], end_ms=seg_end, idle_ms=tail_idle)
                    )

        idle_pct = round(
            min(100.0, (total_idle_ms / active_ms * 100.0)) if active_ms > 0 else 0.0, 2
        )

        # 会心欧非二项分布 Z-score 与按理论会心率折算 DPS 差值
        n_hits = dmg_hits[pid]
        k_crits = crit_hits[pid]
        p0 = min(1.0, max(0.0, p.stats.crit_rate))
        p_hat = (k_crits / n_hits) if n_hits > 0 else 0.0

        if n_hits > 0 and 0.0 < p0 < 1.0:
            se = math.sqrt(p0 * (1.0 - p0) / n_hits)
            z_score = (p_hat - p0) / se if se > 1e-12 else 0.0
        else:
            z_score = 0.0

        if n_hits < 10:
            luck_rating = "样本偏少（参考）"
        elif z_score > 1.5:
            luck_rating = "会心偏高（欧皇）"
        elif z_score < -1.5:
            luck_rating = "会心偏低（偏非）"
        else:
            luck_rating = "符合期望（正常）"

        duration_s = max((eff_end - eff_start) / 1000.0, 1e-6)
        actual_dps = total_eff_dmg[pid] / duration_s
        crit_eff = max(1.0, p.stats.crit_effect)
        exp_actual = 1.0 + p_hat * (crit_eff - 1.0)
        exp_theory = 1.0 + p0 * (crit_eff - 1.0)
        expected_dps_diff = (
            actual_dps * (exp_theory / exp_actual - 1.0)
            if (n_hits > 0 and exp_actual > 1e-9)
            else 0.0
        )

        crit_diag = CritLuckDiagnostic(
            total_hits=n_hits,
            crit_hits=k_crits,
            actual_crit_rate=round(p_hat, 4),
            expected_crit_rate=round(p0, 4),
            z_score=round(z_score, 4),
            luck_rating=luck_rating,
            expected_dps_diff=round(expected_dps_diff, 2),
        )

        # 核心 DOT 诊断
        dot_diags: list[DotDiagnostic] = []
        p_alive_active = _subtract_intervals(boss_active, dead_intervals.get(pid, ()))
        dot_denom = _total_length(p_alive_active)
        for dot_id in core_dots_by_player.get(pid, ()):
            ivs = _merge_intervals(dot_intervals.get((pid, dot_id), ()))
            up_ms = _intersect_length(ivs, p_alive_active)
            down_ms = max(0, dot_denom - up_ms)
            up_pct = round((up_ms / dot_denom * 100.0) if dot_denom > 0 else 0.0, 2)
            dot_diags.append(
                DotDiagnostic(
                    buff_id=dot_id,
                    effective_uptime_ms=up_ms,
                    active_denominator_ms=dot_denom,
                    effective_uptime_pct=up_pct,
                    downtime_ms=down_ms,
                    drop_count=dot_drops.get((pid, dot_id), 0),
                    early_refresh_count=dot_early_refreshes.get((pid, dot_id), 0),
                )
            )

        reports[pid] = PlayerRotationReport(
            player_id=pid,
            player_name=p.name,
            kungfu_id=p.kungfu_id,
            role=p.role,
            haste_rating=haste,
            theoretical_gcd_frames=gcd_frames,
            theoretical_gcd_ms=round(gcd_ms, 2),
            active_duration_ms=active_ms,
            total_idle_ms=total_idle_ms,
            gcd_idle_pct=idle_pct,
            long_pauses=tuple(long_pauses),
            crit_luck=crit_diag,
            dot_diagnostics=tuple(dot_diags),
        )

    return RotationAnalysisResult(reports_by_player=reports)
