"""Multi-tenant SQLAlchemy ORM models for Meu Karaoke Online."""

from __future__ import annotations

import datetime
import uuid

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from pikaraoke.db import Base


def utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def new_uuid() -> str:
    return str(uuid.uuid4())


class Room(Base):
    __tablename__ = "rooms"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    code: Mapped[str] = mapped_column(String(12), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    host_participant_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    admin_token_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    tv_pairing_code_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    tv_pairing_code_display: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active", index=True)
    is_locked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    last_activity_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, default=utcnow, index=True
    )
    expires_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, index=True)
    closed_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)

    participants: Mapped[list["Participant"]] = relationship(
        back_populates="room", cascade="all, delete-orphan"
    )
    preferences: Mapped["RoomPreference | None"] = relationship(
        back_populates="room", cascade="all, delete-orphan", uselist=False
    )
    playback_state: Mapped["PlaybackState | None"] = relationship(
        back_populates="room", cascade="all, delete-orphan", uselist=False
    )


class Participant(Base):
    __tablename__ = "participants"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    room_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False, index=True
    )
    nickname: Mapped[str] = mapped_column(String(40), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="guest")
    is_banned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    joined_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    last_seen_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, default=utcnow
    )

    room: Mapped["Room"] = relationship(back_populates="participants")


class ParticipantSession(Base):
    __tablename__ = "participant_sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    participant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("participants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    room_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token_hash: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    csrf_token: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    last_seen_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, default=utcnow
    )
    expires_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, index=True)
    revoked_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)


class PlaybackDevice(Base):
    __tablename__ = "playback_devices"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    room_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False, index=True
    )
    label: Mapped[str] = mapped_column(String(80), nullable=False, default="TV Principal")
    token_hash: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    is_master: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    socket_sid: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_heartbeat_at: Mapped[datetime.datetime] = mapped_column(
        DateTime, nullable=False, default=utcnow
    )
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    revoked_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)


class SongReference(Base):
    __tablename__ = "song_references"

    video_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    artist: Mapped[str | None] = mapped_column(String(120), nullable=True)
    channel_title: Mapped[str | None] = mapped_column(String(120), nullable=True)
    duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    thumbnail_url: Mapped[str] = mapped_column(String(500), nullable=False)
    genre: Mapped[str | None] = mapped_column(String(60), nullable=True, index=True)
    search_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    is_embeddable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    play_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, index=True)
    updated_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class QueueItem(Base):
    __tablename__ = "queue_items"
    __table_args__ = (Index("ix_queue_room_status_pos", "room_id", "status", "position"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    room_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False, index=True
    )
    video_id: Mapped[str] = mapped_column(
        String(16), ForeignKey("song_references.video_id"), nullable=False
    )
    song_version_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("song_versions.id", ondelete="SET NULL"), nullable=True
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    artist: Mapped[str | None] = mapped_column(String(120), nullable=True)
    thumbnail_url: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    singer_participant_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("participants.id", ondelete="SET NULL"), nullable=True
    )
    singer_name: Mapped[str] = mapped_column(String(40), nullable=False)
    duet_partner_name: Mapped[str | None] = mapped_column(String(40), nullable=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class PlaybackState(Base):
    __tablename__ = "playback_state"

    room_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("rooms.id", ondelete="CASCADE"), primary_key=True
    )
    playback_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    current_queue_item_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    video_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    title: Mapped[str | None] = mapped_column(String(200), nullable=True)
    singer_name: Mapped[str | None] = mapped_column(String(40), nullable=True)
    duet_partner_name: Mapped[str | None] = mapped_column(String(40), nullable=True)
    duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    position_seconds: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    is_playing: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_paused: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    volume: Mapped[float] = mapped_column(Float, nullable=False, default=0.85)
    voting_open: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    voting_closes_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    started_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    room: Mapped["Room"] = relationship(back_populates="playback_state")


