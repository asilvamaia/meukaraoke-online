"""Production entry point for Shardcloud and standalone Python execution."""

from __future__ import annotations

import logging
import os

from gevent import monkey

monkey.patch_all()

from pikaraoke.app import create_app


def _run_migrations() -> None:
    try:
        from alembic import command
        from alembic.config import Config as AlembicConfig

        alembic_cfg = AlembicConfig("alembic.ini")
        command.upgrade(alembic_cfg, "head")
        logging.info("Alembic migrations up to date.")
    except Exception as exc:
        logging.warning("Alembic migration skipped (using create_all): %s", exc)


if __name__ == "__main__":
    _run_migrations()
    app, socketio = create_app(start_background_workers=True)
    port = int(os.environ.get("PORT", "80"))
    logging.info("Starting Meu Karaoke Online on 0.0.0.0:%s", port)
    socketio.run(app, host="0.0.0.0", port=port, debug=False, use_reloader=False)
