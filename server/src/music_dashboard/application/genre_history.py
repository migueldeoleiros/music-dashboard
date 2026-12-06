"""Public genre reads: aggregate-only, same snapshot/cursor/error conventions as artist pages."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import Connection, Engine, text

from music_dashboard.application.artist_history import ArtistHistory, cursor_store
from music_dashboard.config import settings
from music_dashboard.domain.statistics.policies import SnapshotExpired
from music_dashboard.infrastructure.persistence import genre_queries as queries
from music_dashboard.infrastructure.persistence.artist_queries import ITEM_TYPE
from music_dashboard.infrastructure.persistence.artwork_resolver import (
    project_songs,
    resolve_artwork,
    resolve_ranked_artwork,
    resolve_song_artwork,
    song_keys,
)
from music_dashboard.infrastructure.persistence.identity_map import canon_lookup, map_flags
from music_dashboard.infrastructure.persistence.item_eligibility import batch as item_actions
from music_dashboard.infrastructure.persistence.timezones import load_timezones
from music_dashboard.presentation.api.schemas.history import (
    ArtistCredit,
    GenreArtistsPage,
    GenreHeatmap,
    GenreRecentPage,
    GenreSummary,
    GenreTracksPage,
    PublicSong,
)
from music_dashboard.presentation.api.schemas.statistics import SnapshotInfo


def _key(value: str) -> str:
    try:
        return str(UUID(value))
    except (ValueError, AttributeError):
        raise HTTPException(400, "Invalid genre key") from None


def _limit(value: int) -> None:
    if not 1 <= value <= 100:
        raise HTTPException(400, "Invalid page limit")


def _resolve_snapshot(c: Connection, pin: int | None) -> int | None:
    """Current published stats generation when the flag is on (honouring a pin: SnapshotExpired
    carries the current id), else None = the live path. Chosen once per request."""
    if not settings.stats_snapshots:
        return None
    cur = c.execute(
        text("SELECT max(id) FROM stats_generation WHERE status='published'")
    ).scalar_one_or_none()
    if cur is None:
        return None
    if pin is not None and pin != cur:
        ok = c.execute(
            text("SELECT 1 FROM stats_generation WHERE id=:i AND status='published'"), {"i": pin}
        ).scalar_one_or_none()
        if ok is None:
            raise SnapshotExpired(int(cur))
        return pin
    return int(cur)


def _keyed_lookups(c: Connection) -> None:
    """The ranking statement is done: artwork/credit/action lookups are tiny keyed reads where
    nested loops (index lookups) beat the hash joins that suit the big ranking statements."""
    c.execute(text("SELECT set_config('enable_nestloop','on',true)"))


class GenreHistory:
    def __init__(self, engine: Engine | None = None) -> None:
        self._base = ArtistHistory(engine)  # shared read-only snapshot, fixture and 503 policy

    @contextmanager
    def _snapshot(self, pin: int | None = None) -> Iterator[Any]:
        try:
            with self._base._snapshot() as (c, generation, reference):
                gid = _resolve_snapshot(c, pin)
                c.info["genre_snap"] = gid
                if gid is not None:  # cursors die when the served generation changes
                    generation = f"{generation}:s{gid}"
                yield c, generation, reference
        except HTTPException as e:
            if e.status_code == 503:
                raise HTTPException(503, "Genre data unavailable") from None
            raise

    @staticmethod
    def _params(
        c: Connection, key: str, tz: str = "UTC", minutes: bool = False
    ) -> tuple[dict[str, Any], str]:
        # The shared CTEs are estimated far too small (no stats on CTEs), which picks nested
        # loops over thousands of rows; hash joins stay fast at any size. This transaction only.
        c.execute(text("SELECT set_config('enable_nestloop','off',true)"))
        label = queries.genre_label(c, key)
        if label is None:
            raise HTTPException(404, "Genre not found")
        snap = c.info.get("genre_snap")
        return queries.params(key, map_flags(c), tz, minutes, snap=snap), label

    def summary(
        self, genre_key: str, minutes: bool = False, snapshot: int | None = None
    ) -> GenreSummary:
        key = _key(genre_key)
        with self._snapshot(snapshot) as (c, _, _reference):
            p, label = self._params(c, key, minutes=minutes)
            info = None
            if p["snap"] is not None:
                built = c.execute(
                    text("SELECT built_at FROM stats_generation WHERE id=:i"), {"i": p["snap"]}
                ).scalar_one()
                info = SnapshotInfo(id=p["snap"], built_at=built)
            return GenreSummary(
                key=key, label=label, total_listens=queries.total(c, p), snapshot=info
            )

    def artists(
        self,
        genre_key: str,
        limit: int = 50,
        cursor: str | None = None,
        minutes: bool = False,
        snapshot: int | None = None,
    ) -> GenreArtistsPage:
        key = _key(genre_key)
        _limit(limit)
        with self._snapshot(snapshot) as (c, generation, reference):
            p, _ = self._params(c, key, minutes=minutes)
            state = ArtistHistory._page_state(
                cursor, ("genre-artists", key, limit, minutes), generation, reference
            )
            rows = queries.artists(c, p, limit, state["after"])
            more = len(rows) > limit
            rows = rows[:limit]
            covers = resolve_artwork(c, "artist", (r["key"] for r in rows), p)
            items = [
                {
                    "key": r["key"],
                    "label": r["label"],
                    "listens": r["listens"],
                    "image_url": covers.get(r["key"]),
                    "tagged_only": r["tier"] == 2,
                }
                for r in rows
            ]
            next_cursor = None
            if more:
                last = rows[-1]
                state["after"] = (
                    last["tier"],
                    last["listens"],
                    last["votes"],
                    last["label"],
                    last["key"],
                )
                next_cursor = cursor_store.issue(state)
            return GenreArtistsPage.model_validate(
                {
                    "genre_key": key,
                    "items": items,
                    "generation": generation,
                    "next_cursor": next_cursor,
                }
            )

    def tracks(
        self,
        genre_key: str,
        limit: int = 50,
        cursor: str | None = None,
        minutes: bool = False,
        snapshot: int | None = None,
    ) -> GenreTracksPage:
        key = _key(genre_key)
        _limit(limit)
        with self._snapshot(snapshot) as (c, generation, reference):
            p, _ = self._params(c, key, minutes=minutes)
            state = ArtistHistory._page_state(
                cursor, ("genre-tracks", key, limit, minutes), generation, reference
            )
            rows = queries.tracks(c, p, limit, state["after"])
            _keyed_lookups(c)
            more = len(rows) > limit
            rows = rows[:limit]
            covers = resolve_ranked_artwork(c, "track", (r["key"] for r in rows), p)
            actions = item_actions(c, ITEM_TYPE["tracks"], (r["key"] for r in rows))  # type: ignore[arg-type]
            for row in rows:
                row["image_url"] = covers.get(row["key"])
                row["action"] = actions[row["key"]]
            next_cursor = None
            if more:
                state["after"] = (rows[-1]["listens"], rows[-1]["key"])
                next_cursor = cursor_store.issue(state)
            return GenreTracksPage.model_validate(
                {
                    "genre_key": key,
                    "items": rows,
                    "generation": generation,
                    "next_cursor": next_cursor,
                }
            )

    def heatmap(
        self,
        genre_key: str,
        year: int | None = None,
        tz: str = "UTC",
        minutes: bool = False,
        snapshot: int | None = None,
    ) -> GenreHeatmap:
        key = _key(genre_key)
        zones = load_timezones()
        if tz not in zones:
            raise HTTPException(400, "Unsupported IANA timezone")
        tz = zones[tz]
        with self._snapshot(snapshot) as (c, _, reference):
            if year is None:
                year = reference.astimezone(ZoneInfo(tz)).year
            if not 1 <= year <= 9999:
                raise HTTPException(400, "Invalid year")
            p, _ = self._params(c, key, tz, minutes)
            return GenreHeatmap.model_validate(
                {
                    "genre_key": key,
                    "year": year,
                    "years": queries.heatmap_years(c, p),
                    "timezone": tz,
                    "cells": queries.heatmap_cells(c, p, year),
                }
            )

    def recent(
        self,
        genre_key: str,
        limit: int = 50,
        cursor: str | None = None,
        snapshot: int | None = None,
    ) -> GenreRecentPage:
        if settings.fixture_mode or not getattr(settings, "public_event_feeds_enabled", False):
            raise HTTPException(503, "Public event feeds unavailable")
        key = _key(genre_key)
        _limit(limit)
        with self._snapshot(snapshot) as (c, generation, reference):
            p, _ = self._params(c, key)
            state = ArtistHistory._page_state(
                cursor, ("genre-recent", key, limit), generation, reference
            )
            rows = queries.recent(c, p, limit, state["after"])
            _keyed_lookups(c)
            more = len(rows) > limit
            rows = rows[:limit]
            next_cursor = None
            if more:
                state["after"] = (rows[-1]["listened_at"].isoformat(), rows[-1]["id"])
                next_cursor = cursor_store.issue(state)
            flags = p["flags"]
            primaries = {r["artists"][0]["key"] for r in rows if r["artists"]}
            grouped = set(canon_lookup(c, primaries)) if flags.artist else set()
            specs = [
                song_keys(
                    recording_mbid=r["recording_mbid"],
                    release_group_mbid=r["release_group_mbid"],
                    release_mbid=r["release_mbid"],
                    artist_name=r["raw_artist"],
                    track_name=r["raw_track"],
                    release_name=r["raw_album"],
                    primary_artist_key=(r["artists"][0]["key"] if r["artists"] else None),
                    whitespace=p["whitespace"],
                    grouped_artist=bool(r["artists"] and r["artists"][0]["key"] in grouped),
                )
                for r in rows
            ]
            views = project_songs(c, flags, specs)
            covers = resolve_song_artwork(c, [v.keys for v in views], p)
            actions = item_actions(c, "song", (v.key for v in views))
            return GenreRecentPage(
                items=[
                    PublicSong(
                        title=v.title or r["title"],
                        album=r["album"],
                        artists=[
                            ArtistCredit.model_validate(a) for a in (v.credits or r["artists"])
                        ],
                        image_url=url,
                        action=actions[v.key],
                    )
                    for r, v, url in zip(rows, views, covers, strict=True)
                ],
                genre_key=key,
                generation=generation,
                next_cursor=next_cursor,
            )
