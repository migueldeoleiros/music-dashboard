# Pinned artist-merge contract (R2 freeze; entity-generic where Phase 3 needs it)

Approved spec: `~/.local/share/agent-specs/music-dashboard/entity-merge-roadmap.md` (R2).
Builds on `contracts/artist-history.md` (unchanged unless stated here) and the merged Phase 1
editor session (`server/src/music_dashboard/editor_auth.py`, `docs/editor-unlock.md`).
R3 (API/data) and R4 (frontend) implement exactly this; any deviation is a contract amendment
reviewed here first. Line refs are to this tree at commit time.

Terms: **key** = artist key per history contract (lower-case UUID MBID, or `name:` + NFKC/trim/casefold
name). **Source** = key being merged away; **target** = key that becomes canonical.
**Group** = a canonical root plus its transitive members. **Root** = key with no active outgoing edge.

---------------------------------------------------------------------------------------------------
## 1. Inventory of identity-dependent readers (all must read through the effective map)

"Identity" = artist key derivation (`coalesce(artist_mbid::text,'name:'||folded)`), grouping,
selection of listens by artist key, or emission of artist keys/labels/links. "Raw" = never changes.

### 1.1 Server readers

| # | Reader | File:ref | Identity use today | Required change (R3) |
|---|--------|----------|--------------------|----------------------|
| S1 | Credit key derivation, window credits | `statistics_queries.py` `COMMON` `credits` (:83), `unique_credits` (:98) | key per credit; dedup per (listen,key,mbid) | add `credit_canon` step: join effective map, `key := canonical_key`, `label := canonical_label` (group) , dedup per (listen, canonical key) |
| S2 | Ranking artists / pies artists / evolution artists / summary `artists` / coverage `artists` | `artist_values` (:101), `SUMMARY` (:343), `COVERAGE` (:352), `totals_sql`, `_evolution` (`TABLES`) | `1/count(*) OVER (PARTITION BY id)` over unique credits; `count(DISTINCT key)` | weights/ counts computed after canonicalization, so N counts distinct canonical artists per listen; plays/minutes totals still from `selected` (never from credit join) |
| S3 | Genres via artist entity votes | `candidates` priority 3 (:~125), `genre_votes` | `entity_genres` by `artist_mbid` | use group metadata MBID (§2.6) for priority-3 candidates; priority 1/2 unchanged |
| S4 | Countries (`/api/countries`) | `country_credits` (:142), `country_values` (:146) | MBID -> `artist_countries` | country of group metadata MBID; 1/N across distinct canonical credits |
| S5 | Country artists panel | `COUNTRY_ARTISTS` (:361), `statistics.py` route `country_artists` | `key = mbid`, label min | key/label canonical; one row per group; listens sum members; sums per country still equal `/api/countries` |
| S6 | Album ranking credit-independent grouping | `album_history` (:149), `canonical_albums`, `kid_map` (:186), `ALBUM_RANKING` (:264) | automatic grouping by raw (artist name, album) text | **changed by §12.2**: artist element of the grouping resolves through the effective canonical artist (exact-normalized title + canonical artist only); raw names stay inputs; stored ids unchanged but emitted album ranking ids/keys may change for grouped artists (§12.2, §12.5) |
| S7 | Track ranking | `track_values`, `TRACK_RANKING` (:308) | recording MBID or `name:[artist fold,title fold]` | id-less keys of grouped artists use the 3-element key form (§12.2); ungrouped keys unchanged |
| S8 | Response cache | `ResponseCache` (:434), `query()` key tuple (:~560) incl. `generation` | generation = ingestion+enrichment | generation becomes ingestion+enrichment+identity (§3.5) so entries never serve a pre-merge graph |
| S9 | Snapshot/generation read | `_snapshot` (:489) | one REPEATABLE READ tx; generation row first | unchanged shape; effective-map joins must be in the same tx (rule R-SNAP) |
| S10 | Artist selection ("filter") for subviews | `artist_queries.py` `MATCH` (:21), `SCOPED` (:49), `params` (:52) | select listens by MBID or by folded name (`candidate_names` scans distinct names) | select listens whose credit key **or any member key of the group** equals the requested group; requested key first resolved to canonical root |
| S11 | Artist summary / lookup | `artist_history.py` `summary` (:151), `_identity` (:131), `artist_queries.identity` (:65) | 404 if no listens; label = min label | resolve requested key -> root; 404 only if neither key nor root has listens; DTO key = root (+ `resolved_from`) |
| S12 | Artist rankings (albums/tracks) + pagination | `rankings` (:178), `artist_queries.rankings` (:84), `ArtistCursorStore` (:41), `_page_state` (:138) | keyset `(listens,key)`; cursor pins (query, generation) | cursor query tuple uses canonical root; generation includes identity (S8) -> 409 `Pagination changed; reload` |
| S13 | Artist heatmap | `heatmap` (:221) via `MATCH` | `selected` listens | same S10 selection; days count distinct listens (no credit multiplication) |
| S14 | Artist recent | `recent` (:266), `artist_queries.recent` (:121) | credits array per listen, key per credit | dedup credits by canonical key per listen (first position wins), canonical label; page before projecting stays |
| S15 | Public history feed | `public_history_queries.py` `credit()`, `CREDITS_SQL`, `fetch`; `application/public_history.py` | key per credit; dedup by (key,label) | map to canonical; dedup by canonical key; generation includes identity |
| S16 | Credit links for album/track rows | `artist_queries.credit_sets` (:171), `name_credit_sets` (:244), `resolve_credits` (:211), `artist_history.credits_batch` (:322), `routes/history.py` `/artist-credits` | agreement logic on keys/folds | map credits to canonical **before** `resolve_credits`; "same artist" = same canonical key; extra credits agree only if canonical lists agree |
| S17 | Artwork resolution | `artwork_resolver.py` `resolve_artwork` (:34), `_primary_artist_key` (:61), `resolve_ranked_artwork` (:78), `song_keys` (:122); `artist_cover_fallback.py` `artist_cover_fallbacks` (:126) | cover by artist key; fallback from artist's own listens | resolve by canonical key, then fall back across group members' MBIDs/names; `_primary_artist_key` returns canonical key |
| S18 | Pagination in dashboard lists | statistics have no cursors (LIMIT N + Other) | n/a | no cursor change; `Other`/shares recompute on canonical keys |

Writers/derivations that stay **raw** (must not be canonicalized; listed so R3 does not touch them):
`listening_sync.py` (:214, :765-785 `listen_artists` upsert), `rebuild.py` (:229-245, rebuild re-derives
`listen_artists` from `raw_listens`), `repositories/metadata.py` (:64 enrichment targets by raw
`artist_mbid`), `repositories/artwork.py` (:33-138 artwork targets by raw names/MBIDs),
`models/listening.py` (`Listen`, `ListenArtist`), `raw_listens`. Merge records survive rebuild/sync/
enrichment because they live in separate tables keyed by artist key, not by `listen_artists` rows.
The only writer-side change: keep `artist_identity_index` (§4.1) in step with `listen_artists`
inside the same transactions as `listening_sync.py` / `rebuild.py` writes (R3).

### 1.2 Client readers

| # | Reader | File:ref | Identity use |
|---|--------|----------|--------------|
| C1 | Route `/artists/:artistKey` | `app/App.tsx:39-43`, `app/navigation.ts` (`artistHref`, `navigate`) | key from URL; must `replaceState` to canonical |
| C2 | Artist page + subviews | `features/artist-history/ArtistPage.tsx` (Rankings/Recent/Heatmap use `artistApi(artistKey)`, `usePagedFeed.ts`, query key `['artist-heatmap', artistKey,…]`) | key in URLs/cache keys/`excludeArtistKey` |
| C3 | Ranking rows & hero | `features/dashboard/RankingList.tsx:16-27,47-55`, `useArtistCredits.ts`, `ArtistLinks.tsx` (`reliableArtistKey`, `ArtistLink`) | link = primary credit key; `excludeArtistKey` equality |
| C4 | Song rows (history/recent) | `components/ui/SongRow.tsx` (`CreditNames`) | links per credit key; `excludeArtistKey` |
| C5 | Country artists panel | `features/origin-map/CountryArtistsPanel.tsx:121`, `useCountryArtists.ts` | `ArtistLink` by item key |
| C6 | History page | `features/artist-history/HistoryPage.tsx`, `FeedParts.tsx` | credits links; 409 page replace |
| C7 | API types | `api/history.ts` (`ArtistCredit`, `ArtistSummary`) | DTO shape |

`excludeArtistKey` comparisons MUST use canonical keys (server already returns canonical for all
keys; client compares exact strings only).

