# Song/album merge: query plans and perf evidence

Scope: Phase 3 (migration 0011). Numbers are from a disposable `postgres:17.7-alpine` container on a
shared dev host with synthetic data only (never md-live). They are smoke evidence, not a benchmark.

## Empty rule set (default)

`statistics_queries.common_text(flags)` returns the Phase 2 SQL text unchanged when neither
`entity_effective_map` (song/album) nor `entity_separation_rules` has rows. No CTE or join is added,
so ranking cost equals baseline by construction. Output parity with main `5e6832e` is asserted by
`tests/integration/test_item_readers.py` (differences: the additive `action` field only).
The +2% timing gate was **not measured**.

## Candidates (`IdentitySearch.search_items_in`)

Dataset: 200,000 song atoms in `entity_identity_index`, matching words (field 0) and
`entity_row_projection` rows, `ANALYZE`d (`tests/integration/test_item_perf_gate.py`, `MD_PERF=1`).
120 calls as the API role, 4 queries x scope artist/all.

| query | scope | median | max |
|---|---|---|---|
| `artist 77 title` | all | 2.8 ms | 3.6 ms |
| `title 1234` | all / artist | 5.3 / 4.7 ms | 11.4 / 33.9 ms |
| `word42` | all / artist | 44.9 / 11.2 ms | 56.5 / 17.1 ms |
| `title 9` | artist | 16.4 ms | 20.9 ms |
| `title 9` | all | 147.6 ms | 163.5 ms |

Overall p50 10.7 ms, **p95 147.7 ms** (gate 150 ms), max 163.5 ms. The only slow case is a prefix that
matches ~11k atoms with `scope=all`: the rank-by-listens sort runs over every match before the
200-row cap. Real queries are far more selective. No gate headroom on that worst case; a future
mitigation is a bounded first pass (cap before the projection join) or a partial index per class.
`tests/integration/test_item_index_projection.py` asserts the prefix-mode plans never touch
`listens` / `listen_artists` (fuzzy mode is not plan-checked).

## Not measured

- 100k-listen cold timing vs baseline on the same host.
- Writer overhead of the sync hooks at production batch size.
- `entity_projection_apply` on a large cluster set.
