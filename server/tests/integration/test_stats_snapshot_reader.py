"""T-003: snapshot reader pinning/expiry and the routed (flag + fallback) API behaviour."""

import os
from datetime import date

import pytest
from sqlalchemy import create_engine, text

from music_dashboard.config import settings
from music_dashboard.domain.statistics.models import StatisticsFilter
from music_dashboard.domain.statistics.policies import NoSnapshotPublished, SnapshotExpired
from music_dashboard.infrastructure.persistence.database import resolve_url
from music_dashboard.infrastructure.persistence.repositories.stats_snapshot import (
    StatsSnapshotRepository,
)
from music_dashboard.infrastructure.persistence.seed import seed_fixtures
from music_dashboard.infrastructure.persistence.statistics_queries import SQLStatisticsQueries
from music_dashboard.infrastructure.persistence.statistics_snapshot_queries import (
    SnapshotStatisticsQueries,
)
from music_dashboard.presentation.api.dependencies import RoutedStatisticsQueries

pytestmark = pytest.mark.integration
FILTER = StatisticsFilter(date(1, 1, 1), date(9999, 12, 31), "UTC", 10)


@pytest.fixture
def env(migrated_db, api_url):
    writer = os.environ.get("TEST_WRITER_DATABASE_URL")
    if not writer:
        pytest.skip("TEST_WRITER_DATABASE_URL not set")
    seed_fixtures(migrated_db)
    api = create_engine(api_url)
    w = create_engine(resolve_url(writer))
    builder = StatsSnapshotRepository(w)

    def rebuild():
        with migrated_db.begin() as c:
            c.execute(
                text("UPDATE data_generation SET ingestion_generation=ingestion_generation+1")
            )
        gid = builder.build()
        assert builder.publish(gid)
        return gid

    yield api, rebuild, migrated_db
    api.dispose()
    w.dispose()


def test_no_snapshot_raises_and_routed_falls_back(env, monkeypatch):
    api, _, _ = env
    with pytest.raises(NoSnapshotPublished):
        SnapshotStatisticsQueries(api).query("summary", FILTER)
    monkeypatch.setattr(settings, "stats_snapshots", True)
    routed = RoutedStatisticsQueries(SQLStatisticsQueries(api), SnapshotStatisticsQueries(api))
    assert "snapshot" not in routed.query("summary", FILTER)


def test_snapshot_field_pin_and_expiry(env, monkeypatch):
    api, rebuild, admin = env
    g1 = rebuild()
    reader = SnapshotStatisticsQueries(api)
    r = reader.query("summary", FILTER)
    assert r["snapshot"]["id"] == g1 and r["snapshot"]["built_at"] is not None
    g2 = rebuild()
    assert reader.query("summary", FILTER)["snapshot"]["id"] == g2
    assert reader.query("summary", FILTER, snapshot=g1)["snapshot"]["id"] == g1
    assert reader.query("summary", FILTER, snapshot=g2)["snapshot"]["id"] == g2
    with admin.begin() as c:
        c.execute(text("UPDATE stats_generation SET status='retired' WHERE id=:i"), {"i": g1})
    with pytest.raises(SnapshotExpired) as e:
        reader.query("summary", FILTER, snapshot=g1)
    assert e.value.current_id == g2
    with pytest.raises(SnapshotExpired):
        reader.query("summary", FILTER, snapshot=987654)
    # flag off: legacy path even though a snapshot exists; flag on: snapshot path.
    routed = RoutedStatisticsQueries(SQLStatisticsQueries(api), reader)
    monkeypatch.setattr(settings, "stats_snapshots", False)
    assert "snapshot" not in routed.query("summary", FILTER)
    monkeypatch.setattr(settings, "stats_snapshots", True)
    assert routed.query("summary", FILTER)["snapshot"]["id"] == g2


def test_api_410_and_snapshot_in_response(env, monkeypatch):
    from fastapi.testclient import TestClient

    from music_dashboard.app import app
    from music_dashboard.presentation.api import dependencies as deps

    api, rebuild, admin = env
    g1 = rebuild()
    g2 = rebuild()
    with admin.begin() as c:
        c.execute(text("UPDATE stats_generation SET status='retired' WHERE id=:i"), {"i": g1})
    monkeypatch.setattr(settings, "stats_snapshots", True)
    monkeypatch.setattr(settings, "fixture_mode", False)
    routed = RoutedStatisticsQueries(SQLStatisticsQueries(api), SnapshotStatisticsQueries(api))
    monkeypatch.setattr(deps, "statistics_queries", lambda: routed)
    q = "from=2020-01-01&to=2030-01-01&tz=UTC"
    client = TestClient(app)
    ok = client.get(f"/api/summary?{q}")
    assert ok.status_code == 200 and ok.json()["snapshot"]["id"] == g2
    pinned = client.get(f"/api/rankings/artists?{q}&snapshot={g2}")
    assert pinned.status_code == 200 and pinned.json()["snapshot"]["id"] == g2
    gone = client.get(f"/api/rankings/artists?{q}&snapshot={g1}")
    assert gone.status_code == 410
    assert gone.json()["current_snapshot_id"] == g2 and gone.json()["code"] == "snapshot_expired"


def test_health_from_snapshot_matches_legacy_and_keeps_live_lag(env, monkeypatch):
    api, rebuild, _ = env
    monkeypatch.setattr(settings, "stats_snapshots", True)
    legacy = SQLStatisticsQueries(api)
    routed = RoutedStatisticsQueries(legacy, SnapshotStatisticsQueries(api))
    before = routed.health()  # no snapshot yet: legacy path
    rebuild()
    after = routed.health()
    expected = legacy.health()
    assert after["coverage"] == expected["coverage"]
    assert after["status"] == expected["status"] == before["status"]
    assert after["last_updated"] == expected["last_updated"]
