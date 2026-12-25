"""Automated tests for post-test evolution features (Etapas 1..9)."""

from __future__ import annotations

import datetime
import json

from pikaraoke.db import session_scope
from pikaraoke.models import (
    AdminAlert,
    NormalizationRule,
    Participant,
    PlayHistory,
    Room,
    RoomRetrospective,
    SearchLog,
    Song,
    SongVersion,
    UnmetDemand,
    UserFeedback,
    utcnow,
)
from pikaraoke.services.catalog_service import upsert_catalog_entry
from pikaraoke.services.evolution_service import (
    apply_normalization_rules,
    build_admin_dashboard_analytics,
    build_room_retrospective,
    csv_safe_cell,
    parse_coarse_device,
    raise_alert,
    recalculate_version_quality,
    record_search_telemetry,
    resolve_alert,
)


def test_csv_safe_cell_blocks_formula_injection():
    assert csv_safe_cell("=SUM(A1:A2)") == "'=SUM(A1:A2)"
    assert csv_safe_cell("+1+1") == "'+1+1"
    assert csv_safe_cell("-2+3") == "'-2+3"
    assert csv_safe_cell("@cmd") == "'@cmd"
    assert csv_safe_cell("Evidências") == "Evidências"


def test_parse_coarse_device_no_fingerprinting():
    assert parse_coarse_device("Mozilla/5.0 (Linux; Android 13) AppleWebKit Chrome/120") == (
        "Android",
        "Chrome",
    )
    assert parse_coarse_device("Mozilla/5.0 (SMART-TV; LINUX; Tizen 6.5) AppleWebKit") == (
        "Samsung Tizen",
        "Desconhecido",
    )
    assert parse_coarse_device("Mozilla/5.0 (Web0S; Linux/SmartTV) AppleWebKit") == (
        "LG webOS",
        "Desconhecido",
    )
    assert parse_coarse_device("") == ("Desconhecido", "Desconhecido")


def test_normalization_rules_clean_anitta_playlist():
    rule = NormalizationRule(
        source_ref="https://www.youtube.com/playlist?list=PLanitta",
        default_artist="Anitta",
        default_genre="pop-nacional",
        default_version_type="karaoke_instrumental",
        strip_prefixes="Karaokê -, Karaoke -",
        strip_suffixes="(Karaokê Version), | Karaokê",
        replacements_json=json.dumps([{"from": "  ", "to": " "}]),
    )
    t, a, g, vt = apply_normalization_rules("Karaokê - Desgraça (Karaokê Version)", "", rule)
    assert t == "Desgraça"
    assert a == "Anitta"
    assert g == "pop-nacional"
    assert vt == "karaoke_instrumental"


def test_alerts_deduplication_and_reopen_after_resolve(app):
    with app.app_context(), session_scope() as db:
        a1 = raise_alert(
            db,
            alert_key="yt_quota_75",
            category="quota",
            severity="warning",
            title="Cota em 75%",
            message="75/100",
        )
        a2 = raise_alert(
            db,
            alert_key="yt_quota_75",
            category="quota",
            severity="warning",
            title="Cota em 75%",
            message="76/100",
        )
        assert a1.id == a2.id
        assert a2.occurrences == 2

        resolved = resolve_alert(db, "yt_quota_75")
        assert resolved == 1

        a3 = raise_alert(
            db,
            alert_key="yt_quota_75",
            category="quota",
            severity="warning",
            title="Cota em 75%",
            message="77/100",
        )
        assert a3.id != a1.id
        assert a3.occurrences == 1


def test_search_telemetry_and_unmet_demand_anti_manipulation(app):
    with app.app_context(), session_scope() as db:
        # Autocomplete, matches (including external results) and upstream errors
        # are telemetry, but none represents a confirmed miss.
        for partial, local, total, error in [
            (True, 0, 0, False), (False, 1, 1, False),
            (False, 0, 1, False), (False, 0, 0, True),
        ]:
            record_search_telemetry(
                db, raw_query="Consulta controle", room_id="room-alpha",
                local_results_count=local, total_results_count=total,
                source="catalog_local" if partial or local else "youtube_api",
                external_called=not partial and not local, response_ms=5,
                had_error=error, track_unmet_demand=not partial,
            )
            assert db.query(UnmetDemand).filter_by(normalized_query="consulta controle").count() == 0
        # Same room repeats the same missing song 10 times
        for _ in range(10):
            record_search_telemetry(
                db,
                raw_query="Música Rara Teste",
                track_unmet_demand=True,
                room_id="room-alpha",
                local_results_count=0,
                source="catalog_local",
                external_called=False,
                response_ms=12,
            )
        # 2 distinct rooms request another song once each
        for rid in ("room-beta", "room-gamma"):
            record_search_telemetry(
                db,
                raw_query="Música Popular Teste",
                track_unmet_demand=True,
                room_id=rid,
                local_results_count=0,
                source="catalog_local",
                external_called=False,
                response_ms=10,
            )
        d_rare = db.query(UnmetDemand).filter_by(normalized_query="musica rara teste").one()
        d_pop = db.query(UnmetDemand).filter_by(normalized_query="musica popular teste").one()
        assert d_rare.distinct_rooms_count == 1
        assert d_rare.request_count == 10
        assert d_pop.distinct_rooms_count == 2
        # Distinct rooms MUST outweigh spammy repeats from a single room
        assert d_pop.priority_score > d_rare.priority_score
        # Verify NO raw room IDs stored in SearchLog
        logs = db.query(SearchLog).all()
        assert all("room-alpha" not in (lg.room_hash or "") for lg in logs)


