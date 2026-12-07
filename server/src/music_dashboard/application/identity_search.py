# ruff: noqa: E501
"""Generic identity search over `entity_identity_index` (contract entity-merge §12.1, §12.5.5/6).

Reads ONLY `entity_identity_index`, `entity_identity_words` and `entity_effective_map` (never
`listens`). Rank classes: exact > prefix > word_prefix > substring (>=3 chars, pg_trgm) > fuzzy
(similarity >= 0.3, >=3 chars, pg_trgm). Within a class: similarity desc (fuzzy mode), listens desc,
key asc. The excluded group is removed BEFORE the 200-row cap; at most 3 alias rows per root enter
the cap; rows are collapsed to group roots afterwards (the best-ranked member provides the match).

Songs/albums (`entity_type` song|album, contract entity-merge-songs-albums §7, §16.4): the index rows
are atoms; candidates JOIN `entity_row_projection` BEFORE the 200-row cap, collapse to row-key roots
(`matched_alias` = best member), the source group is excluded in SQL, `word_prefix` covers title
words (field 0, ranked first) and artist words (field 1). Per-type readiness: `index_ready` AND
`projection_ready` else `SearchUnavailable`. `truncated` = cap hit, more roots than `limit`, or an
unresolved (projection-less) hit. Call signature for `application/item_merge.py`:

    IdentitySearch(engine).search_items(entity_type, q, limit=10, source_key=None, scope="artist")
    IdentitySearch.search_items_in(c, entity_type, q, limit=10, *, source_key=None, scope="artist")
        -> ItemSearchResult(items: list[ItemSearchHit], truncated: bool, mode)
    ItemSearchHit(SearchHit): key (root row key), label, kind ('mbid'|'name'), mbid (str|None),
        aliases (<=3 alternate labels), artists (<=3 canonical artist labels), album (songs),
        first_year, last_year, track_count (albums), duration_ms (songs), group_size (atoms)
    `source_key` is the source ROW key (excluded with its whole group); `scope` artist|all: artist keeps
    candidates whose `artist_keys` intersect the member set of the source's primary artist group.
    `search_in(..., exclude_group=source_key, scope=...)` delegates here for song/album.

Mode: `fuzzy` iff the index is ready AND pg_trgm + its valid GIN index exist; `prefix` (exact /
prefix / word_prefix only) iff only the index is ready; otherwise `SearchUnavailable`.
"""

from __future__ import annotations

import json
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy import Connection, Engine, String, bindparam, text

from music_dashboard.domain.identity_keys import fold

MAX_LIMIT = 20
CAP = 200
BRANCH_WINDOW = 1000  # rows per match branch before the 200-row cap (16.4 as amended)
ALIASES_PER_ROOT = 3
MIN_CHARS = 2
MAX_CHARS = 100
SIMILARITY = 0.3
TRGM_INDEX = "ix_entity_identity_index_fold_trgm"
CLASSES = {1: "exact", 2: "prefix", 3: "word_prefix", 4: "substring", 5: "fuzzy"}

Mode = Literal["fuzzy", "prefix"]


class SearchUnavailable(Exception):
    """Index not ready (backfill incomplete or never run)."""


@dataclass(frozen=True)
class SearchHit:
    key: str  # group root
    match: str
    member_key: str  # best-ranked matching member (== key when the root itself matched)
    member_label: str
    matched_alias: str | None
    similarity: float
    listens: int


@dataclass(frozen=True)
class SearchResult:
    items: list[SearchHit]
    truncated: bool
    mode: Mode


ITEM_TYPES = ("song", "album")
Scope = Literal["artist", "all"]


@dataclass(frozen=True)
class ItemSearchHit(SearchHit):
    label: str = ""
    kind: str = "name"
    mbid: str | None = None
    aliases: list[str] = field(default_factory=list)
    artists: list[str] = field(default_factory=list)
    artist_keys: list[str] = field(default_factory=list)
    album: str | None = None
    first_year: int | None = None
    last_year: int | None = None
    track_count: int | None = None
    duration_ms: int | None = None
    group_size: int = 1
    sub: int = 0  # tie-break inside the match class (0 = title field, 1 = artist words)
    rank_listens: int = 0  # matched member's listens, i.e. the value the SQL ranking used