Rule R-SNAP: every reader above reads generation, effective map and listens in ONE REPEATABLE READ
snapshot; no reader may cache or join the map outside that transaction.

~~Known limit L1~~ **Superseded by §12.2** (user decision): id-less album/track keys of merged artists
resolve through the canonical artist in Phase 2.

---------------------------------------------------------------------------------------------------
## 2. Shared identity model

2.1 **Same-type keys only.** Artist keys merge only with artist keys. All four pairings are legal:
mbid→mbid (distinct MBIDs), mbid→name, name→mbid, name→name. Never infer identity from titles,
albums or credit co-occurrence. Keys must pass the existing validators (`artist_history._key`).
`source == target` → 400.

2.2 **Name-only vs distinct MBID.** A `name:` key and an MBID key with the same folded name are
different identities until explicitly merged (no automatic bridge). Two MBIDs sharing a name stay
distinct. The dialog shows, per candidate: label, kind (`mbid`|`name`), MBID, play count, up to 3
alternate credit labels, country, up to 3 genres, up to 2 sample albums, first/last year.

2.3 **Direction.** Edge `source → target`: source becomes a member of target's group. Target
(canonical) supplies key, label and metadata. Source is merged away.

2.4 **Canonical resolution of old URLs.** `GET /api/artists/{key}` and its subviews accept any member
key. Response `key` is the group root; new field `resolved_from: string | null` is the requested key
when different, else `null`. HTTP stays 200 (no 301/308, nothing cacheable). Client does
`history.replaceState(null,'',artistHref(response.key))` once per load, with no history entry added.
Chains resolve to the final root. Undone merge ⇒ old key resolves to itself again. A key absent from
`listen_artists` and from the map ⇒ 404.

2.5 **Canonical display vs immutable source credits.** `listens`, `listen_artists`, `raw_listens` are
never written by merges. All public DTOs expose canonical `key` and canonical `label` only
(`ArtistCredit {key,label}` unchanged shape); the original credit string stays in the database and is
visible to the host tool and in the preview dialog as `alternate_labels`. Canonical label =
`entity_effective_map.canonical_label` for group members (stored, so identical across date windows);
ungrouped artists keep today's `min(label)` rule.

2.6 **Group metadata MBID.** Root's MBID if the root is an MBID key; else the sole distinct MBID among
members if exactly one; else none (genres/country/artwork-by-MBID omitted, never guessed). Country
of a group = `artist_countries` of the group metadata MBID. Consequence (documented): listens of a
member whose own country differed are attributed to the canonical's country.

2.7 **Dedup rule.** If several credits of one listen resolve to the same canonical key, they collapse to
ONE attribution (earliest position, canonical label). The listen still counts as exactly one play on
that artist's page and in totals; per-listen artist weight is `1/count(DISTINCT canonical keys)`.
Plays are never deduplicated across distinct listens (repeated plays stay separate rows).

2.8 **Name-only credits with empty fold** (`''`) stay unresolved (`key: null`) and cannot be merged.

---------------------------------------------------------------------------------------------------
## 3. Durable mapping record, effective groups, generations, recovery

> §11 (review round 1) amends and overrides any conflicting statement in §§1–10. Normative order of precedence: §11 > rest.

### 3.1 Tables (migration `0010_entity_merge.py`, owner `music_writer` as other migrations)

```
entity_merge_ops               -- durable directed operation records; append-only except status
  op_id            bigint identity PK
  entity_type      text NOT NULL CHECK (entity_type IN ('artist'))      -- Phase 3 extends the CHECK
  kind             text NOT NULL DEFAULT 'merge' CHECK (kind IN ('merge'))   -- Phase 3 adds 'separation'
  source_key       text NOT NULL, target_key text NOT NULL, CHECK (source_key <> target_key)
  status           text NOT NULL DEFAULT 'active' CHECK (status IN ('active','undone'))
  idempotency_key  uuid UNIQUE            -- client-generated per confirm
  request_digest   bytea NOT NULL         -- sha256(source|target) for idempotency conflict
  created_at       timestamptz NOT NULL DEFAULT now()
  created_via      text NOT NULL CHECK (created_via IN ('editor','host'))
  undone_at        timestamptz, undone_reason text CHECK (length(undone_reason) <= 200)
  display_name_from  text NOT NULL DEFAULT 'target' CHECK (display_name_from  IN ('source','target'))   -- §12.3
  display_image_from text NOT NULL DEFAULT 'target' CHECK (display_image_from IN ('source','target'))
  version_at_create bigint NOT NULL       -- identity_generation after this op
  scope            jsonb NOT NULL DEFAULT '{}'   -- reserved for Phase 3 (override/separation links)
  UNIQUE INDEX ux_merge_active_source ON (entity_type, source_key) WHERE status='active'

entity_effective_map           -- derived, rebuilt in the same transaction as every op change
  entity_type text, member_key text, canonical_key text, canonical_label text,
  meta_mbid uuid NULL, depth smallint, PRIMARY KEY (entity_type, member_key)
  INDEX (entity_type, canonical_key)
  -- every group member INCLUDING the root (self row); ungrouped keys have no row

artist_identity_index          -- bounded candidate search source (§4.1); raw-derived, not merge state
  key text PK, kind text CHECK (kind IN ('mbid','name')), mbid uuid NULL, fold text NOT NULL,
  label text NOT NULL, labels text[] (<=5 alternates), listens bigint, first_at, last_at timestamptz
  INDEX (fold text_pattern_ops), optional GIN (fold gin_trgm_ops) if pg_trgm is creatable (see §6 Q3)

data_generation.identity_generation bigint NOT NULL DEFAULT 0   -- new column on the singleton
```

3.2 **Effective-group computation** (deterministic, one function `public.entity_effective_rebuild()`):
recursive CTE over `status='active'` ops of the type, from each source following `target_key` until a
key with no active outgoing edge (the root). Depth cap 64, group size cap 500 members, total active
edges cap 5000 (`group_too_large` 409 on commit). Result replaces the type's rows in
`entity_effective_map` (DELETE+INSERT) inside the op's transaction. Output must equal a pure-Python
reference implementation on randomized graphs (test T-G1). Each source has ≤1 active outgoing edge
(partial unique index), so the graph is acyclic with at most one outgoing edge per node (several chains may feed one root).

3.3 **Validation order at commit/preview** (same function, shared code): keys valid → 400; source/target
exist in `artist_identity_index` → 404 `artist_not_found`; lock the singleton `data_generation` row
`FOR UPDATE` (serializes writers); preview token valid for exactly (source,target,mapping_version) and
version equals current → else 409 `stale_preview`; `resolve(target) == source` → 409 `cycle`;
source has an active outgoing edge → 409 `source_not_canonical` (details: its root);
target has an active outgoing edge → 409 `target_not_canonical` (details: its root; the server never
silently re-targets); size caps → 409 `group_too_large`; idempotency replay (same key + same digest)
→ 200 with the original op, different digest → 409 `idempotency_conflict`.
Sources that are already roots of non-trivial groups ARE allowed (the whole group moves with it).

3.4 **Conflict / cycle summary.** Cycles are impossible by construction (both ends must be roots and
`resolve(target)==source` is rejected first for a precise message); defense-in-depth check in the
rebuild CTE aborts the transaction if a cycle is ever found (raises, nothing committed).

3.5 **Generation.** `identity_generation` increments by exactly 1 in the commit/undo transaction, never
on a no-op or rejected request, and never touches `last_updated` (sync lag stays truthful). Public
generation string becomes `{ingestion}:{enrichment}:{identity}` (artist/history DTO `generation`,
opaque to clients). Statistics `generation` (int) = ingestion + enrichment + identity (only additive
growth, it already feeds `ResponseCache` keys). `mapping_version` (merge DTOs) = `str(identity_generation)`.

3.6 **Reader consistency** = rule R-SNAP. Writer visibility: a reader either sees the map and
generation both pre-op or both post-op (single transaction, REPEATABLE READ readers).

3.7 **Stale cursor recovery.** Cursors pin `generation`; mismatch → existing 409 (`Pagination changed;
reload` / `Listening data changed; reload feed`). UI replaces pages (already implemented in
`usePagedFeed.ts`; R4 keeps it and adds: on any 409 also refetch the artist summary so a changed
canonical key/URL is picked up). A merge commit by the same client additionally invalidates all
non-`refresh` queries (same predicate as refresh-success in `RefreshControl.tsx`).

3.8 **Undo (host only)** reverses exactly one op: `active → undone` (+reason), rebuild map, bump
generation. Other ops untouched (A→B, B→C: undoing A→B leaves B→C). Already-undone → no-op, exit 3.
Re-merging later creates a new op row. See §5 for the command.

