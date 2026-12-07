"""Read-only PostgreSQL chart adapter. Only aggregate rows leave the database.

All local boundaries and buckets are PostgreSQL date/timestamp operations. No
Python timezone or timedelta arithmetic. Identity normalization uses PostgreSQL
NFKC plus a parameterized Unicode casefold map (PG17 lower() is not casefold).
The map operates on distinct names, never on hydrated listen history.
"""

from __future__ import annotations

import json
import sys
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from datetime import date
from threading import Lock
from time import monotonic
from typing import Any, Literal

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import SQLAlchemyError

from music_dashboard.domain.statistics.models import Coverage, StatisticsFilter
from music_dashboard.domain.statistics.policies import (
    CACHE_MAX_BYTES,
    CACHE_MAX_ENTRIES,
    CACHE_TTL_SECONDS,
    COUNTRY_ARTISTS_FAMILY,
    COUNTRY_CODES,
    DIMENSIONS,
    MAX_BUCKETS,
    MAX_EVOLUTION_VALUES,
    SUPPORTED_FAMILIES,
    InvalidStatisticsRequest,
    StatisticsUnavailable,
    validate_country_code,
    validate_filters,
)
from music_dashboard.infrastructure.artwork.urls import validate_image_url
from music_dashboard.infrastructure.persistence.artwork_resolver import resolve_ranked_artwork
from music_dashboard.infrastructure.persistence.identity_map import (
    MapFlags,
    map_flags,
)
from music_dashboard.infrastructure.persistence.item_eligibility import batch as item_actions
from music_dashboard.infrastructure.persistence.timezones import load_timezones

# Preserve full Unicode casefold (ß, sigma, ligatures, etc.), not locale lower().
CASEFOLD = json.dumps(
    {chr(i): chr(i).casefold() for i in range(sys.maxunicode + 1) if chr(i).casefold() != chr(i)},
    ensure_ascii=True,
)

# Shared with the artwork repository so name-only artwork keys match ranking keys exactly.
WHITESPACE = "".join(chr(i) for i in range(0x3100) if chr(i).isspace())

