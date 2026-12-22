"""Security, CSRF, SSRF, and strict multi-tenant REST & WebSocket isolation tests."""

from __future__ import annotations

from pikaraoke.security import extract_youtube_video_id, sanitize_text


def test_cross_room_rest_isolation(app):
    client_a = app.test_client()
    client_b = app.test_client()

    ra = client_a.post("/criar", json={"room_name": "Festa A", "host_nickname": "Ana"}).get_json()
    rb = client_b.post("/criar", json={"room_name": "Festa B", "host_nickname": "Beto"}).get_json()
    code_a, csrf_a = ra["room_code"], ra["csrf_token"]
    code_b = rb["room_code"]

    # Client A CANNOT read or mutate Room B
    assert client_a.get(f"/api/rooms/{code_b}/snapshot").status_code == 401
    assert client_a.get(f"/api/rooms/{code_b}/history").status_code == 401
    assert (
        client_a.post(
            f"/api/rooms/{code_b}/queue",
            json={"video_id": "dQw4w9WgXcQ"},
            headers={"X-CSRF-Token": csrf_a},
        ).status_code
        == 401
    )
    assert (
        client_a.post(
            f"/api/rooms/{code_b}/close",
            json={},
            headers={"X-CSRF-Token": csrf_a},
        ).status_code
        == 401
    )
    # Client A still works in Room A
    assert client_a.get(f"/api/rooms/{code_a}/snapshot").status_code == 200


def test_cross_room_websocket_isolation(app, socketio):
    client_a = app.test_client()
    client_b = app.test_client()
    ra = client_a.post("/criar", json={"room_name": "WS A", "host_nickname": "Ana"}).get_json()
    rb = client_b.post("/criar", json={"room_name": "WS B", "host_nickname": "Beto"}).get_json()

    ws_a = socketio.test_client(app, flask_test_client=client_a)
    ws_b = socketio.test_client(app, flask_test_client=client_b)

    # Client A cannot join Room B via WebSocket
    denied = ws_a.emit("join_party", {"room_code": rb["room_code"], "mode": "participant"}, callback=True)
    assert denied["ok"] is False

    # Join their own respective rooms
    ok_a = ws_a.emit("join_party", {"room_code": ra["room_code"], "mode": "participant"}, callback=True)
    ok_b = ws_b.emit("join_party", {"room_code": rb["room_code"], "mode": "participant"}, callback=True)
    assert ok_a["ok"] is True
    assert ok_b["ok"] is True

    ws_a.get_received()
    ws_b.get_received()

    # Reaction in Room A must NOT leak to Room B
    ws_a.emit("send_reaction", {"emoji": "🔥"})
    rec_a = [e for e in ws_a.get_received() if e["name"] == "tv_reaction"]
    rec_b = [e for e in ws_b.get_received() if e["name"] == "tv_reaction"]
    assert len(rec_a) == 1
    assert len(rec_b) == 0


def test_csrf_required_on_mutations(app):
    host = app.test_client()
    r = host.post("/criar", json={"room_name": "CSRF", "host_nickname": "Host"}).get_json()
    code = r["room_code"]

    # Missing CSRF token -> 403
    res = host.post(f"/api/rooms/{code}/queue", json={"video_id": "dQw4w9WgXcQ"})
    assert res.status_code == 403


def test_security_headers_present(client):
    resp = client.get("/")
    assert resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert resp.headers.get("X-Frame-Options") == "SAMEORIGIN"
    csp = resp.headers.get("Content-Security-Policy", "")
    assert "script-src 'self' 'nonce-" in csp
    # Ensure unsafe-inline is NOT present in script-src
    script_directive = [d.strip() for d in csp.split(";") if d.strip().startswith("script-src")][0]
    assert "'unsafe-inline'" not in script_directive
    assert "Referrer-Policy" in resp.headers


def test_forged_xff_cannot_bypass_rate_limit(app):
    c = app.test_client()
    # Exhaust join rate limit (25/min) while spoofing a different X-Forwarded-For every request
    statuses = []
    for i in range(27):
        resp = c.post(
            "/entrar",
            json={"room_code": "NOPE99", "nickname": "Bot"},
            headers={"X-Forwarded-For": f"10.0.0.{i + 1}"},
        )
        statuses.append(resp.status_code)
    assert 429 in statuses


def test_websocket_numeric_validation_and_health_and_logout_csrf(app, socketio):
    # /health should not leak version or active_rooms
    h = app.test_client().get("/health").get_json()
    assert set(h.keys()) == {"status", "database"}

    # /plataforma/logout requires CSRF
    adm = app.test_client()
    adm.post("/plataforma/login", data={"password": "SuperStrongTestPassword!123"})
    assert adm.post("/plataforma/logout").status_code == 403

    # WebSocket rejects inf/nan/huge positions without crashing
    host = app.test_client()
    r = host.post("/criar", json={"room_name": "NumVal", "host_nickname": "Ana"}).get_json()
    code, pin = r["room_code"], r["tv_pairing_pin"]
    tv = app.test_client()
    tv.post(f"/tv/{code}/parear", json={"pairing_pin": pin})
    ws_tv = socketio.test_client(app, flask_test_client=tv)
    ws_tv.emit("join_party", {"room_code": code, "mode": "tv"})
    ws_tv.emit("tv_playback_position", {"playback_id": "x", "position": float("inf"), "duration": float("nan")})
    ws_tv.emit("tv_playback_error", {"playback_id": "x", "video_id": "dQw4w9WgXcQ", "error_code": "not-a-number"})
    assert ws_tv.is_connected()


def test_production_config_requires_secrets(monkeypatch):
    import pytest
    from pikaraoke.config import Config

    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    with pytest.raises(RuntimeError):
        Config.from_env()


def test_ssrf_and_sanitization():
    assert extract_youtube_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert extract_youtube_video_id("https://youtu.be/dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert extract_youtube_video_id("dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    # Reject non-YouTube / internal SSRF targets
    assert extract_youtube_video_id("http://169.254.169.254/latest/meta-data/") is None
    assert extract_youtube_video_id("http://localhost:8080/health") is None
    assert extract_youtube_video_id("file:///etc/passwd") is None
    assert sanitize_text("  Olá\x00\x07   Mundo  ", 20) == "Olá Mundo"
