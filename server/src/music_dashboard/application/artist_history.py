"""Public artist reads, strict DTO projection, and bounded opaque pagination."""

from __future__ import annotations

import secrets
import unicodedata
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from threading import Lock
from time import monotonic
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import SQLAlchemyError

from music_dashboard.config import settings
from music_dashboard.domain.identity_keys import Grouped, Pair, decode_name_key
from music_dashboard.infrastructure.persistence import artist_queries as queries
from music_dashboard.infrastructure.persistence.artwork_resolver import (
    resolve_artwork,
    resolve_ranked_artwork,
    resolve_song_artwork,
    song_keys,
)
from music_dashboard.infrastructure.persistence.database import create_db_engine
from music_dashboard.infrastructure.persistence.identity_map import (
    canon_lookup,
    group_members,
    has_effective_map,
    resolve_root,
)
from music_dashboard.infrastructure.persistence.timezones import load_timezones
from music_dashboard.presentation.api.schemas.history import (
    ArtistHeatmap,
    ArtistRankingPage,
    ArtistRecentPage,
    ArtistSummary,
    PublicSong,
)


class ArtistCursorStore:
    """Process-local, bounded, random tokens; restart/expiry means reload (409)."""

    def __init__(self) -> None:
        self.entries: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self.lock = Lock()

    def issue(self, state: dict[str, Any]) -> str:
        token = secrets.token_urlsafe(32)
        with self.lock:
            self.entries[token] = (monotonic() + 900, state)
            while len(self.entries) > 4096:
                self.entries.popitem(last=False)
        return token

    def read(self, token: str) -> dict[str, Any]:
        if len(token) > 128:
            raise HTTPException(409, "Pagination expired; reload")
        with self.lock:
            entry = self.entries.get(token)
            if entry is None or entry[0] <= monotonic():
                self.entries.pop(token, None)
                raise HTTPException(409, "Pagination expired; reload")
            return entry[1].copy()


cursor_store = ArtistCursorStore()


def _key(value: str) -> str:
    if value.startswith("name:"):
        name = value[5:]
        if (
            not name
            or len(name) > 1000
            or unicodedata.normalize("NFKC", name).strip().casefold() != name
        ):
            raise HTTPException(400, "Invalid artist key")
        return value
    try:
        return str(UUID(value))
    except (ValueError, AttributeError):
        raise HTTPException(400, "Invalid artist key") from None


def _limit(value: int) -> None:
    if not 1 <= value <= 100:
        raise HTTPException(400, "Invalid page limit")


MAX_CREDIT_KEYS = 100


def _name_pair(key: str) -> tuple[str, str] | None:
    """Parse `name:[folded artist, folded title]`; None for artist keys or malformed JSON."""
    parsed = decode_name_key(key)
    return (parsed.artist, parsed.title) if isinstance(parsed, Pair) else None