_P1 = """
WITH bounds AS (
 -- Indexed prefilter only: ambiguous midnight can map to its SECOND
 -- occurrence. The local-date predicate selects the exact half-open range,
 -- including BOTH occurrences and respecting skipped dates. IANA jumps <=24h.
 SELECT (CAST(:from_date AS date)-1)::timestamp AT TIME ZONE :tz AS lo,
        (CAST(:to_date AS date)+2)::timestamp AT TIME ZONE :tz AS hi
), selected AS MATERIALIZED (
 -- w: weight of one listen. 1 for listen counts; in minutes mode the recording length in
 -- minutes, with the average known length for recordings without one.
 SELECT l.*, (l.listened_at AT TIME ZONE :tz)::date AS day,
  CASE WHEN CAST(:minutes AS boolean)
       THEN coalesce(d.duration_ms, (SELECT avg(duration_ms) FROM recording_durations), 0)
            / 60000.0
       ELSE 1.0 END AS w
 FROM listens l LEFT JOIN recording_durations d ON d.recording_mbid=l.recording_mbid,
 bounds b WHERE l.listened_at >= b.lo AND l.listened_at < b.hi
 AND (l.listened_at AT TIME ZONE :tz)::date
     BETWEEN CAST(:from_date AS date) AND CAST(:to_date AS date)
), names AS (
 SELECT artist_name AS name FROM selected UNION SELECT track_name FROM selected
 UNION SELECT release_name FROM selected
 UNION SELECT a.artist_name FROM listen_artists a JOIN selected l ON l.id=a.listen_id
), normalized AS MATERIALIZED (
 SELECT name, coalesce((SELECT string_agg(
   coalesce(CAST(:casefold AS jsonb)->>ch, ch), '' ORDER BY ord)
   FROM regexp_split_to_table(btrim(normalize(name, NFKC), :whitespace), '')
        WITH ORDINALITY AS chars(ch, ord)), '') AS folded
 FROM names WHERE name IS NOT NULL
), credits AS (
 -- Effective identity map (entity-merge): a credit whose key belongs to a group takes the
 -- group's canonical key/label and group metadata MBID (NULL for name-only groups). Ungrouped
 -- credits pass through unchanged, so an empty map leaves every output identical.
"""
_CRED_M = """ SELECT DISTINCT l.id, l.day,
        CASE WHEN m.canonical_key IS NULL THEN a.artist_mbid::text
             ELSE m.meta_mbid::text END AS mbid,
        CASE WHEN m.canonical_key IS NULL
             THEN coalesce(nullif(btrim(a.artist_name, :whitespace), ''), '[Missing artist]')
             ELSE m.canonical_label END AS label,
        coalesce(m.canonical_key, a.artist_mbid::text, 'name:' || n.folded) AS key,
        CASE WHEN coalesce(n.folded,'')='' THEN 'missing'
             WHEN m.canonical_key IS NOT NULL THEN
                  CASE WHEN m.meta_mbid IS NULL THEN 'unmapped' ELSE 'resolved' END
             WHEN a.artist_mbid IS NULL THEN 'unmapped' ELSE 'resolved' END AS state
 FROM selected l JOIN listen_artists a ON a.listen_id=l.id
 LEFT JOIN normalized n ON n.name=a.artist_name
 LEFT JOIN entity_effective_map m ON m.entity_type='artist'
  AND m.member_key=coalesce(a.artist_mbid::text, 'name:' || n.folded)
 UNION ALL
 SELECT l.id, l.day,
        CASE WHEN m.canonical_key IS NULL THEN NULL ELSE m.meta_mbid::text END,
        coalesce(m.canonical_label,
                 coalesce(nullif(btrim(l.artist_name, :whitespace),''),'[Missing artist]')),
        coalesce(m.canonical_key, 'name:' || coalesce(n.folded,'')),
        CASE WHEN m.canonical_key IS NOT NULL THEN
                  CASE WHEN m.meta_mbid IS NULL THEN 'unmapped' ELSE 'resolved' END
             WHEN coalesce(n.folded,'')='' THEN 'missing' ELSE 'unmapped' END
 FROM selected l LEFT JOIN normalized n ON n.name=l.artist_name
 LEFT JOIN entity_effective_map m ON m.entity_type='artist'
  AND m.member_key='name:' || n.folded
 WHERE NOT EXISTS (SELECT 1 FROM listen_artists a WHERE a.listen_id=l.id)
"""
_CRED_L = """ SELECT DISTINCT l.id, l.day, a.artist_mbid::text AS mbid,
        coalesce(nullif(btrim(a.artist_name, :whitespace), ''), '[Missing artist]') AS label,
        coalesce(a.artist_mbid::text, 'name:' || n.folded) AS key,
        CASE WHEN coalesce(n.folded,'')='' THEN 'missing'
             WHEN a.artist_mbid IS NULL THEN 'unmapped' ELSE 'resolved' END AS state
 FROM selected l JOIN listen_artists a ON a.listen_id=l.id
 LEFT JOIN normalized n ON n.name=a.artist_name
 UNION ALL
 SELECT l.id, l.day, NULL,
        coalesce(nullif(btrim(l.artist_name, :whitespace),''),'[Missing artist]'),
        'name:' || coalesce(n.folded,''),
        CASE WHEN coalesce(n.folded,'')='' THEN 'missing' ELSE 'unmapped' END
 FROM selected l LEFT JOIN normalized n ON n.name=l.artist_name
 WHERE NOT EXISTS (SELECT 1 FROM listen_artists a WHERE a.listen_id=l.id)
"""
_P2 = """), unique_credits AS (
 SELECT id, day, key, mbid, min(label) AS label, min(state) AS state
 FROM credits GROUP BY id, day, key, mbid
), artist_values AS (
 -- Listens split one listen across its credits; minutes give every credit the full length.
 SELECT a.id, a.day, a.key, a.label, a.mbid, a.state,
        CASE WHEN CAST(:minutes AS boolean) THEN s.w
             ELSE 1.0 / count(*) OVER (PARTITION BY a.id) END AS weight
 FROM unique_credits a JOIN selected s ON s.id=a.id WHERE a.state<>'missing'
), candidates AS (
 SELECT l.id, l.day, 1 AS priority, 'recording' AS entity_type, l.recording_mbid AS entity_mbid
 FROM selected l WHERE l.recording_mbid IS NOT NULL
 UNION ALL
 SELECT l.id, l.day, 2, 'release_group', l.release_group_mbid FROM selected l
 WHERE l.release_group_mbid IS NOT NULL
 UNION ALL
 SELECT id, day, 3, 'artist', CAST(mbid AS uuid) FROM unique_credits WHERE mbid IS NOT NULL
), genre_votes AS (
 SELECT c.*, e.genre_mbid, g.name AS label, e.votes,
   sum(greatest(e.votes,0)) OVER (PARTITION BY c.id,c.priority,c.entity_mbid) AS positive,
   count(*) OVER (PARTITION BY c.id,c.priority,c.entity_mbid) AS n,
   min(c.priority) OVER (PARTITION BY c.id) AS best,
   row_number() OVER (PARTITION BY c.id,c.priority,c.entity_mbid
                      ORDER BY e.genre_mbid) AS entity_row
 FROM candidates c JOIN entity_genres e USING (entity_type,entity_mbid)
 JOIN genres g ON g.genre_mbid=e.genre_mbid
), winning_votes AS (
 SELECT *, sum(CASE WHEN entity_row=1 THEN 1 ELSE 0 END)
              OVER (PARTITION BY id) AS entities
 FROM genre_votes WHERE priority=best
), genre_values AS (
 SELECT v.id, v.day, v.genre_mbid::text AS key, v.label,
        v.genre_mbid::text AS mbid, 'resolved' AS state,
        (CASE WHEN v.positive>0 THEN greatest(v.votes,0)::numeric/v.positive
              ELSE 1.0/v.n END) / v.entities AS weight
 FROM winning_votes v WHERE v.positive=0 OR v.votes>0
), genre_ranking_values AS (
 -- RANKINGS ONLY (pies/evolution keep the vote-weighted genre_values above). First nonempty
 -- level wins, then one full count per DISTINCT genre per listen: votes never weight, and
 -- zero/negative-vote tags count. Repeated plays are separate listens; duplicate same-genre
 -- tags (e.g. several credited artists) collapse.
 SELECT DISTINCT v.id, v.day, v.genre_mbid::text AS key, v.label,
        v.genre_mbid::text AS mbid, 'resolved' AS state, s.w AS weight
 FROM winning_votes v JOIN selected s ON s.id=v.id
), country_credits AS (
 SELECT DISTINCT a.id, a.key, a.mbid, c.country_code AS code
 FROM unique_credits a JOIN artist_countries c ON c.artist_mbid=CAST(a.mbid AS uuid)
 WHERE c.country_code = ANY(:country_codes)
), country_values AS (
 SELECT c.id, c.code, s.w / count(*) OVER (PARTITION BY c.id) AS weight
 FROM country_credits c JOIN selected s ON s.id=c.id
), album_history AS MATERIALIZED (
 -- Stable identity across date ranges: canonical albums come from ALL history, not the
 -- selected window. Read-only; raw listens are never rewritten. Only evaluated for albums.
 -- Both the raw listen artist and the PRIMARY credit (listen_artists position 0) count as the
 -- artist name, so "A feat. B" / plain "A" / a localized credit name of the same album agree;
 -- `plays` ranks competing ids.
 SELECT h.artist_name, h.release_name, h.kid, count(*) AS plays FROM (
  SELECT v.artist_name, l.release_name, coalesce(l.release_group_mbid,l.release_mbid)::text AS kid
  FROM listens l LEFT JOIN listen_artists a ON a.listen_id=l.id AND a.position=0
  CROSS JOIN LATERAL (VALUES (l.artist_name, 1), (a.artist_name, 2)) v(artist_name, k)
  WHERE v.artist_name IS NOT NULL AND (v.k=1 OR v.artist_name IS DISTINCT FROM l.artist_name)
  AND coalesce(l.release_group_mbid,l.release_mbid) IS NOT NULL
  AND l.release_name IS NOT NULL
  -- Skip the history scan unless a selected listen has a USABLE (NFKC+Unicode-trimmed) album
  -- AND artist name: blank/whitespace-only names can never match canonical_albums.
  AND EXISTS (SELECT 1 FROM selected s JOIN normalized n ON n.name=s.release_name
              JOIN normalized a ON a.name=s.artist_name
              WHERE n.folded<>'' AND a.folded<>'')) h
 WHERE h.artist_name IS NOT NULL GROUP BY h.artist_name, h.release_name, h.kid
"""
_GRP1 = """), ident_groups AS MATERIALIZED (
 -- The (small) effective artist map: member key -> canonical key. Empty = legacy behavior.
 SELECT member_key, canonical_key FROM entity_effective_map WHERE entity_type='artist'
), listen_primary AS MATERIALIZED (
 -- Join selected listens to their primary credit once. Without this boundary PostgreSQL
 -- can put the normalized-name scan inside the per-listen primary credit lookup.
 SELECT l.id, l.artist_name, p0.artist_name AS primary_name, p0.artist_mbid
 FROM selected l
 LEFT JOIN listen_artists p0 ON p0.listen_id=l.id AND p0.position=0
), listen_aref AS MATERIALIZED (
 -- A usable primary identity takes precedence even if it is ungrouped (contract 12.5.1).
 SELECT l.id, m.canonical_key AS g
 FROM listen_primary l
 LEFT JOIN normalized pn ON pn.name=l.primary_name
 LEFT JOIN normalized an ON an.name=l.artist_name
 JOIN ident_groups m ON m.member_key=coalesce(l.artist_mbid::text,
      'name:' || nullif(pn.folded,''), 'name:' || nullif(an.folded,''))
), gv_raw AS MATERIALIZED (
 -- Scoped second tier (12.5.2): id votes of grouped listens over ALL history, aggregated by
 -- raw tuple first (names are folded once, never per listen). Skipped unless the window has a
 -- grouped listen.
 SELECT l.artist_name AS an, p.artist_name AS pn, CAST(p.artist_mbid AS text) AS pm,
        l.release_name AS rn, coalesce(l.release_group_mbid,l.release_mbid)::text AS kid,
        count(*) AS plays
 FROM listens l LEFT JOIN listen_artists p ON p.listen_id=l.id AND p.position=0
 WHERE EXISTS (SELECT 1 FROM listen_aref)
   AND coalesce(l.release_group_mbid,l.release_mbid) IS NOT NULL AND l.release_name IS NOT NULL
 GROUP BY 1,2,3,4,5
"""
_P3 = """), album_history_names AS (
 SELECT artist_name AS name FROM album_history UNION SELECT release_name FROM album_history
), album_history_normalized AS MATERIALIZED (
 SELECT name, coalesce((SELECT string_agg(
   coalesce(CAST(:casefold AS jsonb)->>ch, ch), '' ORDER BY ord)
   FROM regexp_split_to_table(btrim(normalize(name, NFKC), :whitespace), '')
        WITH ORDINALITY AS chars(ch, ord)), '') AS folded
 FROM album_history_names
), canonical_albums AS (
 -- Exact normalized (primary artist, album) -> ONE id, even when several ids carry the same
 -- title (single vs EP, regional release groups): most played wins, ties by smallest id.
 SELECT a.folded AS artist, n.folded AS album,
        (array_agg(h.kid ORDER BY h.plays DESC, h.kid))[1] AS kid
 FROM album_history h
 JOIN album_history_normalized a ON a.name=h.artist_name
 JOIN album_history_normalized n ON n.name=h.release_name
 WHERE a.folded<>'' AND n.folded<>''
 GROUP BY a.folded, n.folded
), kid_map AS MATERIALIZED (
 -- Every known id -> the canonical id of its (primary artist, album) group (the group where
 -- that id is most played), so id-keyed listens need no per-listen name joins.
 SELECT DISTINCT ON (h.kid) h.kid, c.kid AS canon
 FROM album_history h
 JOIN album_history_normalized a ON a.name=h.artist_name
 JOIN album_history_normalized n ON n.name=h.release_name
 JOIN canonical_albums c ON c.artist=a.folded AND c.album=n.folded
 ORDER BY h.kid, h.plays DESC, c.kid
"""
_GRP2 = """), gv_names AS (
 SELECT an AS name FROM gv_raw UNION SELECT pn FROM gv_raw UNION SELECT rn FROM gv_raw
), gv_norm AS MATERIALIZED (
 SELECT name, coalesce((SELECT string_agg(
   coalesce(CAST(:casefold AS jsonb)->>ch, ch), '' ORDER BY ord)
   FROM regexp_split_to_table(btrim(normalize(name, NFKC), :whitespace), '')
        WITH ORDINALITY AS chars(ch, ord)), '') AS folded
 FROM gv_names
), gv AS (
 SELECT coalesce(mb.canonical_key, ma.canonical_key) AS g, rf.folded AS album, r.kid,
        sum(r.plays) AS plays
 FROM gv_raw r JOIN gv_norm rf ON rf.name=r.rn AND rf.folded<>''
 LEFT JOIN gv_norm pf ON pf.name=r.pn
 LEFT JOIN gv_norm af ON af.name=r.an
 LEFT JOIN ident_groups mb ON mb.member_key=coalesce(r.pm,
      CASE WHEN pf.folded<>'' THEN 'name:' || pf.folded END)
 LEFT JOIN ident_groups ma ON af.folded<>'' AND ma.member_key='name:' || af.folded
      AND NOT (r.pm IS NOT NULL OR coalesce(pf.folded,'')<>'')
 WHERE coalesce(mb.canonical_key, ma.canonical_key) IS NOT NULL
 GROUP BY 1,2,3
), grouped_albums AS (
 -- ONE id per (group, album fold): most plays pooled over the group, ties by smallest id.
 SELECT g, album, (array_agg(kid ORDER BY plays DESC, kid))[1] AS kid FROM gv GROUP BY g, album
"""
_VAL_M = """), album_values AS (
 SELECT l.id, l.day,
   coalesce(ga.kid,k.canon,c.kid,c2.kid,l.release_group_mbid::text,l.release_mbid::text,
     'name:' || (CASE WHEN r.g IS NOT NULL
        THEN jsonb_build_array('',coalesce(n.folded,''),r.g)
        ELSE jsonb_build_array(coalesce(a.folded,''),coalesce(n.folded,'')) END)::text) AS key,
   coalesce(nullif(btrim(l.release_name, :whitespace),''),'[Missing album]') AS label,
   coalesce(ga.kid,k.canon,c.kid,c2.kid,l.release_group_mbid::text,l.release_mbid::text) AS mbid,
   CASE WHEN coalesce(n.folded,'')='' THEN 'missing'
        WHEN coalesce(ga.kid,k.canon,c.kid,c2.kid,l.release_group_mbid::text,
                      l.release_mbid::text) IS NULL
          THEN 'unmapped'
        ELSE 'resolved' END AS state, l.w AS weight
 FROM selected l LEFT JOIN normalized n ON n.name=l.release_name
 LEFT JOIN listen_aref r ON r.id=l.id
 LEFT JOIN grouped_albums ga ON ga.g=r.g AND ga.album=n.folded
 LEFT JOIN normalized a ON a.name=l.artist_name
 LEFT JOIN kid_map k ON k.kid=coalesce(l.release_group_mbid,l.release_mbid)::text
 LEFT JOIN listen_artists p ON p.listen_id=l.id AND p.position=0
  AND l.release_group_mbid IS NULL AND l.release_mbid IS NULL
 LEFT JOIN normalized pa ON pa.name=coalesce(p.artist_name,l.artist_name)
  AND l.release_group_mbid IS NULL AND l.release_mbid IS NULL
 LEFT JOIN canonical_albums c ON c.artist=pa.folded AND c.album=n.folded AND r.g IS NULL
 LEFT JOIN canonical_albums c2 ON c2.artist=a.folded AND c2.album=n.folded
  AND l.release_group_mbid IS NULL AND l.release_mbid IS NULL AND r.g IS NULL
), track_values AS (
 SELECT l.id, l.day,
   coalesce(l.recording_mbid::text,
     'name:' || (CASE WHEN r.g IS NOT NULL
        THEN jsonb_build_array('',coalesce(n.folded,''),r.g)
        ELSE jsonb_build_array(coalesce(a.folded,''),coalesce(n.folded,'')) END)::text) AS key,
   coalesce(nullif(btrim(l.track_name, :whitespace),''),'[Missing title]') AS label,
   l.recording_mbid::text AS mbid,
   CASE WHEN coalesce(n.folded,'')='' THEN 'missing'
        WHEN l.recording_mbid IS NULL THEN 'unmapped' ELSE 'resolved' END AS state,
   l.w AS weight
 FROM selected l LEFT JOIN normalized n ON n.name=l.track_name
 LEFT JOIN normalized a ON a.name=l.artist_name
 LEFT JOIN listen_aref r ON r.id=l.id
)
"""
_VAL_L = """), album_values AS (
 SELECT l.id, l.day,
   coalesce(k.canon,c.kid,c2.kid,l.release_group_mbid::text,l.release_mbid::text,
     'name:' || jsonb_build_array(coalesce(a.folded,''),coalesce(n.folded,''))::text) AS key,
   coalesce(nullif(btrim(l.release_name, :whitespace),''),'[Missing album]') AS label,
   coalesce(k.canon,c.kid,c2.kid,l.release_group_mbid::text,l.release_mbid::text) AS mbid,
   CASE WHEN coalesce(n.folded,'')='' THEN 'missing'
        WHEN coalesce(k.canon,c.kid,c2.kid,l.release_group_mbid::text,l.release_mbid::text) IS NULL
          THEN 'unmapped'
        ELSE 'resolved' END AS state, l.w AS weight
 FROM selected l LEFT JOIN normalized n ON n.name=l.release_name
 LEFT JOIN normalized a ON a.name=l.artist_name
 LEFT JOIN kid_map k ON k.kid=coalesce(l.release_group_mbid,l.release_mbid)::text
 LEFT JOIN listen_artists p ON p.listen_id=l.id AND p.position=0
  AND l.release_group_mbid IS NULL AND l.release_mbid IS NULL
 LEFT JOIN normalized pa ON pa.name=coalesce(p.artist_name,l.artist_name)
  AND l.release_group_mbid IS NULL AND l.release_mbid IS NULL
 LEFT JOIN canonical_albums c ON c.artist=pa.folded AND c.album=n.folded
 LEFT JOIN canonical_albums c2 ON c2.artist=a.folded AND c2.album=n.folded
  AND l.release_group_mbid IS NULL AND l.release_mbid IS NULL
), track_values AS (
 SELECT l.id, l.day,
   coalesce(l.recording_mbid::text,
     'name:' || jsonb_build_array(coalesce(a.folded,''),coalesce(n.folded,''))::text) AS key,
   coalesce(nullif(btrim(l.track_name, :whitespace),''),'[Missing title]') AS label,
   l.recording_mbid::text AS mbid,
   CASE WHEN coalesce(n.folded,'')='' THEN 'missing'
        WHEN l.recording_mbid IS NULL THEN 'unmapped' ELSE 'resolved' END AS state,
   l.w AS weight
 FROM selected l LEFT JOIN normalized n ON n.name=l.track_name
 LEFT JOIN normalized a ON a.name=l.artist_name
)
"""
# Legacy text (empty effective map) is the pre-merge statement, so the empty-map path has no
# added planning or execution cost; the mapped text routes credits/albums/tracks through groups.
COMMON = _P1 + _CRED_L + _P2 + _P3 + _VAL_L
COMMON_MAPPED = _P1 + _CRED_M + _P2 + _GRP1 + _P3 + _GRP2 + _VAL_M

