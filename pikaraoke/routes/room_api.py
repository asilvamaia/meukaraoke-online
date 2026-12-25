"""Multi-tenant, room-isolated REST API for Meu Karaoke Online."""

from __future__ import annotations

import csv
import hmac
import io
from typing import Any

from flask import Blueprint, Response, current_app, jsonify, request
from sqlalchemy import select

from pikaraoke.db import session_scope
from pikaraoke.models import (
    Favorite,
    Participant,
    ParticipantSession,
    PlaybackState,
    PlayHistory,
    Room,
    RoomPreference,
    SongReference,
    utcnow,
)
from pikaraoke.routes.socket_events import broadcast_to_room
from pikaraoke.security import (
    get_client_ip,
    sanitize_room_code,
    sanitize_text,
    session_cookie_name,
    tv_cookie_name,
)
from pikaraoke.services.queue_service import (
    clear_queue,
    enqueue_song,
    finish_current_song,
    remove_queue_item,
    reorder_queue,
    start_next_song,
    submit_vote,
)
from pikaraoke.services.room_service import (
    authenticate_participant,
    authenticate_tv_device,
    build_room_snapshot,
    close_room,
    get_active_room,
    get_score_phrases,
    recover_host_access,
    rotate_tv_pairing_pin,
    serialize_preferences,
    touch_room,
    transfer_host_role,
)
from pikaraoke.services.catalog_service import (
    VERSION_TYPE_LABELS,
    get_alternative_versions,
    search_catalog,
)
from pikaraoke.services.youtube_service import (
    GENRE_SUGGESTIONS,
    YouTubeService,
    get_quota_status,
    resolve_video_reference,
    serialize_song,
)
from pikaraoke.security import extract_youtube_video_id

bp = Blueprint("room_api", __name__, url_prefix="/api/rooms/<code>")


def _verify_csrf(sess: ParticipantSession) -> bool:
    header_token = request.headers.get("X-CSRF-Token", "").strip()
    if not header_token and request.is_json:
        body = request.get_json(silent=True) or {}
        header_token = str(body.get("csrf_token", "")).strip()
    if not header_token:
        header_token = request.form.get("csrf_token", "").strip()
    return bool(header_token and hmac.compare_digest(header_token, sess.csrf_token))


def _require_participant(
    db,
    code: str,
    require_role: tuple[str, ...] | None = None,
    require_csrf: bool = False,
) -> tuple[Room | None, Participant | None, ParticipantSession | None, tuple[Response, int] | None]:
    room = get_active_room(db, sanitize_room_code(code))
    if room is None:
        return None, None, None, (jsonify({"ok": False, "error": "Festa não encontrada ou encerrada."}), 404)
    raw_token = request.cookies.get(session_cookie_name(room.code))
    participant, sess = authenticate_participant(db, room, raw_token)
    if participant is None or sess is None:
        return None, None, None, (jsonify({"ok": False, "error": "Não autenticado nesta festa."}), 401)
    if require_csrf and not _verify_csrf(sess):
        return None, None, None, (jsonify({"ok": False, "error": "Token CSRF inválido."}), 403)
    if require_role and participant.role not in require_role:
        return None, None, None, (jsonify({"ok": False, "error": "Permissão insuficiente."}), 403)
    return room, participant, sess, None


def _emit_snapshot(db, room: Room) -> None:
    socketio = current_app.config.get("SOCKETIO")
    if socketio is not None:
        broadcast_to_room(socketio, room.id, "room_snapshot", build_room_snapshot(db, room, None))


@bp.route("/snapshot", methods=["GET"])
def get_snapshot(code: str):
    with session_scope() as db:
        room = get_active_room(db, sanitize_room_code(code))
        if room is None:
            return jsonify({"ok": False, "error": "Festa não encontrada."}), 404
        raw_user = request.cookies.get(session_cookie_name(room.code))
        participant, _ = authenticate_participant(db, room, raw_user)
        if participant is None:
            raw_tv = request.cookies.get(tv_cookie_name(room.code))
            tv = authenticate_tv_device(db, room, raw_tv)
            if tv is None:
                return jsonify({"ok": False, "error": "Acesso não autorizado a esta festa."}), 401
        return jsonify({"ok": True, "snapshot": build_room_snapshot(db, room, participant)})