@dataclass(frozen=True)
class ItemSearchResult:
    items: list[ItemSearchHit]
    truncated: bool
    mode: Mode


def normalize_query(q: str) -> str | None:
    """NFKC + trim; None when outside 2..100 chars or containing control characters."""
    value = unicodedata.normalize("NFKC", q).strip()
    if not MIN_CHARS <= len(value) <= MAX_CHARS:
        return None
    if any(unicodedata.category(ch) == "Cc" for ch in value):
        return None
    return value


def escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


_STATE = """
SELECT s.index_ready, s.projection_ready, s.trgm_ready,
       EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm') AS ext,
       coalesce((SELECT x.indisvalid AND x.indisready FROM pg_index x
                   JOIN pg_class c ON c.oid = x.indexrelid
                  WHERE c.relname = :ix AND x.indrelid = 'public.entity_identity_index'::regclass),
                false) AS ix
FROM entity_search_state s WHERE s.entity_type = :t"""


def search_mode(c: Connection, entity_type: str, *, stale_ok: bool = False) -> Mode:
    row = c.execute(text(_STATE), {"t": entity_type, "ix": TRGM_INDEX}).one_or_none()
    if row is None or not row.index_ready:
        raise SearchUnavailable(entity_type)
    # stale_ok: public search accepts the last-built projection while a refresh is pending.
    if entity_type in ITEM_TYPES and not row.projection_ready and not stale_ok:
        raise SearchUnavailable(entity_type)
    return "fuzzy" if row.trgm_ready and row.ext and row.ix else "prefix"


def _sql(*, fuzzy: bool, long_query: bool, excluding: bool) -> str:
    branches = [
        "SELECT i.key, 1 AS cls FROM entity_identity_index i "
        "WHERE i.entity_type = :t AND i.fold = :q",
        "SELECT i.key, 2 FROM entity_identity_index i WHERE i.entity_type = :t AND i.fold LIKE :qp",
        "SELECT w.key, 3 FROM entity_identity_words w WHERE w.entity_type = :t AND w.word LIKE :qp",
    ]
    if fuzzy and long_query:
        branches.append(
            "SELECT i.key, 4 FROM entity_identity_index i "
            "WHERE i.entity_type = :t AND i.fold LIKE :qs"
        )
        branches.append(
            "SELECT i.key, 5 FROM entity_identity_index i WHERE i.entity_type = :t AND i.fold % :q"
        )
    sim = "similarity(i.fold, :q)" if fuzzy else "0::real"
    exclusion = "AND coalesce(m.canonical_key, b.key) <> :excl" if excluding else ""
    fuzzy_gate = f"AND (r.cls < 5 OR r.sim >= {SIMILARITY})" if fuzzy and long_query else ""
    return f"""
WITH cand AS ({" UNION ALL ".join(branches)}),
best AS (SELECT key, min(cls) AS cls FROM cand GROUP BY key),
rows0 AS (
  SELECT b.key, b.cls, i.label, i.listens, coalesce(m.canonical_key, b.key) AS root,
         {sim} AS sim
    FROM best b
    JOIN entity_identity_index i ON i.entity_type = :t AND i.key = b.key
    LEFT JOIN entity_effective_map m ON m.entity_type = :t AND m.member_key = b.key
   WHERE i.listens > 0 {exclusion}
),
rows1 AS (SELECT r.* FROM rows0 r WHERE true {fuzzy_gate}),
ranked AS (
  SELECT r.*, row_number() OVER (PARTITION BY r.root
         ORDER BY r.cls, r.sim DESC, r.listens DESC, r.key) AS rn
    FROM rows1 r
)
SELECT key, cls, sim, label, listens, root FROM ranked
 WHERE rn <= {ALIASES_PER_ROOT}
 ORDER BY cls, sim DESC, listens DESC, key
 LIMIT {CAP + 1}"""