---------------------------------------------------------------------------------------------------
## 4. API contract

Router module `presentation/api/routes/merge.py`, prefix `/api/merges/artists`. All responses
`Cache-Control: no-store` (extend the middleware path list in `app.py`). Error body = existing
`{code,message,details:[]}` (`ErrorResponse`/`RefreshError`). DTOs live in
`presentation/api/schemas/merge.py`, `extra="forbid"`. No raw listen ids, times or raw credit strings.

### 4.1 Candidate search — `GET /api/merges/artists/candidates` (public read, no auth)
Query: `source_key` (required, validated), `q` (required, 2–100 chars after NFKC trim; control chars
rejected), `limit` (1–20, default 10). No cursor: top-K only, `truncated: boolean`.
Reads **only** `artist_identity_index` + `entity_effective_map` (never `listens`). Matching: folded
prefix of the whole name or of any word (btree `text_pattern_ops`, plus trigram if available); rank =
exact fold, prefix, word-prefix, then listens desc, key asc. Excludes the source's whole group; members
of other groups are represented by their root (`matched_alias` set); excludes `name:` keys with empty
fold. `statement_timeout` 2 s, `lock_timeout` off, read-only snapshot.
```
200 { "items": [ {key,label,kind,mbid|null,listens,alternate_labels[<=3],matched_alias|null,
                  country|null, genres[<=3], sample_albums[<=2], first_year|null,last_year|null,
                  group_size} ],
      "truncated": false, "mapping_version": "7" }
400 invalid_request | 404 artist_not_found (source) | 503 unavailable
```

### 4.2 Preview — `GET /api/merges/artists/preview?source_key=&target_key=` (public read)
Runs validation §3.3 minus auth/idempotency. Returns
```
200 { "source": Identity, "target": Identity,
      "direction": "source_into_target", "mapping_version": "7",
      "impact": {"listens_source": n, "listens_target": n, "listens_with_both": n /*dedup case*/,
                 "group_size_after": n},
      "warnings": [ {"code": string, "message": string} ],   // empty for artists; Phase 3 separation warnings
      "preview_token": "<opaque>", "expires_in": 600 }
```
`Identity` = candidate item + `members[<=10]` (already-merged keys/labels) + `is_canonical`.
`preview_token` = base64url(HMAC-SHA256(derived key, "preview|v1|source|target|mapping_version|exp")),
derived from the Phase 1 signing key with a distinct label (never usable as a session MAC), 10 min TTL,
verified in constant time; tokens do not survive signing-key rotation (409 `stale_preview`).
Errors: 400, 404, 409 (`cycle`, `source_not_canonical`, `target_not_canonical`, `group_too_large`), 503.

### 4.3 Commit — `POST /api/merges/artists` (protected)
Body (≤4096 bytes, `application/json`, extra fields rejected):
`{ "source_key", "target_key", "preview_token", "mapping_version", "idempotency_key": uuid,
"display_name_from"?: "source"|"target" (default "target"), "display_image_from"?: "source"|"target" (default "target") }` (§12.3).
Guard order (reuses Phase 1 unchanged): `guard_manual_write(request)` = `unavailable` (503
`editor_auth_unavailable`) → `origin_rejected` (403 `origin_rejected`) → session cookie
(401 `auth_required`) → **only then** read body → engine acquire → transaction `SET TRANSACTION READ
WRITE` → `SELECT * FROM public.entity_merge_commit(...)` (SECURITY DEFINER, §5). Passphrase never
touches this route; it is never refreshed by this call.

| Status | code | Meaning / client action |
|---|---|---|
| 201 | – | `{operation_id, source_key, target_key, canonical_key, mapping_version, replayed:false}`; invalidate queries, replace URL if source was current |
| 200 | – | idempotent replay of the same op, `replayed:true` |
| 400 | `invalid_request` | bad key/body/oversize/same key; no retry |
| 401 | `auth_required` | **only** value that opens the unlock prompt; after unlock the client must re-preview and require a fresh confirmation (§4.4); never auto-resubmit |
| 403 | `origin_rejected` | final; message |
| 404 | `artist_not_found` | final |
| 409 | `stale_preview` `cycle` `source_not_canonical` `target_not_canonical` `group_too_large` `idempotency_conflict` | re-run preview (409 with `details[0]` = new root key where relevant) and re-confirm |
| 503 | `editor_auth_unavailable` | editing unavailable; no prompt |
| 503 | `unavailable`, `busy` (lock_timeout 3 s; `Retry-After: 2`) | ambiguous failure: client checks by re-previewing; resubmits only with the **same** `idempotency_key` after user confirmation |

No 422 (FastAPI 422 removed by `public_openapi`). No 429 on this route (authenticated; serialized by
the generation row lock). CSRF = exact-Origin guard + `SameSite=Strict` `__Host-` cookie (unchanged).

### 4.4 Re-auth flow (normative)
1. Dialog confirm step shows preview. User clicks **Merge** → `POST` (commit).
2. `401 auth_required` → the shared unlock prompt (§7.1) opens (the merge dialog stays mounted, inert).
3. Unlock success → client re-runs **preview** (GET) with the same source/target, replaces the token and
   `mapping_version`, **returns to the confirm step** and waits for the user. No POST until the user
   clicks Merge again. Unlock cancel/Escape → back to the confirm step, nothing sent, token kept.
4. A new `idempotency_key` is generated for each user-initiated confirm; it is reused only for
   same-confirm retries after 503/ambiguous failures.
Test: after unlock, exactly zero commit POSTs until an explicit click.

### 4.5 Changed existing responses (additive, regenerate OpenAPI/TS)
`ArtistSummary.resolved_from: string|null` and per-endpoint fields in §11.6; `generation` format per §3.5; `ArtistCredit` key/label are
canonical. `RankedEntity.key/label` for artist rankings are canonical. No other field changes.

---------------------------------------------------------------------------------------------------
## 5. DB privilege design

5.1 **Principle.** The API connects as `music_api`: read-only transactions by default, no table write
grants (see `0002_roles_grants.py`, `0005_public_refresh.py` pattern). The editor write is one fixed
`SECURITY DEFINER` function; the host-only undo is another function the API role cannot execute.

| Object | `music_api` | `music_writer` (owner / worker / host tool) |
|---|---|---|
| `entity_effective_map`, `artist_identity_index` | `SELECT` | ALL |
| `entity_merge_ops` | **none** (audit is host-only) | ALL |
| `data_generation` | `SELECT` (existing, includes new column) | ALL |
| `public.entity_merge_commit(…)` | `EXECUTE` (REVOKE FROM PUBLIC) | owner |
| `public.entity_merge_undo(op_id, reason)` | **no** (REVOKE FROM PUBLIC, music_api) | `EXECUTE` |
| `public.entity_effective_rebuild(type)` | no | `EXECUTE` (called inside the two functions) |

5.2 (see §11.2 for the exact signature and trust boundary) **`entity_merge_commit`**: `LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path =
pg_catalog, pg_temp`, fully schema-qualified, args typed (`text,text,uuid,bigint`), validates §3.3 itself
(never trusts the API), writes only `entity_merge_ops`, `entity_effective_map`,
`data_generation.identity_generation`. No dynamic SQL. The preview-token HMAC is verified by the API and passed as a boolean (§11.2); SQL cannot verify browser
auth, so a direct API-role SQL caller can invoke it (accepted trust boundary, §11.2).
5.3 **Why not a new login role?** A dedicated `music_editor` LOGIN role cannot be created on an
existing volume (init-db.sh runs only on first init; migrations never ALTER roles) and would not
reduce exposure because the same API process holds either credential. Decision: definer function on
`music_api`, consistent with refresh. Open question Q1.
5.4 **Host undo.** `python -m music_dashboard.presentation.artist_merge_tool {list|undo OP_ID --reason R
|verify|rebuild-effective}`, run in the server image with `MUSIC_DATABASE_URL` as `music_writer`
(`docker compose run --rm worker python -m …`, never the `api` service, no web route, no OpenAPI
operation). `undo` calls `entity_merge_undo` in one transaction; `verify` recomputes the map and
diffs it with the stored rows (exit 2 on drift); `list` prints op ids, keys, status, no listen data.
5.5 **Tests required (T-P):** `has_table_privilege/has_function_privilege` matrix above for `music_api`;
`music_api` cannot INSERT/UPDATE/DELETE any new table directly; commit fails when called with
`SET TRANSACTION READ ONLY`; no route/operation id contains `undo`; direct SQL by `music_api` of the
undo function fails `insufficient_privilege`; function owner and `proconfig` search_path asserted.

