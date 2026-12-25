import datetime
from unittest.mock import patch

from pikaraoke.app import _log_release
from pikaraoke.db import session_scope
from pikaraoke.models import (
    DeviceMetric, Room, RoomRetrospective, SearchLog, UserFeedback, utcnow,
)
from pikaraoke.services.retention import purge_batch
from pikaraoke.services.room_service import cleanup_expired_rooms, create_room


def test_room_idle_and_closed_retention(app):
    cfg = app.config["APP_CONFIG"]
    with session_scope() as db:
        first = create_room(db, "Festa um", "Ana", cfg)["room"]
        other = create_room(db, "Festa dois", "Bia", cfg)["room"]
        first.expires_at = utcnow() - datetime.timedelta(seconds=1)
        db.flush()
        cleanup_expired_rooms(db, cfg)
        assert first.status == "expired" and other.status == "active"
        assert db.get(Room, first.id) is first
        first.closed_at = utcnow() - datetime.timedelta(seconds=cfg.room_retention_seconds + 1)
        db.flush()
        cleanup_expired_rooms(db, cfg)
        assert db.get(Room, first.id) is None
        assert db.get(Room, other.id) is other


def test_retention_preview_then_purge(app):
    cfg = app.config["APP_CONFIG"]
    now = utcnow()
    with session_scope() as db:
        for i, days in enumerate([cfg.data_retention_days + 1, 0]):
            date = now - datetime.timedelta(days=days)
            room = create_room(db, f"Grupo {i}", "Ana", cfg)["room"]
            db.add_all([
                UserFeedback(message="teste", created_at=date),
                SearchLog(normalized_query="teste", room_hash="abc", created_at=date),
                DeviceMetric(day_key=date.date().isoformat(), platform="test", browser="test"),
                RoomRetrospective(room_id=room.id, share_token=f"test-{i}",
                                  expires_at=date + datetime.timedelta(hours=1)),
            ])
        db.flush()
        models = [UserFeedback, SearchLog, DeviceMetric, RoomRetrospective]
        expected = {m.__tablename__: 1 for m in models}
        assert purge_batch(db, cfg) == expected
        assert all(db.query(m).count() == 2 for m in models)
        assert purge_batch(db, cfg, apply=True) == expected
        assert all(db.query(m).count() == 1 for m in models)
        assert not any(purge_batch(db, cfg, apply=True).values())


def test_release_log(app, monkeypatch):
    monkeypatch.setenv("RELEASE_SHA", "bad-value")
    monkeypatch.setenv("RELEASE_VERSION", "1.2.3")
    with patch("pikaraoke.app.logging.info") as info:
        _log_release(app.config["APP_CONFIG"], app.config["RATE_LIMITER"])
    args = info.call_args.args
    message = args[0] % args[1:]
    assert "commit=unknown version=1.2.3" in message
    assert "redis=disabled" in message and "idle_seconds=3600" in message
    assert app.config["APP_CONFIG"].secret_key not in message
