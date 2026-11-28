# Editor unlock (manual refresh)

Manual refresh is protected by one shared passphrase. Every visitor sees the same controls; the
passphrase is requested only when a protected action is clicked. Public browsing, `GET /api/refresh`
and the worker's scheduled admission are unchanged. Artist/song search and merge are out of scope.

## Behaviour

1. Click refresh -> `POST /api/refresh`. Without a valid session the API answers
   `401 {"code":"auth_required"}` **before any database work**. Only that exact response opens the
   passphrase dialog.
2. The dialog calls `POST /api/editor/session` `{"passphrase": "..."}`. Success sets the cookie and the
   pending refresh is replayed exactly once. Cancel discards the pending refresh, even if a login finishes later.
3. Nothing is retried automatically: a failed/ambiguous request, a failed login or a rejected replay shows a
   message; check status before trying again.

Error contract (all `no-store`, shape `{code, message, details}`):

| Status | `code` | Meaning |
|---|---|---|
| 401 | `auth_required` | no/expired/invalid session (config and origin were valid) |
| 401 | `invalid_credentials` | wrong passphrase |
| 403 | `origin_rejected` | `Origin` is not exactly `MUSIC_EDITOR_ORIGIN` |
| 429 | `rate_limited` | login throttled (`Retry-After: 300`) |
| 503 | `editor_auth_unavailable` | origin/credentials missing, unreadable or invalid: manual writes disabled |
| 503 | `unavailable` | database failure (refresh only) |
| 404 | `not_found` | refresh disabled (fixture mode) |

The web proxy can also answer `429` (login/api zones) or `413` (body over 4 KiB) itself. Those use the API
error shape (`rate_limited` with `Retry-After: 60`, `payload_too_large`) and `Cache-Control: no-store`; they
are told apart from API throttling by `Retry-After: 60` (API: `300`). Clients treat any non-`auth_required`
failure as final.

Cooldown responses are unchanged (`200`/`202` with `cooldown_until`).

## Session

Fixed 3600 s, enforced server side. Cookie `__Host-music_editor`: `Secure; HttpOnly; SameSite=Strict;
Path=/; Max-Age=3600`, no `Domain`; it survives browser restarts until expiry. It is stateless: an HMAC
over the expiry keyed from the signing key, the active hash and a per-process startup nonce. So **restarting
the API, or rotating the passphrase, invalidates every browser** (rotation is the only revocation; there is
no per-session list). Nothing logs credentials, hashes or cookies.

## Origin

`MUSIC_EDITOR_ORIGIN` is the explicit external origin (`https://host[:port]`, no path). Login and refresh
require `Origin` to equal it exactly; forwarded headers are never consulted. Missing/invalid origin, hash or
key => manual writes return `editor_auth_unavailable`.

## Credentials (host)

Two files in a host directory **outside the repository**, mounted read-only into the API only
(`deploy/compose.editor-auth.yaml`, `MUSIC_EDITOR_AUTH_HOST_DIR`): `editor-passphrase.hash` (Argon2id) and
`editor-signing.key` (independent random 32 bytes). Mounted as a directory so replaced files are what the
API sees; the API reads them once at start.

```sh
export MUSIC_EDITOR_AUTH_HOST_DIR=/srv/music-dashboard/editor-auth   # absolute, outside the repo
export MUSIC_EDITOR_ORIGIN=https://music.example
export COMPOSE_FILE=compose.yaml:deploy/compose.editor-auth.yaml
deploy/editor-auth.sh setup     # prompts twice, no echo, 12-256 characters
deploy/editor-auth.sh rotate    # new hash AND key; recreates api, restarts web
```

The script runs the tool in the server image as root only to write files and hand them to the API uid
(directory ends up `0500`, files `0400`, owned by uid 10001). The passphrase is never an argument or
environment value. Rotate on suspected compromise or when a copied cookie must die.

## Proxy identity and limits

Chain: browser -> TLS edge -> `web` (nginx) -> `api`.

