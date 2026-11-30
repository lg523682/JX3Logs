"""Numba 反事实重演引擎统一导出入口（纯内存计算层，严禁导入 Web/DB 框架）。"""

from app.core.engine.counterfactual import (
    CounterfactualResult,
    PreparedFightArrays,
    VirtualPrecomputedTensors,
    brute_force_replay_swap_dps,
    prepare_fight_arrays,
    run_counterfactual_analysis,
)
from app.core.engine.multipliers import (
    CompiledBuffTable,
    compile_buff_table,
    compute_multiplier_from_agg,
    evaluate_active_instances_multiplier,
)
from app.core.engine.outer_marginal import (
    OuterMarginalResult,
    PartyBuffStrategy,
    PlayerMarginalMetrics,
    VirtualDpsMode,
    build_virtual_dps_weights,
    compute_outer_marginal,
    simulate_roster_swap,
)

__all__ = [
    "CompiledBuffTable",
    "CounterfactualResult",
    "OuterMarginalResult",
    "PartyBuffStrategy",
    "PlayerMarginalMetrics",
    "PreparedFightArrays",
    "VirtualDpsMode",
    "VirtualPrecomputedTensors",
    "brute_force_replay_swap_dps",
    "build_virtual_dps_weights",
    "compile_buff_table",
    "compute_multiplier_from_agg",
    "compute_outer_marginal",
    "evaluate_active_instances_multiplier",
    "prepare_fight_arrays",
    "run_counterfactual_analysis",
    "simulate_roster_swap",
]