@bp.route("/search", methods=["GET"])
def api_search(code: str):
    limiter = current_app.config["RATE_LIMITER"]
    if not limiter.allow(f"search:{get_client_ip()}", limit=45, window_seconds=60):
        return jsonify({"ok": False, "error": "Muitas buscas seguidas. Aguarde um pouco."}), 429

    cfg = current_app.config["APP_CONFIG"]
    with session_scope() as db:
        room, _p, _s, err = _require_participant(db, code)
        if err:
            return err
        q = request.args.get("q", "").strip()
        source_mode = request.args.get("source", "catalog").strip().lower()
        include_non_karaoke = request.args.get("non_karaoke", "false").lower() == "true"
        genre = sanitize_text(request.args.get("genre", ""), 40) or None
        language = sanitize_text(request.args.get("language", ""), 16) or None
        version_type = sanitize_text(request.args.get("version_type", ""), 32) or None
        try:
            page = max(1, int(request.args.get("page", 1)))
        except ValueError:
            page = 1

        # 1. Direct YouTube URL -> never consumes search.list quota!
        # Only treat as direct link when it is an actual URL (avoid hijacking 11-letter words like "Chitaozinho")
        direct_vid = (
            extract_youtube_video_id(q)
            if (q.startswith(("http://", "https://")) or "youtube.com" in q.lower() or "youtu.be" in q.lower())
            else None
        )
        if direct_vid:
            ref = resolve_video_reference(db, direct_vid, cfg)
            item = serialize_song(ref) if ref else None
            return jsonify(
                {
                    "ok": True,
                    "results": [item] if item else [],
                    "source": "direct_link",
                    "can_search_youtube": False,
                    "quota_warning": None,
                    "api_configured": bool(cfg.youtube_api_key),
                }
            )

        # 2. Explicit external YouTube search (triggered when user clicks "Pesquisar no YouTube")
        if source_mode == "youtube":
            yt_res = YouTubeService(cfg).search_external(
                db, q, include_non_karaoke=include_non_karaoke, genre=genre, max_results=12
            )
            return jsonify(
                {
                    "ok": True,
                    **yt_res,
                    "can_search_youtube": False,
                    "api_configured": bool(cfg.youtube_api_key),
                }
            )

        # 3. Local-first intelligent PostgreSQL/SQLite catalog search
        cat_res = search_catalog(
            db,
            query=q,
            genre=genre,
            language=language,
            version_type=version_type,
            page=page,
            per_page=12,
        )
        q_status = get_quota_status(db, cfg)

        # 4. In "auto" mode (explicit Buscar/Enter submit), only call YouTube automatically
        # when the local catalog returned 0 matches (saves quota and prevents mixing non-karaoke
        # results into already-curated local hits; user still has the explicit YouTube button).
        if source_mode == "auto" and q and len(cat_res["results"]) == 0:
            yt_res = YouTubeService(cfg).search_external(
                db, q, include_non_karaoke=include_non_karaoke, genre=genre, max_results=12
            )
            seen_vids = {r["video_id"] for r in cat_res["results"] if r.get("video_id")}
            merged = list(cat_res["results"])
            for item in yt_res.get("results", []):
                if item.get("video_id") and item["video_id"] not in seen_vids:
                    merged.append(item)
                    seen_vids.add(item["video_id"])
            if cfg.ff_search_analytics and len(q) >= 3:
                from pikaraoke.services.evolution_service import check_quota_alerts, record_search_telemetry

                record_search_telemetry(
                    db,
                    raw_query=q,
                    room_id=room.id,
                    local_results_count=len(cat_res["results"]),
                    total_results_count=len(merged),
                    source=yt_res["source"] if yt_res.get("results") else cat_res["source"],
                    external_called=True,
                    response_ms=int(cat_res.get("elapsed_ms", 0)),
                    had_error=bool(yt_res.get("source") == "youtube_error"),
                    track_unmet_demand=True,
                )
                check_quota_alerts(db, cfg)
            return jsonify(
                {
                    "ok": True,
                    "results": merged,
                    "total": len(merged),
                    "page": page,
                    "per_page": 12,
                    "elapsed_ms": cat_res["elapsed_ms"],
                    "source": yt_res["source"] if yt_res.get("results") else cat_res["source"],
                    "can_search_youtube": False,
                    "api_configured": bool(cfg.youtube_api_key),
                    "quota_warning": yt_res.get("quota_warning"),
                }
            )

        if cfg.ff_search_analytics and q and len(q) >= 3:
            from pikaraoke.services.evolution_service import record_search_telemetry

            record_search_telemetry(
                db,
                raw_query=q,
                room_id=room.id,
                local_results_count=len(cat_res["results"]),
                total_results_count=len(cat_res["results"]),
                source=cat_res["source"],
                external_called=False,
                response_ms=int(cat_res.get("elapsed_ms", 0)),
                track_unmet_demand=(source_mode == "auto"),
            )

        return jsonify(
            {
                "ok": True,
                **cat_res,
                "can_search_youtube": bool(q and not q_status["search_quota_exhausted"]),
                "api_configured": bool(cfg.youtube_api_key),
                "quota_warning": (
                    "Cota diária de pesquisa externa no YouTube atingida; usando catálogo local."
                    if q_status["search_quota_exhausted"] and cfg.youtube_api_key
                    else None
                ),
            }
        )


@bp.route("/popular", methods=["GET"])
def api_popular(code: str):
    with session_scope() as db:
        room, _p, _s, err = _require_participant(db, code)
        if err:
            return err
        cat_res = search_catalog(db, query="", page=1, per_page=12, record_metrics=False)
        return jsonify(
            {
                "ok": True,
                "popular": cat_res["results"],
                "genres": GENRE_SUGGESTIONS,
                "version_types": VERSION_TYPE_LABELS,
            }
        )


