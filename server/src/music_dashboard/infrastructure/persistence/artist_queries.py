"""Artist-scoped SQL. Raw event ordering remains private inside the adapter."""

from __future__ import annotations

from typing import Any

from sqlalchemy import Connection, text

from music_dashboard.domain.identity_keys import (
    Grouped,
    Pair,
    decode_name_key,
    encode_name_key,
    is_mbid_key,
)
from music_dashboard.infrastructure.persistence.identity_map import (
    MapFlags,
    canon_lookup,
    group_members,
    remap_credits,
    resolve_root,
)
from music_dashboard.infrastructure.persistence.statistics_queries import (
    ALBUM_RANKING,
    CASEFOLD,
    COMMON,
    COMMON_MAPPED,
    FOLD,
    TRACK_RANKING,
    WHITESPACE,
    common_text,
)

# Reuse frozen identity/title policies without changing the frozen aggregate queries.
# MBID selection uses the existing artist index. Name selection normalizes distinct
# credit names, not hydrated listening history. EXISTS avoids duplicated credits.
MATCH = f"""
WITH candidate_names AS (
 SELECT DISTINCT artist_name AS name FROM listen_artists WHERE CAST(:mbid AS text) IS NULL
 UNION SELECT DISTINCT artist_name FROM listens l WHERE CAST(:mbid AS text) IS NULL
 AND NOT EXISTS (SELECT 1 FROM listen_artists a WHERE a.listen_id=l.id)
), folded_names AS MATERIALIZED (
 SELECT name, {FOLD} AS folded FROM candidate_names
), matched AS MATERIALIZED (
 SELECT DISTINCT a.listen_id AS id FROM listen_artists a
 WHERE (CAST(:mbid AS text) IS NOT NULL AND a.artist_mbid=CAST(:mbid AS uuid))
 OR (CAST(:mbid AS text) IS NULL AND a.artist_mbid IS NULL AND EXISTS (
   SELECT 1 FROM folded_names n WHERE n.name=a.artist_name AND n.folded=:name))
 UNION ALL
 SELECT l.id FROM listens l WHERE CAST(:mbid AS text) IS NULL
 AND NOT EXISTS (SELECT 1 FROM listen_artists a WHERE a.listen_id=l.id)
 AND EXISTS (SELECT 1 FROM folded_names n WHERE n.name=l.artist_name AND n.folded=:name)
), selected AS MATERIALIZED (
 SELECT l.*, (l.listened_at AT TIME ZONE :tz)::date AS day,
  CASE WHEN CAST(:minutes AS boolean)
       THEN coalesce(d.duration_ms, (SELECT avg(duration_ms) FROM recording_durations), 0)
            / 60000.0
       ELSE 1.0 END AS w
 FROM matched m JOIN listens l ON l.id=m.id
 LEFT JOIN recording_durations d ON d.recording_mbid=l.recording_mbid
)
"""
# COMMON's later CTEs retain canonical album resolution over ALL history and the
# established missing-metadata rules, while selected is restricted to this artist.
SCOPED = MATCH + ", names AS (" + COMMON.split("), names AS (", 1)[1]

# Effective-map variant (S10): listens credited to ANY member key of the requested group
# (`:mbids` / `:names` hold the member MBIDs / folded name-only members). Used only when the
# effective map is non-empty; the legacy statements above stay untouched otherwise.
MATCH_GROUP = f"""
WITH candidate_names AS (
 SELECT DISTINCT artist_name AS name FROM listen_artists
 WHERE cardinality(CAST(:names AS text[])) > 0 AND artist_mbid IS NULL
 UNION SELECT DISTINCT artist_name FROM listens l
 WHERE cardinality(CAST(:names AS text[])) > 0
 AND NOT EXISTS (SELECT 1 FROM listen_artists a WHERE a.listen_id=l.id)
), folded_names AS MATERIALIZED (
 SELECT name, {FOLD} AS folded FROM candidate_names
), matched AS MATERIALIZED (
 SELECT a.listen_id AS id FROM listen_artists a
 WHERE a.artist_mbid = ANY(CAST(:mbids AS uuid[]))
 UNION
 SELECT a.listen_id FROM listen_artists a WHERE a.artist_mbid IS NULL AND EXISTS (
   SELECT 1 FROM folded_names n WHERE n.name=a.artist_name
   AND n.folded = ANY(CAST(:names AS text[])))
 UNION
 SELECT l.id FROM listens l
 WHERE NOT EXISTS (SELECT 1 FROM listen_artists a WHERE a.listen_id=l.id)
 AND EXISTS (SELECT 1 FROM folded_names n WHERE n.name=l.artist_name
   AND n.folded = ANY(CAST(:names AS text[])))
), selected AS MATERIALIZED (
 SELECT l.*, (l.listened_at AT TIME ZONE :tz)::date AS day,
  CASE WHEN CAST(:minutes AS boolean)
       THEN coalesce(d.duration_ms, (SELECT avg(duration_ms) FROM recording_durations), 0)
            / 60000.0
       ELSE 1.0 END AS w
 FROM matched m JOIN listens l ON l.id=m.id
 LEFT JOIN recording_durations d ON d.recording_mbid=l.recording_mbid
)
"""
SCOPED_GROUP = MATCH_GROUP + ", names AS (" + COMMON_MAPPED.split("), names AS (", 1)[1]


