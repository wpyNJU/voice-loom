#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

PORT="${LOOM_DESKTOP_PORT:-8783}"
URL="http://127.0.0.1:${PORT}/"

echo "Starting Loom Desktop at ${URL} ..."
exec "${DIR}/venv/bin/python" "${DIR}/desktop_server.py"