@bp.route("/playlist-import", methods=["POST"])
def api_playlist_import(code: str):
    cfg = current_app.config["APP_CONFIG"]
    limiter = current_app.config["RATE_LIMITER"]
    with session_scope() as db:
        room, participant, _s, err = _require_participant(
            db, code, require_role=("host", "kj"), require_csrf=True
        )
        if err:
            return err
        assert room is not None and participant is not None
        if not limiter.allow(f"pl_import:{room.id}:{participant.id}", limit=5, window_seconds=600):
            return jsonify({"ok": False, "error": "Limite de importações atingido. Aguarde alguns minutos."}), 429
        body = request.get_json(silent=True) or {}
        url = str(body.get("playlist_url", "")).strip()
        imp = YouTubeService(cfg).import_playlist(db, url, max_pages=1)
        ok = imp.status in ("completed", "paused")
        return (
            jsonify(
                {
                    "ok": ok,
                    "message": f"{imp.imported_count} músicas importadas para o catálogo.",
                    "import_id": imp.id,
                    "imported": imp.imported_count,
                    "duplicates": imp.duplicate_count,
                }
            ),
            200 if ok else 400,
        )


@bp.route("/queue", methods=["POST"])
def api_enqueue(code: str):
    cfg = current_app.config["APP_CONFIG"]
    limiter = current_app.config["RATE_LIMITER"]
    with session_scope() as db:
        room, participant, _s, err = _require_participant(db, code, require_csrf=True)
        if err:
            return err
        assert room is not None and participant is not None
        if not limiter.allow(f"enqueue:{room.id}:{participant.id}", limit=20, window_seconds=60):
            return jsonify({"ok": False, "error": "Muitos pedidos seguidos. Aguarde um instante."}), 429
        body = request.get_json(silent=True) or {}
        raw_video = str(body.get("video_id") or body.get("url") or "").strip()
        vid = extract_youtube_video_id(raw_video)
        if not vid:
            return jsonify({"ok": False, "error": "Vídeo ou link do YouTube inválido."}), 400

        # Validate reference freshness (24h window) before enqueueing
        yt_svc = YouTubeService(cfg)
        ref = resolve_video_reference(db, vid, cfg)
        val = yt_svc.validate_for_enqueue(db, vid)
        if ref is None or not ref.is_embeddable or (val["version"] is not None and not val["ok"]):
            alts = val.get("alternatives") or (
                get_alternative_versions(db, val["version"].song_id, vid) if val.get("version") else []
            )
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": "O YouTube bloqueou este vídeo fora do app. Escolha outra versão abaixo!",
                        "alternatives": alts,
                        "offer_youtube_search": len(alts) == 0,
                    }
                ),
                400,
            )

        ok, msg, item = enqueue_song(
            db,
            room,
            participant,
            ref,
            cfg,
            singer_override=body.get("singer_name"),
            duet_partner=body.get("duet_partner"),
            add_to_front=bool(body.get("add_to_front", False)),
        )
        if not ok:
            return jsonify({"ok": False, "error": msg}), 400
        if item is not None and val.get("version") is not None:
            item.song_version_id = val["version"].id
            val["version"].play_count += 1
        _emit_snapshot(db, room)
        socketio = current_app.config.get("SOCKETIO")
        if socketio:
            broadcast_to_room(
                socketio,
                room.id,
                "room_notification",
                {"message": f"{item.singer_name} adicionou: {ref.title}", "category": "success"},
            )
        return jsonify(
            {
                "ok": True,
                "message": msg,
                "item_id": item.id if item else None,
                "snapshot": build_room_snapshot(db, room, participant),
            }
        ), 201


@bp.route("/queue/<item_id>", methods=["DELETE"])
def api_remove_queue_item(code: str, item_id: str):
    cfg = current_app.config["APP_CONFIG"]
    with session_scope() as db:
        room, participant, _s, err = _require_participant(db, code, require_csrf=True)
        if err:
            return err
        assert room is not None and participant is not None
        ok, msg = remove_queue_item(db, room, participant, item_id, cfg)
        if not ok:
            return jsonify({"ok": False, "error": msg}), 403
        _emit_snapshot(db, room)
        return jsonify({"ok": True, "message": msg})


@bp.route("/queue/reorder", methods=["POST"])
def api_reorder_queue(code: str):
    cfg = current_app.config["APP_CONFIG"]
    with session_scope() as db:
        room, _p, _s, err = _require_participant(
            db, code, require_role=("host", "kj"), require_csrf=True
        )
        if err:
            return err
        assert room is not None
        body = request.get_json(silent=True) or {}
        try:
            old_index = int(body["old_index"])
            new_index = int(body["new_index"])
        except (KeyError, TypeError, ValueError):
            return jsonify({"ok": False, "error": "Índices inválidos."}), 400
        if not reorder_queue(db, room, old_index, new_index, cfg):
            return jsonify({"ok": False, "error": "Não foi possível reordenar."}), 400
        _emit_snapshot(db, room)
        return jsonify({"ok": True})


