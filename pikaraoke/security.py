"""Security utilities: tokens, hashing, sanitization, CSRF, rate limiting, and headers."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from collections import deque
from urllib.parse import parse_qs, unquote, urlparse

from flask import Response, current_app, g, request

ROOM_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
ROOM_CODE_LENGTH = 6
YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
YOUTUBE_PLAYLIST_RE = re.compile(r"^[A-Za-z0-9_-]{10,64}$")
CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
ALLOWED_YOUTUBE_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
        "www.youtube-nocookie.com",
    }
)


def generate_room_code(length: int = ROOM_CODE_LENGTH) -> str:
    return "".join(secrets.choice(ROOM_CODE_ALPHABET) for _ in range(length))


def generate_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def generate_pairing_pin(length: int = 6) -> str:
    return "".join(secrets.choice(ROOM_CODE_ALPHABET) for _ in range(length))


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def verify_token_hash(token: str, expected_hash: str) -> bool:
    if not token or not expected_hash:
        return False
    return hmac.compare_digest(hash_token(token), expected_hash)


def sanitize_text(value: str | None, max_len: int = 80) -> str:
    """Strip control characters, collapse whitespace, and cap length."""
    if not value:
        return ""
    cleaned = CONTROL_CHARS_RE.sub("", str(value))
    cleaned = " ".join(cleaned.split())
    return cleaned[:max_len].strip()


def sanitize_room_code(code: str | None) -> str:
    if not code:
        return ""
    return re.sub(r"[^A-Za-z0-9]", "", str(code)).upper()[:12]


def extract_youtube_video_id(raw: str | None) -> str | None:
    """Safely extract an 11-char YouTube video ID from an ID or YouTube URL (SSRF-safe)."""
    if not raw:
        return None
    text = raw.strip()
    if YOUTUBE_ID_RE.match(text):
        return text
    try:
        parsed = urlparse(text)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_YOUTUBE_HOSTS:
        return None
    if host == "youtu.be":
        candidate = parsed.path.lstrip("/").split("/")[0]
        return candidate if YOUTUBE_ID_RE.match(candidate) else None
    qs = parse_qs(parsed.query)
    if "v" in qs and qs["v"]:
        candidate = qs["v"][0]
        if YOUTUBE_ID_RE.match(candidate):
            return candidate
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) >= 2 and parts[0] in ("embed", "shorts", "live", "v"):
        candidate = parts[1]
        if YOUTUBE_ID_RE.match(candidate):
            return candidate
    return None


def extract_youtube_playlist_id(raw: str | None) -> str | None:
    """Safely extract a YouTube playlist ID from a YouTube URL."""
    if not raw:
        return None
    try:
        parsed = urlparse(raw.strip())
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_YOUTUBE_HOSTS:
        return None
    qs = parse_qs(parsed.query)
    if "list" in qs and qs["list"]:
        pid = qs["list"][0]
        if YOUTUBE_PLAYLIST_RE.match(pid):
            return pid
    return None


def extract_youtube_channel_ref(raw: str | None) -> tuple[str, str] | None:
    """Safely extract ('handle', name) or ('id', UC...) from a YouTube channel URL (SSRF-safe)."""
    if not raw:
        return None
    text = raw.strip()
    if text.startswith("@") and len(text) > 1:
        return ("handle", sanitize_text(unquote(text[1:]), 100))
    if re.match(r"^UC[A-Za-z0-9_-]{20,30}$", text):
        return ("id", text)
    try:
        parsed = urlparse(text)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_YOUTUBE_HOSTS:
        return None
    parts = [unquote(p) for p in parsed.path.split("/") if p]
    if not parts:
        return None
    if parts[0].startswith("@") and len(parts[0]) > 1:
        return ("handle", sanitize_text(parts[0][1:], 100))
    if parts[0] == "channel" and len(parts) >= 2 and re.match(r"^UC[A-Za-z0-9_-]{20,30}$", parts[1]):
        return ("id", parts[1])
    return None


def get_client_ip() -> str:
    """Resolve client IP strictly from request.remote_addr (set by ProxyFix only when trusted)."""
    return (request.remote_addr or "127.0.0.1")[:64]


def get_csp_nonce() -> str:
    """Return a per-request cryptographic nonce for strict CSP script-src."""
    nonce = getattr(g, "csp_nonce", None)
    if not nonce:
        nonce = secrets.token_urlsafe(16)
        g.csp_nonce = nonce
    return nonce


def session_cookie_name(room_code: str) -> str:
    return f"mko_s_{sanitize_room_code(room_code)}"


def tv_cookie_name(room_code: str) -> str:
    return f"mko_tv_{sanitize_room_code(room_code)}"


def set_secure_cookie(response: Response, name: str, value: str, max_age: int) -> None:
    cfg = current_app.config["APP_CONFIG"]
    response.set_cookie(
        name,
        value,
        max_age=max_age,
        httponly=True,
        secure=cfg.cookie_secure,
        samesite="Lax",
        path="/",
    )


def clear_secure_cookie(response: Response, name: str) -> None:
    cfg = current_app.config["APP_CONFIG"]
    response.delete_cookie(name, path="/", samesite="Lax", secure=cfg.cookie_secure)


class RateLimiter:
    """Sliding-window in-memory rate limiter with optional Redis backing."""

    def __init__(self, redis_url: str = "") -> None:
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = {}
        self._redis = None
        if redis_url:
            try:
                import redis

                client = redis.from_url(redis_url, socket_connect_timeout=2, socket_timeout=2)
                client.ping()
                self._redis = client
            except Exception:
                self._redis = None

    @property
    def redis_connected(self) -> bool:
        """Whether the initial Redis ping succeeded."""
        return self._redis is not None

    def allow(self, key: str, limit: int, window_seconds: int) -> bool:
        if limit <= 0:
            return True
        now = time.time()
        if self._redis is not None:
            try:
                rkey = f"mko:rl:{key}"
                pipe = self._redis.pipeline()
                pipe.zremrangebyscore(rkey, 0, now - window_seconds)
                pipe.zadd(rkey, {f"{now}:{secrets.token_hex(4)}": now})
                pipe.zcard(rkey)
                pipe.expire(rkey, window_seconds + 5)
                _, _, count, _ = pipe.execute()
                return int(count) <= limit
            except Exception:
                pass
        with self._lock:
            bucket = self._buckets.setdefault(key, deque())
            cutoff = now - window_seconds
            while bucket and bucket[0] < cutoff:
                bucket.popleft()
            if len(bucket) >= limit:
                return False
            bucket.append(now)
            # Periodic bound on dictionary size
            if len(self._buckets) > 10000:
                stale = [k for k, v in self._buckets.items() if not v or v[-1] < cutoff]
                for k in stale[:2000]:
                    self._buckets.pop(k, None)
            return True

    def clear(self) -> None:
        with self._lock:
            self._buckets.clear()


def apply_security_headers(response: Response) -> Response:
    """Attach mandatory security headers with nonce-based strict CSP (no unsafe-inline scripts)."""
    nonce = get_csp_nonce()
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), geolocation=(), payment=()")
    csp = (
        "default-src 'self'; "
        f"script-src 'self' 'nonce-{nonce}' https://www.youtube.com https://s.ytimg.com "
        "https://www.googletagmanager.com "
        "https://pagead2.googlesyndication.com https://googleads.g.doubleclick.net "
        "https://adservice.google.com https://tpc.googlesyndication.com "
        "https://ep1.adtrafficquality.google https://ep2.adtrafficquality.google; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com data:; "
        "img-src 'self' data: https:; "
        "frame-src 'self' https://www.youtube.com https://www.youtube-nocookie.com "
        "https://googleads.g.doubleclick.net https://tpc.googlesyndication.com "
        "https://*.googlesyndication.com https://*.doubleclick.net https://www.google.com "
        "https://ep2.adtrafficquality.google; "
        "connect-src 'self' ws: wss: https://www.googletagmanager.com "
        "https://www.google-analytics.com https://*.google-analytics.com https://*.analytics.google.com "
        "https://pagead2.googlesyndication.com "
        "https://googleads.g.doubleclick.net https://adservice.google.com "
        "https://ep1.adtrafficquality.google https://ep2.adtrafficquality.google https://*.google.com; "
        "media-src 'self' blob:;"
    )
    response.headers.setdefault("Content-Security-Policy", csp)
    if request.is_secure or request.headers.get("X-Forwarded-Proto", "") == "https":
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )
    return response