class PlayHistory(Base):
    __tablename__ = "play_history"
    __table_args__ = (Index("ix_history_room_played", "room_id", "played_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    room_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False, index=True
    )
    playback_id: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    video_id: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    singer_participant_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    singer_name: Mapped[str] = mapped_column(String(40), nullable=False)
    duet_partner_name: Mapped[str | None] = mapped_column(String(40), nullable=True)
    fun_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    audience_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    vote_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    end_reason: Mapped[str] = mapped_column(String(32), nullable=False, default="complete")
    played_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class Favorite(Base):
    __tablename__ = "favorites"
    __table_args__ = (
        UniqueConstraint("participant_id", "video_id", name="uq_favorite_participant_video"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    room_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False, index=True
    )
    participant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("participants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    video_id: Mapped[str] = mapped_column(
        String(16), ForeignKey("song_references.video_id"), nullable=False
    )
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class Reaction(Base):
    __tablename__ = "reactions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    room_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False, index=True
    )
    participant_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("participants.id", ondelete="SET NULL"), nullable=True
    )
    emoji: Mapped[str] = mapped_column(String(16), nullable=False)
    sender_name: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class Vote(Base):
    __tablename__ = "votes"
    __table_args__ = (
        UniqueConstraint("playback_id", "participant_id", name="uq_vote_playback_participant"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    room_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False, index=True
    )
    playback_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    participant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("participants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    score: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class RoomPreference(Base):
    __tablename__ = "room_preferences"

    room_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("rooms.id", ondelete="CASCADE"), primary_key=True
    )
    limit_user_songs_by: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    enable_fair_queue: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    autoplay: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    disable_score: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    score_mode: Mapped[str] = mapped_column(String(20), nullable=False, default="both")
    enable_reactions: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    hide_qr_code: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    hide_url: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    hide_logo: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    hide_overlay: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    show_splash_clock: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    screensaver_timeout: Mapped[int] = mapped_column(Integer, nullable=False, default=300)
    bg_video_choice: Mapped[str] = mapped_column(
        String(64), nullable=False, default="palco_microfone_4k.mp4"
    )
    disable_bg_video: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    disable_bg_music: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    bg_music_volume: Mapped[float] = mapped_column(Float, nullable=False, default=0.3)
    splash_delay: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    theme: Mapped[str] = mapped_column(String(24), nullable=False, default="dark")
    low_score_phrases: Mapped[str] = mapped_column(Text, nullable=False, default="")
    mid_score_phrases: Mapped[str] = mapped_column(Text, nullable=False, default="")
    high_score_phrases: Mapped[str] = mapped_column(Text, nullable=False, default="")

    room: Mapped["Room"] = relationship(back_populates="preferences")


class ApiQuotaUsage(Base):
    __tablename__ = "api_quota_usage"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    day_key: Mapped[str] = mapped_column(String(10), unique=True, nullable=False, index=True)
    units_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    search_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    video_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_hits: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    playback_errors: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    local_search_hits: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    validation_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    import_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    api_errors: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class Artist(Base):
    __tablename__ = "artists"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    normalized_name: Mapped[str] = mapped_column(String(120), unique=True, nullable=False, index=True)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class Genre(Base):
    __tablename__ = "genres"

    id: Mapped[str] = mapped_column(String(60), primary_key=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    normalized_name: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    display_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class Song(Base):
    __tablename__ = "songs"
    __table_args__ = (
        Index("ix_songs_norm_title_artist", "normalized_title", "normalized_artist"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    normalized_title: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    artist_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("artists.id", ondelete="SET NULL"), nullable=True, index=True
    )
    artist: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    normalized_artist: Mapped[str] = mapped_column(String(120), nullable=False, default="", index=True)
    genre: Mapped[str | None] = mapped_column(String(60), nullable=True, index=True)
    release_year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    language: Mapped[str] = mapped_column(String(16), nullable=False, default="pt-BR", index=True)
    search_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    curation_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="approved", index=True
    )
    curation_quality: Mapped[int] = mapped_column(Integer, nullable=False, default=80)
    play_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, index=True)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    versions: Mapped[list["SongVersion"]] = relationship(
        back_populates="song", cascade="all, delete-orphan"
    )
    aliases: Mapped[list["SearchAlias"]] = relationship(
        back_populates="song", cascade="all, delete-orphan"
    )


class SongVersion(Base):
    __tablename__ = "song_versions"
    __table_args__ = (
        Index("ix_song_versions_status_expires", "availability_status", "metadata_expires_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    song_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("songs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    youtube_video_id: Mapped[str] = mapped_column(String(16), unique=True, nullable=False, index=True)
    youtube_channel_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    youtube_channel_title: Mapped[str | None] = mapped_column(String(120), nullable=True)
    youtube_title: Mapped[str] = mapped_column(String(240), nullable=False)
    thumbnail_reference: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    version_type: Mapped[str] = mapped_column(
        String(32), nullable=False, default="karaoke_instrumental", index=True
    )
    embeddable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, index=True)
    availability_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="available", index=True
    )
    region_restrictions: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_source: Mapped[str] = mapped_column(String(32), nullable=False, default="curated")
    last_validated_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime, nullable=True, index=True
    )
    metadata_expires_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime, nullable=True, index=True
    )
    playback_error_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    play_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, index=True)
    success_play_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_preferred: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)
    quality_score: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    quality_label: Mapped[str] = mapped_column(
        String(40), nullable=False, default="Qualidade ainda não determinada"
    )
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    song: Mapped["Song"] = relationship(back_populates="versions")


class SearchAlias(Base):
    __tablename__ = "search_aliases"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    song_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("songs.id", ondelete="CASCADE"), nullable=True, index=True
    )
    artist_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("artists.id", ondelete="CASCADE"), nullable=True, index=True
    )
    alias: Mapped[str] = mapped_column(String(160), nullable=False)
    normalized_alias: Mapped[str] = mapped_column(String(160), nullable=False, index=True)

    song: Mapped["Song | None"] = relationship(back_populates="aliases")


