#!/bin/sh
set -eu

mkdir -p /data/output /data/browser /data/logs
chown crawler:crawler /data /data/output /data/browser /data/logs

exec gosu crawler uvicorn api:app --app-dir /app --host 0.0.0.0 --port "${PORT:-8080}"