@bp.route("/queue/clear", methods=["POST"])
def api_clear_queue(code: str):
    cfg = current_app.config["APP_CONFIG"]
    with session_scope() as db:
        room, _p, _s, err = _require_participant(
            db, code, require_role=("host", "kj"), require_csrf=True
        )
        if err:
            return err
        assert room is not None
        clear_queue(db, room, cfg)
        _emit_snapshot(db, room)
        return jsonify({"ok": True, "message": "Fila limpa com sucesso."})


@bp.route("/playback/<action>", methods=["POST"])
def api_playback_action(code: str, action: str):
    from pikaraoke.models import QueueItem

    cfg = current_app.config["APP_CONFIG"]
    with session_scope() as db:
        # Allow any authenticated participant to reach 'skip' so we can check if they own the current song
        req_roles = None if action == "skip" else ("host", "kj")
        room, participant, _s, err = _require_participant(
            db, code, require_role=req_roles, require_csrf=True
        )
        if err:
            return err
        assert room is not None and participant is not None
        state = db.get(PlaybackState, room.id)
        if state is None:
            return jsonify({"ok": False, "error": "Estado de reprodução indisponível."}), 500
        socketio = current_app.config.get("SOCKETIO")

        if action == "skip":
            if participant.role not in ("host", "kj"):
                is_owner = False
                if state.is_playing and state.current_queue_item_id:
                    cur_q = db.get(QueueItem, state.current_queue_item_id)
                    if cur_q and cur_q.room_id == room.id and cur_q.singer_participant_id == participant.id:
                        is_owner = True
                if not is_owner:
                    return (
                        jsonify(
                            {
                                "ok": False,
                                "error": "Apenas o anfitrião ou quem escolheu esta música pode pular.",
                            }
                        ),
                        403,
                    )
            if state.is_playing and state.playback_id:
                finish_current_song(db, room, cfg, state.playback_id, reason="skip")
            else:
                start_next_song(db, room, cfg)
            _emit_snapshot(db, room)
            return jsonify({"ok": True})

        if action == "pause":
            if not (state.is_playing and state.video_id):
                return jsonify({"ok": False, "error": "Nenhuma música tocando."}), 400
            state.is_paused = not state.is_paused
            state.updated_at = utcnow()
            touch_room(room, cfg)
            if socketio:
                broadcast_to_room(
                    socketio,
                    room.id,
                    "playback_command",
                    {"command": "pause" if state.is_paused else "play"},
                )
            _emit_snapshot(db, room)
            return jsonify({"ok": True, "is_paused": state.is_paused})

        if action == "restart":
            if not (state.is_playing and state.video_id):
                return jsonify({"ok": False, "error": "Nenhuma música tocando."}), 400
            state.position_seconds = 0.0
            state.is_paused = False
            state.updated_at = utcnow()
            touch_room(room, cfg)
            if socketio:
                broadcast_to_room(socketio, room.id, "playback_command", {"command": "restart"})
            _emit_snapshot(db, room)
            return jsonify({"ok": True})

        if action == "start":
            if not (state.is_playing and state.video_id):
                start_next_song(db, room, cfg)
                _emit_snapshot(db, room)
            return jsonify({"ok": True})

        if action == "volume":
            body = request.get_json(silent=True) or {}
            try:
                vol = max(0.0, min(1.0, float(body.get("volume", 0.85))))
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "Volume inválido."}), 400
            state.volume = vol
            state.updated_at = utcnow()
            if socketio:
                broadcast_to_room(
                    socketio, room.id, "playback_command", {"command": "volume", "volume": vol}
                )
            _emit_snapshot(db, room)
            return jsonify({"ok": True, "volume": vol})

        return jsonify({"ok": False, "error": "Ação desconhecida."}), 400


@bp.route("/vote", methods=["POST"])
def api_vote(code: str):
    with session_scope() as db:
        room, participant, _s, err = _require_participant(db, code, require_csrf=True)
        if err:
            return err
        assert room is not None and participant is not None
        body = request.get_json(silent=True) or {}
        try:
            score = int(body.get("score", 0))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "Nota inválida."}), 400
        ok, msg, stats = submit_vote(db, room, participant, score)
        if not ok:
            return jsonify({"ok": False, "error": msg}), 400
        socketio = current_app.config.get("SOCKETIO")
        if socketio:
            broadcast_to_room(socketio, room.id, "vote_updated", stats)
        return jsonify({"ok": True, "message": msg, **stats})


@bp.route("/favorites", methods=["GET"])
def api_get_favorites(code: str):
    with session_scope() as db:
        room, participant, _s, err = _require_participant(db, code)
        if err:
            return err
        assert room is not None and participant is not None
        rows = (
            db.execute(
                select(SongReference)
                .join(Favorite, Favorite.video_id == SongReference.video_id)
                .where(Favorite.room_id == room.id, Favorite.participant_id == participant.id)
                .order_by(Favorite.created_at.desc())
            )
            .scalars()
            .all()
        )
        return jsonify({"ok": True, "favorites": [serialize_song(r) for r in rows]})


