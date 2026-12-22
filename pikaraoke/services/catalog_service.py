"""Intelligent centralized musical catalog with fuzzy PostgreSQL/SQLite search and curation."""

from __future__ import annotations

import csv
import datetime
import io
import json
import re
import time
import unicodedata
from difflib import SequenceMatcher
from typing import Any

from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import Session, selectinload

from pikaraoke.config import Config
from pikaraoke.models import (
    ApiQuotaUsage,
    Artist,
    CatalogImport,
    Genre,
    SearchAlias,
    Song,
    SongReference,
    SongVersion,
    utcnow,
)
from pikaraoke.security import extract_youtube_video_id, sanitize_text

NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]+")
MULTISPACE_RE = re.compile(r"\s+")
KARAOKE_NOISE_RE = re.compile(
    r"\s*[\[(]?\s*(karaok[eê]|playback|instrumental|com\s+letra|lyrics?|official\s+video|hd|4k|hq|vers[aã]o\s+karaok[eê]|sing\s+along)\s*[\])]?",
    re.IGNORECASE,
)

VERSION_TYPE_LABELS: dict[str, str] = {
    "karaoke_instrumental": "Karaokê Instrumental",
    "playback_lyrics": "Playback com Letra",
    "alt_key": "Tom Alternativo",
    "acoustic": "Acústico",
    "duet": "Versão Dueto",
    "other": "Outra Versão",
}

GENRE_DEFINITIONS: list[dict[str, Any]] = [
    {"id": "sertanejo", "name": "Sertanejo", "order": 1},
    {"id": "mpb", "name": "MPB", "order": 2},
    {"id": "pagode", "name": "Pagode", "order": 3},
    {"id": "samba", "name": "Samba", "order": 4},
    {"id": "rock-nacional", "name": "Rock Nacional", "order": 5},
    {"id": "rock-internacional", "name": "Rock Internacional", "order": 6},
    {"id": "pop-nacional", "name": "Pop Nacional", "order": 7},
    {"id": "pop-internacional", "name": "Pop Internacional", "order": 8},
    {"id": "axe", "name": "Axé", "order": 9},
    {"id": "forro", "name": "Forró", "order": 10},
    {"id": "infantil", "name": "Música Infantil", "order": 11},
    {"id": "anos-70", "name": "Anos 70", "order": 12},
    {"id": "anos-80", "name": "Anos 80", "order": 13},
    {"id": "anos-90", "name": "Anos 90", "order": 14},
    {"id": "anos-2000", "name": "Anos 2000", "order": 15},
]

