"""Environment-based configuration for Meu Karaoke Online."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def _normalize_database_url(url: str) -> str:
    """Normalize postgres:// URLs to SQLAlchemy psycopg v3 dialect and sslmode."""
    if url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url[len("postgres://") :]
    elif url.startswith("postgresql://") and "+psycopg" not in url:
        url = "postgresql+psycopg://" + url[len("postgresql://") :]
    # libpq / psycopg3 expects sslmode=require rather than Node's ssl=true
    if "ssl=true" in url and "sslmode=" not in url:
        url = url.replace("ssl=true", "sslmode=require")
    return url


@dataclass
class Config:
    app_name: str
    app_env: str
    public_base_url: str
    secret_key: str
    database_url: str
    redis_url: str
    youtube_api_key: str
    youtube_daily_quota: int
    youtube_search_daily_limit: int
    youtube_general_daily_limit: int
    catalog_enabled: bool
    catalog_initial_target: int
    catalog_validation_batch_size: int
    catalog_validation_interval_hours: int
    catalog_metadata_max_age_days: int
    catalog_auto_import_enabled: bool
    room_idle_timeout: int  # seconds
    room_retention_seconds: int  # seconds before closed/expired rooms are purged
    max_room_participants: int
    max_queue_size: int
    session_ttl_seconds: int
    platform_admin_password: str
    port: int
    cookie_secure: bool
    trust_proxy_hops: int
    cors_allowed_origins: list[str] | str
    max_content_length: int
    log_level: str
    catalog_auto_sync_days: int = 15
    # Feature flags (all toggleable via environment without reverting code)
    ff_search_analytics: bool = True
    ff_local_autocomplete: bool = True
    ff_version_ratings: bool = True
    ff_local_profile: bool = True
    ff_turn_alerts: bool = True
    ff_retrospective: bool = True
    ff_feedback: bool = True
    ff_status_page: bool = True
    ff_admin_alerts: bool = True
    ff_auto_approve_organic: bool = False
    retrospective_ttl_hours: int = 48
    version_rating_min_samples: int = 3
    search_negative_cache_minutes: int = 30
    catalog_default_song_duration_s: int = 220
    data_retention_days: int = 90
    fixed_test_room_code: str = "TESTE1"
    fixed_test_room_name: str = "Sala Fixa de Testes"

    @classmethod
    def from_env(cls) -> "Config":
        app_env = os.environ.get("APP_ENV", "development").strip().lower()
        is_prod = app_env == "production"

        secret_key = os.environ.get("SECRET_KEY", "").strip()
        if not secret_key:
            if is_prod:
                raise RuntimeError("SECRET_KEY é obrigatória em produção (APP_ENV=production).")
            secret_key = secrets.token_urlsafe(48)
        elif is_prod and len(secret_key) < 24:
            raise RuntimeError("SECRET_KEY deve ter ao menos 24 caracteres em produção.")

        raw_db = os.environ.get("DATABASE_URL", "").strip()
        if not raw_db:
            raw_db = "sqlite:///meukaraoke_online.db"
        database_url = _normalize_database_url(raw_db)

        public_base_url = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
        if is_prod and not public_base_url:
            raise RuntimeError("PUBLIC_BASE_URL é obrigatória em produção.")

        cookie_secure = _env_bool("COOKIE_SECURE", is_prod)
        if is_prod and not cookie_secure:
            raise RuntimeError("COOKIE_SECURE deve ser true em produção.")

        trust_proxy_hops = max(0, min(5, _env_int("TRUST_PROXY_HOPS", 1 if is_prod else 0)))
        cors_raw = os.environ.get("CORS_ALLOWED_ORIGINS", "").strip()
        if cors_raw:
            cors_origins: list[str] | str = [o.strip() for o in cors_raw.split(",") if o.strip()]
        elif public_base_url:
            cors_origins = [public_base_url]
        else:
            cors_origins = []

        return cls(
            app_name=os.environ.get("APP_NAME", "meukaraoke-online").strip(),
            app_env=app_env,
            public_base_url=public_base_url,
            secret_key=secret_key,
            database_url=database_url,
            redis_url=os.environ.get("REDIS_URL", "").strip(),
            youtube_api_key=os.environ.get("YOUTUBE_API_KEY", "").strip(),
            youtube_daily_quota=_env_int("YOUTUBE_DAILY_QUOTA", 9500),
            youtube_search_daily_limit=_env_int("YOUTUBE_SEARCH_DAILY_LIMIT", 100),
            youtube_general_daily_limit=_env_int("YOUTUBE_GENERAL_DAILY_LIMIT", 10000),
            catalog_enabled=_env_bool("CATALOG_ENABLED", True),
            catalog_initial_target=_env_int("CATALOG_INITIAL_TARGET", 10000),
            catalog_validation_batch_size=min(50, max(1, _env_int("CATALOG_VALIDATION_BATCH_SIZE", 50))),
            catalog_validation_interval_hours=max(1, _env_int("CATALOG_VALIDATION_INTERVAL_HOURS", 24)),
            catalog_metadata_max_age_days=min(30, max(1, _env_int("CATALOG_METADATA_MAX_AGE_DAYS", 30))),
            catalog_auto_import_enabled=_env_bool("CATALOG_AUTO_IMPORT_ENABLED", True),
            room_idle_timeout=_env_int("ROOM_IDLE_TIMEOUT", 2 * 3600),  # 2 hours default
            room_retention_seconds=_env_int("ROOM_RETENTION_SECONDS", 48 * 3600),  # 48h
            max_room_participants=_env_int("MAX_ROOM_PARTICIPANTS", 120),
            max_queue_size=_env_int("MAX_QUEUE_SIZE", 100),
            session_ttl_seconds=_env_int("SESSION_TTL_SECONDS", 24 * 3600),
            platform_admin_password=os.environ.get("PLATFORM_ADMIN_PASSWORD", "").strip(),
            port=_env_int("PORT", 8080),
            cookie_secure=cookie_secure,
            trust_proxy_hops=trust_proxy_hops,
            cors_allowed_origins=cors_origins,
            max_content_length=_env_int("MAX_CONTENT_LENGTH", 512 * 1024),  # 512 KB
            log_level=os.environ.get("LOG_LEVEL", "INFO").strip().upper(),
            catalog_auto_sync_days=max(0, min(90, _env_int("CATALOG_AUTO_SYNC_DAYS", 15))),
            ff_search_analytics=_env_bool("FF_SEARCH_ANALYTICS", True),
            ff_local_autocomplete=_env_bool("FF_LOCAL_AUTOCOMPLETE", True),
            ff_version_ratings=_env_bool("FF_VERSION_RATINGS", True),
            ff_local_profile=_env_bool("FF_LOCAL_PROFILE", True),
            ff_turn_alerts=_env_bool("FF_TURN_ALERTS", True),
            ff_retrospective=_env_bool("FF_RETROSPECTIVE", True),
            ff_feedback=_env_bool("FF_FEEDBACK", True),
            ff_status_page=_env_bool("FF_STATUS_PAGE", True),
            ff_admin_alerts=_env_bool("FF_ADMIN_ALERTS", True),
            ff_auto_approve_organic=_env_bool("FF_AUTO_APPROVE_ORGANIC", False),
            retrospective_ttl_hours=max(1, min(720, _env_int("RETROSPECTIVE_TTL_HOURS", 48))),
            version_rating_min_samples=max(1, min(50, _env_int("VERSION_RATING_MIN_SAMPLES", 3))),
            search_negative_cache_minutes=max(1, min(1440, _env_int("SEARCH_NEGATIVE_CACHE_MINUTES", 30))),
            catalog_default_song_duration_s=max(60, min(600, _env_int("CATALOG_DEFAULT_SONG_DURATION_S", 220))),
            data_retention_days=max(7, min(365, _env_int("DATA_RETENTION_DAYS", 90))),
            fixed_test_room_code=(
                "".join(ch for ch in os.environ.get("FIXED_TEST_ROOM_CODE", "TESTE1").upper() if ch.isalnum())[:12]
                or "TESTE1"
            ),
            fixed_test_room_name=os.environ.get("FIXED_TEST_ROOM_NAME", "Sala Fixa de Testes").strip()[:80]
            or "Sala Fixa de Testes",
        )
