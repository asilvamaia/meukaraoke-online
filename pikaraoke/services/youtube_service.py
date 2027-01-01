"""Centralized official YouTube Data API v3 service: discovery, batch validation, quotas, and playlist import."""

from __future__ import annotations

import datetime
import json
import logging
import re
import threading
import time
from typing import Any

import requests
from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from pikaraoke.config import Config
from pikaraoke.models import (
    ApiQuotaUsage,
    CatalogImport,
    QueueItem,
    SongReference,
    SongVersion,
    ValidationJob,
    utcnow,
)
from pikaraoke.security import (
    extract_youtube_channel_ref,
    extract_youtube_playlist_id,
    extract_youtube_video_id,
    sanitize_text,
)
from pikaraoke.services.catalog_service import (
    GENRE_DEFINITIONS,
    detect_version_type,
    format_duration,
    get_alternative_versions,
    serialize_version,
    upsert_catalog_entry,
)

YOUTUBE_API_BASE = "https://www.googleapis.com/youtube/v3"
ISO_DURATION_RE = re.compile(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$")

_KARAOKE_POSITIVE_KEYWORDS = (
    "karaok",
    "playback",
    "instrumental",
    "sing along",
    "sing-along",
    "backing track",
    "sem voz",
    "no vocals",
    "cantar junto",
    "cante junto",
    "okê",
    "oke ",
    " oke",
    "versão violão",
    "versao violao",
)

_NON_KARAOKE_TITLE_BLOCKLIST = (
    "clipe oficial",
    "vídeo clipe",
    "video clipe",
    "videoclipe",
    "official video",
    "official music video",
    "official audio",
    "áudio oficial",
    "audio oficial",
    "lyric video",
    "vídeo letra",
    "video letra",
    "(letra)",
    "[letra]",
    "(lyrics)",
    "[lyrics]",
    "lyrics - letra",
    "letra - lyrics",
    "ao vivo",
    "live at",
    "dvd",
    "react",
    "reaction",
    "entrevista",
    "podcast",
    "trailer",
    "#short",
)


def is_likely_karaoke_video(
    title: str,
    channel: str = "",
    description: str = "",
    tags: list[str] | None = None,
) -> bool:
    """Distinguish real karaoke/playback videos from official clips, lyric videos, and Shorts.

    Checks title first; if the title has no explicit karaoke signal and matches known
    non-karaoke markers (official audio/clip, lyric video, etc.), rejects it.
    Channels that omit 'karaoke' from their name still pass whenever karaoke/playback/
    instrumental appears in the title, description, or video tags.
    """
    t = f" {(title or '').lower()} "
    if any(kw in t for kw in _KARAOKE_POSITIVE_KEYWORDS):
        return "#short" not in t
    if any(blk in t for blk in _NON_KARAOKE_TITLE_BLOCKLIST):
        return False
    meta_text = " ".join(
        [
            f" {(channel or '').lower()} ",
            " ".join(str(tag).lower() for tag in (tags or [])),
            (description or "")[:800].lower(),
        ]
    )
    return any(kw in meta_text for kw in _KARAOKE_POSITIVE_KEYWORDS)

# Query deduplication cache for external search: {(q_lower, non_karaoke): (expires_at, [search_items])}
_query_cache_lock = threading.Lock()
_query_cache: dict[tuple[str, bool], tuple[float, list[dict[str, Any]]]] = {}
QUERY_CACHE_TTL_S = 300

# Single-flight lock per video_id so concurrent users do not duplicate videos.list validations
_inflight_lock = threading.Lock()
_inflight_videos: dict[str, threading.Event] = {}

# Process lock for scheduled background validation
_validation_job_lock = threading.Lock()

GENRE_SUGGESTIONS: list[dict[str, str]] = [
    {"id": g["id"], "label": g["name"], "query": f"{g['name'].lower()} karaoke"}
    for g in GENRE_DEFINITIONS
]


def parse_iso8601_duration(raw: str | None) -> int | None:
    if not raw:
        return None
    m = ISO_DURATION_RE.match(raw)
    if not m:
        return None
    return int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60 + int(m.group(3) or 0)


def _today_key() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


def get_or_create_quota_row(db: Session) -> ApiQuotaUsage:
    key = _today_key()
    row = db.execute(select(ApiQuotaUsage).where(ApiQuotaUsage.day_key == key)).scalar_one_or_none()
    if row is None:
        try:
            with db.begin_nested():
                row = ApiQuotaUsage(day_key=key, updated_at=utcnow())
                db.add(row)
                db.flush()
        except IntegrityError:
            row = db.execute(select(ApiQuotaUsage).where(ApiQuotaUsage.day_key == key)).scalar_one()
    return row


def record_quota_usage(
    db: Session,
    units: int = 0,
    search_calls: int = 0,
    video_calls: int = 0,
    cache_hits: int = 0,
    playback_errors: int = 0,
    local_search_hits: int = 0,
    validation_calls: int = 0,
    import_calls: int = 0,
    api_errors: int = 0,
) -> ApiQuotaUsage:
    """Atomically increment daily quota counters (safe under multi-worker concurrency)."""
    row = get_or_create_quota_row(db)
    db.execute(
        update(ApiQuotaUsage)
        .where(ApiQuotaUsage.id == row.id)
        .values(
            units_used=ApiQuotaUsage.units_used + units,
            search_calls=ApiQuotaUsage.search_calls + search_calls,
            video_calls=ApiQuotaUsage.video_calls + video_calls,
            cache_hits=ApiQuotaUsage.cache_hits + cache_hits,
            playback_errors=ApiQuotaUsage.playback_errors + playback_errors,
            local_search_hits=ApiQuotaUsage.local_search_hits + local_search_hits,
            validation_calls=ApiQuotaUsage.validation_calls + validation_calls,
            import_calls=ApiQuotaUsage.import_calls + import_calls,
            api_errors=ApiQuotaUsage.api_errors + api_errors,
            updated_at=utcnow(),
        )
    )
    db.expire(row)
    return row


def try_reserve_search_quota(db: Session, cfg: Config) -> bool:
    """Atomically reserve 1 search.list call (100 units) BEFORE hitting YouTube API.

    Prevents concurrent bursts across multiple workers from overshooting the configured daily limit.
    """
    row = get_or_create_quota_row(db)
    res = db.execute(
        update(ApiQuotaUsage)
        .where(
            ApiQuotaUsage.id == row.id,
            ApiQuotaUsage.search_calls < cfg.youtube_search_daily_limit,
            ApiQuotaUsage.units_used + 100 <= cfg.youtube_general_daily_limit,
        )
        .values(
            search_calls=ApiQuotaUsage.search_calls + 1,
            units_used=ApiQuotaUsage.units_used + 100,
            updated_at=utcnow(),
        )
    )
    db.expire(row)
    return bool(res.rowcount and res.rowcount > 0)


def get_quota_status(db: Session, cfg: Config) -> dict[str, Any]:
    row = get_or_create_quota_row(db)
    remaining_general = max(0, cfg.youtube_general_daily_limit - row.units_used)
    remaining_search = max(0, cfg.youtube_search_daily_limit - row.search_calls)
    return {
        "day_key": row.day_key,
        "api_configured": bool(cfg.youtube_api_key),
        "units_used": row.units_used,
        "general_daily_limit": cfg.youtube_general_daily_limit,
        "remaining_general_units": remaining_general,
        "search_calls": row.search_calls,
        "search_daily_limit": cfg.youtube_search_daily_limit,
        "remaining_search_calls": remaining_search,
        "video_calls": row.video_calls,
        "validation_calls": row.validation_calls,
        "import_calls": row.import_calls,
        "cache_hits": row.cache_hits,
        "local_search_hits": row.local_search_hits,
        "playback_errors": row.playback_errors,
        "api_errors": row.api_errors,
        "search_quota_exhausted": remaining_search <= 0 or remaining_general < 101,
        "general_quota_exhausted": remaining_general < 1,
    }


class YouTubeService:
    """Centralized, quota-aware YouTube Data API v3 client."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

    def _request_json(self, endpoint: str, params: dict[str, Any], retries: int = 2) -> dict[str, Any]:
        if not self.cfg.youtube_api_key:
            raise RuntimeError("YOUTUBE_API_KEY não configurada.")
        req_params = dict(params)
        req_params["key"] = self.cfg.youtube_api_key
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            try:
                resp = requests.get(f"{YOUTUBE_API_BASE}/{endpoint}", params=req_params, timeout=8)
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < retries:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                resp.raise_for_status()
                return resp.json()
            except Exception as exc:
                last_exc = exc
                if attempt < retries:
                    time.sleep(0.4 * (attempt + 1))
        raise last_exc or RuntimeError("Falha na consulta à API do YouTube.")

    def fetch_videos_batch(
        self,
        db: Session,
        video_ids: list[str],
        *,
        source: str = "youtube_api",
        genre: str | None = None,
        curation_status: str = "approved",
        is_validation: bool = False,
        is_import: bool = False,
    ) -> dict[str, Any]:
        """Query videos.list in batches of up to 50 IDs and update catalog versions."""
        unique_ids = list(dict.fromkeys([vid for vid in video_ids if extract_youtube_video_id(vid)]))
        if not unique_ids:
            return {"found": {}, "missing": [], "errors": 0}

        found_versions: dict[str, SongVersion] = {}
        missing_ids: list[str] = []
        error_count = 0
        batch_size = min(50, max(1, self.cfg.catalog_validation_batch_size))

        for i in range(0, len(unique_ids), batch_size):
            batch = unique_ids[i : i + batch_size]
            q_status = get_quota_status(db, self.cfg)
            if q_status["general_quota_exhausted"]:
                break
            try:
                data = self._request_json(
                    "videos",
                    {"part": "snippet,contentDetails,status", "id": ",".join(batch)},
                )
                record_quota_usage(
                    db,
                    units=1,
                    video_calls=1,
                    validation_calls=1 if is_validation else 0,
                    import_calls=1 if is_import else 0,
                )
            except Exception as exc:
                logging.warning("YouTube videos.list batch failed: %s", exc)
                record_quota_usage(db, api_errors=1)
                error_count += 1
                # Do NOT mark videos as removed on temporary network/API error
                continue

            returned_ids: set[str] = set()
            for item in data.get("items", []):
                vid = item.get("id")
                if not vid:
                    continue
                returned_ids.add(vid)
                status = item.get("status", {})
                snippet = item.get("snippet", {})
                content = item.get("contentDetails", {})
                privacy = status.get("privacyStatus", "public")
                embeddable = bool(status.get("embeddable", True)) and privacy != "private"
                avail = "available" if embeddable else "unavailable"
                region_rest = content.get("regionRestriction")
                region_json = json.dumps(region_rest) if region_rest else None
                thumbs = snippet.get("thumbnails", {})
                thumb_url = (
                    thumbs.get("high", {}).get("url")
                    or thumbs.get("medium", {}).get("url")
                    or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
                )
                dur_s = parse_iso8601_duration(content.get("duration"))
                _, version, _ = upsert_catalog_entry(
                    db,
                    youtube_video_id=vid,
                    youtube_title=snippet.get("title", vid),
                    genre=genre,
                    duration_seconds=dur_s,
                    thumbnail_reference=thumb_url,
                    youtube_channel_id=snippet.get("channelId"),
                    youtube_channel_title=snippet.get("channelTitle"),
                    version_type=detect_version_type(snippet.get("title", "")),
                    embeddable=embeddable,
                    availability_status=avail,
                    region_restrictions=region_json,
                    metadata_source=source,
                    curation_status=curation_status,
                    max_age_days=self.cfg.catalog_metadata_max_age_days,
                    validated_now=True,
                )
                found_versions[vid] = version

            # Any ID absent from a successful videos.list response was removed or set private
            for vid in batch:
                if vid not in returned_ids:
                    missing_ids.append(vid)
                    ver = db.execute(
                        select(SongVersion).where(SongVersion.youtube_video_id == vid)
                    ).scalar_one_or_none()
                    if ver is not None:
                        ver.embeddable = False
                        ver.availability_status = "unavailable"
                        ver.last_validated_at = utcnow()
                        ver.updated_at = utcnow()
                        ref = db.get(SongReference, vid)
                        if ref:
                            ref.is_embeddable = False

        db.flush()
        return {"found": found_versions, "missing": missing_ids, "errors": error_count}

    def search_external(
        self,
        db: Session,
        query: str,
        *,
        include_non_karaoke: bool = False,
        genre: str | None = None,
        max_results: int = 10,
    ) -> dict[str, Any]:
        """Explicit external YouTube Data API search.list discovery with quota & dedup."""
        clean_q = sanitize_text(query, 120)
        if not clean_q:
            return {"results": [], "source": "youtube_api", "quota_warning": None}

        if not self.cfg.youtube_api_key:
            return {
                "results": [],
                "source": "youtube_unconfigured",
                "quota_warning": "A chave YOUTUBE_API_KEY não está configurada no servidor. Você pode usar o catálogo local ou colar um link direto do YouTube.",
            }

        # Deduplicate repeated identical external queries for 5 min (in-memory only, no catalog write)
        cache_key = (clean_q.lower(), include_non_karaoke)
        now_ts = time.time()
        with _query_cache_lock:
            cached = _query_cache.get(cache_key)
            if cached and cached[0] > now_ts and cached[1]:
                record_quota_usage(db, cache_hits=1)
                return {
                    "results": list(cached[1]),
                    "source": "youtube_cache",
                    "quota_warning": None,
                }

        if not try_reserve_search_quota(db, self.cfg):
            return {
                "results": [],
                "source": "quota_exhausted",
                "quota_warning": (
                    "Cota diária de pesquisas externas no YouTube atingida. "
                    "Continue usando o catálogo local ou cole diretamente o link do vídeo do YouTube."
                ),
            }

        search_term = clean_q
        if not include_non_karaoke and "karaoke" not in search_term.lower() and "karaokê" not in search_term.lower():
            search_term = f'{search_term} "karaoke"'

        try:
            data = self._request_json(
                "search",
                {
                    "part": "snippet",
                    "type": "video",
                    "videoEmbeddable": "true",
                    "q": search_term,
                    "maxResults": min(max(max_results, 5), 20),
                },
            )
        except Exception as exc:
            logging.error("YouTube search.list failed: %s", exc)
            record_quota_usage(db, api_errors=1)
            return {
                "results": [],
                "source": "youtube_error",
                "quota_warning": "API do YouTube temporariamente indisponível. Tente novamente ou use o catálogo local.",
            }

        video_ids = [
            it["id"]["videoId"]
            for it in data.get("items", [])
            if isinstance(it.get("id"), dict) and it["id"].get("videoId")
        ]
        # Fetch video details in-memory ONLY (do NOT save to catalog until user adds to queue)
        items_by_id: dict[str, dict[str, Any]] = {}
        if video_ids:
            try:
                vdata = self._request_json(
                    "videos",
                    {"part": "snippet,contentDetails,status", "id": ",".join(video_ids[:50])},
                )
                record_quota_usage(db, units=1, video_calls=1)
                for vitem in vdata.get("items", []):
                    vid = vitem.get("id")
                    if not vid:
                        continue
                    status = vitem.get("status", {})
                    snippet = vitem.get("snippet", {})
                    content = vitem.get("contentDetails", {})
                    privacy = status.get("privacyStatus", "public")
                    embeddable = bool(status.get("embeddable", True)) and privacy != "private"
                    if not embeddable:
                        continue
                    thumbs = snippet.get("thumbnails", {})
                    thumb_url = (
                        thumbs.get("high", {}).get("url")
                        or thumbs.get("medium", {}).get("url")
                        or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
                    )
                    dur_s = parse_iso8601_duration(content.get("duration"))
                    title = sanitize_text(snippet.get("title") or vid, 200)
                    channel = sanitize_text(snippet.get("channelTitle") or "", 140)
                    description = str(snippet.get("description") or "")
                    tags = snippet.get("tags") if isinstance(snippet.get("tags"), list) else []
                    if not include_non_karaoke:
                        if dur_s is not None and dur_s < 45:
                            continue
                        if not is_likely_karaoke_video(title, channel, description, tags):
                            continue
                    vtype = detect_version_type(title)
                    items_by_id[vid] = {
                        "song_id": None,
                        "video_id": vid,
                        "title": title,
                        "display_title": title,
                        "artist": channel,
                        "channel_title": channel,
                        "duration_seconds": dur_s,
                        "duration_formatted": format_duration(dur_s),
                        "thumbnail_url": thumb_url,
                        "version_type": vtype,
                        "version_label": "YouTube",
                        "versions": [],
                        "versions_count": 1,
                    }
            except Exception as exc:
                logging.warning("YouTube videos.list in-memory lookup failed: %s", exc)
                record_quota_usage(db, api_errors=1)

        valid_items = [items_by_id[vid] for vid in video_ids if vid in items_by_id]
        # Prefer standard karaoke track lengths (45s..12min) over hour-long compilations
        short_items = [
            it
            for it in valid_items
            if it["duration_seconds"] is None or (45 <= it["duration_seconds"] <= 720)
        ]
        ordered_items = short_items if short_items else valid_items
        with _query_cache_lock:
            _query_cache[cache_key] = (
                now_ts + QUERY_CACHE_TTL_S,
                ordered_items,
            )
            if len(_query_cache) > 500:
                _query_cache.clear()

        return {
            "results": ordered_items,
            "source": "youtube_api",
            "quota_warning": None,
        }

    def validate_for_enqueue(self, db: Session, video_id: str) -> dict[str, Any]:
        """Validate a reference before enqueueing (respects 24h freshness window + single-flight)."""
        now = utcnow()
        ver = db.execute(
            select(SongVersion).where(SongVersion.youtube_video_id == video_id)
        ).scalar_one_or_none()

        fresh_cutoff = now - datetime.timedelta(hours=self.cfg.catalog_validation_interval_hours)
        if (
            ver is not None
            and ver.embeddable
            and ver.availability_status == "available"
            and ver.last_validated_at is not None
            and ver.last_validated_at >= fresh_cutoff
            and (ver.metadata_expires_at is None or ver.metadata_expires_at > now)
        ):
            return {"ok": True, "version": ver, "validated_externally": False, "alternatives": []}

        # Need external validation (if API key configured and general quota available)
        if not self.cfg.youtube_api_key:
            if ver is not None and ver.embeddable and ver.availability_status == "available":
                return {"ok": True, "version": ver, "validated_externally": False, "alternatives": []}
            return {"ok": False, "version": ver, "validated_externally": False, "alternatives": []}

        # Single-flight deduplication across concurrent users
        wait_event = None
        with _inflight_lock:
            if video_id in _inflight_videos:
                wait_event = _inflight_videos[video_id]
            else:
                _inflight_videos[video_id] = threading.Event()

        if wait_event is not None:
            wait_event.wait(timeout=8.0)
            ver = db.execute(
                select(SongVersion).where(SongVersion.youtube_video_id == video_id)
            ).scalar_one_or_none()
            ok = bool(ver and ver.embeddable and ver.availability_status == "available")
            alts = get_alternative_versions(db, ver.song_id, video_id) if (ver and not ok) else []
            return {"ok": ok, "version": ver, "validated_externally": False, "alternatives": alts}

        try:
            res = self.fetch_videos_batch(db, [video_id], is_validation=True)
            ver = res["found"].get(video_id) or db.execute(
                select(SongVersion).where(SongVersion.youtube_video_id == video_id)
            ).scalar_one_or_none()
            # If temporary API error occurred and we had a previously available version, allow playback
            if res["errors"] > 0 and ver is not None and ver.availability_status == "available":
                return {"ok": True, "version": ver, "validated_externally": False, "alternatives": []}
            ok = bool(ver and ver.embeddable and ver.availability_status == "available")
            alts = get_alternative_versions(db, ver.song_id, video_id) if (ver and not ok) else []
            return {"ok": ok, "version": ver, "validated_externally": True, "alternatives": alts}
        finally:
            with _inflight_lock:
                ev = _inflight_videos.pop(video_id, None)
                if ev:
                    ev.set()

    def inspect_playlist(
        self, db: Session, playlist_url: str, max_items: int = 50, page_token: str | None = None
    ) -> dict[str, Any]:
        """Fetch playlist metadata and item IDs via official playlists.list + playlistItems.list."""
        playlist_id = extract_youtube_playlist_id(playlist_url)
        if not playlist_id:
            return {"ok": False, "error": "URL de playlist do YouTube inválida."}
        if not self.cfg.youtube_api_key:
            return {"ok": False, "error": "YOUTUBE_API_KEY não configurada no servidor."}
        q_status = get_quota_status(db, self.cfg)
        if q_status["remaining_general_units"] < 3:
            return {"ok": False, "error": "Cota geral da YouTube API insuficiente para importar playlist."}

        try:
            pl_info = self._request_json("playlists", {"part": "snippet", "id": playlist_id})
            record_quota_usage(db, units=1, import_calls=1)
            pl_title = (
                pl_info["items"][0]["snippet"]["title"]
                if pl_info.get("items")
                else f"Playlist {playlist_id}"
            )
            params: dict[str, Any] = {
                "part": "contentDetails,snippet",
                "playlistId": playlist_id,
                "maxResults": min(max_items, 50),
            }
            if page_token:
                params["pageToken"] = page_token
            items_resp = self._request_json("playlistItems", params)
            record_quota_usage(db, units=1, import_calls=1)
        except Exception as exc:
            record_quota_usage(db, api_errors=1)
            return {"ok": False, "error": f"Falha ao consultar playlist: {exc}"}

        vids = [
            it["contentDetails"]["videoId"]
            for it in items_resp.get("items", [])
            if it.get("contentDetails", {}).get("videoId")
        ]
        return {
            "ok": True,
            "playlist_id": playlist_id,
            "playlist_title": pl_title,
            "video_ids": vids,
            "next_page_token": items_resp.get("nextPageToken"),
        }

    def import_playlist(
        self,
        db: Session,
        playlist_url: str,
        *,
        genre: str | None = None,
        max_pages: int = 10,
        existing_import_id: str | None = None,
    ) -> CatalogImport:
        """Import and batch-validate a YouTube playlist into the catalog with pause/resume."""
        imp = db.get(CatalogImport, existing_import_id) if existing_import_id else None
        if imp is None:
            imp = CatalogImport(
                source_type="playlist",
                source_ref=sanitize_text(playlist_url, 500),
                status="running",
                created_at=utcnow(),
                updated_at=utcnow(),
            )
            db.add(imp)
            db.flush()
        else:
            imp.status = "running"
            imp.updated_at = utcnow()

        page_token = imp.next_page_token
        for _ in range(max_pages):
            insp = self.inspect_playlist(db, imp.source_ref, max_items=50, page_token=page_token)
            if not insp.get("ok"):
                imp.status = "failed"
                imp.error_count += 1
                imp.notes = insp.get("error")
                break

            vids = insp["video_ids"]
            imp.total_found += len(vids)
            existing_vids = set(
                db.execute(
                    select(SongVersion.youtube_video_id).where(
                        SongVersion.youtube_video_id.in_(vids)
                    )
                )
                .scalars()
                .all()
            )
            new_vids = [v for v in vids if v not in existing_vids]
            imp.duplicate_count += len(vids) - len(new_vids)

            if new_vids:
                batch = self.fetch_videos_batch(
                    db,
                    new_vids,
                    source="playlist_import",
                    genre=genre,
                    curation_status="approved",
                    is_import=True,
                )
                for vid in new_vids:
                    ver = batch["found"].get(vid)
                    if ver is None:
                        imp.unavailable_count += 1
                    elif not ver.embeddable or ver.availability_status != "available":
                        imp.incompatible_count += 1
                    else:
                        imp.imported_count += 1
                imp.error_count += batch["errors"]

            page_token = insp.get("next_page_token")
            imp.next_page_token = page_token
            imp.updated_at = utcnow()
            if not page_token:
                imp.status = "completed"
                imp.completed_at = utcnow()
                break
        else:
            if imp.status == "running" and imp.next_page_token:
                imp.status = "paused"

        db.flush()
        return imp

    def import_channel_popular(
        self,
        db: Session,
        channel_url: str,
        *,
        top_n: int = 50,
        scan_limit: int = 250,
        genre: str | None = None,
    ) -> CatalogImport:
        """Import the most popular ('Em Alta' / highest viewCount) karaoke videos of a YouTube channel."""
        imp = CatalogImport(
            source_type="channel_popular",
            source_ref=sanitize_text(channel_url, 500),
            status="running",
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        db.add(imp)
        db.flush()

        ref = extract_youtube_channel_ref(channel_url)
        if not ref:
            imp.status = "failed"
            imp.error_count = 1
            imp.notes = "URL de canal do YouTube inválida (use https://www.youtube.com/@NomeDoCanal)."
            imp.completed_at = utcnow()
            db.flush()
            return imp

        if not self.cfg.youtube_api_key:
            imp.status = "failed"
            imp.error_count = 1
            imp.notes = "YOUTUBE_API_KEY não configurada no servidor."
            imp.completed_at = utcnow()
            db.flush()
            return imp

        top_n = max(1, min(500, int(top_n)))
        scan_limit = max(top_n, min(1000, int(scan_limit)))

        try:
            kind, value = ref
            ch_params = {"part": "snippet,contentDetails"}
            ch_params["forHandle" if kind == "handle" else "id"] = value
            ch_data = self._request_json("channels", ch_params)
            record_quota_usage(db, units=1, import_calls=1)
            items = ch_data.get("items") or []
            if not items:
                imp.status = "failed"
                imp.error_count = 1
                imp.notes = f"Canal não encontrado no YouTube: {value}"
                imp.completed_at = utcnow()
                db.flush()
                return imp

            uploads_pl = (
                items[0]
                .get("contentDetails", {})
                .get("relatedPlaylists", {})
                .get("uploads")
            )
            ch_title = items[0].get("snippet", {}).get("title", value)
            if not uploads_pl:
                imp.status = "failed"
                imp.error_count = 1
                imp.notes = "Canal não possui playlist pública de vídeos."
                imp.completed_at = utcnow()
                db.flush()
                return imp

            # 1. Collect up to scan_limit video IDs from uploads playlist (1 unit per 50 videos)
            collected_ids: list[str] = []
            page_token: str | None = None
            while len(collected_ids) < scan_limit:
                pl_params: dict[str, Any] = {
                    "part": "contentDetails",
                    "playlistId": uploads_pl,
                    "maxResults": min(50, scan_limit - len(collected_ids)),
                }
                if page_token:
                    pl_params["pageToken"] = page_token
                pl_resp = self._request_json("playlistItems", pl_params)
                record_quota_usage(db, units=1, import_calls=1)
                for it in pl_resp.get("items", []):
                    vid = it.get("contentDetails", {}).get("videoId")
                    if vid and vid not in collected_ids:
                        collected_ids.append(vid)
                page_token = pl_resp.get("nextPageToken")
                if not page_token:
                    break

            imp.total_found = len(collected_ids)

            # 2. Fetch metadata + viewCount statistics in batches of 50 (1 unit per 50 videos)
            candidates: list[tuple[int, dict[str, Any]]] = []
            for i in range(0, len(collected_ids), 50):
                batch = collected_ids[i : i + 50]
                v_resp = self._request_json(
                    "videos",
                    {"part": "snippet,contentDetails,status,statistics", "id": ",".join(batch)},
                )
                record_quota_usage(db, units=1, video_calls=1, import_calls=1)
                for item in v_resp.get("items", []):
                    status = item.get("status", {})
                    if not status.get("embeddable", True) or status.get("privacyStatus") == "private":
                        imp.incompatible_count += 1
                        continue
                    dur_s = parse_iso8601_duration(item.get("contentDetails", {}).get("duration"))
                    if dur_s is not None and (dur_s < 45 or dur_s > 720):
                        imp.incompatible_count += 1
                        continue
                    try:
                        views = int(item.get("statistics", {}).get("viewCount", 0))
                    except (TypeError, ValueError):
                        views = 0
                    candidates.append((views, item))

            # 3. Sort by viewCount descending ("Em Alta" / Popular) and import top_n
            candidates.sort(key=lambda pair: -pair[0])
            selected = candidates[:top_n]
            for _views, item in selected:
                vid = item.get("id")
                snippet = item.get("snippet", {})
                content = item.get("contentDetails", {})
                thumbs = snippet.get("thumbnails", {})
                thumb_url = (
                    thumbs.get("high", {}).get("url")
                    or thumbs.get("medium", {}).get("url")
                    or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
                )
                dur_s = parse_iso8601_duration(content.get("duration"))
                region_rest = content.get("regionRestriction")
                _, _, created = upsert_catalog_entry(
                    db,
                    youtube_video_id=vid,
                    youtube_title=snippet.get("title", vid),
                    genre=genre,
                    duration_seconds=dur_s,
                    thumbnail_reference=thumb_url,
                    youtube_channel_id=snippet.get("channelId"),
                    youtube_channel_title=snippet.get("channelTitle") or ch_title,
                    version_type=detect_version_type(snippet.get("title", "")),
                    embeddable=True,
                    availability_status="available",
                    region_restrictions=json.dumps(region_rest) if region_rest else None,
                    metadata_source="channel_popular",
                    curation_status="approved",
                    max_age_days=self.cfg.catalog_metadata_max_age_days,
                    validated_now=True,
                )
                if created:
                    imp.imported_count += 1
                else:
                    imp.duplicate_count += 1

            imp.status = "completed"
            imp.notes = f"Canal: {ch_title} (Top {len(selected)} Em Alta de {len(collected_ids)} analisados)"
            imp.updated_at = utcnow()
            imp.completed_at = utcnow()
        except Exception as exc:
            logging.warning("Channel popular import failed: %s", exc)
            record_quota_usage(db, api_errors=1)
            imp.status = "failed"
            imp.error_count += 1
            imp.notes = f"Erro ao importar canal: {exc}"
            imp.completed_at = utcnow()

        db.flush()
        return imp

    def run_validation_batch(
        self, db: Session, trigger: str = "scheduled", max_videos: int = 50
    ) -> ValidationJob | None:
        """Validate expiring/stale references in batches of 50, prioritizing active queues."""
        if not _validation_job_lock.acquire(blocking=False):
            return None
        try:
            job = ValidationJob(trigger=trigger, status="running", started_at=utcnow())
            db.add(job)
            db.flush()

            if not self.cfg.youtube_api_key:
                job.status = "completed"
                job.completed_at = utcnow()
                db.flush()
                return job

            now = utcnow()
            stale_cutoff = now - datetime.timedelta(hours=self.cfg.catalog_validation_interval_hours)
            expiring_soon = now + datetime.timedelta(days=3)

            # 1. Prioritize videos currently in active queues
            queued_vids = list(
                db.execute(select(QueueItem.video_id).where(QueueItem.status.in_(["queued", "playing"])))
                .scalars()
                .all()
            )
            candidate_vids: list[str] = []
            if queued_vids:
                stale_queued = (
                    db.execute(
                        select(SongVersion.youtube_video_id)
                        .where(
                            SongVersion.youtube_video_id.in_(queued_vids),
                            or_(
                                SongVersion.last_validated_at.is_(None),
                                SongVersion.last_validated_at < stale_cutoff,
                            ),
                        )
                        .limit(max_videos)
                    )
                    .scalars()
                    .all()
                )
                candidate_vids.extend(stale_queued)

            # 2. Fill remaining slots with expiring or oldest-validated popular versions
            remaining_slots = max(0, max_videos - len(candidate_vids))
            if remaining_slots > 0:
                more = (
                    db.execute(
                        select(SongVersion.youtube_video_id)
                        .where(
                            SongVersion.availability_status != "blocked",
                            or_(
                                SongVersion.metadata_expires_at.is_(None),
                                SongVersion.metadata_expires_at <= expiring_soon,
                                SongVersion.last_validated_at.is_(None),
                                SongVersion.last_validated_at < stale_cutoff,
                            ),
                        )
                        .order_by(SongVersion.play_count.desc(), SongVersion.last_validated_at.asc())
                        .limit(remaining_slots)
                    )
                    .scalars()
                    .all()
                )
                for vid in more:
                    if vid not in candidate_vids:
                        candidate_vids.append(vid)

            if candidate_vids:
                res = self.fetch_videos_batch(db, candidate_vids, is_validation=True)
                job.checked_count = len(candidate_vids)
                job.updated_count = len(res["found"])
                job.unavailable_count = len(res["missing"]) + sum(
                    1
                    for v in res["found"].values()
                    if not v.embeddable or v.availability_status != "available"
                )
                job.error_count = res["errors"]

            job.status = "completed"
            job.completed_at = utcnow()
            db.flush()
            return job
        finally:
            _validation_job_lock.release()

    @staticmethod
    def _version_to_search_item(v: SongVersion) -> dict[str, Any]:
        return {
            "song_id": v.song_id,
            "video_id": v.youtube_video_id,
            "title": v.youtube_title,
            "display_title": v.youtube_title,
            "artist": v.youtube_channel_title or "",
            "channel_title": v.youtube_channel_title or "",
            "duration_seconds": v.duration_seconds,
            "duration_formatted": format_duration(v.duration_seconds),
            "thumbnail_url": v.thumbnail_reference
            or f"https://i.ytimg.com/vi/{v.youtube_video_id}/hqdefault.jpg",
            "version_type": v.version_type,
            "version_label": serialize_version(v)["version_label"],
            "versions": [serialize_version(v)],
            "versions_count": 1,
        }


# Backward-compatible helpers used by existing routes & tests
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
    """Upsert into both catalog (Song + SongVersion) and legacy SongReference."""
    upsert_catalog_entry(
        db,
        youtube_video_id=video_id,
        youtube_title=title,
        title=title,
        artist=artist or "",
        genre=genre,
        duration_seconds=duration_seconds,
        thumbnail_reference=thumbnail_url,
        youtube_channel_title=channel_title,
        embeddable=is_embeddable,
        availability_status="available" if is_embeddable else "unavailable",
        metadata_source="curated",
        validated_now=True,
    )
    ref = db.get(SongReference, video_id)
    assert ref is not None
    return ref


def resolve_video_reference(db: Session, raw_input: str, cfg: Config) -> SongReference | None:
    """Resolve a direct YouTube link or video ID (never consumes search.list quota!)."""
    video_id = extract_youtube_video_id(raw_input)
    if not video_id:
        return None
    svc = YouTubeService(cfg)
    ver = db.execute(
        select(SongVersion).where(SongVersion.youtube_video_id == video_id)
    ).scalar_one_or_none()
    if ver is not None:
        val = svc.validate_for_enqueue(db, video_id)
        ref = db.get(SongReference, video_id)
        if ref is not None:
            return ref

    # Direct link not yet in catalog -> use videos.list (1 unit, NOT search.list!)
    if cfg.youtube_api_key:
        res = svc.fetch_videos_batch(db, [video_id], source="user_link", curation_status="pending")
        if video_id in res["found"]:
            return db.get(SongReference, video_id)

    # Safe official oEmbed fallback when API key is not configured
    try:
        oembed = requests.get(
            "https://www.youtube.com/oembed",
            params={"url": f"https://www.youtube.com/watch?v={video_id}", "format": "json"},
            timeout=6,
        )
        if oembed.status_code == 200:
            payload = oembed.json()
            upsert_catalog_entry(
                db,
                youtube_video_id=video_id,
                youtube_title=payload.get("title", f"YouTube {video_id}"),
                youtube_channel_title=payload.get("author_name"),
                thumbnail_reference=payload.get(
                    "thumbnail_url", f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
                ),
                metadata_source="oembed",
                curation_status="pending",
                validated_now=False,
            )
            return db.get(SongReference, video_id)
    except Exception:
        pass

    upsert_catalog_entry(
        db,
        youtube_video_id=video_id,
        youtube_title=f"Vídeo YouTube ({video_id})",
        metadata_source="user_link",
        curation_status="pending",
        validated_now=False,
    )
    return db.get(SongReference, video_id)


def mark_video_playback_failure(db: Session, video_id: str, error_code: int) -> dict[str, Any]:
    """Handle YouTube IFrame error: distinguish permanent vs temporary/regional and return alternatives."""
    record_quota_usage(db, playback_errors=1)
    ver = db.execute(
        select(SongVersion).where(SongVersion.youtube_video_id == video_id)
    ).scalar_one_or_none()
    alternatives: list[dict[str, Any]] = []

    if ver is not None:
        ver.playback_error_count += 1
        # Codes 100 (not found/removed), 101/150 (embed disabled by owner)
        if error_code in (100, 101, 150):
            # Mark temporarily_unavailable on first error (avoid global block for regional restriction),
            # and unavailable after repeated confirmed failures or code 100
            if error_code == 100 or ver.playback_error_count >= 2:
                ver.embeddable = False
                ver.availability_status = "unavailable"
                ref = db.get(SongReference, video_id)
                if ref:
                    ref.is_embeddable = False
            else:
                ver.availability_status = "temporarily_unavailable"
                # Force re-validation on next attempt
                ver.last_validated_at = None
        ver.updated_at = utcnow()
        alternatives = get_alternative_versions(db, ver.song_id, exclude_video_id=video_id)
    elif error_code in (100, 101, 150):
        ref = db.get(SongReference, video_id)
        if ref:
            ref.is_embeddable = False

    db.flush()
    return {
        "video_id": video_id,
        "error_code": error_code,
        "alternatives": alternatives,
    }


def mark_video_unembeddable(db: Session, video_id: str) -> None:
    """Legacy wrapper for permanent unembeddable marking."""
    mark_video_playback_failure(db, video_id, 100)
