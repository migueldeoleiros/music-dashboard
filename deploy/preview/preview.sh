#!/usr/bin/env bash
# Disposable local HTTPS preview (synthetic data only). State lives outside the repo.
#   preview.sh init        create cert + private env (random disposable DB passwords)
#   preview.sh up          build, migrate, seed synthetic data, start
#   preview.sh passphrase  set the editor passphrase (prompts without echo)
#   preview.sh down        stop (keeps data);  preview.sh destroy  stop and delete preview volumes
set -euo pipefail
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
state="${PREVIEW_STATE_DIR:-$HOME/.local/share/music-dashboard-editor-preview}"
port="${EDGE_PORT:-18443}"
export COMPOSE_PROJECT_NAME=md-editor-preview
export COMPOSE_ENV_FILES="$state/preview.env"
export COMPOSE_FILE="$repo/compose.yaml:$repo/deploy/compose.editor-auth.yaml:$repo/deploy/preview/compose.preview.yaml"
export MUSIC_EDITOR_AUTH_HOST_DIR="$state/editor-auth"
cd "$repo"
case "${1:-}" in
init)
  umask 077
  install -d -m 700 "$state" "$state/certs"
  if [[ ! -f "$state/certs/server.pem" ]]; then
    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 30 \
      -keyout "$state/certs/ca.key" -out "$state/certs/ca.pem" -subj "/CN=music-dashboard preview CA" \
      -addext "basicConstraints=critical,CA:TRUE" -addext "keyUsage=critical,keyCertSign" 2>/dev/null
    openssl req -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -keyout "$state/certs/server.key" \
      -out "$state/certs/server.csr" -subj "/CN=localhost" 2>/dev/null
    printf 'subjectAltName=DNS:localhost,IP:127.0.0.1,IP:::1\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n' >"$state/certs/ext"
    openssl x509 -req -in "$state/certs/server.csr" -CA "$state/certs/ca.pem" -CAkey "$state/certs/ca.key" \
      -CAcreateserial -days 30 -extfile "$state/certs/ext" -out "$state/certs/server.pem" 2>/dev/null
  fi
  if [[ ! -f "$state/preview.env" ]]; then
    r() { openssl rand -hex 24; }
    {
      echo "MUSIC_ADMIN_PASSWORD=$(r)"; echo "MUSIC_WRITER_PASSWORD=$(r)"; echo "MUSIC_API_PASSWORD=$(r)"
      echo "MUSIC_FIXTURE_MODE=false"; echo "MUSIC_WORKER_FIXTURE_MODE=true"
      echo "MUSIC_PAGE_TITLE=Music Dashboard (editor-unlock preview)"
      echo "EDGE_PORT=$port"; echo "MUSIC_EDITOR_ORIGIN=https://localhost:$port"
      echo "MUSIC_TRUSTED_PROXY_CIDR=10.213.77.10/32"; echo "PREVIEW_CERT_DIR=$state/certs"
      echo "MUSIC_EDITOR_AUTH_HOST_DIR=$state/editor-auth"; echo "WEB_PORT=18199"
    } >"$state/preview.env"
  fi
  echo "State in $state. Trust CA (browser/OS import only): $state/certs/ca.pem" ;;
up)
  [[ -d "$state/editor-auth" ]] || install -d -m 700 "$state/editor-auth"
  docker compose build
  docker compose up -d db --wait
  docker compose stop worker
  docker compose run --rm worker alembic upgrade head
  docker compose run --rm worker python scripts/seed_integration.py --confirm-synthetic
  docker compose run --rm worker python scripts/seed_integration.py --verify
  docker compose up -d --wait
  docker compose restart web >/dev/null  # re-resolve a recreated api
  echo "https://localhost:$port" ;;
passphrase)
  deploy/editor-auth.sh "${2:-setup}" ;;
down) docker compose down ;;
destroy) docker compose down -v ;;
*) echo "usage: $0 init|up|passphrase [setup|rotate]|down|destroy" >&2; exit 2 ;;
esac
