"""治疗深度分析器（溢出/护盾/欠疗盾/反事实救命治疗/高压窗口/保 T，纯内存核心层）。"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass

import polars as pl

from app.core.analyzers.hp_reconstruct import HpReconstructionResult, reconstruct_hp_timeline
from app.core.metadata import PatchMetadata
from app.core.parser.types import CanonicalEventType, ResolvedPlayer

_EVT_DAMAGE = int(CanonicalEventType.DAMAGE)
_EVT_HEAL = int(CanonicalEventType.HEAL)
_EVT_BUFF_ADD = int(CanonicalEventType.BUFF_ADD)
_EVT_BUFF_REFRESH = int(CanonicalEventType.BUFF_REFRESH)
_EVT_BUFF_REMOVE = int(CanonicalEventType.BUFF_REMOVE)
_EVT_DEATH = int(CanonicalEventType.DEATH)


@dataclass(frozen=True, slots=True)
class SkillHealBreakdown:
    """单技能治疗拆解明细。"""

    skill_id: int
    hits: int
    raw_heal: int
    eff_heal: int
    overheal: int
    heal_absorbed: int
    overheal_pct: float


@dataclass(frozen=True, slots=True)
class TargetHealBreakdown:
    """被治疗目标拆解明细。"""

    target_id: int
    target_name: str
    target_role: str
    raw_heal: int
    eff_heal: int
    overheal: int
    heal_absorbed: int
    shield_absorb: int


@dataclass(frozen=True, slots=True)
class HealerSummary:
    """单个治疗者（或提供治疗/护盾的玩家）综合治疗质量指标。"""

    player_id: int
    player_name: str
    kungfu_id: int
    role: str
    raw_heal: int
    eff_heal: int
    overheal: int
    overheal_pct: float
    raw_hps: float
    ehps: float
    shield_absorb_dmg: int
    combined_ehps: float
    heal_absorbed_by_shield: int
    low_hp_heal_amount: int
    low_hp_heal_count: int
    lifesaving_heal_count: int
    lifesaving_heal_amount: int
    burst_phase_eff_heal: int
    burst_phase_heal_share: float
    tank_eff_heal: int
    tank_heal_share: float
    by_skill: tuple[SkillHealBreakdown, ...]
    by_target: tuple[TargetHealBreakdown, ...]


@dataclass(frozen=True, slots=True)
class HealingAnalysisResult:
    """整场治疗深度分析汇总结果。"""

    duration_seconds: float
    total_raw_heal: int
    total_eff_heal: int
    total_overheal: int
    total_overheal_pct: float
    total_shield_absorb_dmg: int
    total_heal_absorbed_by_shield: int
    high_pressure_windows_ms: tuple[tuple[int, int], ...]
    healers: tuple[HealerSummary, ...]


def _merge_windows(windows: list[tuple[int, int]]) -> tuple[tuple[int, int], ...]:
    valid = sorted((max(0, s), max(0, e)) for s, e in windows if e > s)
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


def _in_any_window(ts_ms: int, windows: tuple[tuple[int, int], ...]) -> bool:
    for s, e in windows:
        if s <= ts_ms <= e:
            return True
        if ts_ms < s:
            break
    return False


def analyze_healing(
    events: pl.DataFrame,
    players: Sequence[ResolvedPlayer],
    metadata: PatchMetadata,
    *,
    boss_id: int,
    fight_duration_ms: int,
    start_ms: int | None = None,
    end_ms: int | None = None,
    low_hp_threshold: float = 0.35,
    lifesaving_window_ms: int = 2_500,
    hp_result: HpReconstructionResult | None = None,
) -> HealingAnalysisResult:
    """执行全维度治疗深度分析（原生溢出/护盾/欠疗盾/急救/反事实救命/高压/保 T）。"""
    eff_start = 0 if start_ms is None else max(0, start_ms)
    eff_end = fight_duration_ms if end_ms is None else max(eff_start, end_ms)
    duration_s = max((eff_end - eff_start) / 1000.0, 1e-6)

    if events.height == 0 or not players:
        return HealingAnalysisResult(
            duration_seconds=duration_s,
            total_raw_heal=0,
            total_eff_heal=0,
            total_overheal=0,
            total_overheal_pct=0.0,
            total_shield_absorb_dmg=0,
            total_heal_absorbed_by_shield=0,
            high_pressure_windows_ms=(),
            healers=(),
        )

    hp_recon = hp_result or reconstruct_hp_timeline(events, players)
    player_by_id = {p.player_id: p for p in players}
    player_ids = set(player_by_id.keys())
    tank_ids = {p.player_id for p in players if p.role == "TANK"}

    encounter = metadata.get_encounter(boss_id)
    high_pressure_skills = (
        frozenset(encounter.high_pressure_skills) if encounter is not None else frozenset()
    )
    shield_buff_ids = frozenset(
        b.buff_id
        for b in metadata.buff_registry.buffs
        if b.category == "SHIELD" or b.mitigation_channel == "SHIELD"
    )

    ts_list = events["ts_ms"].to_list()
    etypes = events["event_type"].to_list()
    sources = events["source_id"].to_list()
    targets = events["target_id"].to_list()
    skills = events["skill_id"].to_list()
    raw_vals = events["raw_val"].to_list()
    eff_vals = events["eff_val"].to_list()
    absorb_vals = events["absorb_val"].to_list()
    absorb_heal_vals = events["absorb_heal_val"].to_list()

    num_rows = events.height

    # 1. 检测高压 AOE 窗口（优先配置表高压技能 + 全团每秒承伤峰值自动检测）
    raw_windows: list[tuple[int, int]] = []
    raid_dmg_per_sec: dict[int, int] = defaultdict(int)

    for idx in range(num_rows):
        ts = int(ts_list[idx])
        if ts < eff_start or ts > eff_end:
            continue
        if int(etypes[idx]) == _EVT_DAMAGE and int(targets[idx]) in player_ids:
            eff_d = max(0, int(eff_vals[idx]))
            raid_dmg_per_sec[ts // 1000] += eff_d + max(0, int(absorb_vals[idx]))
            if int(skills[idx]) in high_pressure_skills:
                raw_windows.append((max(eff_start, ts - 1_000), min(eff_end, ts + 4_000)))

    if not raw_windows and raid_dmg_per_sec:
        vals = list(raid_dmg_per_sec.values())
        mean_v = sum(vals) / len(vals)
        var_v = sum((v - mean_v) ** 2 for v in vals) / len(vals)
        threshold = mean_v + 1.5 * math.sqrt(var_v)
        for sec, dmg in raid_dmg_per_sec.items():
            if dmg >= threshold and dmg > 0:
                raw_windows.append((max(eff_start, sec * 1000), min(eff_end, (sec + 2) * 1000)))

    high_pressure_windows = _merge_windows(raw_windows)

    # 2. 预先按玩家分组收集目标血量变更事件（供反事实救命治疗 2.5s 向前扫描使用）
    # 元组结构: (row_idx, ts_ms, etype, eff_val)
    player_hp_events: dict[int, list[tuple[int, int, int, int]]] = defaultdict(list)
    for idx in range(num_rows):
        et = int(etypes[idx])
        tgt = int(targets[idx])
        if tgt in player_ids and et in (_EVT_DAMAGE, _EVT_HEAL, _EVT_DEATH):
            player_hp_events[tgt].append((idx, int(ts_list[idx]), et, int(eff_vals[idx])))

    row_to_player_ev_pos: dict[int, int] = {}
    for ev_list in player_hp_events.values():
        for pos, (r_idx, _t, _et, _v) in enumerate(ev_list):
            row_to_player_ev_pos[r_idx] = pos

    # 3. 逐行扫描事件流：维护活跃护盾提供者池 + 汇总治疗/护盾/急救/反事实救命
    # active_shields[target_id][buff_id] = provider_id
    active_shields: dict[int, dict[int, int]] = defaultdict(dict)

    healer_raw: dict[int, int] = defaultdict(int)
    healer_eff: dict[int, int] = defaultdict(int)
    healer_overheal: dict[int, int] = defaultdict(int)
    healer_shield_absorb: dict[int, int] = defaultdict(int)
    healer_heal_absorbed: dict[int, int] = defaultdict(int)
    healer_low_hp_amt: dict[int, int] = defaultdict(int)
    healer_low_hp_cnt: dict[int, int] = defaultdict(int)
    healer_lifesaving_cnt: dict[int, int] = defaultdict(int)
    healer_lifesaving_amt: dict[int, int] = defaultdict(int)
    healer_burst_eff: dict[int, int] = defaultdict(int)
    healer_tank_eff: dict[int, int] = defaultdict(int)

    # 三维拆解：skill_agg[healer_id][skill_id] = [hits, raw, eff, overheal, absorb_heal]
    skill_agg: dict[int, dict[int, list[int]]] = defaultdict(dict)
    # target_agg[healer_id][target_id] = [raw, eff, overheal, absorb_heal, shield_absorb]
    target_agg: dict[int, dict[int, list[int]]] = defaultdict(dict)

    total_burst_eff_heal = 0
    total_tank_eff_heal = 0

    for idx in range(num_rows):
        ts = int(ts_list[idx])
        if ts > eff_end:
            break
        et = int(etypes[idx])
        src = int(sources[idx])
        tgt = int(targets[idx])
        sk = int(skills[idx])

        # 维护护盾 Buff 状态（从 t=0 起维护）
        if et in (_EVT_BUFF_ADD, _EVT_BUFF_REFRESH, _EVT_BUFF_REMOVE) and tgt in player_ids:
            if sk in shield_buff_ids:
                if et == _EVT_BUFF_REMOVE:
                    active_shields[tgt].pop(sk, None)
                elif src in player_ids:
                    active_shields[tgt][sk] = src
            continue

        if et == _EVT_DEATH and tgt in player_ids:
            active_shields[tgt].clear()
            continue

        if ts < eff_start:
            continue

        # 护盾化解伤害核算（DAMAGE.absorb_val > 0）
        if et == _EVT_DAMAGE and tgt in player_ids:
            abs_dmg = max(0, int(absorb_vals[idx]))
            if abs_dmg > 0 and active_shields[tgt]:
                providers = list(active_shields[tgt].values())
                share = abs_dmg // len(providers)
                remainder = abs_dmg - share * len(providers)
                for p_i, prov in enumerate(providers):
                    val = share + (remainder if p_i == 0 else 0)
                    healer_shield_absorb[prov] += val
                    t_bucket = target_agg[prov].get(tgt)
                    if t_bucket is None:
                        t_bucket = [0, 0, 0, 0, 0]
                        target_agg[prov][tgt] = t_bucket
                    t_bucket[4] += val
            continue

        if et != _EVT_HEAL or src not in player_ids:
            continue

        raw_h = max(0, int(raw_vals[idx]))
        eff_h = max(0, int(eff_vals[idx]))
        abs_h = max(0, int(absorb_heal_vals[idx]))
        over_h = max(0, raw_h - eff_h - abs_h)

        healer_raw[src] += raw_h
        healer_eff[src] += eff_h
        healer_overheal[src] += over_h
        healer_heal_absorbed[src] += abs_h

        s_bucket = skill_agg[src].get(sk)
        if s_bucket is None:
            s_bucket = [0, 0, 0, 0, 0]
            skill_agg[src][sk] = s_bucket
        s_bucket[0] += 1
        s_bucket[1] += raw_h
        s_bucket[2] += eff_h
        s_bucket[3] += over_h
        s_bucket[4] += abs_h

        if tgt in player_ids:
            t_bucket = target_agg[src].get(tgt)
            if t_bucket is None:
                t_bucket = [0, 0, 0, 0, 0]
                target_agg[src][tgt] = t_bucket
            t_bucket[0] += raw_h
            t_bucket[1] += eff_h
            t_bucket[2] += over_h
            t_bucket[3] += abs_h

        if eff_h > 0 and tgt in player_ids:
            if _in_any_window(ts, high_pressure_windows):
                healer_burst_eff[src] += eff_h
                total_burst_eff_heal += eff_h
            if tgt in tank_ids:
                healer_tank_eff[src] += eff_h
                total_tank_eff_heal += eff_h

            # 低血量急救判定（受治前重构血量 < low_hp_threshold）
            max_hp = hp_recon.calibrated_max_hp.get(tgt, player_by_id[tgt].max_hp)
            hp_before = hp_recon.row_hp_before.get(idx, max_hp)
            if max_hp > 0 and (hp_before / max_hp) < low_hp_threshold:
                healer_low_hp_amt[src] += eff_h
                healer_low_hp_cnt[src] += 1

            # 反事实救命治疗判定：扣除该次有效治疗 eff_h 后，扫描 [ts, ts + 2.5s] 承伤演化
            hp_after = hp_recon.row_hp_after.get(idx, hp_before + eff_h)
            ev_pos = row_to_player_ev_pos.get(idx)
            if ev_pos is not None:
                p_evs = player_hp_events[tgt]
                cf_hp = hp_after - eff_h
                window_end = ts + lifesaving_window_ms
                died_in_window = False
                would_die_without_heal = False
                for next_pos in range(ev_pos + 1, len(p_evs)):
                    _n_row, n_ts, n_et, n_eff = p_evs[next_pos]
                    if n_ts > window_end:
                        break
                    if n_et == _EVT_DEATH:
                        died_in_window = True
                        break
                    if n_et == _EVT_DAMAGE:
                        cf_hp -= max(0, n_eff)
                        if cf_hp <= 0:
                            would_die_without_heal = True
                    elif n_et == _EVT_HEAL:
                        cf_hp = min(max_hp, cf_hp + max(0, n_eff))

                if not died_in_window and would_die_without_heal:
                    healer_lifesaving_cnt[src] += 1
                    healer_lifesaving_amt[src] += eff_h

    # 4. 聚合输出所有参与治疗或提供护盾的玩家摘要（按综合有效治疗降序）
    active_healer_ids = sorted(
        {
            *healer_raw.keys(),
            *healer_shield_absorb.keys(),
            *(p.player_id for p in players if p.role == "HEALER"),
        }
    )

    healer_summaries: list[HealerSummary] = []
    for pid in active_healer_ids:
        player = player_by_id[pid]
        raw_h = healer_raw[pid]
        eff_h = healer_eff[pid]
        over_h = healer_overheal[pid]
        shield_h = healer_shield_absorb[pid]
        abs_h = healer_heal_absorbed[pid]

        over_pct = (over_h / raw_h * 100.0) if raw_h > 0 else 0.0
        burst_share = (
            healer_burst_eff[pid] / total_burst_eff_heal if total_burst_eff_heal > 0 else 0.0
        )
        tank_share = healer_tank_eff[pid] / total_tank_eff_heal if total_tank_eff_heal > 0 else 0.0

        skills_breakdown = tuple(
            SkillHealBreakdown(
                skill_id=sk_id,
                hits=vals[0],
                raw_heal=vals[1],
                eff_heal=vals[2],
                overheal=vals[3],
                heal_absorbed=vals[4],
                overheal_pct=round((vals[3] / vals[1] * 100.0) if vals[1] > 0 else 0.0, 2),
            )
            for sk_id, vals in sorted(skill_agg[pid].items(), key=lambda kv: kv[1][2], reverse=True)
        )

        targets_breakdown = tuple(
            TargetHealBreakdown(
                target_id=t_id,
                target_name=player_by_id[t_id].name,
                target_role=player_by_id[t_id].role,
                raw_heal=vals[0],
                eff_heal=vals[1],
                overheal=vals[2],
                heal_absorbed=vals[3],
                shield_absorb=vals[4],
            )
            for t_id, vals in sorted(
                target_agg[pid].items(), key=lambda kv: kv[1][1] + kv[1][4], reverse=True
            )
        )

        healer_summaries.append(
            HealerSummary(
                player_id=pid,
                player_name=player.name,
                kungfu_id=player.kungfu_id,
                role=player.role,
                raw_heal=raw_h,
                eff_heal=eff_h,
                overheal=over_h,
                overheal_pct=round(over_pct, 2),
                raw_hps=round(raw_h / duration_s, 2),
                ehps=round(eff_h / duration_s, 2),
                shield_absorb_dmg=shield_h,
                combined_ehps=round((eff_h + shield_h) / duration_s, 2),
                heal_absorbed_by_shield=abs_h,
                low_hp_heal_amount=healer_low_hp_amt[pid],
                low_hp_heal_count=healer_low_hp_cnt[pid],
                lifesaving_heal_count=healer_lifesaving_cnt[pid],
                lifesaving_heal_amount=healer_lifesaving_amt[pid],
                burst_phase_eff_heal=healer_burst_eff[pid],
                burst_phase_heal_share=round(burst_share, 4),
                tank_eff_heal=healer_tank_eff[pid],
                tank_heal_share=round(tank_share, 4),
                by_skill=skills_breakdown,
                by_target=targets_breakdown,
            )
        )

    healer_summaries.sort(key=lambda item: item.combined_ehps, reverse=True)

    total_raw = sum(h.raw_heal for h in healer_summaries)
    total_eff = sum(h.eff_heal for h in healer_summaries)
    total_over = sum(h.overheal for h in healer_summaries)
    total_shield = sum(h.shield_absorb_dmg for h in healer_summaries)
    total_absorbed = sum(h.heal_absorbed_by_shield for h in healer_summaries)

    return HealingAnalysisResult(
        duration_seconds=duration_s,
        total_raw_heal=total_raw,
        total_eff_heal=total_eff,
        total_overheal=total_over,
        total_overheal_pct=round((total_over / total_raw * 100.0) if total_raw > 0 else 0.0, 2),
        total_shield_absorb_dmg=total_shield,
        total_heal_absorbed_by_shield=total_absorbed,
        high_pressure_windows_ms=high_pressure_windows,
        healers=tuple(healer_summaries),
    )
