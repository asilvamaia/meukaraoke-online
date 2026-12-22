"""Official YouTube Data API v3 search, reference catalog, and quota management."""

from __future__ import annotations

import datetime
import logging
import re
import threading
import time
from typing import Any

import requests
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from pikaraoke.config import Config
from pikaraoke.models import ApiQuotaUsage, SongReference, utcnow
from pikaraoke.security import (
    extract_youtube_playlist_id,
    extract_youtube_video_id,
    sanitize_text,
)

YOUTUBE_API_BASE = "https://www.googleapis.com/youtube/v3"
ISO_DURATION_RE = re.compile(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$")

# Query deduplication cache: {(normalized_query, include_non_karaoke): (expires_at, [video_ids])}
_query_cache_lock = threading.Lock()
_query_cache: dict[tuple[str, bool], tuple[float, list[str]]] = {}
QUERY_CACHE_TTL_S = 300
REFERENCE_FRESHNESS_DAYS = 7

GENRE_SUGGESTIONS: list[dict[str, str]] = [
    {"id": "sertanejo", "label": "Sertanejo", "query": "sertanejo karaoke"},
    {"id": "pagode", "label": "Pagode & Samba", "query": "pagode samba karaoke"},
    {"id": "mpb", "label": "MPB", "query": "mpb karaoke"},
    {"id": "pop-br", "label": "Pop Brasil", "query": "pop brasileiro karaoke"},
    {"id": "rock-br", "label": "Rock Nacional", "query": "rock nacional karaoke"},
    {"id": "pop-intl", "label": "Pop Internacional", "query": "pop hits karaoke"},
    {"id": "romanticas", "label": "Românticas", "query": "musicas romanticas karaoke"},
    {"id": "anos-80-90", "label": "Anos 80 & 90", "query": "flashback anos 80 90 karaoke"},
    {"id": "gospel", "label": "Gospel", "query": "gospel louvor karaoke"},
    {"id": "infantil", "label": "Infantil", "query": "infantil disney karaoke"},
]

# Initial reference catalog (metadata only — playback always streams directly from YouTube IFrame)
SEED_REFERENCES: list[dict[str, Any]] = [
    {
        "video_id": "2c8d3v4p5qE",
        "title": "Evidências - Chitãozinho & Xororó (Karaokê)",
        "artist": "Chitãozinho & Xororó",
        "genre": "sertanejo",
        "duration_seconds": 285,
    },
    {
        "video_id": "dQw4w9WgXcQ",
        "title": "Never Gonna Give You Up - Rick Astley",
        "artist": "Rick Astley",
        "genre": "anos-80-90",
        "duration_seconds": 213,
    },
]


def parse_iso8601_duration(raw: str | None) -> int | None:
    if not raw:
        return None
    m = ISO_DURATION_RE.match(raw)
    if not m:
        return None
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2) or 0)
    seconds = int(m.group(3) or 0)
    return hours * 3600 + minutes * 60 + seconds


def normalize_song_title(raw_title: str) -> tuple[str, str | None]:
    """Normalize YouTube titles into a clean display title and optional artist."""
    title = sanitize_text(raw_title, 200)
    title = re.sub(r"\s*[\[(]?\s*(official\s+video|hd|4k|lyrics?)\s*[\])]?", "", title, flags=re.I)
    title = " ".join(title.split()).strip()
    artist = None
    if " - " in title:
        parts = title.split(" - ", 1)
        if len(parts[0]) <= 80:
            artist = parts[0].strip()
    return title or "Música sem título", artist


