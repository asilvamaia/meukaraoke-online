"""Platform administration panel (strictly separated from party host controls)."""

from __future__ import annotations

import datetime
import hmac
import json
import logging
import secrets
from collections import deque

import psutil
from flask import (
    Blueprint,
    Response,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from sqlalchemy import delete, func, select
from sqlalchemy.orm import selectinload

from pikaraoke import VERSION
from pikaraoke.db import check_db_health, session_scope
from pikaraoke.lib.branding import APP_NAME
from pikaraoke.models import (
    CatalogImport,
    Favorite,
    Participant,
    PlayHistory,
    QueueItem,
    Room,
    Song,
    SongReference,
    SongVersion,
    ValidationJob,
    utcnow,
)
from pikaraoke.routes.socket_events import broadcast_to_room, get_connected_socket_count
from pikaraoke.security import (
    extract_youtube_video_id,
    get_client_ip,
    sanitize_text,
    session_cookie_name,
    set_secure_cookie,
    tv_cookie_name,
)
from pikaraoke.services.catalog_service import (
    GENRE_DEFINITIONS,
    VERSION_TYPE_LABELS,
    export_catalog_json,
    find_duplicate_groups,
    get_catalog_metrics,
    get_saved_sources,
    import_csv_or_json,
    merge_songs,
    normalize_search_text,
    upsert_catalog_entry,
)
from pikaraoke.services.room_service import (
    build_room_snapshot,
    close_room,
    ensure_fixed_test_room,
    is_fixed_test_room,
    open_fixed_test_room_host_session,
    open_fixed_test_room_tv_session,
    reset_fixed_test_room,
)
from pikaraoke.services.youtube_service import YouTubeService, get_quota_status

bp = Blueprint("platform_admin", __name__, url_prefix="/plataforma")

# Sanitized in-memory ring buffer of recent technical logs (never exposes tokens/cookies)
_LOG_RING: deque[str] = deque(maxlen=80)


class RingBufferHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            # Redact anything resembling tokens/keys
            for secret_key in ("token", "key", "password", "cookie"):
                if secret_key in msg.lower():
                    msg = "[redacted sensitive log entry]"
                    break
            _LOG_RING.append(msg[:300])
        except Exception:
            pass


def _is_platform_admin() -> bool:
    cfg = current_app.config["APP_CONFIG"]
    if not cfg.platform_admin_password:
        return False
    return bool(session.get("mko_platform_admin") is True)


@bp.route("/", methods=["GET"])
def dashboard():
    cfg = current_app.config["APP_CONFIG"]
    if not _is_platform_admin():
        return render_template(
            "platform_admin.html",
            site_title=APP_NAME,
            authenticated=False,
            configured=bool(cfg.platform_admin_password),
        )

    if "mko_platform_csrf" not in session:
        session["mko_platform_csrf"] = secrets.token_urlsafe(24)

    with session_scope() as db:
        from pikaraoke.services.room_service import (
            derive_fixed_test_host_code,
            derive_fixed_test_tv_pin,
        )
        from pikaraoke.security import sanitize_room_code

        fixed_code = sanitize_room_code(cfg.fixed_test_room_code) or "TESTE1"
        fixed_name = (cfg.fixed_test_room_name or "Sala Fixa de Testes")[:80]
        fixed_room = db.execute(select(Room).where(Room.code == fixed_code)).scalar_one_or_none()
        fixed_is_active = bool(fixed_room and fixed_room.status == "active")
        if fixed_room is not None:
            fixed_participants = db.execute(
                select(func.count(Participant.id)).where(
                    Participant.room_id == fixed_room.id,
                    Participant.is_banned.is_(False),
                )
            ).scalar_one()
            fixed_queue = db.execute(
                select(func.count(QueueItem.id)).where(
                    QueueItem.room_id == fixed_room.id,
                    QueueItem.status == "queued",
                )
            ).scalar_one()
        else:
            fixed_participants = 0
            fixed_queue = 0
        fixed_room_id = fixed_room.id if fixed_room is not None else None
        base_url = cfg.public_base_url or request.url_root.rstrip("/")
        fixed_test_room = {
            "id": fixed_room_id,
            "code": fixed_code,
            "name": fixed_name,
            "tv_pin": derive_fixed_test_tv_pin(cfg),
            "host_code": derive_fixed_test_host_code(cfg),
            "join_url": f"{base_url}/festa/{fixed_code}",
            "tv_connect_url": f"{base_url}/tv?codigo={fixed_code}",
            "tv_url": f"{base_url}/tv/{fixed_code}",
            "participants_count": int(fixed_participants),
            "queue_count": int(fixed_queue),
            "is_active": fixed_is_active,
        }

        active_rooms = (
            db.execute(
                select(Room)
                .where(Room.status == "active", Room.code != fixed_code)
                .order_by(Room.last_activity_at.desc())
                .limit(100)
            )
            .scalars()
            .all()
        )
        total_participants = db.execute(
            select(func.count(Participant.id))
            .join(Room, Room.id == Participant.room_id)
            .where(
                Room.status == "active",
                Room.code != fixed_code,
                Participant.is_banned.is_(False),
            )
        ).scalar_one()
        total_songs_played = db.execute(
            select(func.count(PlayHistory.id))
            .join(Room, Room.id == PlayHistory.room_id)
            .where(Room.code != fixed_code)
        ).scalar_one()
        catalog_count = db.execute(select(func.count(SongReference.video_id))).scalar_one()
        quota_data = get_quota_status(db, cfg)
        catalog_metrics = get_catalog_metrics(db)
        saved_sources = get_saved_sources(db, cfg.catalog_auto_sync_days)
        recent_imports = (
            db.execute(select(CatalogImport).order_by(CatalogImport.created_at.desc()).limit(10))
            .scalars()
            .all()
        )
        recent_jobs = (
            db.execute(select(ValidationJob).order_by(ValidationJob.started_at.desc()).limit(10))
            .scalars()
            .all()
        )
        pending_songs = (
            db.execute(
                select(Song)
                .options(selectinload(Song.versions))
                .where(Song.curation_status == "pending")
                .order_by(Song.created_at.desc())
                .limit(25)
            )
            .scalars()
            .all()
        )
        recent_songs = (
            db.execute(
                select(Song)
                .options(selectinload(Song.versions))
                .order_by(Song.updated_at.desc())
                .limit(30)
            )
            .scalars()
            .all()
        )
        rooms_list = [
            {
                "id": r.id,
                "code": r.code,
                "name": r.name,
                "created_at": _fmt_brt(r.created_at, "%d/%m %H:%M"),
                "last_activity": _fmt_brt(r.last_activity_at, "%d/%m %H:%M"),
                "expires_at": "Nunca expira" if is_fixed_test_room(r, cfg) else _fmt_brt(r.expires_at, "%d/%m %H:%M"),
                "is_locked": r.is_locked,
                "is_fixed_test": is_fixed_test_room(r, cfg),
            }
            for r in active_rooms
        ]
        imports_list = [
            {
                "id": im.id,
                "source_type": im.source_type,
                "source_ref": im.source_ref,
                "status": im.status,
                "total_found": im.total_found,
                "imported_count": im.imported_count,
                "duplicate_count": im.duplicate_count,
                "unavailable_count": im.unavailable_count,
                "incompatible_count": im.incompatible_count,
                "error_count": im.error_count,
                "can_resume": bool(im.status == "paused" and im.next_page_token),
            }
            for im in recent_imports
        ]
        jobs_list = [
            {
                "id": j.id,
                "trigger": j.trigger,
                "status": j.status,
                "checked_count": j.checked_count,
                "updated_count": j.updated_count,
                "unavailable_count": j.unavailable_count,
                "error_count": j.error_count,
                "started_at": j.started_at.strftime("%d/%m %H:%M"),
            }
            for j in recent_jobs
        ]
        pending_list = [
            {
                "id": s.id,
                "title": s.title,
                "artist": s.artist,
                "genre": s.genre or "",
                "versions_count": len(s.versions),
            }
            for s in pending_songs
        ]
        songs_list = [
            {
                "id": s.id,
                "title": s.title,
                "artist": s.artist,
                "genre": s.genre or "",
                "language": s.language,
                "curation_status": s.curation_status,
                "versions": [
                    {
                        "id": v.id,
                        "video_id": v.youtube_video_id,
                        "version_type": v.version_type,
                        "availability_status": v.availability_status,
                    }
                    for v in s.versions
                ],
            }
            for s in recent_songs
        ]

    proc = psutil.Process()
    mem_mb = round(proc.memory_info().rss / (1024 * 1024), 1)
    cpu_pct = psutil.cpu_percent(interval=None)

    metrics = {
        "version": VERSION,
        "active_rooms": len(rooms_list),
        "active_participants": total_participants,
        "ws_connections": get_connected_socket_count(),
        "total_songs_played": total_songs_played,
        "catalog_count": catalog_count,
        "db_healthy": check_db_health(),
        "memory_mb": mem_mb,
        "cpu_percent": cpu_pct,
        "room_idle_timeout_min": cfg.room_idle_timeout // 60,
        "max_room_participants": cfg.max_room_participants,
        "quota": quota_data,
        "catalog": catalog_metrics,
    }

    return render_template(
        "platform_admin.html",
        site_title=APP_NAME,
        authenticated=True,
        configured=True,
        metrics=metrics,
        fixed_test_room=fixed_test_room,
        rooms=rooms_list,
        imports=imports_list,
        validation_jobs=jobs_list,
        pending_songs=pending_list,
        catalog_songs=songs_list,
        saved_sources=saved_sources,
        auto_sync_days=cfg.catalog_auto_sync_days,
        genres=GENRE_DEFINITIONS,
        version_types=VERSION_TYPE_LABELS,
        logs=list(_LOG_RING)[-40:],
        csrf_token=session["mko_platform_csrf"],
    )


@bp.route("/login", methods=["POST"])
def login():
    cfg = current_app.config["APP_CONFIG"]
    if not cfg.platform_admin_password:
        return (
            render_template(
                "platform_admin.html",
                site_title=APP_NAME,
                authenticated=False,
                configured=False,
                error="PLATFORM_ADMIN_PASSWORD não configurada no servidor.",
            ),
            503,
        )

    limiter = current_app.config["RATE_LIMITER"]
    if not limiter.allow(f"plat_login:{get_client_ip()}", limit=5, window_seconds=900):
        return (
            render_template(
                "platform_admin.html",
                site_title=APP_NAME,
                authenticated=False,
                configured=True,
                error="Muitas tentativas de login. Aguarde 15 minutos.",
            ),
            429,
        )

    submitted = request.form.get("password", "")
    if hmac.compare_digest(submitted, cfg.platform_admin_password):
        session["mko_platform_admin"] = True
        session["mko_platform_csrf"] = secrets.token_urlsafe(24)
        return redirect(url_for("platform_admin.dashboard"))

    return (
        render_template(
            "platform_admin.html",
            site_title=APP_NAME,
            authenticated=False,
            configured=True,
            error="Credencial inválida.",
        ),
        401,
    )


@bp.route("/logout", methods=["POST"])
def logout():
    err = _check_admin_and_csrf()
    if err:
        return err
    session.pop("mko_platform_admin", None)
    session.pop("mko_platform_csrf", None)
    return redirect(url_for("platform_admin.dashboard"))


_BRT_OFFSET = datetime.timedelta(hours=-3)


def _fmt_brt(dt: datetime.datetime | None, fmt: str = "%d/%m %H:%M:%S") -> str:
    """Format a UTC datetime in Brazil time (UTC-3)."""
    if dt is None:
        return "—"
    if dt.tzinfo is not None:
        dt = dt.astimezone(datetime.timezone(_BRT_OFFSET))
    else:
        dt = dt + _BRT_OFFSET
    return dt.strftime(fmt)


def _format_idle_duration(seconds: int) -> str:
    """Format an idle duration in seconds as a concise PT-BR human string."""
    sec = max(0, int(seconds))
    if sec < 60:
        return f"{sec}s"
    mins, rem_s = divmod(sec, 60)
    if mins < 60:
        return f"{mins} min"
    hours, rem_m = divmod(mins, 60)
    if hours < 24:
        return f"{hours}h {rem_m}min" if rem_m else f"{hours}h"
    days, rem_h = divmod(hours, 24)
    return f"{days}d {rem_h}h" if rem_h else f"{days}d"


@bp.route("/rooms/<room_id>/details", methods=["GET"])
def room_details(room_id: str):
    """Return participants, played songs, and inactivity duration for an active room."""
    if not _is_platform_admin():
        return jsonify({"ok": False, "error": "Não autorizado."}), 401
    now = utcnow()
    with session_scope() as db:
        room = db.get(Room, room_id)
        if room is None:
            return jsonify({"ok": False, "error": "Sala não encontrada."}), 404

        participants = (
            db.execute(
                select(Participant)
                .where(Participant.room_id == room.id)
                .order_by(Participant.joined_at.asc())
            )
            .scalars()
            .all()
        )
        history = (
            db.execute(
                select(PlayHistory)
                .where(PlayHistory.room_id == room.id)
                .order_by(PlayHistory.played_at.desc())
                .limit(200)
            )
            .scalars()
            .all()
        )
        queue_count = db.execute(
            select(func.count(QueueItem.id)).where(
                QueueItem.room_id == room.id,
                QueueItem.status.in_(("queued", "playing")),
            )
        ).scalar_one()

        room_idle_s = int((now - (room.last_activity_at or room.created_at)).total_seconds())

        participants_data = []
        for p in participants:
            p_idle_s = int((now - (p.last_seen_at or p.joined_at)).total_seconds())
            participants_data.append(
                {
                    "nickname": p.nickname,
                    "role": p.role,
                    "is_banned": bool(p.is_banned),
                    "joined_at": _fmt_brt(p.joined_at),
                    "last_seen_at": _fmt_brt(p.last_seen_at),
                    "idle_seconds": max(0, p_idle_s),
                    "idle_human": _format_idle_duration(p_idle_s),
                }
            )

        played_data = [
            {
                "title": h.title,
                "singer_name": h.singer_name,
                "duet_partner_name": h.duet_partner_name,
                "end_reason": h.end_reason,
                "played_at": _fmt_brt(h.played_at),
            }
            for h in history
        ]

        return jsonify(
            {
                "ok": True,
                "room": {
                    "id": room.id,
                    "code": room.code,
                    "name": room.name,
                    "status": room.status,
                    "is_locked": bool(room.is_locked),
                    "created_at": _fmt_brt(room.created_at),
                    "last_activity_at": _fmt_brt(room.last_activity_at),
                    "expires_at": _fmt_brt(room.expires_at),
                    "idle_seconds": max(0, room_idle_s),
                    "idle_human": _format_idle_duration(room_idle_s),
                    "queue_count": int(queue_count),
                },
                "participants": participants_data,
                "played_songs": played_data,
            }
        )


@bp.route("/rooms/<room_id>/terminate", methods=["POST"])
def terminate_room(room_id: str):
    if not _is_platform_admin():
        return jsonify({"ok": False, "error": "Não autorizado."}), 401
    token = request.form.get("csrf_token", "") or request.headers.get("X-CSRF-Token", "")
    if not token or not hmac.compare_digest(token, session.get("mko_platform_csrf", "")):
        return jsonify({"ok": False, "error": "CSRF inválido."}), 403
    cfg = current_app.config["APP_CONFIG"]
    with session_scope() as db:
        room = db.get(Room, room_id)
        if room is not None and room.status == "active":
            if is_fixed_test_room(room, cfg):
                reset_fixed_test_room(db, cfg)
                socketio = current_app.config.get("SOCKETIO")
                if socketio:
                    broadcast_to_room(
                        socketio,
                        room.id,
                        "room_snapshot",
                        build_room_snapshot(db, room, None),
                    )
            else:
                close_room(db, room)
                socketio = current_app.config.get("SOCKETIO")
                if socketio:
                    broadcast_to_room(
                        socketio,
                        room.id,
                        "room_closed",
                        {"message": "Esta sala foi encerrada pela administração da plataforma."},
                    )
    return redirect(url_for("platform_admin.dashboard"))


@bp.route("/test-room/toggle", methods=["POST"])
def toggle_fixed_test():
    err = _check_admin_and_csrf()
    if err:
        return err
    from pikaraoke.models import PlaybackState
    from pikaraoke.security import sanitize_room_code

    cfg = current_app.config["APP_CONFIG"]
    fixed_code = sanitize_room_code(cfg.fixed_test_room_code) or "TESTE1"
    action = str(request.form.get("action", "")).strip().lower()
    with session_scope() as db:
        room = db.execute(select(Room).where(Room.code == fixed_code)).scalar_one_or_none()
        if action == "disable" or (not action and room is not None and room.status == "active"):
            if room is not None:
                room.status = "closed"
                room.closed_at = utcnow()
                state = db.get(PlaybackState, room.id)
                if state is not None:
                    state.is_playing = False
                    state.is_paused = False
                    state.video_id = None
                    state.title = None
                    state.singer_name = None
                socketio = current_app.config.get("SOCKETIO")
                if socketio:
                    broadcast_to_room(
                        socketio,
                        room.id,
                        "room_snapshot",
                        build_room_snapshot(db, room, None),
                    )
        else:
            ensure_fixed_test_room(db, cfg)
    return redirect(url_for("platform_admin.dashboard"))


@bp.route("/test-room/open-host", methods=["POST"])
def open_fixed_test_host():
    err = _check_admin_and_csrf()
    if err:
        return err
    cfg = current_app.config["APP_CONFIG"]
    with session_scope() as db:
        info = open_fixed_test_room_host_session(db, cfg)
        code = info["code"]
        session_token = info["session_token"]
        host_code = info["host_code"]
    resp = redirect(url_for("rooms.room_view", code=code))
    set_secure_cookie(resp, session_cookie_name(code), session_token, cfg.session_ttl_seconds)
    set_secure_cookie(resp, f"mko_rec_{code}", host_code, cfg.session_ttl_seconds)
    return resp


@bp.route("/test-room/open-tv", methods=["POST"])
def open_fixed_test_tv():
    err = _check_admin_and_csrf()
    if err:
        return err
    cfg = current_app.config["APP_CONFIG"]
    with session_scope() as db:
        info = open_fixed_test_room_tv_session(db, cfg)
        code = info["code"]
        tv_token = info["tv_token"]
    resp = redirect(url_for("rooms.tv_view", code=code))
    set_secure_cookie(resp, tv_cookie_name(code), tv_token, cfg.session_ttl_seconds)
    return resp


@bp.route("/test-room/reset", methods=["POST"])
def reset_fixed_test():
    err = _check_admin_and_csrf()
    if err:
        return err
    cfg = current_app.config["APP_CONFIG"]
    with session_scope() as db:
        info = reset_fixed_test_room(db, cfg)
        room = info["room"]
        socketio = current_app.config.get("SOCKETIO")
        if socketio:
            broadcast_to_room(
                socketio,
                room.id,
                "room_snapshot",
                build_room_snapshot(db, room, None),
            )
    return redirect(url_for("platform_admin.dashboard"))


def _check_admin_and_csrf() -> tuple[Response, int] | None:
    if not _is_platform_admin():
        return jsonify({"ok": False, "error": "Não autorizado."}), 401
    token = request.form.get("csrf_token", "") or request.headers.get("X-CSRF-Token", "")
    if not token and request.is_json:
        token = str((request.get_json(silent=True) or {}).get("csrf_token", ""))
    if not token or not hmac.compare_digest(token, session.get("mko_platform_csrf", "")):
        return jsonify({"ok": False, "error": "CSRF inválido."}), 403
    return None


@bp.route("/catalogo/adicionar", methods=["POST"])
def catalog_add():
    err = _check_admin_and_csrf()
    if err:
        return err
    cfg = current_app.config["APP_CONFIG"]
    data = request.get_json(silent=True) if request.is_json else request.form
    vid = extract_youtube_video_id((data or {}).get("youtube_url") or (data or {}).get("youtube_video_id"))
    if not vid:
        return jsonify({"ok": False, "error": "Link ou ID do YouTube inválido."}), 400
    title = sanitize_text((data or {}).get("title"), 200) or f"Vídeo {vid}"
    artist = sanitize_text((data or {}).get("artist"), 120)
    genre = sanitize_text((data or {}).get("genre"), 60) or None
    language = sanitize_text((data or {}).get("language"), 16) or "pt-BR"
    version_type = sanitize_text((data or {}).get("version_type"), 32) or "karaoke_instrumental"
    with session_scope() as db:
        song, ver, created = upsert_catalog_entry(
            db,
            youtube_video_id=vid,
            youtube_title=f"{title} - {artist}".strip(" -"),
            title=title,
            artist=artist,
            genre=genre,
            language=language,
            version_type=version_type,
            metadata_source="curated",
            curation_status="approved",
            max_age_days=cfg.catalog_metadata_max_age_days,
            validated_now=True,
        )
        song_id, ver_id = song.id, ver.id
    if request.is_json:
        return jsonify({"ok": True, "song_id": song_id, "version_id": ver_id, "created": created})
    return redirect(url_for("platform_admin.dashboard") + "#catalogo")


@bp.route("/catalogo/editar/<song_id>", methods=["POST"])
def catalog_edit(song_id: str):
    err = _check_admin_and_csrf()
    if err:
        return err
    data = request.get_json(silent=True) if request.is_json else request.form
    with session_scope() as db:
        song = db.get(Song, song_id)
        if song is None:
            return jsonify({"ok": False, "error": "Música não encontrada."}), 404
        if (data or {}).get("title"):
            song.title = sanitize_text(data["title"], 200)
            song.normalized_title = normalize_search_text(song.title)
        if "artist" in (data or {}):
            song.artist = sanitize_text(data["artist"], 120)
            song.normalized_artist = normalize_search_text(song.artist)
        if "genre" in (data or {}):
            song.genre = sanitize_text(data["genre"], 60) or None
        if "language" in (data or {}):
            song.language = sanitize_text(data["language"], 16) or "pt-BR"
        if (data or {}).get("curation_status") in ("approved", "pending", "blocked"):
            song.curation_status = data["curation_status"]
        song.search_text = normalize_search_text(f"{song.title} {song.artist} {song.genre or ''}")
        song.updated_at = utcnow()
    if request.is_json:
        return jsonify({"ok": True})
    if (data or {}).get("return_to") == "catalog":
        ret_status = str((data or {}).get("status", "all")).strip().lower()
        ret_q = str((data or {}).get("q", "")).strip()
        try:
            ret_page = max(1, int((data or {}).get("page", 1)))
        except (TypeError, ValueError):
            ret_page = 1
        return redirect(
            url_for("platform_admin.catalog_list", status=ret_status, q=ret_q, page=ret_page)
        )
    return redirect(url_for("platform_admin.dashboard") + "#catalogo")


@bp.route("/catalogo/mesclar", methods=["POST"])
def catalog_merge():
    err = _check_admin_and_csrf()
    if err:
        return err
    data = request.get_json(silent=True) if request.is_json else request.form
    src = str((data or {}).get("source_song_id", "")).strip()
    dst = str((data or {}).get("target_song_id", "")).strip()
    with session_scope() as db:
        ok = merge_songs(db, src, dst)
    if request.is_json:
        return jsonify({"ok": ok}), (200 if ok else 400)
    return redirect(url_for("platform_admin.dashboard") + "#catalogo")


@bp.route("/catalogo/bloquear-versao/<version_id>", methods=["POST"])
def catalog_block_version(version_id: str):
    err = _check_admin_and_csrf()
    if err:
        return err
    with session_scope() as db:
        ver = db.get(SongVersion, version_id)
        if ver is not None:
            ver.availability_status = "blocked"
            ver.embeddable = False
            ver.updated_at = utcnow()
            ref = db.get(SongReference, ver.youtube_video_id)
            if ref:
                ref.is_embeddable = False
    if request.is_json:
        return jsonify({"ok": True})
    if (data or {}).get("return_to") == "catalog":
        ret_status = str((data or {}).get("status", "all")).strip().lower()
        ret_q = str((data or {}).get("q", "")).strip()
        try:
            ret_page = max(1, int((data or {}).get("page", 1)))
        except (TypeError, ValueError):
            ret_page = 1
        return redirect(
            url_for("platform_admin.catalog_list", status=ret_status, q=ret_q, page=ret_page)
        )
    return redirect(url_for("platform_admin.dashboard") + "#catalogo")


@bp.route("/catalogo/importar-playlist", methods=["POST"])
def catalog_import_playlist():
    err = _check_admin_and_csrf()
    if err:
        return err
    cfg = current_app.config["APP_CONFIG"]
    data = request.get_json(silent=True) if request.is_json else request.form
    url = str((data or {}).get("playlist_url", "")).strip()
    genre = sanitize_text((data or {}).get("genre"), 60) or None
    existing_id = str((data or {}).get("import_id", "")).strip() or None
    def_artist = sanitize_text((data or {}).get("default_artist"), 120)
    strip_prefixes = sanitize_text((data or {}).get("strip_prefixes"), 300)
    strip_suffixes = sanitize_text((data or {}).get("strip_suffixes"), 300)
    with session_scope() as db:
        if url and (def_artist or strip_prefixes or strip_suffixes):
            from pikaraoke.models import NormalizationRule

            rule = db.execute(
                select(NormalizationRule).where(NormalizationRule.source_ref == url[:500])
            ).scalar_one_or_none()
            if rule is None:
                rule = NormalizationRule(
                    source_ref=url[:500],
                    default_artist=def_artist,
                    default_genre=genre or "",
                    strip_prefixes=strip_prefixes,
                    strip_suffixes=strip_suffixes,
                )
                db.add(rule)
            else:
                if def_artist:
                    rule.default_artist = def_artist
                if genre:
                    rule.default_genre = genre
                if strip_prefixes:
                    rule.strip_prefixes = strip_prefixes
                if strip_suffixes:
                    rule.strip_suffixes = strip_suffixes
                rule.updated_at = utcnow()
            db.flush()
        imp = YouTubeService(cfg).import_playlist(
            db, url, genre=genre, max_pages=2, existing_import_id=existing_id
        )
        res = {
            "ok": imp.status in ("completed", "paused"),
            "import_id": imp.id,
            "status": imp.status,
            "total_found": imp.total_found,
            "imported_count": imp.imported_count,
            "duplicate_count": imp.duplicate_count,
            "unavailable_count": imp.unavailable_count,
            "incompatible_count": imp.incompatible_count,
            "error_count": imp.error_count,
        }
    if request.is_json:
        return jsonify(res)
    return redirect(url_for("platform_admin.dashboard") + "#catalogo")


@bp.route("/catalogo/importar-canal", methods=["POST"])
def catalog_import_channel():
    err = _check_admin_and_csrf()
    if err:
        return err
    cfg = current_app.config["APP_CONFIG"]
    data = request.get_json(silent=True) if request.is_json else request.form
    url = str((data or {}).get("channel_url", "")).strip()
    genre = sanitize_text((data or {}).get("genre"), 60) or None
    try:
        top_n = max(1, min(500, int((data or {}).get("top_n", 50))))
    except (TypeError, ValueError):
        top_n = 50
    try:
        scan_limit = max(top_n, min(1000, int((data or {}).get("scan_limit", 500))))
    except (TypeError, ValueError):
        scan_limit = 250
    with session_scope() as db:
        imp = YouTubeService(cfg).import_channel_popular(
            db, url, top_n=top_n, scan_limit=scan_limit, genre=genre
        )
        res = {
            "ok": imp.status == "completed",
            "import_id": imp.id,
            "status": imp.status,
            "total_found": imp.total_found,
            "imported_count": imp.imported_count,
            "duplicate_count": imp.duplicate_count,
            "incompatible_count": imp.incompatible_count,
            "error_count": imp.error_count,
            "notes": imp.notes,
        }
    if request.is_json:
        return jsonify(res)
    return redirect(url_for("platform_admin.dashboard") + "#catalogo")


@bp.route("/catalogo/importar-arquivo", methods=["POST"])
def catalog_import_file():
    err = _check_admin_and_csrf()
    if err:
        return err
    cfg = current_app.config["APP_CONFIG"]
    fmt = str(request.form.get("format", "csv")).strip().lower()
    if fmt not in ("csv", "json"):
        fmt = "csv"
    raw_content = request.form.get("content", "")
    uploaded_name = ""
    if not raw_content and "file" in request.files:
        fobj = request.files["file"]
        uploaded_name = (fobj.filename or "").lower()
        raw_content = fobj.read().decode("utf-8", errors="ignore")
    # Auto-detect JSON even if the user left the format dropdown on CSV
    if uploaded_name.endswith(".json") or raw_content.lstrip().startswith(("[", "{")):
        fmt = "json"
    with session_scope() as db:
        imp = import_csv_or_json(db, raw_content, fmt, cfg)
        res = {
            "ok": imp.status == "completed",
            "import_id": imp.id,
            "imported_count": imp.imported_count,
            "duplicate_count": imp.duplicate_count,
            "incompatible_count": imp.incompatible_count,
            "error_count": imp.error_count,
        }
    if request.is_json:
        return jsonify(res)
    return redirect(url_for("platform_admin.dashboard") + "#catalogo")


@bp.route("/catalogo/validar-lote", methods=["POST"])
def catalog_validate_batch():
    err = _check_admin_and_csrf()
    if err:
        return err
    cfg = current_app.config["APP_CONFIG"]
    with session_scope() as db:
        job = YouTubeService(cfg).run_validation_batch(
            db, trigger="manual", max_videos=cfg.catalog_validation_batch_size
        )
        res = {
            "ok": job is not None,
            "checked": job.checked_count if job else 0,
            "updated": job.updated_count if job else 0,
            "unavailable": job.unavailable_count if job else 0,
        }
    if request.is_json:
        return jsonify(res)
    return redirect(url_for("platform_admin.dashboard") + "#catalogo")


@bp.route("/catalogo/sincronizar-fonte", methods=["POST"])
def catalog_sync_source():
    """Manually re-sync a saved YouTube playlist or channel source (deduplicating existing songs)."""
    err = _check_admin_and_csrf()
    if err:
        return err
    cfg = current_app.config["APP_CONFIG"]
    source_type = str(request.form.get("source_type", "")).strip()
    source_ref = str(request.form.get("source_ref", "")).strip()
    if source_type not in ("playlist", "channel_popular") or not source_ref.startswith(("http://", "https://")):
        return jsonify({"ok": False, "error": "Fonte inválida."}), 400
    with session_scope() as db:
        yt = YouTubeService(cfg)
        if source_type == "playlist":
            imp = yt.import_playlist(db, source_ref)
        else:
            imp = yt.import_channel_popular(db, source_ref, top_n=500, scan_limit=1000)
        res = {
            "ok": imp.status == "completed",
            "imported_count": imp.imported_count,
            "duplicate_count": imp.duplicate_count,
        }
    if request.is_json:
        return jsonify(res)
    return redirect(url_for("platform_admin.dashboard") + "#fontes-salvas")


@bp.route("/catalogo/exportar", methods=["GET"])
def catalog_export():
    if not _is_platform_admin():
        return jsonify({"ok": False, "error": "Não autorizado."}), 401
    with session_scope() as db:
        payload = export_catalog_json(db)
    resp = Response(
        json.dumps(payload, ensure_ascii=False, indent=2),
        mimetype="application/json; charset=utf-8",
    )
    resp.headers["Content-Disposition"] = 'attachment; filename="catalogo-meukaraoke-online.json"'
    return resp


@bp.route("/catalogo/autocomplete", methods=["GET"])
def catalog_autocomplete():
    """Strict local-only autocomplete for the admin catalog browser (0 YouTube API cost)."""
    if not _is_platform_admin():
        return jsonify({"ok": False, "suggestions": []}), 401

    q = str(request.args.get("q", "")).strip()[:80]
    norm_q = normalize_search_text(q)
    if not norm_q or len(norm_q) < 3:
        return jsonify({"ok": True, "suggestions": []})

    tokens = [t for t in norm_q.split() if len(t) >= 2]
    if not tokens:
        return jsonify({"ok": True, "suggestions": []})

    with session_scope() as db:
        stmt = select(Song)
        for tok in tokens[:4]:
            like_tok = f"%{tok}%"
            stmt = stmt.where(
                Song.normalized_title.ilike(like_tok)
                | Song.normalized_artist.ilike(like_tok)
            )
        rows = db.execute(stmt.limit(50)).scalars().all()

        def _rank(s: Song) -> tuple[int, int, str]:
            nt = s.normalized_title or ""
            na = s.normalized_artist or ""
            if nt.startswith(norm_q):
                tier = 0
            elif norm_q in nt:
                tier = 1
            elif na.startswith(norm_q):
                tier = 2
            else:
                tier = 3
            return (tier, -(s.play_count or 0), nt)

        rows = sorted(rows, key=_rank)
        seen: set[str] = set()
        suggestions = []
        for s in rows:
            key = f"{s.normalized_title}|{s.normalized_artist}"
            if key in seen:
                continue
            seen.add(key)
            suggestions.append(
                {
                    "title": s.title or "",
                    "artist": s.artist or "",
                }
            )
            if len(suggestions) >= 8:
                break
        return jsonify({"ok": True, "suggestions": suggestions})


@bp.route("/catalogo", methods=["GET"])
def catalog_list():
    """Paginated visual browser of the global catalog for platform admins."""
    if not _is_platform_admin():
        return redirect(url_for("platform_admin.dashboard"))

    q = str(request.args.get("q", "")).strip()
    status = str(request.args.get("status", "all")).strip().lower()
    if status not in ("all", "available", "unavailable", "expired", "pending"):
        status = "all"
    try:
        page = max(1, int(request.args.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    per_page = 50
    now = utcnow()

    with session_scope() as db:
        stmt = (
            select(Song)
            .options(selectinload(Song.versions))
            .order_by(Song.updated_at.desc(), Song.title.asc())
        )
        if q:
            norm_q = normalize_search_text(q)
            like_q = f"%{norm_q}%"
            stmt = stmt.where(
                Song.search_text.ilike(like_q)
                | Song.normalized_title.ilike(like_q)
                | Song.normalized_artist.ilike(like_q)
                | Song.versions.any(SongVersion.youtube_video_id.ilike(f"%{q}%"))
            )

        if status == "pending":
            stmt = stmt.where(Song.curation_status.in_(("pending", "pending_review")))
        elif status == "available":
            stmt = stmt.where(
                Song.versions.any(
                    (SongVersion.availability_status == "available")
                    & (SongVersion.embeddable.is_(True))
                )
            )
        elif status == "unavailable":
            stmt = stmt.where(
                Song.versions.any(
                    SongVersion.availability_status.in_(
                        ("unavailable", "removed", "private", "blocked")
                    )
                    | SongVersion.embeddable.is_(False)
                )
            )
        elif status == "expired":
            stmt = stmt.where(
                Song.versions.any(SongVersion.metadata_expires_at < now)
            )

        total = db.execute(
            select(func.count()).select_from(stmt.subquery())
        ).scalar_one()
        total_pages = max(1, (total + per_page - 1) // per_page)
        if page > total_pages:
            page = total_pages
        songs_rows = (
            db.execute(stmt.offset((page - 1) * per_page).limit(per_page))
            .scalars()
            .all()
        )

        items = []
        for s in songs_rows:
            versions = []
            for v in sorted(s.versions, key=lambda x: x.updated_at, reverse=True):
                dur_s = v.duration_seconds or 0
                dur_fmt = f"{dur_s // 60}:{dur_s % 60:02d}" if dur_s > 0 else "—"
                is_expired = bool(v.metadata_expires_at and v.metadata_expires_at < now)
                versions.append(
                    {
                        "id": v.id,
                        "youtube_video_id": v.youtube_video_id,
                        "youtube_title": v.youtube_title,
                        "thumbnail": v.thumbnail_reference
                        or f"https://i.ytimg.com/vi/{v.youtube_video_id}/hqdefault.jpg",
                        "duration": dur_fmt,
                        "version_type_label": VERSION_TYPE_LABELS.get(
                            v.version_type, v.version_type or "Karaokê"
                        ),
                        "availability_status": v.availability_status,
                        "embeddable": v.embeddable,
                        "is_expired": is_expired,
                        "metadata_source": v.metadata_source,
                        "youtube_url": f"https://www.youtube.com/watch?v={v.youtube_video_id}",
                    }
                )
            primary = versions[0] if versions else None
            items.append(
                {
                    "id": s.id,
                    "title": s.title,
                    "artist": s.artist or "Desconhecido",
                    "language": s.language or "pt-BR",
                    "genre": s.genre or "",
                    "curation_status": s.curation_status,
                    "primary": primary,
                    "versions": versions,
                }
            )

        catalog_metrics = get_catalog_metrics(db)

    if "mko_platform_csrf" not in session:
        session["mko_platform_csrf"] = secrets.token_hex(16)
    return render_template(
        "platform_catalog.html",
        site_title=APP_NAME,
        csrf_token=session["mko_platform_csrf"],
        items=items,
        total=total,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
        q=q,
        status=status,
        metrics=catalog_metrics,
    )


@bp.route("/catalogo/excluir/<song_id>", methods=["POST"])
def catalog_delete_song(song_id: str):
    """Permanently delete a song and its versions from the global catalog."""
    err = _check_admin_and_csrf()
    if err:
        return err
    with session_scope() as db:
        song = db.get(Song, song_id)
        if song is not None:
            vids = [v.youtube_video_id for v in song.versions]
            if vids:
                db.execute(delete(QueueItem).where(QueueItem.video_id.in_(vids)))
                db.execute(delete(Favorite).where(Favorite.video_id.in_(vids)))
            db.delete(song)
            db.flush()
            if vids:
                db.execute(delete(SongReference).where(SongReference.video_id.in_(vids)))
    status = request.form.get("status", "all")
    q = request.form.get("q", "")
    page = request.form.get("page", 1)
    return_to = request.form.get("return_to", "")
    if request.is_json:
        return jsonify({"ok": True})
    if return_to == "duplicates":
        return redirect(url_for("platform_admin.catalog_duplicates"))
    return redirect(url_for("platform_admin.catalog_list", status=status, q=q, page=page))


@bp.route("/catalogo/substitutas/<song_id>", methods=["GET"])
def catalog_find_replacements(song_id: str):
    """Search YouTube Data API for available karaoke replacements WITHOUT polluting the catalog."""
    if not _is_platform_admin():
        return jsonify({"ok": False, "error": "Não autorizado."}), 401
    cfg = current_app.config["APP_CONFIG"]
    with session_scope() as db:
        song = db.get(Song, song_id)
        if song is None:
            return jsonify({"ok": False, "error": "Música não encontrada."}), 404
        existing_vids = {v.youtube_video_id for v in song.versions}
        query = f"{song.title} {song.artist or ''} karaoke".strip()
        if not cfg.youtube_api_key:
            return jsonify(
                {
                    "ok": True,
                    "query": query,
                    "quota_warning": "YOUTUBE_API_KEY não configurada no servidor.",
                    "candidates": [],
                }
            )
        from pikaraoke.services.youtube_service import (
            parse_iso8601_duration,
            record_quota_usage,
            try_reserve_search_quota,
        )

        if not try_reserve_search_quota(db, cfg):
            return jsonify(
                {
                    "ok": True,
                    "query": query,
                    "quota_warning": "Cota diária de pesquisas externas no YouTube atingida.",
                    "candidates": [],
                }
            )
        yt = YouTubeService(cfg)
        try:
            search_data = yt._request_json(
                "search",
                {
                    "part": "snippet",
                    "type": "video",
                    "videoEmbeddable": "true",
                    "q": query,
                    "maxResults": 15,
                },
            )
        except Exception as exc:
            logging.error("Replacement search.list failed: %s", exc)
            record_quota_usage(db, api_errors=1)
            return jsonify(
                {
                    "ok": True,
                    "query": query,
                    "quota_warning": "API do YouTube temporariamente indisponível.",
                    "candidates": [],
                }
            )
        video_ids = [
            it["id"]["videoId"]
            for it in search_data.get("items", [])
            if isinstance(it.get("id"), dict)
            and it["id"].get("videoId")
            and it["id"]["videoId"] not in existing_vids
        ]
        if not video_ids:
            return jsonify({"ok": True, "query": query, "quota_warning": None, "candidates": []})
        try:
            vd = yt._request_json(
                "videos",
                {
                    "part": "snippet,contentDetails,status",
                    "id": ",".join(video_ids[:50]),
                },
            )
            record_quota_usage(db, general_units=1)
        except Exception as exc:
            logging.error("Replacement videos.list failed: %s", exc)
            record_quota_usage(db, api_errors=1)
            return jsonify(
                {
                    "ok": True,
                    "query": query,
                    "quota_warning": "Erro ao validar candidatos no YouTube.",
                    "candidates": [],
                }
            )
        title_tokens = [
            tok for tok in normalize_search_text(song.title).split() if len(tok) >= 3
        ]
        karaoke_words = ("karaoke", "playback", "instrumental", "versao karaoke", "sing along")
        candidates = []
        for item in vd.get("items", []):
            vid = item.get("id") or ""
            st = item.get("status", {})
            if st.get("privacyStatus") != "public" or not st.get("embeddable", False):
                continue
            sn = item.get("snippet", {})
            raw_cand_title = (sn.get("title") or "").strip()
            norm_cand = normalize_search_text(raw_cand_title)
            if not any(kw in norm_cand for kw in karaoke_words):
                continue
            if title_tokens and not any(tok in norm_cand for tok in title_tokens):
                continue
            dur_s = parse_iso8601_duration(item.get("contentDetails", {}).get("duration")) or 0
            if dur_s and (dur_s < 45 or dur_s > 720):
                continue
            dur_fmt = f"{dur_s // 60}:{dur_s % 60:02d}" if dur_s > 0 else "—"
            thumbs = sn.get("thumbnails") or {}
            thumb_url = (
                (thumbs.get("medium") or {}).get("url")
                or (thumbs.get("high") or {}).get("url")
                or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
            )
            candidates.append(
                {
                    "youtube_video_id": vid,
                    "title": raw_cand_title or vid,
                    "channel": sn.get("channelTitle") or "",
                    "duration": dur_fmt,
                    "duration_seconds": dur_s,
                    "thumbnail": thumb_url,
                    "youtube_url": f"https://www.youtube.com/watch?v={vid}",
                }
            )
            if len(candidates) >= 8:
                break
    return jsonify(
        {
            "ok": True,
            "query": query,
            "quota_warning": None,
            "candidates": candidates,
        }
    )


@bp.route("/catalogo/substituir/<song_id>", methods=["POST"])
def catalog_replace_song(song_id: str):
    """Replace unavailable version(s) of a song with a newly validated YouTube video."""
    err = _check_admin_and_csrf()
    if err:
        return err
    cfg = current_app.config["APP_CONFIG"]
    data = request.get_json(silent=True) if request.is_json else request.form
    new_vid = extract_youtube_video_id((data or {}).get("youtube_video_id") or (data or {}).get("youtube_url"))
    if not new_vid:
        return jsonify({"ok": False, "error": "ID de vídeo inválido."}), 400
    with session_scope() as db:
        song = db.get(Song, song_id)
        if song is None:
            return jsonify({"ok": False, "error": "Música não encontrada."}), 404
        # Fetch fresh metadata via videos.list
        yt = YouTubeService(cfg)
        batch_res = yt.fetch_videos_batch(db, [new_vid])
        ver_obj = (batch_res or {}).get("found", {}).get(new_vid)
        if ver_obj is not None and not ver_obj.embeddable:
            return jsonify({"ok": False, "error": "Esse vídeo não permite incorporação na TV."}), 400
        old_bad_vids = [
            v.youtube_video_id
            for v in song.versions
            if v.youtube_video_id != new_vid
            and (v.availability_status != "available" or not v.embeddable)
        ]
        # Remove broken versions so the card becomes healthy/available immediately
        for bad_vid in old_bad_vids:
            db.execute(delete(QueueItem).where(QueueItem.video_id == bad_vid))
            db.execute(delete(Favorite).where(Favorite.video_id == bad_vid))
            db.execute(
                delete(SongVersion).where(
                    SongVersion.song_id == song.id,
                    SongVersion.youtube_video_id == bad_vid,
                )
            )
            db.execute(delete(SongReference).where(SongReference.video_id == bad_vid))
        # Ensure the replacement version is linked to this exact song and marked approved
        upsert_catalog_entry(
            db,
            youtube_video_id=new_vid,
            youtube_title=(ver_obj.youtube_title if ver_obj else None)
            or f"{song.title} - {song.artist or ''}".strip(" -"),
            title=song.title,
            artist=song.artist,
            genre=song.genre,
            language=song.language or "pt-BR",
            duration_seconds=ver_obj.duration_seconds if ver_obj else None,
            thumbnail_reference=ver_obj.thumbnail_reference if ver_obj else None,
            youtube_channel_id=ver_obj.youtube_channel_id if ver_obj else None,
            youtube_channel_title=ver_obj.youtube_channel_title if ver_obj else None,
            embeddable=True,
            availability_status="available",
            metadata_source="admin_replace",
            curation_status="approved",
            validated_now=True,
            max_age_days=cfg.catalog_metadata_max_age_days,
        )
        song.curation_status = "approved"
        song.updated_at = utcnow()
    if request.is_json:
        return jsonify({"ok": True})
    status = request.form.get("status", "all")
    q = request.form.get("q", "")
    page = request.form.get("page", 1)
    return redirect(url_for("platform_admin.catalog_list", status=status, q=q, page=page))



@bp.route("/catalogo/duplicatas", methods=["GET"])
def catalog_duplicates():
    """List songs with matching cleaned titles so admins can keep only one version."""
    if not _is_platform_admin():
        return redirect(url_for("platform_admin.dashboard"))
    with session_scope() as db:
        groups = find_duplicate_groups(db)
    total_extra = sum(g["count"] - 1 for g in groups)
    if "mko_platform_csrf" not in session:
        session["mko_platform_csrf"] = secrets.token_hex(16)
    return render_template(
        "platform_duplicates.html",
        site_title=APP_NAME,
        csrf_token=session["mko_platform_csrf"],
        groups=groups,
        total_groups=len(groups),
        total_extra=total_extra,
    )


@bp.route("/catalogo/duplicatas/manter", methods=["POST"])
def catalog_duplicates_keep():
    """Keep one selected song from a duplicate group and delete the other selected IDs."""
    err = _check_admin_and_csrf()
    if err:
        return err
    keep_id = str(request.form.get("keep_song_id", "")).strip()
    delete_ids = [
        str(x).strip()
        for x in request.form.getlist("delete_song_ids")
        if str(x).strip() and str(x).strip() != keep_id
    ]
    if delete_ids:
        with session_scope() as db:
            for sid in delete_ids:
                song = db.get(Song, sid)
                if song is None:
                    continue
                vids = [v.youtube_video_id for v in song.versions]
                if vids:
                    db.execute(delete(QueueItem).where(QueueItem.video_id.in_(vids)))
                    db.execute(delete(Favorite).where(Favorite.video_id.in_(vids)))
                db.delete(song)
                db.flush()
                if vids:
                    db.execute(delete(SongReference).where(SongReference.video_id.in_(vids)))
    return redirect(url_for("platform_admin.catalog_duplicates"))


@bp.route("/catalogo/revalidar/<song_id>", methods=["POST"])
def catalog_revalidate_song(song_id: str):
    """Re-check availability and embeddable status for all versions of a single song (1 API unit)."""
    err = _check_admin_and_csrf()
    if err:
        return err
    cfg = current_app.config["APP_CONFIG"]
    with session_scope() as db:
        song = db.get(Song, song_id)
        if song is None:
            return jsonify({"ok": False, "error": "Música não encontrada."}), 404
        vids = [v.youtube_video_id for v in song.versions]
        if vids:
            yt = YouTubeService(cfg)
            batch_res = yt.fetch_videos_batch(db, vids)
            found = (batch_res or {}).get("found", {})
            now = utcnow()
            for v in song.versions:
                if v.youtube_video_id not in found:
                    v.availability_status = "unavailable"
                    v.embeddable = False
                    v.last_validated_at = now
                    v.updated_at = now
    if request.is_json:
        return jsonify({"ok": True})
    status = request.form.get("status", "all")
    q = request.form.get("q", "")
    page = request.form.get("page", 1)
    return redirect(url_for("platform_admin.catalog_list", status=status, q=q, page=page))


# =====================================================================
# Post-Test Evolution Admin Intelligence Routes (Etapas 1, 4, 5, 6)
# =====================================================================


@bp.route("/inteligencia", methods=["GET"])
def intelligence_dashboard():
    """Unified admin intelligence page: KPIs, Alerts, Unmet Demand, Quality, Feedback, Devices."""
    if not _is_platform_admin():
        return redirect(url_for("platform_admin.dashboard"))
    from pikaraoke.models import AdminAlert, UnmetDemand, UserFeedback
    from pikaraoke.services.evolution_service import build_admin_dashboard_analytics

    cfg = current_app.config["APP_CONFIG"]
    try:
        days = int(request.args.get("days", 7))
    except (TypeError, ValueError):
        days = 7
    if days not in (1, 7, 30, 90):
        days = 7

    with session_scope() as db:
        analytics = build_admin_dashboard_analytics(db, days=days)
        alerts = (
            db.execute(
                select(AdminAlert)
                .where(AdminAlert.resolved_at.is_(None))
                .order_by(AdminAlert.last_seen_at.desc())
                .limit(50)
            )
            .scalars()
            .all()
        )
        demands = (
            db.execute(
                select(UnmetDemand)
                .order_by(UnmetDemand.priority_score.desc(), UnmetDemand.last_requested_at.desc())
                .limit(80)
            )
            .scalars()
            .all()
        )
        quality_versions = (
            db.execute(
                select(SongVersion)
                .where(
                    (SongVersion.quality_score.is_not(None))
                    | (SongVersion.is_preferred.is_(True))
                    | (SongVersion.playback_error_count > 0)
                )
                .order_by(SongVersion.quality_score.asc().nulls_last(), SongVersion.playback_error_count.desc())
                .limit(60)
            )
            .scalars()
            .all()
        )
        feedbacks = (
            db.execute(select(UserFeedback).order_by(UserFeedback.created_at.desc()).limit(60))
            .scalars()
            .all()
        )

        # Rooms created in the last 30 days (with start/end, songs played, and at least 2 participants)
        from datetime import timedelta, timezone
        from pikaraoke.models import PlayHistory

        brt = timezone(timedelta(hours=-3))
        cutoff_30d = utcnow() - timedelta(days=30)

        def _fmt_brt(dt):
            if not dt:
                return None
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(brt).strftime("%d/%m %H:%M")

        recent_room_rows = (
            db.execute(
                select(Room)
                .options(selectinload(Room.participants))
                .where(
                    Room.created_at >= cutoff_30d,
                    Room.code != "TESTE1",
                    ~Room.name.ilike("%sala fixa%"),
                )
                .order_by(Room.created_at.desc())
                .limit(200)
            )
            .scalars()
            .all()
        )
        play_counts_map: dict[str, int] = {}
        if recent_room_rows:
            room_ids = [r.id for r in recent_room_rows]
            for rid, cnt in db.execute(
                select(PlayHistory.room_id, func.count(PlayHistory.id))
                .where(PlayHistory.room_id.in_(room_ids))
                .group_by(PlayHistory.room_id)
            ).all():
                play_counts_map[rid] = int(cnt or 0)

        recent_rooms = []
        for r in recent_room_rows:
            parts_sorted = sorted(
                r.participants or [],
                key=lambda p: (0 if p.role == "host" else 1, p.joined_at or r.created_at),
            )
            names = [p.nickname for p in parts_sorted if (p.nickname or "").strip()]
            shown_names = names[:2]
            extra_count = max(0, len(names) - 2)
            if r.closed_at:
                end_label = _fmt_brt(r.closed_at)
                end_approx = False
            elif r.status == "active":
                end_label = "Em andamento"
                end_approx = False
            else:
                end_label = _fmt_brt(r.last_activity_at) or "—"
                end_approx = True
            recent_rooms.append(
                {
                    "name": r.name,
                    "code": r.code,
                    "status": r.status,
                    "started_at": _fmt_brt(r.created_at) or "—",
                    "ended_at": end_label,
                    "end_approx": end_approx,
                    "songs_played": play_counts_map.get(r.id, 0),
                    "participant_count": len(names),
                    "sample_participants": ", ".join(shown_names) if shown_names else "—",
                    "extra_participants": extra_count,
                }
            )

    if "mko_platform_csrf" not in session:
        session["mko_platform_csrf"] = secrets.token_hex(16)

    feature_flags = {
        "search_analytics": cfg.ff_search_analytics,
        "local_autocomplete": cfg.ff_local_autocomplete,
        "version_ratings": cfg.ff_version_ratings,
        "local_profile": cfg.ff_local_profile,
        "turn_alerts": cfg.ff_turn_alerts,
        "retrospective": cfg.ff_retrospective,
        "feedback": cfg.ff_feedback,
        "status_page": cfg.ff_status_page,
        "admin_alerts": cfg.ff_admin_alerts,
        "auto_approve_organic": cfg.ff_auto_approve_organic,
    }
    return render_template(
        "platform_evolution.html",
        site_title=APP_NAME,
        csrf_token=session["mko_platform_csrf"],
        analytics=analytics,
        alerts=alerts,
        demands=demands,
        quality_versions=quality_versions,
        feedbacks=feedbacks,
        recent_rooms=recent_rooms,
        feature_flags=feature_flags,
    )


@bp.route("/inteligencia/exportar-csv", methods=["GET"])
def export_report_csv():
    """Export period-filtered analytics as formula-injection-safe CSV."""
    if not _is_platform_admin():
        return jsonify({"ok": False, "error": "Não autorizado."}), 401
    import csv
    import io
    from pikaraoke.services.evolution_service import (
        build_admin_dashboard_analytics,
        csv_safe_cell,
    )

    try:
        days = max(1, min(365, int(request.args.get("days", 7))))
    except (TypeError, ValueError):
        days = 7

    with session_scope() as db:
        analytics = build_admin_dashboard_analytics(db, days=days)

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["metrica", "valor"])
    for k in (
        "days",
        "rooms_created",
        "rooms_closed",
        "participants_period",
        "avg_participants_per_room",
        "plays_period",
        "fail_rate_pct",
        "search_total",
        "search_local",
        "search_external",
        "local_pct",
        "open_demands",
        "active_alerts",
        "open_feedback",
    ):
        w.writerow([csv_safe_cell(k), csv_safe_cell(analytics[k])])
    w.writerow([])
    w.writerow(["top_musica", "reproducoes"])
    for row in analytics["top_songs"]:
        w.writerow([csv_safe_cell(row["title"]), csv_safe_cell(row["count"])])

    resp = Response(buf.getvalue(), mimetype="text/csv; charset=utf-8")
    resp.headers["Content-Disposition"] = f'attachment; filename="relatorio-mko-{days}d.csv"'
    return resp


@bp.route("/alertas/<alert_id>/resolver", methods=["POST"])
def resolve_admin_alert(alert_id: str):
    err = _check_admin_and_csrf()
    if err:
        return err
    from pikaraoke.models import AdminAlert

    with session_scope() as db:
        row = db.get(AdminAlert, alert_id)
        if row is not None:
            row.resolved_at = utcnow()
    return redirect(url_for("platform_admin.intelligence_dashboard") + "#alertas")


@bp.route("/demanda/<demand_id>/status", methods=["POST"])
def update_demand_status(demand_id: str):
    err = _check_admin_and_csrf()
    if err:
        return err
    from pikaraoke.models import UnmetDemand

    st = str(request.form.get("status", "")).strip().lower()
    if st not in ("open", "resolved", "ignored", "merged"):
        return jsonify({"ok": False, "error": "Status inválido."}), 400
    with session_scope() as db:
        row = db.get(UnmetDemand, demand_id)
        if row is not None:
            row.status = st
    return redirect(url_for("platform_admin.intelligence_dashboard") + "#demanda")


@bp.route("/versoes/<version_id>/preferencial", methods=["POST"])
def toggle_preferred_version(version_id: str):
    err = _check_admin_and_csrf()
    if err:
        return err
    with session_scope() as db:
        ver = db.get(SongVersion, version_id)
        if ver is not None:
            ver.is_preferred = not bool(ver.is_preferred)
    return redirect(url_for("platform_admin.intelligence_dashboard") + "#qualidade")


@bp.route("/feedback/<feedback_id>/status", methods=["POST"])
def update_feedback_status(feedback_id: str):
    err = _check_admin_and_csrf()
    if err:
        return err
    from pikaraoke.models import UserFeedback

    st = str(request.form.get("status", "")).strip().lower()
    if st not in ("new", "reviewing", "in_progress", "resolved", "archived"):
        return jsonify({"ok": False, "error": "Status inválido."}), 400
    with session_scope() as db:
        row = db.get(UserFeedback, feedback_id)
        if row is not None:
            row.status = st
            row.updated_at = utcnow()
    return redirect(url_for("platform_admin.intelligence_dashboard") + "#feedback")
