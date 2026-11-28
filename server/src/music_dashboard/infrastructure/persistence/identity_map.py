"""Snapshot-local helpers for readers of the effective identity map (rule R-SNAP).

Readers call these inside their own REPEATABLE READ transaction so graph, generation and
listens come from one snapshot.
"""

from __future__ import annotations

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
