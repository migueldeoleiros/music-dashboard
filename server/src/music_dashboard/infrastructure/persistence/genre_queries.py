"""Genre-scoped SQL. Membership is the dashboard's genre ranking rule, never re-derived.

The membership statements are the very text of statistics_queries (`genre_ranking_values`: first
nonempty tag level across ALL genres, then distinct (listen, genre), then filter). They run over
all history under renamed CTEs (`g_*`), and `selected` is then restricted to the counted listens
so the shared artist/track statements (canonical keys, item stage, label recovery) can follow
unchanged, exactly like artist_queries scopes them to one artist."""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import Connection, text

from music_dashboard.infrastructure.persistence import (
    artist_queries,
)
from music_dashboard.infrastructure.persistence import (
    statistics_snapshot_queries as snapshot_queries,
)
from music_dashboard.infrastructure.persistence.identity_map import MapFlags
from music_dashboard.infrastructure.persistence.statistics_queries import (
    _CRED_L,
    _CRED_M,
    _P1,
    _P2,
    CASEFOLD,
    TRACK_RANKING,
    WHITESPACE,
    common_text,
)

# All-time window through the shared bounds CTE (the dashboard sends 0001-01-01 for all time).
FROM_DATE = "0001-01-01"
TO_DATE = "9998-01-01"

_CTES = (
    "bounds|selected|names|normalized|credits|unique_credits|artist_values|candidates|"
    "genre_votes|winning_votes|genre_values|genre_ranking_values"
)
_RENAME = re.compile(rf"\b({_CTES})\b")


# All-time: the shared date window selects every listen, so it is replaced (not just widened) by
# the prefilter below. A real window predicate makes the planner estimate ~40 rows for the CTE and
# pick nested loops over 100k+ credits.
_WINDOW = """l.listened_at >= b.lo AND l.listened_at < b.hi
 AND (l.listened_at AT TIME ZONE :tz)::date
     BETWEEN CAST(:from_date AS date) AND CAST(:to_date AS date)"""

# Necessary condition only: a listen can count for :genre solely if SOME candidate entity of it
# carries a :genre tag. Winners are still chosen across ALL genres of every kept listen, so this
# never changes membership; it only avoids ranking the listens that cannot match.
_TAGGED = """
 AND (l.recording_mbid IN (SELECT entity_mbid FROM entity_genres
        WHERE entity_type='recording' AND genre_mbid=CAST(:genre AS uuid))
  OR l.release_group_mbid IN (SELECT entity_mbid FROM entity_genres
        WHERE entity_type='release_group' AND genre_mbid=CAST(:genre AS uuid))
  OR EXISTS (SELECT 1 FROM listen_artists a WHERE a.listen_id=l.id AND a.artist_mbid IN (
        SELECT entity_mbid FROM entity_genres
        WHERE entity_type='artist' AND genre_mbid=CAST(:genre AS uuid)
        {members}))
  {names})"""
# Grouped credits take the group's metadata MBID. MBID members of a group whose metadata MBID is
# tagged are kept via their own MBID; name-only members cannot be matched without folding, so
# when such a group exists the artist level is not prefiltered (credit-less listens included).
_MEMBERS = """UNION SELECT CASE WHEN m.member_key ~ '^[0-9a-f-]{36}$'
          THEN CAST(m.member_key AS uuid) END
        FROM entity_effective_map m JOIN entity_genres e ON e.entity_type='artist'
         AND e.entity_mbid=m.meta_mbid AND e.genre_mbid=CAST(:genre AS uuid)
        WHERE m.entity_type='artist'"""
_NAMES = """OR EXISTS (SELECT 1 FROM entity_effective_map m JOIN entity_genres e
        ON e.entity_type='artist' AND e.entity_mbid=m.meta_mbid
         AND e.genre_mbid=CAST(:genre AS uuid)
        WHERE m.entity_type='artist' AND m.member_key LIKE 'name:%')"""


def _membership(flags: MapFlags) -> str:
    text_ = (_P1 + (_CRED_M if flags.artist else _CRED_L) + _P2).split("), country_credits AS (")[0]
    assert text_.count(_WINDOW) == 1  # the prefilter hooks into the shared window predicate
    tagged = _TAGGED.format(
        members=_MEMBERS if flags.artist else "", names=_NAMES if flags.artist else ""
    )
    return _RENAME.sub(r"g_\1", text_.replace(_WINDOW, "TRUE" + tagged))