def format_duration(seconds: int | None) -> str:
    if not seconds or seconds <= 0:
        return ""
    mins, secs = divmod(int(seconds), 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


def serialize_song(ref: SongReference) -> dict[str, Any]:
    return {
        "video_id": ref.video_id,
        "title": ref.title,
        "artist": ref.artist or "",
        "channel_title": ref.channel_title or "",
        "duration_seconds": ref.duration_seconds,
        "duration_formatted": format_duration(ref.duration_seconds),
        "thumbnail_url": ref.thumbnail_url
        or f"https://i.ytimg.com/vi/{ref.video_id}/hqdefault.jpg",
        "genre": ref.genre or "",
        "is_embeddable": ref.is_embeddable,
        "play_count": ref.play_count,
    }


def _today_key() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


def get_or_create_quota_row(db: Session) -> ApiQuotaUsage:
    key = _today_key()
    row = db.execute(select(ApiQuotaUsage).where(ApiQuotaUsage.day_key == key)).scalar_one_or_none()
    if row is None:
        row = ApiQuotaUsage(day_key=key, updated_at=utcnow())
        db.add(row)
        db.flush()
    return row


def record_quota_usage(
    db: Session,
    units: int = 0,
    search_calls: int = 0,
    video_calls: int = 0,
    cache_hits: int = 0,
    playback_errors: int = 0,
) -> ApiQuotaUsage:
    row = get_or_create_quota_row(db)
    row.units_used += units
    row.search_calls += search_calls
    row.video_calls += video_calls
    row.cache_hits += cache_hits
    row.playback_errors += playback_errors
    row.updated_at = utcnow()
    db.flush()
    return row


def upsert_song_reference(
    db: Session,
    video_id: str,
    title: str,
    artist: str | None = None,
    channel_title: str | None = None,
    duration_seconds: int | None = None,
    thumbnail_url: str | None = None,
    genre: str | None = None,
    is_embeddable: bool = True,
) -> SongReference:
    clean_title, parsed_artist = normalize_song_title(title)
    final_artist = sanitize_text(artist, 120) if artist else parsed_artist
    thumb = thumbnail_url or f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
    search_blob = " ".join(
        p for p in [clean_title, final_artist or "", channel_title or "", genre or ""] if p
    ).lower()

    ref = db.get(SongReference, video_id)
    if ref is None:
        ref = SongReference(
            video_id=video_id,
            title=clean_title,
            artist=final_artist,
            channel_title=sanitize_text(channel_title, 120) or None,
            duration_seconds=duration_seconds,
            thumbnail_url=thumb,
            genre=genre,
            search_text=search_blob,
            is_embeddable=is_embeddable,
            updated_at=utcnow(),
        )
        db.add(ref)
    else:
        ref.title = clean_title
        if final_artist:
            ref.artist = final_artist
        if channel_title:
            ref.channel_title = sanitize_text(channel_title, 120)
        if duration_seconds is not None:
            ref.duration_seconds = duration_seconds
        if thumb:
            ref.thumbnail_url = thumb
        if genre and not ref.genre:
            ref.genre = genre
        ref.search_text = search_blob
        ref.is_embeddable = is_embeddable
        ref.updated_at = utcnow()
    db.flush()
    return ref


def search_local_catalog(
    db: Session,
    query: str,
    limit: int = 12,
    offset: int = 0,
    genre: str | None = None,
) -> list[SongReference]:
    """Search existing fresh song references in the database before hitting YouTube API."""
    fresh_cutoff = utcnow() - datetime.timedelta(days=REFERENCE_FRESHNESS_DAYS)
    stmt = select(SongReference).where(
        SongReference.is_embeddable.is_(True),
        SongReference.updated_at >= fresh_cutoff,
    )
    if genre:
        stmt = stmt.where(SongReference.genre == genre)
    tokens = [t.strip().lower() for t in query.split() if len(t.strip()) >= 2]
    for tok in tokens[:5]:
        like_pat = f"%{tok}%"
        stmt = stmt.where(
            or_(
                SongReference.search_text.ilike(like_pat),
                SongReference.title.ilike(like_pat),
            )
        )
    stmt = stmt.order_by(SongReference.play_count.desc(), SongReference.updated_at.desc())
    return list(db.execute(stmt.offset(offset).limit(limit)).scalars().all())


def get_popular_songs(db: Session, limit: int = 12) -> list[dict[str, Any]]:
    rows = (
        db.execute(
            select(SongReference)
            .where(SongReference.is_embeddable.is_(True))
            .order_by(SongReference.play_count.desc(), SongReference.updated_at.desc())
            .limit(limit)
        )
        .scalars()
        .all()
    )
    return [serialize_song(r) for r in rows]


def _fetch_videos_details(
    db: Session,
    video_ids: list[str],
    cfg: Config,
    genre: str | None = None,
) -> list[SongReference]:
    """Fetch video metadata, duration, and embeddable status from YouTube Data API v3."""
    if not video_ids or not cfg.youtube_api_key:
        return []
    resp = requests.get(
        f"{YOUTUBE_API_BASE}/videos",
        params={
            "part": "snippet,contentDetails,status",
            "id": ",".join(video_ids[:25]),
            "key": cfg.youtube_api_key,
        },
        timeout=8,
    )
    resp.raise_for_status()
    record_quota_usage(db, units=1, video_calls=1)
    data = resp.json()
    refs: list[SongReference] = []
    for item in data.get("items", []):
        vid = item.get("id")
        if not vid:
            continue
        status = item.get("status", {})
        embeddable = bool(status.get("embeddable", True))
        privacy = status.get("privacyStatus", "public")
        if privacy == "private":
            embeddable = False
        snippet = item.get("snippet", {})
        thumbs = snippet.get("thumbnails", {})
        thumb_url = (
            thumbs.get("high", {}).get("url")
            or thumbs.get("medium", {}).get("url")
            or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
        )
        duration_s = parse_iso8601_duration(item.get("contentDetails", {}).get("duration"))
        ref = upsert_song_reference(
            db,
            video_id=vid,
            title=snippet.get("title", vid),
            channel_title=snippet.get("channelTitle"),
            duration_seconds=duration_s,
            thumbnail_url=thumb_url,
            genre=genre,
            is_embeddable=embeddable,
        )
        if embeddable:
            refs.append(ref)
    return refs


def resolve_video_reference(db: Session, raw_input: str, cfg: Config) -> SongReference | None:
    """Resolve a direct YouTube link or video ID into a SongReference."""
    video_id = extract_youtube_video_id(raw_input)
    if not video_id:
        return None
    existing = db.get(SongReference, video_id)
    if existing and existing.is_embeddable:
        record_quota_usage(db, cache_hits=1)
        return existing

    # Prefer official YouTube Data API v3 when key is configured
    if cfg.youtube_api_key:
        quota = get_or_create_quota_row(db)
        if quota.units_used < cfg.youtube_daily_quota:
            try:
                refs = _fetch_videos_details(db, [video_id], cfg)
                if refs:
                    return refs[0]
            except Exception as exc:
                logging.warning("YouTube videos.list failed for %s: %s", video_id, exc)

    # Safe official oEmbed fallback for direct links (no scraping, official YouTube endpoint)
    try:
        oembed = requests.get(
            "https://www.youtube.com/oembed",
            params={"url": f"https://www.youtube.com/watch?v={video_id}", "format": "json"},
            timeout=6,
        )
        if oembed.status_code == 200:
            payload = oembed.json()
            return upsert_song_reference(
                db,
                video_id=video_id,
                title=payload.get("title", f"YouTube {video_id}"),
                channel_title=payload.get("author_name"),
                thumbnail_url=payload.get(
                    "thumbnail_url", f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
                ),
                is_embeddable=True,
            )
    except Exception as exc:
        logging.warning("YouTube oEmbed failed for %s: %s", video_id, exc)

    return upsert_song_reference(
        db,
        video_id=video_id,
        title=f"Vídeo YouTube ({video_id})",
        is_embeddable=True,
    )


def search_songs(
    db: Session,
    query: str,
    cfg: Config,
    include_non_karaoke: bool = False,
    page: int = 1,
    per_page: int = 10,
    genre: str | None = None,
) -> dict[str, Any]:
    """Search songs: direct URL/ID -> local cache -> YouTube Data API v3."""
    clean_query = sanitize_text(query, 120)
    if not clean_query:
        return {
            "results": get_popular_songs(db, limit=per_page),
            "source": "popular",
            "quota_warning": None,
            "api_configured": bool(cfg.youtube_api_key),
        }

    # 1. Direct YouTube video URL / ID
    direct_vid = extract_youtube_video_id(clean_query)
    if direct_vid:
        ref = resolve_video_reference(db, direct_vid, cfg)
        return {
            "results": [serialize_song(ref)] if ref else [],
            "source": "direct_link",
            "quota_warning": None,
            "api_configured": bool(cfg.youtube_api_key),
        }

    # 2. Check query deduplication cache
    cache_key = (clean_query.lower(), include_non_karaoke)
    now_ts = time.time()
    with _query_cache_lock:
        cached = _query_cache.get(cache_key)
        if cached and cached[0] > now_ts:
            cached_ids = cached[1]
            rows = [db.get(SongReference, vid) for vid in cached_ids]
            valid_rows = [r for r in rows if r is not None and r.is_embeddable]
            if valid_rows:
                record_quota_usage(db, cache_hits=1)
                start = (page - 1) * per_page
                return {
                    "results": [serialize_song(r) for r in valid_rows[start : start + per_page]],
                    "source": "cache",
                    "quota_warning": None,
                    "api_configured": bool(cfg.youtube_api_key),
                }

    # 3. Search local DB references first
    local_hits = search_local_catalog(
        db, clean_query, limit=per_page, offset=(page - 1) * per_page, genre=genre
    )
    if len(local_hits) >= 5 or not cfg.youtube_api_key:
        if local_hits:
            record_quota_usage(db, cache_hits=1)
        warning = None
        if not cfg.youtube_api_key:
            warning = (
                "A chave YOUTUBE_API_KEY ainda não está configurada no servidor. "
                "Exibindo resultados do catálogo local — você também pode colar um link direto do YouTube."
            )
        return {
            "results": [serialize_song(r) for r in local_hits],
            "source": "catalog",
            "quota_warning": warning,
            "api_configured": bool(cfg.youtube_api_key),
        }

    # 4. Query YouTube Data API v3 (respecting daily quota)
    quota = get_or_create_quota_row(db)
    if quota.units_used + 101 > cfg.youtube_daily_quota:
        return {
            "results": [serialize_song(r) for r in local_hits],
            "source": "catalog_quota_limit",
            "quota_warning": (
                "Limite diário de consultas da API do YouTube atingido. "
                "Mostrando resultados em cache ou cole o link direto do YouTube."
            ),
            "api_configured": True,
        }

    search_term = clean_query
    if not include_non_karaoke and "karaoke" not in search_term.lower() and "karaokê" not in search_term.lower():
        search_term = f"{search_term} karaoke"

    try:
        resp = requests.get(
            f"{YOUTUBE_API_BASE}/search",
            params={
                "part": "snippet",
                "type": "video",
                "videoEmbeddable": "true",
                "q": search_term,
                "maxResults": min(max(per_page, 10), 20),
                "key": cfg.youtube_api_key,
            },
            timeout=8,
        )
        resp.raise_for_status()
        record_quota_usage(db, units=100, search_calls=1)
        items = resp.json().get("items", [])
        video_ids = [
            it["id"]["videoId"]
            for it in items
            if isinstance(it.get("id"), dict) and it["id"].get("videoId")
        ]
        refs = _fetch_videos_details(db, video_ids, cfg, genre=genre) if video_ids else []
        with _query_cache_lock:
            _query_cache[cache_key] = (now_ts + QUERY_CACHE_TTL_S, [r.video_id for r in refs])
            if len(_query_cache) > 500:
                _query_cache.clear()
        return {
            "results": [serialize_song(r) for r in refs[:per_page]],
            "source": "youtube_api",
            "quota_warning": None,
            "api_configured": True,
        }
    except Exception as exc:
        logging.error("YouTube Data API search error: %s", exc)
        return {
            "results": [serialize_song(r) for r in local_hits],
            "source": "catalog_fallback",
            "quota_warning": "Não foi possível consultar o YouTube agora. Exibindo catálogo em cache.",
            "api_configured": True,
        }


def import_playlist_references(
    db: Session,
    playlist_url: str,
    cfg: Config,
    max_items: int = 20,
) -> tuple[bool, str, list[dict[str, Any]]]:
    """Import embeddable video references from a public YouTube playlist via official API."""
    playlist_id = extract_youtube_playlist_id(playlist_url)
    if not playlist_id:
        return False, "Link de playlist do YouTube inválido.", []
    if not cfg.youtube_api_key:
        return False, "Importação de playlists requer YOUTUBE_API_KEY configurada no servidor.", []
    quota = get_or_create_quota_row(db)
    if quota.units_used + 2 > cfg.youtube_daily_quota:
        return False, "Cota diária da API do YouTube atingida.", []
    try:
        resp = requests.get(
            f"{YOUTUBE_API_BASE}/playlistItems",
            params={
                "part": "contentDetails",
                "playlistId": playlist_id,
                "maxResults": min(max_items, 25),
                "key": cfg.youtube_api_key,
            },
            timeout=8,
        )
        resp.raise_for_status()
        record_quota_usage(db, units=1, video_calls=1)
        vids = [
            it["contentDetails"]["videoId"]
            for it in resp.json().get("items", [])
            if it.get("contentDetails", {}).get("videoId")
        ]
        refs = _fetch_videos_details(db, vids, cfg)
        return True, f"{len(refs)} músicas encontradas na playlist.", [serialize_song(r) for r in refs]
    except Exception as exc:
        logging.warning("Playlist import failed: %s", exc)
        return False, "Não foi possível importar esta playlist (verifique se é pública).", []


def mark_video_unembeddable(db: Session, video_id: str) -> None:
    ref = db.get(SongReference, video_id)
    if ref:
        ref.is_embeddable = False
        ref.updated_at = utcnow()
    record_quota_usage(db, playback_errors=1)
    db.flush()