@bp.route("/favorites/toggle", methods=["POST"])
def api_toggle_favorite(code: str):
    cfg = current_app.config["APP_CONFIG"]
    with session_scope() as db:
        room, participant, _s, err = _require_participant(db, code, require_csrf=True)
        if err:
            return err
        assert room is not None and participant is not None
        body = request.get_json(silent=True) or {}
        raw_vid = str(body.get("video_id", "")).strip()
        ref = resolve_video_reference(db, raw_vid, cfg)
        if ref is None:
            return jsonify({"ok": False, "error": "Música inválida."}), 400

        existing = db.execute(
            select(Favorite).where(
                Favorite.room_id == room.id,
                Favorite.participant_id == participant.id,
                Favorite.video_id == ref.video_id,
            )
        ).scalar_one_or_none()
        if existing is not None:
            db.delete(existing)
            is_fav = False
        else:
            db.add(
                Favorite(
                    room_id=room.id,
                    participant_id=participant.id,
                    video_id=ref.video_id,
                    created_at=utcnow(),
                )
            )
            is_fav = True
        db.flush()
        return jsonify({"ok": True, "video_id": ref.video_id, "is_favorite": is_fav})


@bp.route("/history", methods=["GET"])
def api_history(code: str):
    with session_scope() as db:
        room, participant, _s, err = _require_participant(db, code)
        if err:
            return err
        assert room is not None and participant is not None
        rows = (
            db.execute(
                select(PlayHistory)
                .where(PlayHistory.room_id == room.id)
                .order_by(PlayHistory.played_at.desc())
                .limit(200)
            )
            .scalars()
            .all()
        )
        if request.args.get("format") == "csv":
            if participant.role != "host":
                return jsonify({"ok": False, "error": "Apenas o anfitrião pode exportar."}), 403
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(
                ["Data/Hora (UTC)", "Música", "Cantor", "Dueto", "Nota Lúdica", "Nota Plateia", "Votos", "Motivo"]
            )
            for r in rows:
                writer.writerow(
                    [
                        r.played_at.isoformat(),
                        r.title,
                        r.singer_name,
                        r.duet_partner_name or "",
                        r.fun_score if r.fun_score is not None else "",
                        r.audience_score if r.audience_score is not None else "",
                        r.vote_count,
                        r.end_reason,
                    ]
                )
            resp = Response(buf.getvalue(), mimetype="text/csv; charset=utf-8")
            resp.headers["Content-Disposition"] = f'attachment; filename="historico-{room.code}.csv"'
            return resp

        return jsonify(
            {
                "ok": True,
                "history": [
                    {
                        "id": r.id,
                        "video_id": r.video_id,
                        "title": r.title,
                        "singer_name": r.singer_name,
                        "duet_partner_name": r.duet_partner_name,
                        "fun_score": r.fun_score,
                        "audience_score": r.audience_score,
                        "vote_count": r.vote_count,
                        "end_reason": r.end_reason,
                        "played_at": r.played_at.isoformat() + "Z",
                    }
                    for r in rows
                ],
            }
        )


@bp.route("/score-phrases", methods=["GET"])
def api_score_phrases(code: str):
    with session_scope() as db:
        room = get_active_room(db, sanitize_room_code(code))
        if room is None:
            return jsonify({"ok": False, "error": "Festa não encontrada."}), 404
        raw_user = request.cookies.get(session_cookie_name(room.code))
        raw_tv = request.cookies.get(tv_cookie_name(room.code))
        p, _ = authenticate_participant(db, room, raw_user)
        tv = authenticate_tv_device(db, room, raw_tv) if p is None else None
        if p is None and tv is None:
            return jsonify({"ok": False, "error": "Não autorizado."}), 401
        return jsonify(get_score_phrases(room.preferences))


