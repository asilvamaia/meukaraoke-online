"""Pytest fixtures for Meu Karaoke Online."""

from __future__ import annotations

import pytest

from pikaraoke.app import create_app
from pikaraoke.config import Config


@pytest.fixture
def app_and_socketio():
    cfg = Config(
        app_name="meukaraoke-online-test",
        app_env="testing",
        public_base_url="http://localhost:8080",
        secret_key="test-secret-key-not-for-production",
        database_url="sqlite:///:memory:",
        redis_url="",
        youtube_api_key="",
        youtube_daily_quota=1000,
        room_idle_timeout=3600,
        room_retention_seconds=3600,
        max_room_participants=5,
        max_queue_size=20,
        session_ttl_seconds=3600,
        platform_admin_password="SuperStrongTestPassword!123",
        port=8080,
        cookie_secure=False,
        cors_allowed_origins="*",
        max_content_length=512 * 1024,
        log_level="WARNING",
    )
    app, socketio = create_app(config_override=cfg, start_background_workers=False)
    app.config["TESTING"] = True
    return app, socketio


@pytest.fixture
def app(app_and_socketio):
    return app_and_socketio[0]


@pytest.fixture
def socketio(app_and_socketio):
    return app_and_socketio[1]


@pytest.fixture
def client(app):
    return app.test_client()
