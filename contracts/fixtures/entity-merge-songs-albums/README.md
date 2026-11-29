# song/album merge fixtures (M0)

Contract: `contracts/entity-merge-songs-albums.md` (extends `contracts/entity-merge.md`; artist fixtures in
`../entity-merge/` are untouched). Same file format as there: `{"note"?, "status", "headers", "body"}`; merge routes
carry `Cache-Control: no-store`; reader fixtures are the new `action` fields in context. Keys: artist
`056e4f3e-d505-4dad-8ec1-d04f521cbb56` (Daft Punk); songs `0b4bf6ef-…` (album version, root) and `7c1f9d52-…` (radio edit,
source); albums `9d7f3c20-…` (Discovery), `a1b2c3d4-…`/`b2c3d4e5-…` (two release groups "Alive 2007", host separation 5).
Tokens are placeholders. Existing artist error fixtures (`error_auth_required`, `error_stale_preview`, `error_cycle`,
`error_busy`, `error_unavailable`, …) apply unchanged to song/album routes.

| file | covers |
|---|---|
| `action_tracks_ranking`, `action_albums_ranking` | dashboard rows: all `ItemAction` variants (§3) |
| `action_artist_rankings_tracks`, `action_artist_recent`, `action_history_page` | artist-page/history/recent carriers (§3.2) |
| `tracks_ranking_merged_row` | merged group row (summed listens, holder label, root mbid) |
| `catalog_unavailable_reasons` | normative unavailable texts + client fallback text |
| `credits_merged_group` | artist-credits for member keys (§8.6) |
| `songs_candidates`, `songs_candidates_all`, `songs_candidates_empty`, `albums_candidates` | candidate search, scope artist/all, prefix mode |
| `songs_preview`, `songs_preview_cross_artist`, `albums_preview`, `albums_preview_separation_conflict` | preview incl. warnings and override_required |
| `songs_commit_created/replay`, `albums_commit_created_override/replay` | commit 201/200 incl. overrides + holders |
| `error_separation_conflict`, `error_source_unavailable`, `error_song_not_found`, `error_album_not_found`, `error_search_unavailable`, `error_override_mismatch` | new/extended error bodies |
| `semantics_vectors.json` | §5.5 shared vectors for the reference implementation (not an HTTP response) |
| `host_tool_list.txt`, `host_separate_conflict.txt`, `host_verify.txt` | normative host tool output samples (§6.8) |
