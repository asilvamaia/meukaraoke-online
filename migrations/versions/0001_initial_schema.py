"""Initial multi-tenant schema for Meu Karaoke Online.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-22
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "rooms",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("code", sa.String(12), nullable=False, unique=True),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("host_participant_id", sa.String(36), nullable=True),
        sa.Column("admin_token_hash", sa.String(128), nullable=False),
        sa.Column("tv_pairing_code_hash", sa.String(128), nullable=False),
        sa.Column("tv_pairing_code_display", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="active"),
        sa.Column("is_locked", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("last_activity_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("closed_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_rooms_code", "rooms", ["code"], unique=True)
    op.create_index("ix_rooms_status", "rooms", ["status"])
    op.create_index("ix_rooms_last_activity_at", "rooms", ["last_activity_at"])
    op.create_index("ix_rooms_expires_at", "rooms", ["expires_at"])

    op.create_table(
        "participants",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("room_id", sa.String(36), sa.ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False),
        sa.Column("nickname", sa.String(40), nullable=False),
        sa.Column("role", sa.String(16), nullable=False, server_default="guest"),
        sa.Column("is_banned", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("joined_at", sa.DateTime(), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_participants_room_id", "participants", ["room_id"])

    op.create_table(
        "participant_sessions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("participant_id", sa.String(36), sa.ForeignKey("participants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("room_id", sa.String(36), sa.ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token_hash", sa.String(128), nullable=False, unique=True),
        sa.Column("csrf_token", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_participant_sessions_token_hash", "participant_sessions", ["token_hash"], unique=True)
    op.create_index("ix_participant_sessions_room_id", "participant_sessions", ["room_id"])
    op.create_index("ix_participant_sessions_participant_id", "participant_sessions", ["participant_id"])

    op.create_table(
        "playback_devices",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("room_id", sa.String(36), sa.ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False),
        sa.Column("label", sa.String(80), nullable=False, server_default="TV Principal"),
        sa.Column("token_hash", sa.String(128), nullable=False, unique=True),
        sa.Column("is_master", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("socket_sid", sa.String(128), nullable=True),
        sa.Column("last_heartbeat_at", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_playback_devices_room_id", "playback_devices", ["room_id"])
    op.create_index("ix_playback_devices_token_hash", "playback_devices", ["token_hash"], unique=True)

    op.create_table(
        "song_references",
        sa.Column("video_id", sa.String(16), primary_key=True),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("artist", sa.String(120), nullable=True),
        sa.Column("channel_title", sa.String(120), nullable=True),
        sa.Column("duration_seconds", sa.Integer(), nullable=True),
        sa.Column("thumbnail_url", sa.String(500), nullable=False),
        sa.Column("genre", sa.String(60), nullable=True),
        sa.Column("search_text", sa.Text(), nullable=False, server_default=""),
        sa.Column("is_embeddable", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("play_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_song_references_genre", "song_references", ["genre"])
    op.create_index("ix_song_references_play_count", "song_references", ["play_count"])

    op.create_table(
        "queue_items",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("room_id", sa.String(36), sa.ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False),
        sa.Column("video_id", sa.String(16), sa.ForeignKey("song_references.video_id"), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("artist", sa.String(120), nullable=True),
        sa.Column("thumbnail_url", sa.String(500), nullable=False, server_default=""),
        sa.Column("duration_seconds", sa.Integer(), nullable=True),
        sa.Column("singer_participant_id", sa.String(36), sa.ForeignKey("participants.id", ondelete="SET NULL"), nullable=True),
        sa.Column("singer_name", sa.String(40), nullable=False),
        sa.Column("duet_partner_name", sa.String(40), nullable=True),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(16), nullable=False, server_default="queued"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_queue_room_status_pos", "queue_items", ["room_id", "status", "position"])

    op.create_table(
        "playback_state",
        sa.Column("room_id", sa.String(36), sa.ForeignKey("rooms.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("playback_id", sa.String(64), nullable=True),
        sa.Column("current_queue_item_id", sa.String(36), nullable=True),
        sa.Column("video_id", sa.String(16), nullable=True),
        sa.Column("title", sa.String(200), nullable=True),
        sa.Column("singer_name", sa.String(40), nullable=True),
        sa.Column("duet_partner_name", sa.String(40), nullable=True),
        sa.Column("duration_seconds", sa.Integer(), nullable=True),
        sa.Column("position_seconds", sa.Float(), nullable=False, server_default="0"),
        sa.Column("is_playing", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("is_paused", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("volume", sa.Float(), nullable=False, server_default="0.85"),
        sa.Column("voting_open", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("voting_closes_at", sa.DateTime(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )

    op.create_table(
        "play_history",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("room_id", sa.String(36), sa.ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False),
        sa.Column("playback_id", sa.String(64), nullable=True, unique=True),
        sa.Column("video_id", sa.String(16), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("singer_participant_id", sa.String(36), nullable=True),
        sa.Column("singer_name", sa.String(40), nullable=False),
        sa.Column("duet_partner_name", sa.String(40), nullable=True),
        sa.Column("fun_score", sa.Integer(), nullable=True),
        sa.Column("audience_score", sa.Float(), nullable=True),
        sa.Column("vote_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("end_reason", sa.String(32), nullable=False, server_default="complete"),
        sa.Column("played_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_history_room_played", "play_history", ["room_id", "played_at"])

    op.create_table(
        "favorites",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("room_id", sa.String(36), sa.ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False),
        sa.Column("participant_id", sa.String(36), sa.ForeignKey("participants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("video_id", sa.String(16), sa.ForeignKey("song_references.video_id"), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("participant_id", "video_id", name="uq_favorite_participant_video"),
    )

    op.create_table(
        "reactions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("room_id", sa.String(36), sa.ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False),
        sa.Column("participant_id", sa.String(36), sa.ForeignKey("participants.id", ondelete="SET NULL"), nullable=True),
        sa.Column("emoji", sa.String(16), nullable=False),
        sa.Column("sender_name", sa.String(40), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_reactions_room_id", "reactions", ["room_id"])

    op.create_table(
        "votes",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("room_id", sa.String(36), sa.ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False),
        sa.Column("playback_id", sa.String(64), nullable=False),
        sa.Column("participant_id", sa.String(36), sa.ForeignKey("participants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("score", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("playback_id", "participant_id", name="uq_vote_playback_participant"),
    )
    op.create_index("ix_votes_playback_id", "votes", ["playback_id"])

    op.create_table(
        "room_preferences",
        sa.Column("room_id", sa.String(36), sa.ForeignKey("rooms.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("limit_user_songs_by", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("enable_fair_queue", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("autoplay", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("disable_score", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("score_mode", sa.String(20), nullable=False, server_default="both"),
        sa.Column("enable_reactions", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("hide_qr_code", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("hide_url", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("hide_logo", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("hide_overlay", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("show_splash_clock", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("screensaver_timeout", sa.Integer(), nullable=False, server_default="300"),
        sa.Column("bg_video_choice", sa.String(64), nullable=False, server_default="night_sea.mp4"),
        sa.Column("disable_bg_video", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("disable_bg_music", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("bg_music_volume", sa.Float(), nullable=False, server_default="0.3"),
        sa.Column("splash_delay", sa.Integer(), nullable=False, server_default="3"),
        sa.Column("theme", sa.String(24), nullable=False, server_default="dark"),
        sa.Column("low_score_phrases", sa.Text(), nullable=False, server_default=""),
        sa.Column("mid_score_phrases", sa.Text(), nullable=False, server_default=""),
        sa.Column("high_score_phrases", sa.Text(), nullable=False, server_default=""),
    )

    op.create_table(
        "api_quota_usage",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("day_key", sa.String(10), nullable=False, unique=True),
        sa.Column("units_used", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("search_calls", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("video_calls", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cache_hits", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("playback_errors", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    for tbl in [
        "api_quota_usage",
        "room_preferences",
        "votes",
        "reactions",
        "favorites",
        "play_history",
        "playback_state",
        "queue_items",
        "song_references",
        "playback_devices",
        "participant_sessions",
        "participants",
        "rooms",
    ]:
        op.drop_table(tbl)