@bp.route("/preferences", methods=["POST"])
def api_update_preferences(code: str):
    cfg = current_app.config["APP_CONFIG"]
    with session_scope() as db:
        room, _p, _s, err = _require_participant(
            db, code, require_role=("host",), require_csrf=True
        )
        if err:
            return err
        assert room is not None
        prefs = db.get(RoomPreference, room.id)
        if prefs is None:
            prefs = RoomPreference(room_id=room.id)
            db.add(prefs)

        body: dict[str, Any] = request.get_json(silent=True) or {}
        bool_fields = (
            "enable_fair_queue",
            "autoplay",
            "disable_score",
            "enable_reactions",
            "hide_qr_code",
            "hide_url",
            "hide_logo",
            "hide_overlay",
            "show_splash_clock",
            "disable_bg_video",
            "disable_bg_music",
        )
        for field in bool_fields:
            if field in body:
                setattr(prefs, field, bool(body[field]))

        if "limit_user_songs_by" in body:
            try:
                prefs.limit_user_songs_by = max(0, min(20, int(body["limit_user_songs_by"])))
            except (TypeError, ValueError):
                pass
        if "screensaver_timeout" in body:
            try:
                prefs.screensaver_timeout = max(0, min(3600, int(body["screensaver_timeout"])))
            except (TypeError, ValueError):
                pass
        if "splash_delay" in body:
            try:
                prefs.splash_delay = max(0, min(15, int(body["splash_delay"])))
            except (TypeError, ValueError):
                pass
        if "bg_music_volume" in body:
            try:
                prefs.bg_music_volume = max(0.0, min(1.0, float(body["bg_music_volume"])))
            except (TypeError, ValueError):
                pass
        if "score_mode" in body and body["score_mode"] in ("both", "fun", "audience", "off"):
            prefs.score_mode = body["score_mode"]
            prefs.disable_score = body["score_mode"] == "off"
        if "bg_video_choice" in body:
            prefs.bg_video_choice = sanitize_text(str(body["bg_video_choice"]), 64) or "palco_microfone_4k.mp4"
        if "theme" in body and body["theme"] in ("dark", "light"):
            prefs.theme = body["theme"]
        for pf in ("low_score_phrases", "mid_score_phrases", "high_score_phrases"):
            if pf in body:
                setattr(prefs, pf, str(body[pf])[:1000])

        touch_room(room, cfg)
        db.flush()
        _emit_snapshot(db, room)
        return jsonify({"ok": True, "preferences": serialize_preferences(prefs)})


@bp.route("/participants", methods=["GET"])
def api_participants(code: str):
    with session_scope() as db:
        room, _p, _s, err = _require_participant(db, code, require_role=("host",))
        if err:
            return err
        assert room is not None
        rows = (
            db.execute(
                select(Participant)
                .where(Participant.room_id == room.id)
                .order_by(Participant.joined_at.asc())
            )
            .scalars()
            .all()
        )
        return jsonify(
            {
                "ok": True,
                "participants": [
                    {
                        "id": p.id,
                        "nickname": p.nickname,
                        "role": p.role,
                        "is_banned": p.is_banned,
                        "joined_at": p.joined_at.isoformat() + "Z",
                        "last_seen_at": p.last_seen_at.isoformat() + "Z",
                    }
                    for p in rows
                ],
            }
        )


@bp.route("/participants/<pid>/role", methods=["POST"])
def api_participant_role(code: str, pid: str):
    with session_scope() as db:
        room, host, _s, err = _require_participant(
            db, code, require_role=("host",), require_csrf=True
        )
        if err:
            return err
        assert room is not None and host is not None
        body = request.get_json(silent=True) or {}
        new_role = str(body.get("role", "")).strip().lower()
        if new_role == "host":
            try:
                target = transfer_host_role(db, room, host, pid)
            except ValueError as exc:
                return jsonify({"ok": False, "error": str(exc)}), 404
            _emit_snapshot(db, room)
            return jsonify({"ok": True, "message": f"Administração transferida para {target.nickname}."})
        if new_role not in ("kj", "guest"):
            return jsonify({"ok": False, "error": "Função inválida."}), 400
        target = db.execute(
            select(Participant).where(Participant.id == pid, Participant.room_id == room.id)
        ).scalar_one_or_none()
        if target is None or target.id == host.id:
            return jsonify({"ok": False, "error": "Participante inválido."}), 404
        target.role = new_role
        db.flush()
        _emit_snapshot(db, room)
        return jsonify({"ok": True})


@bp.route("/participants/<pid>/ban", methods=["POST"])
def api_ban_participant(code: str, pid: str):
    with session_scope() as db:
        room, host, _s, err = _require_participant(
            db, code, require_role=("host",), require_csrf=True
        )
        if err:
            return err
        assert room is not None and host is not None
        target = db.execute(
            select(Participant).where(Participant.id == pid, Participant.room_id == room.id)
        ).scalar_one_or_none()
        if target is None or target.id == host.id:
            return jsonify({"ok": False, "error": "Não é possível remover este participante."}), 400
        target.is_banned = True
        db.query(ParticipantSession).filter(
            ParticipantSession.participant_id == target.id,
            ParticipantSession.room_id == room.id,
        ).update({"revoked_at": utcnow()})
        db.flush()
        _emit_snapshot(db, room)
        return jsonify({"ok": True})


@bp.route("/lock", methods=["POST"])
def api_toggle_lock(code: str):
    with session_scope() as db:
        room, _p, _s, err = _require_participant(
            db, code, require_role=("host",), require_csrf=True
        )
        if err:
            return err
        assert room is not None
        body = request.get_json(silent=True) or {}
        room.is_locked = bool(body.get("is_locked", not room.is_locked))
        db.flush()
        _emit_snapshot(db, room)
        return jsonify({"ok": True, "is_locked": room.is_locked})


@bp.route("/tv-pin/rotate", methods=["POST"])
def api_rotate_tv_pin(code: str):
    with session_scope() as db:
        room, _p, _s, err = _require_participant(
            db, code, require_role=("host",), require_csrf=True
        )
        if err:
            return err
        assert room is not None
        new_pin = rotate_tv_pairing_pin(db, room)
        return jsonify({"ok": True, "tv_pairing_pin": new_pin})


