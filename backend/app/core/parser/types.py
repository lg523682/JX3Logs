"""解析器统一列式事件模型、标志位与数据结构定义（严格对齐文档 5.1 节）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum, IntFlag
from typing import Literal

import polars as pl

from app.core.metadata import PriorStatsSnapshot, RoleType

PullOutcome = Literal["KILL", "WIPE", "RESET_WIPE"]


class CanonicalEventType(IntEnum):
    """统一列式事件表 event_type (UInt8) 枚举定义。"""

    DAMAGE = 1
    HEAL = 2
    ABSORB = 3
    BUFF_ADD = 4
    BUFF_REFRESH = 5
    BUFF_REMOVE = 6
    CAST_START = 7
    CAST_SUCCESS = 8
    CAST_INTERRUPT = 9
    DEATH = 10
    UNIT_SPAWN = 11
    NPC_TALK = 12


class EventFlags(IntFlag):
    """统一列式事件表 flags (UInt16) 位标记定义。"""

    NONE = 0
    IS_CRIT = 1 << 0
    IS_MISS = 1 << 1
    IS_DODGE = 1 << 2
    IS_PENETRATE = 1 << 3
    IS_PERIODIC = 1 << 4
    IS_AVOIDABLE = 1 << 5


# 文档 5.1 节 Canonical Event Table 严格 15 列 Schema
CANONICAL_SCHEMA: dict[str, pl.DataType] = {
    "frame": pl.UInt32(),
    "ts_ms": pl.UInt32(),
    "event_type": pl.UInt8(),
    "source_id": pl.UInt32(),
    "raw_source_id": pl.UInt32(),
    "target_id": pl.UInt32(),
    "skill_id": pl.UInt32(),
    "skill_level": pl.UInt16(),
    "flags": pl.UInt16(),
    "raw_val": pl.Int64(),
    "eff_val": pl.Int64(),
    "absorb_val": pl.Int64(),
    "absorb_heal_val": pl.Int64(),
    "overkill": pl.Int64(),
    "hp_deficit": pl.Int64(),
}

CANONICAL_COLUMNS: tuple[str, ...] = tuple(CANONICAL_SCHEMA.keys())


class DecompressionLimitExceededError(ValueError):
    """流式解压超过最大字节上限时触发的压缩炸弹熔断异常（供 API 层映射为 413）。"""

    def __init__(self, max_bytes: int, current_bytes: int) -> None:
        super().__init__(
            f"解压后文件体积超过安全上限（上限 {max_bytes} 字节，已读取 {current_bytes} 字节）"
        )
        self.max_bytes = max_bytes
        self.current_bytes = current_bytes


@dataclass(slots=True)
class RawStreamEvent:
    """适配器逐行产出的轻量临时事件对象（仅在单行流式传递期存活，不常驻列表）。"""

    frame: int
    ts_ms: int
    unix_ts: int
    raw_event_type: int
    sub_type: str
    source_id: int = 0
    target_id: int = 0
    skill_id: int = 0
    skill_level: int = 1
    flags: int = 0
    raw_val: int = 0
    eff_val: int = 0
    absorb_val: int = 0
    absorb_heal_val: int = 0
    overkill: int = 0
    # 实体/控制元字段（仅在 Event 1/2/6/13/14/20/28 等控制事件填充）
    entity_id: int = 0
    template_id: int = 0
    owner_id: int = 0
    entity_name: str = ""
    server_name: str = ""
    kungfu_id: int = 0
    gear_score: int = 0
    max_hp: int = 0
    raid_id: int = 0
    boss_id: int = 0
    result: str = ""
    boss_hp_left_pct: float = 100.0
    phase: str = ""
    is_delete: bool = False
    stats_payload: dict[str, float] | None = None


@dataclass(frozen=True, slots=True)
class ResolvedPlayer:
    """解析并完成属性回退、小队聚类与异常标注后的参战玩家信息。"""

    player_id: int
    name: str
    server_name: str
    kungfu_id: int
    role: RoleType
    party_id: int
    gear_score: int
    max_hp: int
    stats: PriorStatsSnapshot
    stats_estimated: bool
    stats_source: str  # "IMPORTED_GEAR" | "LOG_SNAPSHOT" | "PRIOR_TEMPLATE"
    excluded_from_omdps: bool
    total_damage: int
    active_alive_ratio: float


@dataclass(frozen=True, slots=True)
class ParsedFight:
    """单场首领战斗的完整解析结果（含 Polars 列式事件表与元信息）。"""

    raid_id: int
    raid_name: str
    difficulty: str
    boss_index: int
    boss_id: int
    boss_name: str
    pull_number: int
    is_reset_wipe: bool
    is_kill: bool
    started_unix_ts: int
    duration_ms: int
    active_duration_ms: int
    invuln_intervals_ms: tuple[tuple[int, int], ...]
    boss_hp_left_pct: float
    max_phase_reached: str
    fight_fingerprint: str
    total_raid_damage: int
    players: tuple[ResolvedPlayer, ...]
    summon_to_owner: dict[int, int]
    filtered_helper_npc_ids: frozenset[int]
    events: pl.DataFrame
    source_name: str = ""
    pull_outcome: PullOutcome = "WIPE"
    first_puller_id: int | None = None
    first_puller_name: str = ""


@dataclass(frozen=True, slots=True)
class BossProgressSummary:
    """单首领进度聚合摘要（供老 1 ~ 老 N 进度板使用）。"""

    boss_index: int
    boss_id: int
    boss_name: str
    is_killed: bool
    valid_pulls: int
    reset_wipes: int
    best_hp_left_pct: float
    fastest_kill_ms: int | None


@dataclass(frozen=True, slots=True)
class RaidProgressAssembly:
    """多文件批量拼装后的单次副本进度结果。"""

    raid_id: int
    raid_name: str
    difficulty: str
    fights: tuple[ParsedFight, ...]
    boss_summaries: tuple[BossProgressSummary, ...] = field(default_factory=tuple)
    roster_fingerprint_ids: frozenset[int] = field(default_factory=frozenset)
