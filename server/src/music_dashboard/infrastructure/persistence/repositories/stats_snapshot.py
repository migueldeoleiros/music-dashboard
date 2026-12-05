"""Statistics snapshot persistence (contract v1): build facts, publish atomically, retire, clean.

Facts are built from the SAME CTE text as the legacy reader (`statistics_queries._common`) over
all history (UTC bounds spanning every date; `day` is dropped, readers recompute it per time
zone from `listened_at`). The whole build runs in ONE REPEATABLE READ transaction whose first
statement reads the `data_generation` source key, so the key describes exactly the data used.

Fact shapes (all rows carry `generation_id`; see migration 0012):

* stats_listen(id, listened_at, w_min, mbids, names): `w_min` = minutes weight of the listen.
* stats_artist(id, key, label, mbid, state, weight): weight is the 1/N credit split (listens
  mode); minutes mode uses `w_min` per credit at read time (as artist_values does).
* stats_track / stats_album(id, key, label, mbid, state): weight is 1 or `w_min` at read time.
* stats_genre(id, key, label, mbid, state, weight): vote weights for pies/evolution.
* stats_genre_rank(id, key, label, mbid, state): DISTINCT genre per listen (rankings only);
  read-time weight is 1 (listens) or `w_min` (minutes), same as `genre_ranking_values`.
* stats_country(id, key, mbid uuid, code, n): one row per country-resolved credit (artist
  identity key + mbid); n = number of such credits of the listen; weight = w / n.
* stats_artist.weight / stats_genre.weight are numeric (exact; no float8 rounding).
* stats_generation.source_last_updated: data_generation.last_updated read in the build tx.
* stats_label_evidence(kind, entity_id, folded, title, src): ranking label evidence per entity id
  over ALL history. kind release/release_group (albums, history wins over cache per id) and
  recording (tracks, history only). The reader groups it by the ranking bucket's ids inside the
  requested range, so range-dependent decisions (named buckets, conflicts) stay at read time.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from sqlalchemy import Connection, Engine, text

from music_dashboard.domain.statistics.policies import COUNTRY_CODES
from music_dashboard.infrastructure.persistence.statistics_queries import (
    CASEFOLD,
    FOLD,
    WHITESPACE,
    _common,
)

FACT_TABLES = (
    "stats_listen",
    "stats_artist",
    "stats_track",
    "stats_album",
    "stats_genre",
    "stats_genre_rank",
    "stats_country",
    "stats_label_evidence",
)
RETAIN_PUBLISHED = 2  # current + 1 previous
CLEANUP_BATCH = 50_000
TICK_LOCK = 0x5374617473  # 'Stats'; serializes snapshot workers

# name -> (columns, SELECT over the statement prefix, minutes mode of the prefix)
FACTS: dict[str, tuple[str, str, bool]] = {
    "stats_listen": (
        "id, listened_at, w_min, recording_mbid, release_mbid, release_group_mbid, "
        "artist_name, track_name, release_name",
        "SELECT id, listened_at, w, recording_mbid, release_mbid, release_group_mbid, "
        "artist_name, track_name, release_name FROM selected",
        True,
    ),
    "stats_artist": (
        "id, key, label, mbid, state, weight",
        "SELECT id, key, label, mbid, state, weight FROM artist_values",
        False,
    ),
    "stats_track": (
        "id, key, label, mbid, state",
        "SELECT id, key, label, mbid, state FROM track_values",
        False,
    ),
    "stats_album": (
        "id, key, label, mbid, state",
        "SELECT id, key, label, mbid, state FROM album_values",
        False,
    ),
    "stats_genre": (
        "id, key, label, mbid, state, weight",
        "SELECT id, key, label, mbid, state, weight FROM genre_values",
        False,
    ),
    "stats_genre_rank": (
        "id, key, label, mbid, state",
        "SELECT id, key, label, mbid, state FROM genre_ranking_values",
        False,
    ),
    "stats_country": (
        "id, key, mbid, code, n",
        "SELECT c.id, c.key, CAST(c.mbid AS uuid), c.code, count(*) OVER (PARTITION BY c.id) "
        "FROM country_credits c",
        False,
    ),
}

# Range-independent: no `selected`. Mirrors `_evidence` (statistics_queries) per entity id.
EVIDENCE_SQL = f"""
INSERT INTO stats_label_evidence (generation_id, kind, entity_id, folded, title, src)
WITH raw AS MATERIALIZED (
 SELECT 'release' AS kind, release_mbid AS id, release_name AS name, 'history' AS src
   FROM listens WHERE release_mbid IS NOT NULL AND release_name IS NOT NULL
 UNION SELECT 'release_group', release_group_mbid, release_name, 'history'
   FROM listens WHERE release_group_mbid IS NOT NULL AND release_name IS NOT NULL
 UNION SELECT 'recording', recording_mbid, track_name, 'history'
   FROM listens WHERE recording_mbid IS NOT NULL AND track_name IS NOT NULL
 UNION SELECT c.entity_type, c.entity_mbid, c.title, 'cache' FROM release_title_cache c
   WHERE c.entity_type IN ('release', 'release_group') AND EXISTS (
     SELECT 1 FROM listens l WHERE CASE c.entity_type WHEN 'release' THEN l.release_mbid
       ELSE l.release_group_mbid END = c.entity_mbid)
), folded AS MATERIALIZED (
 SELECT r.kind, r.id, r.name, r.src, f.folded FROM raw r
 JOIN (SELECT name, {FOLD} AS folded FROM (SELECT DISTINCT name FROM raw) d) f
   ON f.name = r.name WHERE f.folded <> ''
)
SELECT :gid, e.kind, e.id, e.folded, btrim(e.name, :whitespace), e.src FROM folded e
WHERE e.src = 'history' OR NOT EXISTS (
  SELECT 1 FROM folded h WHERE h.kind = e.kind AND h.id = e.id AND h.src = 'history')