---------------------------------------------------------------------------------------------------
## 6. Test and query-plan plan

Server (disposable DB only, per `docs/development.md` TEST_* variables; never live data):
- T-I identity: all four key pairings; name-only never bridges to same-name MBID; two MBIDs same name
  stay distinct; empty-fold keys rejected; title-equal-different-artist never merges.
- T-G graph: chain A→B→C, re-merge after undo, moving a group, forest invariant, size caps, cycle
  (A→B then B→A, A→B→C then C→A), duplicate source, concurrent commits (two threads: exactly one
  wins, the other 409), stale preview after unrelated merge, idempotent replay + mismatch, reference-
  implementation parity on random graphs (property test).
- T-R readers/parity (before/after on one fixture, unchanged output when map empty — golden test on
  every S-row): artist rankings, pies, evolution, summary, countries, country-artists, genres,
  artist subviews, history, credits, artwork; raw tables byte-identical after commit and after undo
  (checksum of `listens`,`listen_artists`,`raw_listens`).
- T-D dedup: one listen with two credits resolving to one canonical: plays = 1, weight sum = 1,
  recent/history show one credit; repeated plays remain separate.
- T-C consistency: reader interleaved with commit sees map+generation both old or both new;
  cache never serves pre-merge entries; stale cursor → 409; summary for old key → canonical +
  `resolved_from`; after undo old key resolves to itself.
- T-A auth/API: every status/code in §4.3 including `auth_required` before any DB engine is acquired
  (spy), `origin_rejected`, `editor_auth_unavailable`, expired cookie, oversize body, forged/expired/
  rotated-key preview token, extra fields. Candidate search bounds (len, limit, truncated, no listens
  table access via `pg_stat_statements`/EXPLAIN assertion).
- T-P privileges: §5.5. T-S survival: sync, enrichment and `rebuild` leave ops/map intact and
  results identical.
- T-M migration: upgrade/downgrade on a copy; existing volume with data; `verify` clean; backfill of
  `artist_identity_index` equals a from-scratch derivation.
Query plans (EXPLAIN (ANALYZE, BUFFERS) on a seeded set of ≥1M listens / ≥50k identities, evidence
committed to `docs/artist-merge-query-plans.md`): candidates (index scan, no seq scan of `listens`/
`listen_artists`, < 50 ms, 20 rows); preview; effective-map join cost in S1/S4/S10/S14/S15 vs
baseline (≤ +15 % on `rankings/artists` 1-year and all-time, artist page subviews); empty map must be
planner-trivial (no extra Hash Join on a populated side); commit (< 200 ms incl. rebuild at 5000
edges). Failing a budget blocks R3 acceptance.

---------------------------------------------------------------------------------------------------
## 7. Phase 3 hooks (design level only; nothing implemented in R3/R4)

7.1 Generic record: `entity_type` (`artist|song|album`), `kind` (`merge|separation`), `scope`
(jsonb: overrides/links), `entity_effective_map(entity_type,…)`. R3 ships only `artist`/`merge`
but with generic names/CHECKs so R5 is a CHECK extension, not a rename. Route prefix generalizes to
`/api/merges/{entity_type}/…` (same candidates/preview/commit shape, same codes).
7.2 **Action-key eligibility.** Row DTOs for songs/albums gain
`action: { merge_source_key: string|null, unavailable_reason: string|null }`, computed server-side from
the row's stable id: song = recording MBID or `name:[…]` key; album = the canonical album kid used by
the ranking. Ambiguous/multi-id/unresolved ⇒ `merge_source_key=null` with an explanation; the client
never infers a key or offers a source chooser. Artists: the page's canonical key is always eligible.
7.3 **Precedence in the effective group model:** `separation` (host-only, cannot-link constraint over
*components*, so it blocks transitive rejoining through new bridge identities, refresh, enrichment and
rebuild) > `manual` merge > `automatic` grouping. A union (automatic or manual) that would place two
cannot-linked identities in one component is rejected/ignored at computation time. Manual merge over a
conflict is allowed only when the preview carries a `warnings[]` entry `separation_conflict` and the
commit body includes the exact `separation_ids` acknowledged; both are bound into the
`preview_token`; the op's `scope.overrides` records them so undo recomputes with the separation
effective again. Automatic album grouping stays the default and unchanged output for empty rule set.
7.4 Shared client pieces R4 builds generically so R6 reuses them: menu (right-click, long-press,
Shift+F10), merge dialog parametrized by `entityType`, the shared auth provider (§8.1).

---------------------------------------------------------------------------------------------------
## 8. Frontend interfaces and the single shared passphrase prompt

### 8.1 One generic unlock prompt (user decision after Phase 1)
No per-feature unlock dialogs. A single provider owns the one passphrase dialog for every protected
action.
```ts
// client/src/features/editor-auth/EditorAuth.tsx  (mounted once in app/main, above App content)
export class AuthRequiredError extends Error { readonly authRequired = true }   // thrown by api modules on 401+code 'auth_required' ONLY
export class UnlockCancelled extends Error {}
export class UnlockBusy extends Error {}                                        // a prompt is already open for another intent
export type EditorAuth = {
  /** Opens the single dialog. Resolves 'unlocked' after a successful POST /api/editor/session,
   *  'cancelled' on Cancel/Escape/backdrop. Never retries anything itself. */
  requestUnlock(): Promise<'unlocked' | 'cancelled'>
  /** Runs `action`. Only an explicit AuthRequiredError opens the prompt; after 'unlocked' the action
   *  is replayed EXACTLY ONCE (single-use: token consumed before replay). Cancel => rejects UnlockCancelled
   *  and discards the intent. Any other error, or auth_required on the replay, is final (no prompt, no retry). */
  withEditorAuth<T>(action: () => Promise<T>): Promise<T>
}
export function useEditorAuth(): EditorAuth
```
Behavior kept from Phase 1 (`UnlockDialog.tsx`, `RefreshControl.tsx`): native `<dialog>` `showModal`,
accessible name **"Editor passphrase"**, passphrase never stored and unmounted on close, `maxLength` 256,
error messages `unlockMessages`, pending state, Escape/Cancel discards, one pending intent at a time
(second concurrent call rejects `UnlockBusy`), a login finishing after cancel can never dispatch the
intent, focus returns to the element focused when the prompt opened (works when stacked above another
modal dialog, e.g. the merge dialog). Generic copy only ("Enter the editor passphrase to continue."
button **"Unlock and continue"**); no feature-specific text is passed in. Server contract unchanged.
Merge uses `requestUnlock()` (never `withEditorAuth` replay) so it can re-preview (§4.4);
manual refresh uses `withEditorAuth`.
Shared error base `client/src/api/errors.ts`: `ApiRequestError { status, code }`; `RefreshRequestError`
keeps `authRequired` getter and the provider recognizes it (`error.authRequired === true`).
**Refactor in the frontend track:** move manual refresh onto `withEditorAuth`; `SyncStatus.tsx:24` stops mounting
`UnlockDialog` (the provider owns it; file kept only if the provider re-uses it), behavior unchanged. Existing tests (`client/tests/editor-unlock.test.tsx`, `refresh-api.test.ts`,
`editor-api.test.ts`, `RefreshTimestamp.test.tsx`, `SyncStatus.test.tsx`) stay; allowed
edits: (a) wrapping renders in the provider (shared `tests/support` helper; `editor-unlock.test.tsx:32`,
`RefreshTimestamp.test.tsx:21`, `SyncStatus.test.tsx:13`), (b) button name `/Unlock and refresh/` →
`/Unlock and continue/` and help-text assertions. Behavioral assertions may not be weakened.

