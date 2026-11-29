# Song/album merge: query plans and perf evidence

Scope: Phase 3 (migration 0011). Numbers are from a disposable `postgres:17.7-alpine` container on a
shared dev host with synthetic data only (never md-live). They are smoke evidence, not a benchmark.

## Empty rule set (default)

`statistics_queries.common_text(flags)` returns the Phase 2 SQL text unchanged when neither
`entity_effective_map` (song/album) nor `entity_separation_rules` has rows. No CTE or join is added,
so ranking cost equals baseline by construction. Output parity with main `5e6832e` is asserted by
`tests/integration/test_item_readers.py` (differences: the additive `action` field only).

Timing (same host, same container, separate DBs, 10 interleaved runs, 100,030 listens, cold, all-time,
medians in ms, `test_representative_cold_alltime_and_health_load` extended with tracks/artists evolution):

| family | main 5e6832e | HEAD | delta |
| --- | --- | --- | --- |
| rankings/artists | 4642.8 | 4634.1 | -0.2% |
| rankings/albums | 4272.8 | 4295.5 | +0.5% |
| rankings/tracks | 3603.9 | 3593.8 | -0.3% |
| evolution/artists | 3844.0 | 3805.1 | -1.0% |
| pies/genres | 4472.1 | 4440.8 | -0.7% |
| evolution/genres | 7302.0 | 7249.0 | -0.7% |
| heatmap | 2401.4 | 2382.5 | -0.8% |
| health | 4311.4 | 4247.2 | -1.5% |

Gate (<= +2%) passes. A first 5-run batch showed rankings/albums +2.4% at the median with overlapping
ranges; 10 runs with the order swapped give +0.5% (mean +0.9%): run-to-run noise.

## Writers (sync hooks)

The projection writer reuses the reader statement (`COMMON_MAPPED`) scoped to the touched listens. The
planner assumes ~10k selected rows, so hash joins scanned all of `listen_artists` per batch; the
incremental path sets `enable_hashjoin = off` (transaction-local, restored) and joins the position-0
credit with a `LATERAL ... LIMIT 1` probe (10 listens: 1000+ ms -> 400 ms, 1000 listens: 15 s -> 4 s).
Batches touching more than `FULL_THRESHOLD` (3000) atoms no longer run a full refresh per batch: they
clear `projection_ready` and the sync worker runs `ensure_fresh` once per run (readers use the manual
map only, and candidates answer `search_unavailable`, until then).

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

The table above is the first measurement (p95 147.7 ms, worst case 163.5 ms). `rows0` re-joined
`entity_row_projection` although `rows00` already carries it (`unresolved` is that join's NULL test);
removing the join leaves results identical and gives **p50 10.4 ms, p95 114-120 ms, max 128-130 ms**
(`title 9`, `scope=all`, ~11k matching atoms: 164 -> ~120 ms). The remaining cost is the per-root
window over every match before the 200-row cap. **Superseded by the per-branch window**: each match
branch now applies liveness, scope and source-group exclusion and then stops at `BRANCH_WINDOW` (1000)
rows, setting `truncated` when it overflows. Measured at 200k atoms: p95 22.5 ms, max 36.9 ms
(`title 9`/`scope=all` 18 ms median, was ~120), and a prefix matching ALL 200k atoms 28-30 ms (it was
above the 2 s statement timeout before). Trade-off: in an overflowing branch the retained rows are the
index's first rows, not the most listened; `truncated=true` tells the UI to refine the query.

Fuzzy mode (pg_trgm GIN index `ix_entity_identity_index_fold_trgm`, 200k folds, created by
`enable-search`): the plan uses bitmap index scans only, with no seq scan of `entity_identity_index`
(asserted in `test_item_perf_gate.py`, `MD_PERF=1`); measured 3.5-38 ms. The synthetic titles share
trigrams heavily (`title N wordM`), so real titles are expected to be at least as selective, but this is
not measured.
`tests/integration/test_item_index_projection.py` asserts the prefix-mode plans never touch
`listens` / `listen_artists`.

## Not measured

- Fuzzy mode on real (non-synthetic) title distributions.
- Multi-user write contention beyond the serialized-writer tests.

## Rows visited vs emitted (D4, 200k atoms, EXPLAIN ANALYZE BUFFERS)

`BRANCH_WINDOW` bounds rows emitted, not rows visited. Measured (`MD_PERF=1`, test_item_perf_gate):

| case | exec | note |
| --- | --- | --- |
| scope=artist, ~40 qualifying atoms, broad prefix | 10 ms | planner drives from the `artist_keys` GIN (1.2k buffers) |
| same, no exclusion | 10 ms | |
| alias-heavy: 200 source-group atoms match the query | 25 ms | exclusion is a hash anti join over the group; ~2000 rows removed by filter |

Contract (§16.4): per-branch output cap, 2 s statement timeout, and these measured plan results for the tested workloads. It is not a visited-row bound.