# Item stage (song/album rules, contract 5.1/16.1): ONLY when the snapshot has song/album rules.
# The Phase 2 values keep their text under the name `*_values0`; the stage then re-keys each
# listen: final = the shared projection row of its atom (row_key, already holding partition
# effects and the manual map) of the (atom, legacy key) membership of this listen. While the
# projection is NOT ready (deferred refresh) an atom without that exact membership keeps its
# last-ready dominant row (never a partition-less rejoin); atoms never projected get the manual map
# applied to the legacy key. Merged groups
# take the holder label (root self-row of the map); mbid only for id roots, state follows it.
_UUID = "'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'"


def _item_stage(kind: str, etype: str, id_expr: str, title_col: str) -> str:
    return f"""
, {kind}_ready AS MATERIALIZED (
 SELECT coalesce((SELECT projection_ready FROM entity_search_state
                  WHERE entity_type='{etype}'), false) AS ok
), {kind}_item AS (
 SELECT v.id, v.day, v.label, v.weight, v.key AS lkey, f.key,
   r.canonical_label AS holder,
   CASE WHEN r.canonical_key IS NOT NULL
        THEN CASE WHEN f.key ~ {_UUID} THEN f.key END
        WHEN f.key = v.key THEN v.mbid
        WHEN f.key ~ {_UUID} THEN f.key END AS mbid,
   v.state AS lstate
 FROM {kind}_values0 v JOIN selected l ON l.id=v.id
 LEFT JOIN normalized n ON n.name=l.{title_col}
 LEFT JOIN normalized a ON a.name=l.artist_name
 LEFT JOIN entity_row_projection p ON p.entity_type='{etype}'
  AND p.atom=coalesce({id_expr},
    'name:' || jsonb_build_array(coalesce(a.folded,''),coalesce(n.folded,''))::text)
  AND p.legacy_key=v.key
 LEFT JOIN entity_effective_map m ON m.entity_type='{etype}' AND m.member_key=v.key
 CROSS JOIN {kind}_ready rd
 LEFT JOIN entity_row_projection p2 ON NOT rd.ok AND p.atom IS NULL AND p2.entity_type='{etype}'
  AND p2.atom=coalesce({id_expr},
    'name:' || jsonb_build_array(coalesce(a.folded,''),coalesce(n.folded,''))::text)
  AND p2.is_dominant
 CROSS JOIN LATERAL (SELECT CASE WHEN p.atom IS NOT NULL THEN p.row_key
                                 WHEN p2.atom IS NOT NULL THEN p2.row_key
                                 ELSE coalesce(m.canonical_key, v.key) END AS key) f
 LEFT JOIN entity_effective_map r ON r.entity_type='{etype}' AND r.member_key=f.key
), {kind}_values AS (
 SELECT i.id, i.day, i.key, coalesce(i.holder, i.label) AS label, i.mbid,
   CASE WHEN i.holder IS NOT NULL THEN CASE WHEN i.mbid IS NULL THEN 'unmapped' ELSE 'resolved' END
        WHEN i.key = i.lkey OR i.lstate = 'missing' THEN i.lstate
        WHEN i.mbid IS NULL THEN 'unmapped' ELSE 'resolved' END AS state, i.weight
 FROM {kind}_item i
)
"""


