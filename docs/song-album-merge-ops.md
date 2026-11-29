# Song / album merge and separation — operations

Contract: `contracts/entity-merge-songs-albums.md` (§16 amendments override §§1-15), built on
`contracts/entity-merge.md` and `docs/artist-merge-ops.md`. Migration `0011`. Merges and separations
are **read-time** identity rules; listens are never rewritten. Durable record: `entity_merge_ops`
(`kind` = `merge` | `separation`) plus `entity_merge_overrides` (separations a merge acknowledged).
`entity_effective_map`, `entity_separation_rules`, `entity_row_projection` are derived caches.
Precedence: host separation > manual merge > automatic grouping.

## Host tool

Writer credentials, never the `api` service:

```
docker compose run --rm worker python -m music_dashboard.presentation.entity_merge_tool <command>
```

| command | purpose |
| --- | --- |
| `find --type song\|album Q [--artist KEY] [--limit N]` | list atoms (id, title, artists, year, plays, row key) to pick separation endpoints |
| `show --type T KEY` | row key, members, atoms, active ops, dormancy |
| `separate --type T ATOM_A ATOM_B --reason R [--undo-conflicting]` | create a separation (idempotent per unordered pair; both atoms live) |
| `list [--type T] [--kind K] [--status S] [--dormant]` | ops with `overrides=`, `dormant`, `violation=` flags |
| `undo OP_ID [--reason R]` | undo a merge or a separation (rebuilds map and rules, bumps generation) |
| `verify [--type T] [--separations]` | map + rules vs `entity_merge_ops`; `--separations` adds the I-OVR check; always reports dormant ops |
| `rebuild-effective --type T` | repair map + rules; bumps generation only if rows differ |
| `enable-search [--type T]` | `pg_trgm` + trigram index, sets `trgm_ready` |
| `backfill-index --type song\|album\|artist [--restart] [--batch-size N] [--max-batches N]` | resumable index backfill |
| `refresh-projection --type song\|album` | refresh `entity_row_projection`, apply rules, set `projection_ready` |

`--type artist` delegates to `artist_merge_tool`, which keeps working unchanged.

Exit codes: `0` ok · `1` error/usage · `2` drift or failed verification (incl. I-OVR violation) ·
`3` undo of an already-undone op · `4` `separate` conflicts with active merges · `5` atom not found / not live.
DB error codes: `MD404 atom_not_found` (5), `MD404 operation_not_found` (1), `MD409 conflicts_with_merges`
(DETAIL = op ids, 4), `MD400 invalid_request` (1).

## Upgrade / deploy order

1. Back up the volume. 2. `alembic upgrade head` (0011 is additive; no rules ⇒ readers use the Phase 2 SQL
unchanged). 3. Deploy the API/worker image. 4. `backfill-index --type song`, then `--type album` (repeat until
"Index ready"). 5. `refresh-projection --type song`, then `--type album` (sets `projection_ready`; until then
song/album candidate search/commit answer 503 `search_unavailable` and readers use the manual map only).
6. `enable-search` (optional, privileged for `CREATE EXTENSION`). 7. `verify --separations`.

Artist merges/undo set `projection_ready=false` for song+album (id-less keys move): rerun
`refresh-projection` for both types afterwards.

## Separate / unseparate

* Find endpoints: `find --type album "homework" --artist "daft punk"`; copy the two atom ids.
* `separate --type album A B --reason "different releases"`. Exit 4 means A and B already share an active
  manual group: the output lists the op ids on the forest path. `--undo-conflicting` undoes exactly those ops
  in the same transaction (listed first), then creates the separation.
* Unseparate: `undo SEP_OP_ID --reason "..."`. Undoing a *merge* that had overridden a separation leaves the
  separation in force.
* Idempotent: repeating `separate` for the same pair changes nothing and does not bump the generation.

## Dormant ops

An active op whose source key or root key has no live listens is dormant: invisible, kept, never auto-undone;
it applies again if the key becomes live. `list --dormant` and `verify` report them with the reason.

## L-P3-1 violations

A later data change (new atom joins a manual group, artist merge/undo) can put separated atoms into one manual
group without acknowledgement. Detected, not healed: `list` shows `violation=SEP_IDS` on the op and
`verify --separations` prints `I-OVR: violation op N (separations ...)` and exits 2 (requires a fresh projection).
Remedy: `undo N`, or re-merge with an explicit acknowledgement (new op) after undoing the old one.

## Rollback

**Supported: image rollback without downgrade.** Redeploy the previous image, keep migration 0011: old code
ignores the new tables/columns. To stop song/album rules taking effect, `undo` every active song/album op.

**Exceptional: `alembic downgrade 0010`.** Destructive. It first copies song/album/separation ops into
`entity_merge_ops_archive_0011` and the override links into `entity_merge_overrides_archive`, then deletes them
and drops the new tables/functions. NOTE: these names differ from the contract text (which says
`entity_merge_ops_archive`; that name belongs to the 0010 downgrade). If either 0011 archive already exists the
downgrade FAILS CLOSED; move or drop it deliberately. Neither archive is readable by `music_api`. Back up first.

## Performance gates

| gate | budget | evidence |
| --- | --- | --- |
| song/album backfill (per 2000-key batch) | _not measured at scale_ | not measured (only synthetic small sets) |
| `refresh-projection` full run | _not measured at scale_ | ~0.02 s on a 10-listen DB with JIT off; 100k-listen timing NOT measured |
| `separate` / `undo` transaction | _not measured at scale_ | functional only |
| `verify --separations` | _not measured at scale_ | functional only |
| reader overhead, empty rule set | 0 (baseline SQL text unchanged) | parity test vs main `5e6832e` (additive `action` only); +2% gate not timed |
| candidates p95 at 200k atoms | < 150 ms | 147.7 ms (synthetic, see query-plans doc); worst case 163 ms |

## Grants matrix

| object | `music_api` | `music_writer` |
| --- | --- | --- |
| `entity_item_merge_commit(...)` | EXECUTE | EXECUTE |
| `entity_separate`, `entity_merge_undo`, `entity_effective_repair/rebuild/compute`, `entity_projection_apply`, `entity_group_atoms`, `entity_key_live`, `md_item_*` | none | EXECUTE |
| `entity_separation_rules`, `entity_row_projection`, `entity_bucket_primary` | SELECT | SELECT/INSERT/UPDATE/DELETE |
| `entity_merge_overrides`, `entity_merge_ops` | none | SELECT/INSERT/UPDATE/DELETE |
| `entity_merge_ops_archive_0011`, `entity_merge_overrides_archive` | none | (created by downgrade) |
