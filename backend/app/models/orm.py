"""JX3Logs 核心 PostgreSQL 16 ORM 模型定义（严格对齐文档 5.3 节与 03 规范第 4 节索引硬约束）。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.database import JSONB_TYPE, Base


def _utcnow() -> datetime:
    return datetime.now(UTC)


class User(Base):
    """站内轻量账号表（支持 USER / ADMIN 角色，游客浏览无需登录）。"""

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    email: Mapped[str] = mapped_column(String(160), unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="USER")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )


class CharacterProfile(Base):
    """角色个人档案主页表（支持全明星积分、中位分位、角色认领与 Opt-out 退榜隐藏）。"""

    __tablename__ = "character_profiles"
    __table_args__ = (
        UniqueConstraint("server_name", "character_name", name="uq_character_server_name"),
        Index("ix_character_profiles_kungfu_allstar", "main_kungfu_id", "all_star_points"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    server_name: Mapped[str] = mapped_column(String(64), nullable=False)
    character_name: Mapped[str] = mapped_column(String(64), nullable=False)
    main_kungfu_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    all_star_points: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    median_parse: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    total_kills: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_hidden_opt_out: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    claim_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    gear_profiles: Mapped[list[CharacterGearProfile]] = relationship(
        back_populates="character", cascade="all, delete-orphan"
    )


class CharacterGearProfile(Base):
    """角色个人配装与面板属性快照表。"""

    __tablename__ = "character_gear_profiles"
    __table_args__ = (Index("ix_char_gear_lookup", "character_id", "patch_version", "is_active"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    character_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("character_profiles.id", ondelete="CASCADE"), nullable=False
    )
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    patch_version: Mapped[str] = mapped_column(String(32), nullable=False)
    kungfu_id: Mapped[int] = mapped_column(Integer, nullable=False)
    source_type: Mapped[str] = mapped_column(String(32), nullable=False, default="MANUAL")
    build_name: Mapped[str] = mapped_column(String(96), nullable=False, default="默认配装")
    gear_score: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    stats_snapshot: Mapped[dict[str, object]] = mapped_column(
        JSONB_TYPE, nullable=False, default=dict
    )
    talents_snapshot: Mapped[dict[str, object]] = mapped_column(
        JSONB_TYPE, nullable=False, default=dict
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )

    character: Mapped[CharacterProfile] = relationship(back_populates="gear_profiles")


class RaidCampaign(Base):
    """跨 CD / 多日开荒团队进度归档表。"""

    __tablename__ = "raid_campaigns"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    team_name: Mapped[str] = mapped_column(String(96), nullable=False)
    patch_version: Mapped[str] = mapped_column(String(32), nullable=False)
    raid_id: Mapped[int] = mapped_column(Integer, nullable=False)
    difficulty: Mapped[str] = mapped_column(String(32), nullable=False)
    cd_week: Mapped[str] = mapped_column(String(32), nullable=False)
    bosses_killed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_bosses_count: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


class Report(Base):
    """上传报告主表（支持单文件与多文件拼装、匿名分享 Token 及 L1 原始日志清理标记）。"""

    __tablename__ = "reports"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    uploader_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    campaign_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("raid_campaigns.id", ondelete="SET NULL"), nullable=True
    )
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    patch_version: Mapped[str] = mapped_column(String(32), nullable=False, default="2026_s2_v130")
    raid_id: Mapped[int] = mapped_column(Integer, nullable=False, default=202601)
    raw_oss_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="QUEUED")
    error_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    default_anonymous: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    share_short_code: Mapped[str | None] = mapped_column(
        String(24), unique=True, nullable=True, index=True
    )
    anon_share_token: Mapped[str | None] = mapped_column(
        String(64), unique=True, nullable=True, index=True
    )
    raid_summary_cache: Mapped[dict[str, object]] = mapped_column(
        JSONB_TYPE, nullable=False, default=dict
    )
    raw_cleaned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    fights: Mapped[list[Fight]] = relationship(
        back_populates="report", cascade="all, delete-orphan"
    )


class Fight(Base):
    """单场首领战斗摘要表（含分首领序号、拉脱标记、去重指纹与 Parquet 快照键）。"""

    __tablename__ = "fights"
    __table_args__ = (
        Index("ix_fights_raid_boss_started", "raid_id", "boss_index", "started_at"),
        Index("ix_fights_report_boss_pull", "report_id", "boss_index", "pull_number"),
        Index("ix_fights_fingerprint", "fight_fingerprint"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    report_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("reports.id", ondelete="CASCADE"), nullable=False
    )
    raid_id: Mapped[int] = mapped_column(Integer, nullable=False)
    boss_index: Mapped[int] = mapped_column(Integer, nullable=False)
    boss_id: Mapped[int] = mapped_column(Integer, nullable=False)
    boss_name: Mapped[str] = mapped_column(String(96), nullable=False)
    difficulty: Mapped[str] = mapped_column(String(32), nullable=False)
    pull_number: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    campaign_pull_number: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pull_outcome: Mapped[str] = mapped_column(String(16), nullable=False, default="WIPE")
    is_reset_wipe: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_kill: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    first_puller_name: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    wipe_root_cause: Mapped[dict[str, object]] = mapped_column(
        JSONB_TYPE, nullable=False, default=dict
    )
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    active_duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    boss_hp_left_pct: Mapped[float] = mapped_column(Float, nullable=False, default=100.0)
    max_phase_reached: Mapped[str] = mapped_column(String(16), nullable=False, default="P1")
    total_raid_damage: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    fight_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    is_duplicate: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    duplicate_of_fight_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("fights.id", ondelete="SET NULL"), nullable=True
    )
    parquet_oss_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    parquet_cleaned_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    text_report_cache: Mapped[dict[str, object]] = mapped_column(
        JSONB_TYPE, nullable=False, default=dict
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    report: Mapped[Report] = relationship(back_populates="fights")
    participants: Mapped[list[FightParticipant]] = relationship(
        back_populates="fight", cascade="all, delete-orphan"
    )
    deaths: Mapped[list[DeathRecordRow]] = relationship(
        back_populates="fight", cascade="all, delete-orphan"
    )
    mechanic_events: Mapped[list[MechanicEventRow]] = relationship(
        back_populates="fight", cascade="all, delete-orphan"
    )
    tank_ot_events: Mapped[list[TankOtEventRow]] = relationship(
        back_populates="fight", cascade="all, delete-orphan"
    )


class FightParticipant(Base):
    """单场战斗成员多维指标与加权评分摘要表。"""

    __tablename__ = "fight_participants"
    __table_args__ = (
        Index("ix_fp_fight_role", "fight_id", "role"),
        Index("ix_fp_kungfu_rdps", "kungfu_id", "rdps"),
        Index("ix_fp_character_fight", "character_id", "fight_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    fight_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("fights.id", ondelete="CASCADE"), nullable=False
    )
    character_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("character_profiles.id", ondelete="SET NULL"), nullable=True
    )
    raw_player_id: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    player_name: Mapped[str] = mapped_column(String(64), nullable=False)
    server_name: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    anon_label: Mapped[str] = mapped_column(String(32), nullable=False)
    kungfu_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="DPS")
    party_id: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    gear_score: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    excluded_from_omdps: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # 五维 DPS
    ndps: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    pdps: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    rdps: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    imdps: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    omdps: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)

    # 治疗与减伤
    raw_hps: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    ehps: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    overheal_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    critical_heal: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    lifesaving_heal_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    mitigated_dmg: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    lifesaving_mit_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # 协同、手法与机制
    burst_align_score: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    gcd_idle_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    crit_z_score: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    dot_uptime_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    avoidable_hits: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    avoidable_dmg: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)

    # Parse 与加权评分
    rdps_parse: Mapped[float | None] = mapped_column(Float, nullable=True)
    ndps_parse: Mapped[float | None] = mapped_column(Float, nullable=True)
    ehps_parse: Mapped[float | None] = mapped_column(Float, nullable=True)
    weighted_score: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    score_grade: Mapped[str] = mapped_column(String(4), nullable=False, default="C")
    score_breakdown: Mapped[dict[str, object]] = mapped_column(
        JSONB_TYPE, nullable=False, default=dict
    )

    fight: Mapped[Fight] = relationship(back_populates="participants")


class ScoringPresetRecord(Base):
    """分职责评分预设表（系统默认只读 + 登录用户自定义预设）。"""

    __tablename__ = "scoring_presets"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    owner_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    preset_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(96), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="ALL")
    benchmark_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="RAID_RELATIVE")
    weights_config: Mapped[dict[str, object]] = mapped_column(
        JSONB_TYPE, nullable=False, default=dict
    )
    is_system_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


class DeathRecordRow(Base):
    """死亡回放与死因诊断记录表。"""

    __tablename__ = "death_records"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    fight_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("fights.id", ondelete="CASCADE"), nullable=False, index=True
    )
    player_name: Mapped[str] = mapped_column(String(64), nullable=False)
    anon_label: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    death_order: Mapped[int] = mapped_column(Integer, nullable=False)
    death_time_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    killing_skill: Mapped[str] = mapped_column(String(64), nullable=False)
    diagnosis_tags: Mapped[list[str]] = mapped_column(JSONB_TYPE, nullable=False, default=list)
    recap_events: Mapped[list[dict[str, object]]] = mapped_column(
        JSONB_TYPE, nullable=False, default=list
    )

    fight: Mapped[Fight] = relationship(back_populates="deaths")


class MechanicEventRow(Base):
    """机制事件明细表（可规避犯错、转火延迟、打断、驱散）。"""

    __tablename__ = "mechanic_events"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    fight_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("fights.id", ondelete="CASCADE"), nullable=False, index=True
    )
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    player_name: Mapped[str] = mapped_column(String(64), nullable=False)
    anon_label: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    ts_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    skill_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    delay_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    value: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    meta: Mapped[dict[str, object]] = mapped_column(JSONB_TYPE, nullable=False, default=dict)

    fight: Mapped[Fight] = relationship(back_populates="mechanic_events")


class TankOtEventRow(Base):
    """坦克 OT 失控事件记录表。"""

    __tablename__ = "tank_ot_events"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    fight_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("fights.id", ondelete="CASCADE"), nullable=False, index=True
    )
    ts_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    victim_name: Mapped[str] = mapped_column(String(64), nullable=False)
    expected_tank: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    damage_taken: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)

    fight: Mapped[Fight] = relationship(back_populates="tank_ot_events")


class ParseBucket(Base):
    """全站分心法/装分档位 Parse 百分位聚合桶。"""

    __tablename__ = "parse_buckets"
    __table_args__ = (
        UniqueConstraint(
            "patch_version",
            "boss_id",
            "difficulty",
            "kungfu_id",
            "gear_tier",
            name="uq_parse_buckets_key",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    patch_version: Mapped[str] = mapped_column(String(32), nullable=False)
    boss_id: Mapped[int] = mapped_column(Integer, nullable=False)
    difficulty: Mapped[str] = mapped_column(String(32), nullable=False)
    kungfu_id: Mapped[int] = mapped_column(Integer, nullable=False)
    gear_tier: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sample_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rdps_percentiles: Mapped[dict[str, object]] = mapped_column(
        JSONB_TYPE, nullable=False, default=dict
    )
    ndps_percentiles: Mapped[dict[str, object]] = mapped_column(
        JSONB_TYPE, nullable=False, default=dict
    )
    ehps_percentiles: Mapped[dict[str, object]] = mapped_column(
        JSONB_TYPE, nullable=False, default=dict
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )


class SiteSupportMeta(Base):
    """小站月度服务器账单公示与纯纪念支持鸣谢墙动态配置表（严禁绑定任何特权）。"""

    __tablename__ = "site_support_meta"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    month_label: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    monthly_server_cost_cny: Mapped[float] = mapped_column(Float, nullable=False, default=100.0)
    monthly_support_received_cny: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    cost_breakdown: Mapped[list[dict[str, object]]] = mapped_column(
        JSONB_TYPE, nullable=False, default=list
    )
    supporter_wall: Mapped[list[dict[str, object]]] = mapped_column(
        JSONB_TYPE, nullable=False, default=list
    )
    notice_text: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default=(
            "本站全功能 100% 永久免费，自愿赞赏仅用于补贴服务器与带宽开销，不绑定任何功能权限。"
        ),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )
