"""Multi-tenant room, participant, TV pairing, and lifecycle management."""

from __future__ import annotations

import datetime
import hashlib
import hmac
import logging
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from pikaraoke.config import Config
from pikaraoke.models import (
    Favorite,
    Participant,
    ParticipantSession,
    PlaybackDevice,
    PlaybackState,
    PlayHistory,
    QueueItem,
    Room,
    RoomPreference,
    Vote,
    utcnow,
)
from pikaraoke.security import (
    generate_pairing_pin,
    generate_room_code,
    generate_token,
    hash_token,
    sanitize_room_code,
    sanitize_text,
    verify_token_hash,
)

DEFAULT_SCORE_PHRASES = {
    "low": [
        "Valeu a coragem! Na próxima você arrasa!",
        "O importante é se divertir no palco!",
        "A plateia gostou da energia, bora pra próxima!",
    ],
    "mid": [
        "Mandou bem demais! Quase no topo!",
        "Show de bola! A galera curtiu muito!",
        "Bela apresentação! O microfone é seu!",
    ],
    "high": [
        "ESPETACULAR! Nasceu uma estrela!",
        "Nota máxima de presença de palco! Bis! Bis!",
        "Simplesmente incrível! A festa foi ao delírio!",
    ],
}


def _unique_room_code(db: Session) -> str:
    for _ in range(20):
        code = generate_room_code()
        exists = db.execute(select(Room.id).where(Room.code == code)).first()
        if not exists:
            return code
    return generate_room_code(8)


FIXED_TEST_ROOM_TTL_DAYS = 3650
_FIXED_CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"


def is_fixed_test_room(room_or_code: Room | str | None, cfg: Config) -> bool:
    if room_or_code is None:
        return False
    code = room_or_code.code if isinstance(room_or_code, Room) else str(room_or_code)
    fixed_code = sanitize_room_code(cfg.fixed_test_room_code)
    return bool(fixed_code and sanitize_room_code(code) == fixed_code)


def derive_fixed_test_host_code(cfg: Config) -> str:
    """Deterministic XXXX-XXXX host recovery code for the permanent test room."""
    fixed_code = sanitize_room_code(cfg.fixed_test_room_code) or "TESTE1"
    digest = hmac.new(
        cfg.secret_key.encode("utf-8"),
        f"mko-fixed-test-host:{fixed_code}".encode("utf-8"),
        hashlib.sha256,
    ).digest()
    chars = [_FIXED_CODE_ALPHABET[b % len(_FIXED_CODE_ALPHABET)] for b in digest[:8]]
    return f"{''.join(chars[:4])}-{''.join(chars[4:])}"


