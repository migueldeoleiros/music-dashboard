#!/usr/bin/env bash
# Set up or rotate the editor passphrase. Prompts twice without echo; never takes the value as an
# argument. Needs MUSIC_EDITOR_AUTH_HOST_DIR (outside the repo) and the usual compose selection
# (COMPOSE_FILE including deploy/compose.editor-auth.yaml, COMPOSE_PROJECT_NAME, COMPOSE_ENV_FILES).
#   deploy/editor-auth.sh setup    first time
#   deploy/editor-auth.sh rotate   replace passphrase + signing key, then restart the API
set -euo pipefail
mode="${1:-}"
[[ "$mode" == setup || "$mode" == rotate ]] || { echo "usage: $0 setup|rotate" >&2; exit 2; }
dir="${MUSIC_EDITOR_AUTH_HOST_DIR:?Set MUSIC_EDITOR_AUTH_HOST_DIR to a host directory outside the repository}"
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
[[ "$dir" == /* ]] || { echo "MUSIC_EDITOR_AUTH_HOST_DIR must be absolute" >&2; exit 2; }
[[ -d "$dir" ]] || install -d -m 700 "$dir"
real="$(cd "$dir" 2>/dev/null && pwd -P || true)"
# The directory may already be owned by the API uid (0500) and unreadable to us: fall back to the path.
case "${real:-$dir}/" in "$repo"/*) echo "refusing a directory inside the repository" >&2; exit 2;; esac
cd "$repo"
# Without a terminal on stdin (automation feeding disposable test values) skip the TTY.
tty=(); [[ -t 0 ]] || tty=(-T)
# Root inside the one-off container writes the files and hands them to the API uid (10001).
docker compose run --rm --no-deps "${tty[@]}" --user root -v "$dir:/editor-auth-write" api \
  python -m music_dashboard.presentation.editor_auth_tool "$mode" --dir /editor-auth-write --chown 10001:10001
# The API reads credentials once at start; a restart loads them and drops every old session.
docker compose up -d --no-deps --force-recreate api
docker compose restart web >/dev/null  # web resolves api at start; keep it pointed at the new container
