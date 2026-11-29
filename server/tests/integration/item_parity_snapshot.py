"""Reader output snapshot for the item-reader parity test; runs under whichever `music_dashboard`
is on PYTHONPATH (baseline checkout or this tree) against the same database."""

from __future__ import annotations

import json
import re
import sys
from datetime import UTC, date, datetime

from sqlalchemy import create_engine


def snapshot(
    api_url: str, artists: list[str], track_keys: list[str], album_keys: list[str]
) -> dict:
    from music_dashboard.application import artist_history as mod
    from music_dashboard.domain.statistics.models import StatisticsFilter
    from music_dashboard.infrastructure.persistence.public_history_queries import (
        SQLPublicHistory,
    )
    from music_dashboard.infrastructure.persistence.statistics_queries import SQLStatisticsQueries

    mod.settings.fixture_mode = False
    mod.settings.public_event_feeds_enabled = True
    engine = create_engine(api_url)
    h = mod.ArtistHistory(engine)
    out: dict = {}
    for key in artists:
        out[f"summary:{key}"] = h.summary(key).model_dump()
        for dim in ("albums", "tracks"):
            for minutes in (False, True):
                out[f"rank:{key}:{dim}:{minutes}"] = h.rankings(
                    key, dim, limit=100, minutes=minutes
                ).model_dump()
        out[f"recent:{key}"] = h.recent(key, limit=100).model_dump()
    out["credits_a"] = h.credits_batch("albums", album_keys)
    out["credits_t"] = h.credits_batch("tracks", track_keys)
    stats = SQLStatisticsQueries(engine)
    for family in (
        "summary",
        "rankings/artists",
        "rankings/albums",
        "rankings/tracks",
        "rankings/genres",
        "pies/artists",
        "heatmap",
    ):
        for metric in ("listens", "minutes"):
            f = StatisticsFilter(date(2026, 1, 1), date(2026, 1, 31), "UTC", 50, None, metric)
            out[f"stats:{family}:{metric}"] = stats.query(family, f)
    out["feed"] = (
        SQLPublicHistory(engine)
        .fetch("UTC", 100, reference=datetime(2026, 2, 1, tzinfo=UTC))
        .__dict__
    )

    def default(o):
        if hasattr(o, "model_dump"):
            return o.model_dump()
        return o.__dict__ if hasattr(o, "__dict__") else str(o)

    text = json.dumps(out, sort_keys=True, default=default)
    return json.loads(re.sub(r'"generation": "[^"]*"', '"generation": "-"', text))


if __name__ == "__main__":
    a = json.loads(sys.argv[2])
    print(json.dumps(snapshot(sys.argv[1], a["artists"], a["tracks"], a["albums"])))