# Curated initial seed of classic karaoke compositions (metadata only, YouTube IFrame playback)
CURATED_INITIAL_SEED: list[dict[str, Any]] = [
    {
        "title": "Evidências",
        "artist": "Chitãozinho & Xororó",
        "genre": "sertanejo",
        "release_year": 1990,
        "language": "pt-BR",
        "aliases": ["Chitaozinho", "Xororo", "Evidensias"],
        "versions": [
            {
                "youtube_video_id": "2c8d3v4p5qE",
                "youtube_title": "Evidências - Chitãozinho & Xororó (Karaokê Instrumental)",
                "version_type": "karaoke_instrumental",
                "duration_seconds": 285,
            },
        ],
    },
    {
        "title": "Boate Azul",
        "artist": "Bruno & Marrone",
        "genre": "sertanejo",
        "release_year": 2001,
        "language": "pt-BR",
        "aliases": ["Boate Asul", "Bruno e Marrone"],
        "versions": [
            {
                "youtube_video_id": "kJQP7kiw5Fk",
                "youtube_title": "Boate Azul - Bruno & Marrone (Karaokê com Letra)",
                "version_type": "playback_lyrics",
                "duration_seconds": 212,
            },
        ],
    },
    {
        "title": "Tempo Perdido",
        "artist": "Legião Urbana",
        "genre": "rock-nacional",
        "release_year": 1986,
        "language": "pt-BR",
        "aliases": ["Legiao Urbana", "Renato Russo"],
        "versions": [
            {
                "youtube_video_id": "zpzoG562bA0",
                "youtube_title": "Tempo Perdido - Legião Urbana (Karaokê)",
                "version_type": "karaoke_instrumental",
                "duration_seconds": 302,
            },
        ],
    },
    {
        "title": "Pais e Filhos",
        "artist": "Legião Urbana",
        "genre": "rock-nacional",
        "release_year": 1989,
        "language": "pt-BR",
        "aliases": ["Legiao Urbana"],
        "versions": [
            {
                "youtube_video_id": "fJ9rUzIMcZQ",
                "youtube_title": "Pais e Filhos - Legião Urbana (Karaokê Acústico)",
                "version_type": "acoustic",
                "duration_seconds": 308,
            },
        ],
    },
    {
        "title": "Cheia de Manias",
        "artist": "Raça Negra",
        "genre": "pagode",
        "release_year": 1992,
        "language": "pt-BR",
        "aliases": ["Raca Negra", "Dididie"],
        "versions": [
            {
                "youtube_video_id": "3JZ_D3ELwOQ",
                "youtube_title": "Cheia de Manias - Raça Negra (Karaokê)",
                "version_type": "karaoke_instrumental",
                "duration_seconds": 215,
            },
        ],
    },
    {
        "title": "Garota de Ipanema",
        "artist": "Tom Jobim & Vinícius de Moraes",
        "genre": "mpb",
        "release_year": 1962,
        "language": "pt-BR",
        "aliases": ["Tom Jobim", "Vinicius de Moraes", "Bossa Nova"],
        "versions": [
            {
                "youtube_video_id": "c5QfXjsoNe4",
                "youtube_title": "Garota de Ipanema - Tom Jobim (Karaokê)",
                "version_type": "karaoke_instrumental",
                "duration_seconds": 195,
            },
        ],
    },
    {
        "title": "Anna Júlia",
        "artist": "Los Hermanos",
        "genre": "rock-nacional",
        "release_year": 1999,
        "language": "pt-BR",
        "aliases": ["Ana Julia", "Los Hermanos"],
        "versions": [
            {
                "youtube_video_id": "umjyxv5kX6c",
                "youtube_title": "Anna Júlia - Los Hermanos (Karaokê)",
                "version_type": "karaoke_instrumental",
                "duration_seconds": 212,
            },
        ],
    },
    {
        "title": "Never Gonna Give You Up",
        "artist": "Rick Astley",
        "genre": "anos-80",
        "release_year": 1987,
        "language": "en",
        "aliases": ["Rickroll"],
        "versions": [
            {
                "youtube_video_id": "dQw4w9WgXcQ",
                "youtube_title": "Never Gonna Give You Up - Rick Astley",
                "version_type": "playback_lyrics",
                "duration_seconds": 213,
            },
        ],
    },
    {
        "title": "Bohemian Rhapsody",
        "artist": "Queen",
        "genre": "rock-internacional",
        "release_year": 1975,
        "language": "en",
        "aliases": ["Freddie Mercury"],
        "versions": [
            {
                "youtube_video_id": "9bZkp7q19f0",
                "youtube_title": "Bohemian Rhapsody - Queen (Karaoke)",
                "version_type": "karaoke_instrumental",
                "duration_seconds": 355,
            },
        ],
    },
    {
        "title": "Evidência do Amor (Xote da Alegria)",
        "artist": "Falamansa",
        "genre": "forro",
        "release_year": 2000,
        "language": "pt-BR",
        "aliases": ["Xote da Alegria", "Falamansa"],
        "versions": [
            {
                "youtube_video_id": "L_jWHffIx5E",
                "youtube_title": "Xote da Alegria - Falamansa (Karaokê)",
                "version_type": "karaoke_instrumental",
                "duration_seconds": 234,
            },
        ],
    },
]


def normalize_search_text(raw: str | None) -> str:
    """Normalize text for accent/case/punctuation-insensitive search."""
    if not raw:
        return ""
    s = unicodedata.normalize("NFKD", str(raw))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower().replace("&", " e ")
    s = NON_ALNUM_RE.sub(" ", s)
    return MULTISPACE_RE.sub(" ", s).strip()


def detect_version_type(youtube_title: str | None) -> str:
    low = normalize_search_text(youtube_title)
    if "dueto" in low or "duet" in low:
        return "duet"
    if "acustico" in low or "acoustic" in low or "violao" in low:
        return "acoustic"
    if "tom " in low or "semitom" in low or "masculino" in low or "feminino" in low or "key" in low:
        return "alt_key"
    if "playback" in low or "com letra" in low or "lyrics" in low:
        return "playback_lyrics"
    if "karaoke" in low or "instrumental" in low or "sing along" in low:
        return "karaoke_instrumental"
    return "other"


