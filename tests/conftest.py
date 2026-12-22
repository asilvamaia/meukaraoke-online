"""Pytest fixtures for Meu Karaoke Online."""

from __future__ import annotations

import pytest

from pikaraoke.app import create_app
from pikaraoke.config import Config


@pytest.fixture
def app_and_socketio(tmp_path):
    db_file = tmp_path / "test_mko.db"
    cfg = Config(
        app_name="meukaraoke-online-test",
        app_env="testing",
        public_base_url="http://localhost:8080",
        secret_key="test-secret-key-not-for-production",
        database_url=f"sqlite:///{db_file.as_posix()}",
        redis_url="",
        youtube_api_key="",
        youtube_daily_quota=1000,
        youtube_search_daily_limit=10,
        youtube_general_daily_limit=1000,
        catalog_enabled=True,
        catalog_initial_target=10000,
        catalog_validation_batch_size=50,
        catalog_validation_interval_hours=24,
        catalog_metadata_max_age_days=30,
        catalog_auto_import_enabled=True,
        room_idle_timeout=3600,
        room_retention_seconds=3600,
        max_room_participants=5,
        max_queue_size=20,
        session_ttl_seconds=3600,
        platform_admin_password="SuperStrongTestPassword!123",
        port=8080,
        cookie_secure=False,
        trust_proxy_hops=0,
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
