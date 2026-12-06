# Genre pages contract

Spec: `~/.local/share/agent-specs/music-dashboard/genre-pages.md`. DTOs: `schemas/history.py` (`Genre*`), `schemas/merge.py` (`GenreRef`). Aggregate-only: no event-feed switch; fixture mode answers 503. All responses `Cache-Control: no-store`.

## HTTP
- `GET /api/genres/{genre_key}` -> GenreSummary. `genre_key` is a genre MBID (UUID). 400 malformed, 404 unknown genre, 503 unavailable.
- `GET /api/genres/{genre_key}/rankings/artists` -> GenreArtistsPage (items: GenreArtistItem).
- `GET /api/genres/{genre_key}/rankings/tracks` -> GenreTracksPage (items: ArtistRankedItem, same as artist page tracks; credits come from `/api/artist-credits`).
- `GET /api/genres/{genre_key}/heatmap` -> GenreHeatmap; `year`, `tz` and `metric` behave like the artist heatmap.
- Feeds take `limit` (default 50, max 100), `cursor` (opaque, 409 when stale) and `metric=listens|minutes`.

## Semantics
- A play counts for a genre by the dashboard ranking rule: the first nonempty tag level (recording, release group, artist) is chosen across all genres, then distinct `(listen, genre)` pairs are filtered to the requested genre. Zero and negative votes count. Repeated plays count separately.
- Summary total, tracks and heatmap use only counted plays.
- Artists: artists credited on counted plays first (by `listens` desc, key asc). Then directly tagged artists with no counted play, `listens: 0`, `tagged_only: true`, ordered by votes desc then label, key. Matching-play artists precede tagged-only ones on every page. Co-credited artists each get credit, so artist rows need not sum to `total_listens`.
- A known genre with no plays and no tagged artists returns 200 with empty items.
- `genre_refs` on ArtistSummary, MergeCandidate and MergeIdentity: same order as `genres`, which is unchanged.
