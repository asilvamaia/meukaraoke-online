"""Comprehensive tests for intelligent musical catalog, YouTubeService mocks, quotas, and admin security."""

from __future__ import annotations

import datetime
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

from pikaraoke.db import session_scope
from pikaraoke.models import Song, SongVersion, utcnow
from pikaraoke.services.catalog_service import (
    export_catalog_json,
    import_csv_or_json,
    merge_songs,
    search_catalog,
    upsert_catalog_entry,
)
from pikaraoke.services.youtube_service import (
    YouTubeService,
    get_quota_status,
    mark_video_playback_failure,
)


def _mock_response(payload: dict, status_code: int = 200):
    m = MagicMock()
    m.status_code = status_code
    m.json.return_value = payload
    if status_code >= 400:
        m.raise_for_status.side_effect = RuntimeError(f"HTTP {status_code}")
    else:
        m.raise_for_status.return_value = None
    return m


def _seed_test_songs(db):
    upsert_catalog_entry(
        db,
        youtube_video_id="2c8d3v4p5qE",
        youtube_title="Evidências - Chitãozinho & Xororó (Karaokê)",
        title="Evidências",
        artist="Chitãozinho & Xororó",
        genre="sertanejo",
        aliases=["Chitaozinho", "Evidensias"],
        validated_now=True,
    )
    upsert_catalog_entry(
        db,
        youtube_video_id="zpzoG562bA0",
        youtube_title="Tempo Perdido - Legião Urbana (Karaokê)",
        title="Tempo Perdido",
        artist="Legião Urbana",
        genre="rock-nacional",
        aliases=["Legiao Urbana"],
        validated_now=True,
    )
    upsert_catalog_entry(
        db,
        youtube_video_id="kJQP7kiw5Fk",
        youtube_title="Boate Azul - Bruno & Marrone (Karaokê)",
        title="Boate Azul",
        artist="Bruno & Marrone",
        genre="sertanejo",
        aliases=["Boate Asul"],
        validated_now=True,
    )


def test_fuzzy_accent_typo_artist_and_inverted_search(app):
    with session_scope() as db:
        _seed_test_songs(db)
        # Typo: Evidensias -> Evidências
        r1 = search_catalog(db, "Evidensias")
        assert any("Evidências" in s["title"] for s in r1["results"])

        # Accent-free: Legiao urbana -> Legião Urbana
        r2 = search_catalog(db, "Legiao urbana")
        assert any("Legião Urbana" in s["artist"] for s in r2["results"])

        # Typo: Boate asul -> Boate Azul
        r3 = search_catalog(db, "Boate asul")
        assert any("Boate Azul" in s["title"] for s in r3["results"])

        # Partial artist / alias: Chitaozinho -> Chitãozinho & Xororó
        r4 = search_catalog(db, "Chitaozinho")
        assert any("Chitãozinho" in s["artist"] for s in r4["results"])

        # Inverted order: artist + title
        r5 = search_catalog(db, "Chitaozinho Evidencias")
        assert any("Evidências" in s["title"] for s in r5["results"])


def test_multiple_versions_and_deduplication(app):
    with session_scope() as db:
        _seed_test_songs(db)
        s1, v1, c1 = upsert_catalog_entry(
            db,
            youtube_video_id="evidVer0001",
            youtube_title="Evidências - Chitãozinho & Xororó (Versão Acústica)",
            title="Evidências",
            artist="Chitãozinho & Xororó",
            version_type="acoustic",
            validated_now=True,
        )
        s2, v2, c2 = upsert_catalog_entry(
            db,
            youtube_video_id="evidVer0002",
            youtube_title="Evidências - Chitãozinho & Xororó (Tom Feminino)",
            title="Evidências",
            artist="Chitãozinho & Xororó",
            version_type="alt_key",
            validated_now=True,
        )
        # Same composition, two distinct versions
        assert s1.id == s2.id
        assert c1 is True and c2 is True

        # Re-inserting same video_id deduplicates (no duplicate version)
        _, v2_dup, c_dup = upsert_catalog_entry(
            db,
            youtube_video_id="evidVer0002",
            youtube_title="Evidências - Chitãozinho & Xororó (Tom Feminino)",
            title="Evidências",
            artist="Chitãozinho & Xororó",
        )
        assert c_dup is False
        assert v2_dup.id == v2.id

        res = search_catalog(db, "Evidencias")
        ev = next(s for s in res["results"] if s["title"] == "Evidências")
        assert ev["versions_count"] >= 3


