"""Generic identity search over `entity_identity_index` (contract entity-merge §12.1, §12.5.5/6).

Reads ONLY `entity_identity_index`, `entity_identity_words` and `entity_effective_map` (never
`listens`). Rank classes: exact > prefix > word_prefix > substring (>=3 chars, pg_trgm) > fuzzy
(similarity >= 0.3, >=3 chars, pg_trgm). Within a class: similarity desc (fuzzy mode), listens desc,
key asc. The excluded group is removed BEFORE the 200-row cap; at most 3 alias rows per root enter
the cap; rows are collapsed to group roots afterwards (the best-ranked member provides the match).

Mode: `fuzzy` iff the index is ready AND pg_trgm + its valid GIN index exist; `prefix` (exact /
prefix / word_prefix only) iff only the index is ready; otherwise `SearchUnavailable`.
"""

from __future__ import annotations

import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import Connection, Engine, String, bindparam, text

from music_dashboard.domain.identity_keys import fold

MAX_LIMIT = 20
CAP = 200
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
SELECT s.index_ready, s.trgm_ready,
       EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm') AS ext,
       coalesce((SELECT x.indisvalid AND x.indisready FROM pg_index x
                   JOIN pg_class c ON c.oid = x.indexrelid
                  WHERE c.relname = :ix AND x.indrelid = 'public.entity_identity_index'::regclass),
                false) AS ix
FROM entity_search_state s WHERE s.entity_type = :t"""


def search_mode(c: Connection, entity_type: str) -> Mode:
    row = c.execute(text(_STATE), {"t": entity_type, "ix": TRGM_INDEX}).one_or_none()
    if row is None or not row.index_ready:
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
    ) -> SearchResult:
        """Own read-only REPEATABLE READ snapshot (use `search_in` inside a caller's snapshot)."""
        assert self.engine is not None
        with self._snapshot() as c:
            return self.search_in(c, entity_type, q, limit, exclude_group)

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
    ) -> SearchResult:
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
