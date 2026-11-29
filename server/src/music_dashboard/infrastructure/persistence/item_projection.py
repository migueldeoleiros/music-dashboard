# ruff: noqa: E501
"""`entity_row_projection` / `entity_bucket_primary` writer for songs and albums (contract §16.1, §16.4).

Per (atom, legacy key) MEMBERSHIP (song atom = recording MBID else Pair key; album atom =
coalesce(rg, rel) id else Pair key) the LEGACY key is the key the Phase 2 (artist-map-aware) reader
emits for that atom's listens in that tier; an atom whose listens fall in several tiers has one row
per tier (`dominant_occurrences` = its listens in that tier) and the partition/separation applies to
every one of them. `is_dominant` marks the tier with most listens: search/eligibility display only. It is computed by the very statement text readers use (`COMMON_MAPPED`, imported read-only;
only its `selected` CTE is replaced to scope the listens), so T-K parity is structural.
`auto_key`/`row_key` are then derived by SQL `entity_projection_apply(type)`.

Public API (all take the caller's writer `Connection`/transaction):

* `refresh(c, entity_type, listen_ids=None, *, atoms=None, params=None) -> dict`
    full recompute when `listen_ids is None and atoms is None` (sets `projection_ready = true`);
    otherwise an incremental, cluster-scoped recompute for the atoms of `listen_ids`
    (a `list[int]` or an SQL string returning listen ids, with `params`) plus the extra `atoms`
    (pre-change atoms, e.g. from `touched_atoms` before an update/delete). Incremental is skipped
    (returns mode `skipped`) when `projection_ready` is false; it flips `projection_ready` to false
    when the type's index is not ready (mates are looked up through the index).
* `touched_atoms(c, entity_type, ids_sql, params=None) -> list[str]` atoms of the listens right now.
* `after_listen_change(c, ids_sql, params, pre)` / `before_listen_change(c, ids_sql, params)`: hooks
  used by the sync writers for both types (`pre` is what `before_listen_change` returned).
* `ensure_fresh(c) -> dict[str, str]`: full refresh of every type whose `projection_ready` is false.

Incremental limits (documented, repaired by any full refresh / `ensure_fresh` / rebuild): Pair atoms
are found among listens through a `lower(btrim(name))` prefilter (non-ASCII folds use `md_fold`), and
the album cluster of a touched atom is its index name-mates (artist fold + album fold) plus the atoms
sharing a legacy key; clusters above `FULL_THRESHOLD` atoms fall back to a full refresh.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

from sqlalchemy import Connection, text

from music_dashboard.infrastructure.persistence import identity_index
from music_dashboard.infrastructure.persistence.statistics_queries import (
    CASEFOLD,
    COMMON_MAPPED,
    WHITESPACE,
)

TYPES = ("song", "album")
FULL_THRESHOLD = 3000
_MARK = "), names AS ("
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

assert _MARK in COMMON_MAPPED  # the shared Phase 2 text; only its `selected` CTE is replaced


def _check(entity_type: str) -> str:
    if entity_type not in TYPES:
        raise ValueError(f"unknown item type {entity_type!r}")
    return entity_type


def _statement(entity_type: str, scope_pred: str, atom_filter: str) -> str:
    """Temp-table statement: one row per atom with dominant legacy key, counts and bucket info."""
    song = entity_type == "song"
    vals = "track_values" if song else "album_values"
    col = "track_name" if song else "release_name"
    atom_id = (
        "l.recording_mbid::text" if song else "coalesce(l.release_group_mbid, l.release_mbid)::text"
    )
    head = (
        "CREATE TEMP TABLE md_proj_new ON COMMIT DROP AS "
        "WITH selected AS MATERIALIZED (SELECT l.*, l.listened_at::date AS day, 1.0 AS w "
        f"FROM listens l WHERE {scope_pred}\n"
    )
    body = COMMON_MAPPED[COMMON_MAPPED.index(_MARK) :]
    return (
        head
        + body
        + f"""
