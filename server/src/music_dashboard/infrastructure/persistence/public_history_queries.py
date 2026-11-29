"""Bounded chronological queries; private sort keys never leave the application boundary."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from unicodedata import normalize

from fastapi import HTTPException
from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError

from music_dashboard.domain.identity_keys import artist_key_for_name
from music_dashboard.infrastructure.persistence.artwork_resolver import (
    project_songs,
    resolve_song_artwork,
    song_keys,
)
from music_dashboard.infrastructure.persistence.identity_map import canon_lookup, map_flags
from music_dashboard.infrastructure.persistence.item_eligibility import batch as item_actions
from music_dashboard.infrastructure.persistence.statistics_queries import CASEFOLD, WHITESPACE
from music_dashboard.presentation.api.schemas.history import ArtistCredit, HistoryItem

GENERATION_SQL = """
SELECT ingestion_generation, enrichment_generation, identity_generation,
 CURRENT_TIMESTAMP AS reference
FROM data_generation WHERE id = 1
"""

# LIMIT is applied to listens BEFORE loading credits. Repeated plays remain separate rows.
PAGE_SQL = """
WITH page AS MATERIALIZED (
 SELECT id, listened_at, track_name, artist_name, release_name,
        recording_mbid, release_group_mbid, release_mbid
 FROM listens
 WHERE listened_at <= CAST(:reference AS timestamptz)
 {boundary}
 ORDER BY listened_at DESC, id DESC LIMIT :fetch_limit
), calendar AS (
 SELECT *, (listened_at AT TIME ZONE :tz)::date AS day,
        (CAST(:reference AS timestamptz) AT TIME ZONE :tz)::date AS today,
        date_trunc('week', CAST(:reference AS timestamptz) AT TIME ZONE :tz)::date AS monday
 FROM page
)
SELECT id, listened_at, track_name, artist_name, release_name,
 recording_mbid, release_group_mbid, release_mbid,
 CASE WHEN day = today THEN 'Today'
      WHEN day = today - 1 THEN 'Yesterday'
      WHEN day >= monday THEN 'This Week'
      WHEN day >= monday - 7 THEN 'Last Week'
      ELSE to_char(day, 'FMMonth YYYY') END AS heading
