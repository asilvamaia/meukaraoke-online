"""Room mobile controller, Smart TV player, and host admin page routes."""

from __future__ import annotations

import os
from pathlib import Path

from flask import (
    Blueprint,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from pikaraoke.db import session_scope
from pikaraoke.lib.branding import APP_NAME
from pikaraoke.security import (
    clear_secure_cookie,
    get_client_ip,
    sanitize_room_code,
    session_cookie_name,
    set_secure_cookie,
    tv_cookie_name,
)
from pikaraoke.services.room_service import (
    authenticate_participant,
    authenticate_tv_device,
    build_room_snapshot,
    get_active_room,
    pair_tv_device,
    serialize_preferences,
)
from pikaraoke.services.youtube_service import GENRE_SUGGESTIONS

bp = Blueprint("rooms", __name__)


def _list_bg_videos() -> list[dict[str, str]]:
    videos: list[dict[str, str]] = []
    video_dir = Path(current_app.root_path) / "static" / "video"
    featured_name = "palco_microfone_4k.mp4"
    if video_dir.exists() and (video_dir / featured_name).exists():
        videos.append(
            {
                "filename": featured_name,
                "url": url_for("static", filename=f"video/{featured_name}"),
                "label": "🎤 Microfone de Palco (4K Animado)",
            }
        )
    videos.append(
        {
            "filename": "palco_lilas_dourado",
            "url": url_for("static", filename="images/bg_palco_lilas.jpg"),
            "label": "✨ Palco Lilás & Dourado (Animado)",
        }
    )
    if not video_dir.exists():
        return videos
    for p in sorted(video_dir.glob("*.mp4")):
        if p.name in ("test_autoplay.mp4", featured_name):
            continue
        videos.append(
            {
                "filename": p.name,
                "url": url_for("static", filename=f"video/{p.name}"),
                "label": p.stem.replace("_", " ").title(),
            }
        )
    return videos


@bp.route("/festa/<code>")
def room_view(code: str):
    clean_code = sanitize_room_code(code)
    with session_scope() as db:
        room = get_active_room(db, clean_code)
        if room is None:
            return (
                render_template(
                    "join_room.html",
                    site_title=APP_NAME,
                    prefill_code=clean_code,
                    error="Esta festa não foi encontrada ou já foi encerrada.",
                ),
                404,
            )

        raw_token = request.cookies.get(session_cookie_name(room.code))
        participant, sess = authenticate_participant(db, room, raw_token)
        if participant is None or sess is None:
            # User scanned QR code or opened invite link — quick 1-field nickname prompt!
            return render_template(
                "join_room.html",
                site_title=APP_NAME,
                prefill_code=room.code,
                joining_room_name=room.name,
            )

        snapshot = build_room_snapshot(db, room, participant)
        csrf_token = sess.csrf_token
        tv_pin = room.tv_pairing_code_display if participant.role == "host" else None
        recovery_token = request.cookies.get(f"mko_rec_{room.code}")

    cfg = current_app.config["APP_CONFIG"]
    base_url = cfg.public_base_url or request.url_root.rstrip("/")
    resp = current_app.make_response(
        render_template(
            "room.html",
            site_title=APP_NAME,
            room_code=room.code,
            room_name=room.name,
            snapshot=snapshot,
            csrf_token=csrf_token,
            genres=GENRE_SUGGESTIONS,
            tv_pin=tv_pin,
            recovery_token=recovery_token,
            join_url=f"{base_url}/festa/{room.code}",
            tv_url=f"{base_url}/tv/{room.code}",
            is_new_party=request.args.get("nova") == "1",
        )
    )
    return resp


@bp.route("/tv", methods=["GET", "POST"])
def tv_connect():
    """Unified Smart TV entry point: asks for Room Code + TV Pairing PIN."""
    prefill_code = sanitize_room_code(request.args.get("codigo", ""))
    if request.method == "GET":
        return render_template("tv_connect.html", site_title=APP_NAME, prefill_code=prefill_code)

    limiter = current_app.config["RATE_LIMITER"]
    if not limiter.allow(f"tvpair:{get_client_ip()}", limit=15, window_seconds=60):
        return (
            render_template(
                "tv_connect.html",
                site_title=APP_NAME,
                prefill_code=prefill_code,
                error="Muitas tentativas de pareamento. Aguarde um instante.",
            ),
            429,
        )

    clean_code = sanitize_room_code(request.form.get("room_code", ""))
    pin = request.form.get("pairing_pin", "")
    cfg = current_app.config["APP_CONFIG"]

    try:
        with session_scope() as db:
            room = get_active_room(db, clean_code)
            if room is None:
                raise ValueError("Festa não encontrada ou já encerrada. Verifique o código.")
            _device, raw_tv_token = pair_tv_device(db, room, pin, label="Smart TV")
            room_code = room.code
    except ValueError as exc:
        return (
            render_template(
                "tv_connect.html",
                site_title=APP_NAME,
                prefill_code=clean_code,
                error=str(exc),
            ),
            403,
        )

    resp = redirect(url_for("rooms.tv_view", code=room_code))
    set_secure_cookie(resp, tv_cookie_name(room_code), raw_tv_token, cfg.session_ttl_seconds)
    return resp


@bp.route("/tv/<code>")
def tv_view(code: str):
    clean_code = sanitize_room_code(code)
    cfg = current_app.config["APP_CONFIG"]
    auto_paired_token: str | None = None

    with session_scope() as db:
        room = get_active_room(db, clean_code)
        if room is None:
            return (
                render_template(
                    "join_room.html",
                    site_title=APP_NAME,
                    prefill_code=clean_code,
                    error="Festa não encontrada ou já encerrada.",
                ),
                404,
            )

        raw_tv = request.cookies.get(tv_cookie_name(room.code))
        device = authenticate_tv_device(db, room, raw_tv)

        # If host opens /tv/<code> on the same browser, auto-pair securely
        if device is None:
            raw_user = request.cookies.get(session_cookie_name(room.code))
            participant, _ = authenticate_participant(db, room, raw_user)
            if participant is not None and participant.role in ("host", "kj"):
                device, auto_paired_token = pair_tv_device(
                    db, room, None, label="TV do Anfitrião", authorized_by_host=True
                )

        if device is None:
            return render_template(
                "tv_pair.html",
                site_title=APP_NAME,
                room_code=room.code,
                room_name=room.name,
            )

        snapshot = build_room_snapshot(db, room, None)
        room_code = room.code
        room_name = room.name

    base_url = cfg.public_base_url or request.url_root.rstrip("/")
    bg_videos = _list_bg_videos()
    host_claim_code = request.cookies.get(f"mko_rec_{room_code}")
    resp = current_app.make_response(
        render_template(
            "tv.html",
            site_title=APP_NAME,
            room_code=room_code,
            room_name=room_name,
            join_url=f"{base_url}/festa/{room_code}",
            snapshot=snapshot,
            bg_videos=bg_videos,
            host_claim_code=host_claim_code,
            adsense_tv_idle_slot=os.environ.get("ADSENSE_TV_IDLE_SLOT", "").strip(),
        )
    )
    if auto_paired_token:
        set_secure_cookie(resp, tv_cookie_name(room_code), auto_paired_token, cfg.session_ttl_seconds)
    return resp


@bp.route("/tv/<code>/parear", methods=["POST"])
def pair_tv(code: str):
    limiter = current_app.config["RATE_LIMITER"]
    if not limiter.allow(f"tvpair:{get_client_ip()}", limit=15, window_seconds=60):
        return jsonify({"ok": False, "error": "Muitas tentativas de pareamento. Aguarde."}), 429

    clean_code = sanitize_room_code(code)
    payload = request.get_json(silent=True) if request.is_json else request.form
    pin = (payload or {}).get("pairing_pin", "")
    label = (payload or {}).get("label", "Smart TV")
    cfg = current_app.config["APP_CONFIG"]

    try:
        with session_scope() as db:
            room = get_active_room(db, clean_code)
            if room is None:
                return jsonify({"ok": False, "error": "Festa não encontrada."}), 404
            device, raw_tv_token = pair_tv_device(db, room, pin, label=label)
            room_code = room.code
            device_id = device.id
    except ValueError as exc:
        if request.is_json:
            return jsonify({"ok": False, "error": str(exc)}), 403
        return (
            render_template(
                "tv_pair.html",
                site_title=APP_NAME,
                room_code=clean_code,
                room_name=clean_code,
                error=str(exc),
            ),
            403,
        )

    if request.is_json:
        resp = jsonify({"ok": True, "device_id": device_id, "tv_url": f"/tv/{room_code}"})
        set_secure_cookie(resp, tv_cookie_name(room_code), raw_tv_token, cfg.session_ttl_seconds)
        return resp

    resp = redirect(url_for("rooms.tv_view", code=room_code))
    set_secure_cookie(resp, tv_cookie_name(room_code), raw_tv_token, cfg.session_ttl_seconds)
    return resp


@bp.route("/administrar/<code>")
def host_panel(code: str):
    clean_code = sanitize_room_code(code)
    cfg = current_app.config["APP_CONFIG"]
    with session_scope() as db:
        room = get_active_room(db, clean_code)
        if room is None:
            return (
                render_template(
                    "join_room.html",
                    site_title=APP_NAME,
                    prefill_code=clean_code,
                    error="Festa não encontrada ou já encerrada.",
                ),
                404,
            )
        raw_token = request.cookies.get(session_cookie_name(room.code))
        participant, sess = authenticate_participant(db, room, raw_token)
        if participant is None or sess is None:
            return redirect(url_for("rooms.room_view", code=room.code))

        is_host = participant.role == "host"
        snapshot = build_room_snapshot(db, room, participant)
        prefs = serialize_preferences(room.preferences) if room.preferences else {}
        tv_pin = room.tv_pairing_code_display if is_host else ""
        csrf_token = sess.csrf_token
        room_code = room.code
        room_name = room.name

    base_url = cfg.public_base_url or request.url_root.rstrip("/")
    return render_template(
        "host_panel.html",
        site_title=APP_NAME,
        room_code=room_code,
        room_name=room_name,
        is_host=is_host,
        snapshot=snapshot,
        prefs=prefs,
        tv_pin=tv_pin,
        csrf_token=csrf_token,
        bg_videos=_list_bg_videos(),
        join_url=f"{base_url}/festa/{room_code}",
        tv_url=f"{base_url}/tv/{room_code}",
    )