"""

SOURCE_SQL = """SELECT ingestion_generation, enrichment_generation, identity_generation
                FROM data_generation WHERE id = 1"""
Key = tuple[int, int, int]


def is_newer(new: Key, current: Key | None) -> bool:
    """Strictly newer: no component went back and at least one advanced."""
    return current is None or (
        new != current and all(n >= o for n, o in zip(new, current, strict=True))
    )


class StatsSnapshotRepository:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    # -- reads -----------------------------------------------------------------------------
    def source_key(self, c: Connection) -> Key:
        row = c.execute(text(SOURCE_SQL)).one_or_none()
        return (int(row[0]), int(row[1]), int(row[2])) if row else (0, 0, 0)

    def current(self, c: Connection) -> tuple[int, Key] | None:
        row = c.execute(
            text(
                "SELECT id, source_ingestion, source_enrichment, source_identity "
                "FROM stats_generation WHERE status = 'published' ORDER BY id DESC LIMIT 1"
            )
        ).one_or_none()
        return None if row is None else (row[0], (row[1], row[2], row[3]))

    def needs_build(self) -> bool:
        """Source key is strictly newer than the current published one (or none is published).
        A key that differs but is not newer (counters went back, e.g. a restored database)
        could never publish, so it must not trigger a rebuild on every tick."""
        with self.engine.connect() as c:
            key = self.source_key(c)
            current = self.current(c)
        return is_newer(key, None if current is None else current[1])

    # -- build -----------------------------------------------------------------------------
    def build(self) -> int:
        """Build one complete generation (status 'building'); returns its id. All-or-nothing:
        any failure rolls the transaction back, so no partial generation row or fact exists."""
        started = time.monotonic()
        with self.engine.connect().execution_options(isolation_level="REPEATABLE READ") as c:
            key = self.source_key(c)  # first statement: fixes the snapshot
            last_updated = c.execute(
                text("SELECT last_updated FROM data_generation WHERE id = 1")
            ).scalar_one_or_none()
            for setting in ("statement_timeout = 0", "jit = off", "enable_mergejoin = off"):
                c.execute(text(f"SET LOCAL {setting}"))
            gid = int(
                c.execute(
                    text(
                        "INSERT INTO stats_generation (source_ingestion, source_enrichment, "
                        "source_identity, source_last_updated, status) "
                        "VALUES (:i, :e, :d, :u, 'building') RETURNING id"
                    ),
                    {"i": key[0], "e": key[1], "d": key[2], "u": last_updated},
                ).scalar_one()
            )
            params: dict[str, Any] = {
                "from_date": "0001-01-01",
                "to_date": "9999-12-31",
                "tz": "UTC",
                "limit": 10,
                "casefold": CASEFOLD,
                "whitespace": WHITESPACE,
                "country_codes": COUNTRY_CODES,
                "country": None,
                "gid": gid,
            }
            for name, (columns, select, minutes) in FACTS.items():
                c.execute(
                    text(
                        f"INSERT INTO {name} (generation_id, {columns}) "
                        + _common(c)
                        + select.replace("SELECT ", "SELECT :gid, ", 1)
                    ),
                    {**params, "minutes": minutes},
                )
            c.execute(text(EVIDENCE_SQL), params)
            count = c.execute(
                text("SELECT count(*) FROM stats_listen WHERE generation_id = :g"), {"g": gid}
            ).scalar_one()
            c.execute(
                text(
                    "UPDATE stats_generation SET listen_count = :n, build_seconds = :s "
                    "WHERE id = :g"
                ),
                {"n": count, "s": time.monotonic() - started, "g": gid},
            )
            for name in FACT_TABLES:
                c.execute(text(f"ANALYZE {name}"))
            c.commit()
        return gid

    # -- publish ---------------------------------------------------------------------------
    def publish(self, gid: int) -> bool:
        """Atomically publish `gid` iff its source key is strictly newer than the current one
        (and its id is newer). A rejected build is retired. Older published generations beyond
        the retention window are retired in the same transaction."""
        with self.engine.begin() as c:
            c.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": TICK_LOCK + 1})
            row = c.execute(
                text(
                    "SELECT source_ingestion, source_enrichment, source_identity "
                    "FROM stats_generation WHERE id = :g AND status = 'building' FOR UPDATE"
                ),
                {"g": gid},
            ).one_or_none()
            if row is None:
                return False
            current = self.current(c)
            new_key: Key = (row[0], row[1], row[2])
            ok = current is None or (gid > current[0] and is_newer(new_key, current[1]))
            if not ok:
                c.execute(
                    text("UPDATE stats_generation SET status = 'retired' WHERE id = :g"),
                    {"g": gid},
                )
                return False
            c.execute(
                text("UPDATE stats_generation SET status = 'published' WHERE id = :g"),
                {"g": gid},
            )
            c.execute(
                text(
                    "UPDATE stats_generation SET status = 'retired' WHERE status = 'published' "
                    "AND id NOT IN (SELECT id FROM stats_generation WHERE status = 'published' "
                    "ORDER BY id DESC LIMIT :keep)"
                ),
                {"keep": RETAIN_PUBLISHED},
            )
        return True

    # -- cleanup ---------------------------------------------------------------------------
    def retire_orphans(self) -> None:
        """Only valid while holding the tick lock: a 'building' row is a crashed publish."""
        with self.engine.begin() as c:
            c.execute(
                text("UPDATE stats_generation SET status = 'retired' WHERE status = 'building'")
            )

    def cleanup(self, batch: int = CLEANUP_BATCH) -> int:
        """Delete fact rows of retired generations in batches (one short tx per batch).
        Published and building generations are never selected. Returns rows deleted."""
        deleted = 0
        with self.engine.connect() as c:
            retired = list(
                c.execute(
                    text("SELECT id FROM stats_generation WHERE status = 'retired' ORDER BY id")
                ).scalars()
            )
            c.commit()
        for gid in retired:
            for table in FACT_TABLES:
                while True:
                    with self.engine.begin() as c:
                        n = c.execute(
                            text(
                                f"DELETE FROM {table} WHERE ctid IN (SELECT ctid FROM {table} "
                                "WHERE generation_id = :g AND generation_id IN (SELECT id "
                                "FROM stats_generation WHERE status = 'retired') LIMIT :n)"
                            ),
                            {"g": gid, "n": batch},
                        ).rowcount
                    deleted += n
                    if n < batch:
                        break
        return deleted

    def tick(self, batch: int = CLEANUP_BATCH) -> str:
        with self.engine.connect() as lock:
            if not lock.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": TICK_LOCK}):
                lock.commit()
                return "busy"
            lock.commit()
            try:
                self.retire_orphans()
                outcome = "current"
                if self.needs_build():
                    gid = self.build()
                    outcome = "published" if self.publish(gid) else "rejected"
                    logging.info("Stats snapshot %s: generation=%s", outcome, gid)
                self.cleanup(batch)
                return outcome
            finally:
                lock.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": TICK_LOCK})
                lock.commit()
