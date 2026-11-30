"""单遍事件流增量差分反事实重演引擎（Numba @njit 加速，纯内存计算层）。

核心性能与数学保证：
1. 严格单遍扫描事件流（O(E) 复杂度，每条伤害事件仅对当前活跃外部提供者集合 S(e) 做局部差分），
   严禁 O(N * E) 重复遍历 25 遍事件流！
2. 一次扫描同时产出：nDPS、pDPS、rDPS（对数权重比例归一化，严格守恒）、imDPS（自动消解
   同源不叠加增益冗余重叠）、credit_matrix（桑基图归因矩阵）及供 outer_marginal.py 极速
   换人模拟使用的预聚合虚拟人增益响应张量。
3. 完整支持任意时间切片 [start_ms, end_ms]（状态机从 t=0 起维护 Buff 上下文，确保切片起点
   已生效的常驻 Buff 不丢失）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray

from app.core.engine.multipliers import (
    NUM_PLAYER_STAT_COLS,
    SCOPE_PARTY,
    SCOPE_RAID,
    SCOPE_SELF,
    SCOPE_TARGET_DEBUFF,
    SNAPSHOT_ON_CAST,
    STACK_RULE_STACK,
    STAT_BASE_ATTACK,
    STAT_CRIT_EFFECT,
    STAT_CRIT_RATE,
    STAT_FINAL_ATTACK,
    STAT_OVERCOME_RATE,
    STAT_PARTY_ID,
    STAT_PRIMARY_RATIO,
    STAT_STRAIN_RATE,
    STAT_TARGET_BASE_DEF,
    CompiledBuffTable,
    compile_buff_table,
    evaluate_active_instances_multiplier,
    typed_njit,
)
from app.core.metadata import Difficulty, PatchMetadata, load_patch_metadata
from app.core.parser.types import CanonicalEventType, EventFlags, ParsedFight, ResolvedPlayer

# 与 CanonicalEventType 对齐的整型常量（供 @njit 内核直接使用）
_EVT_DAMAGE = int(CanonicalEventType.DAMAGE)
_EVT_BUFF_ADD = int(CanonicalEventType.BUFF_ADD)
_EVT_BUFF_REFRESH = int(CanonicalEventType.BUFF_REFRESH)
_EVT_BUFF_REMOVE = int(CanonicalEventType.BUFF_REMOVE)
_EVT_CAST_START = int(CanonicalEventType.CAST_START)
_FLAG_IS_PERIODIC = int(EventFlags.IS_PERIODIC)

# 每个事件最多活跃外部 Buff 实例上界（25人团实战极少超过 32，预留 256 安全空间）
_MAX_ACTIVE_INSTANCES = 256
# 快照哈希槽位容量（单场 (player, target, skill) 施放快照槽）
_SNAPSHOT_SLOTS = 64


@dataclass(frozen=True, slots=True)
class PreparedFightArrays:
    """将 ParsedFight 编译为连续 NumPy 数组，可跨时间切片与换人模拟零拷贝复用。"""

    players: tuple[ResolvedPlayer, ...]
    player_id_to_idx: dict[int, int]
    party_id_to_slot: dict[int, int]
    num_players: int
    num_targets: int
    num_parties: int
    fight_duration_ms: int
    active_duration_ms: int
    buff_table: CompiledBuffTable

    # 玩家级连续数组
    player_stats: NDArray[np.float64]  # shape = (N, NUM_PLAYER_STAT_COLS)
    player_party_slot: NDArray[np.int32]  # shape = (N,)
    player_is_dps: NDArray[np.int8]  # shape = (N,)
    player_excluded_default: NDArray[np.int8]  # shape = (N,)

    # 事件流连续数组（长度 = E）
    ts_ms: NDArray[np.int64]
    event_type: NDArray[np.int8]
    source_pidx: NDArray[np.int32]
    target_pidx: NDArray[np.int32]
    target_tidx: NDArray[np.int32]
    buff_slot: NDArray[np.int32]
    skill_id: NDArray[np.int32]
    skill_level: NDArray[np.int16]
    flags: NDArray[np.int16]
    eff_val: NDArray[np.float64]


@dataclass(frozen=True, slots=True)
class VirtualPrecomputedTensors:
    """供 outer_marginal.py 亚毫秒级换人重算使用的预聚合虚拟人响应张量。"""

    # RAID_ONLY 模式（虚拟人仅享受全团增益 + 目标易伤，不吃小队增益）
    raid_only_obs_dmg: NDArray[np.float64]  # shape = (N,)
    raid_only_loss_dmg: NDArray[np.float64]  # shape = (N, N)  [dps_j, removed_k]

    # SLOT_REPLACE 模式（虚拟人顶替至小队槽位 slot_p，享受全团 + 目标易伤 + 该小队增益）
    slot_obs_dmg: NDArray[np.float64]  # shape = (P, N)  [slot_p, dps_j]
    slot_loss_dmg: NDArray[np.float64]  # shape = (P, N, N)  [slot_p, dps_j, removed_k]


@dataclass(frozen=True, slots=True)
class CounterfactualResult:
    """单遍反事实重演完整结果。"""

    player_ids: tuple[int, ...]
    duration_seconds: float
    start_ms: int
    end_ms: int
    total_raid_dps: float

    # 按玩家顺序排列的 float64 指标数组
    ndps: NDArray[np.float64]
    pdps: NDArray[np.float64]
    rdps: NDArray[np.float64]
    imdps: NDArray[np.float64]

    # 原始累计伤害量（float64，便于精准合并与校验）
    obs_damage: NDArray[np.float64]
    base_damage: NDArray[np.float64]
    rdps_credit_damage: NDArray[np.float64]
    im_buff_loss_damage: NDArray[np.float64]

    # 增益归因矩阵 credit_matrix[provider_idx, receiver_idx]（单位：DPS）
    credit_matrix_dps: NDArray[np.float64]

    # 外边际极速模拟器预聚合张量
    virtual_tensors: VirtualPrecomputedTensors


def prepare_fight_arrays(
    fight: ParsedFight,
    *,
    metadata: PatchMetadata | None = None,
) -> PreparedFightArrays:
    """将 ParsedFight 与版本化元数据编译为 Numba 可直接消费的连续 NumPy 数组。"""
    meta = metadata or load_patch_metadata("2026_s2_v130")
    difficulty: Difficulty
    if fight.difficulty == "NORMAL_25":
        difficulty = "NORMAL_25"
    elif fight.difficulty == "NORMAL_10":
        difficulty = "NORMAL_10"
    else:
        difficulty = "HEROIC_25"
    buff_table = compile_buff_table(meta, difficulty=difficulty)
    def_profile = meta.level_constants.boss_default_defense.for_difficulty(difficulty)

    players = fight.players
    num_players = len(players)
    player_id_to_idx = {p.player_id: idx for idx, p in enumerate(players)}

    unique_parties = sorted({p.party_id for p in players}) or [1]
    party_id_to_slot = {pid: idx for idx, pid in enumerate(unique_parties)}
    num_parties = len(unique_parties)

    player_stats = np.zeros((num_players, NUM_PLAYER_STAT_COLS), dtype=np.float64)
    player_party_slot = np.zeros(num_players, dtype=np.int32)
    player_is_dps = np.zeros(num_players, dtype=np.int8)
    player_excluded_default = np.zeros(num_players, dtype=np.int8)

    for idx, p in enumerate(players):
        kf = meta.get_kungfu(p.kungfu_id)
        target_def = (
            def_profile.physical_defense_rate
            if (kf is not None and kf.damage_type == "PHYSICAL")
            else def_profile.magical_defense_rate
        )
        p_slot = party_id_to_slot[p.party_id]
        player_party_slot[idx] = p_slot
        player_is_dps[idx] = 1 if p.role == "DPS" else 0
        player_excluded_default[idx] = 1 if p.excluded_from_omdps else 0

        player_stats[idx, STAT_FINAL_ATTACK] = float(p.stats.final_attack)
        player_stats[idx, STAT_BASE_ATTACK] = float(p.stats.base_attack)
        player_stats[idx, STAT_OVERCOME_RATE] = float(p.stats.overcome_rate)
        player_stats[idx, STAT_STRAIN_RATE] = float(p.stats.strain_rate)
        player_stats[idx, STAT_CRIT_RATE] = float(p.stats.crit_rate)
        player_stats[idx, STAT_CRIT_EFFECT] = float(p.stats.crit_effect)
        player_stats[idx, STAT_PRIMARY_RATIO] = 0.15
        player_stats[idx, STAT_TARGET_BASE_DEF] = float(target_def)
        player_stats[idx, STAT_PARTY_ID] = float(p_slot)

    df = fight.events
    num_events = df.height
    if num_events == 0:
        return PreparedFightArrays(
            players=players,
            player_id_to_idx=player_id_to_idx,
            party_id_to_slot=party_id_to_slot,
            num_players=num_players,
            num_targets=1,
            num_parties=num_parties,
            fight_duration_ms=fight.duration_ms,
            active_duration_ms=fight.active_duration_ms or fight.duration_ms,
            buff_table=buff_table,
            player_stats=player_stats,
            player_party_slot=player_party_slot,
            player_is_dps=player_is_dps,
            player_excluded_default=player_excluded_default,
            ts_ms=np.zeros(0, dtype=np.int64),
            event_type=np.zeros(0, dtype=np.int8),
            source_pidx=np.zeros(0, dtype=np.int32),
            target_pidx=np.zeros(0, dtype=np.int32),
            target_tidx=np.zeros(0, dtype=np.int32),
            buff_slot=np.zeros(0, dtype=np.int32),
            skill_id=np.zeros(0, dtype=np.int32),
            skill_level=np.zeros(0, dtype=np.int16),
            flags=np.zeros(0, dtype=np.int16),
            eff_val=np.zeros(0, dtype=np.float64),
        )

    ts_ms = df["ts_ms"].to_numpy().astype(np.int64, copy=False)
    event_type = df["event_type"].to_numpy().astype(np.int8, copy=False)
    raw_src = df["source_id"].to_numpy()
    raw_tgt = df["target_id"].to_numpy()
    raw_skill = df["skill_id"].to_numpy()
    skill_level = df["skill_level"].to_numpy().astype(np.int16, copy=False)
    flags = df["flags"].to_numpy().astype(np.int16, copy=False)
    eff_val = df["eff_val"].to_numpy().astype(np.float64, copy=False)

    # 仅对需要参与伤害/Debuff 跟踪的非玩家目标建立紧凑整型索引
    source_pidx = np.full(num_events, -1, dtype=np.int32)
    target_pidx = np.full(num_events, -1, dtype=np.int32)
    target_tidx = np.full(num_events, -1, dtype=np.int32)
    buff_slot = np.full(num_events, -1, dtype=np.int32)

    target_id_to_idx: dict[int, int] = {}
    buff_id_to_slot = buff_table.buff_id_to_slot

    for e_idx in range(num_events):
        s_id = int(raw_src[e_idx])
        t_id = int(raw_tgt[e_idx])
        sk_id = int(raw_skill[e_idx])
        et = int(event_type[e_idx])

        s_mapped = player_id_to_idx.get(s_id, -1)
        t_mapped = player_id_to_idx.get(t_id, -1)
        source_pidx[e_idx] = s_mapped
        target_pidx[e_idx] = t_mapped

        if et in (_EVT_BUFF_ADD, _EVT_BUFF_REFRESH, _EVT_BUFF_REMOVE):
            b_slot = buff_id_to_slot.get(sk_id, -1)
            buff_slot[e_idx] = b_slot
            if b_slot >= 0 and t_mapped < 0 and t_id > 0:
                tidx = target_id_to_idx.get(t_id)
                if tidx is None:
                    tidx = len(target_id_to_idx)
                    target_id_to_idx[t_id] = tidx
                target_tidx[e_idx] = tidx
        elif et in (_EVT_DAMAGE, _EVT_CAST_START) and s_mapped >= 0 and t_mapped < 0 and t_id > 0:
            tidx = target_id_to_idx.get(t_id)
            if tidx is None:
                tidx = len(target_id_to_idx)
                target_id_to_idx[t_id] = tidx
            target_tidx[e_idx] = tidx

    return PreparedFightArrays(
        players=players,
        player_id_to_idx=player_id_to_idx,
        party_id_to_slot=party_id_to_slot,
        num_players=num_players,
        num_targets=max(1, len(target_id_to_idx)),
        num_parties=num_parties,
        fight_duration_ms=fight.duration_ms,
        active_duration_ms=fight.active_duration_ms or fight.duration_ms,
        buff_table=buff_table,
        player_stats=player_stats,
        player_party_slot=player_party_slot,
        player_is_dps=player_is_dps,
        player_excluded_default=player_excluded_default,
        ts_ms=ts_ms,
        event_type=event_type,
        source_pidx=source_pidx,
        target_pidx=target_pidx,
        target_tidx=target_tidx,
        buff_slot=buff_slot,
        skill_id=raw_skill.astype(np.int32, copy=False),
        skill_level=skill_level,
        flags=flags,
        eff_val=eff_val,
    )


@typed_njit
def _collect_event_instances(
    caster_idx: int,
    target_tidx: int,
    use_snapshot: bool,
    snap_count: int,
    snap_buff_slot: NDArray[np.int32],
    snap_provider: NDArray[np.int32],
    snap_stack: NDArray[np.int16],
    active_player_buff: NDArray[np.int16],
    active_target_debuff: NDArray[np.int16],
    slot_snapshot_type: NDArray[np.int8],
    num_players: int,
    num_buffs: int,
    out_buff_slot: NDArray[np.int32],
    out_provider: NDArray[np.int32],
    out_stack: NDArray[np.int16],
) -> int:
    """收集玩家 caster_idx 在当前伤害事件上生效的全部外部 Buff 实例（provider != caster_idx）。"""
    cnt = 0
    # 1. 静态玩家 Buff：若该周期伤害已捕获施放快照且 Buff 为 ON_CAST_SNAPSHOT，取快照值
    if use_snapshot and snap_count > 0:
        for s_i in range(snap_count):
            b_slot = snap_buff_slot[s_i]
            if slot_snapshot_type[b_slot] == SNAPSHOT_ON_CAST and cnt < _MAX_ACTIVE_INSTANCES:
                out_buff_slot[cnt] = b_slot
                out_provider[cnt] = snap_provider[s_i]
                out_stack[cnt] = snap_stack[s_i]
                cnt += 1

    # 2. 动态玩家 Buff（包含自身提供与队友提供，确保与施法者自持增益重叠时正确消解）
    for b_slot in range(num_buffs):
        if use_snapshot and snap_count > 0 and slot_snapshot_type[b_slot] == SNAPSHOT_ON_CAST:
            continue
        for prov in range(num_players):
            stk = active_player_buff[caster_idx, b_slot, prov]
            if stk > 0 and cnt < _MAX_ACTIVE_INSTANCES:
                out_buff_slot[cnt] = b_slot
                out_provider[cnt] = prov
                out_stack[cnt] = stk
                cnt += 1

    # 3. 目标易伤 / 降防 Debuff（包含自身与队友施加的 Debuff，始终动态结算）
    if target_tidx >= 0:
        for b_slot in range(num_buffs):
            for prov in range(num_players):
                stk = active_target_debuff[target_tidx, b_slot, prov]
                if stk > 0 and cnt < _MAX_ACTIVE_INSTANCES:
                    out_buff_slot[cnt] = b_slot
                    out_provider[cnt] = prov
                    out_stack[cnt] = stk
                    cnt += 1

    return cnt


@typed_njit
def _collect_virtual_instances(
    target_tidx: int,
    party_slot: int,  # -1 表示 RAID_ONLY 模式；>=0 表示顶替至小队槽位 party_slot
    active_raid_buff: NDArray[np.int16],  # shape = (B, N)
    active_party_buff: NDArray[np.int16],  # shape = (P, B, N)
    active_target_debuff: NDArray[np.int16],  # shape = (T, B, N)
    num_players: int,
    num_buffs: int,
    out_buff_slot: NDArray[np.int32],
    out_provider: NDArray[np.int32],
    out_stack: NDArray[np.int16],
) -> int:
    """收集假想第 N+1 人 V 在当前时刻生效的全部外部 Buff 实例。"""
    cnt = 0
    # 1. 全团级 Buff（RAID）
    for b_slot in range(num_buffs):
        for prov in range(num_players):
            stk = active_raid_buff[b_slot, prov]
            if stk > 0 and cnt < _MAX_ACTIVE_INSTANCES:
                out_buff_slot[cnt] = b_slot
                out_provider[cnt] = prov
                out_stack[cnt] = stk
                cnt += 1

    # 2. 小队级 Buff（仅 SLOT_REPLACE 模式下附加指定小队槽位 party_slot 的小队增益/阵眼）
    if party_slot >= 0:
        for b_slot in range(num_buffs):
            for prov in range(num_players):
                stk = active_party_buff[party_slot, b_slot, prov]
                if stk > 0 and cnt < _MAX_ACTIVE_INSTANCES:
                    out_buff_slot[cnt] = b_slot
                    out_provider[cnt] = prov
                    out_stack[cnt] = stk
                    cnt += 1

    # 3. 目标易伤 / 降防 Debuff（TARGET_DEBUFF）
    if target_tidx >= 0:
        for b_slot in range(num_buffs):
            for prov in range(num_players):
                stk = active_target_debuff[target_tidx, b_slot, prov]
                if stk > 0 and cnt < _MAX_ACTIVE_INSTANCES:
                    out_buff_slot[cnt] = b_slot
                    out_provider[cnt] = prov
                    out_stack[cnt] = stk
                    cnt += 1

    return cnt


@typed_njit
def _run_single_pass_kernel(
    num_players: int,
    num_targets: int,
    num_parties: int,
    num_buffs: int,
    num_groups: int,
    start_ms: int,
    end_ms: int,
    ts_ms: NDArray[np.int64],
    event_type: NDArray[np.int8],
    source_pidx: NDArray[np.int32],
    target_pidx: NDArray[np.int32],
    target_tidx: NDArray[np.int32],
    buff_slot_arr: NDArray[np.int32],
    skill_id_arr: NDArray[np.int32],
    skill_level_arr: NDArray[np.int16],
    flags_arr: NDArray[np.int16],
    eff_val_arr: NDArray[np.float64],
    player_stats: NDArray[np.float64],
    player_party_slot: NDArray[np.int32],
    player_is_dps: NDArray[np.int8],
    slot_scope: NDArray[np.int8],
    slot_snapshot_type: NDArray[np.int8],
    slot_conflict_group: NDArray[np.int32],
    slot_max_stacks: NDArray[np.int16],
    slot_effects: NDArray[np.float64],
    group_stack_rule: NDArray[np.int8],
    max_crit_rate: float,
    max_crit_eff: float,
) -> tuple[
    NDArray[np.float64],
    NDArray[np.float64],
    NDArray[np.float64],
    NDArray[np.float64],
    NDArray[np.float64],
    NDArray[np.float64],
    NDArray[np.float64],
    NDArray[np.float64],
    NDArray[np.float64],
]:
    """Numba @njit 单遍增量差分反事实计算核心。"""
    obs_dmg = np.zeros(num_players, dtype=np.float64)
    base_dmg = np.zeros(num_players, dtype=np.float64)
    rdps_credit = np.zeros(num_players, dtype=np.float64)
    credit_matrix = np.zeros((num_players, num_players), dtype=np.float64)
    im_buff_loss = np.zeros(num_players, dtype=np.float64)

    # 供外边际换人模拟器使用的预聚合响应张量
    v_raid_obs = np.zeros(num_players, dtype=np.float64)
    v_raid_loss = np.zeros((num_players, num_players), dtype=np.float64)
    v_slot_obs = np.zeros((num_parties, num_players), dtype=np.float64)
    v_slot_loss = np.zeros((num_parties, num_players, num_players), dtype=np.float64)

    if num_players == 0 or len(ts_ms) == 0:
        return (
            obs_dmg,
            base_dmg,
            rdps_credit,
            credit_matrix,
            im_buff_loss,
            v_raid_obs,
            v_raid_loss,
            v_slot_obs,
            v_slot_loss,
        )

    # 活跃 Buff 状态张量（全为连续 int16，常驻 L1/L2 Cache）
    active_player_buff = np.zeros((num_players, num_buffs, num_players), dtype=np.int16)
    active_target_debuff = np.zeros((num_targets, num_buffs, num_players), dtype=np.int16)
    # 供虚拟人 V 跟踪全团级与各小队级活跃增益
    active_raid_buff = np.zeros((num_buffs, num_players), dtype=np.int16)
    active_raid_refcount = np.zeros((num_buffs, num_players), dtype=np.int16)
    active_party_buff = np.zeros((num_parties, num_buffs, num_players), dtype=np.int16)
    active_party_refcount = np.zeros((num_parties, num_buffs, num_players), dtype=np.int16)

    # 施放快照环形缓冲（用于 ON_CAST_SNAPSHOT 规则）
    snap_keys_player = np.full(_SNAPSHOT_SLOTS, -1, dtype=np.int32)
    snap_keys_target = np.full(_SNAPSHOT_SLOTS, -1, dtype=np.int32)
    snap_keys_skill = np.full(_SNAPSHOT_SLOTS, -1, dtype=np.int32)
    snap_counts = np.zeros(_SNAPSHOT_SLOTS, dtype=np.int32)
    snap_buffs = np.zeros((_SNAPSHOT_SLOTS, _MAX_ACTIVE_INSTANCES), dtype=np.int32)
    snap_provs = np.zeros((_SNAPSHOT_SLOTS, _MAX_ACTIVE_INSTANCES), dtype=np.int32)
    snap_stks = np.zeros((_SNAPSHOT_SLOTS, _MAX_ACTIVE_INSTANCES), dtype=np.int16)
    snap_cursor = 0

    # 单次事件复用的临时工作缓冲（零循环内内存分配）
    inst_buff = np.zeros(_MAX_ACTIVE_INSTANCES, dtype=np.int32)
    inst_prov = np.zeros(_MAX_ACTIVE_INSTANCES, dtype=np.int32)
    inst_stk = np.zeros(_MAX_ACTIVE_INSTANCES, dtype=np.int16)

    v_inst_buff = np.zeros(_MAX_ACTIVE_INSTANCES, dtype=np.int32)
    v_inst_prov = np.zeros(_MAX_ACTIVE_INSTANCES, dtype=np.int32)
    v_inst_stk = np.zeros(_MAX_ACTIVE_INSTANCES, dtype=np.int16)

    active_prov_seen = np.zeros(num_players, dtype=np.int8)
    active_provs = np.zeros(num_players, dtype=np.int32)
    prov_weights = np.zeros(num_players, dtype=np.float64)
    group_seen = np.zeros(num_groups, dtype=np.int8)

    num_events = len(ts_ms)
    for e_idx in range(num_events):
        t = ts_ms[e_idx]
        if t > end_ms:
            break

        et = event_type[e_idx]

        # ---------------- 1. Buff 状态更新（从 t=0 起始终维护） ----------------
        if et in (_EVT_BUFF_ADD, _EVT_BUFF_REFRESH, _EVT_BUFF_REMOVE):
            b_slot = buff_slot_arr[e_idx]
            if b_slot < 0:
                continue
            prov = source_pidx[e_idx]
            if prov < 0:
                continue
            scope = slot_scope[b_slot]
            stk = skill_level_arr[e_idx]
            if stk <= 0:
                stk = 1

            if scope == SCOPE_TARGET_DEBUFF:
                tidx = target_tidx[e_idx]
                if tidx >= 0:
                    if et == _EVT_BUFF_REMOVE:
                        active_target_debuff[tidx, b_slot, prov] = 0
                    else:
                        active_target_debuff[tidx, b_slot, prov] = stk
            elif scope != SCOPE_SELF:
                recv = target_pidx[e_idx]
                if recv >= 0:
                    prev_stk = active_player_buff[recv, b_slot, prov]
                    if et == _EVT_BUFF_REMOVE:
                        active_player_buff[recv, b_slot, prov] = 0
                        if prev_stk > 0:
                            if scope == SCOPE_RAID:
                                if active_raid_refcount[b_slot, prov] > 0:
                                    active_raid_refcount[b_slot, prov] -= 1
                                if active_raid_refcount[b_slot, prov] == 0:
                                    active_raid_buff[b_slot, prov] = 0
                            elif scope == SCOPE_PARTY:
                                p_slot = player_party_slot[recv]
                                if active_party_refcount[p_slot, b_slot, prov] > 0:
                                    active_party_refcount[p_slot, b_slot, prov] -= 1
                                if active_party_refcount[p_slot, b_slot, prov] == 0:
                                    active_party_buff[p_slot, b_slot, prov] = 0
                    else:
                        active_player_buff[recv, b_slot, prov] = stk
                        if scope == SCOPE_RAID:
                            if prev_stk == 0:
                                active_raid_refcount[b_slot, prov] += 1
                            if stk > active_raid_buff[b_slot, prov]:
                                active_raid_buff[b_slot, prov] = stk
                        elif scope == SCOPE_PARTY:
                            p_slot = player_party_slot[recv]
                            if prev_stk == 0:
                                active_party_refcount[p_slot, b_slot, prov] += 1
                            if stk > active_party_buff[p_slot, b_slot, prov]:
                                active_party_buff[p_slot, b_slot, prov] = stk
            continue

        # ---------------- 2. 施法快照记录（支持 ON_CAST_SNAPSHOT） ----------------
        if et == _EVT_CAST_START:
            caster = source_pidx[e_idx]
            tidx = target_tidx[e_idx]
            sk = skill_id_arr[e_idx]
            if caster >= 0 and sk > 0:
                # 查找已有槽位或复用环形槽位
                slot_pos = -1
                for s_i in range(_SNAPSHOT_SLOTS):
                    if (
                        snap_keys_player[s_i] == caster
                        and snap_keys_target[s_i] == tidx
                        and snap_keys_skill[s_i] == sk
                    ):
                        slot_pos = s_i
                        break
                if slot_pos < 0:
                    slot_pos = snap_cursor
                    snap_cursor = (snap_cursor + 1) % _SNAPSHOT_SLOTS
                    snap_keys_player[slot_pos] = caster
                    snap_keys_target[slot_pos] = tidx
                    snap_keys_skill[slot_pos] = sk

                s_cnt = 0
                for b_slot in range(num_buffs):
                    if slot_snapshot_type[b_slot] != SNAPSHOT_ON_CAST:
                        continue
                    for prov in range(num_players):
                        if prov == caster:
                            continue
                        stk = active_player_buff[caster, b_slot, prov]
                        if stk > 0 and s_cnt < _MAX_ACTIVE_INSTANCES:
                            snap_buffs[slot_pos, s_cnt] = b_slot
                            snap_provs[slot_pos, s_cnt] = prov
                            snap_stks[slot_pos, s_cnt] = stk
                            s_cnt += 1
                snap_counts[slot_pos] = s_cnt
            continue

        # ---------------- 3. 伤害事件单遍增量差分 ----------------
        if et != _EVT_DAMAGE or t < start_ms:
            continue

        caster = source_pidx[e_idx]
        if caster < 0:
            continue
        d_obs = eff_val_arr[e_idx]
        if d_obs <= 0.0:
            continue

        tidx = target_tidx[e_idx]
        is_periodic = (flags_arr[e_idx] & _FLAG_IS_PERIODIC) != 0
        matched_snap = -1
        if is_periodic:
            sk = skill_id_arr[e_idx]
            for s_i in range(_SNAPSHOT_SLOTS):
                if (
                    snap_keys_player[s_i] == caster
                    and snap_keys_target[s_i] == tidx
                    and snap_keys_skill[s_i] == sk
                ):
                    matched_snap = s_i
                    break

        if matched_snap >= 0:
            inst_count = _collect_event_instances(
                caster,
                tidx,
                True,
                snap_counts[matched_snap],
                snap_buffs[matched_snap],
                snap_provs[matched_snap],
                snap_stks[matched_snap],
                active_player_buff,
                active_target_debuff,
                slot_snapshot_type,
                num_players,
                num_buffs,
                inst_buff,
                inst_prov,
                inst_stk,
            )
        else:
            inst_count = _collect_event_instances(
                caster,
                tidx,
                False,
                0,
                snap_buffs[0],
                snap_provs[0],
                snap_stks[0],
                active_player_buff,
                active_target_debuff,
                slot_snapshot_type,
                num_players,
                num_buffs,
                inst_buff,
                inst_prov,
                inst_stk,
            )

        base_atk = player_stats[caster, STAT_FINAL_ATTACK]
        base_ovc = player_stats[caster, STAT_OVERCOME_RATE]
        base_str = player_stats[caster, STAT_STRAIN_RATE]
        base_cr = player_stats[caster, STAT_CRIT_RATE]
        base_ce = player_stats[caster, STAT_CRIT_EFFECT]
        base_def = player_stats[caster, STAT_TARGET_BASE_DEF]

        m_raw_self = evaluate_active_instances_multiplier(
            inst_count,
            inst_buff,
            inst_prov,
            inst_stk,
            -1,
            -1,
            caster,
            slot_conflict_group,
            slot_max_stacks,
            slot_effects,
            group_stack_rule,
            num_groups,
            base_atk,
            base_ovc,
            base_str,
            base_cr,
            base_ce,
            base_def,
            max_crit_rate,
            max_crit_eff,
        )
        m_raw_full = evaluate_active_instances_multiplier(
            inst_count,
            inst_buff,
            inst_prov,
            inst_stk,
            -1,
            -1,
            -1,
            slot_conflict_group,
            slot_max_stacks,
            slot_effects,
            group_stack_rule,
            num_groups,
            base_atk,
            base_ovc,
            base_str,
            base_cr,
            base_ce,
            base_def,
            max_crit_rate,
            max_crit_eff,
        )
        # M(e, T) = M_raw(e, T) / M_raw(e, {caster})，严格剥离外部增益而保留自身增益
        m_ext_full = m_raw_full / (m_raw_self if m_raw_self > 1e-9 else 1.0)

        d_base = d_obs / m_ext_full
        obs_dmg[caster] += d_obs
        base_dmg[caster] += d_base

        # 提取当前事件活跃外部提供者集合 S(e)（严格排除施法者本人 prov != caster）
        active_prov_count = 0
        for i in range(inst_count):
            prov = inst_prov[i]
            if prov == caster:
                continue
            if active_prov_seen[prov] == 0:
                active_prov_seen[prov] = 1
                active_provs[active_prov_count] = prov
                active_prov_count += 1

        # 3a. rDPS 对数权重比例归一化归因（同源 MAX_ONLY 重叠平分归属，自持已覆盖时净外部倍率=1）
        delta_d = d_obs - d_base
        if delta_d > 1e-12 and active_prov_count > 0:
            for i in range(active_prov_count):
                prov_weights[active_provs[i]] = 0.0
            for g in range(num_groups):
                group_seen[g] = 0

            for i in range(inst_count):
                if inst_prov[i] == caster:
                    continue
                g_idx = slot_conflict_group[inst_buff[i]]
                if group_seen[g_idx] == 1:
                    continue
                group_seen[g_idx] = 1

                r_group_self = evaluate_active_instances_multiplier(
                    inst_count,
                    inst_buff,
                    inst_prov,
                    inst_stk,
                    -1,
                    g_idx,
                    caster,
                    slot_conflict_group,
                    slot_max_stacks,
                    slot_effects,
                    group_stack_rule,
                    num_groups,
                    base_atk,
                    base_ovc,
                    base_str,
                    base_cr,
                    base_ce,
                    base_def,
                    max_crit_rate,
                    max_crit_eff,
                )
                r_group_full = evaluate_active_instances_multiplier(
                    inst_count,
                    inst_buff,
                    inst_prov,
                    inst_stk,
                    -1,
                    g_idx,
                    -1,
                    slot_conflict_group,
                    slot_max_stacks,
                    slot_effects,
                    group_stack_rule,
                    num_groups,
                    base_atk,
                    base_ovc,
                    base_str,
                    base_cr,
                    base_ce,
                    base_def,
                    max_crit_rate,
                    max_crit_eff,
                )
                r_group = r_group_full / (r_group_self if r_group_self > 1e-9 else 1.0)
                w_group = math.log(r_group) if r_group > 1.0 + 1e-12 else 0.0
                if w_group <= 0.0:
                    continue

                rule = group_stack_rule[g_idx]
                if rule == STACK_RULE_STACK:
                    # STACK 组按外部提供者的层数占比分配该组权重
                    total_stk = 0.0
                    for j in range(inst_count):
                        if inst_prov[j] != caster and slot_conflict_group[inst_buff[j]] == g_idx:
                            total_stk += float(inst_stk[j])
                    if total_stk > 0.0:
                        for j in range(inst_count):
                            if (
                                inst_prov[j] != caster
                                and slot_conflict_group[inst_buff[j]] == g_idx
                            ):
                                prov_weights[inst_prov[j]] += w_group * (
                                    float(inst_stk[j]) / total_stk
                                )
                else:
                    # MAX_ONLY / EXCLUSIVE 组：仅将权重平分给外部提供组内最高独立倍率的提供者
                    best_single_r = 1.0
                    for j in range(inst_count):
                        if inst_prov[j] == caster or slot_conflict_group[inst_buff[j]] != g_idx:
                            continue
                        r_single = evaluate_active_instances_multiplier(
                            1,
                            inst_buff[j : j + 1],
                            inst_prov[j : j + 1],
                            inst_stk[j : j + 1],
                            -1,
                            g_idx,
                            -1,
                            slot_conflict_group,
                            slot_max_stacks,
                            slot_effects,
                            group_stack_rule,
                            num_groups,
                            base_atk,
                            base_ovc,
                            base_str,
                            base_cr,
                            base_ce,
                            base_def,
                            max_crit_rate,
                            max_crit_eff,
                        )
                        if r_single > best_single_r:
                            best_single_r = r_single

                    top_count = 0
                    for j in range(inst_count):
                        if inst_prov[j] == caster or slot_conflict_group[inst_buff[j]] != g_idx:
                            continue
                        r_single = evaluate_active_instances_multiplier(
                            1,
                            inst_buff[j : j + 1],
                            inst_prov[j : j + 1],
                            inst_stk[j : j + 1],
                            -1,
                            g_idx,
                            -1,
                            slot_conflict_group,
                            slot_max_stacks,
                            slot_effects,
                            group_stack_rule,
                            num_groups,
                            base_atk,
                            base_ovc,
                            base_str,
                            base_cr,
                            base_ce,
                            base_def,
                            max_crit_rate,
                            max_crit_eff,
                        )
                        if abs(r_single - best_single_r) <= 1e-12:
                            top_count += 1

                    if top_count > 0:
                        share = w_group / float(top_count)
                        for j in range(inst_count):
                            if inst_prov[j] == caster or slot_conflict_group[inst_buff[j]] != g_idx:
                                continue
                            r_single = evaluate_active_instances_multiplier(
                                1,
                                inst_buff[j : j + 1],
                                inst_prov[j : j + 1],
                                inst_stk[j : j + 1],
                                -1,
                                g_idx,
                                -1,
                                slot_conflict_group,
                                slot_max_stacks,
                                slot_effects,
                                group_stack_rule,
                                num_groups,
                                base_atk,
                                base_ovc,
                                base_str,
                                base_cr,
                                base_ce,
                                base_def,
                                max_crit_rate,
                                max_crit_eff,
                            )
                            if abs(r_single - best_single_r) <= 1e-12:
                                prov_weights[inst_prov[j]] += share

            sum_w = 0.0
            for i in range(active_prov_count):
                sum_w += prov_weights[active_provs[i]]

            if sum_w > 1e-12:
                for i in range(active_prov_count):
                    p_k = active_provs[i]
                    credit = delta_d * (prov_weights[p_k] / sum_w)
                    rdps_credit[p_k] += credit
                    credit_matrix[p_k, caster] += credit
            else:
                rdps_credit[caster] += delta_d
        elif abs(delta_d) > 1e-15:
            rdps_credit[caster] += delta_d

        # 3b. 内边际 DPS 单遍局部差分（仅遍历 S(e) 中的活跃外部提供者，复杂度 O(|S(e)|)）
        for i in range(active_prov_count):
            p_k = active_provs[i]
            m_raw_without_k = evaluate_active_instances_multiplier(
                inst_count,
                inst_buff,
                inst_prov,
                inst_stk,
                p_k,
                -1,
                -1,
                slot_conflict_group,
                slot_max_stacks,
                slot_effects,
                group_stack_rule,
                num_groups,
                base_atk,
                base_ovc,
                base_str,
                base_cr,
                base_ce,
                base_def,
                max_crit_rate,
                max_crit_eff,
            )
            m_ext_without_k = m_raw_without_k / (m_raw_self if m_raw_self > 1e-9 else 1.0)
            loss_k = d_obs - d_base * m_ext_without_k
            im_buff_loss[p_k] += loss_k

        # 清理活跃提供者标记数组
        for i in range(active_prov_count):
            active_prov_seen[active_provs[i]] = 0

        # 3c. 外边际预聚合：仅对可作为参考模板的 DPS 成员事件，按 RAID_ONLY 与 SLOT_REPLACE 聚合
        if player_is_dps[caster] == 1:
            # 模式 1：RAID_ONLY（仅全团增益 + 目标易伤）
            v_cnt = _collect_virtual_instances(
                tidx,
                -1,
                active_raid_buff,
                active_party_buff,
                active_target_debuff,
                num_players,
                num_buffs,
                v_inst_buff,
                v_inst_prov,
                v_inst_stk,
            )
            m_v_full = evaluate_active_instances_multiplier(
                v_cnt,
                v_inst_buff,
                v_inst_prov,
                v_inst_stk,
                -1,
                -1,
                -1,
                slot_conflict_group,
                slot_max_stacks,
                slot_effects,
                group_stack_rule,
                num_groups,
                base_atk,
                base_ovc,
                base_str,
                base_cr,
                base_ce,
                base_def,
                max_crit_rate,
                max_crit_eff,
            )
            v_obs_val = d_base * m_v_full
            v_raid_obs[caster] += v_obs_val

            v_prov_count = 0
            for i in range(v_cnt):
                prov = v_inst_prov[i]
                if active_prov_seen[prov] == 0:
                    active_prov_seen[prov] = 1
                    active_provs[v_prov_count] = prov
                    v_prov_count += 1
            for i in range(v_prov_count):
                p_k = active_provs[i]
                m_v_wo = evaluate_active_instances_multiplier(
                    v_cnt,
                    v_inst_buff,
                    v_inst_prov,
                    v_inst_stk,
                    p_k,
                    -1,
                    -1,
                    slot_conflict_group,
                    slot_max_stacks,
                    slot_effects,
                    group_stack_rule,
                    num_groups,
                    base_atk,
                    base_ovc,
                    base_str,
                    base_cr,
                    base_ce,
                    base_def,
                    max_crit_rate,
                    max_crit_eff,
                )
                v_raid_loss[caster, p_k] += v_obs_val - d_base * m_v_wo
            for i in range(v_prov_count):
                active_prov_seen[active_provs[i]] = 0

            # 模式 2：SLOT_REPLACE（按小队槽位 p_slot = 0..P-1 分别聚合）
            for p_slot in range(num_parties):
                vs_cnt = _collect_virtual_instances(
                    tidx,
                    p_slot,
                    active_raid_buff,
                    active_party_buff,
                    active_target_debuff,
                    num_players,
                    num_buffs,
                    v_inst_buff,
                    v_inst_prov,
                    v_inst_stk,
                )
                m_vs_full = evaluate_active_instances_multiplier(
                    vs_cnt,
                    v_inst_buff,
                    v_inst_prov,
                    v_inst_stk,
                    -1,
                    -1,
                    -1,
                    slot_conflict_group,
                    slot_max_stacks,
                    slot_effects,
                    group_stack_rule,
                    num_groups,
                    base_atk,
                    base_ovc,
                    base_str,
                    base_cr,
                    base_ce,
                    base_def,
                    max_crit_rate,
                    max_crit_eff,
                )
                vs_obs_val = d_base * m_vs_full
                v_slot_obs[p_slot, caster] += vs_obs_val

                vs_prov_count = 0
                for i in range(vs_cnt):
                    prov = v_inst_prov[i]
                    if active_prov_seen[prov] == 0:
                        active_prov_seen[prov] = 1
                        active_provs[vs_prov_count] = prov
                        vs_prov_count += 1
                for i in range(vs_prov_count):
                    p_k = active_provs[i]
                    m_vs_wo = evaluate_active_instances_multiplier(
                        vs_cnt,
                        v_inst_buff,
                        v_inst_prov,
                        v_inst_stk,
                        p_k,
                        -1,
                        -1,
                        slot_conflict_group,
                        slot_max_stacks,
                        slot_effects,
                        group_stack_rule,
                        num_groups,
                        base_atk,
                        base_ovc,
                        base_str,
                        base_cr,
                        base_ce,
                        base_def,
                        max_crit_rate,
                        max_crit_eff,
                    )
                    v_slot_loss[p_slot, caster, p_k] += vs_obs_val - d_base * m_vs_wo
                for i in range(vs_prov_count):
                    active_prov_seen[active_provs[i]] = 0

    return (
        obs_dmg,
        base_dmg,
        rdps_credit,
        credit_matrix,
        im_buff_loss,
        v_raid_obs,
        v_raid_loss,
        v_slot_obs,
        v_slot_loss,
    )


def run_counterfactual_analysis(
    prepared: PreparedFightArrays,
    *,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> CounterfactualResult:
    """运行单遍反事实重演引擎，输出全团 nDPS/pDPS/rDPS/imDPS 与桑基归因矩阵。"""
    eff_start = 0 if start_ms is None else max(0, start_ms)
    eff_end = prepared.fight_duration_ms if end_ms is None else max(eff_start, end_ms)

    # 有效时长保护（禁止除零）
    if start_ms is None and end_ms is None:
        duration_ms = prepared.active_duration_ms or prepared.fight_duration_ms
    else:
        duration_ms = max(1, eff_end - eff_start)
    duration_s = max(duration_ms / 1000.0, 1e-6)

    bt = prepared.buff_table
    (
        obs_dmg,
        base_dmg,
        rdps_credit,
        credit_matrix,
        im_buff_loss,
        v_raid_obs,
        v_raid_loss,
        v_slot_obs,
        v_slot_loss,
    ) = _run_single_pass_kernel(
        prepared.num_players,
        prepared.num_targets,
        prepared.num_parties,
        bt.num_buffs,
        bt.num_groups,
        eff_start,
        eff_end,
        prepared.ts_ms,
        prepared.event_type,
        prepared.source_pidx,
        prepared.target_pidx,
        prepared.target_tidx,
        prepared.buff_slot,
        prepared.skill_id,
        prepared.skill_level,
        prepared.flags,
        prepared.eff_val,
        prepared.player_stats,
        prepared.player_party_slot,
        prepared.player_is_dps,
        bt.slot_scope,
        bt.slot_snapshot_type,
        bt.slot_conflict_group,
        bt.slot_max_stacks,
        bt.slot_effects,
        bt.group_stack_rule,
        bt.max_crit_rate,
        bt.max_crit_effect,
    )

    ndps = obs_dmg / duration_s
    pdps = base_dmg / duration_s
    rdps = (base_dmg + rdps_credit) / duration_s
    imdps = (obs_dmg + im_buff_loss) / duration_s
    credit_matrix_dps = credit_matrix / duration_s

    return CounterfactualResult(
        player_ids=tuple(p.player_id for p in prepared.players),
        duration_seconds=duration_s,
        start_ms=eff_start,
        end_ms=eff_end,
        total_raid_dps=float(np.sum(ndps)),
        ndps=ndps,
        pdps=pdps,
        rdps=rdps,
        imdps=imdps,
        obs_damage=obs_dmg,
        base_damage=base_dmg,
        rdps_credit_damage=rdps_credit,
        im_buff_loss_damage=im_buff_loss,
        credit_matrix_dps=credit_matrix_dps,
        virtual_tensors=VirtualPrecomputedTensors(
            raid_only_obs_dmg=v_raid_obs,
            raid_only_loss_dmg=v_raid_loss,
            slot_obs_dmg=v_slot_obs,
            slot_loss_dmg=v_slot_loss,
        ),
    )


@typed_njit
def _brute_force_swap_total_damage_kernel(
    remove_idx: int,
    virtual_weights: NDArray[np.float64],  # shape = (N,)
    virtual_party_slot: int,  # -1 表示 RAID_ONLY；>=0 表示 SLOT_REPLACE 目标小队槽位
    num_players: int,
    num_targets: int,
    num_parties: int,
    num_buffs: int,
    num_groups: int,
    start_ms: int,
    end_ms: int,
    ts_ms: NDArray[np.int64],
    event_type: NDArray[np.int8],
    source_pidx: NDArray[np.int32],
    target_pidx: NDArray[np.int32],
    target_tidx: NDArray[np.int32],
    buff_slot_arr: NDArray[np.int32],
    skill_id_arr: NDArray[np.int32],
    skill_level_arr: NDArray[np.int16],
    flags_arr: NDArray[np.int16],
    eff_val_arr: NDArray[np.float64],
    player_stats: NDArray[np.float64],
    player_party_slot: NDArray[np.int32],
    slot_scope: NDArray[np.int8],
    slot_snapshot_type: NDArray[np.int8],
    slot_conflict_group: NDArray[np.int32],
    slot_max_stacks: NDArray[np.int16],
    slot_effects: NDArray[np.float64],
    group_stack_rule: NDArray[np.int8],
    max_crit_rate: float,
    max_crit_eff: float,
) -> float:
    """独立暴力重演 (T \\ {remove_idx}) U {V} 全团总伤害（专用于换人净收益恒等式独立校验）。"""
    active_player_buff = np.zeros((num_players, num_buffs, num_players), dtype=np.int16)
    active_target_debuff = np.zeros((num_targets, num_buffs, num_players), dtype=np.int16)
    active_raid_buff = np.zeros((num_buffs, num_players), dtype=np.int16)
    active_raid_refcount = np.zeros((num_buffs, num_players), dtype=np.int16)
    active_party_buff = np.zeros((num_parties, num_buffs, num_players), dtype=np.int16)
    active_party_refcount = np.zeros((num_parties, num_buffs, num_players), dtype=np.int16)

    inst_buff = np.zeros(_MAX_ACTIVE_INSTANCES, dtype=np.int32)
    inst_prov = np.zeros(_MAX_ACTIVE_INSTANCES, dtype=np.int32)
    inst_stk = np.zeros(_MAX_ACTIVE_INSTANCES, dtype=np.int16)
    v_inst_buff = np.zeros(_MAX_ACTIVE_INSTANCES, dtype=np.int32)
    v_inst_prov = np.zeros(_MAX_ACTIVE_INSTANCES, dtype=np.int32)
    v_inst_stk = np.zeros(_MAX_ACTIVE_INSTANCES, dtype=np.int16)

    dummy_snap_b = np.zeros(1, dtype=np.int32)
    dummy_snap_p = np.zeros(1, dtype=np.int32)
    dummy_snap_s = np.zeros(1, dtype=np.int16)

    total_damage = 0.0
    num_events = len(ts_ms)

    for e_idx in range(num_events):
        t = ts_ms[e_idx]
        if t > end_ms:
            break
        et = event_type[e_idx]

        if et in (_EVT_BUFF_ADD, _EVT_BUFF_REFRESH, _EVT_BUFF_REMOVE):
            b_slot = buff_slot_arr[e_idx]
            prov = source_pidx[e_idx]
            if b_slot < 0 or prov < 0:
                continue
            scope = slot_scope[b_slot]
            stk = skill_level_arr[e_idx]
            if stk <= 0:
                stk = 1
            if scope == SCOPE_TARGET_DEBUFF:
                tidx = target_tidx[e_idx]
                if tidx >= 0:
                    active_target_debuff[tidx, b_slot, prov] = 0 if et == _EVT_BUFF_REMOVE else stk
            elif scope != SCOPE_SELF:
                recv = target_pidx[e_idx]
                if recv >= 0:
                    prev_stk = active_player_buff[recv, b_slot, prov]
                    if et == _EVT_BUFF_REMOVE:
                        active_player_buff[recv, b_slot, prov] = 0
                        if prev_stk > 0:
                            if scope == SCOPE_RAID:
                                if active_raid_refcount[b_slot, prov] > 0:
                                    active_raid_refcount[b_slot, prov] -= 1
                                if active_raid_refcount[b_slot, prov] == 0:
                                    active_raid_buff[b_slot, prov] = 0
                            elif scope == SCOPE_PARTY:
                                ps = player_party_slot[recv]
                                if active_party_refcount[ps, b_slot, prov] > 0:
                                    active_party_refcount[ps, b_slot, prov] -= 1
                                if active_party_refcount[ps, b_slot, prov] == 0:
                                    active_party_buff[ps, b_slot, prov] = 0
                    else:
                        active_player_buff[recv, b_slot, prov] = stk
                        if scope == SCOPE_RAID:
                            if prev_stk == 0:
                                active_raid_refcount[b_slot, prov] += 1
                            if stk > active_raid_buff[b_slot, prov]:
                                active_raid_buff[b_slot, prov] = stk
                        elif scope == SCOPE_PARTY:
                            ps = player_party_slot[recv]
                            if prev_stk == 0:
                                active_party_refcount[ps, b_slot, prov] += 1
                            if stk > active_party_buff[ps, b_slot, prov]:
                                active_party_buff[ps, b_slot, prov] = stk
            continue

        if et != _EVT_DAMAGE or t < start_ms:
            continue

        caster = source_pidx[e_idx]
        if caster < 0:
            continue
        d_obs = eff_val_arr[e_idx]
        if d_obs <= 0.0:
            continue

        tidx = target_tidx[e_idx]
        base_atk = player_stats[caster, STAT_FINAL_ATTACK]
        base_ovc = player_stats[caster, STAT_OVERCOME_RATE]
        base_str = player_stats[caster, STAT_STRAIN_RATE]
        base_cr = player_stats[caster, STAT_CRIT_RATE]
        base_ce = player_stats[caster, STAT_CRIT_EFFECT]
        base_def = player_stats[caster, STAT_TARGET_BASE_DEF]

        inst_count = _collect_event_instances(
            caster,
            tidx,
            False,
            0,
            dummy_snap_b,
            dummy_snap_p,
            dummy_snap_s,
            active_player_buff,
            active_target_debuff,
            slot_snapshot_type,
            num_players,
            num_buffs,
            inst_buff,
            inst_prov,
            inst_stk,
        )
        m_raw_self = evaluate_active_instances_multiplier(
            inst_count,
            inst_buff,
            inst_prov,
            inst_stk,
            -1,
            -1,
            caster,
            slot_conflict_group,
            slot_max_stacks,
            slot_effects,
            group_stack_rule,
            num_groups,
            base_atk,
            base_ovc,
            base_str,
            base_cr,
            base_ce,
            base_def,
            max_crit_rate,
            max_crit_eff,
        )
        m_raw_full = evaluate_active_instances_multiplier(
            inst_count,
            inst_buff,
            inst_prov,
            inst_stk,
            -1,
            -1,
            -1,
            slot_conflict_group,
            slot_max_stacks,
            slot_effects,
            group_stack_rule,
            num_groups,
            base_atk,
            base_ovc,
            base_str,
            base_cr,
            base_ce,
            base_def,
            max_crit_rate,
            max_crit_eff,
        )
        m_ext_full = m_raw_full / (m_raw_self if m_raw_self > 1e-9 else 1.0)
        d_base = d_obs / m_ext_full

        # 1. 原留队成员（caster != remove_idx）在失去 remove_idx 增益后的实际输出
        if caster != remove_idx:
            m_raw_after = evaluate_active_instances_multiplier(
                inst_count,
                inst_buff,
                inst_prov,
                inst_stk,
                remove_idx,
                -1,
                -1,
                slot_conflict_group,
                slot_max_stacks,
                slot_effects,
                group_stack_rule,
                num_groups,
                base_atk,
                base_ovc,
                base_str,
                base_cr,
                base_ce,
                base_def,
                max_crit_rate,
                max_crit_eff,
            )
            m_ext_after = m_raw_after / (m_raw_self if m_raw_self > 1e-9 else 1.0)
            total_damage += d_base * m_ext_after

        # 2. 新换入的虚拟人 V（由 virtual_weights 叠加构成）在 T \ {remove_idx} 增益下的实际输出
        w = virtual_weights[caster]
        if w > 0.0:
            v_cnt = _collect_virtual_instances(
                tidx,
                virtual_party_slot,
                active_raid_buff,
                active_party_buff,
                active_target_debuff,
                num_players,
                num_buffs,
                v_inst_buff,
                v_inst_prov,
                v_inst_stk,
            )
            m_v_after = evaluate_active_instances_multiplier(
                v_cnt,
                v_inst_buff,
                v_inst_prov,
                v_inst_stk,
                remove_idx,
                -1,
                -1,
                slot_conflict_group,
                slot_max_stacks,
                slot_effects,
                group_stack_rule,
                num_groups,
                base_atk,
                base_ovc,
                base_str,
                base_cr,
                base_ce,
                base_def,
                max_crit_rate,
                max_crit_eff,
            )
            total_damage += w * d_base * m_v_after

    return total_damage


def brute_force_replay_swap_dps(
    prepared: PreparedFightArrays,
    *,
    remove_idx: int,
    virtual_weights: NDArray[np.float64],
    virtual_party_slot: int,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> float:
    """暴力重演替换后团队 (T \\ {remove_idx}) U {V} 的总 DPS（供换人恒等式交叉验证）。"""
    eff_start = 0 if start_ms is None else max(0, start_ms)
    eff_end = prepared.fight_duration_ms if end_ms is None else max(eff_start, end_ms)
    if start_ms is None and end_ms is None:
        duration_ms = prepared.active_duration_ms or prepared.fight_duration_ms
    else:
        duration_ms = max(1, eff_end - eff_start)
    duration_s = max(duration_ms / 1000.0, 1e-6)

    bt = prepared.buff_table
    total_dmg = _brute_force_swap_total_damage_kernel(
        remove_idx,
        virtual_weights,
        virtual_party_slot,
        prepared.num_players,
        prepared.num_targets,
        prepared.num_parties,
        bt.num_buffs,
        bt.num_groups,
        eff_start,
        eff_end,
        prepared.ts_ms,
        prepared.event_type,
        prepared.source_pidx,
        prepared.target_pidx,
        prepared.target_tidx,
        prepared.buff_slot,
        prepared.skill_id,
        prepared.skill_level,
        prepared.flags,
        prepared.eff_val,
        prepared.player_stats,
        prepared.player_party_slot,
        bt.slot_scope,
        bt.slot_snapshot_type,
        bt.slot_conflict_group,
        bt.slot_max_stacks,
        bt.slot_effects,
        bt.group_stack_rule,
        bt.max_crit_rate,
        bt.max_crit_effect,
    )
    return float(total_dmg / duration_s)
