"""`entity_identity_index` / `entity_identity_words` maintenance (artists, songs, albums), contract §11.4, §12.5.6, songs/albums §7, §9.5, §16.4.

One shared key-domain fragment (`artist_listen_keys`): per listen one key per `listen_artists` row
(`mbid`, else `name:` + fold) plus, for listens with NO credit rows, `name:` + fold(listens.artist_name).
Empty-fold name keys are unresolved and never indexed.

Maintenance is delta based (sub before / add after a writer changes a set of listens) under a
shared advisory lock; backfill/rebuild recompute exact counts under the exclusive lock, so the two
can never interleave inside one batch.

Songs/albums (`entity_type` argument of every public function, default `artist`): one index row per
ATOM (song = recording MBID else Pair key `name:[artist fold,title fold]`; album =
`coalesce(release_group_mbid, release_mbid)` else Pair key). Listens whose Pair key would be invalid
(blank artist or blank title fold) have no atom. Rows carry title fold/label/labels, `artist_*`
(primary credit), `album_label` (songs), `track_count` (albums), `duration_ms` (songs); words carry
`field` 0 (title) / 1 (artist). Deltas keep counts exact; `track_count` only widens on deltas and
becomes exact on backfill/recompute. Backfill cursor + `index_ready` live per type in
`entity_search_state`. `first_at`/`last_at` and labels only ever widen on deltas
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


ENTITY_TYPES = ("artist", "song", "album")


def _check(entity_type: str) -> str:
    if entity_type not in ENTITY_TYPES:
        raise ValueError(f"unknown entity type {entity_type!r}")
    return entity_type


def item_agg(entity_type: str, ids: str | None = None) -> str:
    """CTE chain ending in `agg` (one row per song/album atom). `ids` = SQL of listen ids or None."""
    song = entity_type == "song"
    atom_id = (
        "l.recording_mbid::text" if song else "coalesce(l.release_group_mbid, l.release_mbid)::text"
    )
    title_col = "l.track_name" if song else "l.release_name"
    missing = "[Missing title]" if song else "[Missing album]"
    scope = f"WHERE l.id IN ({ids})" if ids else ""
    extra = (
        "max(rd.duration_ms) AS duration_ms, NULL::integer AS track_count"
        if song
        else "NULL::integer AS duration_ms, "
        "count(DISTINCT CASE WHEN md_fold(a.track_name) <> '' "
        "THEN coalesce(a.recording_mbid::text, md_fold(a.track_name)) END)::integer AS track_count"
    )
    dur_join = (
        "LEFT JOIN recording_durations rd ON rd.recording_mbid = a.recording_mbid" if song else ""
    )
    return f"""
 al AS (
  SELECT x.* FROM (
   SELECT l.id AS listen_id, l.listened_at, l.track_name, l.release_name, l.recording_mbid,
          l.artist_name AS raw_artist, {title_col} AS title,
          coalesce({atom_id}, CASE WHEN f.tf <> '' AND f.af <> ''
                    THEN 'name:' || jsonb_build_array(f.af, f.tf)::text END) AS atom,
          coalesce(p.artist_name, l.artist_name) AS pname
   FROM listens l LEFT JOIN listen_artists p ON p.listen_id = l.id AND p.position = 0
   CROSS JOIN LATERAL (SELECT public.md_fold(l.artist_name) AS af, public.md_fold({title_col}) AS tf) f
   {scope}) x WHERE x.atom IS NOT NULL),
 base AS (
  SELECT a.atom AS key, count(*) AS n, min(a.listened_at) AS first_at, max(a.listened_at) AS last_at,
         min(nullif(btrim(a.title, :ws), '')) AS lab_raw,
         coalesce(array_agg(DISTINCT nullif(btrim(a.title, :ws), ''))
                  FILTER (WHERE nullif(btrim(a.title, :ws), '') IS NOT NULL), '{{}}') AS names,
         {extra}
  FROM al a {dur_join} GROUP BY a.atom),
 pn AS (
  SELECT DISTINCT ON (x.atom) x.atom, public.md_fold(x.pname) AS afold, nullif(btrim(x.pname, :ws), '') AS lab
  FROM (SELECT atom, pname, count(*) AS c FROM al GROUP BY atom, pname) x
  WHERE nullif(btrim(x.pname, :ws), '') IS NOT NULL ORDER BY x.atom, x.c DESC, x.pname),
 an AS (
  SELECT y.atom, array_agg(DISTINCT y.n) AS names FROM (
    SELECT atom, nullif(btrim(pname, :ws), '') AS n FROM al
    UNION SELECT atom, nullif(btrim(raw_artist, :ws), '') FROM al
    UNION SELECT a.atom, nullif(btrim(c.artist_name, :ws), '') FROM al a
      JOIN listen_artists c ON c.listen_id = a.listen_id) y
  WHERE y.n IS NOT NULL GROUP BY y.atom),
 ak AS (
  SELECT z.atom, (array_agg(z.k ORDER BY z.prim DESC, z.c DESC, z.k))[1:5] AS keys FROM (
    SELECT k.atom, k.k, count(DISTINCT k.listen_id) AS c, bool_or(k.pos = 0) AS prim FROM (
      SELECT a.atom, a.listen_id, c.position AS pos,
             coalesce(c.artist_mbid::text, 'name:' || public.md_fold(c.artist_name)) AS k
        FROM al a JOIN listen_artists c ON c.listen_id = a.listen_id
      UNION ALL
      SELECT a.atom, a.listen_id, 0::smallint, 'name:' || public.md_fold(a.raw_artist) FROM al a
       WHERE NOT EXISTS (SELECT 1 FROM listen_artists c WHERE c.listen_id = a.listen_id)) k
    WHERE k.k <> 'name:' GROUP BY k.atom, k.k) z GROUP BY z.atom),
 alb AS (
  SELECT DISTINCT ON (x.atom) x.atom, x.rn FROM (
    SELECT atom, nullif(btrim(release_name, :ws), '') AS rn, count(*) AS c FROM al GROUP BY 1, 2) x
  WHERE x.rn IS NOT NULL ORDER BY x.atom, x.c DESC, x.rn),
 agg AS (
  SELECT b.key, b.n, b.first_at, b.last_at, b.lab_raw,
         coalesce(b.lab_raw, '{missing}') AS label, b.names,
         pn.afold AS artist_fold, pn.lab AS artist_label, an.names AS artist_names,
         ak.keys AS artist_keys, {"alb.rn" if song else "NULL::text"} AS album_label,
         b.track_count, b.duration_ms
  FROM base b LEFT JOIN pn ON pn.atom = b.key LEFT JOIN an ON an.atom = b.key
  LEFT JOIN ak ON ak.atom = b.key LEFT JOIN alb ON alb.atom = b.key)"""


def _agg_sql(entity_type: str, ids: str | None = None) -> str:
    return _agg(keys_sql(ids)).lstrip() if entity_type == "artist" else item_agg(entity_type, ids)


def _item_upsert(etype: str, source: str = "agg") -> str:
    return f"""
 INSERT INTO entity_identity_index AS i
   (entity_type, key, kind, mbid, fold, label, labels, listens, first_at, last_at,
    artist_fold, artist_label, artist_keys, album_label, track_count, duration_ms)
 SELECT '{etype}', a.key, CASE WHEN a.key ~ :uuid THEN 'mbid' ELSE 'name' END,
        CASE WHEN a.key ~ :uuid THEN a.key::uuid END, coalesce(public.md_fold(a.lab_raw), ''), a.label,
        (SELECT array_agg(x) FROM (SELECT x FROM unnest(CASE WHEN a.lab_raw IS NULL THEN ARRAY[a.label] ELSE a.names END) x
                                   ORDER BY (x = a.label) DESC, x LIMIT 5) t),
        a.n, a.first_at, a.last_at, a.artist_fold, a.artist_label, a.artist_keys, a.album_label,
        a.track_count, a.duration_ms FROM {source} a"""


_ITEM_OVERWRITE = """
 ON CONFLICT (entity_type, key) DO UPDATE SET
   kind = EXCLUDED.kind, mbid = EXCLUDED.mbid, fold = EXCLUDED.fold, label = EXCLUDED.label,
   labels = EXCLUDED.labels, listens = EXCLUDED.listens, first_at = EXCLUDED.first_at,
   last_at = EXCLUDED.last_at, artist_fold = EXCLUDED.artist_fold,
   artist_label = EXCLUDED.artist_label, artist_keys = EXCLUDED.artist_keys,
   album_label = EXCLUDED.album_label, track_count = EXCLUDED.track_count,
   duration_ms = EXCLUDED.duration_ms"""

_NEWLAB = """(CASE WHEN EXCLUDED.fold = '' THEN i.label WHEN i.fold = '' THEN EXCLUDED.label
              ELSE least(i.label, EXCLUDED.label) END)"""

_ITEM_DELTA = f"""
 ON CONFLICT (entity_type, key) DO UPDATE SET
   listens = i.listens + EXCLUDED.listens,
   label = {_NEWLAB},
   fold = CASE WHEN i.fold = '' AND EXCLUDED.fold = '' THEN '' ELSE public.md_fold({_NEWLAB}) END,
   labels = (SELECT array_agg(x) FROM (SELECT x FROM (SELECT DISTINCT x FROM unnest(i.labels || EXCLUDED.labels) x) u
             ORDER BY (x = {_NEWLAB}) DESC, x LIMIT 5) t),
   first_at = least(i.first_at, EXCLUDED.first_at), last_at = greatest(i.last_at, EXCLUDED.last_at),
   artist_fold = coalesce(i.artist_fold, EXCLUDED.artist_fold),
   artist_label = coalesce(i.artist_label, EXCLUDED.artist_label),
   artist_keys = (SELECT array_agg(x) FROM (SELECT x FROM (SELECT DISTINCT x FROM unnest(coalesce(i.artist_keys, '{{}}') || coalesce(EXCLUDED.artist_keys, '{{}}')) x) u
                  ORDER BY (x = ANY (coalesce(i.artist_keys, '{{}}'))) DESC, x LIMIT 5) t),
   album_label = coalesce(i.album_label, EXCLUDED.album_label),
   track_count = greatest(i.track_count, EXCLUDED.track_count),
   duration_ms = coalesce(i.duration_ms, EXCLUDED.duration_ms)"""


def _item_words(etype: str, source: str = "agg") -> list[str]:
    title = f"""
 INSERT INTO entity_identity_words (entity_type, word, key, field)
 SELECT DISTINCT '{etype}', w.word, a.key, 0 FROM {source} a
 CROSS JOIN LATERAL unnest(a.names) AS nm(x)
 CROSS JOIN LATERAL regexp_split_to_table(public.md_fold(nm.x), :split) AS w(word)
 WHERE w.word <> '' ON CONFLICT DO NOTHING"""
    artist = f"""
 INSERT INTO entity_identity_words (entity_type, word, key, field)
 SELECT DISTINCT '{etype}', w.word, a.key, 1 FROM {source} a
 CROSS JOIN LATERAL unnest(coalesce(a.artist_names, '{{}}')) AS nm(x)
 CROSS JOIN LATERAL regexp_split_to_table(public.md_fold(nm.x), :split) AS w(word)
 WHERE w.word <> '' ON CONFLICT DO NOTHING"""
    return [title, artist]


def subtract(
    c: Connection, ids_sql: str, params: dict[str, Any] | None = None, entity_type: str = "artist"
) -> None:
    """Remove the contribution of the listens in `ids_sql` (call BEFORE they change/vanish)."""
    _check(entity_type)
    lock_shared(c)
    c.execute(
        text(
            f"""WITH {_agg_sql(entity_type, ids_sql)}
 UPDATE entity_identity_index i SET listens = greatest(i.listens - a.n, 0)
 FROM agg a WHERE i.entity_type = '{entity_type}' AND i.key = a.key"""
        ),
        _params(**(params or {})),
    )


def add(
    c: Connection, ids_sql: str, params: dict[str, Any] | None = None, entity_type: str = "artist"
) -> None:
    """Add the contribution of the listens in `ids_sql` (call AFTER they changed/appeared)."""
    _check(entity_type)
    lock_shared(c)
    p = _params(**(params or {}))
    if entity_type != "artist":
        c.execute(
            text(
                f"WITH {item_agg(entity_type, ids_sql)} {_item_upsert(entity_type)} {_ITEM_DELTA}"
            ),
            p,
        )
        for w in _item_words(entity_type):
            c.execute(text(f"WITH {item_agg(entity_type, ids_sql)} {w}"), p)
        return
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


def _overwrite(
    c: Connection, source_filter: str, extra: dict[str, Any], entity_type: str = "artist"
) -> int:
    p = _params(**extra)
    if entity_type != "artist":
        base = f"WITH {item_agg(entity_type)}, agg_f AS (SELECT * FROM agg {source_filter})"
        n = c.execute(
            text(f"{base} {_item_upsert(entity_type, 'agg_f')} {_ITEM_OVERWRITE}"), p
        ).rowcount
        for w in _item_words(entity_type, "agg_f"):
            c.execute(text(f"{base} {w}"), p)
        return int(n)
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


def recompute_all(c: Connection, entity_type: str = "artist") -> int:
    """Exact recompute of every key (rebuild path; caller holds the exclusive lock)."""
    _check(entity_type)
    lock_exclusive(c)
    c.execute(
        text(f"UPDATE entity_identity_index SET listens = 0 WHERE entity_type = '{entity_type}'")
    )
    return _overwrite(c, "", {}, entity_type)


def backfill_batch(
    c: Connection, limit: int = BATCH, entity_type: str = "artist"
) -> tuple[int, str | None]:
    """One resumable keyset batch in the caller's transaction. Returns (keys written, cursor)."""
    _check(entity_type)
    lock_exclusive(c)
    cursor = c.execute(
        text("SELECT backfill_cursor FROM entity_search_state WHERE entity_type = :t"),
        {"t": entity_type},
    ).scalar_one_or_none()
    p_cursor = cursor if cursor is not None else ""
    keys = (
        c.execute(
            text(
                f"""WITH {_agg_sql(entity_type)}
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
        c, "WHERE key > :cursor AND key <= :last", {"cursor": p_cursor, "last": last}, entity_type
    )
    c.execute(
        text(
            "UPDATE entity_search_state SET backfill_cursor = :c, updated_at = now() "
            "WHERE entity_type = :t"
        ),
        {"c": last, "t": entity_type},
    )
    return written, last


def finish_backfill(c: Connection, entity_type: str = "artist") -> dict[str, int]:
    """Zero index rows outside the domain, verify parity, then flip `index_ready`."""
    _check(entity_type)
    lock_exclusive(c)
    c.execute(
        text(
            f"""WITH {_agg_sql(entity_type)}
 UPDATE entity_identity_index i SET listens = 0
 WHERE i.entity_type = '{entity_type}' AND i.listens <> 0
   AND NOT EXISTS (SELECT 1 FROM agg a WHERE a.key = i.key)"""
        ),
        _params(),
    )
    result = verify(c, entity_type)
    if result["missing"] == 0 and result["mismatched"] == 0 and result["extra"] == 0:
        c.execute(
            text(
                "UPDATE entity_search_state SET index_ready = true, backfill_cursor = NULL, "
                "updated_at = now() WHERE entity_type = :t"
            ),
            {"t": entity_type},
        )
    return result


def verify(c: Connection, entity_type: str = "artist") -> dict[str, int]:
    """Index vs from-scratch derivation (counts only; labels/years may legitimately widen)."""
    _check(entity_type)
    row = (
        c.execute(
            text(
                f"""WITH {_agg_sql(entity_type)}
 SELECT (SELECT count(*) FROM agg a WHERE NOT EXISTS
           (SELECT 1 FROM entity_identity_index i WHERE i.entity_type='{entity_type}' AND i.key=a.key)) AS missing,
        (SELECT count(*) FROM agg a JOIN entity_identity_index i
           ON i.entity_type='{entity_type}' AND i.key=a.key WHERE i.listens <> a.n) AS mismatched,
        (SELECT count(*) FROM entity_identity_index i WHERE i.entity_type='{entity_type}' AND i.listens > 0
           AND NOT EXISTS (SELECT 1 FROM agg a WHERE a.key=i.key)) AS extra"""
            ),
            _params(),
        )
        .mappings()
        .one()
    )
    return {k: int(v) for k, v in row.items()}


def reset_backfill(c: Connection, entity_type: str = "artist") -> None:
    _check(entity_type)
    c.execute(
        text(
            "UPDATE entity_search_state SET index_ready = false, backfill_cursor = NULL, "
            "updated_at = now() WHERE entity_type = :t"
        ),
        {"t": entity_type},
    )
    if entity_type != "artist":
        c.execute(
            text("UPDATE entity_search_state SET projection_ready = false WHERE entity_type = :t"),
            {"t": entity_type},
        )