class IdentitySearch:
    def __init__(self, engine: Engine | None = None) -> None:
        self.engine = engine

    def search(
        self,
        entity_type: str,
        q: str,
        limit: int = 10,
        exclude_group: str | None = None,
        scope: Scope = "artist",
    ) -> SearchResult | ItemSearchResult:
        """Own read-only REPEATABLE READ snapshot (use `search_in` inside a caller's snapshot)."""
        assert self.engine is not None
        with self._snapshot() as c:
            return self.search_in(c, entity_type, q, limit, exclude_group, scope)

    @contextmanager
    def _snapshot(self):  # type: ignore[no-untyped-def]
        assert self.engine is not None
        with self.engine.connect() as c, c.begin():
            c.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            c.execute(text("SELECT set_config('statement_timeout', '2000', true)"))
            yield c

    def search_in(
        self,
        c: Connection,
        entity_type: str,
        q: str,
        limit: int = 10,
        exclude_group: str | None = None,
        scope: Scope = "artist",
    ) -> SearchResult | ItemSearchResult:
        if entity_type in ITEM_TYPES:
            return self.search_items_in(
                c, entity_type, q, limit, source_key=exclude_group, scope=scope
            )
        if not 1 <= limit <= MAX_LIMIT:
            raise ValueError("limit must be 1..20")
        normalized = normalize_query(q)
        if normalized is None:
            raise ValueError("invalid query")
        mode = search_mode(c, entity_type)
        folded = fold(normalized)
        if not folded:
            return SearchResult([], False, mode)
        fuzzy = mode == "fuzzy"
        long_query = len(folded) >= 3
        excl: str | None = None
        if exclude_group is not None:
            excl = (
                c.execute(
                    text(
                        "SELECT canonical_key FROM entity_effective_map "
                        "WHERE entity_type = :t AND member_key = :k"
                    ),
                    {"t": entity_type, "k": exclude_group},
                ).scalar_one_or_none()
                or exclude_group
            )
        if fuzzy and long_query:
            c.execute(
                text("SELECT set_config('pg_trgm.similarity_threshold', :v, true)"),
                {"v": str(SIMILARITY)},
            )
        # Patterns are rendered as escaped literals so the planner sees constant prefixes
        # (text_pattern_ops / trigram index usable; no generic-plan surprises).
        sql = _sql(fuzzy=fuzzy, long_query=long_query, excluding=excl is not None)
        stmt = text(sql).bindparams(
            *(
                bindparam(n, type_=String(), literal_execute=True)
                for n in ("q", "qp", "qs")
                if f":{n}" in sql
            )
        )
        params = {
            "t": entity_type,
            "q": folded,
            "qp": escape_like(folded) + "%",
        }
        if ":qs" in sql:
            params["qs"] = "%" + escape_like(folded) + "%"
        if excl is not None:
            params["excl"] = excl
        rows = c.execute(stmt, params).all()
        truncated = len(rows) > CAP
        hits: list[SearchHit] = []
        seen: set[str] = set()
        more_roots = False
        for r in rows[:CAP]:
            if r.root in seen:
                continue
            if len(hits) >= limit:
                more_roots = True
                break
            seen.add(r.root)
            hits.append(
                SearchHit(
                    key=r.root,
                    match=CLASSES[r.cls],
                    member_key=r.key,
                    member_label=r.label,
                    matched_alias=r.label if r.key != r.root else None,
                    similarity=float(r.sim),
                    listens=int(r.listens),
                )
            )
        return SearchResult(hits, truncated or more_roots, mode)

    def search_items(
        self,
        entity_type: str,
        q: str,
        limit: int = 10,
        source_key: str | None = None,
        scope: Scope = "artist",
    ) -> ItemSearchResult:
        assert self.engine is not None
        with self._snapshot() as c:
            return self.search_items_in(
                c, entity_type, q, limit, source_key=source_key, scope=scope
            )

    def search_items_in(
        self,
        c: Connection,
        entity_type: str,
        q: str,
        limit: int = 10,
        *,
        source_key: str | None = None,
        scope: Scope = "artist",
        stale_ok: bool = False,
    ) -> ItemSearchResult:
        if entity_type not in ITEM_TYPES:
            raise ValueError("entity_type must be song or album")
        if not 1 <= limit <= MAX_LIMIT:
            raise ValueError("limit must be 1..20")
        if scope not in ("artist", "all"):
            raise ValueError("scope must be artist or all")
        normalized = normalize_query(q)
        if normalized is None:
            raise ValueError("invalid query")
        mode = search_mode(c, entity_type, stale_ok=stale_ok)
        folded = fold(normalized)
        if not folded:
            return ItemSearchResult([], False, mode)
        fuzzy = mode == "fuzzy"
        long_query = len(folded) >= 3
        root: str | None = None
        akeys: list[str] | None = None
        if source_key is not None:
            root = (
                c.execute(
                    text(
                        "SELECT canonical_key FROM entity_effective_map "
                        "WHERE entity_type = :t AND member_key = :k"
                    ),
                    {"t": entity_type, "k": source_key},
                ).scalar_one_or_none()
                or source_key
            )
            if scope == "artist":
                akeys = self._source_artist_members(c, entity_type, root)
        if fuzzy and long_query:
            c.execute(
                text("SELECT set_config('pg_trgm.similarity_threshold', :v, true)"),
                {"v": str(SIMILARITY)},
            )
        sql = _item_sql(
            fuzzy=fuzzy,
            long_query=long_query,
            excluding=root is not None,
            scoped=bool(akeys),
        )
        stmt = text(sql).bindparams(
            *(
                bindparam(n, type_=String(), literal_execute=True)
                for n in ("q", "qp", "qs")
                if f":{n}" in sql
            )
        )
        params: dict[str, object] = {"t": entity_type, "q": folded, "qp": escape_like(folded) + "%"}
        if ":qs" in sql:
            params["qs"] = "%" + escape_like(folded) + "%"
        if root is not None:
            params["excl"] = root
        if akeys:
            params["ak"] = akeys
        rows = c.execute(stmt, params).all()
        unresolved = bool(rows[0].unres) if rows else False
        if not rows:
            unresolved = bool(
                c.execute(
                    text(_UNRESOLVED_SQL).bindparams(
                        *(bindparam(n, type_=String(), literal_execute=True) for n in ("q", "qp"))
                    ),
                    {"t": entity_type, "q": folded, "qp": escape_like(folded) + "%"},
                ).scalar()
            )
        truncated = len(rows) > CAP or unresolved or bool(rows and rows[0].capped)
        chosen: list[Any] = []
        seen: set[str] = set()
        more_roots = False
        for r in rows[:CAP]:
            if r.root in seen:
                continue
            if len(chosen) >= limit:
                more_roots = True
                break
            seen.add(r.root)
            chosen.append(r)
        details = self._details(c, entity_type, [r.root for r in chosen])
        hits = [
            ItemSearchHit(
                key=r.root,
                match=CLASSES[r.cls],
                member_key=r.key,
                member_label=r.label,
                matched_alias=r.label if r.key != r.root else None,
                similarity=float(r.sim),
                sub=int(r.sub),
                rank_listens=int(r.listens),
                listens=details[r.root]["listens"] if r.root in details else int(r.listens),
                **(
                    {k: v for k, v in details[r.root].items() if k != "listens"}
                    if r.root in details
                    else {"label": r.label}
                ),
            )
            for r in chosen
        ]
        return ItemSearchResult(hits, truncated or more_roots, mode)

    @staticmethod
    def _source_artist_members(c: Connection, entity_type: str, root: str) -> list[str]:
        """Member set of the source's primary artist group(s) (artist effective map applied)."""
        keys = set(
            c.execute(
                text(
                    "SELECT i.artist_keys[1] FROM entity_row_projection p "
                    "JOIN entity_identity_index i ON i.entity_type = p.entity_type AND i.key = p.atom "
                    "WHERE p.entity_type = :t AND p.row_key = :r AND i.artist_keys IS NOT NULL "
                    "LIMIT 200"
                ),
                {"t": entity_type, "r": root},
            ).scalars()
        )
        if root.startswith("name:["):
            try:
                v = json.loads(root[5:])
            except ValueError:
                v = []
            if len(v) == 2 and v[0]:
                keys.add("name:" + str(v[0]))
            elif len(v) == 3 and v[2]:
                keys.add(str(v[2]))
        keys.discard(None)
        if not keys:
            return []
        rows = c.execute(
            text(
                "WITH roots AS (SELECT DISTINCT coalesce(m.canonical_key, k) AS r "
                "FROM unnest(CAST(:ks AS text[])) AS k LEFT JOIN entity_effective_map m "
                "ON m.entity_type = 'artist' AND m.member_key = k) "
                "SELECT r FROM roots UNION SELECT m.member_key FROM entity_effective_map m "
                "WHERE m.entity_type = 'artist' AND m.canonical_key IN (SELECT r FROM roots)"
            ),
            {"ks": sorted(keys)},
        ).scalars()
        return sorted(set(rows) | keys)

    @staticmethod
    def _details(c: Connection, entity_type: str, roots: list[str]) -> dict[str, dict[str, Any]]:
        """Disambiguation fields for the final roots (one bounded query over their groups)."""
        if not roots:
            return {}
        rows = c.execute(text(_DETAILS_SQL), {"t": entity_type, "r": roots}).mappings().all()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            root = r["root"]
            kind = "mbid" if r["is_uuid"] else "name"
            out[root] = {
                "label": r["label"],
                "kind": kind,
                "mbid": root
                if kind == "mbid"
                else (str(r["meta_mbid"]) if r["meta_mbid"] else None),
                "aliases": list(r["aliases"] or [])[:3],
                "artists": list(r["artists"] or [])[:3],
                "artist_keys": list(r["artist_keys"] or [])[:3],
                "album": r["album"],
                "first_year": r["first_year"],
                "last_year": r["last_year"],
                "track_count": r["track_count"],
                "duration_ms": r["duration_ms"],
                "group_size": int(r["group_size"]),
                "listens": int(r["listens"]),
            }
        return out