_ALBUM_STAGE = _item_stage(
    "album", "album", "coalesce(l.release_group_mbid,l.release_mbid)::text", "release_name"
)
_TRACK_STAGE = _item_stage("track", "song", "l.recording_mbid::text", "track_name")


def common_text(flags: MapFlags) -> str:
    """Statement prefix for these flags. No song/album rules => the Phase 2 text, unchanged."""
    base = COMMON_MAPPED if flags.artist else COMMON
    if not (flags.song or flags.album):
        return base
    if flags.album:
        base = base.replace("), album_values AS (", "), album_values0 AS (", 1)
    if flags.song:
        base = base.replace("), track_values AS (", "), track_values0 AS (", 1)
    return (
        base.rstrip("\n")
        + (_ALBUM_STAGE if flags.album else "")
        + (_TRACK_STAGE if flags.song else "")
    )


# Rankings-only label recovery. Appended to COMMON for rankings/albums and rankings/tracks ONLY;
# pies/evolution/coverage/countries keep album_values/track_values untouched. Keys, weights,
# counts and totals never change: only the label (and the badge state derived from it).
# FOLD mirrors `normalized`: NFKC + trim + Unicode casefold, so two spellings that fold equal
# are "consistent"; the displayed spelling is deterministic (min of the trimmed raw names).
FOLD = """coalesce((SELECT string_agg(coalesce(CAST(:casefold AS jsonb)->>ch, ch), ''
   ORDER BY ord) FROM regexp_split_to_table(btrim(normalize(name, NFKC), :whitespace), '')
   WITH ORDINALITY AS chars(ch, ord)), '')"""


# One label per album bucket (ranking key), shared by the legacy and snapshot readers. Spellings
# that fold equal pool their votes (shown spelling: min of them, as recovery does). The winning
# spelling has the most distinct tracks (a title shared by many songs is the album, one carried
# by a single song is usually that song), then the most listens, then the smallest folded text.
# Evaluated over the listens in range only: counts never depend on it.
ALBUM_LABEL_PICK = f"""album_label_raw AS MATERIALIZED (
 SELECT v.key, v.label, l.track_name FROM album_base v JOIN selected l ON l.id=v.id
 WHERE v.mbid IS NOT NULL AND v.state<>'missing'
), album_label_fold AS MATERIALIZED (
 SELECT name, {FOLD} AS folded FROM (SELECT DISTINCT label AS name FROM album_label_raw) d
), album_label_votes AS (
 SELECT r.key, f.folded, min(r.label) AS label, count(DISTINCT r.track_name) AS tracks,
        count(*) AS n
 FROM album_label_raw r JOIN album_label_fold f ON f.name=r.label GROUP BY r.key, f.folded
), album_label_pick AS (
 SELECT DISTINCT ON (key) key, label FROM album_label_votes
 ORDER BY key, tracks DESC, n DESC, folded
)"""


def _evidence(p: str, column: str, buckets: str, kind: str | None = None) -> str:
    """Stage CTEs: one indexed probe per distinct id over ALL history (never a listens scan),
    stored history winning per identity and the positive cache only filling the rest."""
    kind = kind or p
    return f"""{p}_ids AS MATERIALIZED (SELECT DISTINCT id FROM {buckets}),
{p}_raw AS MATERIALIZED (
 SELECT i.id, h.name, 'history' AS src FROM {p}_ids i
 CROSS JOIN LATERAL (SELECT DISTINCT l.release_name AS name FROM listens l
   WHERE l.{column}=i.id AND l.release_name IS NOT NULL) h
 UNION ALL
 SELECT i.id, c.title, 'cache' FROM {p}_ids i
 JOIN release_title_cache c ON c.entity_type='{kind}' AND c.entity_mbid=i.id
), {p}_folded AS MATERIALIZED (
 SELECT e.id, e.name, e.src, f.folded FROM {p}_raw e
 JOIN (SELECT name, {FOLD} AS folded FROM (SELECT DISTINCT name FROM {p}_raw) d) f
   ON f.name=e.name WHERE f.folded<>''
), {p}_evidence AS (
 SELECT * FROM {p}_folded e WHERE e.src='history' OR NOT EXISTS (
   SELECT 1 FROM {p}_folded h WHERE h.id=e.id AND h.src='history')
), {p}_bucket_evidence AS MATERIALIZED (
 SELECT r.key, e.folded, btrim(e.name, :whitespace) AS title
 FROM {buckets} r JOIN {p}_evidence e ON e.id=r.id
)"""


