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


def image_chains(c: Connection, keys: Iterable[str]) -> dict[str, list[str]]:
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
             WHERE g.entity_type = 'artist' AND g.canonical_key = m.canonical_key) AS members
            FROM entity_effective_map m
            WHERE m.entity_type = 'artist' AND m.member_key = ANY(CAST(:k AS text[]))"""
        ),
        {"k": wanted},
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
