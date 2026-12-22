"""Multi-tenant queue, fair rotation, playback progression, and voting service."""

from __future__ import annotations

import datetime
import random
import threading
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from pikaraoke.config import Config
from pikaraoke.models import (
    Participant,
    PlaybackState,
    PlayHistory,
    QueueItem,
    Room,
    RoomPreference,
    SongReference,
    Vote,
    new_uuid,
    utcnow,
)
from pikaraoke.security import sanitize_text
from pikaraoke.services.room_service import touch_room

_locks_guard = threading.Lock()
_room_locks: dict[str, threading.Lock] = {}


def get_room_lock(room_id: str) -> threading.Lock:
    with _locks_guard:
        lock = _room_locks.get(room_id)
        if lock is None:
            lock = threading.Lock()
            _room_locks[room_id] = lock
        return lock


def _resequence_queue(items: list[QueueItem]) -> None:
    for idx, item in enumerate(items):
        item.position = idx


def _calculate_fair_queue_position(
    db: Session,
    room_id: str,
    queued_items: list[QueueItem],
    now_playing_singer: str | None,
    singer_name: str,
) -> int:
    """Fair round-robin algorithm adapted directly from PiKaraoke's QueueManager."""
    history_rows = db.execute(
        select(PlayHistory.singer_name, func.count(PlayHistory.id))
        .where(PlayHistory.room_id == room_id)
        .group_by(PlayHistory.singer_name)
    ).all()
    turns_taken: dict[str, int] = {str(name).lower(): int(cnt) for name, cnt in history_rows}
    if now_playing_singer:
        key = now_playing_singer.lower()
        turns_taken[key] = turns_taken.get(key, 0) + 1

    current_round = max(max(turns_taken.values(), default=0) - 1, 0)
    ranks: dict[str, tuple[int, int]] = {
        singer: (max(turns, current_round), turns) for singer, turns in turns_taken.items()
    }

    placed: list[tuple[int, int]] = []
    for item in queued_items:
        singer = item.singer_name.lower()
        round_num, turns = ranks.get(singer, (current_round, 0))
        ranks[singer] = (round_num + 1, round_num + 1)
        placed.append((round_num, turns))

    target = ranks.get(singer_name.lower(), (current_round, 0))
    for index, rank in enumerate(placed):
        if rank > target:
            return index
    return len(queued_items)


def enqueue_song(
    db: Session,
    room: Room,
    participant: Participant,
    song_ref: SongReference,
    cfg: Config,
    singer_override: str | None = None,
    duet_partner: str | None = None,
    add_to_front: bool = False,
) -> tuple[bool, str, QueueItem | None]:
    """Add a song reference to the room queue with fair queue, limits, and dedup."""
    with get_room_lock(room.id):
        prefs = db.get(RoomPreference, room.id)
        state = db.get(PlaybackState, room.id)

        # Only host or KJ can override singer name (KJ mode) or add to front
        can_manage = participant.role in ("host", "kj")
        effective_singer = (
            sanitize_text(singer_override, 40)
            if (can_manage and singer_override and singer_override.strip())
            else participant.nickname
        )
        effective_duet = sanitize_text(duet_partner, 40) or None
        effective_front = bool(add_to_front and can_manage)

        queued_items = (
            db.execute(
                select(QueueItem)
                .where(QueueItem.room_id == room.id, QueueItem.status == "queued")
                .order_by(QueueItem.position.asc(), QueueItem.created_at.asc())
            )
            .scalars()
            .all()
        )

        if len(queued_items) >= cfg.max_queue_size:
            return False, "A fila atingiu o limite máximo de músicas.", None

        # Duplicate check (queued or currently playing)
        if (state and state.is_playing and state.video_id == song_ref.video_id) or any(
            q.video_id == song_ref.video_id for q in queued_items
        ):
            return False, f"Esta música já está na fila ou tocando: {song_ref.title}", None

        # Per-user limit check (hosts/KJs exempt only when queueing for someone else)
        limit = prefs.limit_user_songs_by if prefs else 0
        if limit > 0:
            singer_lower = effective_singer.lower()
            count = sum(1 for q in queued_items if q.singer_name.lower() == singer_lower)
            if state and state.is_playing and (state.singer_name or "").lower() == singer_lower:
                count += 1
            if count >= limit:
                return (
                    False,
                    f"Limite de {limit} música(s) por participante na fila atingido!",
                    None,
                )

        item = QueueItem(
            room_id=room.id,
            video_id=song_ref.video_id,
            title=song_ref.title,
            artist=song_ref.artist,
            thumbnail_url=song_ref.thumbnail_url,
            duration_seconds=song_ref.duration_seconds,
            singer_participant_id=(
                participant.id if effective_singer == participant.nickname else None
            ),
            singer_name=effective_singer,
            duet_partner_name=effective_duet,
            status="queued",
        )
        db.add(item)

        if effective_front:
            queued_items.insert(0, item)
        elif prefs and prefs.enable_fair_queue:
            insert_pos = _calculate_fair_queue_position(
                db,
                room.id,
                queued_items,
                state.singer_name if (state and state.is_playing) else None,
                effective_singer,
            )
            queued_items.insert(insert_pos, item)
        else:
            queued_items.append(item)

        _resequence_queue(queued_items)
        touch_room(room, cfg)
        db.flush()

        # Auto-start if nothing is playing and autoplay is enabled
        if (
            state is not None
            and not (state.is_playing and state.video_id)
            and (prefs is None or prefs.autoplay)
        ):
            _start_next_locked(db, room, state)

        return True, f"Adicionada à fila: {song_ref.title}", item


