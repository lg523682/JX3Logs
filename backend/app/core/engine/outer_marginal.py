"""假想 N+1 人团队构造、外边际 DPS（omDPS）与极速换人模拟器（纯内存计算层）。

严格实现文档 2.4 节换人净收益恒等式：
    Delta_F(A -> V) = F((T \\ {A}) U {V}) - F(T) = imDPS_V(T') - omDPS_A

工程加速：
- 基于 CounterfactualResult.virtual_tensors 预聚合响应张量执行纯 NumPy O(N^2) 线性组合，
  单次换人模拟 / 切换老板排除名单 / 切换小队策略重算耗时 < 1ms（远优于 200ms SLO）。
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from typing import Literal

import numpy as np
from numpy.typing import NDArray

from app.core.engine.counterfactual import (
    CounterfactualResult,
    PreparedFightArrays,
    run_counterfactual_analysis,
)

VirtualDpsMode = Literal["MEAN_VALID_DPS", "CLONE_PLAYER"]
PartyBuffStrategy = Literal["SLOT_REPLACE", "RAID_ONLY"]


@dataclass(frozen=True, slots=True)
class PlayerMarginalMetrics:
    """单个参战成员完整的五维 DPS 与换人净收益指标。"""

    player_id: int
    name: str
    kungfu_id: int
    role: str
    party_id: int
    excluded_from_omdps: bool
    ndps: float
    pdps: float
    rdps: float
    imdps: float
    omdps: float
    virtual_imdps_for_slot: float
    swap_delta_dps: float
    estimated_duration_delta_s: float


@dataclass(frozen=True, slots=True)
class OuterMarginalResult:
    """全团外边际 DPS（omDPS）与换人模拟结果。"""

    mode: VirtualDpsMode
    party_strategy: PartyBuffStrategy
    duration_seconds: float
    total_raid_dps: float
    virtual_dps_reference_ids: tuple[int, ...]
    virtual_weights: NDArray[np.float64]
    # 按玩家顺序排列的 float64 向量
    omdps: NDArray[np.float64]
    virtual_imdps_per_player: NDArray[np.float64]
    swap_delta_dps: NDArray[np.float64]
    # 面向展示与 API 的结构化成员明细
    player_metrics: tuple[PlayerMarginalMetrics, ...]


def build_virtual_dps_weights(
    prepared: PreparedFightArrays,
    *,
    mode: VirtualDpsMode = "MEAN_VALID_DPS",
    excluded_player_ids: Collection[int] | None = None,
    clone_player_id: int | None = None,
) -> tuple[NDArray[np.float64], tuple[int, ...]]:
    """构造假想第 N+1 人 V 的事件流叠加权重向量（权重之和严格为 1.0）。"""
    num_players = prepared.num_players
    weights = np.zeros(num_players, dtype=np.float64)
    if num_players == 0:
        return weights, ()

    if mode == "CLONE_PLAYER":
        if clone_player_id is None:
            raise ValueError("CLONE_PLAYER 模式必须显式指定 clone_player_id")
        idx = prepared.player_id_to_idx.get(clone_player_id)
        if idx is None:
            raise ValueError(f"指定的替补玩家 clone_player_id={clone_player_id} 不在本场战斗中")
        weights[idx] = 1.0
        return weights, (clone_player_id,)

    # 默认模式：全团有效 DPS 等权均值流
    if excluded_player_ids is None:
        excluded_set = {p.player_id for p in prepared.players if p.excluded_from_omdps}
    else:
        excluded_set = set(excluded_player_ids)

    valid_indices: list[int] = [
        idx
        for idx, p in enumerate(prepared.players)
        if p.role == "DPS" and p.player_id not in excluded_set
    ]
    # 兜底：若全部 DPS 均被手动排除，退回全部 DPS（再退回全员），避免除零
    if not valid_indices:
        valid_indices = [idx for idx, p in enumerate(prepared.players) if p.role == "DPS"]
    if not valid_indices:
        valid_indices = list(range(num_players))

    weight_each = 1.0 / float(len(valid_indices))
    for idx in valid_indices:
        weights[idx] = weight_each

    ref_ids = tuple(prepared.players[idx].player_id for idx in valid_indices)
    return weights, ref_ids


def compute_outer_marginal(
    prepared: PreparedFightArrays,
    cf_result: CounterfactualResult,
    *,
    mode: VirtualDpsMode = "MEAN_VALID_DPS",
    party_strategy: PartyBuffStrategy = "SLOT_REPLACE",
    excluded_player_ids: Collection[int] | None = None,
    clone_player_id: int | None = None,
) -> OuterMarginalResult:
    """基于单遍预聚合张量亚毫秒级计算全团 omDPS 与换人净收益预测。"""
    weights, ref_ids = build_virtual_dps_weights(
        prepared,
        mode=mode,
        excluded_player_ids=excluded_player_ids,
        clone_player_id=clone_player_id,
    )

    num_players = prepared.num_players
    duration_s = max(cf_result.duration_seconds, 1e-6)
    vt = cf_result.virtual_tensors

    omdps = np.zeros(num_players, dtype=np.float64)
    virtual_imdps_per_player = np.zeros(num_players, dtype=np.float64)

    if party_strategy == "RAID_ONLY":
        # 全团共享统一的虚拟人输出与增益损失向量
        v_obs_dps = float(np.dot(weights, vt.raid_only_obs_dmg)) / duration_s
        # extra_loss_on_v[k] = sum_j w_j * raid_only_loss_dmg[j, k] / duration_s
        extra_loss_on_v_dps = (weights @ vt.raid_only_loss_dmg) / duration_s
        omdps = cf_result.imdps + extra_loss_on_v_dps
        virtual_imdps_per_player.fill(v_obs_dps)
    else:
        # SLOT_REPLACE 模式：对每位成员 A，令虚拟人 V 顶替 A 所在的小队槽位 p_slot(A)
        for idx in range(num_players):
            p_slot = int(prepared.player_party_slot[idx])
            v_obs_dps = float(np.dot(weights, vt.slot_obs_dmg[p_slot])) / duration_s
            extra_loss_dps = float(np.dot(weights, vt.slot_loss_dmg[p_slot, :, idx])) / duration_s
            virtual_imdps_per_player[idx] = v_obs_dps
            omdps[idx] = float(cf_result.imdps[idx]) + extra_loss_dps

    swap_delta_dps = virtual_imdps_per_player - omdps
    total_raid_dps = cf_result.total_raid_dps

    excluded_set = (
        {p.player_id for p in prepared.players if p.excluded_from_omdps}
        if excluded_player_ids is None
        else set(excluded_player_ids)
    )

    metrics: list[PlayerMarginalMetrics] = []
    for idx, p in enumerate(prepared.players):
        delta = float(swap_delta_dps[idx])
        new_total_dps = total_raid_dps + delta
        if total_raid_dps > 1e-6 and new_total_dps > 1e-6:
            # 总有效伤害恒定时，预计击杀时长变化 = T_new - T_old（负值代表提速）
            new_duration = duration_s * (total_raid_dps / new_total_dps)
            duration_delta = new_duration - duration_s
        else:
            duration_delta = 0.0

        metrics.append(
            PlayerMarginalMetrics(
                player_id=p.player_id,
                name=p.name,
                kungfu_id=p.kungfu_id,
                role=p.role,
                party_id=p.party_id,
                excluded_from_omdps=p.player_id in excluded_set,
                ndps=float(cf_result.ndps[idx]),
                pdps=float(cf_result.pdps[idx]),
                rdps=float(cf_result.rdps[idx]),
                imdps=float(cf_result.imdps[idx]),
                omdps=float(omdps[idx]),
                virtual_imdps_for_slot=float(virtual_imdps_per_player[idx]),
                swap_delta_dps=delta,
                estimated_duration_delta_s=duration_delta,
            )
        )

    return OuterMarginalResult(
        mode=mode,
        party_strategy=party_strategy,
        duration_seconds=duration_s,
        total_raid_dps=total_raid_dps,
        virtual_dps_reference_ids=ref_ids,
        virtual_weights=weights,
        omdps=omdps,
        virtual_imdps_per_player=virtual_imdps_per_player,
        swap_delta_dps=swap_delta_dps,
        player_metrics=tuple(metrics),
    )


def simulate_roster_swap(
    prepared: PreparedFightArrays,
    *,
    cached_cf: CounterfactualResult | None = None,
    mode: VirtualDpsMode = "MEAN_VALID_DPS",
    party_strategy: PartyBuffStrategy = "SLOT_REPLACE",
    excluded_player_ids: Collection[int] | None = None,
    clone_player_id: int | None = None,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> tuple[CounterfactualResult, OuterMarginalResult]:
    """极速换人模拟器与献祭时间滑块统一入口。

    - 若传入已缓存的 cached_cf 且时间区间未变化，直接复用预聚合张量亚毫秒级重算；
    - 若切换了时间切片 [start_ms, end_ms]（如拖动献祭滑块），自动执行单遍切片重演。
    """
    eff_start = 0 if start_ms is None else max(0, start_ms)
    eff_end = prepared.fight_duration_ms if end_ms is None else max(eff_start, end_ms)

    if cached_cf is not None and cached_cf.start_ms == eff_start and cached_cf.end_ms == eff_end:
        cf_result = cached_cf
    else:
        cf_result = run_counterfactual_analysis(prepared, start_ms=start_ms, end_ms=end_ms)

    om_result = compute_outer_marginal(
        prepared,
        cf_result,
        mode=mode,
        party_strategy=party_strategy,
        excluded_player_ids=excluded_player_ids,
        clone_player_id=clone_player_id,
    )
    return cf_result, om_result
