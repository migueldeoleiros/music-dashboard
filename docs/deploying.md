# Deploying to the NAS (music.miguel.md)

`deploy/deploy.sh` deploys the latest `origin/main` to Portainer stack `music-dashboard`
(endpoint 1, stack 48) with one command. It replaces hand-pinning commit hashes in the stack.

## Run it

Credentials come from the keyring through `agent-secrets`; nothing goes in args, files or output.

```sh
# Plan only: target SHA, which components change, migration pending or not. Changes nothing.
agent-secrets exec --env NAS_SUDO=asustor-sudo -- deploy/deploy.sh --dry-run

# Real deploy of origin/main (checkout must be clean and on main)
agent-secrets exec \
  --env NAS_SUDO=asustor-sudo \
  --env-line PORTAINER_USER=asustor-portainer-username \
  --env PORTAINER_PASSWORD=asustor-portainer-password \
  -- deploy/deploy.sh

# Deploy a specific commit (allowed from any branch or a dirty tree)
... -- deploy/deploy.sh --ref <sha>

# Restore the previous compose (image tags) recorded by the last deploy
... -- deploy/deploy.sh --rollback
```

Other flags: `--compose-base FILE` (use a local compose instead of the NAS one, for compose edits;
image lines may hold literal tags or `${MUSIC_SERVER_TAG}` / `${MUSIC_WEB_TAG}`) and
`--allow-stack-drift` (continue when the Portainer stack differs from the NAS `compose.yaml`).

## What it does

1. `git fetch origin main`, resolve one SHA. Short tag is its first 7 characters. Without `--ref` it
   refuses a dirty tracked tree or a checkout that is not on `main`.
2. Reads the NAS `compose.yaml` (the source of truth for everything except the two image tags) and
   the `org.opencontainers.image.revision` label of the running server and web images.
3. Server and web are independent. Server image paths: `server/`, `deploy/Dockerfile.server`. Web
   image paths: `client/`, `contracts/`, `deploy/Dockerfile.client`, `deploy/proxy.conf`. A
   component is rebuilt and retagged only if those paths differ between its running revision and
   the target (an unknown revision counts as changed). The other keeps its tag.
4. The compose is rendered with `MUSIC_SERVER_TAG` / `MUSIC_WEB_TAG` replaced by literal tags,
   because Portainer does not read the NAS `.env`. The stored stack and the NAS file are identical.
5. Uploads `git archive <sha>` (checksum-verified) to `source.new`, builds the changed images on
   the NAS with the revision label, then swaps it in; the old tree is kept as `source.<oldsha>`.
6. Migration is pending when the DB's Alembic version is not the head at the target. Then, under
   `refresh.lock`: pre-change backup in `private/backup-pre-<sha7>-<ts>` (custom dump, globals,
   crontab, compose, refresh.sh, cron-entry, env copy, ids, SHA256SUMS), then
   `compose run --no-deps worker alembic upgrade head` on a temp compose with the new tags.
7. Waits out the cron window (NAS minutes :25-:29) and a held `refresh.lock`, keeps the previous
   compose as `compose.<oldsha>.yaml` (pointer in `.deploy-prev`), PUTs stack 48 through the asustor
   helper, replaces the NAS `compose.yaml`, then waits for Portainer status 1 and for `docker ps`
   to settle (all running, healthy, expected images). No `docker restart` happens before that.
8. If `/api/health` on the origin returns 502 after settle, it does exactly one
   `docker restart music-dashboard-web-1` (stale API address in nginx).
9. Verifies `/api/health` is 200 `ok`/`live` on the origin (`--resolve`) and publicly, containers
   are healthy, and every container outside the stack has identical ID + StartedAt. It also reports
   whether db was recreated. On failure it stops and prints the rollback hint; it never rolls back
   by itself.

`--rollback` re-PUTs the compose named in `.deploy-prev` (images must still be on the NAS) and
saves the current one as `compose.rolledback-<ts>.yaml`. It does not downgrade the schema or
restore `source/`.

## Prerequisites

- `ssh asustor` works non-interactively; the NAS user can `sudo` (password in keyring entry
  `asustor-sudo`). Docker and `/volume1/Docker/music-dashboard` are root-only.
- The Portainer helper `portainer.py` is **not vendored**. It lives in the operator notes repo
  (`~/asustor/operations/music-dashboard/portainer.py`, override with `DEPLOY_PORTAINER_HELPER`).
  The script copies it to a temp dir next to the rendered compose and runs it unchanged.
- Local port `127.0.0.1:19090` must be free (the helper hard-codes it; the script opens and
  closes the SSH tunnel to Portainer port 9000).
- Local tools: `git`, `ssh`, `curl`, `python3`, `sha256sum`.
- First deploy of a new compose layout: edit the NAS compose or pass `--compose-base`.
- Run it from a quiet period. It does not stop `worker-daemon` during migrations. The PUT
  restarts it. `refresh.lock` does not cover the daemon.

## Configuration

Environment variables, or a gitignored `deploy/deploy.env` (see `deploy/deploy.env.example`):
`DEPLOY_HOST` (`asustor`), `DEPLOY_NAS_DIR` (`/volume1/Docker/music-dashboard`), `DEPLOY_PROJECT`
(`music-dashboard`), `DEPLOY_PORTAINER_HELPER`, `DEPLOY_PUBLIC_URL` (`https://music.miguel.md`),
`DEPLOY_ORIGIN_IP` (`192.168.1.135`), `DEPLOY_SETTLE_TIMEOUT` (600 s), `DEPLOY_BUILD_TIMEOUT`
(1800 s). The stack is found by name by the helper (endpoint 1, stack 48 today).

## After a deploy

The notes copy of `compose.yaml` in the asustor repo keeps the old tags. Update it and the service
note if you want them to match. If the PUT itself fails, do not retry blindly: read the stack back
(`portainer.py read`) and check `docker ps` first.