def _start_next_locked(db: Session, room: Room, state: PlaybackState) -> QueueItem | None:
    """Pop the first queued item and load it into PlaybackState (caller holds room lock)."""
    next_item = db.execute(
        select(QueueItem)
        .where(QueueItem.room_id == room.id, QueueItem.status == "queued")
        .order_by(QueueItem.position.asc(), QueueItem.created_at.asc())
    ).scalars().first()

    now = utcnow()
    if next_item is None:
        state.playback_id = None
        state.current_queue_item_id = None
        state.video_id = None
        state.title = None
        state.singer_name = None
        state.duet_partner_name = None
        state.duration_seconds = None
        state.position_seconds = 0.0
        state.is_playing = False
        state.is_paused = False
        state.voting_open = False
        state.voting_closes_at = None
        state.started_at = None
        state.updated_at = now
        db.flush()
        return None

    next_item.status = "playing"
    remaining = (
        db.execute(
            select(QueueItem)
            .where(QueueItem.room_id == room.id, QueueItem.status == "queued")
            .order_by(QueueItem.position.asc(), QueueItem.created_at.asc())
        )
        .scalars()
        .all()
    )
    _resequence_queue(remaining)

    prefs = db.get(RoomPreference, room.id)
    voting_enabled = prefs is not None and prefs.score_mode in ("audience", "both") and not prefs.disable_score

    state.playback_id = new_uuid()
    state.current_queue_item_id = next_item.id
    state.video_id = next_item.video_id
    state.title = next_item.title
    state.singer_name = next_item.singer_name
    state.duet_partner_name = next_item.duet_partner_name
    state.duration_seconds = next_item.duration_seconds
    state.position_seconds = 0.0
    state.is_playing = True
    state.is_paused = False
    state.voting_open = voting_enabled
    state.voting_closes_at = None
    state.started_at = now
    state.updated_at = now

    song_ref = db.get(SongReference, next_item.video_id)
    if song_ref:
        song_ref.play_count += 1

    db.flush()
    return next_item


def start_next_song(db: Session, room: Room, cfg: Config) -> QueueItem | None:
    with get_room_lock(room.id):
        state = db.get(PlaybackState, room.id)
        if state is None:
            return None
        touch_room(room, cfg)
        return _start_next_locked(db, room, state)


