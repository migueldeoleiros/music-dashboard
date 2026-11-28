"""`entity_identity_index` / `entity_identity_words` maintenance (artists), contract §11.4, §12.5.6.

One shared key-domain fragment (`artist_listen_keys`): per listen one key per `listen_artists` row
(`mbid`, else `name:` + fold) plus, for listens with NO credit rows, `name:` + fold(listens.artist_name).
Empty-fold name keys are unresolved and never indexed.

Maintenance is delta based (sub before / add after a writer changes a set of listens) under a
shared advisory lock; backfill/rebuild recompute exact counts under the exclusive lock, so the two
can never interleave inside one batch. `first_at`/`last_at` and labels only ever widen on deltas
(removals leave them); a backfill/rebuild recompute makes them exact again.
"""
# ruff: noqa: E501

from __future__ import annotations

from typing import Any

from sqlalchemy import Connection, text

from music_dashboard.domain.identity_keys import WHITESPACE

LOCK_NS = 7301
LOCK_ID = 1
UUID_RE = "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
WORD_SPLIT = "[[:space:]\\-_.,;:/&()\\[\\]\"'+!?*]+"
BATCH = 2000


def keys_sql(ids: str | None = None) -> str:
    """The shared key domain. `ids` = SQL returning listen ids to restrict to (None = all)."""
    scope_a = f"WHERE l.id IN ({ids})" if ids else ""
    scope_b = f"AND l.id IN ({ids})" if ids else ""
    return f"""
 SELECT k.listen_id, k.listened_at, k.mbid, k.name, k.key FROM (
  SELECT l.id AS listen_id, l.listened_at, a.artist_mbid AS mbid, a.artist_name AS name,
         coalesce(a.artist_mbid::text, 'name:' || public.md_fold(a.artist_name)) AS key
  FROM listens l JOIN listen_artists a ON a.listen_id = l.id {scope_a}
  UNION ALL
  SELECT l.id, l.listened_at, NULL::uuid, l.artist_name, 'name:' || public.md_fold(l.artist_name)
  FROM listens l WHERE NOT EXISTS (SELECT 1 FROM listen_artists a WHERE a.listen_id = l.id) {scope_b}
 ) k WHERE k.key <> 'name:'"""


def _agg(source: str) -> str:
    return f"""
 d AS (SELECT DISTINCT listen_id, key, mbid, name, listened_at FROM ({source}) s),
 agg AS (
  SELECT key, count(DISTINCT listen_id) AS n, min(listened_at) AS first_at, max(listened_at) AS last_at,
         min(coalesce(nullif(btrim(name, :ws), ''), '[Missing artist]')) AS label,
         array_agg(DISTINCT coalesce(nullif(btrim(name, :ws), ''), '[Missing artist]')) AS names
  FROM d GROUP BY key)"""


_UPSERT_COLS = """
 INSERT INTO entity_identity_index AS i
   (entity_type, key, kind, mbid, fold, label, labels, listens, first_at, last_at)
 SELECT 'artist', a.key, CASE WHEN a.key ~ :uuid THEN 'mbid' ELSE 'name' END,
        CASE WHEN a.key ~ :uuid THEN a.key::uuid END, public.md_fold(a.label), a.label,
        (SELECT array_agg(x) FROM (SELECT x FROM unnest(a.names) x
                                   ORDER BY (x = a.label) DESC, x LIMIT 5) t),
        a.n, a.first_at, a.last_at FROM agg a"""

_WORDS = """
 INSERT INTO entity_identity_words (entity_type, word, key)
 SELECT DISTINCT 'artist', w.word, a.key FROM agg a
 CROSS JOIN LATERAL unnest(a.names) AS nm(x)
 CROSS JOIN LATERAL regexp_split_to_table(public.md_fold(nm.x), :split) AS w(word)
 WHERE w.word <> '' ON CONFLICT DO NOTHING"""


def _params(**extra: Any) -> dict[str, Any]:
    return {"ws": WHITESPACE, "uuid": UUID_RE, "split": WORD_SPLIT, **extra}


def lock_shared(c: Connection) -> None:
    """Delta writers: shared vs backfill/rebuild, but serialized among themselves.

    Two syncs can otherwise swap artist keys (A->B and B->A) and deadlock on index rows; deltas
    are small, so a second exclusive lock (always taken after the first) costs nothing.
    """
    c.execute(text("SELECT pg_advisory_xact_lock_shared(:ns, :id)"), {"ns": LOCK_NS, "id": LOCK_ID})
    c.execute(text("SELECT pg_advisory_xact_lock(:ns, :id)"), {"ns": LOCK_NS, "id": LOCK_ID + 1})


def lock_exclusive(c: Connection) -> None:
    c.execute(text("SELECT pg_advisory_xact_lock(:ns, :id)"), {"ns": LOCK_NS, "id": LOCK_ID})


def subtract(c: Connection, ids_sql: str, params: dict[str, Any] | None = None) -> None:
    """Remove the contribution of the listens in `ids_sql` (call BEFORE they change/vanish)."""
    lock_shared(c)
    c.execute(
        text(
            f"""WITH {_agg(keys_sql(ids_sql))}
 UPDATE entity_identity_index i SET listens = greatest(i.listens - a.n, 0)
 FROM agg a WHERE i.entity_type = 'artist' AND i.key = a.key"""
        ),
        _params(**(params or {})),
    )


