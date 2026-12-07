"""Snapshot reader: same payloads as the legacy reader, over the stats_* fact tables.

The legacy SQL is shared: only the statement prefix (`selected` and the *_values CTEs) is
replaced by one over the generation-scoped facts. The generation is resolved once per request
(current published, or the pinned one) and every statement is scoped to it.
Not generation-pinned (live): artwork and merge actions. release_title_cache is already folded
into stats_label_evidence at build time.
"""

from __future__ import annotations

from contextvars import ContextVar
from datetime import date
from typing import Any

from sqlalchemy import Connection, Engine, text

from music_dashboard.domain.statistics.models import StatisticsFilter
from music_dashboard.domain.statistics.policies import NoSnapshotPublished, SnapshotExpired
from music_dashboard.infrastructure.persistence import statistics_queries as legacy
from music_dashboard.infrastructure.persistence.statistics_queries import (
    ResponseCache,
    SQLStatisticsQueries,
)

_PIN: ContextVar[int | None] = ContextVar("stats_pin", default=None)
_META: ContextVar[dict[str, Any] | None] = ContextVar("stats_meta", default=None)

PREFIX = """
WITH bounds AS (
 SELECT (CAST(:from_date AS date)-1)::timestamp AT TIME ZONE :tz AS lo,
        (CAST(:to_date AS date)+2)::timestamp AT TIME ZONE :tz AS hi
), selected AS MATERIALIZED (
 SELECT l.*, (l.listened_at AT TIME ZONE :tz)::date AS day,
  CASE WHEN CAST(:minutes AS boolean) THEN l.w_min ELSE 1.0 END AS w
 FROM stats_listen l, bounds b WHERE l.generation_id=@G@
 AND l.listened_at >= b.lo AND l.listened_at < b.hi
 AND (l.listened_at AT TIME ZONE :tz)::date
     BETWEEN CAST(:from_date AS date) AND CAST(:to_date AS date)
), artist_values AS (
 SELECT a.id, s.day, a.key, a.label, a.mbid, a.state,
        CASE WHEN CAST(:minutes AS boolean) THEN s.w ELSE a.weight END AS weight
 FROM stats_artist a JOIN selected s ON s.id=a.id WHERE a.generation_id=@G@
), unique_credits AS (
 SELECT a.id, a.key, a.label, a.mbid, a.state
 FROM stats_artist a JOIN selected s ON s.id=a.id WHERE a.generation_id=@G@
), track_values AS (
 SELECT v.id, s.day, v.key, v.label, v.mbid, v.state, s.w AS weight
 FROM stats_track v JOIN selected s ON s.id=v.id WHERE v.generation_id=@G@
), album_values AS (
 SELECT v.id, s.day, v.key, v.label, v.mbid, v.state, s.w AS weight
 FROM stats_album v JOIN selected s ON s.id=v.id WHERE v.generation_id=@G@
), genre_values AS (
 SELECT g.id, s.day, g.key, g.label, g.mbid, g.state, g.weight
 FROM stats_genre g JOIN selected s ON s.id=g.id WHERE g.generation_id=@G@
), genre_ranking_values AS (
 SELECT g.id, s.day, g.key, g.label, g.mbid, g.state, s.w AS weight
 FROM stats_genre_rank g JOIN selected s ON s.id=g.id WHERE g.generation_id=@G@
), country_values AS (
 SELECT c.id, c.code, s.w / c.n AS weight
 FROM stats_country c JOIN selected s ON s.id=c.id WHERE c.generation_id=@G@
), country_credits AS (
 SELECT c.id, c.key, c.mbid::text AS mbid, c.code
 FROM stats_country c JOIN selected s ON s.id=c.id WHERE c.generation_id=@G@
)
"""

