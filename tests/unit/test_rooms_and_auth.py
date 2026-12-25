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


def test_only_song_owner_or_host_can_skip_and_mobile_host_claim(app):
    from pikaraoke.services.youtube_service import upsert_song_reference

    with session_scope() as db:
        upsert_song_reference(db, "ownVid00001", "Musica do Joao", duration_seconds=200)
        upsert_song_reference(db, "ownVid00002", "Musica da Maria", duration_seconds=200)

    tv_creator = app.test_client()
    r = tv_creator.post("/criar", json={"room_name": "Sala TV", "host_nickname": "TV"}).get_json()
    code, host_code = r["room_code"], r["admin_recovery_token"]

    guest1 = app.test_client()
    g1 = guest1.post("/entrar", json={"room_code": code, "nickname": "Joao"}).get_json()
    csrf1 = g1["csrf_token"]

    guest2 = app.test_client()
    g2 = guest2.post("/entrar", json={"room_code": code, "nickname": "Maria"}).get_json()
    csrf2 = g2["csrf_token"]

    # Joao queues song 1 (auto-starts), Maria queues song 2
    assert guest1.post(f"/api/rooms/{code}/queue", json={"video_id": "ownVid00001"}, headers={"X-CSRF-Token": csrf1}).status_code == 201
    assert guest2.post(f"/api/rooms/{code}/queue", json={"video_id": "ownVid00002"}, headers={"X-CSRF-Token": csrf2}).status_code == 201

    # Maria CANNOT skip Joao's song -> 403
    assert guest2.post(f"/api/rooms/{code}/playback/skip", json={}, headers={"X-CSRF-Token": csrf2}).status_code == 403

    # Joao CAN skip his own playing song -> 200 and advances to Maria's song!
    snap1 = guest1.get(f"/api/rooms/{code}/snapshot").get_json()["snapshot"]
    assert snap1["now_playing"]["can_skip_current"] is True
    assert guest1.post(f"/api/rooms/{code}/playback/skip", json={}, headers={"X-CSRF-Token": csrf1}).status_code == 200
    snap_after = guest2.get(f"/api/rooms/{code}/snapshot").get_json()["snapshot"]
    assert snap_after["now_playing"]["video_id"] == "ownVid00002"

    # Guest2 claims Host role on mobile using lowercase code without hyphen
    claim = guest2.post(
        f"/api/rooms/{code}/recover-host",
        json={"recovery_token": host_code.replace("-", "").lower()},
        headers={"X-CSRF-Token": csrf2},
    )
    assert claim.status_code == 200
    assert claim.get_json()["snapshot"]["me"]["role"] == "host"


def test_unified_tv_connect_route_with_code_and_pin(app):
    host = app.test_client()
    r = host.post("/criar", json={"room_name": "Telao Sala", "host_nickname": "Alex"}).get_json()
    code, pin = r["room_code"], r["tv_pairing_pin"]

    tv = app.test_client()
    assert tv.get("/tv").status_code == 200
    # Wrong PIN -> 403
    bad = tv.post("/tv", data={"room_code": code, "pairing_pin": "000000"})
    assert bad.status_code == 403
    # Valid Code + PIN -> redirects to /tv/<CODE> and authenticates TV
    ok = tv.post("/tv", data={"room_code": code, "pairing_pin": pin}, follow_redirects=False)
    assert ok.status_code == 302 and f"/tv/{code}" in ok.headers["Location"]
    tv_page = tv.get(f"/tv/{code}")
    assert tv_page.status_code == 200 and b"Iniciar Tela da TV" in tv_page.data


