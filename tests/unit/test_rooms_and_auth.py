"""Tests for room creation, anonymous auth, roles, recovery, and platform admin."""

from __future__ import annotations

import datetime

from pikaraoke.db import session_scope
from pikaraoke.models import Room, utcnow
from pikaraoke.services.room_service import cleanup_expired_rooms


def test_landing_and_health(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert b"Meu Karaok" in resp.data

    health = client.get("/health")
    assert health.status_code == 200
    data = health.get_json()
    assert data["status"] == "ok"
    assert data["database"] == "ok"


def test_create_join_qrcode_and_reconnect(app):
    host = app.test_client()
    res = host.post("/criar", json={"room_name": "Festa Teste", "host_nickname": "Alex"})
    assert res.status_code == 201
    payload = res.get_json()
    code = payload["room_code"]
    assert len(code) == 6
    assert payload["tv_pairing_pin"]
    assert payload["admin_recovery_token"]

    # QR code returns valid PNG
    qr = host.get(f"/qrcode/{code}.png")
    assert qr.status_code == 200
    assert qr.mimetype == "image/png"
    assert qr.data.startswith(b"\x89PNG")

    # Host can access room snapshot on reconnect
    snap = host.get(f"/api/rooms/{code}/snapshot")
    assert snap.status_code == 200
    assert snap.get_json()["snapshot"]["me"]["role"] == "host"

    # Guest joins anonymously
    guest = app.test_client()
    join_res = guest.post("/entrar", json={"room_code": code, "nickname": "Maria"})
    assert join_res.status_code == 200
    guest_csrf = join_res.get_json()["csrf_token"]

    # Guest cannot invoke host-only controls
    pb = guest.post(
        f"/api/rooms/{code}/playback/skip",
        json={},
        headers={"X-CSRF-Token": guest_csrf},
    )
    assert pb.status_code == 403

    # Guest can recover host using recovery token
    rec = guest.post(
        f"/api/rooms/{code}/recover-host",
        json={"recovery_token": payload["admin_recovery_token"]},
        headers={"X-CSRF-Token": guest_csrf},
    )
    assert rec.status_code == 200
    snap2 = guest.get(f"/api/rooms/{code}/snapshot")
    assert snap2.get_json()["snapshot"]["me"]["role"] == "host"


def test_room_lock_and_max_participants(app):
    host = app.test_client()
    res = host.post("/criar", json={"room_name": "Sala Lotada", "host_nickname": "Host"})
    code = res.get_json()["room_code"]
    csrf = res.get_json()["csrf_token"]

    # Lock room -> new guest rejected
    lock = host.post(
        f"/api/rooms/{code}/lock", json={"is_locked": True}, headers={"X-CSRF-Token": csrf}
    )
    assert lock.status_code == 200
    g1 = app.test_client()
    assert g1.post("/entrar", json={"room_code": code, "nickname": "Bloqueado"}).status_code == 400

    # Unlock room -> fill up to max_room_participants (5 in test config: 1 host + 4 guests)
    host.post(f"/api/rooms/{code}/lock", json={"is_locked": False}, headers={"X-CSRF-Token": csrf})
    for i in range(4):
        g = app.test_client()
        assert g.post("/entrar", json={"room_code": code, "nickname": f"Convidado {i}"}).status_code == 200

    # 6th participant rejected
    overflow = app.test_client()
    assert overflow.post("/entrar", json={"room_code": code, "nickname": "Extra"}).status_code == 400


def test_room_expiration_lifecycle(app):
    host = app.test_client()
    res = host.post("/criar", json={"room_name": "Vai Expirar", "host_nickname": "Host"})
    code = res.get_json()["room_code"]

    with session_scope() as db:
        room = db.query(Room).filter_by(code=code).one()
        room.expires_at = utcnow() - datetime.timedelta(minutes=5)

    with session_scope() as db:
        stats = cleanup_expired_rooms(db, app.config["APP_CONFIG"])
        assert stats["expired_rooms"] == 1

    assert host.get(f"/api/rooms/{code}/snapshot").status_code == 404


def test_platform_admin_auth(app):
    c = app.test_client()
    bad = c.post("/plataforma/login", data={"password": "wrong"})
    assert bad.status_code == 401

    good = c.post(
        "/plataforma/login",
        data={"password": "SuperStrongTestPassword!123"},
        follow_redirects=True,
    )
    assert good.status_code == 200
    assert b"Painel Operacional" in good.data


def test_participant_nickname_edit_and_stalled_playback_watchdog(app):
    from pikaraoke.models import PlaybackState
    from pikaraoke.services.queue_service import reap_stalled_playbacks
    from pikaraoke.services.youtube_service import upsert_song_reference

    with session_scope() as db:
        upsert_song_reference(db, "wdVid000001", "Musica Travada", duration_seconds=180)

    host = app.test_client()
    r = host.post("/criar", json={"room_name": "Watchdog", "host_nickname": "Alex"}).get_json()
    code, csrf = r["room_code"], r["csrf_token"]

    # Edit own nickname
    up = host.post(
        f"/api/rooms/{code}/me/nickname",
        json={"nickname": "Alexandre"},
        headers={"X-CSRF-Token": csrf},
    )
    assert up.status_code == 200 and up.get_json()["nickname"] == "Alexandre"

    # Start a song, simulate TV disappearing past duration + 90s
    assert host.post(
        f"/api/rooms/{code}/queue",
        json={"video_id": "wdVid000001"},
        headers={"X-CSRF-Token": csrf},
    ).status_code == 201

    with session_scope() as db:
        room = db.query(Room).filter_by(code=code).one()
        st = db.get(PlaybackState, room.id)
        assert st is not None and st.is_playing is True
        st.started_at = utcnow() - datetime.timedelta(seconds=400)
        st.updated_at = utcnow() - datetime.timedelta(seconds=120)

    with session_scope() as db:
        advanced = reap_stalled_playbacks(db, app.config["APP_CONFIG"])
        assert advanced == 1

    snap = host.get(f"/api/rooms/{code}/snapshot").get_json()["snapshot"]
    assert snap["now_playing"]["is_playing"] is False