@bp.route("/recover-host", methods=["POST"])
def api_recover_host(code: str):
    limiter = current_app.config["RATE_LIMITER"]
    if not limiter.allow(f"recover:{get_client_ip()}", limit=10, window_seconds=300):
        return jsonify({"ok": False, "error": "Muitas tentativas. Aguarde."}), 429
    with session_scope() as db:
        room, participant, _s, err = _require_participant(db, code, require_csrf=True)
        if err:
            return err
        assert room is not None and participant is not None
        body = request.get_json(silent=True) or {}
        token = str(body.get("recovery_token", "")).strip()
        if not recover_host_access(db, room, token, participant):
            return jsonify({"ok": False, "error": "Código de anfitrião inválido."}), 403
        _emit_snapshot(db, room)
        return jsonify(
            {
                "ok": True,
                "message": "Você agora é o Anfitrião desta festa!",
                "snapshot": build_room_snapshot(db, room, participant),
            }
        )


@bp.route("/close", methods=["POST"])
def api_close_room(code: str):
    with session_scope() as db:
        room, _p, _s, err = _require_participant(
            db, code, require_role=("host",), require_csrf=True
        )
        if err:
            return err
        assert room is not None
        room_id = room.id
        close_room(db, room)
        socketio = current_app.config.get("SOCKETIO")
        if socketio:
            broadcast_to_room(
                socketio,
                room_id,
                "room_closed",
                {"message": "Esta festa foi encerrada pelo anfitrião."},
            )
        return jsonify({"ok": True, "message": "Festa encerrada com sucesso."})


@bp.route("/me/nickname", methods=["POST"])
def api_update_my_nickname(code: str):
    """Allow a participant to update their own display nickname inside the party."""
    from pikaraoke.models import QueueItem

    with session_scope() as db:
        room, participant, _s, err = _require_participant(db, code, require_csrf=True)
        if err:
            return err
        assert room is not None and participant is not None
        body = request.get_json(silent=True) or {}
        new_nick = sanitize_text(body.get("nickname"), 40)
        if not new_nick:
            return jsonify({"ok": False, "error": "Informe um apelido válido."}), 400
        participant.nickname = new_nick
        db.query(QueueItem).filter(
            QueueItem.room_id == room.id,
            QueueItem.singer_participant_id == participant.id,
            QueueItem.status == "queued",
        ).update({"singer_name": new_nick})
        db.flush()
        _emit_snapshot(db, room)
        return jsonify({"ok": True, "nickname": new_nick})


@bp.route("/autocomplete", methods=["GET"])
def api_autocomplete(code: str):
    """Strict local-only autocomplete suggestions (NEVER calls YouTube Data API)."""
    cfg = current_app.config["APP_CONFIG"]
    if not cfg.ff_local_autocomplete:
        return jsonify({"ok": True, "suggestions": []})
    from pikaraoke.models import Song
    from pikaraoke.services.catalog_service import normalize_search_text

    with session_scope() as db:
        room, _p, _s, err = _require_participant(db, code)
        if err:
            return err
        q = sanitize_text(request.args.get("q"), 80)
        norm_q = normalize_search_text(q)
        if not norm_q or len(norm_q) < 3:
            return jsonify({"ok": True, "suggestions": []})

        tokens = [t for t in norm_q.split() if len(t) >= 2]
        if not tokens:
            return jsonify({"ok": True, "suggestions": []})

        stmt = select(Song).where(Song.curation_status == "approved")
        for tok in tokens[:4]:
            like_tok = f"%{tok}%"
            stmt = stmt.where(
                Song.normalized_title.ilike(like_tok)
                | Song.normalized_artist.ilike(like_tok)
            )
        rows = db.execute(stmt.limit(40)).scalars().all()

        def _rank(s: Song) -> tuple[int, int, str]:
            nt = s.normalized_title or ""
            na = s.normalized_artist or ""
            if nt.startswith(norm_q):
                tier = 0
            elif norm_q in nt:
                tier = 1
            elif na.startswith(norm_q):
                tier = 2
            else:
                tier = 3
            return (tier, -(s.play_count or 0), nt)

        rows = sorted(rows, key=_rank)
        seen_labels: set[str] = set()
        suggestions = []
        for s in rows:
            key = f"{s.normalized_title}|{s.normalized_artist}"
            if key in seen_labels:
                continue
            seen_labels.add(key)
            suggestions.append(
                {
                    "title": s.title or "",
                    "artist": s.artist or "",
                    "label": f"{s.title or ''} — {s.artist or ''}".strip(" —"),
                }
            )
            if len(suggestions) >= 6:
                break
        return jsonify({"ok": True, "suggestions": suggestions, "source": "catalog_local"})


