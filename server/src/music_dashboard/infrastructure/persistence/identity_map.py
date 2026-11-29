"""Snapshot-local helpers for readers of the effective identity map (rule R-SNAP).

Readers call these inside their own REPEATABLE READ transaction so graph, generation and
listens come from one snapshot.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Connection, text

ARTIST = "artist"


def has_effective_map(c: Connection, entity_type: str = ARTIST) -> bool:
    """False => every reader may use its legacy (byte-identical) computation."""
    return bool(
        c.execute(
            text("SELECT EXISTS (SELECT 1 FROM entity_effective_map WHERE entity_type = :t)"),
            {"t": entity_type},
        ).scalar_one()
    )


@dataclass(frozen=True)
class MapFlags:
    """Which identity stages the snapshot needs. All False => the Phase 2 SQL text, unchanged."""

    artist: bool = False
    song: bool = False  # song rules exist (manual map or separations)
    album: bool = False

    @property
    def any(self) -> bool:
        return self.artist or self.song or self.album


def map_flags(c: Connection) -> MapFlags:
    """One round trip with cheap EXISTS probes in the page's own snapshot (rule R-SNAP)."""
    row = c.execute(
        text(
            """SELECT
 EXISTS (SELECT 1 FROM entity_effective_map WHERE entity_type='artist'),
 EXISTS (SELECT 1 FROM entity_effective_map WHERE entity_type='song')
  OR EXISTS (SELECT 1 FROM entity_separation_rules WHERE entity_type='song'),
 EXISTS (SELECT 1 FROM entity_effective_map WHERE entity_type='album')
  OR EXISTS (SELECT 1 FROM entity_separation_rules WHERE entity_type='album')"""
        )
    ).one()
    return MapFlags(bool(row[0]), bool(row[1]), bool(row[2]))


def resolve_root(c: Connection, key: str, entity_type: str = ARTIST) -> str:
    """Root of the group containing `key` (the key itself when ungrouped)."""
    root = c.execute(
        text(
            "SELECT canonical_key FROM entity_effective_map "
            "WHERE entity_type = :t AND member_key = :k"
        ),
        {"t": entity_type, "k": key},
    ).scalar_one_or_none()
    return root or key


@dataclass(frozen=True)
class Canon:
    key: str
    label: str
    meta_mbid: str | None
    image_key: str


def canon_lookup(c: Connection, keys: Iterable[str], entity_type: str = ARTIST) -> dict[str, Canon]:
    """member key -> canonical identity, only for the keys that belong to a group."""
    wanted = sorted({k for k in keys if k})
    if not wanted:
        return {}
    rows = c.execute(
        text(
            "SELECT member_key, canonical_key, canonical_label, meta_mbid::text AS meta, "
            "display_image_key FROM entity_effective_map "
            "WHERE entity_type = :t AND member_key = ANY(CAST(:k AS text[]))"
        ),
        {"t": entity_type, "k": wanted},
    )
    return {r[0]: Canon(r[1], r[2], r[3], r[4]) for r in rows}


def group_members(c: Connection, root: str, entity_type: str = ARTIST) -> list[str]:
    """Root first, then the other members by (depth, key). `[root]` for an ungrouped key.

    entity_effective_map has no op-order column and the API role cannot read merge ops, so
    (depth, key) is the deterministic stand-in for op order (12.3)."""
    rows = c.execute(
        text(
            "SELECT member_key FROM entity_effective_map "
            "WHERE entity_type = :t AND canonical_key = :k ORDER BY depth, member_key"
        ),
        {"t": entity_type, "k": root},
    ).scalars()
    return list(dict.fromkeys([root, *rows]))


