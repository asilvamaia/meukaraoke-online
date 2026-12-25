"""Post-test evolution services: telemetry, unmet demand, version quality, alerts,
normalization rules, device metrics, retrospective builder, and CSV safety helpers.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import math
import re
import secrets
from collections import Counter
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from pikaraoke.config import Config
from pikaraoke.models import (
    AdminAlert,
    ApiQuotaUsage,
    DeviceMetric,
    NormalizationRule,
    Participant,
    PlayHistory,
    Reaction,
    Room,
    RoomRetrospective,
    SearchLog,
    Song,
    SongVersion,
    UnmetDemand,
    UserFeedback,
    VersionRating,
    Vote,
    utcnow,
)
from pikaraoke.security import sanitize_text
from pikaraoke.services.catalog_service import normalize_search_text


# ---------------------------------------------------------------------------
# Security: CSV Formula-Injection Protection
# ---------------------------------------------------------------------------
_CSV_DANGEROUS_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def csv_safe_cell(value: Any) -> str:
    """Escape values starting with spreadsheet formula characters."""
    s = "" if value is None else str(value)
    if s and s[0] in _CSV_DANGEROUS_PREFIXES:
        return "'" + s
    return s


# ---------------------------------------------------------------------------
# Privacy-Safe Coarse Device Classification (Zero Fingerprinting)
# ---------------------------------------------------------------------------
def parse_coarse_device(user_agent: str | None) -> tuple[str, str]:
    ua = (user_agent or "").lower()
    if not ua:
        return ("Desconhecido", "Desconhecido")

    # Platform / OS
    if "tizen" in ua:
        platform = "Samsung Tizen"
    elif "web0s" in ua or "webos" in ua:
        platform = "LG webOS"
    elif "googletv" in ua or "google tv" in ua:
        platform = "Google TV"
    elif "android" in ua and ("tv" in ua or "aftb" in ua or "aftm" in ua or "shield" in ua):
        platform = "Android TV"
    elif "ipad" in ua:
        platform = "iPadOS"
    elif "iphone" in ua or "ipod" in ua:
        platform = "iOS"
    elif "android" in ua:
        platform = "Android"
    elif "windows" in ua:
        platform = "Windows"
    elif "macintosh" in ua or "mac os x" in ua:
        platform = "macOS"
    elif "linux" in ua:
        platform = "Linux"
    else:
        platform = "Desconhecido"

    # Browser
    if "edg/" in ua or "edge/" in ua:
        browser = "Edge"
    elif "opr/" in ua or "opera" in ua:
        browser = "Opera"
    elif "firefox/" in ua:
        browser = "Firefox"
    elif "chrome/" in ua or "crios/" in ua:
        browser = "Chrome"
    elif "safari/" in ua and "chrome" not in ua:
        browser = "Safari"
    else:
        browser = "Desconhecido"

    return (platform, browser)


def record_device_metric(db: Session, user_agent: str | None) -> None:
    platform, browser = parse_coarse_device(user_agent)
    day_key = utcnow().strftime("%Y-%m-%d")
    row = db.execute(
        select(DeviceMetric).where(
            DeviceMetric.day_key == day_key,
            DeviceMetric.platform == platform,
            DeviceMetric.browser == browser,
        )
    ).scalar_one_or_none()
    if row is None:
        db.add(DeviceMetric(day_key=day_key, platform=platform, browser=browser, count=1))
    else:
        row.count += 1
    db.flush()


# ---------------------------------------------------------------------------
# Deduplicated Admin Alert Center (no repeated spam for same active incident)
# ---------------------------------------------------------------------------
def raise_alert(
    db: Session,
    *,
    alert_key: str,
    category: str,
    severity: str,
    title: str,
    message: str,
) -> AdminAlert:
    """Create a new active alert or increment occurrences on an existing unresolved one."""
    now = utcnow()
    existing = db.execute(
        select(AdminAlert).where(
            AdminAlert.alert_key == alert_key[:80],
            AdminAlert.resolved_at.is_(None),
        )
    ).scalar_one_or_none()
    if existing is not None:
        existing.occurrences += 1
        existing.last_seen_at = now
        existing.message = message
        existing.severity = severity
        db.flush()
        return existing
    alert = AdminAlert(
        alert_key=alert_key[:80],
        category=category[:32],
        severity=severity[:16],
        title=title[:160],
        message=message,
        occurrences=1,
        first_seen_at=now,
        last_seen_at=now,
    )
    db.add(alert)
    db.flush()
    return alert


def resolve_alert(db: Session, alert_key: str) -> int:
    now = utcnow()
    rows = (
        db.execute(
            select(AdminAlert).where(
                AdminAlert.alert_key == alert_key[:80],
                AdminAlert.resolved_at.is_(None),
            )
        )
        .scalars()
        .all()
    )
    for r in rows:
        r.resolved_at = now
    db.flush()
    return len(rows)


def check_quota_alerts(db: Session, cfg: Config) -> None:
    """Raise deduplicated alerts at 50%, 75%, 90%, and 100% of daily YouTube search quota."""
    if not cfg.ff_admin_alerts:
        return
    day_key = utcnow().strftime("%Y-%m-%d")
    row = db.execute(select(ApiQuotaUsage).where(ApiQuotaUsage.day_key == day_key)).scalar_one_or_none()
    if row is None:
        return
    limit = max(1, cfg.youtube_search_daily_limit)
    pct = (row.search_calls / limit) * 100.0
    for threshold, sev in ((100, "critical"), (90, "critical"), (75, "warning"), (50, "info")):
        key = f"yt_search_quota_{day_key}_{threshold}"
        if pct >= threshold:
            raise_alert(
                db,
                alert_key=key,
                category="quota",
                severity=sev,
                title=f"Cota de pesquisa YouTube em {threshold}%",
                message=f"Consumo atual em {day_key}: {row.search_calls}/{limit} pesquisas ({pct:.0f}%).",
            )
            break


# ---------------------------------------------------------------------------
# Privacy-Safe Search Telemetry & Unmet Demand Prioritization
# ---------------------------------------------------------------------------
def _room_hash(room_id: str) -> str:
    return hashlib.sha256(room_id.encode("utf-8")).hexdigest()[:12]


def _compute_demand_priority(request_count: int, distinct_rooms: int, last_at: datetime.datetime) -> float:
    """Anti-manipulation priority: heavily weights distinct rooms and recency over raw repeats."""
    age_days = max(0.0, (utcnow() - last_at).total_seconds() / 86400.0)
    recency_factor = 1.0 / (1.0 + age_days / 7.0)
    # Log-dampen repeat count so a single party spamming cannot dominate priority
    freq_score = math.log1p(min(request_count, 500))
    return round((distinct_rooms * 3.0 + freq_score) * recency_factor, 2)


def record_search_telemetry(
    db: Session,
    *,
    raw_query: str,
    room_id: str,
    local_results_count: int,
    source: str,
    external_called: bool,
    response_ms: int,
    had_error: bool = False,
    added_to_queue: bool = False,
    total_results_count: int | None = None,
    track_unmet_demand: bool = False,
) -> None:
    """Record anonymized search statistics (no IP, cookies, or session IDs)."""
    clean = sanitize_text(raw_query, 160)
    norm = normalize_search_text(clean)
    if not norm or len(norm) < 2:
        return
    rhash = _room_hash(room_id)
    now = utcnow()
    db.add(
        SearchLog(
            normalized_query=norm,
            room_hash=rhash,
            local_results_count=max(0, int(local_results_count)),
            source=source[:32],
            external_called=bool(external_called),
            served_locally=(not external_called and local_results_count > 0),
            added_to_queue=bool(added_to_queue),
            response_ms=max(0, int(response_ms)),
            had_error=bool(had_error),
            created_at=now,
        )
    )

    effective_total = local_results_count if total_results_count is None else max(0, int(total_results_count))
    if track_unmet_demand and effective_total == 0 and not had_error:
        demand = db.execute(
            select(UnmetDemand).where(UnmetDemand.normalized_query == norm)
        ).scalar_one_or_none()
        if demand is None:
            demand = UnmetDemand(
                normalized_query=norm,
                display_query=clean,
                request_count=1,
                distinct_rooms_count=1,
                seen_room_hashes=json.dumps([rhash]),
                priority_score=_compute_demand_priority(1, 1, now),
                status="open",
                first_requested_at=now,
                last_requested_at=now,
            )
            db.add(demand)
        elif demand.status != "ignored":
            demand.request_count += 1
            demand.last_requested_at = now
            try:
                seen = json.loads(demand.seen_room_hashes or "[]")
            except Exception:
                seen = []
            if rhash not in seen:
                seen.append(rhash)
                demand.seen_room_hashes = json.dumps(seen[-200:])
                demand.distinct_rooms_count = len(seen)
            demand.priority_score = _compute_demand_priority(
                demand.request_count, demand.distinct_rooms_count, now
            )
    db.flush()


# ---------------------------------------------------------------------------
# Independent Version Quality Rating (Bayesian Smoothed 0..100 Index)
# ---------------------------------------------------------------------------
VERSION_RATING_CATEGORIES: dict[str, tuple[str, bool]] = {
    "good": ("Boa versão", True),
    "bad_audio": ("Áudio ruim", False),
    "wrong_lyrics": ("Letra incorreta", False),
    "desync_lyrics": ("Letra dessincronizada", False),
    "has_vocals": ("Contém voz original", False),
    "wrong_song": ("Música incorreta", False),
    "bad_video": ("Qualidade de imagem ruim", False),
    "failed_play": ("Vídeo não reproduziu", False),
    "other": ("Outro problema", False),
}


def quality_label_for_score(score: float | None) -> str:
    if score is None:
        return "Qualidade ainda não determinada"
    if score >= 90:
        return "Excelente"
    if score >= 75:
        return "Boa"
    if score >= 50:
        return "Regular"
    return "Necessita revisão"


def recalculate_version_quality(db: Session, video_id: str, min_samples: int = 3) -> tuple[float | None, str]:
    """Compute Bayesian-smoothed quality score (0-100) for a SongVersion.

    Prevents a single rating or a single party from skewing global quality.
    """
    ver = db.execute(
        select(SongVersion).where(SongVersion.youtube_video_id == video_id)
    ).scalar_one_or_none()
    if ver is None:
        return (None, "Qualidade ainda não determinada")

    ratings = (
        db.execute(
            select(VersionRating).where(
                VersionRating.video_id == video_id,
                VersionRating.resolved_at.is_(None),
            )
        )
        .scalars()
        .all()
    )
    total = len(ratings)
    if total < min_samples:
        ver.quality_score = None
        ver.quality_label = "Qualidade ainda não determinada"
        db.flush()
        return (None, ver.quality_label)

    # Cap influence of a single room at 3 ratings so one group cannot tank a version
    by_room: dict[str, list[VersionRating]] = {}
    for r in ratings:
        by_room.setdefault(r.room_id, []).append(r)

    pos_weighted = 0.0
    total_weighted = 0.0
    for items in by_room.values():
        capped = items[-3:]
        for it in capped:
            total_weighted += 1.0
            if it.is_positive:
                pos_weighted += 1.0

    # Bayesian smoothing with prior mean 0.78 and prior weight 2.0
    prior_m = 0.78
    prior_w = 2.0
    rating_ratio = (pos_weighted + prior_w * prior_m) / (total_weighted + prior_w)

    # Gentle technical reliability bonus/penalty
    plays = ver.success_play_count + ver.playback_error_count
    tech_ratio = (ver.success_play_count + 2.0) / (plays + 2.0) if plays > 0 else 0.9

    score = round(min(100.0, max(0.0, (rating_ratio * 0.8 + tech_ratio * 0.2) * 100.0)), 1)
    label = quality_label_for_score(score)
    ver.quality_score = score
    ver.quality_label = label
    db.flush()
    return (score, label)


# ---------------------------------------------------------------------------
# Playlist / Channel Normalization Rules (e.g. Anitta playlist prefix/suffix cleanup)
# ---------------------------------------------------------------------------
def apply_normalization_rules(
    raw_title: str,
    raw_artist: str,
    rule: NormalizationRule | dict[str, Any] | None,
) -> tuple[str, str, str | None, str | None]:
    """Apply per-source rules to clean title/artist while preserving original youtube_title."""
    title = (raw_title or "").strip()
    artist = (raw_artist or "").strip()
    if rule is None:
        return (title, artist, None, None)

    if isinstance(rule, dict):
        def_artist = (rule.get("default_artist") or "").strip()
        def_genre = (rule.get("default_genre") or "").strip() or None
        def_vtype = (rule.get("default_version_type") or "").strip() or None
        prefixes_raw = rule.get("strip_prefixes") or ""
        suffixes_raw = rule.get("strip_suffixes") or ""
        repl_raw = rule.get("replacements") or rule.get("replacements_json") or []
    else:
        def_artist = (rule.default_artist or "").strip()
        def_genre = (rule.default_genre or "").strip() or None
        def_vtype = (rule.default_version_type or "").strip() or None
        prefixes_raw = rule.strip_prefixes or ""
        suffixes_raw = rule.strip_suffixes or ""
        repl_raw = rule.replacements_json or "[]"

    for pref in [p.strip() for p in re.split(r"[\n,;]+", prefixes_raw) if p.strip()]:
        if title.lower().startswith(pref.lower()):
            title = title[len(pref) :].lstrip(" -–—|:")
    for suf in [s.strip() for s in re.split(r"[\n,;]+", suffixes_raw) if s.strip()]:
        if title.lower().endswith(suf.lower()):
            title = title[: -len(suf)].rstrip(" -–—|:")

    try:
        repls = json.loads(repl_raw) if isinstance(repl_raw, str) else repl_raw
    except Exception:
        repls = []
    if isinstance(repls, list):
        for pair in repls:
            if isinstance(pair, dict) and pair.get("from"):
                title = title.replace(str(pair["from"]), str(pair.get("to", "")))

    title = re.sub(r"\s+", " ", title).strip()
    if def_artist:
        artist = def_artist
    return (title or raw_title, artist, def_genre, def_vtype)


# ---------------------------------------------------------------------------
# Party Retrospective Builder (Etapa 3)
# ---------------------------------------------------------------------------
def build_room_retrospective(db: Session, room: Room, cfg: Config) -> RoomRetrospective:
    """Create or refresh a read-only retrospective snapshot for a party."""
    existing = db.execute(
        select(RoomRetrospective).where(RoomRetrospective.room_id == room.id)
    ).scalar_one_or_none()

    history = (
        db.execute(select(PlayHistory).where(PlayHistory.room_id == room.id))
        .scalars()
        .all()
    )
    participants = (
        db.execute(select(Participant).where(Participant.room_id == room.id))
        .scalars()
        .all()
    )
    reactions = (
        db.execute(
            select(Reaction)
            .where(Reaction.room_id == room.id)
            .order_by(Reaction.created_at.asc())
        )
        .scalars()
        .all()
    )
    reactions_count = len(reactions)
    votes_count = db.execute(
        select(func.count(Vote.id)).where(Vote.room_id == room.id)
    ).scalar_one()

    completed = [h for h in history if h.end_reason == "complete"]
    skipped = [h for h in history if h.end_reason == "skip"]
    failed = [h for h in history if h.end_reason == "error"]
    duets = [h for h in completed if h.duet_partner_name]

    singer_counts = Counter(h.singer_name for h in completed if h.singer_name)
    song_counts = Counter(h.title for h in completed if h.title)
    artist_counts: Counter[str] = Counter()
    for h in completed:
        if " - " in (h.title or ""):
            artist_counts[h.title.split(" - ", 1)[0].strip()] += 1

    # Attribute reactions to the singer on stage at that timestamp (fallback to top sender)
    received_reactions: Counter[str] = Counter()
    ordered_history = sorted(history, key=lambda h: h.played_at)
    if ordered_history and reactions:
        h_idx = 0
        prev_end: datetime.datetime | None = None
        for rx in reactions:
            while h_idx < len(ordered_history) and ordered_history[h_idx].played_at < rx.created_at:
                prev_end = ordered_history[h_idx].played_at
                h_idx += 1
            if h_idx < len(ordered_history):
                target = ordered_history[h_idx]
                window_start = max(
                    prev_end or (target.played_at - datetime.timedelta(minutes=10)),
                    target.played_at - datetime.timedelta(minutes=10),
                )
                if window_start <= rx.created_at <= target.played_at and target.singer_name:
                    received_reactions[target.singer_name] += 1

    most_reactions: dict[str, Any] | None = None
    if received_reactions:
        top_rx = received_reactions.most_common(1)[0][1]
        rx_winners = sorted(k for k, v in received_reactions.items() if v == top_rx)
        most_reactions = {
            "winner": " & ".join(rx_winners),
            "count": int(top_rx),
            "mode": "received",
            "detail": f"{top_rx} reação(ões) recebida(s) no palco",
        }
    else:
        sent_reactions = Counter(r.sender_name for r in reactions if (r.sender_name or "").strip())
        if sent_reactions:
            top_rx = sent_reactions.most_common(1)[0][1]
            rx_winners = sorted(k for k, v in sent_reactions.items() if v == top_rx)
            most_reactions = {
                "winner": " & ".join(rx_winners),
                "count": int(top_rx),
                "mode": "sent",
                "detail": f"{top_rx} reação(ões) enviada(s)",
            }

    # Best score (audience rating preferred, fallback to karaoke fun_score)
    best_score_info: dict[str, Any] | None = None
    rated_any = [h for h in completed if h.audience_score is not None and h.vote_count >= 1]
    if rated_any:
        best_row = max(rated_any, key=lambda h: (h.audience_score or 0.0, h.vote_count))
        score_val = float(best_row.audience_score or 0.0)
        best_score_info = {
            "winner": best_row.singer_name,
            "score_label": f"{score_val:.1f}/10",
            "song": best_row.title,
            "source": "audience",
            "detail": f"Nota da plateia {score_val:.1f}/10 — {best_row.title}",
        }
    else:
        fun_rows = [h for h in completed if h.fun_score is not None]
        if fun_rows:
            best_row = max(fun_rows, key=lambda h: int(h.fun_score or 0))
            best_score_info = {
                "winner": best_row.singer_name,
                "score_label": f"{int(best_row.fun_score or 0)} pts",
                "song": best_row.title,
                "source": "fun",
                "detail": f"{int(best_row.fun_score or 0)} pontos — {best_row.title}",
            }

    # Awards with transparent minimum thresholds & tie handling
    awards: list[dict[str, str]] = []
    if singer_counts:
        top_count = singer_counts.most_common(1)[0][1]
        winners = sorted(k for k, v in singer_counts.items() if v == top_count)
        awards.append(
            {
                "badge": "🎤",
                "title": "Quem Mais Cantou",
                "winner": " & ".join(winners),
                "detail": f"{top_count} apresentação(ões) concluída(s)",
            }
        )
    if most_reactions:
        awards.append(
            {
                "badge": "🔥",
                "title": "Mais Reações",
                "winner": most_reactions["winner"],
                "detail": most_reactions["detail"],
            }
        )
    rated = [h for h in completed if h.audience_score is not None and h.vote_count >= 2]
    if rated:
        best_score = max(h.audience_score for h in rated)  # type: ignore[type-var]
        best_rows = [h for h in rated if h.audience_score == best_score]
        awards.append(
            {
                "badge": "⭐",
                "title": "Melhor Avaliação da Plateia",
                "winner": best_rows[0].singer_name,
                "detail": f"Nota média {best_score}/10 — {best_rows[0].title}",
            }
        )
    elif best_score_info:
        awards.append(
            {
                "badge": "⭐",
                "title": "Melhor Nota",
                "winner": best_score_info["winner"],
                "detail": best_score_info["detail"],
            }
        )
    if duets:
        awards.append(
            {
                "badge": "🤝",
                "title": "Destaque Dueto",
                "winner": f"{duets[0].singer_name} & {duets[0].duet_partner_name}",
                "detail": duets[0].title,
            }
        )

    duration_min = max(
        0, int(((room.last_activity_at or utcnow()) - room.created_at).total_seconds() // 60)
    )
    summary: dict[str, Any] = {
        "room_name": room.name,
        "date": room.created_at.strftime("%d/%m/%Y"),
        "duration_min": duration_min,
        "participants_count": len(participants),
        "distinct_singers": len(singer_counts),
        "total_played": len(history),
        "completed_count": len(completed),
        "skipped_count": len(skipped),
        "failed_count": len(failed),
        "duets_count": len(duets),
        "votes_count": int(votes_count or 0),
        "reactions_count": int(reactions_count or 0),
        "top_singers": [{"singer": s, "count": c} for s, c in singer_counts.most_common(5)],
        "most_reactions": most_reactions,
        "best_score": best_score_info,
        "top_songs": [{"title": t, "count": c} for t, c in song_counts.most_common(5)],
        "top_artists": [{"artist": a, "count": c} for a, c in artist_counts.most_common(5)],
        "awards": awards,
    }

    now = utcnow()
    expires = now + datetime.timedelta(hours=cfg.retrospective_ttl_hours)
    if existing is None:
        existing = RoomRetrospective(
            room_id=room.id,
            share_token=secrets.token_urlsafe(18),
            summary_json=json.dumps(summary, ensure_ascii=False),
            hide_participants=True,
            is_enabled=True,
            expires_at=expires,
            created_at=now,
        )
        db.add(existing)
    else:
        existing.summary_json = json.dumps(summary, ensure_ascii=False)
        existing.expires_at = expires
    db.flush()
    return existing


# ---------------------------------------------------------------------------
# Period-Filtered Admin Dashboard Analytics (Real Data Only!)
# ---------------------------------------------------------------------------
def build_admin_dashboard_analytics(db: Session, days: int = 7) -> dict[str, Any]:
    now = utcnow()
    since = now - datetime.timedelta(days=max(1, min(365, days)))

    rooms_created = db.execute(
        select(func.count(Room.id)).where(Room.created_at >= since)
    ).scalar_one()
    rooms_closed = db.execute(
        select(func.count(Room.id)).where(Room.created_at >= since, Room.status != "active")
    ).scalar_one()
    plays_period = db.execute(
        select(func.count(PlayHistory.id)).where(PlayHistory.played_at >= since)
    ).scalar_one()
    failed_plays = db.execute(
        select(func.count(PlayHistory.id)).where(
            PlayHistory.played_at >= since, PlayHistory.end_reason == "error"
        )
    ).scalar_one()
    participants_period = db.execute(
        select(func.count(Participant.id)).where(Participant.joined_at >= since)
    ).scalar_one()

    search_total = db.execute(
        select(func.count(SearchLog.id)).where(SearchLog.created_at >= since)
    ).scalar_one()
    search_local = db.execute(
        select(func.count(SearchLog.id)).where(
            SearchLog.created_at >= since, SearchLog.served_locally.is_(True)
        )
    ).scalar_one()
    search_external = db.execute(
        select(func.count(SearchLog.id)).where(
            SearchLog.created_at >= since, SearchLog.external_called.is_(True)
        )
    ).scalar_one()

    open_demands = db.execute(
        select(func.count(UnmetDemand.id)).where(UnmetDemand.status == "open")
    ).scalar_one()
    active_alerts = db.execute(
        select(func.count(AdminAlert.id)).where(AdminAlert.resolved_at.is_(None))
    ).scalar_one()
    open_feedback = db.execute(
        select(func.count(UserFeedback.id)).where(UserFeedback.status == "new")
    ).scalar_one()

    low_quality_versions = db.execute(
        select(func.count(SongVersion.id)).where(
            SongVersion.quality_score.is_not(None), SongVersion.quality_score < 50
        )
    ).scalar_one()

    top_songs_rows = db.execute(
        select(PlayHistory.title, func.count(PlayHistory.id).label("cnt"))
        .where(PlayHistory.played_at >= since, PlayHistory.end_reason == "complete")
        .group_by(PlayHistory.title)
        .order_by(func.count(PlayHistory.id).desc())
        .limit(10)
    ).all()

    device_rows = db.execute(
        select(DeviceMetric.platform, DeviceMetric.browser, func.sum(DeviceMetric.count))
        .where(DeviceMetric.day_key >= since.strftime("%Y-%m-%d"))
        .group_by(DeviceMetric.platform, DeviceMetric.browser)
        .order_by(func.sum(DeviceMetric.count).desc())
        .limit(12)
    ).all()

    quota_history = (
        db.execute(
            select(ApiQuotaUsage)
            .where(ApiQuotaUsage.day_key >= since.strftime("%Y-%m-%d"))
            .order_by(ApiQuotaUsage.day_key.desc())
            .limit(30)
        )
        .scalars()
        .all()
    )

    fail_rate = round((failed_plays / plays_period) * 100.0, 1) if plays_period > 0 else 0.0
    local_pct = round((search_local / search_total) * 100.0, 1) if search_total > 0 else 0.0
    avg_parts = round(participants_period / rooms_created, 1) if rooms_created > 0 else 0.0

    return {
        "days": days,
        "rooms_created": int(rooms_created or 0),
        "rooms_closed": int(rooms_closed or 0),
        "participants_period": int(participants_period or 0),
        "avg_participants_per_room": avg_parts,
        "plays_period": int(plays_period or 0),
        "fail_rate_pct": fail_rate,
        "search_total": int(search_total or 0),
        "search_local": int(search_local or 0),
        "search_external": int(search_external or 0),
        "local_pct": local_pct,
        "open_demands": int(open_demands or 0),
        "active_alerts": int(active_alerts or 0),
        "open_feedback": int(open_feedback or 0),
        "low_quality_versions": int(low_quality_versions or 0),
        "top_songs": [{"title": r[0], "count": int(r[1])} for r in top_songs_rows],
        "devices": [
            {"platform": r[0], "browser": r[1], "count": int(r[2] or 0)} for r in device_rows
        ],
        "quota_history": [
            {
                "day_key": q.day_key,
                "units_used": q.units_used,
                "search_calls": q.search_calls,
                "local_search_hits": q.local_search_hits,
                "cache_hits": q.cache_hits,
                "api_errors": q.api_errors,
            }
            for q in quota_history
        ],
    }
