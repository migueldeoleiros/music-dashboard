# Artist merge — query plans and performance

## Statistics readers

The statistics SQL has two texts (`statistics_queries.py`):

* `COMMON` — the pre-merge statement. Used whenever `entity_effective_map` is empty, so the
  empty-map path has identical results and cost.
* `COMMON_MAPPED` — routes credits through `entity_effective_map` and gives id-less album/track
  rows the 3-element canonical key (scoped second tier `gv_*` over all history only when the
  window contains a grouped listen).

Mapped statements set `enable_mergejoin = off` (transaction-local): CTE row estimates are guesses
and otherwise yield merge joins planned for billions of rows. All chart statements set `jit = off`
(JIT compile time dominated them on 100k listens).

Load test `tests/integration/test_statistics.py::test_representative_cold_alltime_and_health_load`
runs both modes on 100,030 listens (ms, cold, all-time):

| family | empty map | every listen grouped |
| --- | --- | --- |
| rankings/artists | ~4600 | ~2500 |
| rankings/albums | ~4200 | ~3750 |
| pies/genres | ~4400 | ~3350 |
| evolution/genres | ~7300 | ~5700 |
| heatmap | ~2450 | ~1800 |

Empty-map numbers are unchanged from the baseline (same SQL) on this machine.

## Identity search

`tests/integration/test_merge_query_plan.py` seeds 60,000 identities plus a ~400-member group.
For every probe term, in btree-only and `pg_trgm` modes, the plan has no `listens` /
`listen_artists` scan and no seq scan. p95 of `ArtistMerge.candidates` (top 20, 25 runs):

| term | prefix (ms) | fuzzy (ms) |
| --- | --- | --- |
| `da` | 85 | 114 |
| `the` | 44 | 81 |
| `ab` | 49 | 61 |
| `mus` | 83 | 152 |
| `daft` | 45 | 99 |
| alias-heavy group | 13 | 20 |

The test asserts worst-case p95 < 1.5 s; run with `-s` for the report.