, lr AS (
 SELECT x.id, x.atom, x.lk, x.pkey FROM (
  SELECT l.id, v.key AS lk,
   coalesce({atom_id}, CASE WHEN coalesce(n.folded,'') <> '' AND coalesce(a.folded,'') <> ''
        THEN 'name:' || jsonb_build_array(a.folded, n.folded)::text END) AS atom,
   CASE WHEN p0.listen_id IS NOT NULL
        THEN coalesce(p0.artist_mbid::text, 'name:' || coalesce(pn.folded, ''))
        ELSE 'name:' || coalesce(a.folded, '') END AS pkey
  FROM selected l JOIN {vals} v ON v.id = l.id
  LEFT JOIN normalized n ON n.name = l.{col}
  LEFT JOIN normalized a ON a.name = l.artist_name
  LEFT JOIN LATERAL (SELECT q.listen_id, q.artist_mbid, q.artist_name FROM listen_artists q
   WHERE q.listen_id = l.id AND q.position = 0 LIMIT 1) p0 ON true
  LEFT JOIN normalized pn ON pn.name = p0.artist_name) x
 WHERE x.atom IS NOT NULL {atom_filter}
), kc AS (
 SELECT atom, lk, count(*) AS c FROM lr GROUP BY atom, lk
), dom AS (
 SELECT atom, lk AS legacy_key, c AS dominant, sum(c) OVER (PARTITION BY atom) AS occ,
        row_number() OVER (PARTITION BY atom ORDER BY c DESC, lk) = 1 AS is_dominant
 FROM kc
), bk AS (
 SELECT atom, count(DISTINCT pkey) FILTER (WHERE pkey <> 'name:') AS dp,
        (array_agg(DISTINCT pkey) FILTER (WHERE pkey <> 'name:'))[1:3] AS pk
 FROM lr WHERE atom LIKE 'name:[%' GROUP BY atom
)
SELECT d.atom, d.legacy_key, d.dominant, d.occ, d.is_dominant, bk.dp, bk.pk FROM dom d LEFT JOIN bk ON bk.atom = d.atom"""
    )


def _params() -> dict[str, Any]:
    return {"casefold": CASEFOLD, "whitespace": WHITESPACE, "country_codes": [], "minutes": False}


def _lock_for_write(c: Connection) -> None:
    identity_index.lock_shared(c)
    c.execute(text("INSERT INTO data_generation (id) VALUES (1) ON CONFLICT (id) DO NOTHING"))
    c.execute(text("SELECT 1 FROM data_generation WHERE id = 1 FOR UPDATE"))


def _state(c: Connection, entity_type: str) -> tuple[bool, bool]:
    row = c.execute(
        text(
            "SELECT index_ready, projection_ready FROM entity_search_state WHERE entity_type = :t"
        ),
        {"t": entity_type},
    ).one_or_none()
    return (bool(row[0]), bool(row[1])) if row else (False, False)


def touched_atoms(
    c: Connection, entity_type: str, ids_sql: str, params: dict[str, Any] | None = None
) -> list[str]:
    _check(entity_type)
    sql = f"WITH {identity_index.item_agg(entity_type, ids_sql)} SELECT DISTINCT atom FROM al"
    p = {"ws": WHITESPACE, **(params or {})}
    return list(c.execute(text(sql), p).scalars())


def before_listen_change(
    c: Connection, ids_sql: str, params: dict[str, Any] | None = None
) -> dict[str, list[str]]:
    """Atoms of the listens about to change/vanish (call BEFORE the change)."""
    return {t: touched_atoms(c, t, ids_sql, params) for t in TYPES}


def after_listen_change(
    c: Connection,
    ids_sql: str | None,
    params: dict[str, Any] | None,
    pre: dict[str, list[str]],
) -> None:
    """Incremental projection refresh for both types (same transaction as the listen change)."""
    for t in TYPES:
        refresh(c, t, ids_sql, atoms=pre.get(t), params=params)


def _pair_filters(entity_type: str, atoms: Sequence[str]) -> tuple[list[str], list[str]]:
    """(ascii title folds, other title folds) of the Pair atoms."""
    plain: list[str] = []
    other: list[str] = []
    for a in atoms:
        if not a.startswith("name:["):
            continue
        try:
            v = json.loads(a[5:])
        except ValueError:
            continue
        if len(v) != 2:
            continue
        t = str(v[1])
        (plain if t.isascii() else other).append(t.lower() if t.isascii() else t)
    return plain, other


def _incremental_pred(
    entity_type: str, atoms: Sequence[str], ids_sql: str | None, params: dict[str, Any]
) -> tuple[str, dict[str, Any]]:
    song = entity_type == "song"
    col = "track_name" if song else "release_name"
    ids = [a for a in atoms if _UUID.match(a)]
    plain, other = _pair_filters(entity_type, atoms)
    preds: list[str] = []
    p = dict(params)
    if ids_sql:
        preds.append(f"l.id IN ({ids_sql})")
    if ids:
        p["m_ids"] = ids
        if song:
            preds.append("l.recording_mbid = ANY(CAST(:m_ids AS uuid[]))")
        else:
            preds.append(
                "(l.release_group_mbid = ANY(CAST(:m_ids AS uuid[])) "
                "OR l.release_mbid = ANY(CAST(:m_ids AS uuid[])))"
            )
    idless = (
        "l.recording_mbid IS NULL"
        if song
        else "l.release_group_mbid IS NULL AND l.release_mbid IS NULL"
    )
    if plain:
        p["m_plain"] = plain
        preds.append(f"({idless} AND lower(btrim(l.{col}, :m_ws)) = ANY(:m_plain))")
        p["m_ws"] = WHITESPACE
    if other:
        p["m_other"] = other
        preds.append(f"({idless} AND public.md_fold(l.{col}) = ANY(:m_other))")
    return (" OR ".join(preds) or "false"), p


def _cluster(c: Connection, entity_type: str, atoms: set[str]) -> set[str]:
    """Touched atoms plus the album cluster mates (index name-mates, shared legacy keys)."""
    out = set(atoms)
    if entity_type != "album" or not atoms:
        return out
    arr = sorted(atoms)
    out.update(
        c.execute(
            text(
                "SELECT DISTINCT j.key FROM entity_identity_index i "
                "JOIN entity_identity_index j ON j.entity_type = 'album' "
                "AND j.artist_fold = i.artist_fold AND j.fold = i.fold AND j.listens > 0 "
                "WHERE i.entity_type = 'album' AND i.key = ANY(:a) AND i.artist_fold IS NOT NULL "
                "AND i.fold <> '' LIMIT :cap"
            ),
            {"a": arr, "cap": FULL_THRESHOLD + 1},
        ).scalars()
    )
    out.update(
        c.execute(
            text(
                "SELECT p.atom FROM entity_row_projection p WHERE p.entity_type = 'album' "
                "AND p.legacy_key IN (SELECT q.legacy_key FROM entity_row_projection q "
                "WHERE q.entity_type = 'album' AND q.atom = ANY(:a)) LIMIT :cap"
            ),
            {"a": arr, "cap": FULL_THRESHOLD + 1},
        ).scalars()
    )
    return out


def refresh(
    c: Connection,
    entity_type: str,
    listen_ids: Sequence[int] | str | None = None,
    *,
    atoms: Sequence[str] | None = None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Recompute projection rows (see module docstring). Returns `{mode, atoms}`."""
    _check(entity_type)
    full = listen_ids is None and atoms is None
    index_ready, proj_ready = _state(c, entity_type)
    if not full:
        if not proj_ready:
            return {"mode": "skipped", "atoms": 0}
        if not index_ready:
            c.execute(
                text(
                    "UPDATE entity_search_state SET projection_ready = false, updated_at = now() "
                    "WHERE entity_type = :t"
                ),
                {"t": entity_type},
            )
            return {"mode": "skipped", "atoms": 0}
    _lock_for_write(c)
    p = {**_params(), "t": entity_type}
    scope: set[str] = set()
    pred = "true"
    atom_filter = ""
    ids_sql: str | None = None
    if not full:
        user = dict(params or {})
        if isinstance(listen_ids, str):
            ids_sql = listen_ids
        elif listen_ids:
            ids_sql = "SELECT unnest(CAST(:m_lids AS bigint[]))"
            user["m_lids"] = list(listen_ids)
        a0 = set(atoms or [])
        if ids_sql:
            a0.update(touched_atoms(c, entity_type, ids_sql, user))
        scope = _cluster(c, entity_type, a0)
        if not scope:
            return {"mode": "incremental", "atoms": 0}
        if len(scope) > FULL_THRESHOLD:
            # Bulk batch: a full refresh per batch would dominate an import. Defer it: readers
            # degrade to the manual map until `ensure_fresh` (run once per sync run) refreshes.
            c.execute(
                text(
                    "UPDATE entity_search_state SET projection_ready = false, updated_at = now() "
                    "WHERE entity_type = :t"
                ),
                {"t": entity_type},
            )
            return {"mode": "deferred", "atoms": len(scope)}
        pred, extra = _incremental_pred(entity_type, sorted(scope), ids_sql, user)
        p.update(extra)
        p["m_atoms"] = sorted(scope)
        atom_filter = "AND x.atom = ANY(:m_atoms)"
    c.execute(text("DROP TABLE IF EXISTS md_proj_new"))
    jit = c.execute(text("SELECT current_setting('jit')")).scalar_one()
    c.execute(text("SELECT set_config('jit', 'off', true)"))  # JIT dominates small batches
    hj = c.execute(text("SELECT current_setting('enable_hashjoin')")).scalar_one()
    if not full:
        # The reader text is planned for ~10k `selected` rows; hash joins then scan every
        # listen_artists/listens row per sync batch (10x-20x slower than index probes).
        c.execute(text("SELECT set_config('enable_hashjoin', 'off', true)"))
    c.execute(text(_statement(entity_type, pred, atom_filter)), p)
    c.execute(text("SELECT set_config('jit', :j, true)"), {"j": jit})
    c.execute(text("SELECT set_config('enable_hashjoin', :h, true)"), {"h": hj})
    scoped = "" if full else "AND p.atom = ANY(:m_atoms)"
    n = c.execute(
        text(
            "INSERT INTO entity_row_projection AS p (entity_type, atom, legacy_key, auto_key, row_key, "
            "dominant_occurrences, occurrences, is_dominant) "
            "SELECT :t, d.atom, d.legacy_key, d.legacy_key, d.legacy_key, d.dominant, d.occ, d.is_dominant "
            "FROM md_proj_new d ON CONFLICT (entity_type, atom, legacy_key) DO UPDATE SET "
            "dominant_occurrences = EXCLUDED.dominant_occurrences, "
            "occurrences = EXCLUDED.occurrences, is_dominant = EXCLUDED.is_dominant"
        ),
        p,
    ).rowcount
    c.execute(
        text(
            "DELETE FROM entity_row_projection p WHERE p.entity_type = :t "
            f"{scoped} AND NOT EXISTS (SELECT 1 FROM md_proj_new d "
            "WHERE d.atom = p.atom AND d.legacy_key = p.legacy_key)"
        ),
        p,
    )
    c.execute(
        text(
            "INSERT INTO entity_bucket_primary AS b (entity_type, bucket_key, distinct_primary, primary_keys) "
            "SELECT :t, d.atom, coalesce(d.dp, 0), coalesce(d.pk, '{}') FROM md_proj_new d "
            "WHERE d.atom LIKE 'name:[%' AND d.is_dominant ON CONFLICT (entity_type, bucket_key) DO UPDATE SET "
            "distinct_primary = EXCLUDED.distinct_primary, primary_keys = EXCLUDED.primary_keys"
        ),
        p,
    )
    c.execute(
        text(
            "DELETE FROM entity_bucket_primary b WHERE b.entity_type = :t "
            f"{scoped.replace('p.atom', 'b.bucket_key')} "
            "AND NOT EXISTS (SELECT 1 FROM md_proj_new d WHERE d.atom = b.bucket_key)"
        ),
        p,
    )
    c.execute(text("DROP TABLE md_proj_new"))
    c.execute(text("SELECT public.entity_projection_apply(:t)"), p)
    if full:
        c.execute(
            text(
                "UPDATE entity_search_state SET projection_ready = true, updated_at = now() "
                "WHERE entity_type = :t"
            ),
            p,
        )
    return {"mode": "full" if full else "incremental", "atoms": int(n)}


def ensure_fresh(c: Connection) -> dict[str, str]:
    """Full refresh of every item type whose projection is not ready (sync ticks, host tool)."""
    out: dict[str, str] = {}
    for t in TYPES:
        _, ready = _state(c, t)
        if ready:
            out[t] = "fresh"
            continue
        refresh(c, t)
        out[t] = "refreshed"
    return out