### 8.2 Merge client (`client/src/api/merge.ts`, hand types until schema regenerated)
```ts
export type MergeIdentity = { key: string; label: string; kind: 'mbid'|'name'; mbid: string|null; listens: number;
  alternate_labels: string[]; matched_alias?: string|null; country: string|null; genres: string[];
  sample_albums: string[]; first_year: number|null; last_year: number|null; group_size: number;
  members?: {key:string; label:string}[]; is_canonical?: boolean }
export type MergePreview = { source: MergeIdentity; target: MergeIdentity; direction: 'source_into_target';
  mapping_version: string; impact: { listens_source:number; listens_target:number; listens_with_both:number; group_size_after:number };
  warnings: {code:string; message:string}[]; preview_token: string; expires_in: number }
export type MergeResult = { operation_id: number; source_key: string; target_key: string; canonical_key: string;
  mapping_version: string; replayed: boolean }
export type MergeErrorCode = 'invalid_request'|'auth_required'|'origin_rejected'|'artist_not_found'|'stale_preview'|'cycle'
  |'source_not_canonical'|'target_not_canonical'|'group_too_large'|'idempotency_conflict'|'editor_auth_unavailable'|'unavailable'|'busy'
searchMergeCandidates(sourceKey, q, signal): Promise<{items: MergeIdentity[]; truncated: boolean; mapping_version: string}>
previewMerge(sourceKey, targetKey, signal): Promise<MergePreview>
// §12.3 deltas: MergeIdentity.image_url: string|null; MergePreview.display_defaults; MergeResult.display_name_from/display_image_from/display_name_key/display_image_key;
// candidates also return search_mode ('fuzzy'|'prefix') and items.match (§12.1)
commitMerge(p: {preview: MergePreview; sourceKey; targetKey; idempotencyKey; displayNameFrom?: 'source'|'target'; displayImageFrom?: 'source'|'target'}): Promise<MergeResult>  // throws AuthRequiredError on 401 auth_required
```
Fetch options as `api/editor.ts`: `credentials:'same-origin'`, `cache:'no-store'`; POST never retried
by the client library; query keys `['merge-candidates', …]`, `['merge-preview', …]` are not cached
across opens (gcTime 0).

### 8.3 Menu/page contract (R4)
Artist page top-right Material `more_vert` menu button (bare icon; chrome only on hover), items in order:
**Merge** (always visible, even when locked), **Search** (accessible name "Search on YouTube Music";
`ytMusicSearchUrl(label)`, `target=_blank rel="noopener noreferrer"`,
public, independent of merge eligibility). `ArtistPage` consumes `resolved_from` (replaceState),
passes canonical key to subviews/query keys, and on commit success: `invalidateQueries` (all but
`refresh`), `replaceState` to `artistHref(canonical_key)` when the current page's key was the source.

---------------------------------------------------------------------------------------------------
## 9. Proposed track split (after this contract is accepted)

Merge points: **M0** contract accepted + `contracts/fixtures/entity-merge/*.json` (one JSON per §4
response/error) written by the API track in its first commit; **M1** DTOs + routes stubbed returning
fixtures + OpenAPI/TS regenerated by the API track; **M2** real data layer; **M3** integration test
on disposable data via normal local HTTPS md-live (no live history changes).

**API/data track (R3)** — owns: `server/migrations/versions/0010_entity_merge.py`, `models/merge.py`,
`schemas/merge.py`, `routes/merge.py`, `application/artist_merge.py`, reader edits S1–S18,
`artist_identity_index` maintenance in `listening_sync.py`/`rebuild.py`, `artist_merge_tool.py`,
`app.py` no-store path, `contracts/openapi.json` + `client/src/api/schema.d.ts` regeneration,
`docs/artist-merge-ops.md`, `docs/artist-merge-query-plans.md`, all §6 server tests.
**Frontend track (R4)** — owns: `features/editor-auth/EditorAuth.tsx`, `api/errors.ts`, `api/merge.ts`,
`components/ui/ActionMenu*.tsx`, `features/merge/MergeDialog.tsx`, `ArtistPage.tsx`,
`ArtistLinks`/`SongRow`/`RankingList` canonical-key usage, `RefreshControl` refactor onto
`withEditorAuth`, client tests (mock `fetch` against the fixtures), visual verification.
Shared interfaces (frozen here, changes need a contract amendment): HTTP shapes + codes in §4,
`resolved_from`, generation format (§3.5), `AuthRequiredError` contract (§8.1: thrown only for
401 `auth_required`), `ArtistCredit` shape, the fixtures directory. Neither track edits the other's
files; schema regeneration is API-owned, frontend rebases after M1.
Order: R4 starts on fixtures at M0 in parallel with R3; the editor-auth refactor + tests land first in
R4 (no server dependency) so merge dialogs build on it. Integration (M3) → independent verification
of Phase 2 (old links, host undo, local HTTPS, migration recovery) before merge to main.

---------------------------------------------------------------------------------------------------
## 10. Open questions — ALL RESOLVED (user decisions: Q1 definer fn accepted; Q2 global version; Q3/Q4 changed, §12; Q5 copy accepted; Q6 tolerated; Q7 accepted; Q8 accepted). Original text kept for history.
- Q1: definer function on `music_api` (default) vs dedicated `music_editor` DB role (needs one-off role
  bootstrap on existing volumes).
- Q2: global `mapping_version` (default; any merge stales every open preview — fine for a single
  editor) vs per-group version.
- Q3 CHANGED by user → §12.1 (fuzzy/substring via pg_trgm, generic, degrade path).
- Q4 CHANGED by user → §12.2 (id-less rows resolve through canonical artist; R5 ownership listed).
- Q5: unlock button copy change "Unlock and refresh" → "Unlock and continue" (needed for one generic prompt).

---------------------------------------------------------------------------------------------------
## 11. Amendments from independent review (round 1) — normative

11.1 **Idempotent replay and ambiguous-failure recovery.** Idempotency digest =
`sha256("v1\0artist\0" + len(source) + ":" + source + len(target) + ":" + target)`. Inside the commit
function, after taking the `data_generation` row lock, the **first** check is replay lookup by
`idempotency_key`: same digest → return the original op unchanged (HTTP 200, `replayed:true`, response
gains `status: 'active'|'undone'`, even if the version moved, another merge touched the group, the token
expired, or the op was since undone: replay never mutates, never bumps); different digest → 409
`idempotency_conflict`. Only then token/version/cycle/canonical checks run. Concurrent same-UUID
requests serialize on the lock: one creates (201), the others replay (200). Auth is checked before any of
this (a replay still needs the session). UI recovery after a lost response/ambiguous 503: the dialog
keeps the original source/target/`idempotency_key`, shows "Could not confirm the result", and offers an
explicit **Check result** button which re-POSTs the identical body; it never re-previews (preview of a
landed merge would 409) and never auto-submits. 401 during recovery follows §4.4, but the retained key
is reused only if the user re-confirms the same preview; a fresh preview issues a new key.
Tests: lost 201 then replay; concurrent same-UUID; digest mismatch; replay after undo; replay after an
unrelated merge; replay with expired token.

11.2 **Function signature, token, trust boundary.** `public.entity_merge_commit(p_source text,
p_target text, p_idem uuid, p_expected_version bigint, p_token_ok boolean)`; the API verifies the token
MAC/expiry and passes `p_token_ok`. Honest boundary: SQL cannot verify browser auth or the MAC; an
API-role SQL caller (compromised API process) can invoke commit directly, exactly like refresh today.
Accepted (Q1); least privilege means it can write nothing except merge records + generation, and cannot
undo or repair. Preview token = `base64url(json{"v":1,"s":source,"t":target,"mv":mapping_version,
"exp":epoch})` + "." + `base64url(HMAC-SHA256(derived key, "preview|v1|"+that json))`; the verifier reads
`exp` from the signed payload. It authenticates **only** the graph version (`identity_generation`).
Ingestion/enrichment changes after preview (counts, labels, metadata) are tolerated: `impact` is
informational and not re-pinned; any graph change or token expiry/rotation requires re-preview + re-confirm.

11.3 **Preview vs commit protocol.** Preview is snapshot-only: one REPEATABLE READ READ ONLY
transaction, no `FOR UPDATE`, no token verification, existence checked against that snapshot (4.2's
"same function" wording removed). Commit is locked (function). Existence of both endpoints is re-checked
under the lock using plain MVCC SELECTs on the index (the function takes no lock on `listens`,
`listen_artists`, `artist_identity_index`).
**Lock order (global):** (1) any table locks taken by `rebuild.py` (:124), (2) index/`listens` row work
by sync/rebuild, (3) `data_generation` row, (4) merge tables. Commit/undo/repair take only (3) then (4)
and never wait on (1)/(2) (they read, not lock). Sync and rebuild must finish their index maintenance
**before** their `data_generation` update (`listening_sync.py:629`, `rebuild.py:151`) so a waiter on (3)
sees a consistent index. Each concurrency test asserts that graph rows, effective map, index and
generation agree after every interleaving (commit×commit, commit×sync, commit×rebuild, undo×commit,
repair×commit), not just that one request got 409. Lock waits: `lock_timeout` 3 s → 503 `busy`.

