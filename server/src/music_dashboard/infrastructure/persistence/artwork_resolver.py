"""The single read-only artwork resolver (API role; no writes, no upstream calls).

Rankings, the public history feed and the artist endpoints all resolve cover URLs here, so the
same item shows the same cover everywhere. Keys are ranking keys: an MBID (albums: release group
or release; tracks: recording; artists: artist MBID) read from `artwork`, or a stable `name:` key
read from `artwork_name`. Artists without a photo fall back to an album cover of theirs
(`artist_cover_fallbacks`). Display only: nothing is stored and keys/labels/order never change.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any
from unicodedata import normalize

from sqlalchemy import Connection, text

from music_dashboard.domain.identity_keys import (
    Grouped,
    Pair,
    decode_name_key,
    encode_name_key,
    name_key_artist,
)
from music_dashboard.domain.identity_keys import fold as id_fold
from music_dashboard.infrastructure.artwork.store import artwork_dir, public_url
from music_dashboard.infrastructure.artwork.urls import MBID, validate_image_url
from music_dashboard.infrastructure.persistence.artist_cover_fallback import (
    artist_cover_fallbacks,
)
from music_dashboard.infrastructure.persistence.identity_map import (
    MapFlags,
    canon_lookup,
    final_item_keys,
    group_members,
    has_effective_map,
    image_chains,
    item_chains,
)

KINDS = ("artist", "album", "track")
_MAP_TYPE = {"artist": "artist", "album": "album", "track": "song"}

_BY_MBID = """SELECT entity_mbid::text, image_url FROM artwork
 WHERE entity_type=:kind AND status='resolved' AND entity_mbid = ANY(CAST(:keys AS uuid[]))"""
_BY_NAME = """SELECT name_key, image_url FROM artwork_name
 WHERE entity_type=:kind AND status='resolved' AND name_key = ANY(CAST(:keys AS text[]))"""


def resolve_artwork(
    c: Connection,
    entity_type: str,
    keys: Iterable[str],
    params: dict[str, Any],
    projection: str = "ranking",
) -> dict[str, str]:
    """Map ranking key -> cover URL for the keys that have one: the local `/artwork/<key>.webp`
    copy when the worker has converted it, else the validated upstream URL.

    `params` must carry the shared `casefold` / `whitespace` fold parameters (artist fallback).
    `projection`: "ranking" (dashboard/artist rankings: an id-less album listen attaches to its
    group's canonical album id) or "history" (history/recent: no canonical-album merge)."""
    if entity_type not in KINDS:
        raise ValueError(f"Unsupported artwork type: {entity_type}")
    wanted = sorted({k for k in keys if k})
    # Grouped artists (effective map): display image holder, root, then members (12.3).
    # Grouped artists / merged songs and albums (effective map): display image holder, root,
    # then members (4.3). Empty map => no chain.
    chains = image_chains(c, wanted, _MAP_TYPE[entity_type])
    lookup = sorted(set(wanted) | {k for chain in chains.values() for k in chain})
    ids = [k for k in lookup if MBID.match(k)]
    names = [k for k in lookup if k.startswith("name:")]
    found: dict[str, str] = {}
    for sql, batch in ((_BY_MBID, ids), (_BY_NAME, names)):
        if batch:
            for key, url in c.execute(text(sql), {"kind": entity_type, "keys": batch}):
                valid = validate_image_url(url)
                if valid:
                    found[key] = valid
    if entity_type == "artist":
        own = dict(found)  # real artist artwork only; synthetic album covers come after
        missing = [k for k in lookup if k not in found]
        if missing:
            found.update(artist_cover_fallbacks(c, missing, params))
        if chains:
            for key in wanted:
                chain = chains.get(key)
                if chain:
                    # 12.3: own artwork anywhere in the chain beats any synthetic cover.
                    hit = next((k for k in chain if k in own), None)
                    if hit is not None:
                        found[key] = own[hit]
                    else:
                        hit = next((k for k in chain if k in found), None)
                        if hit is not None:
                            found[key] = found[hit]
                        else:
                            found.pop(key, None)
        found = {k: v for k, v in found.items() if k in wanted}
    else:
        for key in wanted:
            chain = chains.get(key)
            hit = next((k for k in chain if k in found), None) if chain else None
            if hit is not None:  # the holder's own artwork, then root, then members
                found[key] = found[hit]
        wanted_set = set(wanted)
        _grouped_name_covers(
            c, entity_type, [n for n in names if n in wanted_set], found, params, projection
        )
        found = {k: v for k, v in found.items() if not chains or k in wanted}
    directory = artwork_dir()
    return {key: public_url(directory, url) for key, url in found.items()}


_MAX_LEGACY_KEYS = 50

# Same fold expression as statistics_queries.FOLD (not imported: import cycle).
_FOLD = """coalesce((SELECT string_agg(coalesce(CAST(:casefold AS jsonb)->>ch, ch), ''
   ORDER BY ord) FROM regexp_split_to_table(btrim(normalize(name, NFKC), :whitespace), '')
   WITH ORDINALITY AS chars(ch, ord)), '')"""
_NAME_FOLD = f"""
SELECT name FROM (SELECT name, {_FOLD} AS folded FROM (
  SELECT artist_name AS name FROM listens WHERE artist_name IS NOT NULL
  UNION SELECT artist_name FROM listen_artists WHERE artist_name IS NOT NULL) n) f
WHERE 'name:' || folded = ANY(CAST(:members AS text[]))
"""
_LEGACY_ROWS = """
SELECT l.artist_name AS raw, p.artist_name AS primary_name, p.artist_mbid::text AS primary_mbid,
       {title} AS title, count(*) AS plays
FROM listens l
LEFT JOIN listen_artists p ON p.listen_id = l.id AND p.position = 0
WHERE {ids_null} AND {title} IS NOT NULL
  AND (l.artist_name = ANY(CAST(:names AS text[])) OR p.artist_name = ANY(CAST(:names AS text[]))
       OR p.artist_mbid = ANY(CAST(:mbids AS uuid[])))
GROUP BY 1, 2, 3, 4
"""


def _legacy_keys(
    c: Connection,
    kind: str,
    parsed: Grouped,
    members: list[str],
    params: dict[str, Any],
    projection: str = "ranking",
) -> list[str]:
    """12.5.4: up to 50 legacy `name:[artist, title]` keys of a Grouped key, derived from the
    raw artist strings of the listens that actually project into the bucket (plays desc, then
    key). Display only."""
    names = [
        r[0]
        for r in c.execute(
            text(_NAME_FOLD),
            {
                "members": members,
                "casefold": params["casefold"],
                "whitespace": params["whitespace"],
            },
        )
    ]
    mbids = [m for m in members if not m.startswith("name:")]
    title_col = "l.track_name" if kind == "track" else "l.release_name"

    # 12.5.1 precedence: a usable primary identity decides alone (mapped -> its root, unmapped
    # -> the listen is NOT in the group); the raw string only counts for listens without one.
    def coordinate(row: Any) -> str | None:
        if row[2]:
            return str(row[2])
        if row[1] and id_fold(row[1]):
            return f"name:{id_fold(row[1])}"
        return f"name:{id_fold(row[0])}" if row[0] and id_fold(row[0]) else None

    def in_group(ids_cond: str) -> list[Any]:
        rows = [
            r
            for r in c.execute(
                text(_LEGACY_ROWS.format(title=title_col, ids_null=ids_cond)),
                {"names": names, "mbids": mbids},
            )
            if id_fold(r[3]) == parsed.title
        ]
        roots = canon_lookup(c, sorted({k for r in rows if (k := coordinate(r))}))
        return [
            r
            for r in rows
            if (hit := roots.get(coordinate(r) or "")) is not None
            and hit.key == parsed.canonical_key
        ]

    if kind == "track":
        contributing = in_group("l.recording_mbid IS NULL")
    else:
        contributing = in_group("l.release_group_mbid IS NULL AND l.release_mbid IS NULL")
        # Ranking projection (statistics `grouped_albums` / artist SCOPED_GROUP): when the group
        # has an id-carrying listen for this album, id-less listens attach to that canonical id
        # and do NOT project to the Grouped name key. History keeps no canonical-album merge.
        if (
            projection == "ranking"
            and contributing
            and in_group("(l.release_group_mbid IS NOT NULL OR l.release_mbid IS NOT NULL)")
        ):
            return []
    plays: dict[str, int] = {}
    for raw, _primary, _mbid, _title, n in contributing:
        if raw and id_fold(raw):  # contract 12.5.4: the RAW artist string's key only
            key = encode_name_key(Pair(id_fold(raw), parsed.title))
            plays[key] = plays.get(key, 0) + n
    return sorted(plays, key=lambda k: (-plays[k], k))[:_MAX_LEGACY_KEYS]


def _grouped_name_covers(
    c: Connection,
    kind: str,
    names: list[str],
    found: dict[str, str],
    params: dict[str, Any],
    projection: str = "ranking",
) -> None:
    """12.2/12.5.4: a Grouped id-less key without its own cover tries up to 50 legacy 2-element
    keys of the group (see `_legacy_keys`) with the same title. Display only."""
    todo: dict[str, list[str]] = {}
    for key in names:
        parsed = decode_name_key(key) if key not in found else None
        if isinstance(parsed, Grouped):
            members = group_members(c, parsed.canonical_key)
            todo[key] = _legacy_keys(c, kind, parsed, members, params, projection)
    candidates = sorted({k for cands in todo.values() for k in cands})
    if not candidates:
        return
    rows: dict[str, str] = {
        r[0]: r[1] for r in c.execute(text(_BY_NAME), {"kind": kind, "keys": candidates})
    }
    for key, cands in todo.items():
        for cand in cands:
            valid = validate_image_url(rows[cand]) if cand in rows else None
            if valid:
                found[key] = valid
                break


def _primary_artist_key(c: Connection, kind: str, key: str) -> str | None:
    """Primary (first credited) artist key of a ranked album/track key, None if unreliable."""
    from music_dashboard.infrastructure.persistence import artist_queries as q  # import cycle

    dimension = "tracks" if kind == "track" else "albums"
    if MBID.match(key):
        credits = q.resolve_credits(q.credit_sets(c, dimension, key, canon=has_effective_map(c)))
        return credits[0]["key"] if credits else None
    # Legacy parity: the ranked id-less track key name:["artist",""] is accepted here.
    parsed = decode_name_key(key, allow_blank_title=True)
    if parsed is None:
        return None
    artist = name_key_artist(parsed)
    # Canonical artist key (a grouped member's `name:` key resolves to its root).
    hit = canon_lookup(c, [artist]).get(artist)
    return hit.key if hit else artist


def resolve_ranked_artwork(
    c: Connection,
    kind: str,
    keys: Iterable[str],
    params: dict[str, Any],
    artist_key: str | None = None,
) -> dict[str, str]:
    """Like `resolve_artwork`, but album/track rows without a cover show their primary artist's
    image (same fallback as the history feed). `artist_key` is the known artist on artist pages."""
    wanted = list(dict.fromkeys(k for k in keys if k))
    found = resolve_artwork(c, kind, wanted, params)
    if kind == "artist":
        return found
    missing = [k for k in wanted if k not in found]
    if not missing:
        return found
    holders = item_chains(c, _MAP_TYPE[kind], missing)  # merged groups: the holder's artist
    primary = {
        k: _primary_artist_key(c, kind, holders[k][0])
        if k in holders
        else (artist_key or _primary_artist_key(c, kind, k))
        for k in missing
    }
    artists = resolve_artwork(c, "artist", {a for a in primary.values() if a}, params)
    found.update({k: artists[a] for k, a in primary.items() if a and a in artists})
    return found


@dataclass(frozen=True)
class SongKeys:
    """Ranking keys of one listen; any may be None when the listen cannot be keyed."""

    track: str | None
    album: str | None
    artist: str | None  # primary (first credited) artist
    atom: str | None = None  # raw-derived song atom (recording MBID or raw Pair key)
    merged: bool = False  # `track` is a merged group's root: the holder's image comes first


def fold(value: str | None, whitespace: str) -> str:
    """Python twin of the SQL ranking fold (NFKC, Unicode trim, full casefold)."""
    return normalize("NFKC", value or "").strip(whitespace).casefold()


def _name_key(
    artist: str | None, name: str | None, whitespace: str, grouped: str | None = None
) -> str | None:
    if not fold(name, whitespace):
        return None
    if grouped:  # Grouped 3-element form (12.2): the artist is the canonical key
        return encode_name_key(Grouped(grouped, fold(name, whitespace)))
    return "name:" + json.dumps(
        [fold(artist, whitespace), fold(name, whitespace)], ensure_ascii=False
    )


def song_keys(
    *,
    recording_mbid: object,
    release_group_mbid: object,
    release_mbid: object,
    artist_name: str | None,
    track_name: str | None,
    release_name: str | None,
    primary_artist_key: str | None,
    whitespace: str,
    grouped_artist: bool = False,
) -> SongKeys:
    """Ranking keys for a listen, as the rankings build them (no canonical-album merge).

    `grouped_artist`: `primary_artist_key` is a canonical group key, so id-less keys take the
    Grouped form."""
    album_id = release_group_mbid or release_mbid
    g = primary_artist_key if grouped_artist else None
    return SongKeys(
        track=str(recording_mbid)
        if recording_mbid
        else _name_key(artist_name, track_name, whitespace, g),
        album=str(album_id) if album_id else _name_key(artist_name, release_name, whitespace, g),
        artist=primary_artist_key,
        atom=str(recording_mbid)
        if recording_mbid
        else _name_key(artist_name, track_name, whitespace),
    )


def resolve_song_artwork(
    c: Connection, songs: Sequence[SongKeys], params: dict[str, Any]
) -> list[str | None]:
    """Cover per song: its album cover, else its track cover, else its primary artist's."""
    tracks = resolve_artwork(c, "track", (s.track for s in songs if s.track), params, "history")
    albums = resolve_artwork(c, "album", (s.album for s in songs if s.album), params, "history")
    pending = [
        s.artist
        for s in songs
        if s.artist and not (s.track and s.track in tracks) and not (s.album and s.album in albums)
    ]
    artists = resolve_artwork(c, "artist", pending, params) if pending else {}
    return [
        (s.merged and s.track and tracks.get(s.track))
        or (s.album and albums.get(s.album))
        or (s.track and tracks.get(s.track))
        or (s.artist and artists.get(s.artist))
        or None
        for s in songs
    ]


@dataclass(frozen=True)
class SongView:
    """One listen's song after the item stage (contract 16.6)."""

    key: str | None  # final row key (root of a merged group), None when the title is blank
    keys: SongKeys  # artwork keys (track = final key)
    title: str | None = None  # holder label of a merged group, else None (raw title stays)
    credits: list[dict[str, Any]] | None = None  # holder bucket's credits, else None (row's own)


def project_songs(c: Connection, flags: MapFlags, songs: Sequence[SongKeys]) -> list[SongView]:
    """Final song key + holder values per listen. No song rules => keys unchanged, no queries."""
    if not flags.song:
        return [SongView(s.track, s) for s in songs]
    from dataclasses import replace

    from music_dashboard.infrastructure.persistence import artist_queries as q  # import cycle

    final = final_item_keys(c, "song", [(s.atom, s.track) for s in songs])
    roots = item_chains(c, "song", [k for k in final if k])
    labels = {k: v.label for k, v in canon_lookup(c, [k for k in final if k], "song").items()}
    credits: dict[str, list[dict[str, Any]]] = {}
    out: list[SongView] = []
    for s, key in zip(songs, final, strict=True):
        if key is None or key not in roots:
            out.append(SongView(key, replace(s, track=key) if key != s.track else s))
            continue
        holder = roots[key][0]
        if holder not in credits:
            credits[holder] = q.bucket_credits(c, "tracks", holder, flags)
        held = credits[holder]
        primary = held[0]["key"] if held else None
        out.append(
            SongView(
                key,
                replace(s, track=key, artist=primary or s.artist, merged=True),
                title=labels.get(key),
                credits=held or None,
            )
        )
    return out