- The edge must **overwrite** `X-Forwarded-For` with its peer address (see `deploy/preview/edge.conf`).
- `web` replaces `$remote_addr` with that header only when the TCP peer is inside
  `MUSIC_TRUSTED_PROXY_CIDR` (default `127.0.0.1/32` = trust nobody; set it to the single edge address).
  One trusted hop (`real_ip_recursive off`). Too wide a CIDR lets clients forge identity; too narrow makes
  all visitors share the edge's address.
- `web` sets `X-Music-Client-IP $remote_addr` (overwriting any client value). The API honours it **only when
  the TCP peer address is inside `MUSIC_TRUSTED_PROXY_PEERS`** (comma-separated CIDRs; the web proxy's own
  address, pinned by `deploy/local-edge` and `deploy/preview` overlays at `10.213.77.11/32`). From any other
  peer (another container on the compose network) the header is ignored and the peer address is the identity.
  Default empty = trust nobody: every visitor then shares the proxy's bucket (fails safe, less fair). A
  trusted peer with an absent/invalid header falls into one shared "unknown" bucket. Invalid CIDR entries
  trust nobody.
- Login limits, all before hashing: nginx `login` zone (30 r/m, burst 5, 4 KiB body) separate from the
  public `api` zone; API per-client 8 attempts / 5 min, aggregate 40 / 5 min (bounds attempts when identity is
  unavailable or spoofed), 1024 tracked clients (overflow shares one bucket), 2 concurrent Argon2 verifications.
  Foreign-origin requests are rejected first and consume nothing. The aggregate cap means a flood can lock the
  passphrase out for up to 5 minutes; public browsing is unaffected.
- State is in-process: **run exactly one API process/replica** (a restart resets the limits and sessions).

## Rollback

An older API image has an open `POST /api/refresh`, so every ingress must be closed before restoring one.
On the local-edge stack that means both the TLS edge and the plain loopback HTTP port of `web`:

```sh
export STACK_ENV_FILE=<stack .env> EDGE_CERT_DIR=<certs dir>
deploy/local-edge/local-edge.sh guard      # unpublishes the plain port; edge answers 403 to non-GET /api/refresh
# retag the pre-change images (md-live-server:pre-* / md-live-web:pre-*) to :local / :latest, then
docker compose up -d --no-deps --force-recreate api web   # same COMPOSE_* env as local-edge.sh; keep volumes
```

GET status and browsing keep working throughout. Lift the guard (`local-edge.sh unguard`) only after a
guarded API is running again. The credential files can stay in place. Other deployments: apply the same
`location = /api/refresh { limit_except GET HEAD { deny all; } }` at every proxy and publish no other path.

`deploy/local-edge` attaches fixed addresses (`10.213.77.0/24`) to the stack's default network. Check
that the network does not already use another subnet (`docker network inspect <project>_default`); if it
does, stop the stack's containers (never the volumes), remove only that empty network and run `up` again.

## Local HTTPS preview and verification

`deploy/preview/preview.sh` builds an isolated stack (project `md-editor-preview`, own volumes, network
`10.213.77.0/24`, synthetic seed data, worker in fixture mode so no upstream calls) behind a TLS edge on
`https://localhost:18443` (loopback only; no plain-HTTP port). State and the local CA live in
`~/.local/share/music-dashboard-editor-preview`; import only `certs/ca.pem` into the browser/OS to trust it
(or accept the warning). `deploy/preview/verify_https.py` exercises the real chain with disposable
passphrases (cookie flags, origin, rotation, restart, throttling with spoofed headers, no secrets in logs).

## Stored hash validation

At start the API accepts only a full Argon2id PHC string: `$argon2id$v=19$m,t,p$salt$hash` (all six
fields, salt >= 8 bytes, hash >= 16 bytes, valid base64), with `t` 1-10, `p` 1-16, `8p <= m <= 131072` KiB, and
the library must be able to run it. Anything else (including extra fields) leaves editor auth
unavailable: `POST /api/refresh` and the login answer `503 editor_auth_unavailable`; public reads continue.