FROM calendar ORDER BY listened_at DESC, id DESC
"""
BOUNDARY_SQL = "AND (listened_at, id) < (CAST(:last_at AS timestamptz), :last_id)"
CREDITS_SQL = """
SELECT listen_id, artist_name, artist_mbid FROM listen_artists
WHERE listen_id = ANY(:ids) ORDER BY listen_id, position LIMIT 10001
"""


@dataclass(frozen=True)
class HistoryBatch:
    items: list[HistoryItem]
    generation: str
    reference: datetime
    boundary: tuple[datetime, int] | None


def credit(name: str, mbid: Any) -> ArtistCredit:
    label = name.strip()
    key = str(mbid) if mbid else "name:" + normalize("NFKC", name).strip().casefold()
    return ArtistCredit(key=key if label else None, label=label or "[Missing artist]")


class SQLPublicHistory:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def fetch(
        self,
        tz: str,
        limit: int,
        reference: datetime | None = None,
        generation: str | None = None,
        boundary: tuple[datetime, int] | None = None,
    ) -> HistoryBatch:
        try:
            with self._engine.connect() as conn, conn.begin():
                # Generation, page and credits must describe the same listening snapshot.
                conn.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                meta = conn.execute(text(GENERATION_SQL)).mappings().one()
                current_generation = (
                    f"{meta['ingestion_generation']}:{meta['enrichment_generation']}"
                    f":{meta['identity_generation']}"
                )
                if generation is not None and generation != current_generation:
                    raise HTTPException(409, "Listening data changed; reload feed")
                reference = reference or meta["reference"]
                params: dict[str, Any] = {
                    "reference": reference,
                    "tz": tz,
                    "fetch_limit": limit + 1,
                }
                if boundary is not None:
                    params.update(last_at=boundary[0], last_id=boundary[1])
                query = PAGE_SQL.format(boundary=BOUNDARY_SQL if boundary is not None else "")
                rows = conn.execute(text(query), params).mappings().all()
                visible = rows[:limit]
                credits: dict[int, list[ArtistCredit]] = {}
                grouped_keys: set[str] = set()
                if visible:
                    artists = (
                        conn.execute(text(CREDITS_SQL), {"ids": [row["id"] for row in visible]})
                        .mappings()
                        .all()
                    )
                    if len(artists) > 10000:
                        raise HTTPException(503, "History temporarily unavailable")
                    raw = [
                        (a["listen_id"], credit(a["artist_name"], a["artist_mbid"]))
                        for a in artists
                    ]
                    # 11.4: credit-less listens get a `name:` fallback credit from the raw
                    # artist string, so it resolves through the map (intentional exception to
                    # empty-map parity: the key is then only used for artwork/projection).
                    with_credits = {a["listen_id"] for a in artists}
                    for row in visible:
                        if row["id"] not in with_credits:
                            key = artist_key_for_name(row["artist_name"])
                            if key:
                                raw.append(
                                    (
                                        row["id"],
                                        ArtistCredit(key=key, label=row["artist_name"].strip()),
                                    )
                                )
                    # S15: grouped credits take the canonical key/label; credits of one listen
                    # that collapse to the same canonical key keep the first.
                    canon = canon_lookup(conn, {i.key for _, i in raw if i.key})
                    for listen_id, item in raw:
                        bucket = credits.setdefault(listen_id, [])
                        hit = canon.get(item.key or "")
                        if hit is not None:
                            grouped_keys.add(hit.key)
                            item = ArtistCredit(key=hit.key, label=hit.label)
                        if item not in bucket:
                            bucket.append(item)
                specs = [
                    song_keys(
                        recording_mbid=row["recording_mbid"],
                        release_group_mbid=row["release_group_mbid"],
                        release_mbid=row["release_mbid"],
                        artist_name=row["artist_name"],
                        track_name=row["track_name"],
                        release_name=row["release_name"],
                        primary_artist_key=(
                            credits[row["id"]][0].key if credits.get(row["id"]) else None
                        ),
                        whitespace=WHITESPACE,
                        grouped_artist=bool(
                            credits.get(row["id"]) and credits[row["id"]][0].key in grouped_keys
                        ),
                    )
                    for row in visible
                ]
                # Item stage (16.6): final song key; merged groups show the holder's title,
                # credits and image. `album` stays the raw per-listen text.
                flags = map_flags(conn)
                views = project_songs(conn, flags, specs)
                covers = resolve_song_artwork(
                    conn,
                    [v.keys for v in views],
                    {"casefold": CASEFOLD, "whitespace": WHITESPACE},
                )
                actions = item_actions(conn, "song", (v.key for v in views))
                items = [
                    HistoryItem(
                        image_url=url,
                        title=v.title or (row["track_name"] or "").strip() or "[Missing title]",
                        album=(row["release_name"] or "").strip() or None,
                        artists=[ArtistCredit.model_validate(a) for a in v.credits]
                        if v.credits
                        else credits.get(row["id"])
                        or [
                            ArtistCredit(
                                key=None,
                                label=(row["artist_name"] or "").strip() or "[Missing artist]",
                            )
                        ],
                        group=row["heading"],
                        action=actions[v.key],
                    )
                    for row, v, url in zip(visible, views, covers, strict=True)
                ]
                next_boundary = (
                    (visible[-1]["listened_at"], visible[-1]["id"]) if len(rows) > limit else None
                )
                return HistoryBatch(items, current_generation, reference, next_boundary)
        except SQLAlchemyError:
            raise HTTPException(503, "History temporarily unavailable") from None
