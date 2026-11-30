"""首版全量核心业务表与必需索引初始化迁移。

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-11-30 14:30:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSONB_COL = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    # 1. users
    op.create_table(
        "users",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("username", sa.String(length=64), nullable=False),
        sa.Column("email", sa.String(length=160), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column("role", sa.String(length=16), nullable=False, server_default="USER"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_users_username", "users", ["username"], unique=True)
    op.create_index("ix_users_email", "users", ["email"], unique=True)

    # 2. character_profiles
    op.create_table(
        "character_profiles",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("server_name", sa.String(length=64), nullable=False),
        sa.Column("character_name", sa.String(length=64), nullable=False),
        sa.Column("main_kungfu_id", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("all_star_points", sa.Float(), nullable=False, server_default="0"),
        sa.Column("median_parse", sa.Float(), nullable=False, server_default="0"),
        sa.Column("total_kills", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("is_hidden_opt_out", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column(
            "claim_user_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("server_name", "character_name", name="uq_character_server_name"),
    )
    op.create_index(
        "ix_character_profiles_kungfu_allstar",
        "character_profiles",
        ["main_kungfu_id", "all_star_points"],
    )

    # 3. character_gear_profiles
    op.create_table(
        "character_gear_profiles",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "character_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("character_profiles.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "owner_user_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("patch_version", sa.String(length=32), nullable=False),
        sa.Column("kungfu_id", sa.Integer(), nullable=False),
        sa.Column("source_type", sa.String(length=32), nullable=False, server_default="MANUAL"),
        sa.Column("build_name", sa.String(length=96), nullable=False, server_default="默认配装"),
        sa.Column("gear_score", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("stats_snapshot", JSONB_COL, nullable=False),
        sa.Column("talents_snapshot", JSONB_COL, nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_char_gear_lookup",
        "character_gear_profiles",
        ["character_id", "patch_version", "is_active"],
    )

    # 4. raid_campaigns
    op.create_table(
        "raid_campaigns",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "owner_user_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("team_name", sa.String(length=96), nullable=False),
        sa.Column("patch_version", sa.String(length=32), nullable=False),
        sa.Column("raid_id", sa.Integer(), nullable=False),
        sa.Column("difficulty", sa.String(length=32), nullable=False),
        sa.Column("cd_week", sa.String(length=32), nullable=False),
        sa.Column("bosses_killed_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_bosses_count", sa.Integer(), nullable=False, server_default="5"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )

    # 5. reports
    op.create_table(
        "reports",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "uploader_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "campaign_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("raid_campaigns.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("patch_version", sa.String(length=32), nullable=False),
        sa.Column("raid_id", sa.Integer(), nullable=False),
        sa.Column("raw_oss_key", sa.String(length=512), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="QUEUED"),
        sa.Column("error_summary", sa.Text(), nullable=True),
        sa.Column("default_anonymous", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("share_short_code", sa.String(length=24), nullable=True),
        sa.Column("anon_share_token", sa.String(length=64), nullable=True),
        sa.Column("raid_summary_cache", JSONB_COL, nullable=False),
        sa.Column("raw_cleaned_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_reports_share_short_code", "reports", ["share_short_code"], unique=True)
    op.create_index("ix_reports_anon_share_token", "reports", ["anon_share_token"], unique=True)

    # 6. fights
    op.create_table(
        "fights",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "report_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("reports.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("raid_id", sa.Integer(), nullable=False),
        sa.Column("boss_index", sa.Integer(), nullable=False),
        sa.Column("boss_id", sa.Integer(), nullable=False),
        sa.Column("boss_name", sa.String(length=96), nullable=False),
        sa.Column("difficulty", sa.String(length=32), nullable=False),
        sa.Column("pull_number", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("campaign_pull_number", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pull_outcome", sa.String(length=16), nullable=False, server_default="WIPE"),
        sa.Column("is_reset_wipe", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("is_kill", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("first_puller_name", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("wipe_root_cause", JSONB_COL, nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("active_duration_ms", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("boss_hp_left_pct", sa.Float(), nullable=False, server_default="100"),
        sa.Column("max_phase_reached", sa.String(length=16), nullable=False, server_default="P1"),
        sa.Column("total_raid_damage", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("fight_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("is_duplicate", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column(
            "duplicate_of_fight_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("fights.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("parquet_oss_key", sa.String(length=512), nullable=True),
        sa.Column("parquet_cleaned_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("text_report_cache", JSONB_COL, nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_fights_raid_boss_started", "fights", ["raid_id", "boss_index", "started_at"]
    )
    op.create_index(
        "ix_fights_report_boss_pull", "fights", ["report_id", "boss_index", "pull_number"]
    )
    op.create_index("ix_fights_fingerprint", "fights", ["fight_fingerprint"])

    # 7. fight_participants
    op.create_table(
        "fight_participants",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "fight_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("fights.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "character_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("character_profiles.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("raw_player_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("player_name", sa.String(length=64), nullable=False),
        sa.Column("server_name", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("anon_label", sa.String(length=32), nullable=False),
        sa.Column("kungfu_id", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("role", sa.String(length=16), nullable=False, server_default="DPS"),
        sa.Column("party_id", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("gear_score", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("excluded_from_omdps", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("ndps", sa.Float(), nullable=False, server_default="0"),
        sa.Column("pdps", sa.Float(), nullable=False, server_default="0"),
        sa.Column("rdps", sa.Float(), nullable=False, server_default="0"),
        sa.Column("imdps", sa.Float(), nullable=False, server_default="0"),
        sa.Column("omdps", sa.Float(), nullable=False, server_default="0"),
        sa.Column("raw_hps", sa.Float(), nullable=False, server_default="0"),
        sa.Column("ehps", sa.Float(), nullable=False, server_default="0"),
        sa.Column("overheal_pct", sa.Float(), nullable=False, server_default="0"),
        sa.Column("critical_heal", sa.Float(), nullable=False, server_default="0"),
        sa.Column("lifesaving_heal_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("mitigated_dmg", sa.Float(), nullable=False, server_default="0"),
        sa.Column("lifesaving_mit_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("burst_align_score", sa.Float(), nullable=False, server_default="0"),
        sa.Column("gcd_idle_pct", sa.Float(), nullable=False, server_default="0"),
        sa.Column("crit_z_score", sa.Float(), nullable=False, server_default="0"),
        sa.Column("dot_uptime_pct", sa.Float(), nullable=False, server_default="0"),
        sa.Column("avoidable_hits", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("avoidable_dmg", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("rdps_parse", sa.Float(), nullable=True),
        sa.Column("ndps_parse", sa.Float(), nullable=True),
        sa.Column("ehps_parse", sa.Float(), nullable=True),
        sa.Column("weighted_score", sa.Float(), nullable=False, server_default="0"),
        sa.Column("score_grade", sa.String(length=4), nullable=False, server_default="C"),
        sa.Column("score_breakdown", JSONB_COL, nullable=False),
    )
    op.create_index("ix_fp_fight_role", "fight_participants", ["fight_id", "role"])
    op.create_index("ix_fp_kungfu_rdps", "fight_participants", ["kungfu_id", "rdps"])
    op.create_index("ix_fp_character_fight", "fight_participants", ["character_id", "fight_id"])

    # 8. scoring_presets
    op.create_table(
        "scoring_presets",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "owner_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("preset_key", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=96), nullable=False),
        sa.Column("role", sa.String(length=16), nullable=False, server_default="ALL"),
        sa.Column(
            "benchmark_mode", sa.String(length=32), nullable=False, server_default="RAID_RELATIVE"
        ),
        sa.Column("weights_config", JSONB_COL, nullable=False),
        sa.Column("is_system_default", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_scoring_presets_preset_key", "scoring_presets", ["preset_key"])

    # 9. death_records
    op.create_table(
        "death_records",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "fight_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("fights.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("player_name", sa.String(length=64), nullable=False),
        sa.Column("anon_label", sa.String(length=32), nullable=False, server_default=""),
        sa.Column("death_order", sa.Integer(), nullable=False),
        sa.Column("death_time_ms", sa.Integer(), nullable=False),
        sa.Column("killing_skill", sa.String(length=64), nullable=False),
        sa.Column("diagnosis_tags", JSONB_COL, nullable=False),
        sa.Column("recap_events", JSONB_COL, nullable=False),
    )
    op.create_index("ix_death_records_fight_id", "death_records", ["fight_id"])

    # 10. mechanic_events
    op.create_table(
        "mechanic_events",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "fight_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("fights.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column("player_name", sa.String(length=64), nullable=False),
        sa.Column("anon_label", sa.String(length=32), nullable=False, server_default=""),
        sa.Column("ts_ms", sa.Integer(), nullable=False),
        sa.Column("skill_id", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("delay_ms", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("value", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("meta", JSONB_COL, nullable=False),
    )
    op.create_index("ix_mechanic_events_fight_id", "mechanic_events", ["fight_id"])

    # 11. tank_ot_events
    op.create_table(
        "tank_ot_events",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "fight_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("fights.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("ts_ms", sa.Integer(), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("victim_name", sa.String(length=64), nullable=False),
        sa.Column("expected_tank", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("damage_taken", sa.BigInteger(), nullable=False, server_default="0"),
    )
    op.create_index("ix_tank_ot_events_fight_id", "tank_ot_events", ["fight_id"])

    # 12. parse_buckets
    op.create_table(
        "parse_buckets",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column("patch_version", sa.String(length=32), nullable=False),
        sa.Column("boss_id", sa.Integer(), nullable=False),
        sa.Column("difficulty", sa.String(length=32), nullable=False),
        sa.Column("kungfu_id", sa.Integer(), nullable=False),
        sa.Column("gear_tier", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("sample_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("rdps_percentiles", JSONB_COL, nullable=False),
        sa.Column("ndps_percentiles", JSONB_COL, nullable=False),
        sa.Column("ehps_percentiles", JSONB_COL, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "patch_version",
            "boss_id",
            "difficulty",
            "kungfu_id",
            "gear_tier",
            name="uq_parse_buckets_key",
        ),
    )

    # 13. site_support_meta
    op.create_table(
        "site_support_meta",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column("month_label", sa.String(length=32), nullable=False, unique=True),
        sa.Column("monthly_server_cost_cny", sa.Float(), nullable=False, server_default="100"),
        sa.Column("monthly_support_received_cny", sa.Float(), nullable=False, server_default="0"),
        sa.Column("cost_breakdown", JSONB_COL, nullable=False),
        sa.Column("supporter_wall", JSONB_COL, nullable=False),
        sa.Column("notice_text", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("site_support_meta")
    op.drop_table("parse_buckets")
    op.drop_index("ix_tank_ot_events_fight_id", table_name="tank_ot_events")
    op.drop_table("tank_ot_events")
    op.drop_index("ix_mechanic_events_fight_id", table_name="mechanic_events")
    op.drop_table("mechanic_events")
    op.drop_index("ix_death_records_fight_id", table_name="death_records")
    op.drop_table("death_records")
    op.drop_index("ix_scoring_presets_preset_key", table_name="scoring_presets")
    op.drop_table("scoring_presets")
    op.drop_index("ix_fp_character_fight", table_name="fight_participants")
    op.drop_index("ix_fp_kungfu_rdps", table_name="fight_participants")
    op.drop_index("ix_fp_fight_role", table_name="fight_participants")
    op.drop_table("fight_participants")
    op.drop_index("ix_fights_fingerprint", table_name="fights")
    op.drop_index("ix_fights_report_boss_pull", table_name="fights")
    op.drop_index("ix_fights_raid_boss_started", table_name="fights")
    op.drop_table("fights")
    op.drop_index("ix_reports_anon_share_token", table_name="reports")
    op.drop_index("ix_reports_share_short_code", table_name="reports")
    op.drop_table("reports")
    op.drop_table("raid_campaigns")
    op.drop_index("ix_char_gear_lookup", table_name="character_gear_profiles")
    op.drop_table("character_gear_profiles")
    op.drop_index("ix_character_profiles_kungfu_allstar", table_name="character_profiles")
    op.drop_table("character_profiles")
    op.drop_index("ix_users_email", table_name="users")
    op.drop_index("ix_users_username", table_name="users")
    op.drop_table("users")
