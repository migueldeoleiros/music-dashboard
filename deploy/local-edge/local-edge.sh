#!/usr/bin/env bash
# Run THIS checkout's build on the existing local stack with a loopback-only HTTPS edge.
# Keeps the stack's .env, project and volumes. Never reseeds, never removes volumes, and does not
# start the worker (real upstream refresh stays off until you start it deliberately).
#   local-edge.sh up | passphrase [setup|rotate] | down | status | guard | unguard
#   guard   = rollback guard (no plain HTTP port, edge refuses refresh POST); run BEFORE restoring an old API
# Config (env): STACK_ENV_FILE (the stack's own .env), COMPOSE_PROJECT_NAME (default md-live),
#   EDGE_PORT (18443), EDGE_CERT_DIR (dir with server.pem/server.key; see deploy/preview/preview.sh init),
#   LOCAL_EDGE_STATE (credentials dir parent).
set -euo pipefail
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
state="${LOCAL_EDGE_STATE:-$HOME/.local/share/music-dashboard-local-edge}"
port="${EDGE_PORT:-18443}"
stack_env="${STACK_ENV_FILE:?Set STACK_ENV_FILE to the existing stack env file}"
export COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-md-live}"
export COMPOSE_FILE="$repo/compose.yaml:$repo/deploy/compose.editor-auth.yaml:$repo/deploy/local-edge/compose.local-edge.yaml"
export MUSIC_EDITOR_AUTH_HOST_DIR="$state/editor-auth"
umask 077
install -d -m 700 "$state"
extra="$state/local-edge.env"
if [[ ! -f "$extra" ]]; then
  {
    echo "EDGE_PORT=$port"; echo "MUSIC_EDITOR_ORIGIN=https://localhost:$port"
    echo "MUSIC_TRUSTED_PROXY_CIDR=10.213.77.10/32"
    echo "EDGE_CERT_DIR=${EDGE_CERT_DIR:?Set EDGE_CERT_DIR}"; echo "MUSIC_EDITOR_AUTH_HOST_DIR=$state/editor-auth"
  } >"$extra"
fi
export COMPOSE_ENV_FILES="$stack_env,$extra"  # later file wins
cd "$repo"
case "${1:-}" in
up)
  [[ -d "$state/editor-auth" ]] || install -d -m 700 "$state/editor-auth"
  docker compose build api web
  docker compose up -d --wait db api web edge
  docker compose restart web edge >/dev/null  # re-resolve upstream addresses
  echo "https://localhost:$port" ;;
passphrase) deploy/editor-auth.sh "${2:-setup}" ;;
guard)
  COMPOSE_FILE="$COMPOSE_FILE:$repo/deploy/local-edge/compose.rollback.yaml" \
    docker compose up -d --no-deps --force-recreate web edge
  echo "guard on: plain HTTP port closed, POST /api/refresh refused at the edge" ;;
unguard) docker compose up -d --no-deps --force-recreate web edge ;;
down) docker compose stop edge web api ;;  # keeps containers' data; db and volumes untouched
status) docker compose ps ;;
*) echo "usage: $0 up|passphrase [setup|rotate]|down|status|guard|unguard" >&2; exit 2 ;;
esac