def finish_current_song(
    db: Session,
    room: Room,
    cfg: Config,
    playback_id: str | None,
    reason: str = "complete",
    fun_score: int | None = None,
) -> dict[str, Any] | None:
    """Idempotently end the current song, record play history & scores, and advance queue."""
    with get_room_lock(room.id):
        state = db.get(PlaybackState, room.id)
        if state is None or not state.playback_id:
            return None
        # Strict idempotency guard: ignore stale or duplicate end_song reports!
        if playback_id and state.playback_id != playback_id:
            return None

        finished_playback_id = state.playback_id
        finished_video_id = state.video_id or ""
        finished_title = state.title or ""
        finished_singer = state.singer_name or "Cantor"
        finished_duet = state.duet_partner_name

        # Mark queue item played/skipped
        singer_pid = None
        if state.current_queue_item_id:
            q_item = db.get(QueueItem, state.current_queue_item_id)
            if q_item and q_item.room_id == room.id:
                q_item.status = "skipped" if reason == "skip" else "played"
                singer_pid = q_item.singer_participant_id

        # Aggregate audience votes for this playback
        votes = (
            db.execute(
                select(Vote).where(
                    Vote.room_id == room.id,
                    Vote.playback_id == finished_playback_id,
                )
            )
            .scalars()
            .all()
        )
        vote_count = len(votes)
        audience_score = (
            round(sum(v.score for v in votes) / vote_count, 1) if vote_count > 0 else None
        )

        prefs = db.get(RoomPreference, room.id)
        computed_fun_score = fun_score
        if computed_fun_score is None and reason == "complete" and (prefs is None or not prefs.disable_score):
            # Playful biased random score (same feel as score.js)
            computed_fun_score = max(1, min(99, int((random.random() ** 0.5) * 99)))

        # Only insert PlayHistory once per playback_id
        existing_hist = db.execute(
            select(PlayHistory).where(PlayHistory.playback_id == finished_playback_id)
        ).scalar_one_or_none()
        if existing_hist is None and finished_video_id:
            db.add(
                PlayHistory(
                    room_id=room.id,
                    playback_id=finished_playback_id,
                    video_id=finished_video_id,
                    title=finished_title,
                    singer_participant_id=singer_pid,
                    singer_name=finished_singer,
                    duet_partner_name=finished_duet,
                    fun_score=computed_fun_score,
                    audience_score=audience_score,
                    vote_count=vote_count,
                    end_reason=reason[:32],
                    played_at=utcnow(),
                )
            )

        # Clear current state and optionally auto-advance
        autoplay = prefs.autoplay if prefs else True
        if autoplay:
            next_item = _start_next_locked(db, room, state)
        else:
            state.playback_id = None
            state.current_queue_item_id = None
            state.video_id = None
            state.title = None
            state.singer_name = None
            state.duet_partner_name = None
            state.duration_seconds = None
            state.position_seconds = 0.0
            state.is_playing = False
            state.is_paused = False
            state.voting_open = False
            state.updated_at = utcnow()
            next_item = None

        touch_room(room, cfg)
        db.flush()
        return {
            "ended_playback_id": finished_playback_id,
            "title": finished_title,
            "singer_name": finished_singer,
            "fun_score": computed_fun_score,
            "audience_score": audience_score,
            "vote_count": vote_count,
            "reason": reason,
            "next_item_id": next_item.id if next_item else None,
        }


def remove_queue_item(
    db: Session,
    room: Room,
    participant: Participant,
    item_id: str,
    cfg: Config,
) -> tuple[bool, str]:
    with get_room_lock(room.id):
        item = db.execute(
            select(QueueItem).where(
                QueueItem.id == item_id,
                QueueItem.room_id == room.id,
                QueueItem.status == "queued",
            )
        ).scalar_one_or_none()
        if item is None:
            return False, "Item não encontrado na fila."
        is_owner = item.singer_participant_id == participant.id
        if participant.role not in ("host", "kj") and not is_owner:
            return False, "Você só pode remover suas próprias músicas da fila."
        item.status = "removed"
        remaining = (
            db.execute(
                select(QueueItem)
                .where(QueueItem.room_id == room.id, QueueItem.status == "queued")
                .order_by(QueueItem.position.asc(), QueueItem.created_at.asc())
            )
            .scalars()
            .all()
        )
        _resequence_queue(remaining)
        touch_room(room, cfg)
        db.flush()
        return True, f"Removida da fila: {item.title}"