def test_external_search_and_quota_exhaustion(app, client):
    from pikaraoke.models import Room, ParticipantSession

    created = client.post("/criar", data={"room_name": "Teste local", "host_nickname": "Ana"})
    assert created.status_code in (302, 303)
    with session_scope() as db:
        room = db.query(Room).one()
        code = room.code
        csrf = db.query(ParticipantSession).filter_by(room_id=room.id).one().csrf_token
    cfg = app.config["APP_CONFIG"]
    cfg.youtube_api_key = "MOCK_YT_KEY"
    cfg.youtube_search_daily_limit = 1

    search_payload = {"items": [{"id": {"videoId": "extVid00001"}}]}
    videos_payload = {
        "items": [
            {
                "id": "extVid00001",
                "snippet": {
                    "title": "Garçom - Reginaldo Rossi (Karaokê)",
                    "channelId": "UC123",
                    "channelTitle": "Karaoke Brasil",
                    "thumbnails": {"high": {"url": "https://i.ytimg.com/vi/extVid00001/hqdefault.jpg"}},
                },
                "contentDetails": {"duration": "PT3M45S"},
                "status": {"embeddable": True, "privacyStatus": "public"},
            }
        ]
    }

    with patch("pikaraoke.services.youtube_service.requests.get") as mock_get:
        mock_get.side_effect = [_mock_response(search_payload), _mock_response(videos_payload)]
        with session_scope() as db:
            svc = YouTubeService(cfg)
            res = svc.search_external(db, "Garçom Reginaldo Rossi")
            assert res["source"] == "youtube_api"
            assert len(res["results"]) == 1
            assert res["results"][0]["video_id"] == "extVid00001"
            # Exact quoted "karaoke" matches Meu Karaoke Desktop behavior
            first_call_params = mock_get.call_args_list[0].kwargs.get("params", {})
            assert first_call_params.get("q") == 'Garçom Reginaldo Rossi "karaoke"'

            # Search quota (limit=1) is now exhausted for a different query
            res2 = svc.search_external(db, "Outra Musica Nova")
            assert res2["source"] == "quota_exhausted"
            assert res2["quota_warning"]

            assert db.query(SongVersion).filter_by(youtube_video_id="extVid00001").count() == 0
            assert mock_get.call_count == 2

        # Enqueue uses metadata validation, independently of the search budget.
        mock_get.side_effect = None
        mock_get.return_value = _mock_response(videos_payload)
        response = client.post(
            f"/api/rooms/{code}/queue",
            headers={"X-CSRF-Token": csrf}, json={"video_id": "extVid00001"},
        )
        assert response.status_code == 201, response.get_data(as_text=True)[:300]
        mock_get.reset_mock()
        with session_scope() as db:
            version = db.query(SongVersion).filter_by(youtube_video_id="extVid00001").one()
            song = db.get(Song, version.song_id)
            assert song.curation_status == "pending"
            assert all(row["video_id"] != "extVid00001" for row in search_catalog(db, "Garcom")["results"])
            # Simulate the curator approving the queued title, without another API request.
            song.curation_status = "approved"
            db.flush()
            # Local catalog STILL works even when search quota is exhausted!
            local = search_catalog(db, "Garcom")
            assert any(s["video_id"] == "extVid00001" for s in local["results"])
            mock_get.assert_not_called()