ALBUM_RANKING = f"""
, album_base AS MATERIALIZED (SELECT * FROM album_values),
{ALBUM_LABEL_PICK},
album_buckets AS (
 SELECT a.key, a.named, p.label AS explicit_label FROM (
   SELECT key, bool_or(state<>'missing') AS named
   FROM album_base WHERE mbid IS NOT NULL GROUP BY key) a
 LEFT JOIN album_label_pick p ON p.key=a.key
), bucket_releases AS MATERIALIZED (
 -- Only fully unnamed MBID buckets look anything up; ids are deduplicated.
 SELECT DISTINCT v.key, l.release_mbid AS id FROM album_buckets b
 JOIN album_base v ON v.key=b.key JOIN selected l ON l.id=v.id
 WHERE NOT b.named AND l.release_mbid IS NOT NULL
), {_evidence("release", "release_mbid", "bucket_releases")}
, bucket_groups AS MATERIALIZED (
 -- Stage 2: release-group ids are probed ONLY for buckets with no usable exact release
 -- evidence (neither a hit nor a conflict), so a hot group never delays an exact hit.
 SELECT DISTINCT v.key, l.release_group_mbid AS id FROM album_buckets b
 JOIN album_base v ON v.key=b.key JOIN selected l ON l.id=v.id
 WHERE NOT b.named AND l.release_group_mbid IS NOT NULL
 AND NOT EXISTS (SELECT 1 FROM release_bucket_evidence e WHERE e.key=b.key)
), {_evidence("group", "release_group_mbid", "bucket_groups", "release_group")}
, recovered_albums AS (
 -- Exact release evidence (history+cache) decides; group evidence exists only for buckets
 -- without any. Two or more folded titles drop the bucket (never bridged or fallen through).
 SELECT key, min(title) AS title FROM (
   SELECT key, folded, title FROM release_bucket_evidence
   UNION ALL SELECT key, folded, title FROM group_bucket_evidence) e
 GROUP BY key HAVING count(DISTINCT folded)=1
), album_ranking_values AS (
 -- Unresolved albums are dropped HERE, i.e. before rank, LIMIT, Other and the share base.
 SELECT v.id, v.day, v.key,
   CASE WHEN v.state<>'missing' THEN coalesce(b.explicit_label, v.label)  -- one label per bucket
        ELSE coalesce(b.explicit_label, r.title) END AS label,
   v.mbid,
   CASE WHEN v.state<>'missing' THEN v.state ELSE 'resolved' END AS state, v.weight
 FROM album_base v JOIN album_buckets b ON b.key=v.key
 LEFT JOIN recovered_albums r ON r.key=v.key
 WHERE b.named OR r.title IS NOT NULL
 UNION ALL
 SELECT v.id, v.day, v.key, v.label, v.mbid, v.state, v.weight FROM album_base v
 WHERE v.state<>'missing' AND v.mbid IS NULL  -- named, name-keyed albums
)
"""

TRACK_RANKING = f"""
, track_buckets AS (
 SELECT key, bool_or(state<>'missing') AS named,
        min(label) FILTER (WHERE state<>'missing') AS explicit_label
 FROM track_values WHERE mbid IS NOT NULL GROUP BY key
), track_blank AS MATERIALIZED (
 SELECT key, CAST(key AS uuid) AS id FROM track_buckets WHERE NOT named
), track_raw AS MATERIALIZED (
 SELECT t.key, h.name FROM track_blank t CROSS JOIN LATERAL (
   SELECT DISTINCT l.track_name AS name FROM listens l
   WHERE l.recording_mbid=t.id AND l.track_name IS NOT NULL) h
), track_folded AS (
 SELECT r.key, btrim(r.name, :whitespace) AS title, f.folded FROM track_raw r
 JOIN (SELECT name, {FOLD} AS folded FROM (SELECT DISTINCT name FROM track_raw) d) f
   ON f.name=r.name WHERE f.folded<>''
), recovered_tracks AS (
 SELECT key, min(title) AS title FROM track_folded GROUP BY key
 HAVING count(DISTINCT folded)=1
), track_ranking_values AS (
 SELECT v.id, v.day, v.key,
   CASE WHEN v.state<>'missing' THEN v.label
        ELSE coalesce(b.explicit_label, r.title, v.label) END AS label,
   v.mbid,
   CASE WHEN v.state<>'missing' OR (b.explicit_label IS NULL AND r.title IS NULL)
        THEN v.state ELSE 'resolved' END AS state, v.weight
 FROM track_values v LEFT JOIN track_buckets b ON b.key=v.key
 LEFT JOIN recovered_tracks r ON r.key=v.key
)
"""


def _common(c: Connection) -> str:
    """Statement prefix for this snapshot: legacy text unless a map/rule set is non-empty."""
    return common_text(map_flags(c))


RECOVERY_FAMILIES = ("rankings/albums", "rankings/tracks")
RANKING_RECOVERY = {
    "albums": ("album_ranking_values", ALBUM_RANKING),
    "tracks": ("track_ranking_values", TRACK_RANKING),
}

SUMMARY = """
SELECT coalesce(sum(w), 0)::float8 AS minutes,
       count(*) AS plays,
       (SELECT count(DISTINCT key) FROM track_values
        WHERE state<>'missing' OR mbid IS NOT NULL) AS tracks,
       (SELECT count(DISTINCT key) FROM artist_values) AS artists
FROM selected
"""