def match(p: dict[str, Any]) -> str:
    return MATCH_GROUP if p.get("members") is not None else MATCH


def scoped(p: dict[str, Any]) -> str:
    """Selection of this artist + the shared identity statements. With song/album rules the
    item stage (global projection, filtered/aggregated after: 16.6) is part of the prefix."""
    flags: MapFlags = p.get("flags") or MapFlags()
    if not (flags.song or flags.album):
        return SCOPED_GROUP if p.get("members") is not None else SCOPED
    grouped = p.get("members") is not None
    head = MATCH_GROUP if grouped else MATCH
    full = common_text(MapFlags(grouped, flags.song, flags.album))
    return head + ", names AS (" + full.split("), names AS (", 1)[1]


def params(
    key: str,
    tz: str = "UTC",
    minutes: bool = False,
    members: list[str] | None = None,
    flags: MapFlags | None = None,
) -> dict[str, Any]:
    """`key` is the canonical root when `members` (all member keys incl. the root) is given:
    the effective map is non-empty and selection runs through MATCH_GROUP."""
    return {
        "key": key,
        "members": members,
        "flags": flags,
        "mbids": [m for m in members or [] if not m.startswith("name:")],
        "names": [m[5:] for m in members or [] if m.startswith("name:")],
        "mbid": None if key.startswith("name:") else key,
        "name": key[5:] if key.startswith("name:") else None,
        "casefold": CASEFOLD,
        "whitespace": WHITESPACE,
        "tz": tz,
        "country_codes": [],
        "minutes": minutes,
    }


def identity(c: Connection, p: dict[str, Any]) -> dict[str, Any] | None:
    row = (
        c.execute(
            text(
                scoped(p)
                + """
 SELECT min(u.label) AS label, round(sum(s.w))::bigint AS total
 FROM unique_credits u JOIN selected s ON s.id=u.id
 WHERE u.key=:key AND u.state<>'missing' HAVING count(*)>0
 """
            ),
            p,
        )
        .mappings()
        .first()
    )
    return dict(row) if row else None


def rankings(
    c: Connection,
    p: dict[str, Any],
    dimension: str,
    limit: int,
    after: tuple[int, str] | None,
) -> list[dict[str, Any]]:
    # Identifiers come only from the closed dimension map, never user SQL.
    extra, source = {
        "albums": (ALBUM_RANKING, "album_ranking_values"),
        "tracks": (TRACK_RANKING, "track_ranking_values"),
    }[dimension]
    rows = c.execute(
        text(
            scoped(p)
            + extra
            + f"""
 , totals AS (
   SELECT key, min(label) AS label, round(sum(weight))::bigint AS listens
   FROM {source} GROUP BY key
 )
 SELECT key, label, listens FROM totals
 WHERE CAST(:after_count AS bigint) IS NULL OR listens<CAST(:after_count AS bigint)
 OR (listens=CAST(:after_count AS bigint) AND key>:after_key)
 ORDER BY listens DESC,key LIMIT :limit
 """
        ),
        {
            **p,
            "after_count": after[0] if after else None,
            "after_key": after[1] if after else "",
            "limit": limit + 1,
        },
    ).mappings()
    return [dict(row) for row in rows]


