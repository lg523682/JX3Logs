"""版本化剑网3游戏元数据加载器（纯内存核心层）。

严格约束：
- 严禁导入 fastapi、sqlalchemy、redis 等任何 Web/ORM/网络依赖。
- 所有游戏数值常量、副本首领、心法、Buff 与评分权重均由此加载器统一从
  game_data/patches/<patch_version>/ 读取，业务代码严禁硬编码数字 ID。
"""

from __future__ import annotations

import json
import math
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Difficulty = Literal["HEROIC_25", "NORMAL_25", "NORMAL_10"]
RoleType = Literal["DPS", "HEALER", "TANK"]
RangeType = Literal["MELEE", "RANGED"]
DamageType = Literal["PHYSICAL", "MAGICAL", "HYBRID"]
PrimaryStatType = Literal["STRENGTH", "AGILITY", "VITALITY", "SPIRIT", "SPUNK"]
BuffCategory = Literal[
    "RAID_DAMAGE_BUFF",
    "PARTY_DAMAGE_BUFF",
    "TARGET_VULNERABILITY",
    "FORMATION",
    "MITIGATION",
    "SHIELD",
    "BATTLE_REZ",
    "CONSUMABLE",
]
BuffScope = Literal["RAID", "PARTY", "SINGLE", "SELF", "TARGET_DEBUFF"]
StackRule = Literal["MAX_ONLY", "STACK", "EXCLUSIVE"]
SnapshotType = Literal["DYNAMIC", "ON_CAST_SNAPSHOT"]
MitigationChannel = Literal["NORMAL_MITIGATION", "SHIELD", "INVULN"]
EffectStat = Literal[
    "ATTACK_PCT",
    "ATTACK_FLAT",
    "PRIMARY_STAT_FLAT",
    "OVERCOME_PCT",
    "OVERCOME_RATING",
    "STRAIN_PCT",
    "STRAIN_RATING",
    "CRIT_RATE",
    "CRIT_EFFECT",
    "TARGET_DEFENSE_IGNORE_PCT",
    "TARGET_DMG_TAKEN_PCT",
    "INDEPENDENT_DMG_PCT",
    "HASTE_PCT",
    "MITIGATION_PCT",
    "SHIELD_ABSORB",
    "BATTLE_REZ_READY",
]
EffectValueType = Literal["FIXED", "PER_STACK", "DYNAMIC_BY_LEVEL"]
BenchmarkMode = Literal["RAID_RELATIVE", "GLOBAL_KUNGFU"]
SeverityLevel = Literal["LOW", "MEDIUM", "HIGH", "FATAL"]


class _StrictFrozenModel(BaseModel):
    """元数据统一不可变严格基类。"""

    model_config = ConfigDict(extra="forbid", frozen=True)


# ---------------------------------------------------------------------------
# 1. level_constants.json 模型
# ---------------------------------------------------------------------------


class PrimaryToAttackRatio(_StrictFrozenModel):
    """主属性到攻击力转化系数。"""

    STRENGTH: float = Field(ge=0.0)
    AGILITY: float = Field(ge=0.0)
    VITALITY: float = Field(ge=0.0)
    SPIRIT: float = Field(ge=0.0)
    SPUNK: float = Field(ge=0.0)


class StatCoefficients(_StrictFrozenModel):
    """当前赛季等级属性换算系数。"""

    crit_per_pct: float = Field(gt=0.0)
    crit_effect_per_pct: float = Field(gt=0.0)
    overcome_per_pct: float = Field(gt=0.0)
    strain_per_pct: float = Field(gt=0.0)
    haste_per_pct: float = Field(gt=0.0)
    defense_constant: float = Field(gt=0.0)
    base_crit_effect: float = Field(ge=1.0)
    max_crit_rate: float = Field(gt=0.0, le=1.0)
    max_crit_effect: float = Field(ge=1.5)
    primary_to_attack_ratio: PrimaryToAttackRatio


class DefenseProfile(_StrictFrozenModel):
    """目标默认防御配置。"""

    target_level: int = Field(ge=1)
    physical_defense_rate: float = Field(ge=0.0, le=0.9)
    magical_defense_rate: float = Field(ge=0.0, le=0.9)
    shield_constant: float = Field(gt=0.0)


