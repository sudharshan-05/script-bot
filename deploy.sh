#!/usr/bin/env bash
# Rebuild and restart the reel-desk container on the InstaBox VM.
#
# Safe to run on every update: /data/reel-desk-data (research, scripts, logs,
# schedule state) and .env live outside the image and are never touched.
#
#   bash ~/reel-desk/deploy.sh
#
# Optional overrides:
#   REEL_DESK_HOME  repo path on the VM        (default: ~/reel-desk)
#   REEL_DESK_DATA  persistent data path       (default: /data/reel-desk-data)
set -euo pipefail

REPO="${REEL_DESK_HOME:-$HOME/reel-desk}"
DATA_PATH="${REEL_DESK_DATA:-/data/reel-desk-data}"
NAME="reel-desk"
PORT="8000"

cd "$REPO"

if [ ! -f "$REPO/.env" ]; then
  echo "error: $REPO/.env is missing; copy the cloud env block first" >&2
  exit 1
fi

mkdir -p "$DATA_PATH"

echo "==> pulling origin/main"
git pull --ff-only origin main

echo "==> building image"
docker build -t "$NAME" .

echo "==> replacing container"
docker rm -f "$NAME" >/dev/null 2>&1 || true
# HOME lives on the volume so the Agent-Reach browser profile and its X login
# survive every rebuild. Without it, /root/.agent-reach is lost on each deploy.
docker run -d --name "$NAME" --restart unless-stopped \
  -p "$PORT:8000" \
  -e HOME=/data/home \
  --env-file "$REPO/.env" \
  -v "$DATA_PATH:/data" \
  "$NAME" >/dev/null

docker image prune -f >/dev/null 2>&1 || true

echo "==> waiting for health"
for _ in $(seq 1 30); do
  if curl -fsS "http://localhost:$PORT/health" 2>/dev/null | grep -q '"status":"ok"'; then
    echo "reel-desk is healthy: http://localhost:$PORT/health"
    echo "data persists in $DATA_PATH"
    exit 0
  fi
  sleep 2
done

echo "error: health check failed after 60s; last container logs:" >&2
docker logs --tail 50 "$NAME" >&2 || true
exit 1