class CatalogImport(Base):
    __tablename__ = "catalog_imports"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    source_type: Mapped[str] = mapped_column(String(24), nullable=False)
    source_ref: Mapped[str] = mapped_column(String(500), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="running", index=True)
    total_found: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    imported_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    duplicate_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    unavailable_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    incompatible_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_page_token: Mapped[str | None] = mapped_column(String(128), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    completed_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)


class ValidationJob(Base):
    __tablename__ = "validation_jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    trigger: Mapped[str] = mapped_column(String(24), nullable=False, default="scheduled")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="running", index=True)
    checked_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    unavailable_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    started_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    completed_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)


# ============================================================
# Post-Test Evolution Models (Etapas 1..7)
# ============================================================


class SearchLog(Base):
    """Privacy-safe aggregated search telemetry (never stores IP, cookies, or session tokens)."""

    __tablename__ = "search_logs"
    __table_args__ = (
        Index("ix_search_logs_created_norm", "created_at", "normalized_query"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    normalized_query: Mapped[str] = mapped_column(String(160), nullable=False, index=True)
    room_hash: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    local_results_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="catalog_local")
    external_called: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    served_locally: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    added_to_queue: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    response_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    had_error: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow, index=True)


class UnmetDemand(Base):
    """Grouped 'Músicas não encontradas' requests prioritized across distinct parties."""

    __tablename__ = "unmet_demands"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    normalized_query: Mapped[str] = mapped_column(String(160), unique=True, nullable=False, index=True)
    display_query: Mapped[str] = mapped_column(String(160), nullable=False)
    artist_hint: Mapped[str | None] = mapped_column(String(120), nullable=True)
    request_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    distinct_rooms_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    seen_room_hashes: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    priority_score: Mapped[float] = mapped_column(Float, nullable=False, default=1.0, index=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="open", index=True)
    resolved_song_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("songs.id", ondelete="SET NULL"), nullable=True
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    first_requested_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    last_requested_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow, index=True)


class VersionRating(Base):
    """Participant feedback on karaoke VIDEO quality (strictly separate from singer voting)."""

    __tablename__ = "version_ratings"
    __table_args__ = (
        UniqueConstraint("playback_id", "participant_id", name="uq_version_rating_playback_participant"),
        Index("ix_version_ratings_video_created", "video_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    room_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False, index=True
    )
    playback_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    video_id: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    participant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("participants.id", ondelete="CASCADE"), nullable=False
    )
    category: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    is_positive: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    comment: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    resolved_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class AdminAlert(Base):
    """Deduplicated operational alert center for /plataforma."""

    __tablename__ = "admin_alerts"
    __table_args__ = (
        Index("ix_admin_alerts_active_key", "alert_key", "resolved_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    alert_key: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    category: Mapped[str] = mapped_column(String(32), nullable=False, default="system")
    severity: Mapped[str] = mapped_column(String(16), nullable=False, default="warning")
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    occurrences: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    first_seen_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    last_seen_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    resolved_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)


class UserFeedback(Base):
    """Optional non-intrusive feedback/bug reports submitted by participants or hosts."""

    __tablename__ = "user_feedback"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    category: Mapped[str] = mapped_column(String(32), nullable=False, default="other", index=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    contact: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    device_hint: Mapped[str] = mapped_column(String(64), nullable=False, default="Desconhecido")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="new", index=True)
    admin_notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow, index=True)
    updated_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class RoomRetrospective(Base):
    """Read-only post-party summary & shareable card data with configurable expiry (default 48h)."""

    __tablename__ = "room_retrospectives"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    room_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("rooms.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    share_token: Mapped[str] = mapped_column(String(48), unique=True, nullable=False, index=True)
    summary_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    hide_participants: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    expires_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, index=True)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class NormalizationRule(Base):
    """Per-source normalization rules persisted for playlists/channels (e.g., Anitta playlist)."""

    __tablename__ = "normalization_rules"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    source_ref: Mapped[str] = mapped_column(String(500), unique=True, nullable=False, index=True)
    default_artist: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    default_genre: Mapped[str] = mapped_column(String(60), nullable=False, default="")
    default_language: Mapped[str] = mapped_column(String(16), nullable=False, default="pt-BR")
    default_version_type: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    strip_prefixes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    strip_suffixes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    replacements_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    updated_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class DeviceMetric(Base):
    """Aggregated coarse OS/browser counts (privacy-safe, zero fingerprinting)."""

    __tablename__ = "device_metrics"
    __table_args__ = (
        UniqueConstraint("day_key", "platform", "browser", name="uq_device_metric_day_plat_br"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    day_key: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    platform: Mapped[str] = mapped_column(String(32), nullable=False, default="Desconhecido")
    browser: Mapped[str] = mapped_column(String(32), nullable=False, default="Desconhecido")
    count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
