#!/usr/bin/env bash
# Deploy origin/main to the NAS stack (Portainer endpoint 1, stack "music-dashboard").
# Usage: deploy/deploy.sh [--dry-run] [--ref SHA] [--rollback] [--compose-base FILE] [-h]
# Full description, prerequisites and invocation: docs/deploying.md.
#
# Secrets are never read from the repo or passed as arguments. Run through agent-secrets:
#   NAS_SUDO (sudo password on the NAS), PORTAINER_USER, PORTAINER_PASSWORD (also for --dry-run:
#   the base compose is the stack file stored in Portainer, read through the SSH tunnel).
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$SCRIPT_DIR/.." && pwd)

# Optional gitignored operator config (see deploy/deploy.env.example).
if [[ -f $SCRIPT_DIR/deploy.env ]]; then
  # shellcheck source=/dev/null
  . "$SCRIPT_DIR/deploy.env"
fi

DEPLOY_HOST=${DEPLOY_HOST:-asustor}
DEPLOY_NAS_DIR=${DEPLOY_NAS_DIR:-/volume1/Docker/music-dashboard}
DEPLOY_PROJECT=${DEPLOY_PROJECT:-music-dashboard}
DEPLOY_PORTAINER_HELPER=${DEPLOY_PORTAINER_HELPER:-$HOME/asustor/operations/music-dashboard/portainer.py}
DEPLOY_PUBLIC_URL=${DEPLOY_PUBLIC_URL:-https://music.miguel.md}
DEPLOY_ORIGIN_IP=${DEPLOY_ORIGIN_IP:-192.168.1.135}
DEPLOY_SETTLE_TIMEOUT=${DEPLOY_SETTLE_TIMEOUT:-600}
DEPLOY_BUILD_TIMEOUT=${DEPLOY_BUILD_TIMEOUT:-1800}

SERVER_IMAGE=music-dashboard-server
WEB_IMAGE=music-dashboard-web
LABEL=org.opencontainers.image.revision
# Paths that end up in each image (see deploy/Dockerfile.server and deploy/Dockerfile.client).
SERVER_PATHS=(server deploy/Dockerfile.server)
WEB_PATHS=(client contracts deploy/Dockerfile.client deploy/proxy.conf)
TUNNEL_PORT=19090 # hard-coded in portainer.py

DRY=0 ROLLBACK=0 REF='' BASE=''
TMP='' TUNNEL_PID=''

log() { printf '[deploy] %s\n' "$*"; }
die() { printf '[deploy] ERROR: %s\n' "$*" >&2; exit 1; }

usage() {
  cat <<'EOF'
Usage: deploy/deploy.sh [options]
  --dry-run             print the plan (target, changed components, migration), change nothing.
                        Still opens the Portainer tunnel and reads the stored stack file (read-only).
  --ref SHA             deploy this commit instead of origin/main (allows dirty/non-main checkout)
  --rollback            restore the previous compose (tags) recorded by the last deploy
  --compose-base FILE   use FILE instead of the stack file stored in Portainer as the base
The base compose is the stack file stored in Portainer (what is live), so manual Portainer edits
are kept. Differences from the NAS compose.yaml are printed as a warning. A successful deploy
rewrites the NAS compose.yaml from the new compose.
Environment: DEPLOY_HOST DEPLOY_NAS_DIR DEPLOY_PROJECT DEPLOY_PORTAINER_HELPER
             DEPLOY_PUBLIC_URL DEPLOY_ORIGIN_IP DEPLOY_SETTLE_TIMEOUT DEPLOY_BUILD_TIMEOUT
Secrets (agent-secrets exec): NAS_SUDO, PORTAINER_USER and PORTAINER_PASSWORD (all modes).
EOF
}

# ---------------------------------------------------------------- helpers

# Single-quote a string for a POSIX shell.
sq() { local s=${1//\'/\'\\\'\'}; printf "'%s'" "$s"; }

# Run a command as root on the NAS. Password goes through stdin (never argv). stdin after the
# password line is the command's stdin (nas_in) or empty (nas).
nas_in() {
  { printf '%s\n' "$NAS_SUDO"; cat; } |
    ssh -T -o BatchMode=yes "$DEPLOY_HOST" \
      "sudo -S -p '' sh -c $(sq "set -eu; export PATH=/usr/local/bin:/usr/bin:/bin:\$PATH; $1")"
}
nas() { nas_in "$1" </dev/null; }

cleanup() {
  if [[ -n $TUNNEL_PID ]]; then kill "$TUNNEL_PID" 2>/dev/null || true; fi
  if [[ -n $TMP ]]; then rm -rf "$TMP"; fi
}

valid_tag() { [[ $1 =~ ^[A-Za-z0-9._-]+$ ]]; }

# tag_of IMAGE FILE: first tag used for IMAGE in a compose file.
tag_of() {
  sed -nE "s|^[[:space:]]*image:[[:space:]]*$1:([^[:space:]\"']+).*|\1|p" "$2" | head -n 1
}

# make_template: stdin compose -> stdout compose with the two image tags as variables.
make_template() {
  sed -E \
    -e "s|^([[:space:]]*image:[[:space:]]*$SERVER_IMAGE:)[^[:space:]\"']+|\1\${MUSIC_SERVER_TAG}|" \
    -e "s|^([[:space:]]*image:[[:space:]]*$WEB_IMAGE:)[^[:space:]\"']+|\1\${MUSIC_WEB_TAG}|"
}

# render SERVER_TAG WEB_TAG: stdin template -> stdout compose with literal tags.
render() {
  if ! valid_tag "$1" || ! valid_tag "$2"; then die "invalid tag: $1 / $2"; fi
  sed -e "s|\${MUSIC_SERVER_TAG}|$1|g" -e "s|\${MUSIC_WEB_TAG}|$2|g"
}

# changed_since OLD NEW PATH...: success (0) if any PATH differs, or OLD is unknown.
changed_since() {
  local old=$1 new=$2
  shift 2
  [[ $old =~ ^[0-9a-f]{40}$ ]] || return 0
  git -C "$REPO" cat-file -e "$old^{commit}" 2>/dev/null || return 0
  ! git -C "$REPO" diff --quiet "$old" "$new" -- "$@"
}

# migration_revisions SHA: sets ALL_REVS (one per line) and HEAD_REV (single Alembic head).
migration_revisions() {
  local sha=$1 f downs
  ALL_REVS='' downs=''
  while IFS= read -r f; do
    ALL_REVS+=$(git -C "$REPO" show "$sha:$f" | sed -nE "s/^revision = [\"']([^\"']+)[\"'].*/\1/p")$'\n'
    downs+=$(git -C "$REPO" show "$sha:$f" | sed -nE "s/^down_revision = [\"']([^\"']+)[\"'].*/\1/p")$'\n'
  done < <(git -C "$REPO" ls-tree --name-only "$sha" server/migrations/versions/ | grep '\.py$')
  ALL_REVS=$(printf '%s' "$ALL_REVS" | sed '/^$/d')
  HEAD_REV=$(printf '%s\n' "$ALL_REVS" | grep -vxF -f <(printf '%s\n' "$downs" | sed '/^$/d') || true)
  [[ -n $HEAD_REV && $(printf '%s\n' "$HEAD_REV" | wc -l) -eq 1 ]] ||
    die "could not determine a single Alembic head at $sha"
}

# ---------------------------------------------------------------- target resolution

resolve_target() {
  if [[ -n $REF ]]; then
    [[ $REF =~ ^[0-9a-fA-F]{7,40}$ ]] || die "--ref must be a commit SHA"
    git -C "$REPO" fetch --quiet origin main || log "warning: git fetch failed"
    TARGET=$(git -C "$REPO" rev-parse --verify --quiet "$REF^{commit}") || die "unknown commit: $REF"
    if ! git -C "$REPO" merge-base --is-ancestor "$TARGET" origin/main 2>/dev/null; then
      log "warning: $TARGET is not on origin/main"
    fi
  else
    local branch
    branch=$(git -C "$REPO" symbolic-ref --short -q HEAD || true)
    [[ $branch == main ]] || die "checkout is on '${branch:-detached HEAD}', not main (use --ref SHA to override)"
    [[ -z $(git -C "$REPO" status --porcelain --untracked-files=no) ]] ||
      die "working tree has tracked changes (commit/stash them or use --ref SHA)"
    git -C "$REPO" fetch --quiet origin main || die "git fetch origin main failed"
    TARGET=$(git -C "$REPO" rev-parse --verify "origin/main^{commit}")
    [[ $(git -C "$REPO" rev-parse HEAD) == "$TARGET" ]] ||
      log "note: local main is not at origin/main; deploying origin/main ($TARGET)"
  fi
  [[ $TARGET =~ ^[0-9a-f]{40}$ ]] || die "bad SHA: $TARGET"
  TARGET7=${TARGET:0:7}
}

# ---------------------------------------------------------------- NAS state

image_rev() {
  local r
  r=$(nas "docker image inspect --format '{{ index .Config.Labels \"$LABEL\" }}' $(sq "$1") 2>/dev/null || true")
  [[ $r =~ ^[0-9a-f]{40}$ ]] && printf '%s' "$r" || true
}

read_nas_state() {
  R=$(sq "$DEPLOY_NAS_DIR")
  DB_CONTAINER=$DEPLOY_PROJECT-db-1
  # LIVE_COMPOSE is the stack file stored in Portainer (fetch_stored must have run).
  NAS_COMPOSE=$TMP/compose.nas.yaml
  nas "cat $R/compose.yaml" >"$NAS_COMPOSE" || die "cannot read NAS compose.yaml"
  OLD_SERVER_TAG=$(tag_of "$SERVER_IMAGE" "$LIVE_COMPOSE")
  OLD_WEB_TAG=$(tag_of "$WEB_IMAGE" "$LIVE_COMPOSE")
  [[ -n $OLD_SERVER_TAG && -n $OLD_WEB_TAG ]] || die "the Portainer stack file has no $SERVER_IMAGE/$WEB_IMAGE image tags"
  OLD_SERVER_REV=$(image_rev "$SERVER_IMAGE:$OLD_SERVER_TAG")
  OLD_WEB_REV=$(image_rev "$WEB_IMAGE:$OLD_WEB_TAG")
  DB_REV=$(nas "docker exec $(sq "$DB_CONTAINER") psql -U postgres -d music_dashboard -Atc 'select version_num from alembic_version'") ||
    die "cannot read the Alembic version from $DB_CONTAINER"
  OLD_DEPLOY_SHA=$(nas "cat $R/source/.deploy-sha 2>/dev/null || true")
  OLD7=${OLD_DEPLOY_SHA:0:7}
  [[ $OLD7 =~ ^[0-9a-f]{7}$ ]] || OLD7=$OLD_SERVER_TAG
}

# snapshot LABEL: record all containers (ID name StartedAt) locally and on the NAS.
snapshot() {
  nas "umask 077; cd $R; docker ps -aq | xargs -r docker inspect --format '{{.Id}} {{.Name}} {{.State.StartedAt}}' | sort | tee ids-$1.txt"
}
unrelated() { grep -v " /$DEPLOY_PROJECT-" || true; }

# stack_state: one line per non-one-off stack container: name|state|status text|image|id
stack_state() {
  nas "docker ps -a --filter label=com.docker.compose.project=$DEPLOY_PROJECT --filter label=com.docker.compose.oneoff=False --format '{{.Names}}|{{.State}}|{{.Status}}|{{.Image}}|{{.ID}}' | sort"
}

# stack_settled STATE: every stack container is running and healthy with the expected image,
# and every container present before the change is still there.
stack_settled() {
  local name st hl img n=0
  while IFS='|' read -r name st hl img _; do
    [[ -n $name ]] || continue
    n=$((n + 1))
    [[ $st == running && $hl != *"health: starting"* && $hl != *unhealthy* ]] || return 1
    case $name in
      "$DEPLOY_PROJECT-web-"*) [[ $img == "$WEB_IMAGE:$NEW_WEB_TAG" ]] || return 1 ;;
      "$DEPLOY_PROJECT-db-"*) ;;
      *) [[ $img == "$SERVER_IMAGE:$NEW_SERVER_TAG" ]] || return 1 ;;
    esac
  done <<<"$1"
  [[ $n -gt 0 ]] || return 1
  while IFS='|' read -r name _; do
    [[ -n $name ]] && ! grep -q "^$name|" <<<"$1" && return 1
  done <"$TMP/stack-before.txt"
  return 0
}

