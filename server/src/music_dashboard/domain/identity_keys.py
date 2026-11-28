"""Single codec for artist keys and id-less ranking name keys (contract entity-merge §12.5.3).

Nothing else may build or string-parse `name:[...]` ranking keys.

* Artist key: lower-case UUID MBID, or ``name:`` + folded name.
* NameKey: ``Pair(artist_fold, title_fold)`` -> ``name:["artist", "title"]`` (ungrouped) or
  ``Grouped(canonical_key, title_fold)`` -> ``name:["", "title", "canonical key"]`` (3 elements).

`fold` is the Python twin of the SQL FOLD/`public.md_fold` (NFKC + Unicode-whitespace trim +
per-character casefold); the parity is asserted in tests.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from uuid import UUID

WHITESPACE = "".join(chr(i) for i in range(0x3100) if chr(i).isspace())
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
MAX_NAME_KEY = 1000


def fold(value: str | None) -> str:
    if not value:
        return ""
    text = unicodedata.normalize("NFKC", value).strip(WHITESPACE)
    return "".join(ch.casefold() for ch in text)


def is_mbid_key(key: str) -> bool:
    return UUID_RE.fullmatch(key) is not None


def valid_artist_key(key: str) -> bool:
    """Same acceptance rule as the public artist routes (`artist_history._key`)."""
    if key.startswith("name:"):
        name = key[5:]
        return bool(name) and len(name) <= MAX_NAME_KEY and fold(name) == name
    try:
        return str(UUID(key)) == key
    except (ValueError, AttributeError):
        return False


def artist_key_for_name(name: str | None) -> str | None:
    """`name:` key of a raw credit string, None when it folds to the empty (unresolved) name."""
    folded = fold(name)
    return f"name:{folded}" if folded else None


def artist_key(mbid: str | UUID | None, name: str | None) -> str | None:
    if mbid is not None:
        return str(mbid)
    return artist_key_for_name(name)


@dataclass(frozen=True)
class Pair:
    artist: str
    title: str


@dataclass(frozen=True)
class Grouped:
    canonical_key: str
    title: str


NameKey = Pair | Grouped


def encode_name_key(key: NameKey) -> str:
    if isinstance(key, Pair):
        return "name:" + json.dumps([key.artist, key.title], ensure_ascii=False)
    return "name:" + json.dumps(["", key.title, key.canonical_key], ensure_ascii=False)


def decode_name_key(key: str, *, allow_blank_title: bool = False) -> NameKey | None:
    """None for artist keys, UUIDs and malformed/ambiguous JSON.

    `allow_blank_title` (artwork only): also accept the legacy ranked id-less track key
    ``name:["artist",""]``; history/recent keep rejecting blank titles."""
    if not key.startswith("name:") or len(key) > 2 * MAX_NAME_KEY + 100:
        return None
    try:
        value = json.loads(key[5:])
    except ValueError:
        return None
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        return None
    if len(value) == 2 and all(value):
        return Pair(value[0], value[1])
    if allow_blank_title and len(value) == 2 and value[0] and not value[1]:
        return Pair(value[0], "")
    if len(value) == 3 and value[0] == "" and value[1] and valid_artist_key(value[2]):
        return Grouped(value[2], value[1])
    return None


def name_key_artist(key: NameKey) -> str:
    """Artist key a ranking name key refers to."""
    return key.canonical_key if isinstance(key, Grouped) else f"name:{key.artist}"