class ArtistHistory:
    def __init__(self, engine: Engine | None = None) -> None:
        # Fixture mode has no artist-history fixture; fail safely, not against default DB.
        self.engine = engine

    @contextmanager
    def _snapshot(self) -> Iterator[tuple[Connection, str, datetime]]:
        if self.engine is None and settings.fixture_mode:
            raise HTTPException(503, "Artist data unavailable")
        try:
            if self.engine is None:
                self.engine = create_db_engine(settings.database_url)
            with self.engine.connect().execution_options(isolation_level="REPEATABLE READ") as c:
                c.execute(text("SET TRANSACTION READ ONLY"))
                c.execute(text("SELECT set_config('statement_timeout','5000',true)"))
                # JIT adds ~1s compile to these large plans; row counts are small.
                c.execute(text("SELECT set_config('jit','off',true)"))
                row = c.execute(
                    text("""SELECT ingestion_generation, enrichment_generation,
                    identity_generation, now() AS reference FROM data_generation WHERE id=1""")
                ).one()
                yield (
                    c,
                    f"{row.ingestion_generation}:{row.enrichment_generation}"
                    f":{row.identity_generation}",
                    row.reference,
                )
        except SQLAlchemyError:
            raise HTTPException(503, "Artist data unavailable") from None

    @staticmethod
    def _params(
        c: Connection, key: str, tz: str = "UTC", minutes: bool = False
    ) -> tuple[dict[str, Any], str, str | None]:
        """(query params, canonical root, resolved_from). With an empty effective map the legacy
        scalar selection is used and the root is the requested key (S10/S11)."""
        if not has_effective_map(c):
            return queries.params(key, tz, minutes), key, None
        root = resolve_root(c, key)
        p = queries.params(root, tz, minutes, members=group_members(c, root))
        return p, root, (key if key != root else None)

    @staticmethod
    def _identity(c: Connection, p: dict[str, Any]) -> dict[str, Any]:
        found = queries.identity(c, p)
        if found is None:
            raise HTTPException(404, "Artist not found")
        return found

    @staticmethod
    def _page_state(
        cursor: str | None,
        query: tuple[Any, ...],
        generation: str,
        reference: datetime,
    ) -> dict[str, Any]:
        if cursor is None:
            return {"query": query, "generation": generation, "reference": reference, "after": None}
        state = cursor_store.read(cursor)
        if state["query"] != query or state["generation"] != generation:
            raise HTTPException(409, "Pagination changed; reload")
        return state

    def summary(self, artist_key: str, minutes: bool = False) -> ArtistSummary:
        key = _key(artist_key)
        with self._snapshot() as (c, _, _reference):
            p, root, resolved_from = self._params(c, key, minutes=minutes)
            found = self._identity(c, p)
            meta = p["mbid"]
            if p["members"] is not None:  # group metadata MBID (2.6); never guessed
                grouped = canon_lookup(c, [root]).get(root)
                meta = grouped.meta_mbid if grouped else meta
            p = {**p, "meta": meta}
            genres = (
                []
                if meta is None
                else list(
                    c.execute(
                        text("""
                SELECT g.name FROM entity_genres e JOIN genres g USING(genre_mbid)
                WHERE e.entity_type='artist' AND e.entity_mbid=CAST(:meta AS uuid)
                ORDER BY e.votes DESC,g.name,g.genre_mbid LIMIT 50
            """),
                        p,
                    ).scalars()
                )
            )
            return ArtistSummary(
                key=root,
                resolved_from=resolved_from,
                label=found["label"],
                total_listens=found["total"],
                genres=genres,
                image_url=resolve_artwork(c, "artist", [root], p).get(root),
            )

    def rankings(
        self,
        artist_key: str,
        dimension: str,
        limit: int = 50,
        cursor: str | None = None,
        minutes: bool = False,
    ) -> ArtistRankingPage:
        key = _key(artist_key)
        _limit(limit)
        if dimension not in ("albums", "tracks"):
            raise HTTPException(400, "Invalid ranking dimension")
        with self._snapshot() as (c, generation, reference):
            p, root, resolved_from = self._params(c, key, minutes=minutes)
            state = self._page_state(
                cursor, ("artist-ranking", root, dimension, limit, minutes), generation, reference
            )
            self._identity(c, p)
            rows = queries.rankings(c, p, dimension, limit, state["after"])
            more = len(rows) > limit
            rows = rows[:limit]
            covers = resolve_ranked_artwork(
                c,
                "album" if dimension == "albums" else "track",
                (r["key"] for r in rows),
                p,
                artist_key=root,
            )
            for row in rows:
                row["image_url"] = covers.get(row["key"])
            next_cursor = None
            if more:
                state["after"] = (rows[-1]["listens"], rows[-1]["key"])
                next_cursor = cursor_store.issue(state)
            return ArtistRankingPage.model_validate(
                {
                    "dimension": dimension,
                    "artist_key": root,
                    "resolved_from": resolved_from,
                    "items": rows,
                    "generation": generation,
                    "next_cursor": next_cursor,
                }
            )

    def heatmap(
        self, artist_key: str, year: int | None = None, tz: str = "UTC", minutes: bool = False
    ) -> ArtistHeatmap:
        key = _key(artist_key)
        zones = load_timezones()
        if tz not in zones:
            raise HTTPException(400, "Unsupported IANA timezone")
        tz = zones[tz]
        with self._snapshot() as (c, _, reference):
            if year is None:
                year = reference.astimezone(ZoneInfo(tz)).year
            if not 1 <= year <= 9999:
                raise HTTPException(400, "Invalid year")
            p, root, resolved_from = self._params(c, key, tz, minutes)
            self._identity(c, p)
            years = list(
                c.execute(
                    text(
                        queries.match(p)
                        + """
                SELECT DISTINCT extract(year FROM day)::int AS year FROM selected ORDER BY year
            """
                    ),
                    p,
                ).scalars()
            )
            rows = c.execute(
                text(
                    queries.match(p)
                    + """
                SELECT day,round(sum(w))::bigint AS listens FROM selected
                WHERE extract(year FROM day)=:year GROUP BY day ORDER BY day
            """
                ),
                {**p, "year": year},
            ).mappings()
            return ArtistHeatmap.model_validate(
                {
                    "artist_key": root,
                    "resolved_from": resolved_from,
                    "year": year,
                    "years": years,
                    "timezone": tz,
                    "cells": [dict(row) for row in rows],
                }
            )

    def recent(
        self,
        artist_key: str,
        limit: int = 50,
        cursor: str | None = None,
    ) -> ArtistRecentPage:
        if settings.fixture_mode or not getattr(settings, "public_event_feeds_enabled", False):
            raise HTTPException(503, "Public event feeds unavailable")
        key = _key(artist_key)
        _limit(limit)
        with self._snapshot() as (c, generation, reference):
            p, root, resolved_from = self._params(c, key)
            state = self._page_state(cursor, ("artist-recent", root, limit), generation, reference)
            self._identity(c, p)
            rows = queries.recent(c, p, limit, state["after"])
            more = len(rows) > limit
            rows = rows[:limit]
            next_cursor = None
            if more:
                state["after"] = (rows[-1]["listened_at"].isoformat(), rows[-1]["id"])
                next_cursor = cursor_store.issue(state)
            primaries = {r["artists"][0]["key"] for r in rows if r["artists"]}
            grouped = set(canon_lookup(c, primaries)) if p["members"] is not None else set()
            # Explicit allowlist: private ordering values never cross the DTO boundary.
            covers = resolve_song_artwork(
                c,
                [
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
                ],
                p,
            )
            return ArtistRecentPage(
                items=[
                    PublicSong(
                        title=r["title"], album=r["album"], artists=r["artists"], image_url=url
                    )
                    for r, url in zip(rows, covers, strict=True)
                ],
                artist_key=root,
                resolved_from=resolved_from,
                generation=generation,
                next_cursor=next_cursor,
            )

    def credits(self, dimension: str, key: str) -> dict[str, Any]:
        """Reliable credits for a ranked album/track key; empty unless all listens agree.

        MBID keys and name:[artist, title] keys resolve (the latter via the ranking's bucket)."""
        return {"artists": self.credits_batch(dimension, [key])["credits"][key]}

    def credits_batch(self, dimension: str, keys: list[str]) -> dict[str, Any]:
        """Credits for many keys in one snapshot. `credits` maps every requested key to its list."""
        if dimension not in ("albums", "tracks"):
            raise HTTPException(400, "Invalid dimension")
        if len(keys) > MAX_CREDIT_KEYS:
            raise HTTPException(400, "Too many keys")
        out: dict[str, list[dict[str, Any]]] = {}
        mbids: dict[str, str] = {}
        names: dict[str, Pair | Grouped] = {}
        for key in dict.fromkeys(keys):
            try:
                mbids[key] = str(UUID(key))
            except (ValueError, AttributeError):
                if key.startswith("name:") and len(key) <= 2000:
                    out[key] = []
                    parsed = decode_name_key(key)
                    if parsed is not None:
                        names[key] = parsed
                else:
                    raise HTTPException(400, "Invalid key") from None
        if mbids or names:
            with self._snapshot() as (c, _, _reference):
                mapped = has_effective_map(c)  # S16: canonical credits BEFORE resolve_credits
                for key, mbid in mbids.items():
                    sets = queries.credit_sets(c, dimension, mbid, canon=mapped)
                    out[key] = queries.resolve_credits(sets)
                for key, parsed in names.items():
                    if isinstance(parsed, Grouped):
                        members = group_members(c, parsed.canonical_key)
                        if mapped and resolve_root(c, parsed.canonical_key) == parsed.canonical_key:
                            sets = queries.grouped_credit_sets(c, dimension, parsed, members)
                        else:
                            sets = []
                    else:
                        sets = queries.name_credit_sets(
                            c, dimension, parsed.artist, parsed.title, canon=mapped
                        )
                    out[key] = queries.resolve_credits(sets)
        return {"credits": {key: out[key] for key in dict.fromkeys(keys)}}