def test_lay_user_usability_elements_in_room_and_tv(app):
    host = app.test_client()
    r = host.post("/criar", json={"room_name": "Festa Facil", "host_nickname": "Ana"}).get_json()
    code = r["room_code"]

    room_page = host.get(f"/festa/{code}?nova=1")
    assert room_page.status_code == 200
    html = room_page.data.decode("utf-8")
    assert 'id="host-quickstart-card"' in html
    assert 'id="no-tv-banner"' in html
    assert "mko-genre-strip" in html
    assert "mko-search-options" in html
    assert 'id="btn-open-host-tab"' in html
    assert "https://wa.me/?text=" in html
    # Bottom nav should have 5 spacious tabs (Host moved to top crown button)
    assert html.count('class="mko-nav-btn') == 5

    tv_page = host.get(f"/tv/{code}")
    assert tv_page.status_code == 200
    tv_html = tv_page.data.decode("utf-8")
    assert 'id="btn-activate-tv"' in tv_html
    assert "autofocus" in tv_html


def test_fixed_test_room_in_platform_admin_and_never_expires(app):
    import datetime
    import re
    from sqlalchemy import select
    from pikaraoke.db import session_scope
    from pikaraoke.models import Room, utcnow
    from pikaraoke.services.room_service import (
        cleanup_expired_rooms,
        derive_fixed_test_host_code,
        derive_fixed_test_tv_pin,
    )

    cfg = app.config["APP_CONFIG"]
    anon = app.test_client()
    assert anon.post("/plataforma/test-room/open-host").status_code == 401
    assert anon.post("/plataforma/test-room/open-tv").status_code == 401
    assert anon.post("/plataforma/test-room/reset").status_code == 401

    adm = app.test_client()
    res = adm.post("/plataforma/login", data={"password": "SuperStrongTestPassword!123"}, follow_redirects=True)
    assert res.status_code == 200
    html = res.data.decode("utf-8")
    expected_host_code = derive_fixed_test_host_code(cfg)
    expected_tv_pin = derive_fixed_test_tv_pin(cfg)
    assert 'id="sala-testes"' in html
    assert cfg.fixed_test_room_code in html
    assert expected_host_code in html
    assert expected_tv_pin in html
    # Fixed test room must NOT pollute real active parties count or table
    assert "Nenhuma festa ativa no momento." in html

    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m, "CSRF token should be present on platform dashboard"
    csrf = m.group(1)

    # CSRF protection enforced
    assert adm.post("/plataforma/test-room/open-host").status_code == 403

    # 1-click open as host
    open_host = adm.post("/plataforma/test-room/open-host", data={"csrf_token": csrf}, follow_redirects=False)
    assert open_host.status_code == 302 and f"/festa/{cfg.fixed_test_room_code}" in open_host.headers["Location"]
    host_page = adm.get(f"/festa/{cfg.fixed_test_room_code}")
    assert host_page.status_code == 200 and b"host-quickstart-card" in host_page.data

    # 1-click open TV
    open_tv = adm.post("/plataforma/test-room/open-tv", data={"csrf_token": csrf}, follow_redirects=False)
    assert open_tv.status_code == 302 and f"/tv/{cfg.fixed_test_room_code}" in open_tv.headers["Location"]
    tv_page = adm.get(f"/tv/{cfg.fixed_test_room_code}")
    assert tv_page.status_code == 200 and b"Iniciar Tela da TV" in tv_page.data

    # Cleanup never expires or purges the fixed test room even if expires_at were in the past
    with session_scope() as db:
        room = db.execute(select(Room).where(Room.code == cfg.fixed_test_room_code)).scalar_one()
        room.expires_at = utcnow() - datetime.timedelta(hours=5)
        db.flush()
        stats = cleanup_expired_rooms(db, cfg)
        assert stats["expired_rooms"] == 0
        db.refresh(room)
        assert room.status == "active"

    # Reset preserves fixed credentials
    reset_resp = adm.post("/plataforma/test-room/reset", data={"csrf_token": csrf}, follow_redirects=True)
    assert reset_resp.status_code == 200
    reset_html = reset_resp.data.decode("utf-8")
    assert expected_host_code in reset_html
    assert expected_tv_pin in reset_html
