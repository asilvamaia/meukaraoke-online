"""Bounded cleanup of expired records. Run only after preview and explicit opt-in."""
import datetime

from sqlalchemy import select

from pikaraoke.models import DeviceMetric, RoomRetrospective, SearchLog, UserFeedback, utcnow


def purge_batch(db, cfg, *, apply=False, limit=500):
    now = utcnow()
    cutoff = now - datetime.timedelta(days=cfg.data_retention_days)
    counts = {}
    for model, expired in (
        (SearchLog, SearchLog.created_at < cutoff),
        (UserFeedback, UserFeedback.created_at < cutoff),
        (DeviceMetric, DeviceMetric.day_key < cutoff.date().isoformat()),
        (RoomRetrospective, RoomRetrospective.expires_at <= now),
    ):
        ids = db.scalars(select(model.id).where(expired).order_by(model.id).limit(limit)).all()
        counts[model.__tablename__] = len(ids)
        if apply and ids:
            counts[model.__tablename__] = db.query(model).filter(
                model.id.in_(ids), expired
            ).delete(synchronize_session=False)
    return counts


if __name__ == "__main__":
    import os

    from pikaraoke.config import Config
    from pikaraoke.db import init_db, session_scope

    if not os.getenv("DATABASE_URL", "").strip():
        raise SystemExit("Defina DATABASE_URL para consultar a base desejada.")
    config = Config.from_env()
    init_db(config.database_url)
    with session_scope() as session:
        print(purge_batch(session, config, apply=False))
