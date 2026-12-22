"""WSGI / Gunicorn entry point for Meu Karaoke Online."""

from __future__ import annotations

from gevent import monkey

monkey.patch_all()

from pikaraoke.app import create_app

app, socketio = create_app(start_background_workers=True)

if __name__ == "__main__":
    cfg = app.config["APP_CONFIG"]
    socketio.run(app, host="0.0.0.0", port=cfg.port)
