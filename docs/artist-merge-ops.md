# Artist merge — operations

Contract: `contracts/entity-merge.md`. Merges are **read-time identity groups**: raw listens are
never rewritten. The durable record is `entity_merge_ops`; `entity_effective_map` is a derived
cache that can always be rebuilt from it.

## Host tool

Run on the host (writer credentials), not through the API:

```
python -m music_dashboard.presentation.artist_merge_tool <command>
```

| command | purpose |
| --- | --- |
| `list` | active and undone operations |
| `undo <op>` | undo an operation (the API has no undo route by design) |
| `verify` | recompute the effective map from the op log and compare; exit 2 on drift |
| `rebuild-effective` | rewrite `entity_effective_map` from `entity_merge_ops` |
| `enable-search` | create the identity-search extension/indexes (`pg_trgm`, needs a privileged role) |
| `backfill-index [--restart] [--batch-size N] [--max-batches N]` | build `entity_identity_index` in resumable batches; exit 2 if verification fails |

## Identity index and search

`entity_identity_index` / `entity_identity_words` back candidate search. Sync and rebuild maintain
them (delta under a shared advisory lock; backfill and rebuild exact under an exclusive lock).
While `index_ready` is false, candidate search returns 503 `search_unavailable` (the artist page is
unaffected); preview and commit do not need the index and check existence with keyed probes on
`listen_artists`/`listens`. Without `pg_trgm` (`trgm_ready` false) search runs in `prefix` mode
(exact/prefix/word-prefix only; no substring/fuzzy). Backfill is interruptible: its cursor lives in `entity_search_state`;
re-run the command to resume, `--restart` to start over.

## Upgrade runbook

1. Back up the volume. 2. `alembic upgrade head` (0010 is additive; empty map = legacy behaviour
everywhere). 3. Start the API. 4. `enable-search` (optional, host). 5. `backfill-index` until it
reports done. 6. `verify`.

## Rollback

**Supported path: image-only rollback.** Redeploy the previous image and leave migration 0010 in
place. Old code ignores the new tables and column, so no data is lost and merge records are kept.
To stop merges taking effect without rolling back, undo all active operations (`undo <op>`).

**Exceptional: `alembic downgrade 0009`.** Destructive: it drops the merge, map and index tables and
`data_generation.identity_generation`. It first copies `entity_merge_ops` to
`entity_merge_ops_archive` (not readable by `music_api`). If that archive already exists the
downgrade FAILS CLOSED and changes nothing; move or drop the old archive deliberately and retry.
Back up the volume first.

## Privileges

`music_api`: SELECT on the map/index/words/search-state tables and `data_generation`, EXECUTE on
`entity_merge_commit` only. No grant on `entity_merge_ops`; undo is host-only.