# Snapshot path: counted plays come straight from the generation's facts (`stats_genre_rank`
# holds the distinct (listen, genre) pairs of the dashboard rule), so no membership CTEs run.
_SNAP_HEAD = """
WITH selected AS MATERIALIZED (
 SELECT l.*, (l.listened_at AT TIME ZONE :tz)::date AS day,
  CASE WHEN CAST(:minutes AS boolean) THEN l.w_min ELSE 1.0 END AS w
 FROM stats_genre_rank g JOIN stats_listen l ON l.generation_id=@G@ AND l.id=g.id
 WHERE g.generation_id=@G@ AND g.key=CAST(:genre AS text)
"""


def _snap_head(gen: int) -> str:
    return _SNAP_HEAD.replace("@G@", str(int(gen))) + ")"


def head(flags: MapFlags, snap: int | None = None) -> str:
    """Membership CTEs + `selected` (counted plays of :genre, with day and metric weight w)."""
    if snap is not None:
        return _snap_head(snap)
    return (
        _membership(flags)
        + """
), genre_hits AS MATERIALIZED (
 SELECT DISTINCT id FROM g_genre_ranking_values WHERE key=CAST(:genre AS text)
), selected AS MATERIALIZED (
 SELECT a.* FROM g_selected a JOIN genre_hits h ON h.id=a.id
)"""
    )


def scoped(flags: MapFlags, snap: int | None = None) -> str:
    """`head` + the shared identity statements (item stage when song/album rules exist)."""
    if snap is not None:
        rest = snapshot_queries.PREFIX.split("), artist_values AS (", 1)[1]
        return (
            _SNAP_HEAD.replace("@G@", str(int(snap)))
            + "), artist_values AS ("
            + rest.replace("@G@", str(int(snap)))
        )
    full = common_text(flags)
    return head(flags) + ", names AS (" + full.split("), names AS (", 1)[1]


def params(
    genre: str, flags: MapFlags, tz: str = "UTC", minutes: bool = False, snap: int | None = None
) -> dict[str, Any]:
    return {
        "genre": genre,
        "flags": flags,
        "snap": snap,
        "members": None,
        "from_date": FROM_DATE,
        "to_date": TO_DATE,
        "casefold": CASEFOLD,
        "whitespace": WHITESPACE,
        "tz": tz,
        "country_codes": [],
        "minutes": minutes,
    }


def genre_label(c: Connection, genre: str) -> str | None:
    return c.execute(
        text("SELECT name FROM genres WHERE genre_mbid=CAST(:g AS uuid)"), {"g": genre}
    ).scalar_one_or_none()


def total(c: Connection, p: dict[str, Any]) -> int:
    return int(
        c.execute(
            text(
                head(p["flags"], p.get("snap"))
                + " SELECT coalesce(round(sum(w)),0)::bigint FROM selected"
            ),
            p,
        ).scalar_one()
    )