def add(c: Connection, ids_sql: str, params: dict[str, Any] | None = None) -> None:
    """Add the contribution of the listens in `ids_sql` (call AFTER they changed/appeared)."""
    lock_shared(c)
    p = _params(**(params or {}))
    c.execute(
        text(
            f"""WITH {_agg(keys_sql(ids_sql))}
 {_UPSERT_COLS}
 ON CONFLICT (entity_type, key) DO UPDATE SET
   listens = i.listens + EXCLUDED.listens,
   label = least(i.label, EXCLUDED.label),
   fold = public.md_fold(least(i.label, EXCLUDED.label)),
   labels = (SELECT array_agg(x) FROM (SELECT x FROM (SELECT DISTINCT x FROM unnest(i.labels || EXCLUDED.labels) x) u
             ORDER BY (x = least(i.label, EXCLUDED.label)) DESC, x LIMIT 5) t),
   first_at = least(i.first_at, EXCLUDED.first_at), last_at = greatest(i.last_at, EXCLUDED.last_at)"""
        ),
        p,
    )
    c.execute(text(f"WITH {_agg(keys_sql(ids_sql))} {_WORDS}"), p)


def _overwrite(c: Connection, source_filter: str, extra: dict[str, Any]) -> int:
    p = _params(**extra)
    n = c.execute(
        text(
            f"""WITH {_agg(keys_sql())}, agg_f AS (SELECT * FROM agg {source_filter})
 {_UPSERT_COLS.replace("FROM agg a", "FROM agg_f a")}
 ON CONFLICT (entity_type, key) DO UPDATE SET
   kind = EXCLUDED.kind, mbid = EXCLUDED.mbid, fold = EXCLUDED.fold, label = EXCLUDED.label,
   labels = EXCLUDED.labels, listens = EXCLUDED.listens, first_at = EXCLUDED.first_at,
   last_at = EXCLUDED.last_at"""
        ),
        p,
    ).rowcount
    c.execute(
        text(
            f"WITH {_agg(keys_sql())}, agg_f AS (SELECT * FROM agg {source_filter}) "
            f"{_WORDS.replace('FROM agg a', 'FROM agg_f a')}"
        ),
        p,
    )
    return int(n)


def recompute_all(c: Connection) -> int:
    """Exact recompute of every key (rebuild path; caller holds the exclusive lock)."""
    lock_exclusive(c)
    c.execute(text("UPDATE entity_identity_index SET listens = 0 WHERE entity_type = 'artist'"))
    return _overwrite(c, "", {})


def backfill_batch(c: Connection, limit: int = BATCH) -> tuple[int, str | None]:
    """One resumable keyset batch in the caller's transaction. Returns (keys written, cursor)."""
    lock_exclusive(c)
    cursor = c.execute(
        text("SELECT backfill_cursor FROM entity_search_state WHERE entity_type = 'artist'")
    ).scalar_one_or_none()
    p_cursor = cursor if cursor is not None else ""
    keys = (
        c.execute(
            text(
                f"""WITH {_agg(keys_sql())}
 SELECT key FROM agg WHERE key > :cursor ORDER BY key LIMIT :n"""
            ),
            _params(cursor=p_cursor, n=limit),
        )
        .scalars()
        .all()
    )
    if not keys:
        return 0, cursor
    last = keys[-1]
    written = _overwrite(
        c, "WHERE key > :cursor AND key <= :last", {"cursor": p_cursor, "last": last}
    )
    c.execute(
        text(
            "UPDATE entity_search_state SET backfill_cursor = :c, updated_at = now() "
            "WHERE entity_type = 'artist'"
        ),
        {"c": last},
    )
    return written, last


def finish_backfill(c: Connection) -> dict[str, int]:
    """Zero index rows outside the domain, verify parity, then flip `index_ready`."""
    lock_exclusive(c)
    c.execute(
        text(
            f"""WITH {_agg(keys_sql())}
 UPDATE entity_identity_index i SET listens = 0
 WHERE i.entity_type = 'artist' AND i.listens <> 0
   AND NOT EXISTS (SELECT 1 FROM agg a WHERE a.key = i.key)"""
        ),
        _params(),
    )
    result = verify(c)
    if result["missing"] == 0 and result["mismatched"] == 0 and result["extra"] == 0:
        c.execute(
            text(
                "UPDATE entity_search_state SET index_ready = true, backfill_cursor = NULL, "
                "updated_at = now() WHERE entity_type = 'artist'"
            )
        )
    return result


def verify(c: Connection) -> dict[str, int]:
    """Index vs from-scratch derivation (counts only; labels/years may legitimately widen)."""
    row = (
        c.execute(
            text(
                f"""WITH {_agg(keys_sql())}
 SELECT (SELECT count(*) FROM agg a WHERE NOT EXISTS
           (SELECT 1 FROM entity_identity_index i WHERE i.entity_type='artist' AND i.key=a.key)) AS missing,
        (SELECT count(*) FROM agg a JOIN entity_identity_index i
           ON i.entity_type='artist' AND i.key=a.key WHERE i.listens <> a.n) AS mismatched,
        (SELECT count(*) FROM entity_identity_index i WHERE i.entity_type='artist' AND i.listens > 0
           AND NOT EXISTS (SELECT 1 FROM agg a WHERE a.key=i.key)) AS extra"""
            ),
            _params(),
        )
        .mappings()
        .one()
    )
    return {k: int(v) for k, v in row.items()}


def reset_backfill(c: Connection) -> None:
    c.execute(
        text(
            "UPDATE entity_search_state SET index_ready = false, backfill_cursor = NULL, "
            "updated_at = now() WHERE entity_type = 'artist'"
        )
    )