def derive_fixed_test_tv_pin(cfg: Config) -> str:
    """Deterministic 6-digit TV pairing PIN for the permanent test room."""
    fixed_code = sanitize_room_code(cfg.fixed_test_room_code) or "TESTE1"
    digest = hmac.new(
        cfg.secret_key.encode("utf-8"),
        f"mko-fixed-test-tv-pin:{fixed_code}".encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return "".join(str(b % 10) for b in digest[:6])


def ensure_fixed_test_room(db: Session, cfg: Config) -> dict[str, Any]:
    """Ensure the permanent fixed test room exists, is active, and never expires."""
    fixed_code = sanitize_room_code(cfg.fixed_test_room_code) or "TESTE1"
    fixed_name = sanitize_text(cfg.fixed_test_room_name, 80) or "Sala Fixa de Testes"
    host_code = derive_fixed_test_host_code(cfg)
    tv_pin = derive_fixed_test_tv_pin(cfg)
    now = utcnow()
    far_future = now + datetime.timedelta(days=FIXED_TEST_ROOM_TTL_DAYS)

    room = db.execute(select(Room).where(Room.code == fixed_code)).scalar_one_or_none()
    if room is None:
        room = Room(
            code=fixed_code,
            name=fixed_name,
            admin_token_hash=hash_token(host_code),
            tv_pairing_code_hash=hash_token(tv_pin),
            tv_pairing_code_display=tv_pin,
            status="active",
            is_locked=False,
            created_at=now,
            last_activity_at=now,
            expires_at=far_future,
        )
        db.add(room)
        db.flush()
    else:
        changed = False
        if room.status != "active":
            room.status = "active"
            room.closed_at = None
            changed = True
        if room.expires_at < now + datetime.timedelta(days=30):
            room.expires_at = far_future
            changed = True
        if not verify_token_hash(host_code, room.admin_token_hash):
            room.admin_token_hash = hash_token(host_code)
            changed = True
        if room.tv_pairing_code_display != tv_pin or not verify_token_hash(tv_pin, room.tv_pairing_code_hash):
            room.tv_pairing_code_display = tv_pin
            room.tv_pairing_code_hash = hash_token(tv_pin)
            changed = True
        if changed:
            db.flush()

    # Ensure host participant, PlaybackState, and RoomPreference exist
    host = db.get(Participant, room.host_participant_id) if room.host_participant_id else None
    if host is None or host.room_id != room.id:
        host = (
            db.execute(
                select(Participant)
                .where(Participant.room_id == room.id, Participant.role == "host")
                .order_by(Participant.joined_at.asc())
            )
            .scalars()
            .first()
        )
    if host is None:
        host = Participant(
            room_id=room.id,
            nickname="Admin (Testes)",
            role="host",
            joined_at=now,
            last_seen_at=now,
        )
        db.add(host)
        db.flush()
    if room.host_participant_id != host.id:
        room.host_participant_id = host.id
        db.flush()

    if db.execute(select(PlaybackState).where(PlaybackState.room_id == room.id)).scalar_one_or_none() is None:
        db.add(PlaybackState(room_id=room.id, updated_at=now))
    if db.execute(select(RoomPreference).where(RoomPreference.room_id == room.id)).scalar_one_or_none() is None:
        db.add(RoomPreference(room_id=room.id))
    db.flush()

    return {
        "room": room,
        "host": host,
        "code": room.code,
        "name": room.name,
        "tv_pin": tv_pin,
        "host_code": host_code,
    }


def open_fixed_test_room_host_session(db: Session, cfg: Config) -> dict[str, Any]:
    """Create a fresh host session cookie for 1-click access to the fixed test room."""
    info = ensure_fixed_test_room(db, cfg)
    room: Room = info["room"]
    host: Participant = info["host"]
    now = utcnow()
    host.last_seen_at = now
    raw_session_token = generate_token(32)
    sess = ParticipantSession(
        participant_id=host.id,
        room_id=room.id,
        token_hash=hash_token(raw_session_token),
        csrf_token=generate_token(24),
        created_at=now,
        last_seen_at=now,
        expires_at=now + datetime.timedelta(seconds=cfg.session_ttl_seconds),
    )
    db.add(sess)
    touch_room(room, cfg)
    db.flush()
    return {
        **info,
        "session_token": raw_session_token,
    }


def open_fixed_test_room_tv_session(db: Session, cfg: Config) -> dict[str, Any]:
    """Pair a TV device for 1-click access to the fixed test room TV view."""
    info = ensure_fixed_test_room(db, cfg)
    room: Room = info["room"]
    device, raw_tv_token = pair_tv_device(db, room, info["tv_pin"], label="TV Testes (Plataforma)")
    return {
        **info,
        "device": device,
        "tv_token": raw_tv_token,
    }


def reset_fixed_test_room(db: Session, cfg: Config) -> dict[str, Any]:
    """Clear queue, history, votes, playback, and extra guests while preserving fixed credentials."""
    info = ensure_fixed_test_room(db, cfg)
    room: Room = info["room"]
    host: Participant = info["host"]
    now = utcnow()

    db.query(QueueItem).filter(QueueItem.room_id == room.id).delete(synchronize_session=False)
    db.query(PlayHistory).filter(PlayHistory.room_id == room.id).delete(synchronize_session=False)
    db.query(Vote).filter(Vote.room_id == room.id).delete(synchronize_session=False)
    db.query(Favorite).filter(
        Favorite.room_id == room.id,
        Favorite.participant_id != host.id,
    ).delete(synchronize_session=False)
    db.query(ParticipantSession).filter(
        ParticipantSession.room_id == room.id,
        ParticipantSession.participant_id != host.id,
    ).delete(synchronize_session=False)
    db.query(Participant).filter(
        Participant.room_id == room.id,
        Participant.id != host.id,
    ).delete(synchronize_session=False)

    pb = db.execute(select(PlaybackState).where(PlaybackState.room_id == room.id)).scalar_one_or_none()
    if pb is not None:
        pb.current_queue_item_id = None
        pb.playback_id = None
        pb.video_id = None
        pb.title = None
        pb.singer_name = None
        pb.duet_partner_name = None
        pb.duration_seconds = None
        pb.position_seconds = 0.0
        pb.is_playing = False
        pb.is_paused = False
        pb.voting_open = False
        pb.updated_at = now

    room.is_locked = False
    touch_room(room, cfg)
    db.flush()
    return info


def touch_room(room: Room, cfg: Config) -> None:
    now = utcnow()
    room.last_activity_at = now
    if is_fixed_test_room(room, cfg):
        room.expires_at = now + datetime.timedelta(days=FIXED_TEST_ROOM_TTL_DAYS)
    else:
        room.expires_at = now + datetime.timedelta(seconds=cfg.room_idle_timeout)


def create_room(
    db: Session,
    room_name: str,
    host_nickname: str,
    cfg: Config,
) -> dict[str, Any]:
    """Create a new independent karaoke party room with its host session."""
    clean_name = sanitize_text(room_name, 80)
    clean_nick = sanitize_text(host_nickname, 40)
    if not clean_name:
        raise ValueError("Informe o nome da festa.")
    if not clean_nick:
        raise ValueError("Informe o apelido do anfitrião.")

    now = utcnow()
    code = _unique_room_code(db)
    raw_rec = generate_pairing_pin(8)
    admin_recovery_token = f"{raw_rec[:4]}-{raw_rec[4:]}"
    pairing_pin = generate_pairing_pin(6)

    room = Room(
        code=code,
        name=clean_name,
        admin_token_hash=hash_token(admin_recovery_token),
        tv_pairing_code_hash=hash_token(pairing_pin),
        tv_pairing_code_display=pairing_pin,
        status="active",
        is_locked=False,
        created_at=now,
        last_activity_at=now,
        expires_at=now + datetime.timedelta(seconds=cfg.room_idle_timeout),
    )
    db.add(room)
    db.flush()

    host = Participant(
        room_id=room.id,
        nickname=clean_nick,
        role="host",
        joined_at=now,
        last_seen_at=now,
    )
    db.add(host)
    db.flush()

    room.host_participant_id = host.id

    raw_session_token = generate_token(32)
    csrf_token = generate_token(24)
    sess = ParticipantSession(
        participant_id=host.id,
        room_id=room.id,
        token_hash=hash_token(raw_session_token),
        csrf_token=csrf_token,
        created_at=now,
        last_seen_at=now,
        expires_at=now + datetime.timedelta(seconds=cfg.session_ttl_seconds),
    )
    db.add(sess)
    db.add(PlaybackState(room_id=room.id, updated_at=now))
    db.add(RoomPreference(room_id=room.id))
    db.flush()

    return {
        "room": room,
        "participant": host,
        "session_token": raw_session_token,
        "csrf_token": csrf_token,
        "admin_recovery_token": admin_recovery_token,
        "tv_pairing_pin": pairing_pin,
    }


def get_active_room(db: Session, code: str) -> Room | None:
    clean_code = sanitize_room_code(code)
    if not clean_code:
        return None
    room = db.execute(select(Room).where(Room.code == clean_code)).scalar_one_or_none()
    if room is None:
        return None
    if room.status == "active" and room.expires_at <= utcnow():
        room.status = "expired"
        room.closed_at = utcnow()
        db.flush()
    return room if room.status == "active" else None


def join_room(
    db: Session,
    room: Room,
    nickname: str,
    cfg: Config,
) -> dict[str, Any]:
    """Add an anonymous guest participant to a room."""
    if room.status != "active":
        raise ValueError("Esta festa foi encerrada ou expirou.")
    if room.is_locked:
        raise ValueError("O anfitrião bloqueou a entrada de novos convidados nesta festa.")

    clean_nick = sanitize_text(nickname, 40)
    if not clean_nick:
        raise ValueError("Informe seu apelido para entrar na festa.")

    active_count = db.execute(
        select(func.count(Participant.id)).where(
            Participant.room_id == room.id,
            Participant.is_banned.is_(False),
        )
    ).scalar_one()
    if active_count >= cfg.max_room_participants:
        raise ValueError("Esta festa atingiu o limite máximo de participantes.")

    now = utcnow()
    participant = Participant(
        room_id=room.id,
        nickname=clean_nick,
        role="guest",
        joined_at=now,
        last_seen_at=now,
    )
    db.add(participant)
    db.flush()

    raw_session_token = generate_token(32)
    csrf_token = generate_token(24)
    sess = ParticipantSession(
        participant_id=participant.id,
        room_id=room.id,
        token_hash=hash_token(raw_session_token),
        csrf_token=csrf_token,
        created_at=now,
        last_seen_at=now,
        expires_at=now + datetime.timedelta(seconds=cfg.session_ttl_seconds),
    )
    db.add(sess)
    touch_room(room, cfg)
    db.flush()

    return {
        "participant": participant,
        "session_token": raw_session_token,
        "csrf_token": csrf_token,
    }


def authenticate_participant(
    db: Session,
    room: Room,
    raw_token: str | None,
) -> tuple[Participant | None, ParticipantSession | None]:
    """Authenticate a participant session strictly scoped to the given room."""
    if not raw_token or room is None or room.status != "active":
        return None, None
    token_hash = hash_token(raw_token)
    now = utcnow()
    sess = db.execute(
        select(ParticipantSession).where(
            ParticipantSession.token_hash == token_hash,
            ParticipantSession.room_id == room.id,
            ParticipantSession.revoked_at.is_(None),
            ParticipantSession.expires_at > now,
        )
    ).scalar_one_or_none()
    if sess is None:
        return None, None

    participant = db.execute(
        select(Participant).where(
            Participant.id == sess.participant_id,
            Participant.room_id == room.id,
            Participant.is_banned.is_(False),
        )
    ).scalar_one_or_none()
    if participant is None:
        return None, None

    sess.last_seen_at = now
    participant.last_seen_at = now
    return participant, sess


def pair_tv_device(
    db: Session,
    room: Room,
    pairing_pin: str | None,
    label: str = "TV Principal",
    authorized_by_host: bool = False,
) -> tuple[PlaybackDevice, str]:
    """Authorize a TV playback device for a room via pairing PIN or host session."""
    if room.status != "active":
        raise ValueError("Esta festa não está ativa.")
    if not authorized_by_host:
        clean_pin = sanitize_room_code(pairing_pin)
        if not verify_token_hash(clean_pin, room.tv_pairing_code_hash):
            raise ValueError("Código de pareamento da TV inválido.")

    now = utcnow()
    raw_tv_token = generate_token(32)
    existing_master = db.execute(
        select(PlaybackDevice).where(
            PlaybackDevice.room_id == room.id,
            PlaybackDevice.revoked_at.is_(None),
            PlaybackDevice.is_master.is_(True),
        )
    ).scalar_one_or_none()

    device = PlaybackDevice(
        room_id=room.id,
        label=sanitize_text(label, 80) or "TV Principal",
        token_hash=hash_token(raw_tv_token),
        is_master=existing_master is None,
        last_heartbeat_at=now,
        created_at=now,
    )
    db.add(device)
    db.flush()
    return device, raw_tv_token


def authenticate_tv_device(
    db: Session,
    room: Room,
    raw_tv_token: str | None,
) -> PlaybackDevice | None:
    """Validate an authorized TV playback device strictly scoped to the given room."""
    if not raw_tv_token or room is None or room.status != "active":
        return None
    return db.execute(
        select(PlaybackDevice).where(
            PlaybackDevice.token_hash == hash_token(raw_tv_token),
            PlaybackDevice.room_id == room.id,
            PlaybackDevice.revoked_at.is_(None),
        )
    ).scalar_one_or_none()


def rotate_tv_pairing_pin(db: Session, room: Room) -> str:
    new_pin = generate_pairing_pin(6)
    room.tv_pairing_code_hash = hash_token(new_pin)
    room.tv_pairing_code_display = new_pin
    db.flush()
    return new_pin


def recover_host_access(
    db: Session,
    room: Room,
    recovery_token: str,
    participant: Participant,
) -> bool:
    """Restore host role to a participant presenting the room's recovery code/token."""
    raw = recovery_token.strip()
    clean = sanitize_room_code(raw)
    formatted = f"{clean[:4]}-{clean[4:]}" if len(clean) == 8 else raw
    matched = (
        verify_token_hash(raw, room.admin_token_hash)
        or verify_token_hash(raw.upper(), room.admin_token_hash)
        or verify_token_hash(formatted, room.admin_token_hash)
    )
    if not matched:
        return False
    if room.host_participant_id and room.host_participant_id != participant.id:
        old_host = db.get(Participant, room.host_participant_id)
        if old_host and old_host.room_id == room.id and old_host.role == "host":
            old_host.role = "guest"
    participant.role = "host"
    room.host_participant_id = participant.id
    db.flush()
    return True


def transfer_host_role(
    db: Session,
    room: Room,
    current_host: Participant,
    target_participant_id: str,
) -> Participant:
    target = db.execute(
        select(Participant).where(
            Participant.id == target_participant_id,
            Participant.room_id == room.id,
            Participant.is_banned.is_(False),
        )
    ).scalar_one_or_none()
    if target is None:
        raise ValueError("Participante de destino não encontrado nesta festa.")
    current_host.role = "guest"
    target.role = "host"
    room.host_participant_id = target.id
    db.flush()
    return target


def close_room(db: Session, room: Room) -> None:
    now = utcnow()
    room.status = "closed"
    room.closed_at = now
    db.query(ParticipantSession).filter(
        ParticipantSession.room_id == room.id,
        ParticipantSession.revoked_at.is_(None),
    ).update({"revoked_at": now})
    db.query(PlaybackDevice).filter(
        PlaybackDevice.room_id == room.id,
        PlaybackDevice.revoked_at.is_(None),
    ).update({"revoked_at": now, "is_master": False, "socket_sid": None})
    state = db.get(PlaybackState, room.id)
    if state:
        state.is_playing = False
        state.is_paused = False
        state.playback_id = None
        state.video_id = None
        state.title = None
        state.singer_name = None
        state.duet_partner_name = None
        state.updated_at = now
    db.flush()


def cleanup_expired_rooms(db: Session, cfg: Config) -> dict[str, int]:
    """Expire idle rooms, revoke expired sessions, and purge old closed rooms."""
    now = utcnow()
    fixed_code = sanitize_room_code(cfg.fixed_test_room_code)
    expired_rooms = (
        db.execute(
            select(Room).where(
                Room.status == "active",
                Room.expires_at <= now,
                Room.code != fixed_code,
            )
        )
        .scalars()
        .all()
    )
    expired_count = 0
    for room in expired_rooms:
        room.status = "expired"
        room.closed_at = now
        db.query(ParticipantSession).filter(
            ParticipantSession.room_id == room.id,
            ParticipantSession.revoked_at.is_(None),
        ).update({"revoked_at": now})
        expired_count += 1

    retention_cutoff = now - datetime.timedelta(seconds=cfg.room_retention_seconds)
    old_rooms = (
        db.execute(
            select(Room).where(
                Room.status.in_(["closed", "expired"]),
                Room.closed_at.is_not(None),
                Room.closed_at <= retention_cutoff,
                Room.code != fixed_code,
            )
        )
        .scalars()
        .all()
    )
    purged_count = len(old_rooms)
    for old_room in old_rooms:
        db.delete(old_room)

    revoked_sessions = (
        db.query(ParticipantSession)
        .filter(ParticipantSession.expires_at <= now, ParticipantSession.revoked_at.is_(None))
        .update({"revoked_at": now})
    )
    db.flush()
    if expired_count or purged_count:
        logging.info(
            "Lifecycle cleanup: expired=%d purged=%d sessions_revoked=%d",
            expired_count,
            purged_count,
            revoked_sessions,
        )
    return {
        "expired_rooms": expired_count,
        "purged_rooms": purged_count,
        "revoked_sessions": int(revoked_sessions),
    }


def get_room_rankings(db: Session, room_id: str) -> list[dict[str, Any]]:
    """Compute per-room singer leaderboard from play history."""
    rows = (
        db.execute(select(PlayHistory).where(PlayHistory.room_id == room_id))
        .scalars()
        .all()
    )
    stats: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = row.singer_name.strip().lower()
        entry = stats.setdefault(
            key,
            {
                "singer": row.singer_name,
                "songs_sung": 0,
                "best_fun_score": 0,
                "avg_audience_score": None,
                "_audience_sum": 0.0,
                "_audience_count": 0,
                "total_points": 0,
            },
        )
        entry["songs_sung"] += 1
        if row.fun_score is not None:
            entry["best_fun_score"] = max(entry["best_fun_score"], int(row.fun_score))
        if row.audience_score is not None and row.vote_count > 0:
            entry["_audience_sum"] += float(row.audience_score)
            entry["_audience_count"] += 1
        score_points = (
            int(round(row.audience_score * 10))
            if row.audience_score is not None and row.vote_count > 0
            else (row.fun_score or 75)
        )
        entry["total_points"] += score_points

    result = []
    for entry in stats.values():
        avg_aud = (
            round(entry["_audience_sum"] / entry["_audience_count"], 1)
            if entry["_audience_count"] > 0
            else None
        )
        result.append(
            {
                "singer": entry["singer"],
                "songs_sung": entry["songs_sung"],
                "best_fun_score": entry["best_fun_score"],
                "avg_audience_score": avg_aud,
                "total_points": entry["total_points"],
            }
        )
    result.sort(key=lambda r: (-r["total_points"], -r["songs_sung"], r["singer"].lower()))
    return result


def get_score_phrases(prefs: RoomPreference | None) -> dict[str, list[str]]:
    def _parse(raw: str | None, fallback: list[str]) -> list[str]:
        if not raw or not raw.strip():
            return fallback
        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        return lines or fallback

    if prefs is None:
        return dict(DEFAULT_SCORE_PHRASES)
    return {
        "low": _parse(prefs.low_score_phrases, DEFAULT_SCORE_PHRASES["low"]),
        "mid": _parse(prefs.mid_score_phrases, DEFAULT_SCORE_PHRASES["mid"]),
        "high": _parse(prefs.high_score_phrases, DEFAULT_SCORE_PHRASES["high"]),
    }


def serialize_preferences(prefs: RoomPreference) -> dict[str, Any]:
    return {
        "limit_user_songs_by": prefs.limit_user_songs_by,
        "enable_fair_queue": prefs.enable_fair_queue,
        "autoplay": prefs.autoplay,
        "disable_score": prefs.disable_score,
        "score_mode": prefs.score_mode,
        "enable_reactions": prefs.enable_reactions,
        "hide_qr_code": prefs.hide_qr_code,
        "hide_url": prefs.hide_url,
        "hide_logo": prefs.hide_logo,
        "hide_overlay": prefs.hide_overlay,
        "show_splash_clock": prefs.show_splash_clock,
        "screensaver_timeout": prefs.screensaver_timeout,
        "bg_video_choice": prefs.bg_video_choice,
        "disable_bg_video": prefs.disable_bg_video,
        "disable_bg_music": prefs.disable_bg_music,
        "bg_music_volume": prefs.bg_music_volume,
        "splash_delay": prefs.splash_delay,
        "theme": prefs.theme,
        "low_score_phrases": prefs.low_score_phrases,
        "mid_score_phrases": prefs.mid_score_phrases,
        "high_score_phrases": prefs.high_score_phrases,
    }


def build_room_snapshot(
    db: Session,
    room: Room,
    participant: Participant | None = None,
) -> dict[str, Any]:
    """Build complete synchronized state snapshot for a room (safe for reconnection)."""
    state = db.get(PlaybackState, room.id)
    prefs = db.get(RoomPreference, room.id)

    queued_items = (
        db.execute(
            select(QueueItem)
            .where(QueueItem.room_id == room.id, QueueItem.status == "queued")
            .order_by(QueueItem.position.asc(), QueueItem.created_at.asc())
        )
        .scalars()
        .all()
    )

    remaining_current = 0
    if state and state.is_playing and state.video_id:
        dur = state.duration_seconds or 210
        remaining_current = max(0, int(dur - (state.position_seconds or 0)))

    queue_payload = []
    cumulative_wait = remaining_current
    my_turn = None
    for idx, item in enumerate(queued_items):
        entry = {
            "id": item.id,
            "video_id": item.video_id,
            "title": item.title,
            "artist": item.artist,
            "thumbnail_url": item.thumbnail_url,
            "duration_seconds": item.duration_seconds,
            "singer_participant_id": item.singer_participant_id,
            "singer_name": item.singer_name,
            "duet_partner_name": item.duet_partner_name,
            "position": idx + 1,
            "estimated_wait_seconds": cumulative_wait,
        }
        queue_payload.append(entry)
        if (
            my_turn is None
            and participant is not None
            and (
                item.singer_participant_id == participant.id
                or item.singer_name.lower() == participant.nickname.lower()
            )
        ):
            my_turn = {
                "position": idx + 1,
                "estimated_wait_seconds": cumulative_wait,
                "title": item.title,
                "item_id": item.id,
            }
        cumulative_wait += item.duration_seconds or 210

    participants_count = db.execute(
        select(func.count(Participant.id)).where(
            Participant.room_id == room.id,
            Participant.is_banned.is_(False),
        )
    ).scalar_one()

    tv_devices_count = db.execute(
        select(func.count(PlaybackDevice.id)).where(
            PlaybackDevice.room_id == room.id,
            PlaybackDevice.revoked_at.is_(None),
        )
    ).scalar_one()

    # Voting info for current playback
    vote_count = 0
    vote_avg = None
    my_vote = None
    if state and state.playback_id:
        votes = (
            db.execute(
                select(Vote).where(
                    Vote.room_id == room.id,
                    Vote.playback_id == state.playback_id,
                )
            )
            .scalars()
            .all()
        )
        vote_count = len(votes)
        if vote_count > 0:
            vote_avg = round(sum(v.score for v in votes) / vote_count, 1)
        if participant is not None:
            for v in votes:
                if v.participant_id == participant.id:
                    my_vote = v.score
                    break

    favorite_ids: list[str] = []
    if participant is not None:
        favorite_ids = list(
            db.execute(
                select(Favorite.video_id).where(
                    Favorite.room_id == room.id,
                    Favorite.participant_id == participant.id,
                )
            )
            .scalars()
            .all()
        )

    up_next = queue_payload[0] if queue_payload else None

    current_singer_participant_id = None
    if state and state.is_playing and state.current_queue_item_id:
        cur_q = db.get(QueueItem, state.current_queue_item_id)
        if cur_q and cur_q.room_id == room.id:
            current_singer_participant_id = cur_q.singer_participant_id

    can_skip_current = bool(
        state
        and state.is_playing
        and state.video_id
        and participant is not None
        and (
            participant.role in ("host", "kj")
            or (
                current_singer_participant_id is not None
                and current_singer_participant_id == participant.id
            )
        )
    )

    return {
        "room": {
            "id": room.id,
            "code": room.code,
            "name": room.name,
            "status": room.status,
            "is_locked": room.is_locked,
            "participants_count": participants_count,
            "tv_devices_count": tv_devices_count,
            "expires_at": room.expires_at.isoformat() + "Z",
        },
        "now_playing": {
            "playback_id": state.playback_id if state else None,
            "video_id": state.video_id if state else None,
            "title": state.title if state else None,
            "singer_name": state.singer_name if state else None,
            "singer_participant_id": current_singer_participant_id,
            "duet_partner_name": state.duet_partner_name if state else None,
            "duration_seconds": state.duration_seconds if state else None,
            "position_seconds": state.position_seconds if state else 0.0,
            "is_playing": bool(state and state.is_playing and state.video_id),
            "is_paused": bool(state and state.is_paused),
            "volume": state.volume if state else 0.85,
            "voting_open": bool(state and state.voting_open),
            "vote_count": vote_count,
            "vote_avg": vote_avg,
            "my_vote": my_vote,
            "can_skip_current": can_skip_current,
            "up_next": up_next,
        },
        "queue": queue_payload,
        "my_turn": my_turn,
        "favorites": favorite_ids,
        "rankings": get_room_rankings(db, room.id)[:10],
        "preferences": serialize_preferences(prefs) if prefs else {},
        "me": (
            {
                "id": participant.id,
                "nickname": participant.nickname,
                "role": participant.role,
            }
            if participant
            else None
        ),
    }
