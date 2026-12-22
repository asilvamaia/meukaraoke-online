"""Tests for queue, fair rotation, voting, TV pairing, idempotent end_song, and playback errors."""

from __future__ import annotations

from pikaraoke.db import session_scope
from pikaraoke.models import SongReference
from pikaraoke.services.youtube_service import upsert_song_reference


def _seed_extra_songs():
    with session_scope() as db:
        for idx in range(1, 6):
            upsert_song_reference(
                db,
                video_id=f"vidTest000{idx}",
                title=f"Karaoke Song {idx}",
                artist=f"Artist {idx}",
                duration_seconds=180 + idx * 10,
                is_embeddable=True,
            )


def test_queue_fair_rotation_and_limits(app):
    _seed_extra_songs()
    host = app.test_client()
    r = host.post("/criar", json={"room_name": "Rodizio", "host_nickname": "Ana"}).get_json()
    code, host_csrf = r["room_code"], r["csrf_token"]

    guest = app.test_client()
    g = guest.post("/entrar", json={"room_code": code, "nickname": "Carlos"}).get_json()
    guest_csrf = g["csrf_token"]

    # Disable autoplay so all songs stay in queue for order inspection
    host.post(
        f"/api/rooms/{code}/preferences",
        json={"autoplay": False, "enable_fair_queue": True, "limit_user_songs_by": 2},
        headers={"X-CSRF-Token": host_csrf},
    )

    # Ana queues 2 songs
    assert host.post(f"/api/rooms/{code}/queue", json={"video_id": "vidTest0001"}, headers={"X-CSRF-Token": host_csrf}).status_code == 201
    assert host.post(f"/api/rooms/{code}/queue", json={"video_id": "vidTest0002"}, headers={"X-CSRF-Token": host_csrf}).status_code == 201
    # Ana's 3rd song hits per-user limit (2)
    assert host.post(f"/api/rooms/{code}/queue", json={"video_id": "vidTest0003"}, headers={"X-CSRF-Token": host_csrf}).status_code == 400
    # Duplicate song rejected
    assert guest.post(f"/api/rooms/{code}/queue", json={"video_id": "vidTest0001"}, headers={"X-CSRF-Token": guest_csrf}).status_code == 400

    # Carlos queues a song -> fair queue inserts Carlos between Ana's 1st and 2nd song!
    assert guest.post(
        f"/api/rooms/{code}/queue",
        json={"video_id": "vidTest0003", "duet_partner": "Bia"},
        headers={"X-CSRF-Token": guest_csrf},
    ).status_code == 201

    snap = host.get(f"/api/rooms/{code}/snapshot").get_json()["snapshot"]
    singers = [q["singer_name"] for q in snap["queue"]]
    assert singers == ["Ana", "Carlos", "Ana"]
    assert snap["queue"][1]["duet_partner_name"] == "Bia"


def test_voting_and_idempotent_tv_song_ended(app, socketio):
    _seed_extra_songs()
    host = app.test_client()
    r = host.post("/criar", json={"room_name": "Palco TV", "host_nickname": "Ana"}).get_json()
    code, host_csrf, pin = r["room_code"], r["csrf_token"], r["tv_pairing_pin"]

    guest = app.test_client()
    g = guest.post("/entrar", json={"room_code": code, "nickname": "Beto"}).get_json()
    guest_csrf = g["csrf_token"]

    # Enqueue 2 songs (1st auto-starts)
    host.post(f"/api/rooms/{code}/queue", json={"video_id": "vidTest0001"}, headers={"X-CSRF-Token": host_csrf})
    guest.post(f"/api/rooms/{code}/queue", json={"video_id": "vidTest0002"}, headers={"X-CSRF-Token": guest_csrf})

    snap1 = host.get(f"/api/rooms/{code}/snapshot").get_json()["snapshot"]
    pb_id_1 = snap1["now_playing"]["playback_id"]
    assert snap1["now_playing"]["video_id"] == "vidTest0001"
    assert len(snap1["queue"]) == 1

    # Audience voting: 1 vote per participant, duplicate rejected
    v1 = host.post(f"/api/rooms/{code}/vote", json={"score": 9}, headers={"X-CSRF-Token": host_csrf})
    assert v1.status_code == 200
    assert host.post(f"/api/rooms/{code}/vote", json={"score": 10}, headers={"X-CSRF-Token": host_csrf}).status_code == 400
    v2 = guest.post(f"/api/rooms/{code}/vote", json={"score": 7}, headers={"X-CSRF-Token": guest_csrf})
    assert v2.status_code == 200
    assert v2.get_json()["vote_avg"] == 8.0

    # Pair TV with invalid PIN -> 403
    tv = app.test_client()
    assert tv.post(f"/tv/{code}/parear", json={"pairing_pin": "WRONG1"}).status_code == 403
    # Pair TV with valid PIN -> 200
    assert tv.post(f"/tv/{code}/parear", json={"pairing_pin": pin}).status_code == 200

    # Guest socket cannot end song!
    ws_guest = socketio.test_client(app, flask_test_client=guest)
    ws_guest.emit("join_party", {"room_code": code, "mode": "participant"})
    ws_guest.emit("tv_song_ended", {"playback_id": pb_id_1, "reason": "complete"})
    assert host.get(f"/api/rooms/{code}/snapshot").get_json()["snapshot"]["now_playing"]["playback_id"] == pb_id_1

    # Authorized master TV ends song TWICE with same playback_id -> advances ONLY ONCE!
    ws_tv = socketio.test_client(app, flask_test_client=tv)
    join_tv = ws_tv.emit("join_party", {"room_code": code, "mode": "tv"}, callback=True)
    assert join_tv["ok"] is True and join_tv["is_master"] is True

    ws_tv.emit("tv_song_ended", {"playback_id": pb_id_1, "reason": "complete", "fun_score": 88})
    ws_tv.emit("tv_song_ended", {"playback_id": pb_id_1, "reason": "complete", "fun_score": 88})

    snap2 = host.get(f"/api/rooms/{code}/snapshot").get_json()["snapshot"]
    assert snap2["now_playing"]["video_id"] == "vidTest0002"
    assert snap2["now_playing"]["playback_id"] != pb_id_1
    assert len(snap2["queue"]) == 0

    # History recorded once with audience average 8.0
    hist = host.get(f"/api/rooms/{code}/history").get_json()["history"]
    assert len(hist) == 1
    assert hist[0]["audience_score"] == 8.0
    assert hist[0]["fun_score"] == 88

    # TV reports removed video error (100) on song 2 -> marks unembeddable & clears stage
    pb_id_2 = snap2["now_playing"]["playback_id"]
    ws_tv.emit("tv_playback_error", {"playback_id": pb_id_2, "video_id": "vidTest0002", "error_code": 100})
    snap3 = host.get(f"/api/rooms/{code}/snapshot").get_json()["snapshot"]
    assert snap3["now_playing"]["is_playing"] is False
    with session_scope() as db:
        ref = db.get(SongReference, "vidTest0002")
        assert ref is not None and ref.is_embeddable is False
