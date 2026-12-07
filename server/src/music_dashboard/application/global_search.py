# ruff: noqa: E501
"""Public library search across tracks, albums, artists and genres (one ranked list).

Reuses `IdentitySearch` (same normalization, escaping, rank classes and fuzzy threshold as the merge
candidates). Every source is ordered by (class, sub, similarity desc, matched-member listens desc, key)
and already collapsed to canonical roots, so its top `limit` rows are all the merged list can use:
merging the per-source lists with the same tuple (plus a fixed type order, then key) gives the exact
global top `limit`. Not-ready or prefix-only sources raise `SearchUnavailable` (never partial results).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import Connection, Engine, String, bindparam, text

from music_dashboard.application.identity_search import (
    CLASSES,
    SIMILARITY,
    IdentitySearch,
    SearchUnavailable,
    escape_like,
    normalize_query,
    search_mode,
)
from music_dashboard.domain.identity_keys import fold

SearchType = Literal["track", "album", "artist", "genre"]
TYPE_ORDER = {"artist": 0, "track": 1, "album": 2, "genre": 3}
CLASS_RANK = {name: rank for rank, name in CLASSES.items()}
_WORDS = re.compile(r"[\W_]+")

_GENRES_SQL = """
SELECT g.genre_mbid::text AS key, g.name, %s AS sim
  FROM genres g
 WHERE (lower(g.name) LIKE :qs %s)
   AND EXISTS (SELECT 1 FROM entity_genres e WHERE e.genre_mbid = g.genre_mbid)"""


@dataclass(frozen=True)
class SearchItem:
    type: SearchType
    key: str
    label: str
    artists: list[str]
    matched_alias: str | None


class InvalidQuery(ValueError):
    pass


def _genre_class(name_fold: str, q: str, long_query: bool, sim: float) -> int | None:
    if name_fold == q:
        return 1
    if name_fold.startswith(q):
        return 2
    if any(w.startswith(q) for w in _WORDS.split(name_fold) if w):
        return 3
    if long_query and q in name_fold:
        return 4
    if long_query and sim >= SIMILARITY:
        return 5
    return None


def _genres(
    c: Connection, q: str, long_query: bool, limit: int
) -> list[tuple[int, int, float, int, int, str, str]]:
    sql = _GENRES_SQL % (
        ("similarity(lower(g.name), :q)", "OR lower(g.name) % :q")
        if long_query
        else ("0::real", "")
    )
    params = {"qs": "%" + escape_like(q) + "%"}
    if long_query:
        params["q"] = q
    stmt = text(sql).bindparams(
        *(bindparam(n, type_=String(), literal_execute=True) for n in params)
    )
    rows = c.execute(stmt, params).all()
    out = []
    for r in rows:
        cls = _genre_class(fold(r.name), q, long_query, float(r.sim))
        if cls is not None:
            out.append((cls, 0, -float(r.sim), 0, TYPE_ORDER["genre"], r.key, r.name))
    out.sort()
    return out[:limit]


_ARTIST_LABELS_SQL = """
SELECT k.root, coalesce(m.canonical_label, i.label) AS label
  FROM unnest(CAST(:r AS text[])) AS k(root)
  LEFT JOIN entity_effective_map m
    ON m.entity_type = 'artist' AND m.member_key = k.root AND m.canonical_key = k.root
  LEFT JOIN entity_identity_index i ON i.entity_type = 'artist' AND i.key = k.root"""


def _artist_labels(c: Connection, roots: list[str]) -> dict[str, str]:
    if not roots:
        return {}
    rows = c.execute(text(_ARTIST_LABELS_SQL), {"r": roots}).all()
    return {r.root: r.label for r in rows if r.label}


class GlobalSearch:
    def __init__(self, engine: Engine) -> None:
        self.search = IdentitySearch(engine)

    def run(self, q: str, limit: int) -> list[SearchItem]:
        normalized = normalize_query(q)
        if normalized is None or not 1 <= limit <= 20:
            raise InvalidQuery
        folded = fold(normalized)
        if not folded:
            return []
        ranked: list[tuple[tuple[int, int, float, int, int, str], SearchItem]] = []
        with self.search._snapshot() as c:
            for entity_type in ("artist", "song", "album"):
                if search_mode(c, entity_type) != "fuzzy":
                    raise SearchUnavailable(entity_type)
            artists = self.search.search_in(c, "artist", normalized, limit).items
            labels = _artist_labels(c, [hit.key for hit in artists])
            for hit in artists:
                alias = hit.member_label if hit.key != hit.member_key else None
                ranked.append(
                    (
                        (
                            CLASS_RANK[hit.match],
                            0,
                            -hit.similarity,
                            -hit.listens,
                            TYPE_ORDER["artist"],
                            hit.key,
                        ),
                        SearchItem(
                            "artist", hit.key, labels.get(hit.key, hit.member_label), [], alias
                        ),
                    )
                )
            for entity_type, kind in (("song", "track"), ("album", "album")):
                for hit in self.search.search_items_in(c, entity_type, normalized, limit).items:
                    ranked.append(
                        (
                            (
                                CLASS_RANK[hit.match],
                                hit.sub,
                                -hit.similarity,
                                -hit.rank_listens,
                                TYPE_ORDER[kind],
                                hit.key,
                            ),
                            SearchItem(kind, hit.key, hit.label, hit.artists, hit.matched_alias),  # type: ignore[arg-type]
                        )
                    )
            for cls, sub, nsim, nlis, order, key, name in _genres(
                c, folded, len(folded) >= 3, limit
            ):
                ranked.append(
                    ((cls, sub, nsim, nlis, order, key), SearchItem("genre", key, name, [], None))
                )
        ranked.sort(key=lambda pair: pair[0])
        return [item for _, item in ranked[:limit]]