def parse_song_and_artist(raw_title: str, fallback_artist: str | None = None) -> tuple[str, str]:
    """Extract clean song title and artist from a YouTube title."""
    cleaned = KARAOKE_NOISE_RE.sub("", sanitize_text(raw_title, 200)).strip(" -|•–—")
    cleaned = MULTISPACE_RE.sub(" ", cleaned).strip()
    if " - " in cleaned:
        left, right = cleaned.split(" - ", 1)
        left, right = left.strip(), right.strip()
        if left and right:
            return right[:200], left[:120]
    return (cleaned or sanitize_text(raw_title, 200) or "Música"), sanitize_text(fallback_artist, 120)


def format_duration(seconds: int | None) -> str:
    if not seconds or seconds <= 0:
        return ""
    mins, secs = divmod(int(seconds), 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


def _build_search_text(title: str, artist: str, genre: str | None, aliases: list[str] | None = None) -> str:
    parts = [title, artist, genre or ""]
    if aliases:
        parts.extend(aliases)
    return normalize_search_text(" ".join(p for p in parts if p))


def _sync_song_reference(db: Session, song: Song, version: SongVersion) -> SongReference:
    """Keep legacy song_references table in sync for queue/favorites FK compatibility."""
    ref = db.get(SongReference, version.youtube_video_id)
    display_title = f"{song.title} - {song.artist}" if song.artist else song.title
    if ref is None:
        ref = SongReference(
            video_id=version.youtube_video_id,
            title=display_title[:200],
            artist=song.artist or None,
            channel_title=version.youtube_channel_title,
            duration_seconds=version.duration_seconds,
            thumbnail_url=version.thumbnail_reference
            or f"https://i.ytimg.com/vi/{version.youtube_video_id}/hqdefault.jpg",
            genre=song.genre,
            search_text=song.search_text,
            is_embeddable=version.embeddable and version.availability_status == "available",
            play_count=version.play_count,
            updated_at=utcnow(),
        )
        db.add(ref)
    else:
        ref.title = display_title[:200]
        ref.artist = song.artist or ref.artist
        ref.channel_title = version.youtube_channel_title or ref.channel_title
        if version.duration_seconds is not None:
            ref.duration_seconds = version.duration_seconds
        if version.thumbnail_reference:
            ref.thumbnail_url = version.thumbnail_reference
        if song.genre:
            ref.genre = song.genre
        ref.search_text = song.search_text
        ref.is_embeddable = version.embeddable and version.availability_status == "available"
        ref.updated_at = utcnow()
    return ref


def upsert_catalog_entry(
    db: Session,
    youtube_video_id: str,
    youtube_title: str,
    title: str | None = None,
    artist: str | None = None,
    genre: str | None = None,
    language: str = "pt-BR",
    release_year: int | None = None,
    duration_seconds: int | None = None,
    thumbnail_reference: str | None = None,
    youtube_channel_id: str | None = None,
    youtube_channel_title: str | None = None,
    version_type: str | None = None,
    embeddable: bool = True,
    availability_status: str = "available",
    region_restrictions: str | None = None,
    metadata_source: str = "curated",
    curation_status: str = "approved",
    curation_quality: int = 80,
    aliases: list[str] | None = None,
    max_age_days: int = 30,
    validated_now: bool = False,
) -> tuple[Song, SongVersion, bool]:
    """Create or update a Song + SongVersion pair, deduplicating by video_id and (title, artist).

    Returns (song, version, created_new_version).
    """
    now = utcnow()
    parsed_title, parsed_artist = parse_song_and_artist(youtube_title, youtube_channel_title)
    final_title = sanitize_text(title, 200) if title else parsed_title
    final_artist = sanitize_text(artist, 120) if artist is not None else parsed_artist
    norm_title = normalize_search_text(final_title)
    norm_artist = normalize_search_text(final_artist)
    v_type = version_type or detect_version_type(youtube_title)
    thumb = thumbnail_reference or f"https://i.ytimg.com/vi/{youtube_video_id}/hqdefault.jpg"
    expires_at = now + datetime.timedelta(days=max_age_days)

    # 1. Check if this YouTube video ID already exists
    existing_ver = db.execute(
        select(SongVersion).where(SongVersion.youtube_video_id == youtube_video_id)
    ).scalar_one_or_none()
    if existing_ver is not None:
        song = db.get(Song, existing_ver.song_id)
        existing_ver.youtube_title = sanitize_text(youtube_title, 240) or existing_ver.youtube_title
        if youtube_channel_id:
            existing_ver.youtube_channel_id = youtube_channel_id[:64]
        if youtube_channel_title:
            existing_ver.youtube_channel_title = sanitize_text(youtube_channel_title, 120)
        if duration_seconds is not None:
            existing_ver.duration_seconds = duration_seconds
        if thumb:
            existing_ver.thumbnail_reference = thumb
        existing_ver.embeddable = embeddable
        existing_ver.availability_status = availability_status
        if region_restrictions is not None:
            existing_ver.region_restrictions = region_restrictions
        existing_ver.metadata_source = metadata_source
        if validated_now:
            existing_ver.last_validated_at = now
        existing_ver.metadata_expires_at = expires_at
        existing_ver.updated_at = now
        if song is not None:
            _sync_song_reference(db, song, existing_ver)
        db.flush()
        return song, existing_ver, False  # type: ignore[return-value]

    # 2. Ensure Artist row
    artist_row = None
    if norm_artist:
        artist_row = db.execute(
            select(Artist).where(Artist.normalized_name == norm_artist)
        ).scalar_one_or_none()
        if artist_row is None:
            artist_row = Artist(name=final_artist, normalized_name=norm_artist, created_at=now)
            db.add(artist_row)
            db.flush()

    # 3. Find or create Song composition
    song = db.execute(
        select(Song).where(
            Song.normalized_title == norm_title,
            Song.normalized_artist == norm_artist,
        )
    ).scalar_one_or_none()
    if song is None:
        song = Song(
            title=final_title,
            normalized_title=norm_title,
            artist_id=artist_row.id if artist_row else None,
            artist=final_artist,
            normalized_artist=norm_artist,
            genre=genre,
            release_year=release_year,
            language=language or "pt-BR",
            search_text=_build_search_text(final_title, final_artist, genre, aliases),
            curation_status=curation_status,
            curation_quality=curation_quality,
            created_at=now,
            updated_at=now,
        )
        db.add(song)
        db.flush()
    else:
        if genre and not song.genre:
            song.genre = genre
        if release_year and not song.release_year:
            song.release_year = release_year
        song.updated_at = now

    if aliases:
        existing_aliases = {
            a.normalized_alias
            for a in db.execute(select(SearchAlias).where(SearchAlias.song_id == song.id)).scalars().all()
        }
        for al in aliases:
            norm_al = normalize_search_text(al)
            if norm_al and norm_al not in existing_aliases:
                db.add(
                    SearchAlias(
                        song_id=song.id,
                        artist_id=artist_row.id if artist_row else None,
                        alias=sanitize_text(al, 160),
                        normalized_alias=norm_al,
                    )
                )
                existing_aliases.add(norm_al)
        song.search_text = _build_search_text(song.title, song.artist, song.genre, list(existing_aliases))

    version = SongVersion(
        song_id=song.id,
        youtube_video_id=youtube_video_id,
        youtube_channel_id=youtube_channel_id[:64] if youtube_channel_id else None,
        youtube_channel_title=sanitize_text(youtube_channel_title, 120) or None,
        youtube_title=sanitize_text(youtube_title, 240) or final_title,
        thumbnail_reference=thumb,
        duration_seconds=duration_seconds,
        version_type=v_type,
        embeddable=embeddable,
        availability_status=availability_status,
        region_restrictions=region_restrictions,
        metadata_source=metadata_source,
        last_validated_at=now if validated_now else None,
        metadata_expires_at=expires_at,
        created_at=now,
        updated_at=now,
    )
    db.add(version)
    db.flush()
    _sync_song_reference(db, song, version)
    db.flush()
    return song, version, True


def seed_initial_catalog(db: Session) -> int:
    """Seed genres and initial curated karaoke songs idempotently."""
    for g in GENRE_DEFINITIONS:
        if db.get(Genre, g["id"]) is None:
            db.add(
                Genre(
                    id=g["id"],
                    name=g["name"],
                    normalized_name=normalize_search_text(g["name"]),
                    display_order=g["order"],
                )
            )
    added = 0
    for item in CURATED_INITIAL_SEED:
        for v in item["versions"]:
            _, _, created = upsert_catalog_entry(
                db,
                youtube_video_id=v["youtube_video_id"],
                youtube_title=v["youtube_title"],
                title=item["title"],
                artist=item["artist"],
                genre=item.get("genre"),
                release_year=item.get("release_year"),
                language=item.get("language", "pt-BR"),
                duration_seconds=v.get("duration_seconds"),
                version_type=v.get("version_type", "karaoke_instrumental"),
                metadata_source="curated",
                curation_status="approved",
                curation_quality=95,
                aliases=item.get("aliases"),
                validated_now=True,
            )
            if created:
                added += 1
    db.flush()
    return added


def serialize_version(v: SongVersion) -> dict[str, Any]:
    now = utcnow()
    is_expired = bool(v.metadata_expires_at and v.metadata_expires_at <= now)
    return {
        "id": v.id,
        "video_id": v.youtube_video_id,
        "youtube_title": v.youtube_title,
        "channel_title": v.youtube_channel_title or "",
        "thumbnail_url": v.thumbnail_reference
        or f"https://i.ytimg.com/vi/{v.youtube_video_id}/hqdefault.jpg",
        "duration_seconds": v.duration_seconds,
        "duration_formatted": format_duration(v.duration_seconds),
        "version_type": v.version_type,
        "version_label": VERSION_TYPE_LABELS.get(v.version_type, "Karaokê"),
        "embeddable": v.embeddable,
        "availability_status": "expired" if is_expired else v.availability_status,
        "is_expired": is_expired,
        "play_count": v.play_count,
    }


def serialize_catalog_song(song: Song, versions: list[SongVersion]) -> dict[str, Any]:
    now = utcnow()
    valid_versions = [
        v
        for v in versions
        if v.embeddable
        and v.availability_status == "available"
        and (v.metadata_expires_at is None or v.metadata_expires_at > now)
    ]
    valid_versions.sort(
        key=lambda v: (
            0 if v.version_type == "karaoke_instrumental" else 1,
            -v.play_count,
        )
    )
    primary = valid_versions[0] if valid_versions else (versions[0] if versions else None)
    return {
        "song_id": song.id,
        "title": song.title,
        "artist": song.artist,
        "display_title": f"{song.title} - {song.artist}" if song.artist else song.title,
        "genre": song.genre or "",
        "language": song.language,
        "release_year": song.release_year,
        "curation_quality": song.curation_quality,
        "play_count": song.play_count,
        "video_id": primary.youtube_video_id if primary else "",
        "thumbnail_url": (
            primary.thumbnail_reference
            if primary and primary.thumbnail_reference
            else (f"https://i.ytimg.com/vi/{primary.youtube_video_id}/hqdefault.jpg" if primary else "")
        ),
        "duration_seconds": primary.duration_seconds if primary else None,
        "duration_formatted": format_duration(primary.duration_seconds) if primary else "",
        "channel_title": (primary.youtube_channel_title or song.artist) if primary else song.artist,
        "version_type": primary.version_type if primary else "karaoke_instrumental",
        "version_label": VERSION_TYPE_LABELS.get(primary.version_type, "Karaokê") if primary else "Karaokê",
        "versions": [serialize_version(v) for v in valid_versions],
        "versions_count": len(valid_versions),
    }


def _trigrams(s: str) -> set[str]:
    padded = f"  {s} "
    return {padded[i : i + 3] for i in range(len(padded) - 2)} if len(padded) >= 3 else {s}


def _fuzzy_score(query_norm: str, query_tokens: list[str], song: Song) -> float:
    """Compute relevance score for SQLite fallback (supports typos, inverted order, aliases)."""
    score = 0.0
    if song.normalized_title == query_norm or song.normalized_artist == query_norm:
        score += 100.0
    elif song.normalized_title.startswith(query_norm) or song.normalized_artist.startswith(query_norm):
        score += 70.0
    elif query_norm in song.search_text:
        score += 55.0

    # Token-level fuzzy matching (handles inverted artist/title AND typos like "Evidensias" / "Boate asul")
    hay_tokens = song.search_text.split()
    matched_tokens = 0
    for qt in query_tokens:
        if qt in song.search_text:
            matched_tokens += 1
            score += 18.0
            continue
        best = 0.0
        for ht in hay_tokens:
            if abs(len(ht) - len(qt)) <= 3:
                ratio = SequenceMatcher(None, qt, ht).ratio()
                if ratio > best:
                    best = ratio
        if best >= 0.72:
            matched_tokens += 1
            score += best * 16.0

    if query_tokens and matched_tokens == 0:
        # Whole-string trigram fallback
        q_tri = _trigrams(query_norm)
        t_tri = _trigrams(song.search_text)
        inter = len(q_tri & t_tri)
        union = len(q_tri | t_tri) or 1
        sim = inter / union
        if sim < 0.22:
            return 0.0
        score += sim * 35.0
    elif query_tokens and matched_tokens < len(query_tokens):
        score *= 0.65

    score += (song.curation_quality or 0) * 0.08 + min(song.play_count, 500) * 0.02
    return score


def search_catalog(
    db: Session,
    query: str = "",
    genre: str | None = None,
    language: str | None = None,
    version_type: str | None = None,
    page: int = 1,
    per_page: int = 12,
    record_metrics: bool = True,
) -> dict[str, Any]:
    """Local-first intelligent search over the centralized PostgreSQL/SQLite catalog."""
    t0 = time.perf_counter()
    now = utcnow()
    query_norm = normalize_search_text(query)
    is_pg = db.bind is not None and db.bind.dialect.name == "postgresql"
    offset = max(0, (page - 1) * per_page)

    valid_version_exists = select(SongVersion.id).where(
        SongVersion.song_id == Song.id,
        SongVersion.embeddable.is_(True),
        SongVersion.availability_status == "available",
        or_(SongVersion.metadata_expires_at.is_(None), SongVersion.metadata_expires_at > now),
    )
    if version_type:
        valid_version_exists = valid_version_exists.where(SongVersion.version_type == version_type)

    base_filters = [
        Song.curation_status == "approved",
        valid_version_exists.exists(),
    ]
    if genre:
        base_filters.append(Song.genre == genre)
    if language:
        base_filters.append(Song.language == language)

    songs_list: list[Song] = []
    total_found = 0

    if not query_norm:
        stmt = (
            select(Song)
            .options(selectinload(Song.versions))
            .where(*base_filters)
            .order_by(Song.play_count.desc(), Song.curation_quality.desc(), Song.title.asc())
            .offset(offset)
            .limit(per_page)
        )
        songs_list = list(db.execute(stmt).scalars().all())
        total_found = len(songs_list)
    elif is_pg:
        # Native PostgreSQL GIN pg_trgm + Full Text Search (index-accelerated!)
        sql_where = ["s.curation_status = 'approved'"]
        params: dict[str, Any] = {
            "q": query_norm,
            "q_like": f"%{query_norm}%",
            "q_prefix": f"{query_norm}%",
            "now": now,
            "lim": per_page,
            "off": offset,
        }
        if genre:
            sql_where.append("s.genre = :genre")
            params["genre"] = genre
        if language:
            sql_where.append("s.language = :lang")
            params["lang"] = language

        ver_extra = ""
        if version_type:
            ver_extra = " AND sv.version_type = :vtype"
            params["vtype"] = version_type

        sql_where.append(
            f"EXISTS (SELECT 1 FROM song_versions sv WHERE sv.song_id = s.id "
            f"AND sv.embeddable = true AND sv.availability_status = 'available' "
            f"AND (sv.metadata_expires_at IS NULL OR sv.metadata_expires_at > :now){ver_extra})"
        )
        sql_where.append(
            "("
            "s.search_text % :q "
            "OR s.normalized_title % :q "
            "OR s.normalized_artist % :q "
            "OR to_tsvector('simple', s.search_text) @@ plainto_tsquery('simple', :q) "
            "OR s.search_text ILIKE :q_like "
            "OR EXISTS (SELECT 1 FROM search_aliases sa WHERE sa.song_id = s.id AND (sa.normalized_alias % :q OR sa.normalized_alias ILIKE :q_like))"
            ")"
        )
        where_clause = " AND ".join(sql_where)
        sql = text(
            f"""
            SELECT s.id
            FROM songs s
            WHERE {where_clause}
            ORDER BY
              (CASE WHEN s.normalized_title = :q THEN 100
                    WHEN s.normalized_artist = :q THEN 90
                    WHEN s.normalized_title LIKE :q_prefix THEN 60
                    WHEN s.normalized_artist LIKE :q_prefix THEN 50
                    ELSE 0 END)
              + (similarity(s.normalized_title, :q) * 45)
              + (similarity(s.normalized_artist, :q) * 35)
              + (similarity(s.search_text, :q) * 25)
              + (ts_rank(to_tsvector('simple', s.search_text), plainto_tsquery('simple', :q)) * 20)
              + (s.curation_quality * 0.08)
              + LEAST(s.play_count, 500) * 0.02 DESC
            LIMIT :lim OFFSET :off
            """
        )
        ordered_ids = [row[0] for row in db.execute(sql, params).all()]
        if ordered_ids:
            fetched = (
                db.execute(
                    select(Song).options(selectinload(Song.versions)).where(Song.id.in_(ordered_ids))
                )
                .scalars()
                .all()
            )
            by_id = {s.id: s for s in fetched}
            songs_list = [by_id[sid] for sid in ordered_ids if sid in by_id]
        total_found = len(songs_list)
    else:
        # SQLite path: fast token prefilter + typo-tolerant fuzzy scoring
        tokens = [t for t in query_norm.split() if len(t) >= 2]
        # Candidate prefilter: prefix of first 3 chars of any token or full table if small
        prefilter_clauses = [Song.search_text.like(f"%{t[:3]}%") for t in tokens[:4]] if tokens else []
        stmt = select(Song).options(selectinload(Song.versions)).where(*base_filters)
        if prefilter_clauses:
            stmt = stmt.where(or_(*prefilter_clauses))
        candidates = list(db.execute(stmt.limit(400)).scalars().all())

        scored: list[tuple[float, Song]] = []
        for s in candidates:
            sc = _fuzzy_score(query_norm, tokens, s)
            if sc > 0:
                scored.append((sc, s))
        scored.sort(key=lambda pair: -pair[0])
        total_found = len(scored)
        songs_list = [pair[1] for pair in scored[offset : offset + per_page]]

    results = []
    for song in songs_list:
        vers = song.versions
        if version_type:
            vers = [v for v in vers if v.version_type == version_type]
        serialized = serialize_catalog_song(song, vers)
        if serialized["versions"]:
            results.append(serialized)

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
    if record_metrics and query_norm:
        from pikaraoke.services.youtube_service import record_quota_usage

        record_quota_usage(db, local_search_hits=1)

    return {
        "results": results,
        "total": total_found,
        "page": page,
        "per_page": per_page,
        "elapsed_ms": elapsed_ms,
        "source": "catalog",
    }


def get_alternative_versions(
    db: Session, song_id: str, exclude_video_id: str | None = None
) -> list[dict[str, Any]]:
    now = utcnow()
    stmt = select(SongVersion).where(
        SongVersion.song_id == song_id,
        SongVersion.embeddable.is_(True),
        SongVersion.availability_status == "available",
        or_(SongVersion.metadata_expires_at.is_(None), SongVersion.metadata_expires_at > now),
    )
    if exclude_video_id:
        stmt = stmt.where(SongVersion.youtube_video_id != exclude_video_id)
    rows = db.execute(stmt.order_by(SongVersion.play_count.desc())).scalars().all()
    return [serialize_version(v) for v in rows]


def merge_songs(db: Session, source_song_id: str, target_song_id: str) -> bool:
    if source_song_id == target_song_id:
        return False
    source = db.get(Song, source_song_id)
    target = db.get(Song, target_song_id)
    if source is None or target is None:
        return False
    db.query(SongVersion).filter(SongVersion.song_id == source.id).update({"song_id": target.id})
    db.query(SearchAlias).filter(SearchAlias.song_id == source.id).update({"song_id": target.id})
    target.play_count += source.play_count
    target.updated_at = utcnow()
    db.delete(source)
    db.flush()
    return True


def import_csv_or_json(
    db: Session,
    raw_content: str,
    fmt: str,
    cfg: Config,
) -> CatalogImport:
    """Import curated song references from CSV or JSON with deduplication and audit tracking."""
    imp = CatalogImport(
        source_type=fmt,
        source_ref=f"{fmt}_upload",
        status="running",
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db.add(imp)
    db.flush()

    records: list[dict[str, Any]] = []
    try:
        if fmt == "json":
            parsed = json.loads(raw_content)
            records = parsed if isinstance(parsed, list) else parsed.get("songs", [])
        else:
            reader = csv.DictReader(io.StringIO(raw_content))
            records = list(reader)
    except Exception as exc:
        imp.status = "failed"
        imp.error_count = 1
        imp.notes = f"Erro ao ler {fmt.upper()}: {exc}"
        imp.completed_at = utcnow()
        db.flush()
        return imp

    imp.total_found = len(records)
    for row in records:
        try:
            raw_vid = row.get("youtube_video_id") or row.get("video_id") or row.get("url") or ""
            vid = extract_youtube_video_id(str(raw_vid))
            if not vid:
                imp.incompatible_count += 1
                continue
            title = row.get("title") or row.get("youtube_title") or f"Vídeo {vid}"
            artist = row.get("artist") or ""
            genre = row.get("genre") or None
            language = row.get("language") or "pt-BR"
            dur = row.get("duration_seconds")
            dur_int = int(dur) if dur and str(dur).isdigit() else None
            aliases_raw = row.get("aliases")
            aliases = (
                [a.strip() for a in str(aliases_raw).split("|") if a.strip()]
                if isinstance(aliases_raw, str)
                else (aliases_raw if isinstance(aliases_raw, list) else None)
            )
            _, _, created = upsert_catalog_entry(
                db,
                youtube_video_id=vid,
                youtube_title=row.get("youtube_title") or f"{title} - {artist}".strip(" -"),
                title=title,
                artist=artist,
                genre=genre,
                language=language,
                duration_seconds=dur_int,
                version_type=row.get("version_type") or None,
                metadata_source=f"{fmt}_import",
                curation_status="approved",
                aliases=aliases,
                max_age_days=cfg.catalog_metadata_max_age_days,
            )
            if created:
                imp.imported_count += 1
            else:
                imp.duplicate_count += 1
        except Exception:
            imp.error_count += 1

    imp.status = "completed"
    imp.updated_at = utcnow()
    imp.completed_at = utcnow()
    db.flush()
    return imp


def export_catalog_json(db: Session) -> list[dict[str, Any]]:
    rows = (
        db.execute(
            select(Song).options(selectinload(Song.versions)).order_by(Song.artist.asc(), Song.title.asc())
        )
        .scalars()
        .all()
    )
    out = []
    for s in rows:
        for v in s.versions:
            out.append(
                {
                    "title": s.title,
                    "artist": s.artist,
                    "genre": s.genre or "",
                    "language": s.language,
                    "release_year": s.release_year,
                    "youtube_video_id": v.youtube_video_id,
                    "version_type": v.version_type,
                    "availability_status": v.availability_status,
                }
            )
    return out


def get_catalog_metrics(db: Session) -> dict[str, Any]:
    now = utcnow()
    recent_cutoff = now - datetime.timedelta(hours=24)
    total_songs = db.execute(select(func.count(Song.id))).scalar_one()
    total_versions = db.execute(select(func.count(SongVersion.id))).scalar_one()
    available = db.execute(
        select(func.count(SongVersion.id)).where(
            SongVersion.availability_status == "available",
            SongVersion.embeddable.is_(True),
            or_(SongVersion.metadata_expires_at.is_(None), SongVersion.metadata_expires_at > now),
        )
    ).scalar_one()
    unavailable = db.execute(
        select(func.count(SongVersion.id)).where(
            SongVersion.availability_status.in_(["unavailable", "temporarily_unavailable", "blocked"])
        )
    ).scalar_one()
    expired = db.execute(
        select(func.count(SongVersion.id)).where(
            SongVersion.metadata_expires_at.is_not(None),
            SongVersion.metadata_expires_at <= now,
        )
    ).scalar_one()
    pending = db.execute(
        select(func.count(Song.id)).where(Song.curation_status == "pending")
    ).scalar_one()
    recently_updated = db.execute(
        select(func.count(SongVersion.id)).where(
            SongVersion.last_validated_at.is_not(None),
            SongVersion.last_validated_at >= recent_cutoff,
        )
    ).scalar_one()

    quota_totals = db.execute(
        select(
            func.coalesce(func.sum(ApiQuotaUsage.local_search_hits), 0),
            func.coalesce(func.sum(ApiQuotaUsage.search_calls), 0),
        )
    ).one()
    local_hits = int(quota_totals[0] or 0)
    ext_searches = int(quota_totals[1] or 0)
    total_searches = local_hits + ext_searches
    local_pct = round((local_hits / total_searches) * 100, 1) if total_searches > 0 else 100.0

    return {
        "total_songs": total_songs,
        "total_versions": total_versions,
        "available_versions": available,
        "unavailable_versions": unavailable,
        "expired_versions": expired,
        "pending_review": pending,
        "recently_updated": recently_updated,
        "local_search_hits": local_hits,
        "external_search_calls": ext_searches,
        "local_hit_rate_pct": local_pct,
    }
