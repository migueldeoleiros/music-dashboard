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
Until backfill finishes, `entity_search_state.index_ready` is false and commits/search report
`index_building` (HTTP 503). Without `pg_trgm` (`trgm_ready` false) search falls back to
prefix/word matching only. Backfill is interruptible: its cursor lives in `entity_search_state`;
re-run the command to resume, `--restart` to start over.

## Upgrade runbook

1. Back up the volume. 2. `alembic upgrade head` (0010 is additive; empty map = legacy behaviour
everywhere). 3. Start the API. 4. `enable-search` (optional, host). 5. `backfill-index` until it
reports done. 6. `verify`.

## Rollback

Downgrade 0010 archives `entity_merge_ops` into `entity_merge_ops_archive`; dashboards return to
raw-identity behaviour. To disable merges without downgrading, undo all active ops.

## Privileges

`music_api`: SELECT on the map/index/words/search-state tables and `data_generation`, EXECUTE on
`entity_merge_commit` only. No grant on `entity_merge_ops`; undo is host-only.
