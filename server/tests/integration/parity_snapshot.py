"""Reader output snapshot; runs under whichever `music_dashboard` is on PYTHONPATH (baseline
checkout or this tree) so the two can be compared on the same database."""

from __future__ import annotations

import json
import re
import sys
from datetime import UTC, datetime

from sqlalchemy import create_engine

ROOT = "056e4f3e-d505-4dad-8ec1-d04f521cbb56"
OTHER = "11111111-2222-4333-8444-555555555555"
G = "7a5e0d3c-2b62-4f6c-9d0e-6a2b9a3b1c01"
G2 = "7a5e0d3c-2b62-4f6c-9d0e-6a2b9a3b1c02"
NAME = "name:daft punk"


def snapshot(api_url: str, r3: str) -> dict:
    from music_dashboard.application import artist_history as mod
    from music_dashboard.infrastructure.persistence.public_history_queries import SQLPublicHistory

    mod.settings.fixture_mode = False
    mod.settings.public_event_feeds_enabled = True
    engine = create_engine(api_url)
    h = mod.ArtistHistory(engine)
    out: dict = {}
    for key in (ROOT, NAME, OTHER):
        out[f"summary:{key}"] = h.summary(key).model_dump()
        for dim in ("albums", "tracks"):
            for minutes in (False, True):
                out[f"rank:{key}:{dim}:{minutes}"] = h.rankings(
                    key, dim, limit=100, minutes=minutes
                ).model_dump()
        out[f"heat:{key}"] = h.heatmap(key, year=2026).model_dump()
        out[f"recent:{key}"] = h.recent(key, limit=100).model_dump()
    out["credits"] = h.credits_batch(
        "albums", [G, G2, 'name:["daft punk", "homework"]', 'name:["other artist", "homework"]']
    )
    out["credits_t"] = h.credits_batch("tracks", [r3, 'name:["daft punk", "da funk"]'])
    from datetime import date

    from music_dashboard.domain.statistics.models import StatisticsFilter
    from music_dashboard.infrastructure.persistence.statistics_queries import (
        SQLStatisticsQueries,
    )

    stats = SQLStatisticsQueries(engine)
    window = (date(2026, 1, 1), date(2026, 1, 31))
    for family, code in (
        ("rankings/artists", None),
        ("rankings/albums", None),
        ("rankings/tracks", None),
        ("rankings/genres", None),
        ("countries", None),
        ("countries/artists", "FR"),
        ("countries/artists", "US"),
    ):
        for metric in ("listens", "minutes"):
            filters = StatisticsFilter(*window, "UTC", 50, code, metric)
            out[f"stats:{family}:{code}:{metric}"] = stats.query(family, filters)
    feed = SQLPublicHistory(engine).fetch("UTC", 100, reference=datetime(2026, 2, 1, tzinfo=UTC))
    out["feed"] = feed.__dict__

    def default(o):
        if hasattr(o, "model_dump"):
            return o.model_dump()
        return o.__dict__ if hasattr(o, "__dict__") else str(o)

    text = json.dumps(out, sort_keys=True, default=default)
    return json.loads(re.sub(r'"generation": "[^"]*"', '"generation": "-"', text))


if __name__ == "__main__":
    print(json.dumps(snapshot(sys.argv[1], sys.argv[2])))