class BossDefaultDefense(_StrictFrozenModel):
    """分难度目标默认防御集合。"""

    HEROIC_25: DefenseProfile
    NORMAL_25: DefenseProfile
    NORMAL_10: DefenseProfile

    def for_difficulty(self, difficulty: Difficulty) -> DefenseProfile:
        """按难度返回对应默认防御参数。"""
        if difficulty == "HEROIC_25":
            return self.HEROIC_25
        if difficulty == "NORMAL_25":
            return self.NORMAL_25
        return self.NORMAL_10


class GcdHasteTier(_StrictFrozenModel):
    """1.5s 标准 GCD 加速档位表项。"""

    tier: int = Field(ge=0)
    gcd_frames: int = Field(ge=1, le=32)
    gcd_seconds: float = Field(gt=0.0)
    min_haste_rating: int = Field(ge=0)


class LevelConstants(_StrictFrozenModel):
    """等级常数、默认防御与加速档位表。"""

    patch_version: str = Field(min_length=1)
    season_name: str = Field(min_length=1)
    player_level: int = Field(ge=1)
    logic_fps: Literal[16] = 16
    base_gcd_frames: int = Field(ge=16, le=32)
    stat_coefficients: StatCoefficients
    boss_default_defense: BossDefaultDefense
    gcd_haste_tiers: tuple[GcdHasteTier, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_sorted_tiers(self) -> LevelConstants:
        """校验加速档位按所需加速等级单调递增且 GCD 帧数单调递减。"""
        for prev, curr in zip(self.gcd_haste_tiers, self.gcd_haste_tiers[1:], strict=False):
            if curr.min_haste_rating < prev.min_haste_rating:
                raise ValueError("gcd_haste_tiers 必须按 min_haste_rating 升序排列")
            if curr.gcd_frames >= prev.gcd_frames:
                raise ValueError("gcd_haste_tiers 的 gcd_frames 必须随档位严格递减")
        return self

    def resolve_gcd_frames(self, haste_rating: int) -> int:
        """根据角色面板加速等级解析理论 GCD 逻辑帧数。"""
        matched = self.base_gcd_frames
        for tier in self.gcd_haste_tiers:
            if haste_rating >= tier.min_haste_rating:
                matched = tier.gcd_frames
            else:
                break
        return matched


# ---------------------------------------------------------------------------
# 2. raid_registry.json & encounters/*.json 模型
# ---------------------------------------------------------------------------


class BossEntry(_StrictFrozenModel):
    """副本中的单个首领定义。"""

    boss_index: int = Field(ge=1)
    boss_id: int = Field(ge=1)
    name: str = Field(min_length=1)
    alt_boss_ids: tuple[int, ...] = ()
    priority_add_ids: tuple[int, ...] = ()
    phases: tuple[str, ...] = Field(min_length=1)
    encounter_file: str = Field(pattern=r"^encounters/.+\.json$")


class RaidEntry(_StrictFrozenModel):
    """团队秘境元数据定义。"""

    raid_id: int = Field(ge=1)
    raid_name: str = Field(min_length=1)
    difficulty: Difficulty
    reset_wipe_max_duration_ms: int = Field(ge=1000)
    reset_wipe_max_hp_loss_pct: float = Field(ge=0.0, le=100.0)
    friendly_helper_npcs: tuple[str, ...] = ()
    bosses: tuple[BossEntry, ...] = Field(min_length=1)


class RaidRegistry(_StrictFrozenModel):
    """当前赛季副本列表注册表。"""

    patch_version: str = Field(min_length=1)
    raids: tuple[RaidEntry, ...] = Field(min_length=1)


class AvoidableSkillRule(_StrictFrozenModel):
    """可规避伤害技能规则。"""

    skill_id: int = Field(ge=1)
    name: str = Field(min_length=1)
    severity: SeverityLevel
    default_penalty_note: str = Field(min_length=1)


class PriorityAddRule(_StrictFrozenModel):
    """关键转火目标规则。"""

    npc_template_id: int = Field(ge=1)
    name: str = Field(min_length=1)
    melee_grace_ms: int = Field(ge=0)
    ranged_grace_ms: int = Field(ge=0)


class DispelDebuffRule(_StrictFrozenModel):
    """驱散 Debuff 规则。"""

    buff_id: int = Field(ge=1)
    name: str = Field(min_length=1)
    must_dispel: bool
    forbid_dispel: bool


class EncounterConfig(_StrictFrozenModel):
    """单个首领的战斗机制规则表。"""

    boss_id: int = Field(ge=1)
    boss_index: int = Field(ge=1)
    boss_name: str = Field(min_length=1)
    difficulty: Difficulty
    alt_boss_ids: tuple[int, ...] = ()
    melee_auto_attack_skill_ids: tuple[int, ...] = ()
    invuln_buff_ids: tuple[int, ...] = ()
    penetrate_skill_ids: tuple[int, ...] = ()
    instant_kill_skill_ids: tuple[int, ...] = ()
    avoidable_skills: tuple[AvoidableSkillRule, ...] = ()
    priority_adds: tuple[PriorityAddRule, ...] = ()
    interrupt_skills: tuple[int, ...] = ()
    dispel_debuffs: tuple[DispelDebuffRule, ...] = ()
    high_pressure_skills: tuple[int, ...] = ()


# ---------------------------------------------------------------------------
# 3. kungfu_registry.json 模型
# ---------------------------------------------------------------------------


class PriorStatsSnapshot(_StrictFrozenModel):
    """心法默认先验属性模板（日志缺面板且未导入配装时三级兜底使用）。"""

    gear_score: int = Field(ge=1)
    max_hp: int = Field(ge=1)
    base_attack: float = Field(ge=0.0)
    final_attack: float = Field(ge=0.0)
    crit_rate: float = Field(ge=0.0, le=1.0)
    crit_effect: float = Field(ge=1.0, le=3.5)
    overcome_rate: float = Field(ge=0.0)
    strain_rate: float = Field(ge=0.0)
    haste_rating: int = Field(ge=0)
    base_defense_reduction: float = Field(ge=0.0, le=0.9)


class KungfuEntry(_StrictFrozenModel):
    """单个心法定义。"""

    kungfu_id: int = Field(ge=1)
    name: str = Field(min_length=1)
    sect: str = Field(min_length=1)
    role: RoleType
    range_type: RangeType
    damage_type: DamageType
    primary_stat: PrimaryStatType
    core_dot_buff_ids: tuple[int, ...] = ()
    burst_buff_ids: tuple[int, ...] = ()
    self_mitigation_buff_ids: tuple[int, ...] = ()
    default_prior_stats: PriorStatsSnapshot


class KungfuRegistry(_StrictFrozenModel):
    """当前赛季心法注册表。"""

    patch_version: str = Field(min_length=1)
    kungfus: tuple[KungfuEntry, ...] = Field(min_length=1)


# ---------------------------------------------------------------------------
# 4. buff_registry.json 模型
# ---------------------------------------------------------------------------


class BuffEffect(_StrictFrozenModel):
    """Buff 的单条数值效果定义。"""

    stat: EffectStat
    value_type: EffectValueType
    value: float
    value_formula: str | None = None


class BuffEntry(_StrictFrozenModel):
    """团队增益、易伤、阵眼、减伤、护盾与战复定义。"""

    buff_id: int = Field(ge=1)
    name: str = Field(min_length=1)
    category: BuffCategory
    scope: BuffScope
    stack_rule: StackRule
    snapshot_type: SnapshotType
    is_burst_window: bool = False
    max_stacks: int = Field(default=1, ge=1)
    conflict_group: str | None = None
    mitigation_channel: MitigationChannel | None = None
    mitigation_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    causes_heal_absorb: bool = False
    effects: tuple[BuffEffect, ...] = ()


class BuffRegistry(_StrictFrozenModel):
    """当前赛季 Buff/Debuff 注册表。"""

    patch_version: str = Field(min_length=1)
    buffs: tuple[BuffEntry, ...] = Field(min_length=1)


# ---------------------------------------------------------------------------
# 5. scoring_presets.json 模型
# ---------------------------------------------------------------------------


class GradeThresholds(_StrictFrozenModel):
    """综合评分评级阈值（严格满足 S > A > B > C）。"""

    S: float = Field(ge=0.0, le=100.0)
    A: float = Field(ge=0.0, le=100.0)
    B: float = Field(ge=0.0, le=100.0)
    C: float = Field(ge=0.0, le=100.0)

    @model_validator(mode="after")
    def _validate_descending(self) -> GradeThresholds:
        if not (self.S > self.A > self.B > self.C):
            raise ValueError("grade_thresholds 必须严格满足 S > A > B > C")
        return self


class ScoreDimensionWeight(_StrictFrozenModel):
    """单个评分维度及其权重定义。"""

    key: str = Field(min_length=1)
    label: str = Field(min_length=1)
    weight: float = Field(gt=0.0, le=1.0)
    sub_metrics: tuple[str, ...] = Field(min_length=1)


class RoleWeights(_StrictFrozenModel):
    """三大职责（DPS / HEALER / TANK）独立权重表，每项权重之和必须严格等于 1.0。"""

    DPS: tuple[ScoreDimensionWeight, ...] = Field(min_length=1)
    HEALER: tuple[ScoreDimensionWeight, ...] = Field(min_length=1)
    TANK: tuple[ScoreDimensionWeight, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_weight_sums(self) -> RoleWeights:
        for role_name, dims in (
            ("DPS", self.DPS),
            ("HEALER", self.HEALER),
            ("TANK", self.TANK),
        ):
            total = sum(d.weight for d in dims)
            if not math.isclose(total, 1.0, rel_tol=0.0, abs_tol=1e-9):
                raise ValueError(f"职责 {role_name} 权重之和必须严格等于 1.0，实际为 {total:.12f}")
        return self

    def for_role(self, role: RoleType) -> tuple[ScoreDimensionWeight, ...]:
        """返回指定职责的评分维度列表。"""
        if role == "DPS":
            return self.DPS
        if role == "HEALER":
            return self.HEALER
        return self.TANK


class ScoringPreset(_StrictFrozenModel):
    """单套加权评分预设。"""

    preset_key: str = Field(min_length=1)
    name: str = Field(min_length=1)
    description: str = Field(min_length=1)
    default_benchmark_mode: BenchmarkMode
    is_system_default: bool
    max_penalty_cap: float = Field(ge=0.0, le=50.0)
    role_weights: RoleWeights


class ScoringPresets(_StrictFrozenModel):
    """评分预设集合。"""

    patch_version: str = Field(min_length=1)
    grade_thresholds: GradeThresholds
    presets: tuple[ScoringPreset, ...] = Field(min_length=1)


# ---------------------------------------------------------------------------
# 6. 聚合补丁元数据容器与缓存加载器
# ---------------------------------------------------------------------------


class PatchMetadata(_StrictFrozenModel):
    """单个赛季补丁的完整只读元数据快照，提供 O(1) 索引查询。"""

    patch_version: str
    level_constants: LevelConstants
    raid_registry: RaidRegistry
    kungfu_registry: KungfuRegistry
    buff_registry: BuffRegistry
    scoring_presets: ScoringPresets
    encounters: dict[int, EncounterConfig]
    buff_by_id: dict[int, BuffEntry]
    kungfu_by_id: dict[int, KungfuEntry]
    boss_by_id: dict[int, tuple[RaidEntry, BossEntry]]
    preset_by_key: dict[str, ScoringPreset]

    def get_buff(self, buff_id: int) -> BuffEntry | None:
        """按 Buff ID 查询规则条目。"""
        return self.buff_by_id.get(buff_id)

    def get_kungfu(self, kungfu_id: int) -> KungfuEntry | None:
        """按心法 ID 查询心法定义。"""
        return self.kungfu_by_id.get(kungfu_id)

    def get_encounter(self, boss_id: int) -> EncounterConfig | None:
        """按主 Boss ID 或备选双生 Boss ID 查询机制配置。"""
        return self.encounters.get(boss_id)

    def get_boss_info(self, boss_id: int) -> tuple[RaidEntry, BossEntry] | None:
        """按主 Boss ID 或备选 Boss ID 反查所属副本与首领序号。"""
        return self.boss_by_id.get(boss_id)

    def formation_buff_ids(self) -> frozenset[int]:
        """返回当前版本全部阵眼 Buff ID 集合（供小队聚类反推使用）。"""
        return frozenset(b.buff_id for b in self.buff_registry.buffs if b.category == "FORMATION")

    def battle_rez_buff_ids(self) -> frozenset[int]:
        """返回当前版本全部战复相关 Buff ID 集合。"""
        return frozenset(b.buff_id for b in self.buff_registry.buffs if b.category == "BATTLE_REZ")


def resolve_default_game_data_root() -> Path:
    """定位 Monorepo 根目录下的 game_data/ 路径。"""
    # backend/app/core/metadata.py -> parents[3] 为仓库根
    repo_root = Path(__file__).resolve().parents[3]
    return repo_root / "game_data"


def _read_json(path: Path) -> object:
    if not path.is_file():
        raise FileNotFoundError(f"未找到游戏元数据文件: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


@lru_cache(maxsize=8)
def _load_patch_metadata_cached(patch_version: str, root_str: str) -> PatchMetadata:
    patch_dir = Path(root_str) / "patches" / patch_version
    if not patch_dir.is_dir():
        raise FileNotFoundError(f"未找到指定赛季元数据目录: {patch_dir}")

    level_constants = LevelConstants.model_validate(_read_json(patch_dir / "level_constants.json"))
    raid_registry = RaidRegistry.model_validate(_read_json(patch_dir / "raid_registry.json"))
    kungfu_registry = KungfuRegistry.model_validate(_read_json(patch_dir / "kungfu_registry.json"))
    buff_registry = BuffRegistry.model_validate(_read_json(patch_dir / "buff_registry.json"))
    scoring_presets = ScoringPresets.model_validate(_read_json(patch_dir / "scoring_presets.json"))

    for name, ver in (
        ("level_constants", level_constants.patch_version),
        ("raid_registry", raid_registry.patch_version),
        ("kungfu_registry", kungfu_registry.patch_version),
        ("buff_registry", buff_registry.patch_version),
        ("scoring_presets", scoring_presets.patch_version),
    ):
        if ver != patch_version:
            raise ValueError(
                f"{name}.json 的 patch_version={ver!r} 与目录版本 {patch_version!r} 不一致"
            )

    encounters: dict[int, EncounterConfig] = {}
    boss_by_id: dict[int, tuple[RaidEntry, BossEntry]] = {}
    for raid in raid_registry.raids:
        for boss in raid.bosses:
            encounter_path = patch_dir / boss.encounter_file
            encounter = EncounterConfig.model_validate(_read_json(encounter_path))
            if encounter.boss_id != boss.boss_id or encounter.boss_index != boss.boss_index:
                raise ValueError(
                    f"{boss.encounter_file} 的 boss_id/boss_index 与 raid_registry.json 不一致"
                )
            all_boss_ids = (boss.boss_id, *boss.alt_boss_ids)
            for bid in all_boss_ids:
                encounters[bid] = encounter
                boss_by_id[bid] = (raid, boss)

    buff_by_id: dict[int, BuffEntry] = {}
    for buff in buff_registry.buffs:
        if buff.buff_id in buff_by_id:
            raise ValueError(f"buff_registry.json 存在重复 buff_id: {buff.buff_id}")
        buff_by_id[buff.buff_id] = buff

    kungfu_by_id: dict[int, KungfuEntry] = {}
    for kungfu in kungfu_registry.kungfus:
        if kungfu.kungfu_id in kungfu_by_id:
            raise ValueError(f"kungfu_registry.json 存在重复 kungfu_id: {kungfu.kungfu_id}")
        kungfu_by_id[kungfu.kungfu_id] = kungfu

    preset_by_key: dict[str, ScoringPreset] = {}
    for preset in scoring_presets.presets:
        if preset.preset_key in preset_by_key:
            raise ValueError(f"scoring_presets.json 存在重复 preset_key: {preset.preset_key}")
        preset_by_key[preset.preset_key] = preset

    return PatchMetadata(
        patch_version=patch_version,
        level_constants=level_constants,
        raid_registry=raid_registry,
        kungfu_registry=kungfu_registry,
        buff_registry=buff_registry,
        scoring_presets=scoring_presets,
        encounters=encounters,
        buff_by_id=buff_by_id,
        kungfu_by_id=kungfu_by_id,
        boss_by_id=boss_by_id,
        preset_by_key=preset_by_key,
    )


def load_patch_metadata(
    patch_version: str = "2026_s2_v130",
    game_data_root: Path | None = None,
) -> PatchMetadata:
    """按版本号加载强类型游戏元数据并启用进程级内存缓存。"""
    resolved_root = (game_data_root or resolve_default_game_data_root()).resolve()
    return _load_patch_metadata_cached(patch_version, str(resolved_root))


def clear_metadata_cache() -> None:
    """清空元数据内存缓存（主要用于单元测试隔离）。"""
    _load_patch_metadata_cached.cache_clear()