def test_batch_validation_removed_private_unembeddable_regional_and_api_down(app):
    cfg = app.config["APP_CONFIG"]
    cfg.youtube_api_key = "MOCK_YT_KEY"

    with session_scope() as db:
        for vid in ("valOk000001", "valPriv0002", "valNoEmb003", "valRem00004"):
            upsert_catalog_entry(
                db,
                youtube_video_id=vid,
                youtube_title=f"Song {vid}",
                validated_now=False,
            )

    batch_payload = {
        "items": [
            {
                "id": "valOk000001",
                "snippet": {"title": "Song OK", "channelTitle": "Ch"},
                "contentDetails": {"duration": "PT3M00S", "regionRestriction": {"blocked": ["KP"]}},
                "status": {"embeddable": True, "privacyStatus": "public"},
            },
            {
                "id": "valPriv0002",
                "snippet": {"title": "Song Private"},
                "contentDetails": {"duration": "PT3M00S"},
                "status": {"embeddable": True, "privacyStatus": "private"},
            },
            {
                "id": "valNoEmb003",
                "snippet": {"title": "Song NoEmbed"},
                "contentDetails": {"duration": "PT3M00S"},
                "status": {"embeddable": False, "privacyStatus": "public"},
            },
            # valRem00004 intentionally omitted -> removed from YouTube
        ]
    }

    with patch("pikaraoke.services.youtube_service.requests.get") as mock_get:
        mock_get.return_value = _mock_response(batch_payload)
        with session_scope() as db:
            job = YouTubeService(cfg).run_validation_batch(db, trigger="manual", max_videos=50)
            assert job is not None and job.status == "completed"
            v_ok = db.query(SongVersion).filter_by(youtube_video_id="valOk000001").one()
            v_priv = db.query(SongVersion).filter_by(youtube_video_id="valPriv0002").one()
            v_noemb = db.query(SongVersion).filter_by(youtube_video_id="valNoEmb003").one()
            v_rem = db.query(SongVersion).filter_by(youtube_video_id="valRem00004").one()

            assert v_ok.availability_status == "available" and "KP" in (v_ok.region_restrictions or "")
            assert v_priv.availability_status == "unavailable"
            assert v_noemb.availability_status == "unavailable"
            assert v_rem.availability_status == "unavailable"

    # Temporary API error must NOT mark an available video as removed!
    with patch("pikaraoke.services.youtube_service.requests.get") as mock_get:
        mock_get.return_value = _mock_response({}, status_code=503)
        with session_scope() as db:
            res = YouTubeService(cfg).fetch_videos_batch(db, ["valOk000001"], is_validation=True)
            assert res["errors"] == 1
            v_ok = db.query(SongVersion).filter_by(youtube_video_id="valOk000001").one()
            assert v_ok.availability_status == "available"


def test_metadata_expiration_hidden_from_local_search(app):
    with session_scope() as db:
        _, ver, _ = upsert_catalog_entry(
            db,
            youtube_video_id="expVid00001",
            youtube_title="Musica Expirada Unica - Teste",
            title="Musica Expirada Unica",
            artist="Teste",
            validated_now=True,
        )
        ver.metadata_expires_at = utcnow() - datetime.timedelta(days=1)

    with session_scope() as db:
        res = search_catalog(db, "Musica Expirada Unica")
        assert len(res["results"]) == 0


def test_direct_url_does_not_consume_search_quota(app):
    cfg = app.config["APP_CONFIG"]
    cfg.youtube_api_key = "MOCK_YT_KEY"
    host = app.test_client()
    r = host.post("/criar", json={"room_name": "Link Direto", "host_nickname": "Ana"}).get_json()
    code = r["room_code"]

    videos_payload = {
        "items": [
            {
                "id": "dirUrl00001",
                "snippet": {"title": "Direto Link - Artista", "channelTitle": "Ch"},
                "contentDetails": {"duration": "PT2M30S"},
                "status": {"embeddable": True, "privacyStatus": "public"},
            }
        ]
    }
    with patch("pikaraoke.services.youtube_service.requests.get") as mock_get:
        mock_get.return_value = _mock_response(videos_payload)
        sr = host.get(f"/api/rooms/{code}/search?q=https://youtu.be/dirUrl00001")
        assert sr.status_code == 200
        assert sr.get_json()["source"] == "direct_link"
    with session_scope() as db:
        qs = get_quota_status(db, cfg)
        assert qs["search_calls"] == 0
        assert qs["video_calls"] >= 1