@bp.route("/rate-version", methods=["POST"])
def api_rate_version(code: str):
    """Independent karaoke VIDEO quality feedback (separate from singer score)."""
    cfg = current_app.config["APP_CONFIG"]
    if not cfg.ff_version_ratings:
        return jsonify({"ok": False, "error": "Avaliação de versão desativada."}), 404
    from pikaraoke.models import VersionRating
    from pikaraoke.services.evolution_service import (
        VERSION_RATING_CATEGORIES,
        recalculate_version_quality,
    )

    with session_scope() as db:
        room, participant, _s, err = _require_participant(db, code, require_csrf=True)
        if err:
            return err
        assert room is not None and participant is not None
        limiter = current_app.config["RATE_LIMITER"]
        if not limiter.allow(f"rate_ver:{room.id}:{participant.id}", limit=15, window_seconds=300):
            return jsonify({"ok": False, "error": "Aguarde antes de enviar mais avaliações."}), 429

        body = request.get_json(silent=True) or {}
        playback_id = sanitize_text(body.get("playback_id"), 64)
        video_id = sanitize_text(body.get("video_id"), 16)
        category = str(body.get("category", "")).strip().lower()
        comment = sanitize_text(body.get("comment"), 300)
        if not playback_id or not video_id or category not in VERSION_RATING_CATEGORIES:
            return jsonify({"ok": False, "error": "Dados de avaliação inválidos."}), 400

        # Validate playback_id + video_id actually belong to a playback inside THIS room
        from pikaraoke.models import PlayHistory

        pb_state = db.get(PlaybackState, room.id)
        matches_current = (
            pb_state is not None
            and pb_state.playback_id == playback_id
            and pb_state.video_id == video_id
        )
        matches_history = False
        if not matches_current:
            hist_row = db.execute(
                select(PlayHistory.id).where(
                    PlayHistory.room_id == room.id,
                    PlayHistory.playback_id == playback_id,
                    PlayHistory.video_id == video_id,
                )
            ).scalar_one_or_none()
            matches_history = hist_row is not None
        if not matches_current and not matches_history:
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": "Apresentação não encontrada nesta festa para avaliação.",
                    }
                ),
                404,
            )

        existing = db.execute(
            select(VersionRating).where(
                VersionRating.playback_id == playback_id,
                VersionRating.participant_id == participant.id,
            )
        ).scalar_one_or_none()
        if existing is not None:
            return jsonify({"ok": False, "error": "Você já avaliou esta versão nesta apresentação."}), 409

        _lbl, is_pos = VERSION_RATING_CATEGORIES[category]
        db.add(
            VersionRating(
                room_id=room.id,
                playback_id=playback_id,
                video_id=video_id,
                participant_id=participant.id,
                category=category,
                is_positive=is_pos,
                comment=comment,
            )
        )
        db.flush()
        score, q_label = recalculate_version_quality(
            db, video_id, min_samples=cfg.version_rating_min_samples
        )
        return jsonify(
            {
                "ok": True,
                "message": "Obrigado pelo feedback sobre a versão!",
                "quality_score": score,
                "quality_label": q_label,
            }
        )


@bp.route("/retrospective", methods=["POST"])
def api_create_retrospective(code: str):
    """Host-only: generate/refresh read-only shareable party retrospective link."""
    cfg = current_app.config["APP_CONFIG"]
    if not cfg.ff_retrospective:
        return jsonify({"ok": False, "error": "Retrospectiva desativada."}), 404
    from pikaraoke.services.evolution_service import build_room_retrospective

    with session_scope() as db:
        room, participant, _s, err = _require_participant(
            db, code, require_role=("host", "kj"), require_csrf=True
        )
        if err:
            return err
        assert room is not None
        retro = build_room_retrospective(db, room, cfg)
        base = (cfg.public_base_url or request.host_url).rstrip("/")
        return jsonify(
            {
                "ok": True,
                "share_token": retro.share_token,
                "url": f"{base}/retrospectiva/{retro.share_token}",
                "is_enabled": retro.is_enabled,
                "hide_participants": retro.hide_participants,
                "expires_at": retro.expires_at.isoformat(),
            }
        )


@bp.route("/retrospective/toggle", methods=["POST"])
def api_toggle_retrospective(code: str):
    """Host-only: enable/disable, hide nicknames, or delete the party retrospective."""
    from pikaraoke.models import RoomRetrospective

    with session_scope() as db:
        room, _p, _s, err = _require_participant(
            db, code, require_role=("host", "kj"), require_csrf=True
        )
        if err:
            return err
        assert room is not None
        retro = db.execute(
            select(RoomRetrospective).where(RoomRetrospective.room_id == room.id)
        ).scalar_one_or_none()
        if retro is None:
            return jsonify({"ok": False, "error": "Retrospectiva não encontrada."}), 404
        body = request.get_json(silent=True) or {}
        if body.get("delete"):
            db.delete(retro)
            return jsonify({"ok": True, "deleted": True})
        if "is_enabled" in body:
            retro.is_enabled = bool(body["is_enabled"])
        if "hide_participants" in body:
            retro.hide_participants = bool(body["hide_participants"])
        db.flush()
        return jsonify(
            {
                "ok": True,
                "is_enabled": retro.is_enabled,
                "hide_participants": retro.hide_participants,
            }
        )