def test_version_quality_smoothing_and_min_samples(app):
    with app.app_context(), session_scope() as db:
        r = Room(
            code="QTEST1",
            name="Sala Q",
            status="active",
            admin_token_hash="hash-q",
            tv_pairing_code_hash="tv-hash-q",
            tv_pairing_code_display="123456",
            expires_at=utcnow() + datetime.timedelta(hours=6),
        )
        db.add(r)
        db.flush()
        p1 = Participant(room_id=r.id, nickname="Ana", role="guest")
        p2 = Participant(room_id=r.id, nickname="Bia", role="guest")
        p3 = Participant(room_id=r.id, nickname="Caio", role="guest")
        db.add_all([p1, p2, p3])
        db.flush()
        upsert_catalog_entry(
            db,
            youtube_video_id="QualVid1234",
            youtube_title="Evidências - Chitãozinho & Xororó (Karaokê)",
            title="Evidências",
            artist="Chitãozinho & Xororó",
        )
        # 0 ratings => undetermined
        sc, lbl = recalculate_version_quality(db, "QualVid1234", min_samples=3)
        assert sc is None
        assert lbl == "Qualidade ainda não determinada"

        from pikaraoke.models import VersionRating

        db.add_all(
            [
                VersionRating(room_id=r.id, playback_id="pb1", video_id="QualVid1234", participant_id=p1.id, category="good", is_positive=True),
                VersionRating(room_id=r.id, playback_id="pb1", video_id="QualVid1234", participant_id=p2.id, category="good", is_positive=True),
                VersionRating(room_id=r.id, playback_id="pb1", video_id="QualVid1234", participant_id=p3.id, category="bad_audio", is_positive=False),
            ]
        )
        db.flush()
        sc2, lbl2 = recalculate_version_quality(db, "QualVid1234", min_samples=3)
        assert sc2 is not None and 50 <= sc2 <= 100
        assert lbl2 in ("Boa", "Regular", "Excelente")


def test_public_ready_status_and_feedback_endpoints(client, app):
    assert client.get("/ready").status_code == 200
    assert client.get("/ready").get_json()["ready"] is True
    assert client.get("/status").status_code == 200
    fb = client.post(
        "/feedback",
        json={"category": "suggestion", "message": "Seria ótimo ter modo dueto destacado!"},
    )
    assert fb.status_code == 200
    assert fb.get_json()["ok"] is True
    with app.app_context(), session_scope() as db:
        assert db.query(UserFeedback).count() == 1


def test_retrospective_readonly_and_expiry(client, app):
    with app.app_context(), session_scope() as db:
        cfg = app.config["APP_CONFIG"]
        r = Room(
            code="RETRO1",
            name="Festa da Ana",
            status="closed",
            admin_token_hash="hash-r",
            tv_pairing_code_hash="tv-hash-r",
            tv_pairing_code_display="654321",
            expires_at=utcnow() + datetime.timedelta(hours=6),
        )
        db.add(r)
        db.flush()
        db.add(PlayHistory(room_id=r.id, video_id="abc12345678", title="Evidências", singer_name="Ana", end_reason="complete", vote_count=3, audience_score=9.5))
        db.add(PlayHistory(room_id=r.id, video_id="abc12345679", title="Garçom", singer_name="Ana", end_reason="complete", fun_score=92))
        db.add(PlayHistory(room_id=r.id, video_id="def12345678", title="Tempo Perdido", singer_name="Bia", end_reason="skip"))
        from pikaraoke.models import Reaction
        db.add(Reaction(room_id=r.id, emoji="🔥", sender_name="Bia", created_at=utcnow() - datetime.timedelta(seconds=5)))
        db.flush()
        retro = build_room_retrospective(db, r, cfg)
        tok = retro.share_token
        summary = json.loads(retro.summary_json)
        assert summary["top_singers"][0] == {"singer": "Ana", "count": 2}
        assert summary["best_score"]["winner"] == "Ana"
        assert summary["best_score"]["score_label"] == "9.5/10"
        assert summary["most_reactions"]["winner"] == "Ana"
        assert summary["most_reactions"]["count"] == 1

    res = client.get(f"/retrospectiva/{tok}")
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert "Festa da Ana" in html
    assert "RETRO1" not in html  # Must NOT leak party code!

    # Expired link returns 404
    with app.app_context(), session_scope() as db:
        row = db.query(RoomRetrospective).filter_by(share_token=tok).one()
        row.expires_at = utcnow() - datetime.timedelta(minutes=5)
    assert client.get(f"/retrospectiva/{tok}").status_code == 404


def test_admin_intelligence_requires_auth_and_csv_export(client, app):
    assert client.get("/plataforma/inteligencia").status_code == 302
    assert client.get("/plataforma/inteligencia/exportar-csv").status_code == 401
    with app.app_context(), session_scope() as db:
        a = build_admin_dashboard_analytics(db, days=7)
        assert "rooms_created" in a and "local_pct" in a
