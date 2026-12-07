"""Heatmap `years` metadata: legacy and snapshot readers, synthetic data, disposable database."""

import os
from datetime import date

import pytest
from sqlalchemy import create_engine, event, text

from music_dashboard.domain.statistics.models import StatisticsFilter
from music_dashboard.infrastructure.persistence.database import resolve_url
from music_dashboard.infrastructure.persistence.repositories.stats_snapshot import (
    StatsSnapshotRepository,
)
from music_dashboard.infrastructure.persistence.statistics_queries import SQLStatisticsQueries
from music_dashboard.infrastructure.persistence.statistics_snapshot_queries import (
    SnapshotStatisticsQueries,
)
from music_dashboard.presentation.api.schemas.statistics import HeatmapResponse

pytestmark = pytest.mark.integration

ALL = (date(1, 1, 1), date(9999, 12, 31))
# UTC years: 2020, 2022, 2023, 2025. The New Year edges move across zones.
EDGES = (
    "2020-06-01T12:00:00Z",
    "2022-12-31T23:30:00Z",
    "2023-12-31T23:30:00Z",
    "2025-01-01T03:00:00Z",
)
EXPECTED = {
    "UTC": [2025, 2023, 2022, 2020],
    "America/Havana": [2024, 2023, 2022, 2020],
    "Asia/Kolkata": [2025, 2024, 2023, 2020],
}


def flt(tz="UTC", rng=ALL, metric="listens"):
    return StatisticsFilter(rng[0], rng[1], tz, 10, None, metric)


def add(admin, *stamps):
    with admin.begin() as c:
        for i, at in enumerate(stamps):
            c.execute(
                text(
                    "INSERT INTO listens(user_name,listened_at,recording_msid,artist_name) "
                    "VALUES ('years',CAST(:at AS timestamptz),gen_random_uuid(),:n)"
                ),
                {"at": at, "n": f"Years artist {i}"},
            )
        c.execute(text("UPDATE data_generation SET ingestion_generation=ingestion_generation+1"))


@pytest.fixture
def env(migrated_db, api_url):
    writer = os.environ.get("TEST_WRITER_DATABASE_URL")
    if not writer:
        pytest.skip("TEST_WRITER_DATABASE_URL not set")
    api = create_engine(api_url)
    w = create_engine(resolve_url(writer))
    builder = StatsSnapshotRepository(w)

    def publish():
        gid = builder.build()
        assert builder.publish(gid)
        return gid

    yield api, migrated_db, publish
    api.dispose()
    w.dispose()


def readers(api):
    return SQLStatisticsQueries(api), SnapshotStatisticsQueries(api)


def test_empty_history_is_authoritative_empty_list(env):
    api, admin, publish = env
    publish()
    for reader in readers(api):
        result = reader.query("heatmap", flt())
        assert result["years"] == [] and result["cells"] == []
        HeatmapResponse.model_validate(result)


@pytest.mark.parametrize("tz", EXPECTED)
def test_gapped_years_and_new_year_across_timezones(env, tz):
    api, admin, publish = env
    add(admin, *EDGES, "2025-01-01T04:00:00Z")  # duplicate year in every tz: still one entry
    publish()
    for reader in readers(api):
        result = reader.query("heatmap", flt(tz))
        assert result["years"] == EXPECTED[tz]  # newest first, no 2021/2024 gap fill
        HeatmapResponse.model_validate(result)


def test_years_ignore_range_and_metric_and_are_cached_once(env):
    api, admin, publish = env
    add(admin, *EDGES)
    publish()
    for reader in readers(api):
        statements = []

        def record(conn, cursor, statement, *rest, sink=statements):
            sink.append(statement)

        event.listen(api, "before_cursor_execute", record)
        try:
            variants = [
                flt(),
                flt(rng=(date(2025, 1, 1), date(2025, 12, 31))),
                flt(rng=(date(1999, 1, 1), date(1999, 12, 31))),  # empty range
                flt(metric="minutes"),
                flt(rng=(date(2022, 1, 1), date(2022, 12, 31)), metric="minutes"),
            ]
            results = [reader.query("heatmap", f) for f in variants]
        finally:
            event.remove(api, "before_cursor_execute", record)
        assert all(r["years"] == EXPECTED["UTC"] for r in results)
        assert results[2]["cells"] == []
        assert sum("RECURSIVE" in s for s in statements) == 1


def test_legacy_generation_and_snapshot_pin(env):
    api, admin, publish = env
    add(admin, *EDGES)
    g1 = publish()
    legacy, snap = readers(api)
    assert legacy.query("heatmap", flt())["years"] == EXPECTED["UTC"]
    assert snap.query("heatmap", flt(), snapshot=g1)["years"] == EXPECTED["UTC"]
    add(admin, "2030-02-03T00:00:00Z")  # new data generation, snapshot not rebuilt
    live = [2030, *EXPECTED["UTC"]]
    assert legacy.query("heatmap", flt())["years"] == live  # generation change expires cache
    assert snap.query("heatmap", flt())["years"] == EXPECTED["UTC"]  # still published g1
    g2 = publish()
    assert snap.query("heatmap", flt())["years"] == live
    # Pinned reader keeps serving g1 data while g1 is still published, from g1's own cache entry.
    assert snap.query("heatmap", flt(), snapshot=g1)["years"] == EXPECTED["UTC"]
    assert snap.query("heatmap", flt(), snapshot=g2)["years"] == live
    for tz in EXPECTED:
        assert legacy.query("heatmap", flt(tz))["years"] == snap.query("heatmap", flt(tz))["years"]