def reorder_queue(
    db: Session,
    room: Room,
    old_index: int,
    new_index: int,
    cfg: Config,
) -> bool:
    with get_room_lock(room.id):
        items = (
            db.execute(
                select(QueueItem)
                .where(QueueItem.room_id == room.id, QueueItem.status == "queued")
                .order_by(QueueItem.position.asc(), QueueItem.created_at.asc())
            )
            .scalars()
            .all()
        )
        if not (0 <= old_index < len(items) and 0 <= new_index < len(items)):
            return False
        moved = items.pop(old_index)
        items.insert(new_index, moved)
        _resequence_queue(items)
        touch_room(room, cfg)
        db.flush()
        return True


def clear_queue(db: Session, room: Room, cfg: Config) -> None:
    with get_room_lock(room.id):
        db.query(QueueItem).filter(
            QueueItem.room_id == room.id, QueueItem.status == "queued"
        ).update({"status": "removed"})
        touch_room(room, cfg)
        db.flush()


def submit_vote(
    db: Session,
    room: Room,
    participant: Participant,
    score: int,
) -> tuple[bool, str, dict[str, Any]]:
    """Server-validated audience vote (1 vote per participant per performance, score 1..10)."""
    if score < 1 or score > 10:
        return False, "A nota deve ser entre 1 e 10.", {}
    state = db.get(PlaybackState, room.id)
    if state is None or not state.playback_id or not state.is_playing:
        return False, "Nenhuma apresentação em andamento para avaliar.", {}
    if not state.voting_open:
        return False, "A votação da plateia está desativada nesta festa.", {}

    existing = db.execute(
        select(Vote).where(
            Vote.room_id == room.id,
            Vote.playback_id == state.playback_id,
            Vote.participant_id == participant.id,
        )
    ).scalar_one_or_none()
    if existing is not None:
        return False, "Você já votou nesta apresentação!", {}

    db.add(
        Vote(
            room_id=room.id,
            playback_id=state.playback_id,
            participant_id=participant.id,
            score=score,
            created_at=utcnow(),
        )
    )
    db.flush()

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
    avg = round(sum(v.score for v in votes) / len(votes), 1) if votes else None
    return (
        True,
        f"Voto registrado: {score}/10!",
        {"vote_count": len(votes), "vote_avg": avg, "playback_id": state.playback_id},
    )


def reap_stalled_playbacks(db: Session, cfg: Config, socketio=None) -> int:
    """Auto-advance rooms where playback exceeded duration + 90s without TV heartbeat."""
    from pikaraoke.routes.socket_events import broadcast_to_room
    from pikaraoke.services.room_service import build_room_snapshot

    now = utcnow()
    heartbeat_cutoff = now - datetime.timedelta(seconds=90)
    stalled_states = (
        db.execute(
            select(PlaybackState).where(
                PlaybackState.is_playing.is_(True),
                PlaybackState.is_paused.is_(False),
                PlaybackState.playback_id.is_not(None),
                PlaybackState.updated_at <= heartbeat_cutoff,
            )
        )
        .scalars()
        .all()
    )
    advanced = 0
    for st in stalled_states:
        if st.started_at is None:
            continue
        max_run = (st.duration_seconds or 300) + 90
        if (now - st.started_at).total_seconds() < max_run:
            continue
        room = db.get(Room, st.room_id)
        if room is None or room.status != "active":
            continue
        res = finish_current_song(db, room, cfg, st.playback_id, reason="watchdog_timeout")
        if res is not None:
            advanced += 1
            if socketio is not None:
                broadcast_to_room(
                    socketio,
                    room.id,
                    "room_snapshot",
                    build_room_snapshot(db, room, None),
                )
    return advanced