COVERAGE = """
SELECT count(*) AS total,
 (SELECT count(DISTINCT id) FROM artist_values) AS artists,
 (SELECT count(DISTINCT id) FROM genre_values) AS genres,
 (SELECT count(DISTINCT id) FROM country_values) AS countries
FROM selected
"""
# Same country_credits (1/N over unique country-resolved credits) as country_values, so each
# country's artist listens sum to its /api/countries total for identical filters.
COUNTRY_ARTISTS = """
, credit_weights AS (
 SELECT c.id, c.key, c.mbid, c.code, s.w / count(*) OVER (PARTITION BY c.id) AS weight
 FROM country_credits c JOIN selected s ON s.id=c.id
)
SELECT w.key AS key, min(u.label) AS label, w.mbid AS mbid, NULL::text AS image_url,
       CASE WHEN bool_or(u.state='missing') THEN 'missing'
            WHEN bool_or(u.state='resolved') THEN 'resolved' ELSE 'unmapped' END AS state,
       sum(w.weight)::float8 AS listens
FROM credit_weights w JOIN unique_credits u ON u.id=w.id AND u.key=w.key
WHERE w.code=:country GROUP BY w.key, w.mbid ORDER BY listens DESC, key LIMIT :limit
"""
# Artwork is keyed by exact MBID (albums by release group, tracks by recording, artists by MBID)
# in `artwork`, or by the stable `name:` ranking key in `artwork_name` for entities without an
# MBID. A key is either a UUID or `name:...`, so the two joins can never both match. The join
# only reads image_url: keys, labels, totals and ordering never depend on artwork. Genres have
# no artwork.
ARTWORK_TYPES = {"artists": "artist", "albums": "album", "tracks": "track"}
# Pies and evolution share one rule: every named entity with a share of AT LEAST 1% of the
# included listens of the selected range (listens*100 >= included, so an exact 1% is kept) gets a
# slice/series, with no Top-N truncation first; the remaining mass is one combined Other.
# Rounding to 9 decimals absorbs float noise from fractional weights so an exact 1% ties.
SHARE_FAMILIES = ("pies/", "evolution/")
SHARE_THRESHOLD = "round(listens::numeric, 9) * 100 >= :included"
# At most 100 entities can each hold >= 1%, so a share view has at most 100 named entries + Other.
MAX_SHARE_ENTRIES = 100
PIE_SLICES = f"""
 SELECT key, label, false AS is_other, listens FROM totals WHERE {SHARE_THRESHOLD}
 UNION ALL
 SELECT 'other', 'Other', true, sum(listens)::float8 FROM totals
 WHERE NOT ({SHARE_THRESHOLD}) HAVING count(*)>0
 ORDER BY is_other, listens DESC, key
"""
# Families whose values can be minutes; everything else (pies, evolution) always counts listens.
MINUTES_FAMILIES = (
    "heatmap",
    "countries",
    COUNTRY_ARTISTS_FAMILY,
    "rankings/artists",
    "rankings/albums",
    "rankings/tracks",
    "rankings/genres",
)
# Minutes share denominators: the minutes of the listens each dimension's coverage includes.
# None = every selected listen.
MINUTES_INCLUDED_SOURCE = {
    "artists": "artist_values",
    "genres": "genre_values",
    "countries": "country_values",
    "albums": None,
    "tracks": None,
}
ITEM_TYPES: dict[str, Literal["song", "album"]] = {"tracks": "song", "albums": "album"}
TABLES = {
    "artists": "artist_values",
    "albums": "album_values",
    "tracks": "track_values",
    "genres": "genre_values",
}


# Closed, internal identifier substitution only. Every user value remains bound.
def totals_sql(dimension: str, table: str | None = None) -> str:
    return f"""
 SELECT key,
        coalesce(min(label) FILTER (WHERE mbid IS NOT NULL), min(label)) AS label,
        min(mbid) AS mbid,
        CASE WHEN bool_or(state='missing') THEN 'missing'
             WHEN bool_or(state='resolved') THEN 'resolved' ELSE 'unmapped' END AS state,
        sum(weight)::float8 AS listens
 FROM {table or TABLES[dimension]} GROUP BY key
 """


def _unchecked(result: dict[str, Any]) -> bool:
    """True when an eligibility check timed out: such a page must not be cached."""
    return any(
        (a := i.get("action")) is not None and a["unavailable_code"] == "check_unavailable"
        for i in result.get("items", ())
    )


class ResponseCache:
    """Thread-safe TTL/LRU with entry AND serialized byte budgets; copies on access."""

    def __init__(
        self,
        ttl: float = CACHE_TTL_SECONDS,
        max_entries: int = CACHE_MAX_ENTRIES,
        max_bytes: int = CACHE_MAX_BYTES,
    ) -> None:
        self.ttl, self.max_entries, self.max_bytes = ttl, max_entries, max_bytes
        self.entries: OrderedDict[tuple[Any, ...], tuple[float, int, dict[str, Any]]] = (
            OrderedDict()
        )
        self.bytes = 0
        self.lock = Lock()

    def get(self, key: tuple[Any, ...]) -> dict[str, Any] | None:
        with self.lock:
            entry = self.entries.get(key)
            if entry is None:
                return None
            if monotonic() >= entry[0]:
                self.bytes -= self.entries.pop(key)[1]
                return None
            self.entries.move_to_end(key)
            return deepcopy(entry[2])

    def put(self, key: tuple[Any, ...], response: dict[str, Any]) -> None:
        size = len(json.dumps(response, default=str).encode())
        if size > self.max_bytes:
            return
        with self.lock:
            if key in self.entries:
                self.bytes -= self.entries.pop(key)[1]
            self.entries[key] = (monotonic() + self.ttl, size, deepcopy(response))
            self.bytes += size
            while len(self.entries) > self.max_entries or self.bytes > self.max_bytes:
                self.bytes -= self.entries.popitem(last=False)[1][1]