def test_playlist_import_pause_resume_and_csv_merge(app):
    cfg = app.config["APP_CONFIG"]
    cfg.youtube_api_key = "MOCK_YT_KEY"

    pl_info = {"items": [{"snippet": {"title": "Top Karaokê BR"}}]}
    pl_items_p1 = {
        "items": [{"contentDetails": {"videoId": "plVid000001"}}],
        "nextPageToken": "PAGE2",
    }
    pl_items_p2 = {
        "items": [{"contentDetails": {"videoId": "plVid000001"}}, {"contentDetails": {"videoId": "plVid000002"}}],
    }
    vids_p1 = {
        "items": [
            {
                "id": "plVid000001",
                "snippet": {"title": "Música PL 1 - Artista PL"},
                "contentDetails": {"duration": "PT3M10S"},
                "status": {"embeddable": True, "privacyStatus": "public"},
            }
        ]
    }
    vids_p2 = {
        "items": [
            {
                "id": "plVid000002",
                "snippet": {"title": "Música PL 2 - Artista PL"},
                "contentDetails": {"duration": "PT3M20S"},
                "status": {"embeddable": True, "privacyStatus": "public"},
            }
        ]
    }

    with patch("pikaraoke.services.youtube_service.requests.get") as mock_get:
        mock_get.side_effect = [
            _mock_response(pl_info),
            _mock_response(pl_items_p1),
            _mock_response(vids_p1),
            _mock_response(pl_info),
            _mock_response(pl_items_p2),
            _mock_response(vids_p2),
        ]
        with session_scope() as db:
            svc = YouTubeService(cfg)
            imp = svc.import_playlist(db, "https://www.youtube.com/playlist?list=PL1234567890", max_pages=1)
            assert imp.status == "paused" and imp.imported_count == 1
            imp2 = svc.import_playlist(
                db, "https://www.youtube.com/playlist?list=PL1234567890", max_pages=2, existing_import_id=imp.id
            )
            assert imp2.status == "completed"
            assert imp2.imported_count == 2
            assert imp2.duplicate_count == 1

    # CSV import + merge duplicates + export
    csv_data = "title,artist,genre,youtube_video_id\nFio de Cabelo,Chitãozinho,sertanejo,csvVid00001\nFio de Cabelo (Alt),Chitãozinho e Xororó,sertanejo,csvVid00002\n"
    with session_scope() as db:
        c_imp = import_csv_or_json(db, csv_data, "csv", cfg)
        assert c_imp.imported_count == 2
        s_a = db.query(Song).filter(Song.title == "Fio de Cabelo").one()
        s_b = db.query(Song).filter(Song.title == "Fio de Cabelo (Alt)").one()
        assert merge_songs(db, s_b.id, s_a.id) is True
        exported = export_catalog_json(db)
        assert any(e["youtube_video_id"] == "csvVid00002" and e["title"] == "Fio de Cabelo" for e in exported)


def test_playback_failure_does_not_globally_block_on_first_regional_error(app):
    with session_scope() as db:
        _, ver, _ = upsert_catalog_entry(
            db,
            youtube_video_id="regVid00001",
            youtube_title="Regional Test - Artist",
            title="Regional Test",
            artist="Artist",
            validated_now=True,
        )
        upsert_catalog_entry(
            db,
            youtube_video_id="regVid00002",
            youtube_title="Regional Test - Artist (Alternativa)",
            title="Regional Test",
            artist="Artist",
            version_type="acoustic",
            validated_now=True,
        )
        fail1 = mark_video_playback_failure(db, "regVid00001", 150)
        assert len(fail1["alternatives"]) == 1
        assert ver.availability_status == "temporarily_unavailable"

        # Second confirmed failure marks unavailable
        mark_video_playback_failure(db, "regVid00001", 150)
        assert ver.availability_status == "unavailable"


def test_concurrent_multi_party_search_and_admin_security(app):
    # Admin catalog endpoints require platform admin auth
    anon = app.test_client()
    assert anon.get("/plataforma/catalogo/exportar").status_code == 401
    assert anon.post("/plataforma/catalogo/validar-lote").status_code == 401

    # Two parties search concurrently with zero cross-contamination
    c1 = app.test_client()
    c2 = app.test_client()
    code1 = c1.post("/criar", json={"room_name": "P1", "host_nickname": "H1"}).get_json()["room_code"]
    code2 = c2.post("/criar", json={"room_name": "P2", "host_nickname": "H2"}).get_json()["room_code"]

    def _do_search(client, code, term):
        return client.get(f"/api/rooms/{code}/search?q={term}").status_code

    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = [
            ex.submit(_do_search, c1, code1, "Evidencias"),
            ex.submit(_do_search, c2, code2, "Boate"),
            ex.submit(_do_search, c1, code1, "Legiao"),
            ex.submit(_do_search, c2, code2, "Queen"),
        ]
        assert all(f.result() == 200 for f in futs)


