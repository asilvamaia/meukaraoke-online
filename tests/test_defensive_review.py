"""Defensive review integration tests: retrospective HTTP routes, privacy stripping,
version rating validation, cross-room isolation, prod config guardrails, and Alembic 0003.
"""

from __future__ import annotations

import datetime
import os
import subprocess
import sys

import pytest

from pikaraoke.config import Config
from pikaraoke.db import session_scope
from pikaraoke.models import (
    Participant,
    ParticipantSession,
    PlayHistory,
    PlaybackState,
    Room,
    RoomRetrospective,
    utcnow,
)
from pikaraoke.services.catalog_service import upsert_catalog_entry


def _create_room_and_login(client, name: str = "Festa Teste", host: str = "Anfitriao"):
    resp = client.post("/criar", data={"room_name": name, "host_nickname": host}, follow_redirects=False)
    assert resp.status_code in (302, 303), resp.get_data(as_text=True)[:300]
    with client.application.app_context(), session_scope() as db:
        room = db.query(Room).order_by(Room.created_at.desc()).first()
        sess = (
            db.query(ParticipantSession)
            .filter_by(room_id=room.id)
            .order_by(ParticipantSession.created_at.desc())
            .first()
        )
        return room.id, room.code, sess.csrf_token


def test_retrospective_http_lifecycle_csrf_roles_and_privacy(client, app):
    # 1. Host creates room
    room_id, code, host_csrf = _create_room_and_login(client, name="Festa VIP", host="Carlos")

    # Seed completed play with votes so awards contain winner nickname "Carlos"
    with app.app_context(), session_scope() as db:
        db.add(
            PlayHistory(
                room_id=room_id,
                playback_id="pb-retro-1",
                video_id="vidRetro123",
                title="Evidências",
                singer_name="Carlos",
                end_reason="complete",
                vote_count=3,
                audience_score=9.4,
            )
        )

    # 2. Missing CSRF rejected (403)
    res_nocsrf = client.post(f"/api/rooms/{code}/retrospective", json={})
    assert res_nocsrf.status_code == 403

    # 3. Host creates retrospective with valid CSRF (200)
    res_ok = client.post(
        f"/api/rooms/{code}/retrospective",
        headers={"X-CSRF-Token": host_csrf},
        json={},
    )
    assert res_ok.status_code == 200
    payload = res_ok.get_json()
    assert payload["ok"] is True
    tok = payload["share_token"]

    # 4. Public read-only view starts with hide_participants=True BY DEFAULT (LGPD privacy-by-default)
    assert payload["hide_participants"] is True
    view_default = client.get(f"/retrospectiva/{tok}")
    assert view_default.status_code == 200
    html_def = view_default.get_data(as_text=True)
    assert "Festa VIP" in html_def
    assert "Carlos" not in html_def  # Hidden by default server-side!
    assert code not in html_def

    # 5. Host explicitly opts in to show nicknames (hide_participants=False)
    t_show = client.post(
        f"/api/rooms/{code}/retrospective/toggle",
        headers={"X-CSRF-Token": host_csrf},
        json={"hide_participants": False},
    )
    assert t_show.status_code == 200
    view1 = client.get(f"/retrospectiva/{tok}")
    assert view1.status_code == 200
    html1 = view1.get_data(as_text=True)
    assert "Carlos" in html1
    assert code not in html1

    # 5b. Host re-enables hide_participants=True => server strips "Carlos" from HTML AND JSON blob!
    t1 = client.post(
        f"/api/rooms/{code}/retrospective/toggle",
        headers={"X-CSRF-Token": host_csrf},
        json={"hide_participants": True},
    )
    assert t1.status_code == 200
    view2 = client.get(f"/retrospectiva/{tok}")
    assert view2.status_code == 200
    html2 = view2.get_data(as_text=True)
    assert "Carlos" not in html2

    # 6. Guest CANNOT create or toggle retrospective (403)
    guest_client = app.test_client()
    guest_client.post("/entrar", data={"room_code": code, "nickname": "Convidado"}, follow_redirects=False)
    with app.app_context(), session_scope() as db:
        g_part = db.query(Participant).filter_by(room_id=room_id, nickname="Convidado").one()
        g_sess = db.query(ParticipantSession).filter_by(participant_id=g_part.id).one()
        guest_csrf = g_sess.csrf_token
    assert (
        guest_client.post(
            f"/api/rooms/{code}/retrospective",
            headers={"X-CSRF-Token": guest_csrf},
            json={},
        ).status_code
        == 403
    )
    assert (
        guest_client.post(
            f"/api/rooms/{code}/retrospective/toggle",
            headers={"X-CSRF-Token": guest_csrf},
            json={"is_enabled": False},
        ).status_code
        == 403
    )

    # 7. Host disables retrospective => 404
    t2 = client.post(
        f"/api/rooms/{code}/retrospective/toggle",
        headers={"X-CSRF-Token": host_csrf},
        json={"is_enabled": False},
    )
    assert t2.status_code == 200
    assert client.get(f"/retrospectiva/{tok}").status_code == 404

    # 8. Re-enable then delete => 404
    client.post(
        f"/api/rooms/{code}/retrospective/toggle",
        headers={"X-CSRF-Token": host_csrf},
        json={"is_enabled": True},
    )
    assert client.get(f"/retrospectiva/{tok}").status_code == 200
    td = client.post(
        f"/api/rooms/{code}/retrospective/toggle",
        headers={"X-CSRF-Token": host_csrf},
        json={"delete": True},
    )
    assert td.status_code == 200
    assert td.get_json().get("deleted") is True
    assert client.get(f"/retrospectiva/{tok}").status_code == 404