ALBUM_HEAD = (
    """
, album_base AS MATERIALIZED (SELECT * FROM album_values),
"""
    + legacy.ALBUM_LABEL_PICK
    + """,
album_buckets AS (
 SELECT a.key, a.named, p.label AS explicit_label FROM (
   SELECT key, bool_or(state<>'missing') AS named
   FROM album_base WHERE mbid IS NOT NULL GROUP BY key) a
 LEFT JOIN album_label_pick p ON p.key=a.key
), bucket_releases AS MATERIALIZED (
 SELECT DISTINCT v.key, l.release_mbid AS id FROM album_buckets b
 JOIN album_base v ON v.key=b.key JOIN selected l ON l.id=v.id
 WHERE NOT b.named AND l.release_mbid IS NOT NULL
), release_bucket_evidence AS MATERIALIZED (
 SELECT r.key, e.folded, btrim(e.title, :whitespace) AS title
 FROM bucket_releases r JOIN stats_label_evidence e
  ON e.generation_id=@G@ AND e.kind='release' AND e.entity_id=r.id
), bucket_groups AS MATERIALIZED (
 SELECT DISTINCT v.key, l.release_group_mbid AS id FROM album_buckets b
 JOIN album_base v ON v.key=b.key JOIN selected l ON l.id=v.id
 WHERE NOT b.named AND l.release_group_mbid IS NOT NULL
 AND NOT EXISTS (SELECT 1 FROM release_bucket_evidence e WHERE e.key=b.key)
), group_bucket_evidence AS MATERIALIZED (
 SELECT r.key, e.folded, btrim(e.title, :whitespace) AS title
 FROM bucket_groups r JOIN stats_label_evidence e
  ON e.generation_id=@G@ AND e.kind='release_group' AND e.entity_id=r.id
)
"""
)
TRACK_HEAD = """
, track_buckets AS (
 SELECT key, bool_or(state<>'missing') AS named,
        min(label) FILTER (WHERE state<>'missing') AS explicit_label
 FROM track_values WHERE mbid IS NOT NULL GROUP BY key
), track_blank AS MATERIALIZED (
 SELECT key, CAST(key AS uuid) AS id FROM track_buckets WHERE NOT named
), track_folded AS (
 SELECT t.key, btrim(e.title, :whitespace) AS title, e.folded FROM track_blank t
 JOIN stats_label_evidence e
  ON e.generation_id=@G@ AND e.kind='recording' AND e.entity_id=t.id
"""


def _tail(full: str, marker: str) -> str:
    return full[full.index(marker) :]


# Final recovery/ranking CTEs are the legacy text, so label and filtering rules stay shared.
ALBUM_RANKING = ALBUM_HEAD + _tail(legacy.ALBUM_RANKING, ", recovered_albums AS (")
TRACK_RANKING = TRACK_HEAD + _tail(legacy.TRACK_RANKING, "), recovered_tracks AS (")


