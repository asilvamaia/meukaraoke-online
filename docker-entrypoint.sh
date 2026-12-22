#!/bin/sh
set -e

echo "[meukaraoke-online] Running database migrations..."
alembic upgrade head || echo "[meukaraoke-online] Alembic upgrade skipped/fallback to create_all"

echo "[meukaraoke-online] Starting Gunicorn GeventWebSocket server on 0.0.0.0:${PORT:-8080}..."
exec gunicorn \
  -k geventwebsocket.gunicorn.workers.GeventWebSocketWorker \
  -w 1 \
  --bind "0.0.0.0:${PORT:-8080}" \
  --timeout 120 \
  --keep-alive 5 \
  --access-logfile - \
  --error-logfile - \
  pikaraoke.wsgi:app
