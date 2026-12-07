# ruff: noqa: E501
"""Public library search across tracks, albums, artists and genres (one ranked list).

Reuses `IdentitySearch` (same normalization, escaping, rank classes and fuzzy threshold as the merge
candidates). Every source is ordered by (class, sub, similarity desc, matched-member listens desc, key)
and already collapsed to canonical roots, so its top `limit` rows are all the merged list can use:
merging the per-source lists with the same tuple (plus a fixed type order, then key) gives the exact
global top `limit`. Sources whose index is not ready or that are prefix-only raise `SearchUnavailable`
(never partial results). A song/album projection that is only stale (an artist merge flips
`projection_ready` until the next sync run refreshes it) still serves its last-built rows.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Literal

from sqlalchemy import Connection, Engine, String, bindparam, text

from music_dashboard.application.identity_search import (
    CLASSES,
    SIMILARITY,
    IdentitySearch,
    ItemSearchHit,
    SearchUnavailable,
    escape_like,
    normalize_query,
    search_mode,
)
from music_dashboard.domain.identity_keys import fold
from music_dashboard.infrastructure.persistence.artwork_resolver import (
    resolve_artwork,
    resolve_ranked_artwork,
)
from music_dashboard.infrastructure.persistence.statistics_queries import CASEFOLD, WHITESPACE

SearchType = Literal["track", "album", "artist", "genre"]
TYPE_ORDER = {"artist": 0, "track": 1, "album": 2, "genre": 3}
CLASS_RANK = {name: rank for rank, name in CLASSES.items()}
_WORDS = re.compile(r"[\W_]+")

# Genres also match with punctuation removed ("kpop" finds "k-pop"); `sq` is that squashed name.
_SQ = r"regexp_replace(lower(g.name), '[\W_]+', '', 'g')"
_GENRES_SQL = """
SELECT g.genre_mbid::text AS key, g.name, <SIM> AS sim
  FROM genres g
 WHERE (<WHERE>)
   AND EXISTS (SELECT 1 FROM entity_genres e WHERE e.genre_mbid = g.genre_mbid)"""


@dataclass(frozen=True)
class Credit:
    key: str | None
    label: str


@dataclass(frozen=True)
class SearchItem:
    type: SearchType
    key: str
    label: str
    artists: list[Credit]
    album: str | None
    image_url: str | None
    matched_alias: str | None


class InvalidQuery(ValueError):
    pass


def _squash(value: str) -> str:
    return _WORDS.sub("", value)


def _genre_class(name_fold: str, q: str, long_query: bool, sim: float) -> int | None:
    squashed, qq = _squash(name_fold), _squash(q)
    if name_fold == q or (qq and squashed == qq):
        return 1
    if name_fold.startswith(q) or (qq and squashed.startswith(qq)):
        return 2
    if any(w.startswith(q) for w in _WORDS.split(name_fold) if w):
        return 3
    if long_query and (q in name_fold or (qq and qq in squashed)):
        return 4
    if long_query and sim >= SIMILARITY:
        return 5
    return None


def _genres(
    c: Connection, q: str, long_query: bool, limit: int
) -> list[tuple[int, int, float, int, int, str, str]]:
    qq = _squash(q)
    like = ["lower(g.name) LIKE :qs"]
    sim = "0::real"
    params = {"qs": "%" + escape_like(q) + "%"}
    if qq:
        like.append(f"{_SQ} LIKE :qq")
        params["qq"] = "%" + escape_like(qq) + "%"
    if long_query:
        params["q"] = q
        sim = "similarity(lower(g.name), :q)"
        like.append("lower(g.name) % :q")
        if qq:
            sim = f"greatest({sim}, similarity({_SQ}, :qs0))"
            like.append(f"{_SQ} % :qs0")
            params["qs0"] = qq
    sql = _GENRES_SQL.replace("<SIM>", sim).replace("<WHERE>", " OR ".join(like))
    stmt = text(sql).bindparams(
        *(bindparam(n, type_=String(), literal_execute=True) for n in params)
    )
    rows = c.execute(stmt, params).all()
    out = []
    for r in rows:
        cls = _genre_class(fold(r.name), q, long_query, float(r.sim))
        if cls is not None:
            # Genres lead their match class (they carry no listen counts to compete on).
            out.append((cls, 0, -2.0 - float(r.sim), 0, TYPE_ORDER["genre"], r.key, r.name))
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


def _credits(hit: ItemSearchHit) -> list[Credit]:
    keys = hit.artist_keys or []
    return [
        Credit(keys[i] if i < len(keys) else None, label) for i, label in enumerate(hit.artists)
    ]


def _images(c: Connection, items: list[SearchItem]) -> dict[tuple[str, str], str]:
    """Cover per final result (same resolver as rankings/merge: own artwork, then ranked fallback)."""
    params = {"casefold": CASEFOLD, "whitespace": WHITESPACE}
    out: dict[tuple[str, str], str] = {}
    for kind in ("artist", "track", "album"):
        keys = [i.key for i in items if i.type == kind]
        if not keys:
            continue
        found = resolve_artwork(c, kind, keys, params)
        if kind != "artist" and len(found) < len(keys):
            ranked = resolve_ranked_artwork(c, kind, keys, params)
            found = {**ranked, **found}
        out.update({(kind, k): u for k, u in found.items()})
    return out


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
                if search_mode(c, entity_type, stale_ok=True) != "fuzzy":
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
                            "artist",
                            hit.key,
                            labels.get(hit.key, hit.member_label),
                            [],
                            None,
                            None,
                            alias,
                        ),
                    )
                )
            for entity_type, kind in (("song", "track"), ("album", "album")):
                for hit in self.search.search_items_in(
                    c, entity_type, normalized, limit, stale_ok=True
                ).items:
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
                            SearchItem(
                                kind,  # type: ignore[arg-type]
                                hit.key,
                                hit.label,
                                _credits(hit),
                                hit.album,
                                None,
                                hit.matched_alias,
                            ),
                        )
                    )
            for cls, sub, nsim, nlis, order, key, name in _genres(
                c, folded, len(folded) >= 3, limit
            ):
                ranked.append(
                    (
                        (cls, sub, nsim, nlis, order, key),
                        SearchItem("genre", key, name, [], None, None, None),
                    )
                )
            ranked.sort(key=lambda pair: pair[0])
            top = [item for _, item in ranked[:limit]]
            images = _images(c, top)
        return [replace(i, image_url=images.get((i.type, i.key))) for i in top]
