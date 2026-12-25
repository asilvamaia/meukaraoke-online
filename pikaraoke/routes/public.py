"""Public landing, party creation, join, QR code, legal, and health routes."""

from __future__ import annotations

import datetime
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
    cfg = current_app.config["APP_CONFIG"]
    return render_template(
        "privacy.html",
        site_title=APP_NAME,
        privacy_contact="alemaia@alemaia.com.br",
        policy_version="2.1",
        last_updated="23/12/2026",
        room_idle_hours=max(1, cfg.room_idle_timeout // 3600),
        room_retention_hours=max(1, cfg.room_retention_seconds // 3600),
        retro_ttl_hours=cfg.retrospective_ttl_hours,
        data_retention_days=cfg.data_retention_days,
        catalog_max_age_days=cfg.catalog_metadata_max_age_days,
    )


@bp.route("/privacidade/dados")
def privacy_data():
    """Dedicated LGPD page for managing local data and exercising user rights."""
    cfg = current_app.config["APP_CONFIG"]
    return render_template(
        "privacy_data.html",
        site_title=APP_NAME,
        privacy_contact="alemaia@alemaia.com.br",
        retro_ttl_hours=cfg.retrospective_ttl_hours,
        room_retention_hours=max(1, cfg.room_retention_seconds // 3600),
        data_retention_days=cfg.data_retention_days,
    )


@bp.route("/termos")
def terms():
    return render_template("terms.html", site_title=APP_NAME)


@bp.route("/ads.txt")
def ads_txt():
    return Response(
        "google.com, pub-5682749388736378, DIRECT, f08c47fec0942fa0\n",
        mimetype="text/plain",
    )


@bp.route("/favicon.ico")
def favicon_ico():
    icon_path = Path(current_app.root_path) / "static" / "images" / "microphone.png"
    resp = send_file(icon_path, mimetype="image/png")
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@bp.route("/robots.txt")
def robots_txt():
    base = _public_base_url()
    body = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /festa/\n"
        "Disallow: /tv/\n"
        "Disallow: /administrar/\n"
        "Disallow: /plataforma/\n"
        "Disallow: /qrcode/\n"
        "Disallow: /retrospectiva/\n"
        f"\nSitemap: {base}/sitemap.xml\n"
    )
    resp = Response(body, mimetype="text/plain")
    resp.headers["Cache-Control"] = "public, max-age=3600"
    return resp


@bp.route("/sitemap.xml")
def sitemap_xml():
    base = _public_base_url()
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"  <url><loc>{base}/</loc><changefreq>weekly</changefreq><priority>1.0</priority></url>\n"
        f"  <url><loc>{base}/criar</loc><changefreq>monthly</changefreq><priority>0.8</priority></url>\n"
        f"  <url><loc>{base}/tv</loc><changefreq>monthly</changefreq><priority>0.7</priority></url>\n"
        f"  <url><loc>{base}/privacidade</loc><changefreq>yearly</changefreq><priority>0.3</priority></url>\n"
        f"  <url><loc>{base}/termos</loc><changefreq>yearly</changefreq><priority>0.3</priority></url>\n"
        "</urlset>\n"
    )
    resp = Response(body, mimetype="application/xml; charset=utf-8")
    resp.headers["Cache-Control"] = "public, max-age=3600"
    return resp


@bp.route("/health")
def health():
    db_ok = check_db_health()
    status_code = 200 if db_ok else 503
    return (
        jsonify(
            {
                "status": "ok" if db_ok else "degraded",
                "database": "ok" if db_ok else "error",
            }
        ),
        status_code,
    )


@bp.route("/ready")
def ready():
    """Minimal readiness probe for orchestrators and proxies."""
    db_ok = check_db_health()
    return jsonify({"ready": db_ok}), (200 if db_ok else 503)


@bp.route("/status")
def status_page():
    """Public plain-language operational status page (never exposes internal secrets)."""
    cfg = current_app.config["APP_CONFIG"]
    if not cfg.ff_status_page:
        return Response(status=404)
    from pikaraoke.models import utcnow
    from pikaraoke.services.youtube_service import get_quota_status

    db_ok = check_db_health()
    yt_state = "unconfigured"
    if cfg.youtube_api_key:
        try:
            with session_scope() as db:
                q = get_quota_status(db, cfg)
            yt_state = "ok" if q["remaining_search_calls"] > 0 else "limited"
        except Exception:
            yt_state = "limited"
    return render_template(
        "status.html",
        site_title=APP_NAME,
        db_ok=db_ok,
        yt_state=yt_state,
        overall_ok=(db_ok and yt_state == "ok"),
        checked_at=utcnow().strftime("%d/%m/%Y %H:%M UTC"),
    )


@bp.route("/feedback", methods=["POST"])
def submit_feedback():
    """Optional non-intrusive user feedback / issue report endpoint."""
    cfg = current_app.config["APP_CONFIG"]
    if not cfg.ff_feedback:
        return jsonify({"ok": False, "error": "Envio de feedback desativado no momento."}), 404
    from pikaraoke.models import UserFeedback, utcnow
    from pikaraoke.security import sanitize_text
    from pikaraoke.services.evolution_service import parse_coarse_device

    limiter = current_app.config["RATE_LIMITER"]
    if not limiter.allow(f"feedback:{get_client_ip()}", limit=5, window_seconds=300):
        return jsonify({"ok": False, "error": "Muitos envios recentes. Aguarde alguns minutos."}), 429

    data = request.get_json(silent=True) if request.is_json else request.form
    allowed_cats = {"tv", "mobile", "playback", "search", "queue", "suggestion", "other"}
    cat = str((data or {}).get("category", "other")).strip().lower()
    if cat not in allowed_cats:
        cat = "other"
    message = sanitize_text((data or {}).get("message"), 1200)
    if not message or len(message) < 5:
        return jsonify({"ok": False, "error": "Descreva brevemente sua sugestão ou problema."}), 400
    contact = sanitize_text((data or {}).get("contact"), 120)
    plat, br = parse_coarse_device(request.headers.get("User-Agent"))
    now = utcnow()
    with session_scope() as db:
        db.add(
            UserFeedback(
                category=cat,
                message=message,
                contact=contact,
                device_hint=f"{plat} / {br}",
                status="new",
                created_at=now,
                updated_at=now,
            )
        )
    return jsonify({"ok": True, "message": "Obrigado! Sua mensagem foi registrada."})


@bp.route("/retrospectiva/<token>")
def retrospective_view(token: str):
    """Read-only shareable post-party retrospective with expiration & privacy toggle."""
    cfg = current_app.config["APP_CONFIG"]
    if not cfg.ff_retrospective:
        return Response(status=404)
    import json
    from sqlalchemy import select
    from pikaraoke.models import RoomRetrospective, utcnow

    clean_tok = str(token or "").strip()[:64]
    with session_scope() as db:
        retro = db.execute(
            select(RoomRetrospective).where(RoomRetrospective.share_token == clean_tok)
        ).scalar_one_or_none()
        now = utcnow()
        if retro is None or not retro.is_enabled or retro.expires_at < now:
            return render_template(
                "retrospective.html",
                site_title=APP_NAME,
                available=False,
                summary={},
                hide_participants=False,
                expires_str="",
            ), 404
        try:
            summary = json.loads(retro.summary_json or "{}")
        except Exception:
            summary = {}
        hide_p = bool(retro.hide_participants)
        if hide_p:
            # Strip participant-identifying fields server-side so they never leak in JSON/script tags
            for key in ("awards", "top_singers", "most_reactions", "best_score"):
                summary.pop(key, None)
        exp_brt = retro.expires_at - datetime.timedelta(hours=3)
        exp_str = exp_brt.strftime("%d/%m/%Y %H:%M (UTC-3)")
    return render_template(
        "retrospective.html",
        site_title=APP_NAME,
        available=True,
        summary=summary,
        hide_participants=hide_p,
        expires_str=exp_str,
    )