def _item_sql(*, fuzzy: bool, long_query: bool, excluding: bool, scoped: bool) -> str:
    # Every branch applies liveness, scope and the source-group exclusion BEFORE its own row bound
    # (BRANCH_WINDOW + 1), so the source's aliases never consume the window and the work done is
    # bounded by the window, not by how many atoms match (16.4 as amended). A branch that fills its
    # window sets `capped` -> truncated.
    where = "i.listens > 0"
    if scoped:
        where += " AND i.artist_keys && CAST(:ak AS text[])"
    if excluding:
        where += (
            " AND NOT EXISTS (SELECT 1 FROM entity_row_projection x WHERE x.entity_type = :t "
            "AND x.atom = i.key AND x.row_key = :excl)"
        )
    lim = f"LIMIT {BRANCH_WINDOW + 1}"
    branches = [
        f"(SELECT i.key, 10 AS rk, 1 AS br FROM entity_identity_index i "
        f"WHERE i.entity_type = :t AND i.fold = :q AND {where} {lim})",
        f"(SELECT i.key, 20, 2 FROM entity_identity_index i "
        f"WHERE i.entity_type = :t AND i.fold LIKE :qp AND {where} {lim})",
        f"(SELECT w.key, 30 + w.field, 3 FROM entity_identity_words w "
        f"JOIN entity_identity_index i ON i.entity_type = w.entity_type AND i.key = w.key "
        f"WHERE w.entity_type = :t AND w.word LIKE :qp AND {where} {lim})",
    ]
    if fuzzy and long_query:
        branches.append(
            f"(SELECT i.key, 40, 4 FROM entity_identity_index i "
            f"WHERE i.entity_type = :t AND i.fold LIKE :qs AND {where} {lim})"
        )
        branches.append(
            f"(SELECT i.key, 50, 5 FROM entity_identity_index i "
            f"WHERE i.entity_type = :t AND i.fold % :q AND {where} {lim})"
        )
    sim = "similarity(i.fold, :q)" if fuzzy else "0::real"
    exclusion = "AND p.row_key <> :excl" if excluding else ""
    scope = "AND i.artist_keys && CAST(:ak AS text[])" if scoped else ""
    fuzzy_gate = f"AND (r.cls < 5 OR r.sim >= {SIMILARITY})" if fuzzy and long_query else ""
    return f"""
WITH cand AS ({" UNION ALL ".join(branches)}),
best AS (SELECT key, min(rk) AS rk FROM cand GROUP BY key),
capped AS (SELECT coalesce(bool_or(n > {BRANCH_WINDOW}), false) AS v
             FROM (SELECT br, count(*) AS n FROM cand GROUP BY br) x),
rows00 AS (
  SELECT b.key, b.rk / 10 AS cls, b.rk % 10 AS sub, i.label, i.listens, p.row_key AS root,
         {sim} AS sim, p.atom IS NULL AS unresolved
    FROM best b
    JOIN entity_identity_index i ON i.entity_type = :t AND i.key = b.key
    LEFT JOIN entity_row_projection p ON p.entity_type = :t AND p.atom = b.key AND p.is_dominant
   WHERE i.listens > 0 {scope}
),
rows0 AS (
  SELECT r.* FROM rows00 r
   WHERE NOT r.unresolved {exclusion.replace("p.row_key", "r.root")}
),
rows1 AS (SELECT r.* FROM rows0 r WHERE true {fuzzy_gate}),
ranked AS (
  SELECT r.*, row_number() OVER (PARTITION BY r.root
         ORDER BY r.cls, r.sub, r.sim DESC, r.listens DESC, r.key) AS rn
    FROM rows1 r
)
SELECT key, cls, sub, sim, label, listens, root,
       coalesce((SELECT bool_or(unresolved) FROM rows00), false) AS unres,
       (SELECT v FROM capped) AS capped FROM ranked
 WHERE rn <= {ALIASES_PER_ROOT}
 ORDER BY cls, sub, sim DESC, listens DESC, key
 LIMIT {CAP + 1}"""