def image_chains(
    c: Connection, keys: Iterable[str], entity_type: str = ARTIST
) -> dict[str, list[str]]:
    """Grouped member key -> artwork candidates: display image holder, root, then members.

    (The API role cannot read merge ops, so members are ordered by depth, key rather than op_id.)"""
    wanted = sorted({k for k in keys if k})
    if not wanted:
        return {}
    rows = c.execute(
        text(
            """SELECT m.member_key, m.display_image_key, m.canonical_key,
            (SELECT array_agg(g.member_key ORDER BY g.depth, g.member_key)
             FROM entity_effective_map g
             WHERE g.entity_type = :t AND g.canonical_key = m.canonical_key) AS members
            FROM entity_effective_map m
            WHERE m.entity_type = :t AND m.member_key = ANY(CAST(:k AS text[]))"""
        ),
        {"k": wanted, "t": entity_type},
    )
    return {r[0]: list(dict.fromkeys([r[1], r[2], *(r[3] or [])])) for r in rows}


def remap_credits(canon: dict[str, Canon], credits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Canonical key/label per credit; credits collapsing to one canonical key keep the first.
    Ungrouped credits pass through untouched (repeats included, as before)."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for credit in credits:
        hit = canon.get(credit["key"]) if credit.get("key") else None
        if hit is None:
            out.append(credit)
        elif hit.key not in seen:
            seen.add(hit.key)
            out.append({**credit, "key": hit.key, "label": hit.label})
    return out


def item_chains(
    c: Connection, entity_type: str, keys: Iterable[str]
) -> dict[str, tuple[str, list[str]]]:
    """Song/album row key (any member or root) -> (name holder key, image candidates).

    Image candidates: display image holder, root, then members by (depth, key) (4.3)."""
    wanted = sorted({k for k in keys if k})
    if not wanted:
        return {}
    rows = c.execute(
        text(
            """SELECT m.member_key, m.display_name_key, m.display_image_key, m.canonical_key,
            (SELECT array_agg(g.member_key ORDER BY g.depth, g.member_key)
             FROM entity_effective_map g
             WHERE g.entity_type = :t AND g.canonical_key = m.canonical_key) AS members
            FROM entity_effective_map m
            WHERE m.entity_type = :t AND m.member_key = ANY(CAST(:k AS text[]))"""
        ),
        {"t": entity_type, "k": wanted},
    )
    return {r[0]: (r[1], list(dict.fromkeys([r[2], r[3], *(r[4] or [])]))) for r in rows}


def final_item_keys(
    c: Connection, entity_type: str, rows: Iterable[tuple[str | None, str | None]]
) -> list[str | None]:
    """Final row key per (atom, legacy key) pair of individual listens (history/recent).

    Same rule as the ranking SQL: the `row_key` of the (atom, legacy key) projection membership when
    it exists; while the projection is not ready, the atom's last-ready dominant row; otherwise the
    manual map applied to the legacy key."""
    pairs = list(rows)
    atoms = sorted({a for a, _ in pairs if a})
    ready = True
    proj: dict[tuple[str, str], str] = {}
    last: dict[str, str] = {}
    if atoms:
        ready = bool(
            c.execute(
                text("SELECT projection_ready FROM entity_search_state WHERE entity_type=:t"),
                {"t": entity_type},
            ).scalar_one_or_none()
        )
        for r in c.execute(
            text(
                "SELECT atom, legacy_key, row_key, is_dominant FROM entity_row_projection "
                "WHERE entity_type=:t AND atom = ANY(CAST(:a AS text[]))"
            ),
            {"t": entity_type, "a": atoms},
        ):
            proj[(r[0], r[1])] = r[2]
            if r[3]:
                last[r[0]] = r[2]
    legacy = sorted({k for _, k in pairs if k})
    mapped = canon_lookup(c, legacy, entity_type)
    out: list[str | None] = []
    for atom, key in pairs:
        if key is None:
            out.append(None)
        elif atom and (atom, key) in proj:
            out.append(proj[(atom, key)])
        elif atom and not ready and atom in last:  # deferred refresh: last-ready partition
            out.append(last[atom])
        else:
            hit = mapped.get(key)
            out.append(hit.key if hit else key)
    return out