11.4 **One shared key domain; liveness of groups.** Single definition `artist_listen_keys`: for each
listen, one key per `listen_artists` row (`mbid` else `name:`+fold) UNION, for listens with **no**
`listen_artists` rows, `name:`+fold(`listens.artist_name`); empty fold = unresolved. All of S1–S18,
`artist_identity_index` and its maintenance use it (SQL view or shared fragment; one parity test
enumerates the index against it). Defect to fix with the map: public history (`public_history_queries.py:139-147`)
emits `key:null` for credit-less listens while `artist_queries.recent` emits `name:`; history aligns to
`name:` (stated behavior change). **Existence** of a key/group = some member key (root included) has
`listens>0` in the index; lookup 404 only if none does. A root with zero raw listens but live members
still resolves (stored `canonical_label`); commit requires both endpoints to have `listens>0` at commit
time. Ops/map persist when raw occurrences vanish (sync/rebuild); index rows with `listens=0` are
retained for ops integrity, excluded from candidates. Tests: root has no listens/member does; sync
removes last occurrence of root/member; credit-less listens through lookup, candidates, dashboard,
history, undo.

11.5 **Exact weights and metadata (empty map ⇒ output byte-identical to today).** Let K(listen) = set of
distinct non-missing canonical keys among its credits. Listens mode: each key in K gets `1/|K|`.
Minutes mode: each key in K gets the full listen length (today's behavior). Genres/countries use the
same keys. Country: today's rule over canonical keys — a listen splits `w/|C|` over keys in K whose group
metadata MBID has a supported country code (`COUNTRY_CODES`, XW/XE omitted, unknown dropped); listens
without any such key are excluded from country coverage (unchanged). Parity tests in both metrics with
mixed mapped/unmapped credits and members of differing countries. `RankedEntity` for an artist group:
`mbid` = group metadata MBID (null if none), `metadata_state` = `resolved` iff that MBID exists, else
`unmapped` (name-only group). Artwork (S17): by canonical key first, then **display-only** fallback to
members' own artwork in order root, then members by `op_id` ascending (an image choice, not an identity
claim); `_primary_artist_key` for id-less album/track keys (`name:[artist fold, title fold]`) maps
`name:`+artist fold through the effective map before the artwork lookup; keys themselves unchanged (L1).

