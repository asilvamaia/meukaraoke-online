"""Flask application factory for Meu Karaoke Online."""

from __future__ import annotations

import logging
import os
import re
import sys
import threading
import time
from pathlib import Path

from flask import Flask, request
from flask_socketio import SocketIO
from werkzeug.middleware.proxy_fix import ProxyFix

from pikaraoke.config import Config
from pikaraoke.db import create_all_tables, init_db, session_scope
from pikaraoke.i18n import (
    HTML_LANG_MAP,
    OG_LOCALE_MAP,
    SUPPORTED_LANGS,
    TRANSLATIONS,
    VALID_LANG_CODES,
    detect_language,
    make_lang_redirect,
    t,
    tr,
)
from pikaraoke.lib.branding import APP_NAME
from pikaraoke.routes import ALL_BLUEPRINTS
from pikaraoke.routes.platform_admin import RingBufferHandler
from pikaraoke.routes.socket_events import setup_socket_events
from pikaraoke.security import RateLimiter, apply_security_headers, get_csp_nonce
from pikaraoke.services.catalog_service import get_saved_sources, seed_initial_catalog
from pikaraoke.services.room_service import cleanup_expired_rooms
from pikaraoke.services.youtube_service import YouTubeService


def _seed_initial_catalog() -> None:
    try:
        with session_scope() as db:
            seed_initial_catalog(db)
    except Exception as exc:
        logging.warning("Catalog seed skipped: %s", exc)


