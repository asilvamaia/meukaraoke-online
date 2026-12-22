"""Public landing, party creation, join, QR code, legal, and health routes."""

from __future__ import annotations

import io
from pathlib import Path

import qrcode
from flask import (
    Blueprint,
    Response,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from qrcode.image.pure import PyPNGImage
from sqlalchemy import func, select

from pikaraoke import VERSION
from pikaraoke.db import check_db_health, session_scope
from pikaraoke.lib.branding import APP_NAME, DESKTOP_WEBSITE_URL
from pikaraoke.models import Room
from pikaraoke.security import (
    get_client_ip,
    sanitize_room_code,
    session_cookie_name,
    set_secure_cookie,
)
from pikaraoke.services.room_service import create_room, get_active_room, join_room

bp = Blueprint("public", __name__)


def _public_base_url() -> str:
    cfg = current_app.config["APP_CONFIG"]
    if cfg.public_base_url:
        return cfg.public_base_url
    return request.url_root.rstrip("/")


@bp.route("/")
def landing():
    return render_template(
        "landing.html",
        site_title=APP_NAME,
        desktop_url=DESKTOP_WEBSITE_URL,
    )


@bp.route("/criar", methods=["GET", "POST"])
def create_party():
    if request.method == "GET":
        return render_template("create_room.html", site_title=APP_NAME)

    limiter = current_app.config["RATE_LIMITER"]
    if not limiter.allow(f"create:{get_client_ip()}", limit=15, window_seconds=3600):
        msg = "Muitas festas criadas recentemente. Aguarde alguns minutos."
        if request.is_json:
            return jsonify({"ok": False, "error": msg}), 429
        return render_template("create_room.html", site_title=APP_NAME, error=msg), 429

    payload = request.get_json(silent=True) if request.is_json else request.form
    room_name = (payload or {}).get("room_name", "")
    host_nickname = (payload or {}).get("host_nickname", "")
    cfg = current_app.config["APP_CONFIG"]

    try:
        with session_scope() as db:
            created = create_room(db, room_name, host_nickname, cfg)
            room = created["room"]
            code = room.code
            session_token = created["session_token"]
            recovery_token = created["admin_recovery_token"]
            pairing_pin = created["tv_pairing_pin"]
            csrf_token = created["csrf_token"]
    except ValueError as exc:
        if request.is_json:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return render_template("create_room.html", site_title=APP_NAME, error=str(exc)), 400

    base = _public_base_url()
    if request.is_json:
        resp = jsonify(
            {
                "ok": True,
                "room_code": code,
                "room_url": f"{base}/festa/{code}",
                "tv_url": f"{base}/tv/{code}",
                "admin_url": f"{base}/administrar/{code}",
                "qr_url": f"{base}/qrcode/{code}.png",
                "tv_pairing_pin": pairing_pin,
                "admin_recovery_token": recovery_token,
                "csrf_token": csrf_token,
            }
        )
        set_secure_cookie(resp, session_cookie_name(code), session_token, cfg.session_ttl_seconds)
        return resp, 201

    resp = redirect(url_for("rooms.room_view", code=code, nova="1"))
    set_secure_cookie(resp, session_cookie_name(code), session_token, cfg.session_ttl_seconds)
    # Pass one-time recovery token via short-lived HttpOnly flash cookie for initial welcome modal
    set_secure_cookie(resp, f"mko_rec_{code}", recovery_token, 600)
    return resp


@bp.route("/entrar", methods=["GET", "POST"])
def join_party():
    prefill_code = sanitize_room_code(request.args.get("codigo", ""))
    if request.method == "GET":
        return render_template("join_room.html", site_title=APP_NAME, prefill_code=prefill_code)

    limiter = current_app.config["RATE_LIMITER"]
    if not limiter.allow(f"join:{get_client_ip()}", limit=25, window_seconds=60):
        msg = "Muitas tentativas. Aguarde um instante e tente novamente."
        if request.is_json:
            return jsonify({"ok": False, "error": msg}), 429
        return (
            render_template(
                "join_room.html", site_title=APP_NAME, prefill_code=prefill_code, error=msg
            ),
            429,
        )

    payload = request.get_json(silent=True) if request.is_json else request.form
    code = sanitize_room_code((payload or {}).get("room_code", ""))
    nickname = (payload or {}).get("nickname", "")
    cfg = current_app.config["APP_CONFIG"]

    try:
        with session_scope() as db:
            room = get_active_room(db, code)
            if room is None:
                raise ValueError("Festa não encontrada ou já encerrada. Verifique o código.")
            joined = join_room(db, room, nickname, cfg)
            session_token = joined["session_token"]
            csrf_token = joined["csrf_token"]
            room_code = room.code
            participant_id = joined["participant"].id
    except ValueError as exc:
        if request.is_json:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return (
            render_template(
                "join_room.html", site_title=APP_NAME, prefill_code=code, error=str(exc)
            ),
            400,
        )

    if request.is_json:
        resp = jsonify(
            {
                "ok": True,
                "room_code": room_code,
                "participant_id": participant_id,
                "csrf_token": csrf_token,
                "room_url": f"{_public_base_url()}/festa/{room_code}",
            }
        )
        set_secure_cookie(
            resp, session_cookie_name(room_code), session_token, cfg.session_ttl_seconds
        )
        return resp, 200

    resp = redirect(url_for("rooms.room_view", code=room_code))
    set_secure_cookie(resp, session_cookie_name(room_code), session_token, cfg.session_ttl_seconds)
    return resp


@bp.route("/qrcode/<code>.png")
def room_qrcode(code: str):
    clean_code = sanitize_room_code(code)
    with session_scope() as db:
        room = get_active_room(db, clean_code)
        if room is None:
            return Response(status=404)
        join_url = f"{_public_base_url()}/festa/{room.code}"

    qr = qrcode.QRCode(version=1, box_size=8, border=2)
    qr.add_data(join_url)
    qr.make(fit=True)
    img = qr.make_image(image_factory=PyPNGImage)
    buf = io.BytesIO()
    img.save(buf)
    buf.seek(0)
    resp = send_file(buf, mimetype="image/png")
    resp.headers["Cache-Control"] = "public, max-age=300"
    return resp


@bp.route("/logo")
def logo_image():
    logo_path = Path(current_app.root_path) / "static" / "images" / "logo.png"
    return send_file(logo_path, mimetype="image/png")


@bp.route("/privacidade")
def privacy():
    return render_template("privacy.html", site_title=APP_NAME)


@bp.route("/termos")
def terms():
    return render_template("terms.html", site_title=APP_NAME)


@bp.route("/health")
def health():
    db_ok = check_db_health()
    active_rooms = 0
    if db_ok:
        try:
            with session_scope() as db:
                active_rooms = db.execute(
                    select(func.count(Room.id)).where(Room.status == "active")
                ).scalar_one()
        except Exception:
            pass
    status_code = 200 if db_ok else 503
    return (
        jsonify(
            {
                "status": "ok" if db_ok else "degraded",
                "database": "ok" if db_ok else "error",
                "version": VERSION,
                "active_rooms": active_rooms,
            }
        ),
        status_code,
    )