def test_version_rating_validates_room_playback_and_preserves_singer_score(client, app):
    room_id, code, host_csrf = _create_room_and_login(client, name="Festa Rating", host="HostA")
    with app.app_context(), session_scope() as db:
        upsert_catalog_entry(
            db,
            youtube_video_id="RateValid12",
            youtube_title="Tempo Perdido - Legião Urbana (Karaokê)",
            title="Tempo Perdido",
            artist="Legião Urbana",
        )
        pb = db.get(PlaybackState, room_id)
        pb.playback_id = "pb-valid-1"
        pb.video_id = "RateValid12"
        db.add(
            PlayHistory(
                room_id=room_id,
                playback_id="pb-valid-1",
                video_id="RateValid12",
                title="Tempo Perdido",
                singer_name="HostA",
                end_reason="complete",
                audience_score=8.7,
                fun_score=92,
                vote_count=2,
            )
        )

    # Forged playback_id rejected (404)
    r_bad = client.post(
        f"/api/rooms/{code}/rate-version",
        headers={"X-CSRF-Token": host_csrf},
        json={"playback_id": "pb-forged-999", "video_id": "RateValid12", "category": "bad_audio"},
    )
    assert r_bad.status_code == 404

    # Mismatched video_id rejected (404)
    r_mismatch = client.post(
        f"/api/rooms/{code}/rate-version",
        headers={"X-CSRF-Token": host_csrf},
        json={"playback_id": "pb-valid-1", "video_id": "WrongVid999", "category": "bad_audio"},
    )
    assert r_mismatch.status_code == 404

    # Valid rating accepted (200)
    r_ok = client.post(
        f"/api/rooms/{code}/rate-version",
        headers={"X-CSRF-Token": host_csrf},
        json={"playback_id": "pb-valid-1", "video_id": "RateValid12", "category": "bad_audio"},
    )
    assert r_ok.status_code == 200

    # Duplicate rating rejected (409)
    r_dup = client.post(
        f"/api/rooms/{code}/rate-version",
        headers={"X-CSRF-Token": host_csrf},
        json={"playback_id": "pb-valid-1", "video_id": "RateValid12", "category": "good"},
    )
    assert r_dup.status_code == 409

    # Singer scores MUST remain completely untouched!
    with app.app_context(), session_scope() as db:
        h = db.query(PlayHistory).filter_by(playback_id="pb-valid-1").one()
        assert h.audience_score == 8.7
        assert h.fun_score == 92


def test_production_config_requires_secrets(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://online.meukaraoke.app.br")
    monkeypatch.setenv("COOKIE_SECURE", "true")
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        Config.from_env()

    monkeypatch.setenv("SECRET_KEY", "a" * 32)
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="PUBLIC_BASE_URL"):
        Config.from_env()

    monkeypatch.setenv("PUBLIC_BASE_URL", "https://online.meukaraoke.app.br")
    monkeypatch.setenv("COOKIE_SECURE", "false")
    with pytest.raises(RuntimeError, match="COOKIE_SECURE"):
        Config.from_env()


def test_alembic_0003_upgrade_downgrade_roundtrip(tmp_path):
    db_file = tmp_path / "mig_check.db"
    env = os.environ.copy()
    env["APP_ENV"] = "development"
    env["DATABASE_URL"] = f"sqlite:///{db_file.as_posix()}"
    exe = sys.executable

    r1 = subprocess.run([exe, "-m", "alembic", "upgrade", "head"], env=env, capture_output=True, text=True)
    assert r1.returncode == 0, f"upgrade failed:\nSTDOUT:\n{r1.stdout}\nSTDERR:\n{r1.stderr}"

    r2 = subprocess.run(
        [exe, "-m", "alembic", "downgrade", "0002_intelligent_catalog"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r2.returncode == 0, f"downgrade failed:\nSTDOUT:\n{r2.stdout}\nSTDERR:\n{r2.stderr}"

    r3 = subprocess.run([exe, "-m", "alembic", "upgrade", "head"], env=env, capture_output=True, text=True)
    assert r3.returncode == 0, f"re-upgrade failed:\nSTDOUT:\n{r3.stdout}\nSTDERR:\n{r3.stderr}"


def test_privacy_policy_v2_and_lgpd_data_page(client):
    r_priv = client.get("/privacidade")
    assert r_priv.status_code == 200
    html = r_priv.get_data(as_text=True)
    assert "alemaia@alemaia.com.br" in html
    assert "Versão 2.1" in html
    assert "48 hora(s)" in html
    assert "90 dia(s)" in html
    assert "LocalStorage" in html

    r_data = client.get("/privacidade/dados")
    assert r_data.status_code == 200
    dhtml = r_data.get_data(as_text=True)
    assert "Apagar todos os dados locais" in dhtml
    assert "alemaia@alemaia.com.br" in dhtml