def recent(
    c: Connection,
    p: dict[str, Any],
    limit: int,
    after: tuple[str, int] | None,
    prefix: str | None = None,
    canon: bool | None = None,
) -> list[dict[str, Any]]:
    """`prefix`/`canon` let another scope (genre pages) supply its own `selected` CTE."""
    # Page BEFORE projecting credits; each repeated listen stays a separate row.
    rows = [
        dict(row)
        for row in c.execute(
            text(
                (prefix or match(p))
                + f"""
 , page AS MATERIALIZED (
 SELECT * FROM selected WHERE CAST(:after_at AS text) IS NULL
 OR (listened_at,id)<(CAST(CAST(:after_at AS text) AS timestamptz),CAST(:after_id AS bigint))
 ORDER BY listened_at DESC,id DESC LIMIT :limit
 ), credit_names AS (
 SELECT DISTINCT a.artist_name AS name FROM listen_artists a JOIN page l ON l.id=a.listen_id
 UNION SELECT p.artist_name FROM page p
 ), credit_folded AS (
 SELECT name, {FOLD} AS folded FROM credit_names
 )
 SELECT l.id, l.listened_at, l.recording_mbid, l.release_group_mbid, l.release_mbid,
 l.artist_name AS raw_artist, l.track_name AS raw_track, l.release_name AS raw_album,
 coalesce(nullif(btrim(l.track_name,:whitespace),''),'[Missing title]') AS title,
 nullif(btrim(l.release_name,:whitespace),'') AS album,
 coalesce((SELECT jsonb_agg(jsonb_build_object(
   'key', CASE WHEN coalesce(n.folded,'')='' THEN NULL
               ELSE coalesce(a.artist_mbid::text,'name:'||n.folded) END,
   'label', coalesce(nullif(btrim(a.artist_name,:whitespace),''),'[Missing artist]'))
   ORDER BY a.position)
 FROM listen_artists a LEFT JOIN credit_folded n ON n.name=a.artist_name
 WHERE a.listen_id=l.id), jsonb_build_array(jsonb_build_object(
   'key', CASE WHEN coalesce(n.folded,'')='' THEN NULL ELSE 'name:'||n.folded END,
   'label',coalesce(nullif(btrim(l.artist_name,:whitespace),''),'[Missing artist]')))) AS artists
 FROM page l LEFT JOIN credit_folded n ON n.name=l.artist_name
 ORDER BY l.listened_at DESC,l.id DESC
 """
            ),
            {
                **p,
                "after_at": after[0] if after else None,
                "after_id": after[1] if after else 0,
                "limit": limit + 1,
            },
        ).mappings()
    ]
    if canon if canon is not None else p.get("members") is not None:
        # S14: canonical key/label, one credit per canonical key
        found = canon_lookup(c, {a["key"] for r in rows for a in r["artists"] if a["key"]})
        if found:
            for r in rows:
                r["artists"] = remap_credits(found, r["artists"])
    return rows


def canonical_sets(c: Connection, sets: list[list[dict[str, Any]]]) -> list[list[dict[str, Any]]]:
    """S16: credits of grouped artists take the canonical key/label and use the canonical key
    as their `fold`, so 'same artist' means 'same canonical key' in `resolve_credits`."""
    canon = canon_lookup(c, {x["key"] for credits in sets for x in credits if x["key"]})
    if not canon:
        return sets
    return [
        [
            {"key": g.key, "fold": g.key, "label": g.label}
            if (g := canon.get(x["key"] or "")) is not None
            else x
            for x in credits
        ]
        for credits in sets
    ]