11.6 **Per-endpoint DTO delta (frozen).** `ArtistSummary`: `key` = root, `resolved_from`.
`ArtistRankingPage`, `ArtistHeatmap`, `ArtistRecentPage` each gain `artist_key: string` (root) and
`resolved_from: string|null` on every page (items' `key` keep meaning album/track). Cursors pin the
root; an old-alias URL may continue a cursor issued from the same root; any graph change ⇒ 409. The first
page response is authoritative for `replaceRoute`. Fixtures exist per endpoint (M0).

11.7 **Candidate search semantics.** Index fields (materialized): key, kind, mbid, fold, label,
alternate labels (≤5), listens, first/last year; plus `artist_identity_words(word text_pattern_ops,
key)` (btree prefix on each folded word). Matching = whole-name prefix OR any-word prefix; no
trigram/substring (semantics fixed; not a plan choice). Process: fetch ≤200 matching identity rows
ordered by (exact, prefix, word-prefix, listens desc, key), collapse to roots, rank roots by best member
(`matched_alias` = best-ranked matching member), take K; `truncated` = more than K roots OR the 200-row
cap was hit. `listens` in a candidate = sum of member index counts ("credited plays", a multi-credit
listen may be counted twice); the exact distinct figure is only in preview `impact`, computed with
a bounded query (statement_timeout 5 s → 503 `unavailable`). `country`, `genres`, `sample_albums` are
bounded metadata lookups for the ≤20 final rows only (group metadata MBID; sample albums may be `[]`
if they fail the plan budget). Runtime error mapping: merge routes return typed codes via
`editor_auth.error()` JSONResponse (never `HTTPException`, whose handler in `app.py:46-76` rewrites every
code to `invalid_request`). Body read is bounded streaming before parsing (as `routes/editor._passphrase`).
Known-not-committed: 400/401/403/404/409/`busy`/`editor_auth_unavailable`. Ambiguous: `unavailable`,
network error, timeout → §11.1 recovery.

11.8 **Privilege/repair details.** `rebuild-effective` takes the same row lock (3), recomputes, and bumps
`identity_generation` only if the recomputed rows differ from the stored ones; `undo` and `commit` bump
whenever they change state. Downgrade of `0010`: first copy `entity_merge_ops` into
`entity_merge_ops_archive` (kept), then drop functions/tables/column; the supported deploy rollback is
**image rollback without migration downgrade** (old code ignores new tables/column; raw data untouched;
readers show unmerged data; ops preserved). Existing volume: migration runs as `music_writer` and issues
all `GRANT/REVOKE` (test T-M asserts the privilege matrix after upgrade of a pre-0010 dump). Undo and
repair denied to API (T-P).

11.9 **Frontend dependencies.** Provider placed in `client/src/main.tsx` above `App` (inside
`QueryClientProvider`) so `SyncStatus`, merge dialog and any future caller share it. Arbitration: one
pending intent; a second `withEditorAuth/requestUnlock` while open rejects `UnlockBusy`; unmount of the
requester or provider discards the intent (late unlock completion cannot dispatch a cancelled/unmounted
intent). Stacked focus: restore to the element focused at open, even over the merge `<dialog>`.
Re-preview failure after unlock: the merge dialog stays on confirm, Merge disabled, inline error + Retry
preview; no commit. Tests: refresh replays once; merge never replays; cancel ⇒ no request; late unlock
after cancel dispatches nothing; auth_required on replay is final.
**Route/feed interface (M0, frontend-owned):** `navigation.ts` adds `replaceRoute(href)` =
`history.replaceState` **plus** dispatch of `popstate` so `App.tsx:31-43` updates; new
`client/src/app/dataEpoch.ts` exporting `bumpDataEpoch()` / `useDataEpoch()`; `usePagedFeed` resets when
epoch or URL changes, aborts in-flight requests and ignores late responses; epoch is bumped on merge
success (even when the root URL is unchanged), on any 409 and on refresh success; dashboard/chart
queries are invalidated via react-query as today. Tests: same-root refresh, indirect merge, stale
cursor, Back/Forward after replaceRoute. M0 explicit ownership (frontend): `SyncStatus.tsx`,
`main.tsx`/`App.tsx` bootstrap, `navigation.ts`, `usePagedFeed.ts`, `api/errors.ts`.

11.10 **Additional acceptance evidence.** Plans for common-prefix queries (before root dedup), name-only
subviews, 500-member groups, incremental index maintenance, backfill on an existing volume under write
load; lost-response and sync/rebuild interleaving tests are part of the R3 acceptance suite.
**Phase 3 hooks are non-binding design notes.** R5 must freeze before R6 depends on them: action-key
lifecycle when enrichment changes a recording key or album `kid`; component-level cannot-link
semantics; exact override scope when a bridge appears or an override is undone. In §7.3 the sentence
"rejected/ignored" applies to automatic unions; manual unions over a cannot-link are allowed only via the
acknowledged-override path. R4 must not depend on §7.

---------------------------------------------------------------------------------------------------
## 12. Amendments from user decisions (round 2) — normative, overrides §§1–11

### 12.1 Generic, fuzzy/substring identity search (replaces §11.7 matching)
**Generic core.** `application/identity_search.py`: `IdentitySearch.search(entity_type, q, limit<=20,
exclude_group=None) -> SearchResult{items, truncated, mode}` over a generic
`entity_identity_index(entity_type, key, kind, mbid, fold, label, labels[<=5], listens, first_year,
last_year, PRIMARY KEY (entity_type,key))` (renamed from `artist_identity_index`; only `artist` rows in
R3; song/album rows are R5). The merge candidate endpoint is one caller; a future UI search reuses the
service. `entity_identity_words` is dropped.
**Matching/ranking** over `fold` (query folded with the shared FOLD rule, 2–100 chars): rank classes
`exact` > `prefix` > `word_prefix` > `substring` (≥3 chars) > `fuzzy` (`similarity(fold,q) >= 0.3`,
q ≥3 chars, `SET LOCAL pg_trgm.similarity_threshold`) ; within a class: similarity desc, listens desc, key
asc (total order, deterministic). Collapse to group roots after ranking (best-ranked member gives
`matched_alias`, `match`), top-K after collapse; candidate fetch cap 200 pre-collapse; `truncated` as
§11.7. 2-char queries: `exact|prefix|word_prefix` only.
**Index/extension.** GIN `(fold gin_trgm_ops)` + btree `(entity_type, fold text_pattern_ops)`.
Availability evidence (checked on `postgres:17.7-alpine`, the compose image): `pg_trgm` 1.6 is
available, `trusted = true`, and a NOSUPERUSER database owner (the `music_writer` model of
`deploy/init-db.sh`) can `CREATE EXTENSION` into `public`; `music_api` may use its operators/functions
via `USAGE` on `public` (no grants needed). Migration `0010` runs
`DO $$ BEGIN CREATE EXTENSION IF NOT EXISTS pg_trgm; EXCEPTION WHEN insufficient_privilege OR
undefined_file OR feature_not_supported THEN RAISE NOTICE '…'; END $$;` and creates the trigram index
only if the extension exists (second guarded DO); it never fails the migration for a missing extension.
**Degrade.** API computes `search_mode` per request in the same snapshot
(`pg_extension` row + `pg_index.indisvalid` of the trgm index; cached ≤60 s): `fuzzy` (full) or
`prefix` (no extension/index: exact/prefix/word-prefix via the btree plus bounded substring scan only
while `entity_identity_index` ≤200k rows, else prefix only). Response carries `search_mode`; items carry
`match: 'exact'|'prefix'|'word_prefix'|'substring'|'fuzzy'`. Host tool `enable-search` retries
extension+index creation (online `CREATE INDEX CONCURRENTLY`) and `verify` reports the mode. Existing
volumes upgrade via normal migration as `music_writer`; index backfill is batched, outside the
migration's long transaction, resumable (`backfill-index`), and `search_mode` stays `prefix` until done.
**Tests/plan gates:** per-class ranking order, ties, unicode/casefold, 2/3-char thresholds, collapse
after rank, truncation at cap, exclusion of the source group, `similarity` cutoff determinism; with and
without the extension (CI runs both); EXPLAIN on ≥50k identities: index (bitmap) scans for
`LIKE '%q%'`/`%`, no seq scan of `listens`/`listen_artists`, p95 < 80 ms top-20; backfill on a seeded
volume under write load.

### 12.2 Id-less album/track rows follow the canonical artist (replaces L1)
Scope: only artist *identity inside keys*. Titles stay exact-normalized (NFKC/trim/casefold); title-only
or fuzzy title matching never merges anything.
**Artist reference per item** `aref(listen)`: let `P` = the listen's primary credit key
(`listen_artists` position 0: `mbid` else `name:`+fold; for credit-less listens `name:`+fold of
`listens.artist_name`). If `P` is in `entity_effective_map` → `aref = ('g', canonical_key)`; else if
`name:`+fold(`listens.artist_name`) is in the map → `('g', its canonical_key)`; else
`('f', fold(raw artist string))` exactly as today. `aref` is **always a typed pair, never a concatenated
string** (a fold equal to a canonical key must not collide).
**Keys.** Ungrouped id-less keys are unchanged (`name:[artist fold, title fold]`), so output with an empty
map is byte-identical. A grouped id-less key is the **3-element** JSON array
`name:["", <title fold>, <canonical_key>]` (distinct from any 2-element key by shape). All parsers
(`_name_pair`, `_primary_artist_key`, `name_credit_sets`, `song_keys`/`_name_key`) accept both shapes; for the
3-element shape the artist is `canonical_key`. Undo/repair deletes map rows, so every key reverts on the
next read (nothing is stored in keys); test: before-merge, merged and after-undo outputs are
byte-identical to the pre-merge output on artist rankings, dashboard rankings, history/recent credits.
**Existing automatic album rule (`canonical_albums`, `kid_map`, `album_history`, S6).** Kept as the
default; its artist coordinate changes from raw artist fold to `aref` (grouped by the pair
`(aref_kind, aref_value, album fold)`). Consequences, all deterministic: (a) ids whose (aref, album)
agree collapse to ONE canonical id (most plays across the group, tie by smallest id, as today); so two
members' same-title albums with different release-group ids now rank as one album inside the merged
artist; (b) id-less listens of members attach to that canonical id when it exists (`c`/`c2` joins use
`aref`), else get the 3-element key; (c) plays used for the tie-break are summed over the group.
Rows ordered `listens DESC, key ASC` as before; label recovery (`ALBUM_RANKING`/`TRACK_RANKING`) is
unchanged and keyed by the new ranking key. Tracks: only id-less keys change (recording MBIDs never
merge by artist).
**Artwork for grouped id-less keys:** try `artwork_name` for the 3-element key, then the 2-element keys of
group members that are `name:` identities (root first, then `op_id` ascending) + the same title fold;
display-only.
**Performance:** `album_history` already scans all history; the map join must be on the small map only;
plan gate (§6) extended: `rankings/albums` empty map ≤ +5 % vs baseline; 500-member group measured.
**What R5 still owns:** song/album manual merges and their menus/dialog; action-key eligibility; host
separations and cannot-link constraints; precedence separation > manual > automatic including blocking
the automatic collapse in (a) (artist-merge-induced groupings are classified **automatic-derived**, never
manual, so an R5 separation can veto them); override scope/undo for song/album records; enrichment
changing a recording key or `kid`; album/song-level display identity; any matching beyond exact title
+ canonical artist; MBID-bearing albums with different titles.
**Tests:** id-less album/track of member X and root R same title → one row (both directions, name→mbid,
mbid→name, chain, 500 cap); same title different unrelated artist never merges; title differing
(case/whitespace/NFKC) merges, otherwise not; no title-only merge; kid tie-break determinism with equal
plays; `canonical_albums` byte-parity when map empty; undo restores; minutes mode; recent/history
`song_keys` parity with ranking keys.

### 12.3 Display identity chosen at merge time (independent of canonical key)
User picks which side supplies the **displayed name** and the **displayed image**; the canonical key/URL
is always the target. Fields: `display_name_from`, `display_image_from` ∈ `source|target`, default
`target`, per op.
**Storage.** Columns on `entity_merge_ops` (§3.1). `entity_effective_map` gains `display_name_key text`,
`display_image_key text` (member keys) beside `canonical_label` (= label of `display_name_key`'s
identity, stored at rebuild from `entity_identity_index.label`).
**Effective holder per group (deterministic, recomputed from active ops only):** for each node `t`,
`H(t)=t`; apply active ops targeting `t` in `op_id` ascending: if the op's `display_X_from='source'` then
`H_X(t)=H_X(source)` else unchanged (latest explicit choice wins; ops targeting a source precede that
source's own op, so recursion is well-founded). Root's `H_name`/`H_image` populate the map columns for
every member. Undo recomputes from remaining active ops (restores the previous display). Rebuild/repair
use the same function; labels refresh on every recompute (documented drift otherwise).
**Reads.** All canonical labels = `canonical_label`. Images: `resolve_artwork` order = `display_image_key`
own artwork → then fallback chain root → members by `op_id` ascending (Q8) → existing
`artist_cover_fallbacks`. Affects `ArtistSummary.image_url`, artist ranking/country-artist items, and
song cover fallback. Keys, URLs, ordering never depend on display choice.
**Preview.** `MergeIdentity` gains `image_url: string|null`; `MergePreview` gains
`display_defaults: {name_from:'target', image_from:'target'}` (informational; choice is a commit
parameter, **not** bound into `preview_token`).
**Commit.** Body fields per §4.3; invalid enum → 400; the §11.1 idempotency digest becomes
`sha256("v2\0artist\0" + len:source + len:target + name_from + "\0" + image_from)` (replay with
different display choices → 409 `idempotency_conflict`); response/`MergeResult` add
`display_name_from`, `display_image_from` and `display_name_key`, `display_image_key`.
**Dialog (R4).** Confirm step has two fieldset radio groups: "Show name from" and "Show image from",
each with Target (default) / Source, each option showing the candidate's actual name or image (from the
preview identities); an option whose identity has no image is shown as "No image" (selectable; fallback
chain applies). Defaults reset on every new preview; choices survive re-auth re-preview (§4.4) because
they are user input; the explicit confirm click still sends them.
**Tests:** default target/target; each of the 4 combinations; source image when target has none and the
reverse; chain A→B(name from A)→C(target) and A→B→C(name from source); other ops' choices
unaffected; undo of the middle/last op restores prior display deterministically; replay mismatch;
DTO parity in summary, rankings, country panel, credits, history; canonical keys/URLs unchanged
across all choices; dialog keyboard/focus and accessible names.

### 12.4 Frozen interface list (final; as amended by §12.5; changes need a contract amendment)
HTTP: `GET /api/merges/artists/candidates` (§4.1,§12.1), `GET /api/merges/artists/preview` (§4.2,§11.3,
§12.3), `POST /api/merges/artists` (§4.3,§11.1,§12.3); error codes §4.3; no undo route.
DTOs (`schemas/merge.py`, `extra=forbid`): `MergeIdentity`, `MergePreview`, `MergeResult`, candidates
`{items, truncated, search_mode, mapping_version}`; additive: `ArtistSummary.resolved_from`,
`artist_key`+`resolved_from` on ranking/heatmap/recent pages (§11.6), generation string `i:e:m` (§3.5).
Keys: 2-element and 3-element id-less `name:` forms (§12.2), `aref` pair rule.
SQL: tables `entity_merge_ops`, `entity_effective_map`, `entity_identity_index`, column
`data_generation.identity_generation`; functions `entity_merge_commit(p_source text, p_target text,
p_idem uuid, p_expected_version bigint, p_token_ok boolean, p_name_from text, p_image_from text)`,
`entity_merge_undo(op_id, reason)`, `entity_effective_rebuild(type)`; grants per §5/§11.8.
Host tool `artist_merge_tool {list|undo|verify|rebuild-effective|enable-search|backfill-index}`.
Client: `useEditorAuth()` → `{requestUnlock, withEditorAuth}`, `AuthRequiredError`, `UnlockCancelled`,
`UnlockBusy` (§8.1,§11.9); `api/merge.ts` (`searchMergeCandidates`, `previewMerge`, `commitMerge` with
`displayNameFrom`/`displayImageFrom`); `replaceRoute`, `bumpDataEpoch/useDataEpoch`; copy
"Unlock and continue". Fixtures dir `contracts/fixtures/entity-merge/*.json` (M0, incl. 3-element keys
and display-choice variants).

### 12.5 Delta-review corrections (normative; overrides §12.1–12.4 where they conflict)

**12.5.1 `aref` precedence (replaces the §12.2 rule).** One vote per (listen, coordinate), de-duplicated
per (listen, aref, album fold) before pooling. Legacy dual coordinates stay: coordinate A = raw listen
artist string, coordinate B = primary credit (`listen_artists` position 0), exactly as
`statistics_queries.py:149-214` uses them. An artist reference is **grouped** only through the
coordinate's own identity: B → its key `P` (mbid, else `name:`+fold) if `P` is in the map, giving
`('g', canonical_key)`; A → `name:`+fold(raw string) if that key is in the map **and the listen has no
usable primary identity** (no `listen_artists` rows, or position-0 fold empty). A usable primary identity
that is NOT in the map (unmapped MBID, unrelated name) is never overridden by the raw string: the
coordinate stays `('f', fold)`. Composite raw strings ("A feat. B") are only ever matched as a literal
name key. Everything else is `('f', fold)` as today ⇒ ungrouped listens use the unchanged legacy
computation (empty-map parity per endpoint). Fixtures required: conflicting mapped roots, unmapped
primary MBID with raw string in a group, composite raw names, credit-less listens.

**12.5.2 Scoped remapping (no global propagation).** The legacy `kid_map` stays as is for every listen not in
a grouped bucket. Grouped buckets use a second tier keyed by `(agrp, album fold)` (agrp = canonical
key): canonical id = most plays pooled over the group (one vote per listen per bucket), ties by
smallest id; it applies only to listens whose OWN coordinate resolves to that grouped bucket. A `kid`
reused under an unrelated artist or different title keeps its legacy mapping. Tests: reused kid across
buckets, winner changes when counts are pooled, double-alias listen counted once.

**12.5.3 One key codec and one projection.** `identity_keys.py` (R3) is the only place that encodes/
decodes `NameKey = Pair(artist_fold, title_fold) | Grouped(canonical_key, title_fold)` (2-/3-element
JSON); callers never string-parse keys. A shared snapshot-local SQL fragment `ranking_key_projection`
produces the ranking key per listen (including `kid_map`/grouped tier and blank-title rules) and is used by
dashboard rankings, artist rankings and by credit lookup for **grouped** keys (membership = listens whose
projected key equals the requested key, so id-less listens that attached to an id are excluded).
Legacy 2-element/MBID credit lookup keeps today's logic. **Intentional endpoint differences (frozen):**
history/recent artwork keys (`song_keys`/`_name_key`) keep their documented "no canonical-album merge"
behavior and blank-title → no key; they only gain the Grouped form when the artist is grouped and there
is no id. Parity is checked per endpoint against its **own** pre-merge baseline, comparing responses
with `generation`/`mapping_version` fields normalized (they advance); not literal byte equality.

**12.5.4 Artwork fallback for grouped id-less keys.** Candidate legacy keys are derived from the
contributing listens, not from group members: distinct 2-element keys
`name:[fold(raw artist string), title fold]` of listens projecting to the grouped key (≤50, ordered by
plays desc then key), tried in that order against `artwork_name`; then the §11.5/§12.3 chain.

**12.5.5 Search (replaces §12.1 storage/degrade details).** Restore `entity_identity_words(entity_type,
word text_pattern_ops, key)` (btree) as the always-on token path: exact, prefix and word-prefix never
depend on `pg_trgm`. `pg_trgm` adds only `substring` and `fuzzy`. Mode `prefix` therefore means exactly
exact/prefix/word_prefix (no substring scan in degraded mode; the ≤200k scan is removed). Degraded
tie-break: class, listens desc, key. SQL excludes the source group **before** any cap; per root at most 3
alias rows enter the cap (`row_number() OVER (PARTITION BY root)`), cap 200 rows; an underfilled top-K
with `truncated=true` is acceptable. Plan gate runs the real combined query as `music_api` with common 2-
and 3-char terms and an alias-heavy group, in both modes.

**12.5.6 Readiness protocol.** Singleton `entity_search_state(entity_type PK, index_ready bool,
trgm_ready bool, backfill_cursor text, updated_at)` (`music_api` SELECT). Migration `0010` creates tables
and the btree/words indexes, attempts the guarded `CREATE EXTENSION`, and does **not** build the GIN index
(no long lock in the migration). Dual-write: from `0010` on, sync/rebuild upsert index+words inline
(idempotent). `backfill-index` runs keyset batches, each its own transaction, resumable via
`backfill_cursor`; it only sets `index_ready=true` after `verify` (counts + parity with the key domain)
passes. `enable-search` drops an invalid leftover index (`NOT indisvalid`), runs `CREATE INDEX
CONCURRENTLY`, checks extension schema is searchable, `has_table_privilege('music_api', index table,
'SELECT')`, then sets `trgm_ready`. Per request the API reads the state row in its snapshot (no cache):
mode `fuzzy` iff both ready, `prefix` iff `index_ready` only, else candidates return **503
`search_unavailable`** (known-not-committed; the artist page itself is unaffected). While `index_ready` is
false, preview and commit existence checks use a keyed `EXISTS` probe on `listen_artists`/`listens`
instead of the index. Tests: interrupted backfill, resume, invalid index retry, writes during backfill,
restored volume (pre-0010 dump), missing extension, privilege check.

**12.5.7 Replay stores holders; canonical request.** `entity_merge_ops` also persists commit-time
`display_name_key` and `display_image_key` (the resulting holders), returned verbatim on replay,
independent of later map changes. Omitted display choices are normalized to `target` **before** hashing.
Digest = sha256 over `"v2"` and fields `artist, source, target, name_from, image_from`, each encoded as
`<decimal utf8 byte length>:<bytes>` concatenated. **Check result** freezes the entire submitted body
(keys, token, display choices, idempotency key) in memory and re-POSTs it unchanged; no re-preview.
A 401 during Check result opens the shared prompt; after unlock the dialog returns to "Could not confirm
the result" and the user clicks **Check result** again (never auto-submitted). Because replay lookup
precedes token checks (§11.1), a landed op is returned even with an expired token; if it had not landed
and the token is stale the server answers 409 `stale_preview` and the dialog moves to a fresh preview with
a new explicit confirm.

**12.5.8 DTO and display semantics.** Separate DTOs: `MergeCandidate` (key,label,kind,mbid,listens,
alternate_labels,matched_alias,match,country,genres,sample_albums,first_year,last_year,group_size,
image_url), `MergeIdentity` (same minus `match`/`matched_alias`; plus `members[<=10]`, `is_canonical`,
`image_source: 'own'|'fallback'|'none'`), `MergeCandidatesResponse {items, truncated, search_mode:
'fuzzy'|'prefix', mapping_version}`, `MergePreview`, `MergeResult`. `image_url` shows the identity's
**effective** image (its group's current image holder, or the fallback) and `image_source` distinguishes
own artwork from fallback or none. Display semantics: choosing `target` **preserves the target group's
current holder** (even if an earlier merge selected another member); `source` takes the source group's
current holder; the §12.3 recursion (`H_X(t)=H_X(source)` only for `source`) is correct under the serialized
root-only commit invariant, which the repair command asserts; fixtures cover sibling ordering and undo.
"ids stay as-is" means stored ids; emitted album ranking ids/keys may change (§12.2), and every
artist-merge-induced regrouping is classified **automatic-derived** so an R5 separation can veto it.