def _start_cleanup_worker(app: Flask, cfg: Config) -> None:
    from pikaraoke.services.queue_service import reap_stalled_playbacks
    from pikaraoke.services.retention import purge_batch

    apply_retention = os.getenv("APPLY_RECORD_RETENTION", "0") == "1"

    def _worker() -> None:
        last_cleanup = 0.0
        last_validation = 0.0
        last_source_sync = 0.0
        val_interval_s = max(1800, cfg.catalog_validation_interval_hours * 3600 // 4)
        sync_check_interval_s = 6 * 3600  # check every 6 hours for 15-day due sources
        while True:
            time.sleep(60)
            try:
                with app.app_context():
                    socketio = app.config.get("SOCKETIO")
                    now_m = time.monotonic()
                    with session_scope() as db:
                        reap_stalled_playbacks(db, cfg, socketio=socketio)
                        if (now_m - last_cleanup) >= 300:
                            cleanup_expired_rooms(db, cfg)
                            if apply_retention:
                                logging.info("Retention batch: %s", purge_batch(db, cfg, apply=True))
                            last_cleanup = now_m
                        if (
                            cfg.catalog_enabled
                            and cfg.youtube_api_key
                            and (now_m - last_validation) >= val_interval_s
                        ):
                            YouTubeService(cfg).run_validation_batch(
                                db,
                                trigger="scheduled",
                                max_videos=cfg.catalog_validation_batch_size,
                            )
                            last_validation = now_m
                        if (
                            cfg.catalog_enabled
                            and cfg.youtube_api_key
                            and cfg.catalog_auto_sync_days > 0
                            and (now_m - last_source_sync) >= sync_check_interval_s
                        ):
                            last_source_sync = now_m
                            due_sources = [
                                s
                                for s in get_saved_sources(db, cfg.catalog_auto_sync_days)
                                if s["due_for_sync"]
                            ]
                            if due_sources:
                                src = due_sources[0]
                                yt = YouTubeService(cfg)
                                if src["source_type"] == "playlist":
                                    yt.import_playlist(db, src["source_ref"])
                                elif src["source_type"] == "channel_popular":
                                    yt.import_channel_popular(db, src["source_ref"], top_n=100)
                                logging.info(
                                    "Auto-synced due catalog source (%s): %s",
                                    src["source_type"],
                                    src["source_ref"],
                                )
            except Exception as exc:
                logging.debug("Background maintenance iteration error: %s", exc)

    t = threading.Thread(target=_worker, daemon=True, name="mko-maintenance")
    t.start()


def _log_release(cfg: Config, limiter: RateLimiter) -> None:
    from alembic.runtime.migration import MigrationContext
    from pikaraoke.db import get_engine

    def metadata(name, pattern):
        value = os.getenv(name, "")
        return value if re.fullmatch(pattern, value) else "unknown"

    try:
        with get_engine().connect() as conn:
            revisions = MigrationContext.configure(conn).get_current_heads()
        migration = ",".join(revisions) or "unversioned"
    except Exception:
        migration = "unavailable"
    redis_state = "disabled" if not cfg.redis_url else (
        "connected" if limiter.redis_connected else "unavailable"
    )
    logging.info(
        "release commit=%s version=%s deployed_at=%s env=%s migration=%s redis=%s "
        "idle_seconds=%d room_retention_seconds=%d retrospective_hours=%d retention_days=%d",
        metadata("RELEASE_SHA", r"[0-9a-fA-F]{7,40}"),
        metadata("RELEASE_VERSION", r"v?[0-9][0-9.a-zA-Z+-]{0,39}"),
        metadata("DEPLOYED_AT", r"[0-9T:+.Z-]{10,35}"),
        cfg.app_env, migration, redis_state, cfg.room_idle_timeout,
        cfg.room_retention_seconds, cfg.retrospective_ttl_hours, cfg.data_retention_days,
    )


def create_app(
    config_override: Config | None = None,
    start_background_workers: bool = True,
) -> tuple[Flask, SocketIO]:
    """Create and configure the Flask app and SocketIO instance."""
    cfg = config_override or Config.from_env()

    logging.basicConfig(
        format="[%(asctime)s] %(levelname)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        level=getattr(logging, cfg.log_level, logging.INFO),
        handlers=[logging.StreamHandler(sys.stderr)],
        force=True,
    )
    ring_handler = RingBufferHandler()
    ring_handler.setFormatter(logging.Formatter("[%(asctime)s] %(levelname)s: %(message)s"))
    logging.getLogger().addHandler(ring_handler)

    app = Flask(
        __name__,
        template_folder=str(Path(__file__).parent / "templates"),
        static_folder=str(Path(__file__).parent / "static"),
    )
    app.url_map.strict_slashes = False
    if cfg.trust_proxy_hops > 0:
        hops = cfg.trust_proxy_hops
        app.wsgi_app = ProxyFix(
            app.wsgi_app, x_for=hops, x_proto=hops, x_host=hops, x_prefix=hops
        )

    app.secret_key = cfg.secret_key
    app.config["APP_CONFIG"] = cfg
    app.config["SITE_NAME"] = APP_NAME
    app.config["MAX_CONTENT_LENGTH"] = cfg.max_content_length
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_SECURE"] = cfg.cookie_secure
    app.config["JSON_SORT_KEYS"] = False
    app.config["RATE_LIMITER"] = RateLimiter(cfg.redis_url)

    init_db(cfg.database_url)
    create_all_tables()
    _seed_initial_catalog()
    _log_release(cfg, app.config["RATE_LIMITER"])

    socketio_kwargs: dict[str, object] = {
        "async_mode": "gevent" if "gevent" in sys.modules else "threading",
        "cors_allowed_origins": cfg.cors_allowed_origins or None,
        "ping_timeout": 25,
        "ping_interval": 15,
    }
    if cfg.redis_url:
        socketio_kwargs["message_queue"] = cfg.redis_url

    socketio = SocketIO(app, **socketio_kwargs)
    app.config["SOCKETIO"] = socketio
    setup_socket_events(socketio)

    for bp in ALL_BLUEPRINTS:
        app.register_blueprint(bp)

    @app.route("/lang/<lang>")
    def _set_language(lang: str):
        return make_lang_redirect(lang)

    @app.context_processor
    def _inject_csp_nonce():
        lang = detect_language()
        return {
            "csp_nonce": get_csp_nonce(),
            "current_lang": lang,
            "html_lang": HTML_LANG_MAP.get(lang, "pt-BR"),
            "og_locale": OG_LOCALE_MAP.get(lang, "pt_BR"),
            "supported_langs": SUPPORTED_LANGS,
            "t": t,
            "tr": tr,
            "js_i18n": TRANSLATIONS.get(lang, TRANSLATIONS["pt"]),
        }

    @app.after_request
    def _security_headers(response):
        q_lang = (request.args.get("lang") or "").strip().lower()[:2]
        if q_lang in VALID_LANG_CODES and request.cookies.get("mko_lang") != q_lang:
            response.set_cookie("mko_lang", q_lang, max_age=365 * 24 * 3600, samesite="Lax")
        return apply_security_headers(response)

    if start_background_workers:
        _start_cleanup_worker(app, cfg)

    return app, socketio