def credit_sets(
    c: Connection, dimension: str, mbid: str, canon: bool = False
) -> list[list[dict[str, Any]]]:
    """Distinct ordered credit lists across listens of one album/track id (see resolve_credits)."""
    where = (
        "l.recording_mbid=CAST(:mbid AS uuid)"
        if dimension == "tracks"
        else "(l.release_group_mbid=CAST(:mbid AS uuid) OR l.release_mbid=CAST(:mbid AS uuid))"
    )
    rows = c.execute(
        text(
            f"""
 WITH sel AS MATERIALIZED (SELECT l.id, l.artist_name FROM listens l WHERE {{where}}),
 raw AS (
  SELECT s.id, a.position, a.artist_name AS name, a.artist_mbid::text AS mbid
  FROM sel s JOIN listen_artists a ON a.listen_id=s.id
  UNION ALL SELECT s.id, 0, s.artist_name, NULL FROM sel s
  WHERE NOT EXISTS (SELECT 1 FROM listen_artists a WHERE a.listen_id=s.id)
 ), folded AS (
  SELECT name, {FOLD} AS folded FROM (SELECT DISTINCT name FROM raw) d
 ), per AS (
  SELECT r.id, jsonb_agg(jsonb_build_object(
    'key', CASE WHEN coalesce(f.folded,'')='' THEN NULL
                ELSE coalesce(r.mbid,'name:'||f.folded) END,
    'fold', f.folded,
    'label', coalesce(nullif(btrim(r.name,:whitespace),''),'[Missing artist]'))
    ORDER BY r.position, r.name) AS credits
  FROM raw r LEFT JOIN folded f ON f.name=r.name GROUP BY r.id
 ) SELECT DISTINCT credits FROM per LIMIT 50
 """.replace("{where}", where)
        ),
        {"mbid": mbid, "casefold": CASEFOLD, "whitespace": WHITESPACE},
    ).scalars()
    out = []
    for credits in rows:
        # Unresolved (null key) credits make the whole set unreliable: never guess.
        if any(x["key"] is None for x in credits):
            return []
        out.append(credits)
    return canonical_sets(c, out) if canon else out


