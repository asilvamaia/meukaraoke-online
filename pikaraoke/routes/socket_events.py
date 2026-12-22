"""Multi-tenant, room-isolated Socket.IO event handlers."""

from __future__ import annotations

import logging
import math
import threading
import time
from typing import Any

from flask import current_app, request
from flask_socketio import SocketIO, disconnect, emit, join_room, leave_room

from pikaraoke.db import session_scope
from pikaraoke.models import PlaybackDevice, PlaybackState, Reaction, RoomPreference, utcnow
from pikaraoke.security import sanitize_room_code, session_cookie_name, tv_cookie_name
from pikaraoke.services.queue_service import finish_current_song
from pikaraoke.services.room_service import (
    authenticate_participant,
    authenticate_tv_device,
    build_room_snapshot,
    get_active_room,
)
from pikaraoke.services.youtube_service import mark_video_playback_failure

ALLOWED_REACTIONS = frozenset({"👏", "❤️", "🔥", "⭐", "🎉", "🎤"})
MAX_TOTAL_SOCKETS = 1000
UNAUTH_SOCKET_TIMEOUT_S = 10.0
TV_POSITION_MIN_INTERVAL_S = 0.5
MAX_TRACK_SECONDS = 86400.0

_state_lock = threading.Lock()
# sid -> {"room_id": str, "room_code": str, "kind": "participant"|"tv", "actor_id": str, "nickname": str}
_connected_sockets: dict[str, dict[str, Any]] = {}
# room_id -> master tv sid
_room_master_sid: dict[str, str] = {}
# sid -> last reaction monotonic timestamp
_reaction_last_sent: dict[str, float] = {}
# sid -> last tv_playback_position monotonic timestamp
_position_last_sent: dict[str, float] = {}
# sid -> connected monotonic timestamp (for unauthenticated socket reaping)
_pending_auth_sids: dict[str, float] = {}


def socket_room_name(room_id: str) -> str:
    return f"room:{room_id}"


def get_connected_socket_count() -> int:
    with _state_lock:
        return len(_connected_sockets)


def broadcast_to_room(socketio: SocketIO, room_id: str, event: str, payload: Any = None) -> None:
    """Emit a Socket.IO event strictly to clients authorized in room_id."""
    socketio.emit(event, payload, to=socket_room_name(room_id), namespace="/")