# ---------------------------------------------------------------- Portainer

start_tunnel() {
  if curl -s -o /dev/null -m 3 "http://127.0.0.1:$TUNNEL_PORT/api/status"; then
    die "127.0.0.1:$TUNNEL_PORT already answers; stop the existing tunnel first"
  fi
  ssh -NT -o ExitOnForwardFailure=yes -o BatchMode=yes \
    -L "127.0.0.1:$TUNNEL_PORT:127.0.0.1:9000" "$DEPLOY_HOST" &
  TUNNEL_PID=$!
  for _ in $(seq 1 20); do
    curl -s -o /dev/null -m 3 "http://127.0.0.1:$TUNNEL_PORT/api/status" && return 0
    kill -0 "$TUNNEL_PID" 2>/dev/null || die "Portainer SSH tunnel exited"
    sleep 1
  done
  die "Portainer tunnel did not come up"
}

# portainer MODE COMPOSE_FILE: run the asustor helper (it reads compose.yaml beside itself).
portainer() {
  local d
  d=$(mktemp -d "$TMP/portainer.XXXXXX")
  cp "$DEPLOY_PORTAINER_HELPER" "$d/portainer.py"
  cp "$2" "$d/compose.yaml"
  env -u NAS_SUDO python3 "$d/portainer.py" "$1"
}