def resolve_credits(sets: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Reduce a bucket's per-listen credit lists to reliable credits; [] on any conflict.

    Rows link to the PRIMARY (first) credit, so sets may differ as long as they agree on it.
    Same artist is recognised by folded name; a name-only credit joins the single mbid credit
    of that name. Extra credits are kept only if every set agrees on them, else just the primary."""
    lists = []
    for credits in sets:
        unique: dict[str, dict[str, Any]] = {}
        for x in credits:
            unique.setdefault(x["key"], x)
        lists.append(list(unique.values()))
    if not lists or any(not credits for credits in lists):
        return []

    def merge(position: int) -> dict[str, Any] | None:
        group = [credits[position] for credits in lists]
        mbids = {x["key"] for x in group if not x["key"].startswith("name:")}
        if len({x["fold"] for x in group}) != 1 or len(mbids) > 1:
            return None
        pick = next((x for x in group if x["key"] in mbids), group[0])
        return {"key": pick["key"], "label": pick["label"]}

    primary = merge(0)
    if primary is None:
        return []
    if len({len(credits) for credits in lists}) == 1:
        merged = [merge(i) for i in range(len(lists[0]))]
        if None not in merged:
            return merged  # type: ignore[return-value]
    return [primary]


def name_credit_sets(
    c: Connection, dimension: str, artist: str, title: str, canon: bool = False
) -> list[list[dict[str, Any]]]:
    """Like credit_sets for a `name:[folded artist, folded title]` ranking bucket.

    The bucket is the ID-less listens whose folded artist_name and album/track name equal the
    key, i.e. the same grouping the rankings use. Only distinct names are folded."""
    ids, title_col = (
        ("l.recording_mbid IS NULL", "l.track_name")
        if dimension == "tracks"
        else ("l.release_group_mbid IS NULL AND l.release_mbid IS NULL", "l.release_name")
    )
    rows = c.execute(
        text(
            f"""
 WITH idless AS MATERIALIZED (
  SELECT l.id, l.artist_name, {title_col} AS title FROM listens l
  WHERE {ids} AND l.artist_name IS NOT NULL AND {title_col} IS NOT NULL
 ), folded AS MATERIALIZED (
  SELECT name, {FOLD} AS folded
  FROM (SELECT artist_name AS name FROM idless UNION SELECT title FROM idless) d
 ), sel AS MATERIALIZED (
  SELECT s.id, s.artist_name FROM idless s
  JOIN folded fa ON fa.name=s.artist_name AND fa.folded=:artist
  JOIN folded ft ON ft.name=s.title AND ft.folded=:title
 ),
 raw AS (
  SELECT s.id, a.position, a.artist_name AS name, a.artist_mbid::text AS mbid
  FROM sel s JOIN listen_artists a ON a.listen_id=s.id
  UNION ALL SELECT s.id, 0, s.artist_name, NULL FROM sel s
  WHERE NOT EXISTS (SELECT 1 FROM listen_artists a WHERE a.listen_id=s.id)
 ), cfolded AS (
  SELECT name, {FOLD} AS folded FROM (SELECT DISTINCT name FROM raw) d
 ), per AS (
  SELECT r.id, jsonb_agg(jsonb_build_object(
    'key', CASE WHEN coalesce(f.folded,'')='' THEN NULL
                ELSE coalesce(r.mbid,'name:'||f.folded) END,
    'fold', f.folded,
    'label', coalesce(nullif(btrim(r.name,:whitespace),''),'[Missing artist]'))
    ORDER BY r.position, r.name) AS credits
  FROM raw r LEFT JOIN cfolded f ON f.name=r.name GROUP BY r.id
 ) SELECT DISTINCT credits FROM per LIMIT 50
 """
        ),
        {
            "artist": artist,
            "title": title,
            "casefold": CASEFOLD,
            "whitespace": WHITESPACE,
        },
    ).scalars()
    out = []
    for credits in rows:
        if any(x["key"] is None for x in credits):
            return []
        out.append(credits)
    return canonical_sets(c, out) if canon else out


def grouped_credit_sets(
    c: Connection,
    dimension: str,
    key: Grouped,
    members: list[str],
    flags: MapFlags | None = None,
) -> list[list[dict[str, Any]]]:
    """Credit sets of a GROUPED id-less ranking key (12.5.3): the listens whose projected
    ranking key (the very projection the rankings use) equals the key. Canonical credits."""
    values = "track_values" if dimension == "tracks" else "album_values"
    p = params(key.canonical_key, members=members, flags=flags)
    gkey = encode_name_key(key)
    rows = c.execute(
        text(
            scoped(p)
            + f"""
 , sel AS MATERIALIZED (
  SELECT s.id, s.artist_name FROM selected s JOIN {values} v ON v.id=s.id
  WHERE v.key=:gkey AND v.state<>'missing'
 ), raw AS (
  SELECT s.id, a.position, a.artist_name AS name, a.artist_mbid::text AS mbid
  FROM sel s JOIN listen_artists a ON a.listen_id=s.id
  UNION ALL SELECT s.id, 0, s.artist_name, NULL FROM sel s
  WHERE NOT EXISTS (SELECT 1 FROM listen_artists a WHERE a.listen_id=s.id)
 ), cfolded AS (
  SELECT name, {FOLD} AS folded FROM (SELECT DISTINCT name FROM raw) d
 ), per AS (
  SELECT r.id, jsonb_agg(jsonb_build_object(
    'key', CASE WHEN coalesce(f.folded,'')='' THEN NULL
                ELSE coalesce(r.mbid,'name:'||f.folded) END,
    'fold', f.folded,
    'label', coalesce(nullif(btrim(r.name,:whitespace),''),'[Missing artist]'))
    ORDER BY r.position, r.name) AS credits
  FROM raw r LEFT JOIN cfolded f ON f.name=r.name GROUP BY r.id
 ) SELECT DISTINCT credits FROM per LIMIT 50
 """
        ),
        {**p, "gkey": gkey},
    ).scalars()
    out = []
    for credits in rows:
        if any(x["key"] is None for x in credits):
            return []
        out.append(credits)
    return canonical_sets(c, out)


ITEM_TYPE = {"tracks": "song", "albums": "album"}


def bucket_credits(
    c: Connection, dimension: str, key: str, flags: MapFlags
) -> list[dict[str, Any]]:
    """Reliable credits of ONE bucket key (id, Pair or Grouped); [] when unresolvable."""
    mapped = flags.artist
    if is_mbid_key(key):
        return resolve_credits(credit_sets(c, dimension, key, canon=mapped))
    parsed = decode_name_key(key)
    if isinstance(parsed, Grouped):
        if mapped and resolve_root(c, parsed.canonical_key) == parsed.canonical_key:
            members = group_members(c, parsed.canonical_key)
            return resolve_credits(grouped_credit_sets(c, dimension, parsed, members, flags))
        return []
    if isinstance(parsed, Pair):
        return resolve_credits(
            name_credit_sets(c, dimension, parsed.artist, parsed.title, canon=mapped)
        )
    return []
