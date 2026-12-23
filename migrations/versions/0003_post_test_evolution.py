"""Add post-test evolution tables and version quality columns.

Revision ID: 0003_post_test_evolution
Revises: 0002_intelligent_catalog
Create Date: 2026-12-23
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003_post_test_evolution"
down_revision = "0002_intelligent_catalog"
branch_labels = None
depends_on = None


def _has_table(name: str) -> bool:
    return name in sa.inspect(op.get_bind()).get_table_names()


def _has_column(table: str, col: str) -> bool:
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}
    return col in cols


def upgrade() -> None:
    # 1. Additive columns on song_versions
    if _has_table("song_versions"):
        with op.batch_alter_table("song_versions") as batch:
            if not _has_column("song_versions", "success_play_count"):
                batch.add_column(
                    sa.Column("success_play_count", sa.Integer(), nullable=False, server_default="0")
                )
            if not _has_column("song_versions", "is_preferred"):
                batch.add_column(
                    sa.Column("is_preferred", sa.Boolean(), nullable=False, server_default=sa.false())
                )
                batch.create_index("ix_song_versions_is_preferred", ["is_preferred"])
            if not _has_column("song_versions", "quality_score"):
                batch.add_column(sa.Column("quality_score", sa.Float(), nullable=True))
                batch.create_index("ix_song_versions_quality_score", ["quality_score"])
            if not _has_column("song_versions", "quality_label"):
                batch.add_column(
                    sa.Column(
                        "quality_label",
                        sa.String(40),
                        nullable=False,
                        server_default="Qualidade ainda não determinada",
                    )
                )

    # 2. New tables (additive, zero impact on existing data)
    if not _has_table("search_logs"):
        op.create_table(
            "search_logs",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("normalized_query", sa.String(160), nullable=False),
            sa.Column("room_hash", sa.String(16), nullable=False),
            sa.Column("local_results_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("source", sa.String(32), nullable=False, server_default="catalog_local"),
            sa.Column("external_called", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("served_locally", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("added_to_queue", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("response_ms", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("had_error", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_search_logs_normalized_query", "search_logs", ["normalized_query"])
        op.create_index("ix_search_logs_room_hash", "search_logs", ["room_hash"])
        op.create_index("ix_search_logs_created_at", "search_logs", ["created_at"])
        op.create_index(
            "ix_search_logs_created_norm", "search_logs", ["created_at", "normalized_query"]
        )

    if not _has_table("unmet_demands"):
        op.create_table(
            "unmet_demands",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("normalized_query", sa.String(160), nullable=False, unique=True),
            sa.Column("display_query", sa.String(160), nullable=False),
            sa.Column("artist_hint", sa.String(120), nullable=True),
            sa.Column("request_count", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("distinct_rooms_count", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("seen_room_hashes", sa.Text(), nullable=False, server_default="[]"),
            sa.Column("priority_score", sa.Float(), nullable=False, server_default="1.0"),
            sa.Column("status", sa.String(24), nullable=False, server_default="open"),
            sa.Column(
                "resolved_song_id",
                sa.String(36),
                sa.ForeignKey("songs.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("first_requested_at", sa.DateTime(), nullable=False),
            sa.Column("last_requested_at", sa.DateTime(), nullable=False),
        )
        op.create_index(
            "ix_unmet_demands_normalized_query", "unmet_demands", ["normalized_query"], unique=True
        )
        op.create_index("ix_unmet_demands_priority_score", "unmet_demands", ["priority_score"])
        op.create_index("ix_unmet_demands_status", "unmet_demands", ["status"])
        op.create_index("ix_unmet_demands_last_requested_at", "unmet_demands", ["last_requested_at"])

    if not _has_table("version_ratings"):
        op.create_table(
            "version_ratings",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "room_id",
                sa.String(36),
                sa.ForeignKey("rooms.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("playback_id", sa.String(64), nullable=False),
            sa.Column("video_id", sa.String(16), nullable=False),
            sa.Column(
                "participant_id",
                sa.String(36),
                sa.ForeignKey("participants.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("category", sa.String(32), nullable=False),
            sa.Column("is_positive", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("comment", sa.String(300), nullable=False, server_default=""),
            sa.Column("resolved_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint(
                "playback_id", "participant_id", name="uq_version_rating_playback_participant"
            ),
        )
        op.create_index("ix_version_ratings_room_id", "version_ratings", ["room_id"])
        op.create_index("ix_version_ratings_playback_id", "version_ratings", ["playback_id"])
        op.create_index("ix_version_ratings_video_id", "version_ratings", ["video_id"])
        op.create_index("ix_version_ratings_category", "version_ratings", ["category"])
        op.create_index(
            "ix_version_ratings_video_created", "version_ratings", ["video_id", "created_at"]
        )

    if not _has_table("admin_alerts"):
        op.create_table(
            "admin_alerts",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("alert_key", sa.String(80), nullable=False),
            sa.Column("category", sa.String(32), nullable=False, server_default="system"),
            sa.Column("severity", sa.String(16), nullable=False, server_default="warning"),
            sa.Column("title", sa.String(160), nullable=False),
            sa.Column("message", sa.Text(), nullable=False),
            sa.Column("occurrences", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("first_seen_at", sa.DateTime(), nullable=False),
            sa.Column("last_seen_at", sa.DateTime(), nullable=False),
            sa.Column("resolved_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_admin_alerts_alert_key", "admin_alerts", ["alert_key"])
        op.create_index("ix_admin_alerts_active_key", "admin_alerts", ["alert_key", "resolved_at"])

    if not _has_table("user_feedback"):
        op.create_table(
            "user_feedback",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("category", sa.String(32), nullable=False, server_default="other"),
            sa.Column("message", sa.Text(), nullable=False),
            sa.Column("contact", sa.String(120), nullable=False, server_default=""),
            sa.Column("device_hint", sa.String(64), nullable=False, server_default="Desconhecido"),
            sa.Column("status", sa.String(24), nullable=False, server_default="new"),
            sa.Column("admin_notes", sa.Text(), nullable=False, server_default=""),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_user_feedback_category", "user_feedback", ["category"])
        op.create_index("ix_user_feedback_status", "user_feedback", ["status"])
        op.create_index("ix_user_feedback_created_at", "user_feedback", ["created_at"])

    if not _has_table("room_retrospectives"):
        op.create_table(
            "room_retrospectives",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "room_id",
                sa.String(36),
                sa.ForeignKey("rooms.id", ondelete="CASCADE"),
                nullable=False,
                unique=True,
            ),
            sa.Column("share_token", sa.String(48), nullable=False, unique=True),
            sa.Column("summary_json", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("hide_participants", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
        op.create_index(
            "ix_room_retrospectives_share_token", "room_retrospectives", ["share_token"], unique=True
        )
        op.create_index("ix_room_retrospectives_expires_at", "room_retrospectives", ["expires_at"])

    if not _has_table("normalization_rules"):
        op.create_table(
            "normalization_rules",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("source_ref", sa.String(500), nullable=False, unique=True),
            sa.Column("default_artist", sa.String(120), nullable=False, server_default=""),
            sa.Column("default_genre", sa.String(60), nullable=False, server_default=""),
            sa.Column("default_language", sa.String(16), nullable=False, server_default="pt-BR"),
            sa.Column("default_version_type", sa.String(32), nullable=False, server_default=""),
            sa.Column("strip_prefixes", sa.Text(), nullable=False, server_default=""),
            sa.Column("strip_suffixes", sa.Text(), nullable=False, server_default=""),
            sa.Column("replacements_json", sa.Text(), nullable=False, server_default="[]"),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )
        op.create_index(
            "ix_normalization_rules_source_ref", "normalization_rules", ["source_ref"], unique=True
        )

    if not _has_table("device_metrics"):
        op.create_table(
            "device_metrics",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("day_key", sa.String(10), nullable=False),
            sa.Column("platform", sa.String(32), nullable=False, server_default="Desconhecido"),
            sa.Column("browser", sa.String(32), nullable=False, server_default="Desconhecido"),
            sa.Column("count", sa.Integer(), nullable=False, server_default="0"),
            sa.UniqueConstraint(
                "day_key", "platform", "browser", name="uq_device_metric_day_plat_br"
            ),
        )
        op.create_index("ix_device_metrics_day_key", "device_metrics", ["day_key"])


def downgrade() -> None:
    for tbl in (
        "device_metrics",
        "normalization_rules",
        "room_retrospectives",
        "user_feedback",
        "admin_alerts",
        "version_ratings",
        "unmet_demands",
        "search_logs",
    ):
        if _has_table(tbl):
            op.drop_table(tbl)
    if _has_table("song_versions"):
        existing_idx = {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("song_versions")}
        with op.batch_alter_table("song_versions") as batch:
            for idx_name in ("ix_song_versions_quality_score", "ix_song_versions_is_preferred"):
                if idx_name in existing_idx:
                    batch.drop_index(idx_name)
            for col in ("quality_label", "quality_score", "is_preferred", "success_play_count"):
                if _has_column("song_versions", col):
                    batch.drop_column(col)