# fetch_stored FILE: read-only. Writes the stack file stored in Portainer to FILE and sets
# STACK_ID and STACK_STATUS. portainer.py cannot do this (it only compares against a compose.yaml
# beside it and prints a hash), so this is a small inline client: auth, list stacks, GET
# /stacks/<id>/file. Credentials come from the environment only and are never printed.
fetch_stored() {
  local out
  out=$(env -u NAS_SUDO python3 - "$1" "$DEPLOY_PROJECT" "$TUNNEL_PORT" <<'PYEOF'
import json, os, sys
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler

dest, name, port = sys.argv[1], sys.argv[2], sys.argv[3]
base = f'http://127.0.0.1:{port}/api'


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


http = build_opener(ProxyHandler({}), NoRedirect())


def call(path, data=None, token=None):
    headers = {'Content-Type': 'application/json'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    body = json.dumps(data).encode() if data is not None else None
    try:
        with http.open(Request(base + path, body, headers), timeout=60) as r:
            return json.load(r)
    except HTTPError as e:
        raise SystemExit(f'{path}: HTTP {e.code}') from None
    except Exception as e:
        raise SystemExit(f'{path}: {type(e).__name__}') from None


token = call('/auth', {'Username': os.environ['PORTAINER_USER'],
                       'Password': os.environ['PORTAINER_PASSWORD']})['jwt']
matches = [s for s in call('/stacks', token=token) if s['Name'] == name and s['EndpointId'] == 1]
if len(matches) != 1:
    raise SystemExit('expected exactly one endpoint 1 stack named ' + name)
s = matches[0]
content = call(f"/stacks/{s['Id']}/file", token=token)['StackFileContent']
with open(dest, 'w') as f:
    f.write(content)
print(s['Id'], s['Status'])
PYEOF
  ) || die "cannot read the stored stack file from Portainer"
  read -r STACK_ID STACK_STATUS <<<"$out"
  [[ $STACK_ID =~ ^[0-9]+$ && $STACK_STATUS =~ ^[0-9]+$ ]] || die "unexpected stack info from Portainer"
}

# stack_report: status of the stored stack and drift against the NAS compose.yaml (warnings only).
stack_report() {
  log "portainer: stack $STACK_ID status $STACK_STATUS (stored file is the base compose)"
  if [[ $STACK_STATUS != 1 ]]; then
    log "warning: stack status is $STACK_STATUS, not 1 (e.g. 4 = half-applied manual update); the PUT is expected to reset it"
  fi
  make_template <"$LIVE_COMPOSE" >"$TMP/stored.tpl.yaml"
  make_template <"$NAS_COMPOSE" >"$TMP/nas.tpl.yaml"
  if ! diff -q "$TMP/nas.tpl.yaml" "$TMP/stored.tpl.yaml" >/dev/null; then
    log "warning: stored Portainer stack differs from NAS compose.yaml (image tags ignored)."
    log "         The stored file is used; a successful deploy rewrites the NAS compose.yaml. NAS -> stored:"
    diff -u "$TMP/nas.tpl.yaml" "$TMP/stored.tpl.yaml" | sed 1,2d || true
  fi
}

# portainer_field OUTPUT KEY
portainer_field() { sed -nE "s/.*[[:space:]]$2=([^[:space:]]+).*/\1/p" <<<"$1" | head -n 1; }

# ---------------------------------------------------------------- HTTP checks

# probe URL [curl args...]: sets PROBE_CODE and PROBE_STATE ("ok live" is healthy).
probe() {
  local url=$1
  shift
  PROBE_CODE=$(curl -sS -m 20 -o "$TMP/health.json" -w '%{http_code}' "$@" "$url" 2>/dev/null) || PROBE_CODE=000
  PROBE_STATE=invalid
  if [[ $PROBE_CODE == 200 ]]; then
    PROBE_STATE=$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d.get("status"), d.get("mode"))' \
      "$TMP/health.json" 2>/dev/null || echo invalid)
  fi
}