def tracks(
    c: Connection, p: dict[str, Any], limit: int, after: tuple[int, str] | None
) -> list[dict[str, Any]]:
    rows = c.execute(
        text(
            scoped(p["flags"], p.get("snap"))
            + (
                snapshot_queries.TRACK_RANKING.replace("@G@", str(int(p["snap"])))
                if p.get("snap") is not None
                else TRACK_RANKING
            )
            + """
 , totals AS (
   SELECT key, min(label) AS label, round(sum(weight))::bigint AS listens
   FROM track_ranking_values GROUP BY key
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
    return [dict(r) for r in rows]


# Tier 1: artists credited on counted plays (each credited artist gets the full play, deduplicated
# per canonical key). Tier 2: artists directly tagged with the genre and not in tier 1. A grouped
# artist is tagged only through its group metadata MBID (what the artist page shows).
_ARTISTS_TAIL = """
, hits AS (
 SELECT u.id, u.key, min(u.label) AS label, s.w
 FROM unique_credits u JOIN selected s ON s.id=u.id WHERE u.state<>'missing'
 GROUP BY u.id, u.key, s.w
), t1 AS (
 SELECT key, min(label) AS label, round(sum(w))::bigint AS listens FROM hits GROUP BY key
), tagged AS (
 SELECT coalesce(m.canonical_key, e.entity_mbid::text) AS key,
        coalesce(m.canonical_label, (SELECT min(coalesce(nullif(btrim(a.artist_name, :whitespace),
          ''), '[Missing artist]')) FROM listen_artists a WHERE a.artist_mbid=e.entity_mbid))
        AS label, max(e.votes)::bigint AS votes
 FROM entity_genres e
 LEFT JOIN entity_effective_map m ON CAST(:mapped AS boolean) AND m.entity_type='artist'
  AND m.member_key=e.entity_mbid::text
 WHERE e.entity_type='artist' AND e.genre_mbid=CAST(:genre AS uuid)
 AND (m.canonical_key IS NULL OR e.entity_mbid=m.meta_mbid)
 GROUP BY 1, 2
), t2 AS (
 SELECT key, label, votes FROM tagged t
 WHERE label IS NOT NULL AND NOT EXISTS (SELECT 1 FROM t1 WHERE t1.key=t.key)
), merged AS (
 SELECT 1 AS tier, key, label, listens, 0::bigint AS votes FROM t1
 UNION ALL SELECT 2, key, label, 0, votes FROM t2
)
SELECT tier, key, label, listens, votes FROM merged
WHERE CAST(:a_tier AS int) IS NULL OR tier>CAST(:a_tier AS int) OR (tier=CAST(:a_tier AS int) AND (
  (tier=1 AND (listens<CAST(:a_listens AS bigint)
      OR (listens=CAST(:a_listens AS bigint) AND key>:a_key)))
  OR (tier=2 AND (votes<CAST(:a_votes AS bigint)
      OR (votes=CAST(:a_votes AS bigint)
      AND (label COLLATE "C">CAST(:a_label AS text)
      OR (label COLLATE "C"=CAST(:a_label AS text)
      AND key>:a_key)))))))
-- tier 1 ties break by key only; tier 2 by label then key
ORDER BY tier, listens DESC, votes DESC, CASE WHEN tier=2 THEN label END COLLATE "C", key
"""


def artists(
    c: Connection,
    p: dict[str, Any],
    limit: int,
    after: tuple[int, int, int, str, str] | None,
) -> list[dict[str, Any]]:
    """`after` = (tier, listens, votes, label, key) of the last row served."""
    a = after or (None, 0, 0, "", "")
    rows = c.execute(
        text(scoped(p["flags"], p.get("snap")) + _ARTISTS_TAIL + " LIMIT :limit"),
        {
            **p,
            "mapped": bool(p["flags"].artist),
            "a_tier": a[0],
            "a_listens": a[1],
            "a_votes": a[2],
            "a_label": a[3],
            "a_key": a[4],
            "limit": limit + 1,
        },
    ).mappings()
    return [dict(r) for r in rows]


def heatmap_years(c: Connection, p: dict[str, Any]) -> list[int]:
    return list(
        c.execute(
            text(
                head(p["flags"], p.get("snap"))
                + " SELECT DISTINCT extract(year FROM day)::int AS y "
                "FROM selected ORDER BY y"
            ),
            p,
        ).scalars()
    )


def heatmap_cells(c: Connection, p: dict[str, Any], year: int) -> list[dict[str, Any]]:
    rows = c.execute(
        text(
            head(p["flags"], p.get("snap"))
            + " SELECT day, round(sum(w))::bigint AS listens FROM selected "
            "WHERE extract(year FROM day)=:year GROUP BY day ORDER BY day"
        ),
        {**p, "year": year},
    ).mappings()
    return [dict(r) for r in rows]


def recent(
    c: Connection, p: dict[str, Any], limit: int, after: tuple[str, int] | None
) -> list[dict[str, Any]]:
    """Newest counted plays (one row per play), via the artist feed's page/credit projection."""
    return artist_queries.recent(
        c, p, limit, after, prefix=head(p["flags"], p.get("snap")), canon=bool(p["flags"].artist)
    )
