"""Numba @njit 加速的剑网3多乘区综合倍率内核（纯内存计算层）。

严格实现文档 2.1 节核心乘区展开模型：
    M(e, U) = (f_atk(U) / f_atk({i}))
            * ((1 + Overcome(U)) / (1 + Overcome({i})))
            * ((1 + Strain(U)) / (1 + Strain({i})))
            * (CritExp(U) / CritExp({i}))
            * (f_def(U) / f_def({i}))
            * prod(1 + delta_k)
            * (1 + HasteDelta(U))

特性：
- 全程使用连续 NumPy 数值数组（int32 / float64），零 Python 对象分配；
- 原生支持 MAX_ONLY（同冲突组取最大值，自动消解冗余重叠）、STACK（叠层累加）与 EXCLUSIVE（组互斥）；
- 原生支持 DYNAMIC（动态结算）与 ON_CAST_SNAPSHOT（施放帧快照静态乘区，目标易伤仍动态结算）；
- 圆桌双会期望显式截断上界（max_crit_rate / max_crit_effect）。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import cast

import numpy as np
from numba import njit
from numpy.typing import NDArray

from app.core.metadata import Difficulty, PatchMetadata


def typed_njit[F: Callable[..., object]](fn: F) -> F:
    """保留完整函数类型签名的 Numba @njit 装饰器包装，兼容 mypy --strict。"""
    return cast(F, njit(cache=True)(fn))


# Buff 叠加规则整型编码
STACK_RULE_MAX_ONLY = 0
STACK_RULE_STACK = 1
STACK_RULE_EXCLUSIVE = 2

# Buff 快照规则整型编码
SNAPSHOT_DYNAMIC = 0
SNAPSHOT_ON_CAST = 1

# Buff 作用域整型编码
SCOPE_RAID = 0
SCOPE_PARTY = 1
SCOPE_SINGLE = 2
SCOPE_SELF = 3
SCOPE_TARGET_DEBUFF = 4

# 单个 Buff 对各乘区的数值效果通道索引（固定 11 列 float64 向量）
EFF_ATTACK_PCT = 0
EFF_ATTACK_FLAT = 1
EFF_OVERCOME_PCT = 2
EFF_STRAIN_PCT = 3
EFF_CRIT_RATE = 4
EFF_CRIT_EFFECT = 5
EFF_DEFENSE_IGNORE_PCT = 6
EFF_TARGET_DMG_TAKEN_PCT = 7
EFF_INDEPENDENT_DMG_PCT = 8
EFF_HASTE_PCT = 9
EFF_IS_PER_STACK = 10  # 1.0 表示按层数线性缩放，0.0 表示固定生效
NUM_EFFECT_SLOTS = 11

# 每个玩家面板基础属性向量索引（固定 9 列 float64 向量）
STAT_FINAL_ATTACK = 0
STAT_BASE_ATTACK = 1
STAT_OVERCOME_RATE = 2
STAT_STRAIN_RATE = 3
STAT_CRIT_RATE = 4
STAT_CRIT_EFFECT = 5
STAT_PRIMARY_RATIO = 6
STAT_TARGET_BASE_DEF = 7
STAT_PARTY_ID = 8
NUM_PLAYER_STAT_COLS = 9


@dataclass(frozen=True, slots=True)
class CompiledBuffTable:
    """将版本化 buff_registry.json 编译为 Numba 友好的连续定长 NumPy 数组。"""

    buff_id_to_slot: dict[int, int]
    slot_to_buff_id: NDArray[np.int32]
    slot_scope: NDArray[np.int8]
    slot_stack_rule: NDArray[np.int8]
    slot_snapshot_type: NDArray[np.int8]
    slot_conflict_group: NDArray[np.int32]
    slot_max_stacks: NDArray[np.int16]
    # shape = (num_buffs, NUM_EFFECT_SLOTS)
    slot_effects: NDArray[np.float64]
    num_buffs: int
    num_groups: int
    group_stack_rule: NDArray[np.int8]
    max_crit_rate: float
    max_crit_effect: float
    default_target_def_rate: float


_SCOPE_CODE_MAP: dict[str, int] = {
    "RAID": SCOPE_RAID,
    "PARTY": SCOPE_PARTY,
    "SINGLE": SCOPE_SINGLE,
    "SELF": SCOPE_SELF,
    "TARGET_DEBUFF": SCOPE_TARGET_DEBUFF,
}
_STACK_RULE_CODE_MAP: dict[str, int] = {
    "MAX_ONLY": STACK_RULE_MAX_ONLY,
    "STACK": STACK_RULE_STACK,
    "EXCLUSIVE": STACK_RULE_EXCLUSIVE,
}
_SNAPSHOT_CODE_MAP: dict[str, int] = {
    "DYNAMIC": SNAPSHOT_DYNAMIC,
    "ON_CAST_SNAPSHOT": SNAPSHOT_ON_CAST,
}


def compile_buff_table(
    metadata: PatchMetadata,
    *,
    difficulty: Difficulty = "HEROIC_25",
) -> CompiledBuffTable:
    """将 PatchMetadata 中可参与伤害乘区计算的 Buff 编译为紧凑定长数组。"""
    coeffs = metadata.level_constants.stat_coefficients
    def_profile = metadata.level_constants.boss_default_defense.for_difficulty(difficulty)
    default_def = 0.5 * (def_profile.physical_defense_rate + def_profile.magical_defense_rate)

    # 筛选具有伤害乘区效果的 Buff（团队增益、小队增益、易伤、阵眼等）
    relevant_buffs = [
        b
        for b in metadata.buff_registry.buffs
        if b.category
        in ("RAID_DAMAGE_BUFF", "PARTY_DAMAGE_BUFF", "TARGET_VULNERABILITY", "FORMATION")
        and len(b.effects) > 0
    ]

    num_buffs = len(relevant_buffs)
    buff_id_to_slot: dict[int, int] = {}
    slot_to_buff_id = np.zeros(num_buffs, dtype=np.int32)
    slot_scope = np.zeros(num_buffs, dtype=np.int8)
    slot_stack_rule = np.zeros(num_buffs, dtype=np.int8)
    slot_snapshot_type = np.zeros(num_buffs, dtype=np.int8)
    slot_conflict_group = np.zeros(num_buffs, dtype=np.int32)
    slot_max_stacks = np.ones(num_buffs, dtype=np.int16)
    slot_effects = np.zeros((num_buffs, NUM_EFFECT_SLOTS), dtype=np.float64)

    group_name_to_id: dict[str, int] = {}
    group_rules_list: list[int] = []

    for idx, buff in enumerate(relevant_buffs):
        buff_id_to_slot[buff.buff_id] = idx
        slot_to_buff_id[idx] = buff.buff_id
        slot_scope[idx] = _SCOPE_CODE_MAP[buff.scope]
        rule_code = _STACK_RULE_CODE_MAP[buff.stack_rule]
        slot_stack_rule[idx] = rule_code
        slot_snapshot_type[idx] = _SNAPSHOT_CODE_MAP[buff.snapshot_type]
        slot_max_stacks[idx] = buff.max_stacks

        g_name = buff.conflict_group or f"__solo_buff_{buff.buff_id}"
        if g_name not in group_name_to_id:
            group_name_to_id[g_name] = len(group_rules_list)
            group_rules_list.append(rule_code)
        slot_conflict_group[idx] = group_name_to_id[g_name]

        has_per_stack = False
        for eff in buff.effects:
            val = float(eff.value)
            if eff.value_type == "PER_STACK":
                has_per_stack = True
            if eff.stat == "ATTACK_PCT":
                slot_effects[idx, EFF_ATTACK_PCT] += val
            elif eff.stat == "ATTACK_FLAT":
                slot_effects[idx, EFF_ATTACK_FLAT] += val
            elif eff.stat == "PRIMARY_STAT_FLAT":
                slot_effects[idx, EFF_ATTACK_FLAT] += val * coeffs.primary_to_attack_ratio.STRENGTH
            elif eff.stat == "OVERCOME_PCT":
                slot_effects[idx, EFF_OVERCOME_PCT] += val
            elif eff.stat == "OVERCOME_RATING":
                slot_effects[idx, EFF_OVERCOME_PCT] += val / (coeffs.overcome_per_pct * 100.0)
            elif eff.stat == "STRAIN_PCT":
                slot_effects[idx, EFF_STRAIN_PCT] += val
            elif eff.stat == "STRAIN_RATING":
                slot_effects[idx, EFF_STRAIN_PCT] += val / (coeffs.strain_per_pct * 100.0)
            elif eff.stat == "CRIT_RATE":
                slot_effects[idx, EFF_CRIT_RATE] += val
            elif eff.stat == "CRIT_EFFECT":
                slot_effects[idx, EFF_CRIT_EFFECT] += val
            elif eff.stat == "TARGET_DEFENSE_IGNORE_PCT":
                slot_effects[idx, EFF_DEFENSE_IGNORE_PCT] += val
            elif eff.stat == "TARGET_DMG_TAKEN_PCT":
                slot_effects[idx, EFF_TARGET_DMG_TAKEN_PCT] += val
            elif eff.stat == "INDEPENDENT_DMG_PCT":
                slot_effects[idx, EFF_INDEPENDENT_DMG_PCT] += val
            elif eff.stat == "HASTE_PCT":
                slot_effects[idx, EFF_HASTE_PCT] += val

        slot_effects[idx, EFF_IS_PER_STACK] = 1.0 if has_per_stack else 0.0

    group_stack_rule = np.array(group_rules_list, dtype=np.int8)

    return CompiledBuffTable(
        buff_id_to_slot=buff_id_to_slot,
        slot_to_buff_id=slot_to_buff_id,
        slot_scope=slot_scope,
        slot_stack_rule=slot_stack_rule,
        slot_snapshot_type=slot_snapshot_type,
        slot_conflict_group=slot_conflict_group,
        slot_max_stacks=slot_max_stacks,
        slot_effects=slot_effects,
        num_buffs=num_buffs,
        num_groups=len(group_rules_list),
        group_stack_rule=group_stack_rule,
        max_crit_rate=float(coeffs.max_crit_rate),
        max_crit_effect=float(coeffs.max_crit_effect),
        default_target_def_rate=float(default_def),
    )


@typed_njit
def compute_multiplier_from_agg(
    base_final_atk: float,
    base_overcome: float,
    base_strain: float,
    base_crit_rate: float,
    base_crit_eff: float,
    base_target_def: float,
    max_crit_rate: float,
    max_crit_eff: float,
    add_atk_pct: float,
    add_atk_flat: float,
    add_overcome: float,
    add_strain: float,
    add_crit_rate: float,
    add_crit_eff: float,
    add_def_ignore: float,
    add_vuln: float,
    indep_prod: float,
    add_haste: float,
) -> float:
    """由各乘区聚合增量计算严格综合倍率 M(e, U)（含圆桌会心上界与分母保护）。"""
    safe_base_atk = base_final_atk if base_final_atk > 1.0 else 1.0
    atk_u = safe_base_atk * (1.0 + add_atk_pct) + add_atk_flat
    atk_mult = atk_u / safe_base_atk

    overcome_denom = 1.0 + base_overcome
    overcome_mult = (1.0 + base_overcome + add_overcome) / (
        overcome_denom if overcome_denom > 1e-9 else 1.0
    )

    strain_denom = 1.0 + base_strain
    strain_mult = (1.0 + base_strain + add_strain) / (strain_denom if strain_denom > 1e-9 else 1.0)

    # 双会圆桌期望（带会心率与会效上限挤压）
    c_base = base_crit_rate
    if c_base > max_crit_rate:
        c_base = max_crit_rate
    elif c_base < 0.0:
        c_base = 0.0
    ce_base = base_crit_eff
    if ce_base > max_crit_eff:
        ce_base = max_crit_eff
    elif ce_base < 1.0:
        ce_base = 1.0
    crit_exp_base = 1.0 + c_base * (ce_base - 1.0)

    c_u = base_crit_rate + add_crit_rate
    if c_u > max_crit_rate:
        c_u = max_crit_rate
    elif c_u < 0.0:
        c_u = 0.0
    ce_u = base_crit_eff + add_crit_eff
    if ce_u > max_crit_eff:
        ce_u = max_crit_eff
    elif ce_u < 1.0:
        ce_u = 1.0
    crit_exp_u = 1.0 + c_u * (ce_u - 1.0)
    crit_mult = crit_exp_u / (crit_exp_base if crit_exp_base > 1e-9 else 1.0)

    # 目标防御穿透与易伤乘区
    def_ignore_clamped = add_def_ignore
    if def_ignore_clamped > 1.0:
        def_ignore_clamped = 1.0
    elif def_ignore_clamped < 0.0:
        def_ignore_clamped = 0.0
    f_def_base = 1.0 - base_target_def
    if f_def_base < 1e-6:
        f_def_base = 1e-6
    eff_def = base_target_def * (1.0 - def_ignore_clamped)
    f_def_u = (1.0 - eff_def) * (1.0 + add_vuln)
    def_mult = f_def_u / f_def_base

    haste_mult = 1.0 + add_haste
    if haste_mult < 0.1:
        haste_mult = 0.1

    total = atk_mult * overcome_mult * strain_mult * crit_mult * def_mult * indep_prod * haste_mult
    return total if total > 1e-6 else 1e-6


@typed_njit
def evaluate_active_instances_multiplier(
    inst_count: int,
    inst_buff_slot: NDArray[np.int32],
    inst_provider: NDArray[np.int32],
    inst_stack: NDArray[np.int16],
    exclude_provider: int,
    only_group: int,
    only_provider: int,
    slot_conflict_group: NDArray[np.int32],
    slot_max_stacks: NDArray[np.int16],
    slot_effects: NDArray[np.float64],
    group_stack_rule: NDArray[np.int8],
    num_groups: int,
    base_final_atk: float,
    base_overcome: float,
    base_strain: float,
    base_crit_rate: float,
    base_crit_eff: float,
    base_target_def: float,
    max_crit_rate: float,
    max_crit_eff: float,
) -> float:
    """对当前事件活跃 Buff 实例列表按冲突组叠加规则求值原始综合倍率 M_raw(e, U)。

    参数说明：
    - exclude_provider >= 0：排除指定提供者 k（计算 M_raw(e, T \\ {k})）；-1 表示不排除。
    - only_group >= 0：仅评估指定冲突组 g（计算单组独立倍率）；-1 表示全部组。
    - only_provider >= 0：仅保留指定提供者 i（计算施法者自持倍率 M_raw(e, {i})）；-1 表示不限。
    """
    if inst_count <= 0:
        return 1.0

    # 按冲突组暂存各效果聚合值（小定长数组，在 Numba 栈上分配，零 GC 压力）
    g_atk_pct = np.zeros(num_groups, dtype=np.float64)
    g_atk_flat = np.zeros(num_groups, dtype=np.float64)
    g_overcome = np.zeros(num_groups, dtype=np.float64)
    g_strain = np.zeros(num_groups, dtype=np.float64)
    g_crit_rate = np.zeros(num_groups, dtype=np.float64)
    g_crit_eff = np.zeros(num_groups, dtype=np.float64)
    g_def_ignore = np.zeros(num_groups, dtype=np.float64)
    g_vuln = np.zeros(num_groups, dtype=np.float64)
    g_indep = np.zeros(num_groups, dtype=np.float64)
    g_haste = np.zeros(num_groups, dtype=np.float64)
    g_used = np.zeros(num_groups, dtype=np.int8)

    for idx in range(inst_count):
        prov = inst_provider[idx]
        if exclude_provider >= 0 and prov == exclude_provider:
            continue
        if only_provider >= 0 and prov != only_provider:
            continue
        b_slot = inst_buff_slot[idx]
        g_idx = slot_conflict_group[b_slot]
        if only_group >= 0 and g_idx != only_group:
            continue

        stk = inst_stack[idx]
        if stk <= 0:
            continue
        max_stk = slot_max_stacks[b_slot]
        if stk > max_stk:
            stk = max_stk
        scale = float(stk) if slot_effects[b_slot, EFF_IS_PER_STACK] > 0.5 else 1.0

        v_atk_pct = slot_effects[b_slot, EFF_ATTACK_PCT] * scale
        v_atk_flat = slot_effects[b_slot, EFF_ATTACK_FLAT] * scale
        v_overcome = slot_effects[b_slot, EFF_OVERCOME_PCT] * scale
        v_strain = slot_effects[b_slot, EFF_STRAIN_PCT] * scale
        v_crit_rate = slot_effects[b_slot, EFF_CRIT_RATE] * scale
        v_crit_eff = slot_effects[b_slot, EFF_CRIT_EFFECT] * scale
        v_def_ignore = slot_effects[b_slot, EFF_DEFENSE_IGNORE_PCT] * scale
        v_vuln = slot_effects[b_slot, EFF_TARGET_DMG_TAKEN_PCT] * scale
        v_indep = slot_effects[b_slot, EFF_INDEPENDENT_DMG_PCT] * scale
        v_haste = slot_effects[b_slot, EFF_HASTE_PCT] * scale

        rule = group_stack_rule[g_idx]
        g_used[g_idx] = 1
        if rule == STACK_RULE_STACK:
            g_atk_pct[g_idx] += v_atk_pct
            g_atk_flat[g_idx] += v_atk_flat
            g_overcome[g_idx] += v_overcome
            g_strain[g_idx] += v_strain
            g_crit_rate[g_idx] += v_crit_rate
            g_crit_eff[g_idx] += v_crit_eff
            g_def_ignore[g_idx] += v_def_ignore
            g_vuln[g_idx] += v_vuln
            g_indep[g_idx] += v_indep
            g_haste[g_idx] += v_haste
        else:
            # MAX_ONLY 与 EXCLUSIVE 均在同冲突组内取最大生效值，自动消解冗余重叠
            if v_atk_pct > g_atk_pct[g_idx]:
                g_atk_pct[g_idx] = v_atk_pct
            if v_atk_flat > g_atk_flat[g_idx]:
                g_atk_flat[g_idx] = v_atk_flat
            if v_overcome > g_overcome[g_idx]:
                g_overcome[g_idx] = v_overcome
            if v_strain > g_strain[g_idx]:
                g_strain[g_idx] = v_strain
            if v_crit_rate > g_crit_rate[g_idx]:
                g_crit_rate[g_idx] = v_crit_rate
            if v_crit_eff > g_crit_eff[g_idx]:
                g_crit_eff[g_idx] = v_crit_eff
            if v_def_ignore > g_def_ignore[g_idx]:
                g_def_ignore[g_idx] = v_def_ignore
            if v_vuln > g_vuln[g_idx]:
                g_vuln[g_idx] = v_vuln
            if v_indep > g_indep[g_idx]:
                g_indep[g_idx] = v_indep
            if v_haste > g_haste[g_idx]:
                g_haste[g_idx] = v_haste

    add_atk_pct = 0.0
    add_atk_flat = 0.0
    add_overcome = 0.0
    add_strain = 0.0
    add_crit_rate = 0.0
    add_crit_eff = 0.0
    add_def_ignore = 0.0
    add_vuln = 0.0
    indep_prod = 1.0
    add_haste = 0.0

    for g_idx in range(num_groups):
        if g_used[g_idx] == 0:
            continue
        add_atk_pct += g_atk_pct[g_idx]
        add_atk_flat += g_atk_flat[g_idx]
        add_overcome += g_overcome[g_idx]
        add_strain += g_strain[g_idx]
        add_crit_rate += g_crit_rate[g_idx]
        add_crit_eff += g_crit_eff[g_idx]
        add_def_ignore += g_def_ignore[g_idx]
        add_vuln += g_vuln[g_idx]
        if g_indep[g_idx] != 0.0:
            indep_prod *= 1.0 + g_indep[g_idx]
        add_haste += g_haste[g_idx]

    return compute_multiplier_from_agg(
        base_final_atk=base_final_atk,
        base_overcome=base_overcome,
        base_strain=base_strain,
        base_crit_rate=base_crit_rate,
        base_crit_eff=base_crit_eff,
        base_target_def=base_target_def,
        max_crit_rate=max_crit_rate,
        max_crit_eff=max_crit_eff,
        add_atk_pct=add_atk_pct,
        add_atk_flat=add_atk_flat,
        add_overcome=add_overcome,
        add_strain=add_strain,
        add_crit_rate=add_crit_rate,
        add_crit_eff=add_crit_eff,
        add_def_ignore=add_def_ignore,
        add_vuln=add_vuln,
        indep_prod=indep_prod,
        add_haste=add_haste,
    )