class SQLStatisticsQueries:
    def __init__(self, engine: Engine, cache: ResponseCache | None = None) -> None:
        self.engine = engine
        self.cache = cache if cache is not None else ResponseCache()

    def _common(self, c: Connection) -> str:
        """Statement prefix defining `selected` and the *_values CTEs (overridable)."""
        return _common(c)

    def _history(self, c: Connection) -> str:
        """Relation holding all listens (evolution extent)."""
        return "listens"

    def _years_scope(self, c: Connection) -> Any:
        """Read-version part of the heatmap years cache key (legacy: generation only)."""
        return "legacy"

    def _heatmap_years(self, c: Connection, params: dict[str, Any], generation: int) -> list[int]:
        """Distinct local years with a listen, newest first, from the UNFILTERED listen source.

        Independent of range/metric, so cached per (tz, read version). One index probe per
        existing year (skip scan on listened_at), not a scan of the history.
        """
        key = ("heatmap-years", params["tz"], self._years_scope(c), generation)
        cached = self.cache.get(key)
        if cached is not None:
            return list(cached["years"])
        years = list(
            c.execute(
                text(
                    "WITH RECURSIVE h AS NOT MATERIALIZED (SELECT listened_at FROM "
                    + self._history(c)
                    + "), yrs(t) AS (SELECT (SELECT min(listened_at) FROM h) UNION ALL "
                    "SELECT (SELECT min(listened_at) FROM h WHERE listened_at >= "
                    "make_date(extract(year FROM yrs.t AT TIME ZONE :tz)::int + 1, 1, 1)"
                    "::timestamp AT TIME ZONE :tz) FROM yrs WHERE yrs.t IS NOT NULL "
                    "AND extract(year FROM yrs.t AT TIME ZONE :tz) < 9999) "
                    "SELECT extract(year FROM t AT TIME ZONE :tz)::int AS y FROM yrs "
                    "WHERE t IS NOT NULL ORDER BY y DESC"
                ),
                {"tz": params["tz"]},
            ).scalars()
        )
        self.cache.put(key, {"years": years})
        return years

    def _ranking_extra(self, c: Connection, kind: str, dimension: str) -> tuple[str | None, str]:
        """(value source override, extra CTEs) for rankings; shared by the snapshot reader."""
        if kind == "rankings" and dimension == "genres":
            return "genre_ranking_values", ""
        if kind == "rankings" and dimension in RANKING_RECOVERY:
            return RANKING_RECOVERY[dimension]
        return None, ""

    @contextmanager
    def _connection(self) -> Iterator[Connection]:
        try:
            with self.engine.connect().execution_options(isolation_level="REPEATABLE READ") as c:
                yield c
        except SQLAlchemyError:
            # Never surface SQL, connection URLs or driver diagnostics publicly.
            raise StatisticsUnavailable("Statistics database unavailable") from None

    def _snapshot(self, c: Connection, *, statement_timeout_ms: int = 10_000) -> dict[str, Any]:
        c.execute(text("SET TRANSACTION READ ONLY"))
        c.execute(
            text("SELECT set_config('statement_timeout', :timeout, true)"),
            {"timeout": str(statement_timeout_ms)},
        )
        row = (
            c.execute(
                text("""
          SELECT ingestion_generation + enrichment_generation + identity_generation AS generation,
                 CASE WHEN ingestion_generation > 0 THEN last_updated END AS last_updated,
                 CASE WHEN ingestion_generation > 0 THEN
                   greatest(0, floor(extract(epoch FROM (now()-last_updated))))::bigint END AS lag
          FROM data_generation WHERE id=1
        """)
            )
            .mappings()
            .first()
        )
        return dict(row) if row else {"generation": 0, "last_updated": None, "lag": None}

    @staticmethod
    def _params(filters: StatisticsFilter) -> dict[str, Any]:
        validate_filters(filters.from_date, filters.to_date, filters.limit)
        if filters.country_code is not None:
            validate_country_code(filters.country_code)
        zones = load_timezones()
        if filters.timezone not in zones:
            raise InvalidStatisticsRequest("Unsupported IANA timezone")
        return {
            "from_date": filters.from_date,
            "to_date": filters.to_date,
            "tz": zones[filters.timezone],
            "limit": filters.limit,
            "casefold": CASEFOLD,
            "whitespace": WHITESPACE,
            "country_codes": COUNTRY_CODES,
            "country": filters.country_code,
            "minutes": False,
        }

    def _coverage(self, c: Connection, params: dict[str, Any], generation: int) -> dict[str, Any]:
        key = ("coverage", params["from_date"], params["to_date"], params["tz"], generation)
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        counts = c.execute(text(self._common(c) + COVERAGE), params).mappings().one()
        total = counts["total"]
        result = {
            d: Coverage(
                total, counts[d] if d in ("artists", "genres", "countries") else total
            ).as_dict()
            for d in DIMENSIONS
        }
        self.cache.put(key, result)
        return result

    def query(
        self, family: str, filters: StatisticsFilter, snapshot: int | None = None
    ) -> dict[str, Any]:
        if family not in SUPPORTED_FAMILIES:
            raise InvalidStatisticsRequest("Unsupported chart family")
        params = self._params(filters)
        minutes = (
            filters.metric == "minutes" and family in MINUTES_FAMILIES
        ) or family == "summary"
        params["minutes"] = minutes
        with self._connection() as c:
            # Cold charts compete for database CPU. Give their aggregate statements more
            # headroom without changing the role default or the separate health path.
            snap = self._snapshot(c, statement_timeout_ms=15_000)
            # JIT compile time (>1-2 s on the large chart statements) dominates their runtime
            # and grows with every identity/map CTE, so it is disabled for ALL chart families
            # (transaction-local; results are unaffected).
            c.execute(text("SELECT set_config('jit', 'off', true)"))
            if map_flags(c).any:
                # CTE row estimates are guesses; with grouping CTEs present they lead to merge
                # joins sized for billions of rows. Hash joins are right for every join here.
                c.execute(text("SELECT set_config('enable_mergejoin', 'off', true)"))
            key = (
                family,
                params["from_date"],
                params["to_date"],
                params["tz"],
                None if family.startswith(SHARE_FAMILIES) or family == "summary" else filters.limit,
                filters.country_code,
                minutes,
                snap["generation"],
            )
            cached = self.cache.get(key)
            if cached is not None:
                return cached
            result: dict[str, Any] = {
                "range": {
                    "from_date": filters.from_date,
                    "to_date": filters.to_date,
                    "tz": params["tz"],
                },
                "coverage": self._coverage(c, params, snap["generation"]),
                "generation": snap["generation"],
                "last_updated": snap["last_updated"],
                "fixture": False,
            }
            if family == "summary":
                # Totals come from `selected` (one row per listen) so credit joins cannot inflate
                # plays/minutes; identities reuse the ranking keys, uncapped.
                result.update(
                    dict(c.execute(text(self._common(c) + SUMMARY), params).mappings().one())
                )
            elif family == "heatmap":
                # Sparse daily cells keep all-time valid; missing dates mean zero.
                result.update(
                    week_starts_on="monday",
                    years=self._heatmap_years(c, params, snap["generation"]),
                    cells=[
                        dict(r)
                        for r in c.execute(
                            text(
                                self._common(c)
                                + "SELECT day, round(sum(w))::bigint AS listens FROM selected "
                                "GROUP BY day ORDER BY day"
                            ),
                            params,
                        ).mappings()
                    ],
                )
            elif family == COUNTRY_ARTISTS_FAMILY:
                if filters.country_code is None:
                    raise InvalidStatisticsRequest("Unsupported country code")
                included = self._included(c, params, "countries", result["coverage"])
                result["dimension"] = "artists"
                result["items"] = [
                    {
                        "key": r["key"],
                        "label": r["label"],
                        "mbid": r["mbid"],
                        "metadata_state": r["state"],
                        "listens": r["listens"],
                        # Same denominator as /api/countries: shares sum to that country's share.
                        "share": self._share(r["listens"], included),
                        "image_url": validate_image_url(r["image_url"]),
                    }
                    for r in c.execute(text(self._common(c) + COUNTRY_ARTISTS), params).mappings()
                ]
                self._apply_artwork(c, result["items"], "artist", params)
            elif family == "countries":
                included = self._included(c, params, "countries", result["coverage"])
                result["countries"] = [
                    {
                        "code": r["code"],
                        "listens": r["listens"],
                        "share": self._share(r["listens"], included),
                    }
                    for r in c.execute(
                        text(
                            self._common(c)
                            + """
                      SELECT code, sum(weight)::float8 AS listens FROM country_values
                      GROUP BY code ORDER BY listens DESC, code
                    """
                        ),
                        params,
                    ).mappings()
                ]
            else:
                kind, dimension = family.split("/")
                result["dimension"] = dimension
                included = self._included(c, params, dimension, result["coverage"])
                # Genre rankings alone use appearance counting; see genre_ranking_values.
                source, extra = self._ranking_extra(c, kind, dimension)
                common = self._common(c) + extra
                if source and dimension == "genres":
                    # Shares use total appearances (sum to 1); coverage unchanged.
                    included = c.execute(
                        text(common + f"SELECT coalesce(sum(weight),0)::float8 FROM {source}"),
                        params,
                    ).scalar_one()
                if kind == "evolution":
                    result.update(self._evolution(c, dimension, {**params, "included": included}))
                elif kind == "pies":
                    result["slices"] = [
                        {
                            "key": r["key"],
                            "label": r["label"],
                            "is_other": r["is_other"],
                            "listens": r["listens"],
                            "share": self._share(r["listens"], included),
                        }
                        for r in c.execute(
                            text(
                                self._common(c)
                                + ", totals AS ("
                                + totals_sql(dimension)
                                + ")"
                                + PIE_SLICES
                            ),
                            {**params, "included": included},
                        ).mappings()
                    ]
                else:
                    # LIMIT N+1 cannot give Other's exact sum, so SQL returns top N + sum(tail).
                    art_type = ARTWORK_TYPES.get(dimension)
                    rows = (
                        c.execute(
                            text(
                                common
                                + ", totals AS ("
                                + totals_sql(dimension, source)
                                + """),
                      ranked AS (SELECT *, row_number() OVER (ORDER BY listens DESC,key) AS rank
                                 FROM totals)
                      SELECT r.key,r.label,r.mbid,r.state,r.listens,false AS is_other,
                             NULL::text AS image_url,
                             (SELECT sum(listens) FROM totals)::float8 AS ranked_total
                      FROM ranked r
                      WHERE r.rank<=:limit
                      UNION ALL
                      SELECT 'other','Other',NULL,'resolved',sum(listens),true,NULL::text,
                             (SELECT sum(listens) FROM totals)::float8
                      FROM ranked
                      WHERE rank>:limit HAVING count(*)>0
                      ORDER BY is_other, listens DESC, key
                    """
                            ),
                            params,
                        )
                        .mappings()
                        .all()
                    )
                    if kind == "rankings" and dimension == "albums":
                        # Shares: named albums before LIMIT (one pass; coverage stays overall).
                        included = float(rows[0]["ranked_total"]) if rows else 0
                    if kind == "rankings":
                        result["items"] = [
                            {
                                "key": r["key"],
                                "label": r["label"],
                                "mbid": r["mbid"],
                                "metadata_state": r["state"],
                                "listens": r["listens"],
                                "share": self._share(r["listens"], included),
                                "image_url": validate_image_url(r["image_url"]),
                            }
                            for r in rows
                            if not r["is_other"]
                        ]
                        if art_type:
                            self._apply_artwork(c, result["items"], art_type, params)
                        self._apply_actions(c, result["items"], dimension)
                    else:
                        result["slices"] = [
                            {
                                "key": r["key"],
                                "label": r["label"],
                                "is_other": r["is_other"],
                                "listens": r["listens"],
                                "share": self._share(r["listens"], included),
                            }
                            for r in rows
                        ]
            if not _unchecked(result):
                self.cache.put(key, result)
            return result

    @staticmethod
    def _apply_artwork(
        c: Connection, items: list[dict[str, Any]], kind: str, params: dict[str, Any]
    ) -> None:
        """Covers come from the shared resolver. Display-only: keys, labels, totals and order
        are untouched, nothing is stored."""
        covers = resolve_ranked_artwork(c, kind, (i["key"] for i in items), params)
        for item in items:
            item["image_url"] = covers.get(item["key"])

    @staticmethod
    def _apply_actions(c: Connection, items: list[dict[str, Any]], dimension: str) -> None:
        """Merge action of track/album rows (3.3), one batch per page; artists/genres: null."""
        etype = ITEM_TYPES.get(dimension)
        if etype is None:
            return
        actions = item_actions(c, etype, (i["key"] for i in items))
        for item in items:
            item["action"] = actions[item["key"]].model_dump()

    def _included(
        self, c: Connection, params: dict[str, Any], dimension: str, coverage: dict[str, Any]
    ) -> float:
        """Share denominator: included listens, or in minutes mode their total minutes."""
        if not params["minutes"]:
            return float(coverage[dimension]["included_listens"])
        table = MINUTES_INCLUDED_SOURCE[dimension]
        where = f" WHERE id IN (SELECT id FROM {table})" if table else ""
        return float(
            c.execute(
                text(self._common(c) + f"SELECT coalesce(sum(w),0)::float8 FROM selected{where}"),
                params,
            ).scalar_one()
        )

    @staticmethod
    def _share(value: float, included: float) -> float:
        return min(1.0, max(0.0, value / included)) if included else 0.0

    def _evolution(self, c: Connection, dimension: str, params: dict[str, Any]) -> dict[str, Any]:
        # Extreme calendar bounds express all-time: trim only those empty edges to
        # history. Ordinary custom ranges retain every requested zero-filled bucket.
        extent = (
            c.execute(
                text(
                    self._common(c)
                    + """
          , extent AS (
            SELECT CASE WHEN count(*)>0 THEN CASE
                     WHEN CAST(:from_date AS date)=date '0001-01-01'
                     THEN (min(listened_at) AT TIME ZONE :tz)::date
                     ELSE CAST(:from_date AS date) END END AS lo,
                   CASE WHEN count(*)>0 THEN CASE
                     WHEN CAST(:to_date AS date)=date '9999-12-31'
                     THEN (max(listened_at) AT TIME ZONE :tz)::date
                     ELSE CAST(:to_date AS date) END END AS hi
            FROM """
                    + self._history(c)
                    + """
          )
          SELECT lo, hi, CASE WHEN hi-lo<90 THEN 'day'
                 WHEN hi-lo<730 THEN 'week' ELSE 'month' END AS unit,
                 (SELECT count(DISTINCT key) FROM """
                    + TABLES[dimension]
                    + """
                 ) AS categories FROM extent
        """
                ),
                params,
            )
            .mappings()
            .one()
        )
        unit = extent["unit"]
        if extent["lo"] is None or extent["lo"] > extent["hi"]:
            return {"bucket_unit": "day", "buckets": [], "series": []}
        if extent["hi"] == date.max:
            raise InvalidStatisticsRequest("Exclusive bucket end exceeds the supported calendar")
        p = {**params, "unit": unit, "lo": extent["lo"], "hi": extent["hi"]}
        buckets = [
            dict(r)
            for r in c.execute(
                text("""
          SELECT greatest(d::date, CAST(:from_date AS date)) AS start,
                 least((d+CAST('1 ' || :unit AS interval))::date,
                       CAST(:to_date AS date)+1) AS end,
                 (d+CAST('1 ' || :unit AS interval))::date > CAST(:to_date AS date)+1 AS partial
          FROM generate_series(date_trunc(:unit, CAST(:lo AS timestamp)),
               date_trunc(:unit, CAST(:hi AS timestamp)), CAST('1 ' || :unit AS interval)) d
          ORDER BY d
        """),
                p,
            ).mappings()
        ]
        if len(buckets) > MAX_BUCKETS:
            raise InvalidStatisticsRequest("Range exceeds the supported bucket budget")
        # More than 100 entities cannot each reach 1% of the total, so at most 100 + Other series.
        series_count = min(extent["categories"], MAX_SHARE_ENTRIES) + int(
            extent["categories"] > MAX_SHARE_ENTRIES
        )
        if len(buckets) * series_count > MAX_EVOLUTION_VALUES:
            raise InvalidStatisticsRequest("Range exceeds the evolution value budget")
        rows = c.execute(
            text(
                self._common(c)
                + ", totals AS ("
                + totals_sql(dimension)
                + """),
          top AS (SELECT key FROM totals WHERE """
                + SHARE_THRESHOLD
                + """),
          grouped AS (
            SELECT CASE WHEN t.key IS NULL THEN 'other' ELSE v.key END AS key,
              CASE WHEN t.key IS NULL THEN 'Other' ELSE min(v.label) END AS label,
              t.key IS NULL AS is_other, date_trunc(:unit,v.day)::date AS bucket,
              sum(v.weight)::float8 AS listens
            FROM """
                + TABLES[dimension]
                + """ v LEFT JOIN top t ON t.key=v.key
            GROUP BY t.key,v.key,date_trunc(:unit,v.day)
          )
          SELECT key,min(label) AS label,is_other,bucket,sum(listens)::float8 AS listens
          FROM grouped GROUP BY key,is_other,bucket ORDER BY is_other,key,bucket
        """
            ),
            p,
        ).mappings()
        bucket_index = {r["start"]: i for i, r in enumerate(buckets)}
        series: dict[str, dict[str, Any]] = {}
        for r in rows:
            if r["key"] not in series:
                series[r["key"]] = {
                    "key": r["key"],
                    "label": r["label"],
                    "is_other": r["is_other"],
                    "values": [0.0] * len(buckets),
                }
            s = series[r["key"]]
            # First partial week/month starts at the requested date rather than before it.
            bucket = max(r["bucket"], params["from_date"])
            s["values"][bucket_index[bucket]] = r["listens"]
        # Stable order: largest whole-range total first, key as tie-break, Other always last.
        ordered = sorted(
            series.values(),
            key=lambda x: (x["is_other"], -round(sum(x["values"]), 9), x["key"]),
        )
        return {"bucket_unit": unit, "buckets": buckets, "series": ordered}

    def health(self) -> dict[str, Any]:
        params = self._params(StatisticsFilter(date.min, date.max, "UTC", 10))
        with self._connection() as c:
            s = self._snapshot(c)
            return {
                "status": "ok" if s["lag"] is not None and s["lag"] <= 86400 else "degraded",
                "mode": "live",
                "last_updated": s["last_updated"],
                "sync_lag_seconds": s["lag"],
                "generation": s["generation"],
                "coverage": self._coverage(c, params, s["generation"]),
            }