def test_channel_popular_em_alta_import(app):
    from pikaraoke.security import extract_youtube_channel_ref

    assert extract_youtube_channel_ref(
        "https://www.youtube.com/@AlyssonPe%C3%B1aKaraok%C3%AA/videos"
    ) == ("handle", "AlyssonPeñaKaraokê")
    assert extract_youtube_channel_ref("http://169.254.169.254/@evil") is None

    cfg = app.config["APP_CONFIG"]
    cfg.youtube_api_key = "MOCK_YT_KEY"

    ch_resp = {
        "items": [
            {
                "snippet": {"title": "Alysson Peña Karaokê"},
                "contentDetails": {"relatedPlaylists": {"uploads": "UUtest123456"}},
            }
        ]
    }
    pl_resp = {
        "items": [
            {"contentDetails": {"videoId": "chVidLow001"}},
            {"contentDetails": {"videoId": "chVidTop002"}},
            {"contentDetails": {"videoId": "chVidMid003"}},
        ]
    }
    vids_resp = {
        "items": [
            {
                "id": "chVidLow001",
                "snippet": {"title": "Low Views - Artista"},
                "contentDetails": {"duration": "PT3M00S"},
                "status": {"embeddable": True, "privacyStatus": "public"},
                "statistics": {"viewCount": "500"},
            },
            {
                "id": "chVidTop002",
                "snippet": {"title": "Top Hit Em Alta - Artista"},
                "contentDetails": {"duration": "PT3M30S"},
                "status": {"embeddable": True, "privacyStatus": "public"},
                "statistics": {"viewCount": "950000"},
            },
            {
                "id": "chVidMid003",
                "snippet": {"title": "Mid Hit - Artista"},
                "contentDetails": {"duration": "PT3M15S"},
                "status": {"embeddable": True, "privacyStatus": "public"},
                "statistics": {"viewCount": "120000"},
            },
        ]
    }

    with patch("pikaraoke.services.youtube_service.requests.get") as mock_get:
        mock_get.side_effect = [
            _mock_response(ch_resp),
            _mock_response(pl_resp),
            _mock_response(vids_resp),
        ]
        with session_scope() as db:
            imp = YouTubeService(cfg).import_channel_popular(
                db,
                "https://www.youtube.com/@AlyssonPe%C3%B1aKaraok%C3%AA/videos",
                top_n=2,
                scan_limit=50,
            )
            assert imp.status == "completed"
            assert imp.imported_count == 2
            # Top 2 must be chVidTop002 and chVidMid003 (NOT chVidLow001)
            vids = {v.youtube_video_id for v in db.query(SongVersion).all()}
            assert "chVidTop002" in vids and "chVidMid003" in vids
            assert "chVidLow001" not in vids


def test_is_likely_karaoke_video_filters_official_clips_and_keeps_karaoke():
    from pikaraoke.services.youtube_service import is_likely_karaoke_video

    # Real karaoke / playback / instrumental must PASS
    assert is_likely_karaoke_video(
        "Karaoke AmarElo - Emicida ft. Majur & Pabllo Vittar", "Let's Sing Karaoke"
    )
    assert is_likely_karaoke_video(
        "Emicida - AmarElo (Karaokê com Letra) | JamFlow", "JamFlow"
    )
    assert is_likely_karaoke_video(
        "Emicida - AmarElo Part. Belchior [Instrumental]", "QuanChi Beats"
    )
    # Channel without "karaoke" in its name still passes via tags or description
    assert is_likely_karaoke_video(
        "Evidências - Chitãozinho e Xororó",
        "Estúdio Musical Silva",
        description="Versão playback sem voz para cantar em casa.",
    )

    # Official clips, audio oficial, lyric videos, and Shorts must be REJECTED
    assert not is_likely_karaoke_video(
        "Emicida - AmarElo part. Pabllo Vittar (Áudio oficial)", "Emicida"
    )
    assert not is_likely_karaoke_video(
        "Emicida - AmarElo part. Pabllo Vittar (Lyric Video)", "Emicida"
    )
    assert not is_likely_karaoke_video(
        "Emicida - AmarElo (Letra) part. Majur, Pabllo Vittar | MOOZA", "MOOZA"
    )
    assert not is_likely_karaoke_video(
        "Rouge - Ragatanga (Vídeo Clipe Oficial) HD", "Canal Rouge"
    )
    assert not is_likely_karaoke_video(
        "sonho de ser emici #shorts #karaoke", "GUSTAVO SILVA YT"
    )
