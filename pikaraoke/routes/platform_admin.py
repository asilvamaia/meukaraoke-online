"""Platform administration panel (strictly separated from party host controls)."""

from __future__ import annotations

import hmac
import logging
import secrets
from collections import deque

import psutil
from flask import (
    Blueprint,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from sqlalchemy import func, select

from pikaraoke import VERSION
from pikaraoke.db import check_db_health, session_scope
from pikaraoke.lib.branding import APP_NAME
from pikaraoke.models import (
    ApiQuotaUsage,
    Participant,
    PlayHistory,
    Room,
    SongReference,
)
from pikaraoke.routes.socket_events import broadcast_to_room, get_connected_socket_count
from pikaraoke.security import get_client_ip
from pikaraoke.services.room_service import close_room
from pikaraoke.services.youtube_service import get_or_create_quota_row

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
        active_rooms = (
            db.execute(
                select(Room)
                .where(Room.status == "active")
                .order_by(Room.last_activity_at.desc())
                .limit(100)
            )
            .scalars()
            .all()
        )
        total_participants = db.execute(
            select(func.count(Participant.id))
            .join(Room, Room.id == Participant.room_id)
            .where(Room.status == "active", Participant.is_banned.is_(False))
        ).scalar_one()
        total_songs_played = db.execute(select(func.count(PlayHistory.id))).scalar_one()
        catalog_count = db.execute(select(func.count(SongReference.video_id))).scalar_one()
        quota = get_or_create_quota_row(db)
        quota_data = {
            "day_key": quota.day_key,
            "units_used": quota.units_used,
            "daily_limit": cfg.youtube_daily_quota,
            "search_calls": quota.search_calls,
            "video_calls": quota.video_calls,
            "cache_hits": quota.cache_hits,
            "playback_errors": quota.playback_errors,
            "api_configured": bool(cfg.youtube_api_key),
        }
        rooms_list = [
            {
                "id": r.id,
                "code": r.code,
                "name": r.name,
                "created_at": r.created_at.strftime("%d/%m %H:%M"),
                "last_activity": r.last_activity_at.strftime("%d/%m %H:%M"),
                "expires_at": r.expires_at.strftime("%d/%m %H:%M"),
                "is_locked": r.is_locked,
            }
            for r in active_rooms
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
    }

    return render_template(
        "platform_admin.html",
        site_title=APP_NAME,
        authenticated=True,
        configured=True,
        metrics=metrics,
        rooms=rooms_list,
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
    session.pop("mko_platform_admin", None)
    session.pop("mko_platform_csrf", None)
    return redirect(url_for("platform_admin.dashboard"))


@bp.route("/rooms/<room_id>/terminate", methods=["POST"])
def terminate_room(room_id: str):
    if not _is_platform_admin():
        return jsonify({"ok": False, "error": "Não autorizado."}), 401
    token = request.form.get("csrf_token", "") or request.headers.get("X-CSRF-Token", "")
    if not token or not hmac.compare_digest(token, session.get("mko_platform_csrf", "")):
        return jsonify({"ok": False, "error": "CSRF inválido."}), 403
    with session_scope() as db:
        room = db.get(Room, room_id)
        if room is not None and room.status == "active":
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
