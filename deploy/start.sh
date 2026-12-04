#!/bin/sh
set -eu

python -m uvicorn api.main:app --host 127.0.0.1 --port 8000 &
api_pid=$!
trap 'kill "$api_pid" 2>/dev/null || true' INT TERM EXIT

exec python -m streamlit run dashboard/app.py \
  --server.address 0.0.0.0 \
  --server.port "${PORT:-8080}" \
  --server.headless true
