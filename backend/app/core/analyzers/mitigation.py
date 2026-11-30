"""减伤深度分析器（免伤反推/穿透排除/保命减伤/空交检测/顶掉冲突甘特图，纯内存核心层）。"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass

import polars as pl

from app.core.analyzers.hp_reconstruct import HpReconstructionResult, reconstruct_hp_timeline
from app.core.metadata import BuffEntry, PatchMetadata
from app.core.parser.types import CanonicalEventType, EventFlags, ResolvedPlayer

_EVT_DAMAGE = int(CanonicalEventType.DAMAGE)
_EVT_BUFF_ADD = int(CanonicalEventType.BUFF_ADD)
_EVT_BUFF_REFRESH = int(CanonicalEventType.BUFF_REFRESH)
_EVT_BUFF_REMOVE = int(CanonicalEventType.BUFF_REMOVE)
_EVT_DEATH = int(CanonicalEventType.DEATH)
_FLAG_IS_PENETRATE = int(EventFlags.IS_PENETRATE)


@dataclass(frozen=True, slots=True)
class MitigationInterval:
    """减伤链甘特图单段覆盖区间。"""

    target_id: int
    target_name: str
    provider_id: int
    provider_name: str
    buff_id: int
    buff_name: str
    channel: str  # "NORMAL_MITIGATION" | "SHIELD" | "INVULN"
    ratio: float
    start_ms: int
    end_ms: int
    mitigated_dmg: float
    penetrate_hits_during: int
    lifesaving_triggers: int
    is_self_mitigation: bool
    is_wasted: bool


@dataclass(frozen=True, slots=True)
class MitigationOverlapConflict:
    """同类普通减伤取 max 不叠加导致的顶掉重叠浪费区间。"""

    target_id: int
    target_name: str
    overlap_start_ms: int
    overlap_end_ms: int
    overlap_duration_ms: int
    dominant_buff_id: int
    dominant_buff_name: str
    dominant_ratio: float
    dominant_provider_id: int
    overridden_buff_id: int
    overridden_buff_name: str
    overridden_ratio: float
    overridden_provider_id: int


@dataclass(frozen=True, slots=True)
class UncoveredHighPressureWindow:
    """Boss 高压 AOE 时刻缺乏团队/个人有效减伤的空窗记录。"""

    ts_ms: int
    skill_id: int
    uncovered_player_count: int
    total_hit_player_count: int
    total_uncovered_dmg: int


@dataclass(frozen=True, slots=True)
class PlayerMitigationSummary:
    """单个玩家（提供者维度）的减伤贡献汇总。"""

    player_id: int
    player_name: str
    kungfu_id: int
    role: str
    raid_mitigated_dmg: float
    self_mitigated_dmg: float
    shield_absorbed_dmg: float
    total_mitigated_dmg: float
    lifesaving_mitigation_count: int
    wasted_cast_count: int
    total_cast_count: int
    overlap_wasted_ms: int


@dataclass(frozen=True, slots=True)
class MitigationAnalysisResult:
    """整场减伤深度分析完整结果。"""

    total_mitigated_dmg: float
    total_lifesaving_count: int
    intervals: tuple[MitigationInterval, ...]
    overlap_conflicts: tuple[MitigationOverlapConflict, ...]
    uncovered_high_pressure_windows: tuple[UncoveredHighPressureWindow, ...]
    provider_summaries: tuple[PlayerMitigationSummary, ...]


@dataclass(slots=True)
class _HpAoeBucket:
    ts_ms: int
    hit_players: set[int]
    uncovered_players: set[int]
    uncovered_dmg: int = 0


@dataclass(slots=True)
class _OpenMitInterval:
    target_id: int
    provider_id: int
    buff_id: int
    buff_name: str
    channel: str
    ratio: float
    start_ms: int
    mitigated_dmg: float = 0.0
    penetrate_hits_during: int = 0
    lifesaving_triggers: int = 0


def analyze_mitigation(
    events: pl.DataFrame,
    players: Sequence[ResolvedPlayer],
    metadata: PatchMetadata,
    *,
    boss_id: int,
    fight_duration_ms: int,
    start_ms: int | None = None,
    end_ms: int | None = None,
    hp_result: HpReconstructionResult | None = None,
) -> MitigationAnalysisResult:
    """执行减伤通道反推、穿透排除、保命减伤、空交与顶掉冲突检测。"""
    eff_start = 0 if start_ms is None else max(0, start_ms)
    eff_end = fight_duration_ms if end_ms is None else max(eff_start, end_ms)

    if events.height == 0 or not players:
        return MitigationAnalysisResult(
            total_mitigated_dmg=0.0,
            total_lifesaving_count=0,
            intervals=(),
            overlap_conflicts=(),
            uncovered_high_pressure_windows=(),
            provider_summaries=(),
        )

    hp_recon = hp_result or reconstruct_hp_timeline(events, players)
    player_by_id = {p.player_id: p for p in players}
    player_ids = set(player_by_id.keys())

    encounter = metadata.get_encounter(boss_id)
    penetrate_skills = (
        frozenset(encounter.penetrate_skill_ids) if encounter is not None else frozenset()
    )
    high_pressure_skills = (
        frozenset(encounter.high_pressure_skills) if encounter is not None else frozenset()
    )

    mit_buffs: dict[int, BuffEntry] = {
        b.buff_id: b for b in metadata.buff_registry.buffs if b.mitigation_channel is not None
    }

    ts_list = events["ts_ms"].to_list()
    etypes = events["event_type"].to_list()
    sources = events["source_id"].to_list()
    targets = events["target_id"].to_list()
    skills = events["skill_id"].to_list()
    flags_list = events["flags"].to_list()
    eff_vals = events["eff_val"].to_list()
    absorb_vals = events["absorb_val"].to_list()

    # 活跃减伤池：active_open[target_id][(buff_id, provider_id)] = _OpenMitInterval
    active_open: dict[int, dict[tuple[int, int], _OpenMitInterval]] = defaultdict(dict)
    closed_intervals: list[_OpenMitInterval] = []

    # 按提供者累计统计
    raid_mit_dmg: dict[int, float] = defaultdict(float)
    self_mit_dmg: dict[int, float] = defaultdict(float)
    shield_mit_dmg: dict[int, float] = defaultdict(float)
    lifesaving_cnt: dict[int, int] = defaultdict(int)

    # 高压 AOE 无减伤空窗桶：key = (ts_ms // 1000, skill_id)
    hp_aoe_buckets: dict[tuple[int, int], _HpAoeBucket] = {}

    def _close_interval(item: _OpenMitInterval, close_ts: int) -> None:
        if close_ts > item.start_ms:
            closed_intervals.append(item)
            # 复用 start_ms 之外我们用额外 tuple 存 end_ms，因此在这里写入最终列表前封存 end_ms
            closed_end_map[id(item)] = close_ts

    closed_end_map: dict[int, int] = {}

    for idx in range(events.height):
        ts = int(ts_list[idx])
        if ts > eff_end:
            break
        et = int(etypes[idx])
        src = int(sources[idx])
        tgt = int(targets[idx])
        sk = int(skills[idx])

        # 1. 维护三通道活跃减伤区间（自 t=0 维护）
        if et in (_EVT_BUFF_ADD, _EVT_BUFF_REFRESH, _EVT_BUFF_REMOVE) and tgt in player_ids:
            buff_meta = mit_buffs.get(sk)
            if buff_meta is None or buff_meta.mitigation_channel is None:
                continue
            key = (sk, src)
            if et == _EVT_BUFF_REMOVE:
                existing = active_open[tgt].pop(key, None)
                if existing is not None:
                    _close_interval(existing, ts)
            else:
                if key not in active_open[tgt]:
                    ratio = (
                        1.0
                        if buff_meta.mitigation_channel == "INVULN"
                        else float(buff_meta.mitigation_ratio or 0.0)
                    )
                    active_open[tgt][key] = _OpenMitInterval(
                        target_id=tgt,
                        provider_id=src,
                        buff_id=sk,
                        buff_name=buff_meta.name,
                        channel=buff_meta.mitigation_channel,
                        ratio=ratio,
                        start_ms=ts,
                    )
            continue

        if et == _EVT_DEATH and tgt in player_ids:
            for item in list(active_open[tgt].values()):
                _close_interval(item, ts)
            active_open[tgt].clear()
            continue

        if ts < eff_start or et != _EVT_DAMAGE or tgt not in player_ids:
            continue

        eff_d = max(0, int(eff_vals[idx]))
        abs_d = max(0, int(absorb_vals[idx]))
        is_penetrate = bool(int(flags_list[idx]) & _FLAG_IS_PENETRATE) or (sk in penetrate_skills)

        pool = list(active_open[tgt].values())
        normal_pool = [m for m in pool if m.channel == "NORMAL_MITIGATION" and m.ratio > 0.0]
        shield_pool = [m for m in pool if m.channel == "SHIELD"]
        invuln_pool = [m for m in pool if m.channel == "INVULN"]

        mitigated_this_hit = 0.0
        dominant_normal: _OpenMitInterval | None = None

        # 2. 护盾通道独立核算原生 absorb_val
        if abs_d > 0 and shield_pool:
            share = abs_d / len(shield_pool)
            for sh in shield_pool:
                sh.mitigated_dmg += share
                shield_mit_dmg[sh.provider_id] += share
            mitigated_this_hit += float(abs_d)

        # 3. 穿透伤害排除规则：穿透伤害无视普通减伤，普通通道免伤严格归零
        if is_penetrate:
            for nm in normal_pool:
                nm.penetrate_hits_during += 1
        elif invuln_pool:
            # 无敌通道
            inv = invuln_pool[0]
            inv_amt = float(max(eff_d, abs_d))
            inv.mitigated_dmg += inv_amt
            if inv.provider_id == tgt:
                self_mit_dmg[inv.provider_id] += inv_amt
            else:
                raid_mit_dmg[inv.provider_id] += inv_amt
            mitigated_this_hit += inv_amt
        elif normal_pool and eff_d > 0:
            # 普通减伤同类取 max（先扣除护盾化解后得 post_shield = eff_d，再按 r/(1-r) 反推）
            dominant_normal = max(normal_pool, key=lambda m: (m.ratio, -m.start_ms))
            r = min(0.95, dominant_normal.ratio)
            # 仅反推减伤通道自身免伤（基础防御已在人物面板固定比例中独立存在）
            mit_amt = float(eff_d) * (r / (1.0 - r))
            dominant_normal.mitigated_dmg += mit_amt
            if dominant_normal.provider_id == tgt:
                self_mit_dmg[dominant_normal.provider_id] += mit_amt
            else:
                raid_mit_dmg[dominant_normal.provider_id] += mit_amt
            mitigated_this_hit += mit_amt

        # 4. 反事实保命减伤判定：H_after > 0 且 H_after - mitigated <= 0
        if mitigated_this_hit > 0.0:
            hp_after = hp_recon.row_hp_after.get(idx, 0)
            if hp_after > 0 and (hp_after - mitigated_this_hit) <= 0.0:
                if dominant_normal is not None:
                    dominant_normal.lifesaving_triggers += 1
                    lifesaving_cnt[dominant_normal.provider_id] += 1
                elif shield_pool:
                    shield_pool[0].lifesaving_triggers += 1
                    lifesaving_cnt[shield_pool[0].provider_id] += 1
                elif invuln_pool:
                    invuln_pool[0].lifesaving_triggers += 1
                    lifesaving_cnt[invuln_pool[0].provider_id] += 1

        # 5. Boss 高压 AOE 无减伤空窗统计
        if sk in high_pressure_skills and not is_penetrate:
            b_key = (ts // 1000, sk)
            bucket = hp_aoe_buckets.get(b_key)
            if bucket is None:
                bucket = _HpAoeBucket(ts_ms=ts, hit_players=set(), uncovered_players=set())
                hp_aoe_buckets[b_key] = bucket
            bucket.hit_players.add(tgt)
            if not normal_pool and not shield_pool and not invuln_pool:
                bucket.uncovered_players.add(tgt)
                bucket.uncovered_dmg += eff_d

    # 战斗结束时关闭所有尚未卸除的减伤区间
    for tgt_map in active_open.values():
        for item in tgt_map.values():
            _close_interval(item, eff_end)

    # 6. 组装甘特图区间，并检测 NORMAL_MITIGATION 同目标重叠顶掉冲突
    final_intervals: list[MitigationInterval] = []
    normal_by_target: dict[int, list[MitigationInterval]] = defaultdict(list)
    cast_count_by_provider: dict[int, int] = defaultdict(int)
    wasted_count_by_provider: dict[int, int] = defaultdict(int)

    for item in closed_intervals:
        raw_end = closed_end_map.get(id(item), eff_end)
        clipped_start = max(eff_start, item.start_ms)
        clipped_end = min(eff_end, raw_end)
        if clipped_end <= clipped_start:
            continue

        is_wasted = item.mitigated_dmg <= 1e-6
        cast_count_by_provider[item.provider_id] += 1
        if is_wasted:
            wasted_count_by_provider[item.provider_id] += 1

        tgt_name = player_by_id[item.target_id].name
        prov_name = (
            player_by_id[item.provider_id].name
            if item.provider_id in player_by_id
            else f"Entity#{item.provider_id}"
        )
        interval_obj = MitigationInterval(
            target_id=item.target_id,
            target_name=tgt_name,
            provider_id=item.provider_id,
            provider_name=prov_name,
            buff_id=item.buff_id,
            buff_name=item.buff_name,
            channel=item.channel,
            ratio=item.ratio,
            start_ms=clipped_start,
            end_ms=clipped_end,
            mitigated_dmg=round(item.mitigated_dmg, 2),
            penetrate_hits_during=item.penetrate_hits_during,
            lifesaving_triggers=item.lifesaving_triggers,
            is_self_mitigation=(item.provider_id == item.target_id),
            is_wasted=is_wasted,
        )
        final_intervals.append(interval_obj)
        if item.channel == "NORMAL_MITIGATION":
            normal_by_target[item.target_id].append(interval_obj)

    final_intervals.sort(key=lambda iv: (iv.start_ms, iv.target_id, iv.buff_id))

    conflicts: list[MitigationOverlapConflict] = []
    overlap_wasted_by_provider: dict[int, int] = defaultdict(int)

    for tgt_id, iv_list in normal_by_target.items():
        iv_list.sort(key=lambda iv: (iv.start_ms, iv.end_ms))
        for i in range(len(iv_list)):
            a = iv_list[i]
            for j in range(i + 1, len(iv_list)):
                b = iv_list[j]
                if b.start_ms >= a.end_ms:
                    break
                ov_start = max(a.start_ms, b.start_ms)
                ov_end = min(a.end_ms, b.end_ms)
                if ov_end <= ov_start:
                    continue
                if a.ratio >= b.ratio:
                    dom, ovr = a, b
                else:
                    dom, ovr = b, a
                ov_dur = ov_end - ov_start
                overlap_wasted_by_provider[ovr.provider_id] += ov_dur
                conflicts.append(
                    MitigationOverlapConflict(
                        target_id=tgt_id,
                        target_name=dom.target_name,
                        overlap_start_ms=ov_start,
                        overlap_end_ms=ov_end,
                        overlap_duration_ms=ov_dur,
                        dominant_buff_id=dom.buff_id,
                        dominant_buff_name=dom.buff_name,
                        dominant_ratio=dom.ratio,
                        dominant_provider_id=dom.provider_id,
                        overridden_buff_id=ovr.buff_id,
                        overridden_buff_name=ovr.buff_name,
                        overridden_ratio=ovr.ratio,
                        overridden_provider_id=ovr.provider_id,
                    )
                )

    conflicts.sort(key=lambda c: (c.overlap_start_ms, c.target_id))

    uncovered_windows: list[UncoveredHighPressureWindow] = []
    for (_sec, sk_id), bucket in sorted(hp_aoe_buckets.items()):
        if bucket.uncovered_players:
            uncovered_windows.append(
                UncoveredHighPressureWindow(
                    ts_ms=bucket.ts_ms,
                    skill_id=sk_id,
                    uncovered_player_count=len(bucket.uncovered_players),
                    total_hit_player_count=len(bucket.hit_players),
                    total_uncovered_dmg=bucket.uncovered_dmg,
                )
            )

    # 7. 汇总各提供者减伤贡献榜单
    provider_ids = sorted(
        {
            *raid_mit_dmg.keys(),
            *self_mit_dmg.keys(),
            *shield_mit_dmg.keys(),
            *cast_count_by_provider.keys(),
        }
        & player_ids
    )
    summaries: list[PlayerMitigationSummary] = []
    for pid in provider_ids:
        player = player_by_id[pid]
        r_dmg = raid_mit_dmg[pid]
        s_dmg = self_mit_dmg[pid]
        sh_dmg = shield_mit_dmg[pid]
        summaries.append(
            PlayerMitigationSummary(
                player_id=pid,
                player_name=player.name,
                kungfu_id=player.kungfu_id,
                role=player.role,
                raid_mitigated_dmg=round(r_dmg, 2),
                self_mitigated_dmg=round(s_dmg, 2),
                shield_absorbed_dmg=round(sh_dmg, 2),
                total_mitigated_dmg=round(r_dmg + s_dmg + sh_dmg, 2),
                lifesaving_mitigation_count=lifesaving_cnt[pid],
                wasted_cast_count=wasted_count_by_provider[pid],
                total_cast_count=cast_count_by_provider[pid],
                overlap_wasted_ms=overlap_wasted_by_provider[pid],
            )
        )
    summaries.sort(key=lambda s: s.total_mitigated_dmg, reverse=True)

    return MitigationAnalysisResult(
        total_mitigated_dmg=round(sum(s.total_mitigated_dmg for s in summaries), 2),
        total_lifesaving_count=sum(s.lifesaving_mitigation_count for s in summaries),
        intervals=tuple(final_intervals),
        overlap_conflicts=tuple(conflicts),
        uncovered_high_pressure_windows=tuple(uncovered_windows),
        provider_summaries=tuple(summaries),
    )
