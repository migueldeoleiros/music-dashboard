"""Merge eligibility of song/album rows (contract entity-merge-songs-albums §3.3, §16.4).

One batch per page. Rules 1-2 are decided from the key text itself; rule 3 reads ONLY
`entity_bucket_primary` (+ the artist effective map for canonicalization, the same rule as the SQL
commit function) in one statement inside a SAVEPOINT with its own `statement_timeout`; on any
database error/timeout the savepoint rolls back and rule 4 (`check_unavailable`) applies to the
page's id-less Pair keys while the page transaction continues. Ids and Grouped keys never need
the check and are always eligible.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Literal

from sqlalchemy import Connection, text
from sqlalchemy.exc import SQLAlchemyError

from music_dashboard.domain.identity_keys import is_mbid_key
from music_dashboard.presentation.api.schemas.merge_items import ItemAction

ItemType = Literal["song", "album"]
TIMEOUT_MS = 1000
MAX_KEYS = 200

REASONS = {
    "missing_title": "This item has no title, so it has no stable identity to merge.",
    "missing_artist": "This item has no artist name, so it cannot be identified safely.",
    "ambiguous_artist": (
        "Plays under this title are credited to more than one artist identity, "
        "so merging could affect unrelated plays."
    ),
    "check_unavailable": "Merge availability could not be checked right now.",
}

# Same decision as public.entity_item_merge_commit (step 7): >3 distinct primaries is ambiguous
# outright; otherwise canonicalize the (<=3) primary keys through the artist map and compare.
_AMBIGUOUS_SQL = """
SELECT b.bucket_key,
       (b.distinct_primary > 3 OR (
         SELECT count(DISTINCT coalesce(m.canonical_key, k)) FROM unnest(b.primary_keys) AS k
         LEFT JOIN entity_effective_map m ON m.entity_type='artist' AND m.member_key=k) > 1
       ) AS ambiguous
FROM entity_bucket_primary b
WHERE b.entity_type = :t AND b.bucket_key = ANY(CAST(:keys AS text[]))
"""


def eligible(entity_type: ItemType, key: str) -> ItemAction:
    return ItemAction(
        entity_type=entity_type,
        merge_source_key=key,
        unavailable_code=None,
        unavailable_reason=None,
    )


def unavailable(entity_type: ItemType, code: str) -> ItemAction:
    return ItemAction(
        entity_type=entity_type,
        merge_source_key=None,
        unavailable_code=code,  # type: ignore[arg-type]
        unavailable_reason=REASONS[code],
    )


def _shape(key: str) -> str:
    """'id' | 'grouped' | 'pair' | 'missing_title' | 'missing_artist' | 'unknown'."""
    if is_mbid_key(key):
        return "id"
    if not key.startswith("name:"):
        return "unknown"
    try:
        value = json.loads(key[5:])
    except ValueError:
        return "unknown"
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        return "unknown"
    if len(value) == 3:
        return "grouped" if value[0] == "" and value[1] and value[2] else "unknown"
    if len(value) != 2:
        return "unknown"
    if not value[1]:
        return "missing_title"
    if not value[0]:
        return "missing_artist"
    return "pair"


def batch(
    c: Connection, entity_type: ItemType, keys: Iterable[str | None]
) -> dict[str | None, ItemAction]:
    """Action per requested key (None = a row that could not be keyed: blank title)."""
    out: dict[str | None, ItemAction] = {}
    pairs: list[str] = []
    for key in dict.fromkeys(keys):
        if key is None:
            out[None] = unavailable(entity_type, "missing_title")
            continue
        shape = _shape(key)
        if shape in ("id", "grouped"):
            out[key] = eligible(entity_type, key)
        elif shape in ("missing_title", "missing_artist"):
            out[key] = unavailable(entity_type, shape)
        elif shape == "pair":
            pairs.append(key)
        else:  # not a key any reader emits
            out[key] = unavailable(entity_type, "missing_title")
    if not pairs:
        return out
    ambiguous: dict[str, bool] | None
    try:
        ambiguous = _ambiguity(c, entity_type, pairs)
    except SQLAlchemyError:
        ambiguous = None
    for key in pairs:
        if ambiguous is None:
            out[key] = unavailable(entity_type, "check_unavailable")
        elif ambiguous.get(key):
            out[key] = unavailable(entity_type, "ambiguous_artist")
        else:
            out[key] = eligible(entity_type, key)
    return out


def _ambiguity(c: Connection, entity_type: str, keys: list[str]) -> dict[str, bool]:
    """ONE bounded indexed statement in a savepoint; the page transaction survives a failure."""
    with c.begin_nested():
        previous = c.execute(text("SELECT current_setting('statement_timeout')")).scalar_one()
        c.execute(
            text("SELECT set_config('statement_timeout', :ms, true)"), {"ms": str(TIMEOUT_MS)}
        )
        rows = c.execute(text(_AMBIGUOUS_SQL), {"t": entity_type, "keys": keys[:MAX_KEYS]})
        found = {r[0]: bool(r[1]) for r in rows}
        # SET LOCAL survives RELEASE SAVEPOINT: put the page's own budget back.
        c.execute(text("SELECT set_config('statement_timeout', :ms, true)"), {"ms": previous})
    if len(keys) > MAX_KEYS:
        raise SQLAlchemyError("eligibility batch too large")
    return found