def setup_socket_events(socketio: SocketIO) -> None:
    @socketio.on("connect")
    def handle_connect() -> bool | None:
        sid = request.sid
        with _state_lock:
            if len(_connected_sockets) + len(_pending_auth_sids) >= MAX_TOTAL_SOCKETS:
                logging.warning("Rejecting socket %s: global connection limit reached", sid)
                return False
            _pending_auth_sids[sid] = time.monotonic()

        if not current_app.config.get("TESTING"):
            def _enforce_auth_timeout(target_sid: str) -> None:
                socketio.sleep(UNAUTH_SOCKET_TIMEOUT_S)
                with _state_lock:
                    still_unauth = target_sid in _pending_auth_sids and target_sid not in _connected_sockets
                    if still_unauth:
                        _pending_auth_sids.pop(target_sid, None)
                if still_unauth:
                    try:
                        socketio.server.disconnect(target_sid, namespace="/")
                    except Exception:
                        pass

            socketio.start_background_task(_enforce_auth_timeout, sid)

        logging.debug("Socket connected: %s", sid)
        return True

    @socketio.on("join_party")
    def handle_join_party(data: dict[str, Any] | None = None) -> dict[str, Any]:
        """Authenticate socket via HttpOnly cookie and join ONLY that party's room."""
        if not isinstance(data, dict):
            return {"ok": False, "error": "Payload inválido."}

        code = sanitize_room_code(data.get("room_code"))
        mode = str(data.get("mode", "participant")).strip().lower()
        if not code:
            return {"ok": False, "error": "Código da festa inválido."}

        sid = request.sid
        with session_scope() as db:
            room = get_active_room(db, code)
            if room is None:
                return {"ok": False, "error": "Festa não encontrada ou encerrada."}

            if mode == "tv":
                raw_tv = request.cookies.get(tv_cookie_name(room.code))
                device = authenticate_tv_device(db, room, raw_tv)
                if device is None:
                    return {"ok": False, "error": "TV não pareada nesta festa."}

                device.socket_sid = sid
                device.last_heartbeat_at = utcnow()
                with _state_lock:
                    _pending_auth_sids.pop(sid, None)
                    _connected_sockets[sid] = {
                        "room_id": room.id,
                        "room_code": room.code,
                        "kind": "tv",
                        "actor_id": device.id,
                        "nickname": device.label,
                    }
                    # Elect master if none currently connected for this room
                    current_master = _room_master_sid.get(room.id)
                    if not current_master or current_master not in _connected_sockets:
                        _room_master_sid[room.id] = sid
                        device.is_master = True
                    is_master = _room_master_sid.get(room.id) == sid

                join_room(socket_room_name(room.id))
                snapshot = build_room_snapshot(db, room, None)
                emit("tv_role", {"is_master": is_master, "device_id": device.id})
                emit("room_snapshot", snapshot)
                return {"ok": True, "is_master": is_master}

            # Participant socket
            raw_token = request.cookies.get(session_cookie_name(room.code))
            participant, _sess = authenticate_participant(db, room, raw_token)
            if participant is None:
                return {"ok": False, "error": "Sessão não autorizada para esta festa."}

            with _state_lock:
                _pending_auth_sids.pop(sid, None)
                _connected_sockets[sid] = {
                    "room_id": room.id,
                    "room_code": room.code,
                    "kind": "participant",
                    "actor_id": participant.id,
                    "nickname": participant.nickname,
                }
            join_room(socket_room_name(room.id))
            snapshot = build_room_snapshot(db, room, participant)
            emit("room_snapshot", snapshot)
            broadcast_to_room(
                socketio,
                room.id,
                "participant_presence",
                {"participants_count": snapshot["room"]["participants_count"]},
            )
            return {"ok": True}

    @socketio.on("disconnect")
    def handle_disconnect() -> None:
        sid = request.sid
        with _state_lock:
            _pending_auth_sids.pop(sid, None)
            info = _connected_sockets.pop(sid, None)
            _reaction_last_sent.pop(sid, None)
            _position_last_sent.pop(sid, None)
            if info:
                room_id = info["room_id"]
                leave_room(socket_room_name(room_id))
                if info["kind"] == "tv" and _room_master_sid.get(room_id) == sid:
                    _room_master_sid.pop(room_id, None)
                    # Promote another connected TV in the same room if available
                    for other_sid, other_info in _connected_sockets.items():
                        if other_info["room_id"] == room_id and other_info["kind"] == "tv":
                            _room_master_sid[room_id] = other_sid
                            socketio.emit(
                                "tv_role",
                                {"is_master": True, "device_id": other_info["actor_id"]},
                                to=other_sid,
                                namespace="/",
                            )
                            break

    @socketio.on("tv_playback_position")
    def handle_tv_position(data: dict[str, Any] | None = None) -> None:
        """Accept playback position & duration strictly from the room's master TV."""
        if not isinstance(data, dict):
            return
        sid = request.sid
        now_m = time.monotonic()
        with _state_lock:
            info = _connected_sockets.get(sid)
            if not info or info["kind"] != "tv":
                return
            if now_m - _position_last_sent.get(sid, 0.0) < TV_POSITION_MIN_INTERVAL_S:
                return
            _position_last_sent[sid] = now_m
            room_id = info["room_id"]
            if _room_master_sid.get(room_id) != sid:
                # Re-elect if master seat is empty
                if room_id not in _room_master_sid:
                    _room_master_sid[room_id] = sid
                    emit("tv_role", {"is_master": True, "device_id": info["actor_id"]})
                else:
                    return

        playback_id = str(data.get("playback_id") or "")
        try:
            pos_val = float(data.get("position", 0.0))
        except (TypeError, ValueError, OverflowError):
            return
        if not math.isfinite(pos_val) or pos_val < 0.0 or pos_val > MAX_TRACK_SECONDS:
            return
        position = pos_val

        dur_int = None
        raw_dur = data.get("duration")
        if raw_dur is not None:
            try:
                dur_f = float(raw_dur)
                if math.isfinite(dur_f) and 1.0 <= dur_f <= MAX_TRACK_SECONDS:
                    dur_int = int(dur_f)
            except (TypeError, ValueError, OverflowError):
                dur_int = None

        with session_scope() as db:
            state = db.get(PlaybackState, room_id)
            if state is None or not state.playback_id or state.playback_id != playback_id:
                return
            state.position_seconds = position
            if dur_int and not state.duration_seconds:
                state.duration_seconds = dur_int
            state.updated_at = utcnow()
            dev = db.get(PlaybackDevice, info["actor_id"])
            if dev:
                dev.last_heartbeat_at = utcnow()

        broadcast_to_room(
            socketio,
            room_id,
            "playback_position",
            {
                "playback_id": playback_id,
                "position_seconds": position,
                "duration_seconds": dur_int,
            },
        )

    @socketio.on("tv_song_ended")
    def handle_tv_song_ended(data: dict[str, Any] | None = None) -> None:
        """Advance queue ONLY when reported by the room's authorized master TV."""
        if not isinstance(data, dict):
            return
        sid = request.sid
        with _state_lock:
            info = _connected_sockets.get(sid)
            if not info or info["kind"] != "tv":
                return
            room_id = info["room_id"]
            if _room_master_sid.get(room_id) != sid:
                return

        playback_id = str(data.get("playback_id") or "")
        reason = str(data.get("reason") or "complete")[:32]
        fun_score = None
        raw_fun = data.get("fun_score")
        if raw_fun is not None:
            try:
                f_val = float(raw_fun)
                if math.isfinite(f_val) and 0.0 <= f_val <= 100.0:
                    fun_score = int(f_val)
            except (TypeError, ValueError, OverflowError):
                fun_score = None
        cfg = current_app.config["APP_CONFIG"]

        with session_scope() as db:
            room = get_active_room(db, info["room_code"])
            if room is None or room.id != room_id:
                return
            result = finish_current_song(db, room, cfg, playback_id, reason=reason, fun_score=fun_score)
            if result is None:
                return
            snapshot = build_room_snapshot(db, room, None)

        broadcast_to_room(socketio, room_id, "song_finished", result)
        broadcast_to_room(socketio, room_id, "room_snapshot", snapshot)

    @socketio.on("tv_playback_error")
    def handle_tv_playback_error(data: dict[str, Any] | None = None) -> None:
        """Handle unembeddable/unavailable YouTube video reported by authorized master TV."""
        if not isinstance(data, dict):
            return
        sid = request.sid
        with _state_lock:
            info = _connected_sockets.get(sid)
            if not info or info["kind"] != "tv":
                return
            room_id = info["room_id"]
            if _room_master_sid.get(room_id) != sid:
                return

        playback_id = str(data.get("playback_id") or "")
        video_id = str(data.get("video_id") or "")[:16]
        try:
            err_f = float(data.get("error_code", 0))
            error_code = int(err_f) if (math.isfinite(err_f) and 0 <= err_f <= 9999) else 0
        except (TypeError, ValueError, OverflowError):
            error_code = 0
        cfg = current_app.config["APP_CONFIG"]

        failure_info: dict[str, Any] = {"alternatives": []}
        with session_scope() as db:
            room = get_active_room(db, info["room_code"])
            if room is None or room.id != room_id:
                return
            if video_id:
                failure_info = mark_video_playback_failure(db, video_id, error_code)
            result = finish_current_song(db, room, cfg, playback_id, reason=f"yt_error_{error_code}")
            snapshot = build_room_snapshot(db, room, None)

        if result:
            alts = failure_info.get("alternatives") or []
            msg = (
                "Vídeo indisponível na TV. Existem outras versões desta música no catálogo — avançando a fila!"
                if alts
                else "Vídeo indisponível para reprodução incorporada no YouTube. Pulando para a próxima!"
            )
            broadcast_to_room(
                socketio,
                room_id,
                "room_notification",
                {"message": msg, "category": "warning", "alternatives": alts},
            )
            broadcast_to_room(socketio, room_id, "room_snapshot", snapshot)

    @socketio.on("send_reaction")
    def handle_send_reaction(data: dict[str, Any] | None = None) -> None:
        """Broadcast live reaction strictly to the sender's authorized room."""
        if not isinstance(data, dict):
            return
        emoji = str(data.get("emoji") or "").strip()
        if emoji not in ALLOWED_REACTIONS:
            return
        sid = request.sid
        now_m = time.monotonic()
        with _state_lock:
            info = _connected_sockets.get(sid)
            if not info or info["kind"] != "participant":
                return
            if now_m - _reaction_last_sent.get(sid, 0.0) < 0.4:
                return
            _reaction_last_sent[sid] = now_m
            room_id = info["room_id"]
            sender_name = info["nickname"]
            actor_id = info["actor_id"]

        with session_scope() as db:
            prefs = db.get(RoomPreference, room_id)
            if prefs and not prefs.enable_reactions:
                return
            db.add(
                Reaction(
                    room_id=room_id,
                    participant_id=actor_id,
                    emoji=emoji,
                    sender_name=sender_name,
                    created_at=utcnow(),
                )
            )

        broadcast_to_room(
            socketio,
            room_id,
            "tv_reaction",
            {"emoji": emoji, "sender": sender_name},
        )