class SnapshotStatisticsQueries(SQLStatisticsQueries):
    def __init__(self, engine: Engine, cache: ResponseCache | None = None) -> None:
        super().__init__(engine, cache)

    def query(
        self, family: str, filters: StatisticsFilter, snapshot: int | None = None
    ) -> dict[str, Any]:
        tp, tm = _PIN.set(snapshot), _META.set(None)
        try:
            result = super().query(family, filters)
            meta = _META.get()
        finally:
            _PIN.reset(tp)
            _META.reset(tm)
        assert meta is not None
        return {**result, "snapshot": meta}

    def _snapshot(self, c: Connection, *, statement_timeout_ms: int = 10_000) -> dict[str, Any]:
        c.execute(text("SET TRANSACTION READ ONLY"))
        c.execute(
            text("SELECT set_config('statement_timeout', :t, true)"),
            {"t": str(statement_timeout_ms)},
        )
        cur = (
            c.execute(
                text(
                    "SELECT id, built_at, source_ingestion, source_last_updated, "
                    "source_ingestion+source_enrichment+source_identity AS gen "
                    "FROM stats_generation WHERE status='published' "
                    "ORDER BY id DESC LIMIT 1"
                )
            )
            .mappings()
            .first()
        )
        if cur is None:
            raise NoSnapshotPublished
        row: Any = cur
        pin = _PIN.get()
        if pin is not None and pin != cur["id"]:
            row = (
                c.execute(
                    text(
                        "SELECT id, built_at, source_ingestion, source_last_updated, "
                        "source_ingestion+source_enrichment+source_identity AS gen "
                        "FROM stats_generation WHERE id=:id AND status='published'"
                    ),
                    {"id": pin},
                )
                .mappings()
                .first()
            )
            if row is None:
                raise SnapshotExpired(int(cur["id"]))
        c.info["stats_gen"] = int(row["id"])
        _META.set({"id": int(row["id"]), "built_at": row["built_at"]})
        # Same `generation` / `last_updated` semantics as the legacy payload, pinned to the
        # generation's source key and source freshness (built_at is in `snapshot`).
        fresh = row["source_last_updated"] if row["source_ingestion"] > 0 else None
        return {"generation": int(row["gen"]), "last_updated": fresh, "lag": 0}

    @staticmethod
    def _gen(c: Connection) -> str:
        return str(int(c.info["stats_gen"]))

    def _common(self, c: Connection) -> str:
        return PREFIX.replace("@G@", self._gen(c))

    def _years_scope(self, c: Connection) -> Any:
        return int(c.info["stats_gen"])

    def _history(self, c: Connection) -> str:
        return f"stats_listen WHERE generation_id={self._gen(c)}"

    def _ranking_extra(self, c: Connection, kind: str, dimension: str) -> tuple[str | None, str]:
        if kind == "rankings" and dimension == "genres":
            return "genre_ranking_values", ""
        if kind == "rankings" and dimension in ("albums", "tracks"):
            source = f"{dimension[:-1]}_ranking_values"
            body = ALBUM_RANKING if dimension == "albums" else TRACK_RANKING
            return source, body.replace("@G@", self._gen(c))
        return None, ""

    # Minutes share denominator. Membership comes straight from the fact table: the legacy
    # `id IN (SELECT id FROM <dimension>_values)` re-joins the materialized `selected` CTE, and
    # the planner (which sees ~100 rows for its function-wrapped date filters) picks a nested
    # loop that rescans it per row. That is quadratic and timed out on all-time ranges.
    _INCLUDED_FACT = {
        "artists": "stats_artist",
        "genres": "stats_genre",
        "countries": "stats_country",
    }

    def _included(
        self, c: Connection, params: dict[str, Any], dimension: str, coverage: dict[str, Any]
    ) -> float:
        if not params["minutes"]:
            return float(coverage[dimension]["included_listens"])
        fact = self._INCLUDED_FACT.get(dimension)
        where = (
            f" WHERE id IN (SELECT id FROM {fact} WHERE generation_id={self._gen(c)})"
            if fact
            else ""
        )
        return float(
            c.execute(
                text(self._common(c) + f"SELECT coalesce(sum(w),0)::float8 FROM selected{where}"),
                params,
            ).scalar_one()
        )

    def health(self) -> dict[str, Any]:
        """All-time coverage from the current snapshot; freshness and lag stay live so the
        status still reflects ingestion, not the age of the snapshot."""
        params = self._params(StatisticsFilter(date.min, date.max, "UTC", 10))
        with self._connection() as c:
            s = self._snapshot(c)
            live = (
                c.execute(
                    text(
                        "SELECT CASE WHEN ingestion_generation > 0 THEN last_updated END AS lu, "
                        "CASE WHEN ingestion_generation > 0 THEN greatest(0, "
                        "floor(extract(epoch FROM (now()-last_updated))))::bigint END AS lag "
                        "FROM data_generation WHERE id=1"
                    )
                )
                .mappings()
                .first()
            )
            lag = live["lag"] if live else None
            return {
                "status": "ok" if lag is not None and lag <= 86400 else "degraded",
                "mode": "live",
                "last_updated": live["lu"] if live else None,
                "sync_lag_seconds": lag,
                "generation": s["generation"],
                "coverage": self._coverage(c, params, s["generation"]),
            }