_UNRESOLVED_SQL = """
SELECT EXISTS (
  SELECT 1 FROM entity_identity_index i
   WHERE i.entity_type = :t AND i.listens > 0 AND (i.fold = :q OR i.fold LIKE :qp)
     AND NOT EXISTS (SELECT 1 FROM entity_row_projection p WHERE p.entity_type = :t AND p.atom = i.key))"""

_DETAILS_SQL = """
WITH g AS (
  SELECT DISTINCT p.row_key AS root, i.key, i.label, i.listens, i.first_at, i.last_at, i.artist_keys,
         i.album_label, i.track_count, i.duration_ms
    FROM entity_row_projection p
    JOIN entity_identity_index i ON i.entity_type = p.entity_type AND i.key = p.atom
   WHERE p.entity_type = :t AND p.row_key = ANY(:r) AND i.listens > 0
),
ak AS (
  SELECT x.root, x.canon, sum(x.listens) AS n,
         coalesce(max(m.canonical_label), max(ai.label), x.canon) AS lab
    FROM (SELECT g.root, g.listens, coalesce(am.canonical_key, k) AS canon, k
            FROM g CROSS JOIN LATERAL unnest(coalesce(g.artist_keys, '{}')) AS k
            LEFT JOIN entity_effective_map am ON am.entity_type = 'artist' AND am.member_key = k) x
    LEFT JOIN entity_effective_map m ON m.entity_type = 'artist' AND m.member_key = x.canon AND m.canonical_key = x.canon
    LEFT JOIN entity_identity_index ai ON ai.entity_type = 'artist' AND ai.key = x.canon
   GROUP BY x.root, x.canon
),
art AS (
  SELECT root, (array_agg(lab ORDER BY n DESC, canon))[1:3] AS artists,
         (array_agg(canon ORDER BY n DESC, canon))[1:3] AS artist_keys FROM ak GROUP BY root
)
SELECT r.root,
       coalesce(sm.canonical_label, top.label) AS label,
       r.root ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' AS is_uuid,
       sm.meta_mbid,
       (SELECT array_agg(a.label) FROM (SELECT DISTINCT ON (g2.label) g2.label, g2.listens FROM g g2
          WHERE g2.root = r.root AND g2.label <> coalesce(sm.canonical_label, top.label)
          ORDER BY g2.label) a) AS aliases,
       art.artists, art.artist_keys,
       (SELECT g3.album_label FROM g g3 WHERE g3.root = r.root AND g3.album_label IS NOT NULL
         ORDER BY g3.listens DESC, g3.key LIMIT 1) AS album,
       extract(year FROM s.first_at)::int AS first_year, extract(year FROM s.last_at)::int AS last_year,
       s.track_count, s.duration_ms, s.group_size, s.listens
  FROM unnest(CAST(:r AS text[])) AS r(root)
  LEFT JOIN entity_effective_map sm ON sm.entity_type = :t AND sm.member_key = r.root
  LEFT JOIN LATERAL (SELECT g.label FROM g WHERE g.root = r.root ORDER BY g.listens DESC, g.key LIMIT 1) top ON true
  LEFT JOIN art ON art.root = r.root
  JOIN (SELECT root, count(*) AS group_size, sum(listens) AS listens, min(first_at) AS first_at,
               max(last_at) AS last_at, max(track_count) AS track_count, max(duration_ms) AS duration_ms
          FROM g GROUP BY root) s ON s.root = r.root"""