wait_settled() {
  local deadline=$((SECONDS + DEPLOY_SETTLE_TIMEOUT)) ok=0 state
  while ((SECONDS < deadline)); do
    state=$(stack_state)
    if stack_settled "$state"; then
      ok=$((ok + 1))
      ((ok >= 2)) && return 0
    else
      ok=0
    fi
    sleep 10
  done
  return 1
}

wait_portainer() { # COMPOSE_FILE: status 1 and stored content identical
  local deadline=$((SECONDS + DEPLOY_SETTLE_TIMEOUT)) out status
  while ((SECONDS < deadline)); do
    out=$(portainer read "$1" 2>&1 || true)
    status=$(portainer_field "$out" status)
    if [[ $status == 1 && $out == *compose_matches=True* ]]; then
      log "portainer: status=1, stored compose matches"
      return 0
    fi
    log "portainer: status=${status:-?}; waiting"
    sleep 10
  done
  return 1
}

# ---------------------------------------------------------------- apply and verify

wait_cron_window() {
  local m
  for _ in $(seq 1 60); do
    m=$(nas "date -u +%M")
    m=$((10#$m))
    if ((m >= 25 && m < 30)); then
      log "NAS minute $m: cron refresh window (:26); waiting"
      sleep 30
      continue
    fi
    if nas "cd $R; exec 9>refresh.lock; flock -n 9"; then return 0; fi
    log "refresh.lock is held; waiting"
    sleep 10
  done
  die "refresh window/lock did not clear"
}

# apply_stack COMPOSE_FILE SAVE_NAME: save the stored stack file as SAVE_NAME, PUT, replace NAS compose.yaml, wait for the stack to settle.
apply_stack() {
  local compose=$1 save=$2 out
  wait_cron_window
  # Save what was live (the Portainer stored file), not the possibly stale NAS compose.yaml.
  nas_in "cd $R; umask 077; tmp=\$(mktemp .prev.XXXXXX); trap 'rm -f \"\$tmp\"' EXIT; cat > \"\$tmp\"; mv -f \"\$tmp\" $(sq "$save"); trap - EXIT; printf '%s\n' $(sq "$save") > .deploy-prev" <"$LIVE_COMPOSE"
  log "previous stored stack file kept as $save"
  log "PUT stack (no docker restart until the stack settles)"
  out=$(portainer update "$compose" 2>&1) || {
    printf '%s\n' "$out" >&2
    die "Portainer PUT failed. Do NOT retry blindly: read back with 'portainer.py read' and check docker ps."
  }
  printf '%s\n' "$out"
  nas_in "cd $R; umask 077; tmp=\$(mktemp .upload.XXXXXX); trap 'rm -f \"\$tmp\"' EXIT; cat > \"\$tmp\"; mv -f \"\$tmp\" compose.yaml; trap - EXIT" <"$compose"
  [[ $(nas "sha256sum < $R/compose.yaml" | cut -d' ' -f1) == "$(sha256sum <"$compose" | cut -d' ' -f1)" ]] ||
    die "NAS compose.yaml does not match the compose sent to Portainer"
  log "NAS compose.yaml replaced"
  wait_portainer "$compose" || die "Portainer did not reach status 1 within ${DEPLOY_SETTLE_TIMEOUT}s"
  wait_settled || die "stack did not settle within ${DEPLOY_SETTLE_TIMEOUT}s (inspect docker ps; do not restart anything yet)"
  log "stack settled"
}

verify() {
  local restarted=0 failed=0 host
  host=${DEPLOY_PUBLIC_URL#*://}
  host=${host%%/*}
  for _ in $(seq 1 30); do
    probe "$DEPLOY_PUBLIC_URL/api/health" --resolve "$host:443:$DEPLOY_ORIGIN_IP"
    log "origin /api/health: HTTP $PROBE_CODE $PROBE_STATE"
    if [[ $PROBE_CODE == 200 && $PROBE_STATE == "ok live" ]]; then break; fi
    if [[ $PROBE_CODE == 502 && $restarted == 0 ]]; then
      log "502 after settle: one restart of $DEPLOY_PROJECT-web-1 (stale API address in nginx)"
      nas "docker restart $(sq "$DEPLOY_PROJECT-web-1")" >/dev/null
      restarted=1
      wait_settled || log "warning: stack not settled after web restart"
      continue
    fi
    sleep 10
  done
  if [[ $PROBE_CODE != 200 || $PROBE_STATE != "ok live" ]]; then failed=1; fi
  for _ in 1 2 3 4 5 6; do
    probe "$DEPLOY_PUBLIC_URL/api/health"
    log "public /api/health: HTTP $PROBE_CODE $PROBE_STATE"
    [[ $PROBE_CODE == 200 && $PROBE_STATE == "ok live" ]] && break
    sleep 10
  done
  if [[ $PROBE_CODE != 200 || $PROBE_STATE != "ok live" ]]; then failed=1; fi

  local state
  state=$(stack_state)
  if stack_settled "$state"; then log "containers: all running/healthy with expected images"; else
    log "containers NOT all healthy:"
    cut -d'|' -f1-4 <<<"$state"
    failed=1
  fi
  snapshot "after-$TARGET7" | unrelated >"$TMP/ids-after.txt"
  if diff -u "$TMP/ids-before.txt" "$TMP/ids-after.txt" >/dev/null; then
    log "unrelated containers: $(wc -l <"$TMP/ids-after.txt") with identical ID+StartedAt"
  else
    log "unrelated containers CHANGED:"
    diff -u "$TMP/ids-before.txt" "$TMP/ids-after.txt" || true
    failed=1
  fi
  local old_db new_db
  old_db=$(grep "^$DEPLOY_PROJECT-db-" "$TMP/stack-before.txt" | cut -d'|' -f5 || true)
  new_db=$(grep "^$DEPLOY_PROJECT-db-" <<<"$state" | cut -d'|' -f5 || true)
  if [[ $old_db == "$new_db" ]]; then log "db: not recreated"; else log "db: RECREATED"; fi
  return "$failed"
}

# ---------------------------------------------------------------- build / migrate

stage_source() {
  log "uploading git archive of $TARGET7"
  git -C "$REPO" archive --format=tar "$TARGET" >"$TMP/src.tar"
  local want got
  want=$(sha256sum <"$TMP/src.tar" | cut -d' ' -f1)
  got=$(nas_in "umask 077; cd $R; cat > .deploy-src.tar; sha256sum < .deploy-src.tar" <"$TMP/src.tar" | cut -d' ' -f1)
  [[ $got == "$want" ]] || die "uploaded archive checksum mismatch"
  nas "umask 022; cd $R; rm -rf source.new; mkdir source.new; tar -xf .deploy-src.tar -C source.new; rm -f .deploy-src.tar; chmod -R go+rX source.new; printf '%s\n' $TARGET > source.new/.deploy-sha"
}

# build_image IMAGE DOCKERFILE TAG: build from source.new unless a correct image already exists.
build_image() {
  local image=$1 dockerfile=$2 tag=$3 have
  have=$(image_rev "$image:$tag")
  if [[ $have == "$TARGET" ]]; then
    log "$image:$tag already built for $TARGET7"
    return 0
  fi
  if nas "docker image inspect $(sq "$image:$tag") >/dev/null 2>&1"; then
    die "$image:$tag exists with a different revision label; refusing to overwrite"
  fi
  log "building $image:$tag on the NAS"
  nas "cd $R/source.new; timeout $DEPLOY_BUILD_TIMEOUT docker build -f $dockerfile -t $(sq "$image:$tag") --label $LABEL=$TARGET ." ||
    die "build of $image:$tag failed"
  [[ $(image_rev "$image:$tag") == "$TARGET" ]] || die "$image:$tag is missing the revision label"
}

# backup_and_migrate COMPOSE_FILE: under refresh.lock, backup then alembic upgrade head.
backup_and_migrate() {
  local ts script
  ts=$(date -u +%Y%m%dT%H%M%SZ)
  log "backup + migration $DB_REV -> $HEAD_REV under refresh.lock (private/backup-pre-$TARGET7-$ts)"
  script="DIR=$R PROJECT=$(sq "$DEPLOY_PROJECT") B=private/backup-pre-$TARGET7-$ts"$'\n'
  script+=$(
    cat <<'EOF'
cd "$DIR"; umask 077
exec 9>refresh.lock
flock -n 9 || { echo "refresh.lock is busy" >&2; exit 75; }
DB=$PROJECT-db-1
mkdir -m 700 "$B"
tmp=compose.migrate.$$.yaml
trap 'rm -f "$tmp"' EXIT
cat > "$tmp"
docker exec "$DB" pg_dump -U postgres -Fc -d music_dashboard > "$B/music_dashboard.dump"
docker exec "$DB" pg_dumpall -U postgres --globals-only > "$B/globals.sql"
echo "dump TOC entries: $(docker exec -i "$DB" pg_restore -l < "$B/music_dashboard.dump" | wc -l)"
crontab -l > "$B/root-crontab.txt"
cp -p compose.yaml "$B/compose.yaml"
cp -p refresh.sh cron-entry "$B/"
cp -p .env "$B/env.bak"
docker ps -aq | xargs -r docker inspect --format '{{.Id}} {{.Name}} {{.State.StartedAt}}' | sort > "$B/ids-before.txt"
docker exec "$DB" psql -U postgres -d music_dashboard -Atc 'select version_num from alembic_version' > "$B/alembic-version.txt"
(cd "$B" && find . -type f ! -name SHA256SUMS -exec sha256sum {} + > SHA256SUMS)
echo "backup written: $B"
docker compose --project-name "$PROJECT" --project-directory "$DIR" --env-file /dev/null -f "$tmp" \
  run --no-deps --rm -T worker /usr/bin/timeout -k 15s 900s alembic upgrade head
docker exec "$DB" psql -U postgres -d music_dashboard -Atc 'select version_num from alembic_version'
EOF
  )
  nas_in "$script" <"$1" || die "backup/migration failed (nothing was changed in the stack; check $DEPLOY_NAS_DIR/private)"
}

# ---------------------------------------------------------------- main

main() {
  while (($#)); do
    case $1 in
      --dry-run) DRY=1 ;;
      --ref) REF=${2:?--ref needs a SHA}; shift ;;
      --rollback) ROLLBACK=1 ;;
      --compose-base) BASE=${2:?--compose-base needs a file}; shift ;;
      -h | --help) usage; exit 0 ;;
      *) usage >&2; die "unknown argument: $1" ;;
    esac
    shift
  done
  [[ -n ${NAS_SUDO:-} ]] || die "NAS_SUDO is not set. Run via: agent-secrets exec --env NAS_SUDO=asustor-sudo -- $0 ..."
  [[ -n ${PORTAINER_USER:-} && -n ${PORTAINER_PASSWORD:-} ]] ||
    die "PORTAINER_USER/PORTAINER_PASSWORD not set (needed in every mode, see docs/deploying.md)"
  if ((!DRY)); then
    [[ -f $DEPLOY_PORTAINER_HELPER ]] || die "Portainer helper not found: $DEPLOY_PORTAINER_HELPER"
  fi
  [[ -z $BASE || -f $BASE ]] || die "--compose-base file not found: $BASE"
  TMP=$(mktemp -d)
  trap cleanup EXIT

  start_tunnel
  LIVE_COMPOSE=$TMP/compose.stored.yaml
  fetch_stored "$LIVE_COMPOSE"
  read_nas_state
  stack_report
  stack_state >"$TMP/stack-before.txt"
  NEW_SERVER_TAG=$OLD_SERVER_TAG NEW_WEB_TAG=$OLD_WEB_TAG

  if ((ROLLBACK)); then
    rollback_plan
  else
    deploy_plan
  fi
  if ((DRY)); then
    log "dry run: nothing changed"
    return 0
  fi

  snapshot "before-$TARGET7" | unrelated >"$TMP/ids-before.txt"
  log "unrelated containers recorded: $(wc -l <"$TMP/ids-before.txt")"
  if ((ROLLBACK)); then
    apply_stack "$TMP/compose.new.yaml" "compose.rolledback-$(date -u +%Y%m%dT%H%M%SZ).yaml"
  else
    local staged=0
    if [[ $SERVER_CHANGED == 1 || $WEB_CHANGED == 1 ]]; then stage_source; staged=1; fi
    if [[ $SERVER_CHANGED == 1 ]]; then build_image "$SERVER_IMAGE" deploy/Dockerfile.server "$NEW_SERVER_TAG"; fi
    if [[ $WEB_CHANGED == 1 ]]; then build_image "$WEB_IMAGE" deploy/Dockerfile.client "$NEW_WEB_TAG"; fi
    if [[ $MIGRATE == 1 ]]; then backup_and_migrate "$TMP/compose.new.yaml"; fi
    local ts old save
    ts=$(date -u +%Y%m%dT%H%M%SZ)
    if [[ $staged == 1 ]]; then
      old=source.$OLD7
      if nas "test -e $R/$old"; then old=$old.$ts; fi
      nas "cd $R; if test -d source; then mv source $(sq "$old"); fi; mv source.new source"
      log "previous source tree kept as $old"
    fi
    save=compose.$OLD7.yaml
    if nas "test -e $R/$save"; then save=compose.$OLD7.$ts.yaml; fi
    apply_stack "$TMP/compose.new.yaml" "$save"
  fi

  if verify; then
    log "DONE: server $NEW_SERVER_TAG, web $NEW_WEB_TAG (target $TARGET7)"
    log "reminder: the asustor notes copy of compose.yaml still pins the old tags; update the notes if you keep it"
  else
    die "verification FAILED. Roll back with: $0 --rollback (after checking docker ps)"
  fi
}

deploy_plan() {
  resolve_target
  SERVER_CHANGED=0 WEB_CHANGED=0 MIGRATE=0
  changed_since "$OLD_SERVER_REV" "$TARGET" "${SERVER_PATHS[@]}" && SERVER_CHANGED=1
  changed_since "$OLD_WEB_REV" "$TARGET" "${WEB_PATHS[@]}" && WEB_CHANGED=1
  if [[ $SERVER_CHANGED == 1 ]]; then NEW_SERVER_TAG=$TARGET7; fi
  if [[ $WEB_CHANGED == 1 ]]; then NEW_WEB_TAG=$TARGET7; fi
  migration_revisions "$TARGET"
  grep -qxF "$DB_REV" <<<"$ALL_REVS" || die "DB is at Alembic $DB_REV, unknown to $TARGET7 (downgrades are not supported)"
  if [[ $DB_REV != "$HEAD_REV" ]]; then MIGRATE=1; fi
  if [[ $MIGRATE == 1 && $SERVER_CHANGED == 0 ]]; then die "migration pending but server unchanged; inconsistent state"; fi

  local base=${BASE:-$LIVE_COMPOSE} # default: the stack file stored in Portainer
  make_template <"$base" >"$TMP/compose.template.yaml"
  render "$NEW_SERVER_TAG" "$NEW_WEB_TAG" <"$TMP/compose.template.yaml" >"$TMP/compose.new.yaml"
  grep -q "$SERVER_IMAGE:$NEW_SERVER_TAG" "$TMP/compose.new.yaml" || die "render lost the server image line"
  grep -q "$WEB_IMAGE:$NEW_WEB_TAG" "$TMP/compose.new.yaml" || die "render lost the web image line"
  # shellcheck disable=SC2016
  if grep -q '\${MUSIC_\(SERVER\|WEB\)_TAG}' "$TMP/compose.new.yaml"; then die "unrendered tag variable left in compose"; fi

  log "target:    $TARGET ($TARGET7)"
  log "running:   server $OLD_SERVER_TAG (rev ${OLD_SERVER_REV:-unknown}), web $OLD_WEB_TAG (rev ${OLD_WEB_REV:-unknown})"
  if [[ -n $OLD_SERVER_REV ]] && ! git -C "$REPO" merge-base --is-ancestor "$OLD_SERVER_REV" "$TARGET" 2>/dev/null; then
    log "warning: running server revision is not an ancestor of the target"
  fi
  log "server:    $([[ $SERVER_CHANGED == 1 ]] && echo "REBUILD -> $NEW_SERVER_TAG (api, worker, worker-daemon recreated)" || echo "unchanged ($OLD_SERVER_TAG)")"
  log "web:       $([[ $WEB_CHANGED == 1 ]] && echo "REBUILD -> $NEW_WEB_TAG (web recreated)" || echo "unchanged ($OLD_WEB_TAG)")"
  log "migration: $([[ $MIGRATE == 1 ]] && echo "PENDING $DB_REV -> $HEAD_REV (backup + alembic before the PUT)" || echo "none (DB at $DB_REV = head)")"
  log "db:        $([[ -n $BASE ]] && echo "see compose diff" || echo "config unchanged (recreated only if its compose config changes)")"
  log "compose sha256: $(sha256sum <"$TMP/compose.new.yaml" | cut -d' ' -f1)"
  log "compose diff vs Portainer stored stack file:"
  diff -u "$LIVE_COMPOSE" "$TMP/compose.new.yaml" | sed 1,2d || true
  if [[ $SERVER_CHANGED == 0 && $WEB_CHANGED == 0 && -z $BASE ]]; then
    log "nothing to deploy: both images already match $TARGET7"
    DRY=1
  fi
}

rollback_plan() {
  TARGET7=rollback
  local prev
  prev=$(nas "cat $R/.deploy-prev 2>/dev/null || true")
  [[ $prev =~ ^compose\.[A-Za-z0-9._-]+\.yaml$ ]] || die "no previous compose recorded (.deploy-prev missing or invalid)"
  nas "cat $R/$(sq "$prev")" >"$TMP/compose.new.yaml" || die "cannot read $prev"
  NEW_SERVER_TAG=$(tag_of "$SERVER_IMAGE" "$TMP/compose.new.yaml")
  NEW_WEB_TAG=$(tag_of "$WEB_IMAGE" "$TMP/compose.new.yaml")
  local t
  for t in "$SERVER_IMAGE:$NEW_SERVER_TAG" "$WEB_IMAGE:$NEW_WEB_TAG"; do
    nas "docker image inspect $(sq "$t") >/dev/null 2>&1" || die "image $t is not on the NAS"
  done
  log "rollback to $prev: server $NEW_SERVER_TAG, web $NEW_WEB_TAG (running: $OLD_SERVER_TAG / $OLD_WEB_TAG)"
  log "schema is not downgraded; source/ tree is not restored"
  diff -u "$LIVE_COMPOSE" "$TMP/compose.new.yaml" | sed 1,2d || true
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then main "$@"; fi
