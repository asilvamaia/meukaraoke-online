"""Intelligent musical catalog tables, quota metrics, and PostgreSQL trigram/FTS indexes.

Revision ID: 0002_intelligent_catalog
Revises: 0001_initial_schema
Create Date: 2026-12-22
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0002_intelligent_catalog"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"

    if is_pg:
        op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
        op.execute("CREATE EXTENSION IF NOT EXISTS unaccent")

    op.create_table(
        "artists",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("normalized_name", sa.String(120), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_artists_normalized_name", "artists", ["normalized_name"], unique=True)

    op.create_table(
        "genres",
        sa.Column("id", sa.String(60), primary_key=True),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("normalized_name", sa.String(80), nullable=False),
        sa.Column("display_order", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_index("ix_genres_normalized_name", "genres", ["normalized_name"])

    op.create_table(
        "songs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("normalized_title", sa.String(200), nullable=False),
        sa.Column("artist_id", sa.String(36), sa.ForeignKey("artists.id", ondelete="SET NULL"), nullable=True),
        sa.Column("artist", sa.String(120), nullable=False, server_default=""),
        sa.Column("normalized_artist", sa.String(120), nullable=False, server_default=""),
        sa.Column("genre", sa.String(60), nullable=True),
        sa.Column("release_year", sa.Integer(), nullable=True),
        sa.Column("language", sa.String(16), nullable=False, server_default="pt-BR"),
        sa.Column("search_text", sa.Text(), nullable=False, server_default=""),
        sa.Column("curation_status", sa.String(24), nullable=False, server_default="approved"),
        sa.Column("curation_quality", sa.Integer(), nullable=False, server_default="80"),
        sa.Column("play_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_songs_normalized_title", "songs", ["normalized_title"])
    op.create_index("ix_songs_normalized_artist", "songs", ["normalized_artist"])
    op.create_index("ix_songs_norm_title_artist", "songs", ["normalized_title", "normalized_artist"])
    op.create_index("ix_songs_genre", "songs", ["genre"])
    op.create_index("ix_songs_language", "songs", ["language"])
    op.create_index("ix_songs_curation_status", "songs", ["curation_status"])
    op.create_index("ix_songs_play_count", "songs", ["play_count"])

    op.create_table(
        "song_versions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("song_id", sa.String(36), sa.ForeignKey("songs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("youtube_video_id", sa.String(16), nullable=False, unique=True),
        sa.Column("youtube_channel_id", sa.String(64), nullable=True),
        sa.Column("youtube_channel_title", sa.String(120), nullable=True),
        sa.Column("youtube_title", sa.String(240), nullable=False),
        sa.Column("thumbnail_reference", sa.String(500), nullable=False, server_default=""),
        sa.Column("duration_seconds", sa.Integer(), nullable=True),
        sa.Column("version_type", sa.String(32), nullable=False, server_default="karaoke_instrumental"),
        sa.Column("embeddable", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("availability_status", sa.String(32), nullable=False, server_default="available"),
        sa.Column("region_restrictions", sa.Text(), nullable=True),
        sa.Column("metadata_source", sa.String(32), nullable=False, server_default="curated"),
        sa.Column("last_validated_at", sa.DateTime(), nullable=True),
        sa.Column("metadata_expires_at", sa.DateTime(), nullable=True),
        sa.Column("playback_error_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("play_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_song_versions_song_id", "song_versions", ["song_id"])
    op.create_index("ix_song_versions_youtube_video_id", "song_versions", ["youtube_video_id"], unique=True)
    op.create_index("ix_song_versions_availability_status", "song_versions", ["availability_status"])
    op.create_index("ix_song_versions_status_expires", "song_versions", ["availability_status", "metadata_expires_at"])

    op.create_table(
        "search_aliases",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("song_id", sa.String(36), sa.ForeignKey("songs.id", ondelete="CASCADE"), nullable=True),
        sa.Column("artist_id", sa.String(36), sa.ForeignKey("artists.id", ondelete="CASCADE"), nullable=True),
        sa.Column("alias", sa.String(160), nullable=False),
        sa.Column("normalized_alias", sa.String(160), nullable=False),
    )
    op.create_index("ix_search_aliases_song_id", "search_aliases", ["song_id"])
    op.create_index("ix_search_aliases_artist_id", "search_aliases", ["artist_id"])
    op.create_index("ix_search_aliases_normalized_alias", "search_aliases", ["normalized_alias"])

    op.create_table(
        "catalog_imports",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("source_type", sa.String(24), nullable=False),
        sa.Column("source_ref", sa.String(500), nullable=False),
        sa.Column("status", sa.String(24), nullable=False, server_default="running"),
        sa.Column("total_found", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("imported_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("duplicate_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("unavailable_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("incompatible_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_page_token", sa.String(128), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_catalog_imports_status", "catalog_imports", ["status"])

    op.create_table(
        "validation_jobs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("trigger", sa.String(24), nullable=False, server_default="scheduled"),
        sa.Column("status", sa.String(24), nullable=False, server_default="running"),
        sa.Column("checked_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("unavailable_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_validation_jobs_status", "validation_jobs", ["status"])

    # Extend existing tables safely
    op.add_column("api_quota_usage", sa.Column("local_search_hits", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("api_quota_usage", sa.Column("validation_calls", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("api_quota_usage", sa.Column("import_calls", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("api_quota_usage", sa.Column("api_errors", sa.Integer(), nullable=False, server_default="0"))

    with op.batch_alter_table("queue_items") as batch_op:
        batch_op.add_column(sa.Column("song_version_id", sa.String(36), nullable=True))

    if is_pg:
        op.execute(
            "CREATE INDEX IF NOT EXISTS ix_songs_search_text_trgm "
            "ON songs USING gin (search_text gin_trgm_ops)"
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS ix_songs_norm_title_trgm "
            "ON songs USING gin (normalized_title gin_trgm_ops)"
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS ix_songs_norm_artist_trgm "
            "ON songs USING gin (normalized_artist gin_trgm_ops)"
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS ix_songs_search_fts "
            "ON songs USING gin (to_tsvector('simple', search_text))"
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS ix_search_aliases_trgm "
            "ON search_aliases USING gin (normalized_alias gin_trgm_ops)"
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for idx in [
            "ix_songs_search_text_trgm",
            "ix_songs_norm_title_trgm",
            "ix_songs_norm_artist_trgm",
            "ix_songs_search_fts",
            "ix_search_aliases_trgm",
        ]:
            op.execute(f"DROP INDEX IF EXISTS {idx}")

    with op.batch_alter_table("queue_items") as batch_op:
        batch_op.drop_column("song_version_id")

    op.drop_column("api_quota_usage", "api_errors")
    op.drop_column("api_quota_usage", "import_calls")
    op.drop_column("api_quota_usage", "validation_calls")
    op.drop_column("api_quota_usage", "local_search_hits")

    for tbl in [
        "validation_jobs",
        "catalog_imports",
        "search_aliases",
        "song_versions",
        "songs",
        "genres",
        "artists",
    ]:
        op.drop_table(tbl)
