"""死亡复盘与自动死因诊断分析器（Death Recap，纯内存核心层）。

严格遵守合规文案约束：
- 所有自动诊断标签采用客观中性表述，严禁出现任何侮辱性或情绪化词汇。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import polars as pl

from app.core.analyzers.hp_reconstruct import HpReconstructionResult, reconstruct_hp_timeline
from app.core.metadata import PatchMetadata
from app.core.parser.types import CanonicalEventType, EventFlags, ResolvedPlayer

_EVT_DAMAGE = int(CanonicalEventType.DAMAGE)
_EVT_HEAL = int(CanonicalEventType.HEAL)
_EVT_BUFF_ADD = int(CanonicalEventType.BUFF_ADD)
_EVT_BUFF_REFRESH = int(CanonicalEventType.BUFF_REFRESH)
_EVT_BUFF_REMOVE = int(CanonicalEventType.BUFF_REMOVE)
_EVT_CAST_START = int(CanonicalEventType.CAST_START)
_EVT_DEATH = int(CanonicalEventType.DEATH)
_FLAG_IS_AVOIDABLE = int(EventFlags.IS_AVOIDABLE)


@dataclass(frozen=True, slots=True)
class DeathRecapEvent:
    """致死前逐帧回放流水单条事件。"""

    frame: int
    ts_ms: int
    relative_ms: int
    category: str  # "DAMAGE" | "HEAL" | "BUFF_ADD" | "BUFF_REMOVE" | "BOSS_CAST" | "DEATH"
    source_id: int
    target_id: int
    skill_id: int
    raw_val: int
    eff_val: int
    absorb_val: int
    absorb_heal_val: int
    overkill: int
    hp_after: int
    hp_pct_after: float
    active_mitigation_buff_ids: tuple[int, ...]
    active_debuff_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class BattleRezInfo:
    """阵亡后战复追踪信息。"""

    rez_time_ms: int
    rez_buff_id: int
    rez_source_id: int
    survived_after_rez_ms: int


@dataclass(frozen=True, slots=True)
class DeathRecord:
    """单次玩家死亡完整复盘记录。"""

    death_order: int
    is_first_death: bool
    player_id: int
    player_name: str
    kungfu_id: int
    role: str
    death_frame: int
    death_time_ms: int
    killer_id: int
    killing_skill_id: int
    killing_raw_val: int
    killing_eff_val: int
    overkill: int
    diagnosis_tags: tuple[str, ...]
    recap_events: tuple[DeathRecapEvent, ...]
    battle_rez: BattleRezInfo | None


@dataclass(frozen=True, slots=True)
class DeathAnalysisResult:
    """整场死亡复盘汇总结果。"""

    total_deaths: int
    first_death_player_id: int | None
    deaths: tuple[DeathRecord, ...]


def analyze_deaths(
    events: pl.DataFrame,
    players: Sequence[ResolvedPlayer],
    metadata: PatchMetadata,
    *,
    boss_id: int,
    fight_duration_ms: int,
    start_ms: int | None = None,
    end_ms: int | None = None,
    recap_window_ms: int = 15_000,
    hp_result: HpReconstructionResult | None = None,
) -> DeathAnalysisResult:
    """提取全部玩家死亡记录、致死前 N 秒逐帧流水、自动死因标签与战复追踪。"""
    if events.height == 0 or not players:
        return DeathAnalysisResult(total_deaths=0, first_death_player_id=None, deaths=())

    hp_recon = hp_result or reconstruct_hp_timeline(events, players)
    player_by_id = {p.player_id: p for p in players}
    player_ids = set(player_by_id.keys())

    encounter = metadata.get_encounter(boss_id)
    instant_kill_skills = frozenset(encounter.instant_kill_skill_ids) if encounter else frozenset()
    avoidable_skills = (
        frozenset(r.skill_id for r in encounter.avoidable_skills) if encounter else frozenset()
    )
    must_dispel_debuffs = (
        frozenset(r.buff_id for r in encounter.dispel_debuffs if r.must_dispel)
        if encounter
        else frozenset()
    )

    mitigation_buff_ids = frozenset(
        b.buff_id
        for b in metadata.buff_registry.buffs
        if b.mitigation_channel in ("NORMAL_MITIGATION", "INVULN", "SHIELD")
    )
    normal_or_invuln_mit_ids = frozenset(
        b.buff_id
        for b in metadata.buff_registry.buffs
        if b.mitigation_channel in ("NORMAL_MITIGATION", "INVULN")
    )
    battle_rez_ids = metadata.battle_rez_buff_ids()

    # 提取事件数组（按行顺序，从 t=0 起维护玩家减伤/易伤/驱散 Debuff 状态）
    frames = events["frame"].to_list()
    ts_list = events["ts_ms"].to_list()
    etypes = events["event_type"].to_list()
    sources = events["source_id"].to_list()
    targets = events["target_id"].to_list()
    skills = events["skill_id"].to_list()
    flags_list = events["flags"].to_list()
    raw_vals = events["raw_val"].to_list()
    eff_vals = events["eff_val"].to_list()
    absorb_vals = events["absorb_val"].to_list()
    absorb_heal_vals = events["absorb_heal_val"].to_list()
    overkills = events["overkill"].to_list()

    num_rows = events.height
    # 维护玩家当前生效减伤与需驱散 Debuff 挂载时刻
    active_mit: dict[int, set[int]] = {pid: set() for pid in player_ids}
    active_dispel_start: dict[int, dict[int, int]] = {pid: {} for pid in player_ids}
    last_self_mit_used_ms: dict[int, int] = {}

    # 记录每行事件快照下目标玩家的减伤/Debuff 集合（仅为死亡回放提供准确逐帧状态）
    row_mit_snapshot: dict[int, tuple[int, ...]] = {}
    row_debuff_snapshot: dict[int, tuple[int, ...]] = {}
    death_rows: list[int] = []

    # 预先收集玩家各次战复起效事件与后续再次死亡时间
    rez_events_by_player: dict[int, list[tuple[int, int, int]]] = {pid: [] for pid in player_ids}
    death_times_by_player: dict[int, list[int]] = {pid: [] for pid in player_ids}

    for row_idx in range(num_rows):
        et = int(etypes[row_idx])
        ts = int(ts_list[row_idx])
        src = int(sources[row_idx])
        tgt = int(targets[row_idx])
        sk = int(skills[row_idx])

        if et in (_EVT_BUFF_ADD, _EVT_BUFF_REFRESH, _EVT_BUFF_REMOVE) and tgt in player_ids:
            if et == _EVT_BUFF_REMOVE:
                active_mit[tgt].discard(sk)
                active_dispel_start[tgt].pop(sk, None)
            else:
                if sk in mitigation_buff_ids:
                    active_mit[tgt].add(sk)
                if sk in must_dispel_debuffs:
                    active_dispel_start[tgt].setdefault(sk, ts)
                if sk in battle_rez_ids:
                    rez_events_by_player[tgt].append((ts, sk, src))
                kf = metadata.get_kungfu(player_by_id[tgt].kungfu_id)
                if kf is not None and sk in kf.self_mitigation_buff_ids:
                    last_self_mit_used_ms[tgt] = ts

            row_mit_snapshot[row_idx] = tuple(sorted(active_mit[tgt]))
            row_debuff_snapshot[row_idx] = tuple(sorted(active_dispel_start[tgt].keys()))
        elif et in (_EVT_DAMAGE, _EVT_HEAL, _EVT_DEATH) and tgt in player_ids:
            row_mit_snapshot[row_idx] = tuple(sorted(active_mit[tgt]))
            row_debuff_snapshot[row_idx] = tuple(sorted(active_dispel_start[tgt].keys()))
            if et == _EVT_DEATH:
                death_times_by_player[tgt].append(ts)
                if (start_ms is None or ts >= start_ms) and (end_ms is None or ts <= end_ms):
                    death_rows.append(row_idx)
                # 死亡清除活跃状态，为战复后的第二次存活做干净重置
                active_mit[tgt].clear()
                active_dispel_start[tgt].clear()

    # 重新扫一遍维护每条死亡时的精确诊断上下文（含自保冷却与驱散挂载时长）
    records: list[DeathRecord] = []
    for order, d_row in enumerate(death_rows, start=1):
        pid = int(targets[d_row])
        player = player_by_id[pid]
        d_ts = int(ts_list[d_row])
        d_frame = int(frames[d_row])
        killer_id = int(sources[d_row])
        killing_skill = int(skills[d_row])
        killing_raw = int(raw_vals[d_row])
        killing_eff = int(eff_vals[d_row])
        overkill = int(overkills[d_row]) or max(0, killing_raw - killing_eff)
        max_hp = hp_recon.calibrated_max_hp.get(pid, player.max_hp)

        win_start = max(0, d_ts - recap_window_ms)
        recap_items: list[DeathRecapEvent] = []
        last_known_hp = max_hp

        # 诊断统计指标
        avoidable_hit_in_5s = False
        dmg_in_3500ms = 0
        eff_heal_in_3500ms = 0
        self_mit_used_in_45s = False
        kf = metadata.get_kungfu(player.kungfu_id)
        self_mit_ids = frozenset(kf.self_mitigation_buff_ids) if kf is not None else frozenset()

        # 检查致死前 45s 是否使用过自身减伤，以及致死瞬间身上是否带超时需驱散 Debuff
        dispel_attached_at: dict[int, int] = {}
        for r_idx in range(d_row + 1):
            r_ts = int(ts_list[r_idx])
            r_et = int(etypes[r_idx])
            r_tgt = int(targets[r_idx])
            r_sk = int(skills[r_idx])
            if r_tgt == pid and r_et in (_EVT_BUFF_ADD, _EVT_BUFF_REFRESH, _EVT_BUFF_REMOVE):
                if r_et == _EVT_BUFF_REMOVE:
                    dispel_attached_at.pop(r_sk, None)
                else:
                    if r_sk in must_dispel_debuffs:
                        dispel_attached_at.setdefault(r_sk, r_ts)
                    if r_sk in self_mit_ids and d_ts - 45_000 <= r_ts <= d_ts:
                        self_mit_used_in_45s = True
            elif r_tgt == pid and r_et == _EVT_DEATH and r_idx < d_row:
                dispel_attached_at.clear()

        # 构建 [d_ts - recap_window_ms, d_ts] 逐帧流水
        for r_idx in range(d_row + 1):
            r_ts = int(ts_list[r_idx])
            if r_ts < win_start:
                if r_idx in hp_recon.row_hp_after and int(targets[r_idx]) == pid:
                    last_known_hp = hp_recon.row_hp_after[r_idx]
                continue

            r_et = int(etypes[r_idx])
            r_src = int(sources[r_idx])
            r_tgt = int(targets[r_idx])
            r_sk = int(skills[r_idx])

            if r_tgt == pid and r_et in (_EVT_DAMAGE, _EVT_HEAL, _EVT_DEATH):
                r_raw = int(raw_vals[r_idx])
                r_eff = int(eff_vals[r_idx])
                r_abs = int(absorb_vals[r_idx])
                r_abs_h = int(absorb_heal_vals[r_idx])
                r_ok = int(overkills[r_idx])
                r_flags = int(flags_list[r_idx])
                hp_after = hp_recon.row_hp_after.get(r_idx, last_known_hp)
                last_known_hp = hp_after

                if r_et == _EVT_DAMAGE:
                    cat = "DAMAGE"
                    if d_ts - 5_000 <= r_ts <= d_ts and (
                        bool(r_flags & _FLAG_IS_AVOIDABLE) or r_sk in avoidable_skills
                    ):
                        avoidable_hit_in_5s = True
                    if d_ts - 3_500 <= r_ts <= d_ts:
                        dmg_in_3500ms += max(0, r_eff)
                elif r_et == _EVT_HEAL:
                    cat = "HEAL"
                    if d_ts - 3_500 <= r_ts <= d_ts:
                        eff_heal_in_3500ms += max(0, r_eff)
                else:
                    cat = "DEATH"
                    if r_sk in avoidable_skills:
                        avoidable_hit_in_5s = True

                recap_items.append(
                    DeathRecapEvent(
                        frame=int(frames[r_idx]),
                        ts_ms=r_ts,
                        relative_ms=r_ts - d_ts,
                        category=cat,
                        source_id=r_src,
                        target_id=r_tgt,
                        skill_id=r_sk,
                        raw_val=r_raw,
                        eff_val=r_eff,
                        absorb_val=r_abs,
                        absorb_heal_val=r_abs_h,
                        overkill=r_ok,
                        hp_after=hp_after,
                        hp_pct_after=round(min(1.0, max(0.0, hp_after / max(1, max_hp))), 6),
                        active_mitigation_buff_ids=row_mit_snapshot.get(r_idx, ()),
                        active_debuff_ids=row_debuff_snapshot.get(r_idx, ()),
                    )
                )
            elif r_tgt == pid and r_et in (_EVT_BUFF_ADD, _EVT_BUFF_REFRESH, _EVT_BUFF_REMOVE):
                if r_sk in mitigation_buff_ids or r_sk in must_dispel_debuffs:
                    cat = "BUFF_REMOVE" if r_et == _EVT_BUFF_REMOVE else "BUFF_ADD"
                    recap_items.append(
                        DeathRecapEvent(
                            frame=int(frames[r_idx]),
                            ts_ms=r_ts,
                            relative_ms=r_ts - d_ts,
                            category=cat,
                            source_id=r_src,
                            target_id=r_tgt,
                            skill_id=r_sk,
                            raw_val=0,
                            eff_val=0,
                            absorb_val=0,
                            absorb_heal_val=0,
                            overkill=0,
                            hp_after=last_known_hp,
                            hp_pct_after=round(
                                min(1.0, max(0.0, last_known_hp / max(1, max_hp))), 6
                            ),
                            active_mitigation_buff_ids=row_mit_snapshot.get(r_idx, ()),
                            active_debuff_ids=row_debuff_snapshot.get(r_idx, ()),
                        )
                    )
            elif r_et == _EVT_CAST_START and r_src not in player_ids:
                # 同期 Boss / 小怪关键读条
                recap_items.append(
                    DeathRecapEvent(
                        frame=int(frames[r_idx]),
                        ts_ms=r_ts,
                        relative_ms=r_ts - d_ts,
                        category="BOSS_CAST",
                        source_id=r_src,
                        target_id=r_tgt,
                        skill_id=r_sk,
                        raw_val=0,
                        eff_val=0,
                        absorb_val=0,
                        absorb_heal_val=0,
                        overkill=0,
                        hp_after=last_known_hp,
                        hp_pct_after=round(min(1.0, max(0.0, last_known_hp / max(1, max_hp))), 6),
                        active_mitigation_buff_ids=(),
                        active_debuff_ids=(),
                    )
                )

        # 自动死因诊断标签（全部严格客观中性）
        tags: list[str] = []
        is_instant_kill = (killing_raw > 1.2 * max_hp) or (killing_skill in instant_kill_skills)
        if is_instant_kill:
            tags.append("机制秒杀")

        if avoidable_hit_in_5s:
            tags.append("可规避伤害致死")

        if any((d_ts - attached_ts) >= 3_000 for attached_ts in dispel_attached_at.values()):
            tags.append("驱散超时")

        if not is_instant_kill:
            mit_at_death = set(row_mit_snapshot.get(d_row, ()))
            has_normal_mit = bool(mit_at_death & normal_or_invuln_mit_ids)
            if not has_normal_mit and self_mit_ids and not self_mit_used_in_45s:
                tags.append("未开可用减伤")

            if dmg_in_3500ms >= int(0.35 * max_hp) and eff_heal_in_3500ms < int(0.10 * max_hp):
                tags.append("治疗断档")

        # 战复追踪：寻找本次死亡之后、下次死亡之前最早的一次战复起效 Buff
        next_death_ts = fight_duration_ms
        for later_d in death_times_by_player[pid]:
            if later_d > d_ts:
                next_death_ts = later_d
                break

        rez_info: BattleRezInfo | None = None
        for r_ts, r_buff_id, r_src_id in rez_events_by_player[pid]:
            if d_ts < r_ts <= next_death_ts:
                rez_info = BattleRezInfo(
                    rez_time_ms=r_ts,
                    rez_buff_id=r_buff_id,
                    rez_source_id=r_src_id,
                    survived_after_rez_ms=max(0, next_death_ts - r_ts),
                )
                break

        records.append(
            DeathRecord(
                death_order=order,
                is_first_death=(order == 1),
                player_id=pid,
                player_name=player.name,
                kungfu_id=player.kungfu_id,
                role=player.role,
                death_frame=d_frame,
                death_time_ms=d_ts,
                killer_id=killer_id,
                killing_skill_id=killing_skill,
                killing_raw_val=killing_raw,
                killing_eff_val=killing_eff,
                overkill=overkill,
                diagnosis_tags=tuple(tags),
                recap_events=tuple(recap_items),
                battle_rez=rez_info,
            )
        )

    return DeathAnalysisResult(
        total_deaths=len(records),
        first_death_player_id=records[0].player_id if records else None,
        deaths=tuple(records),
    )
