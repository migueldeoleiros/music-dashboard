"""Genre reads: live pipeline (oracle) vs stats_* snapshot facts over the same source."""

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from music_dashboard.application import artist_history as ah
from music_dashboard.application import genre_history as gh
from music_dashboard.domain.statistics.policies import SnapshotExpired
from music_dashboard.infrastructure.persistence.repositories.stats_snapshot import (
    StatsSnapshotRepository,
)
from tests.integration.test_genre_history import N, all_pages, world  # noqa: F401

pytestmark = pytest.mark.integration
NAMES = ("rock", "jazz", "metal", "blues", "empty")


def _merge(db):
    with db.begin() as c:
        for member in (N["a1"], N["a2"]):
            c.execute(
                text(
                    "INSERT INTO entity_effective_map VALUES "
                    "('artist',CAST(:m AS text),CAST(:r AS text),'Ann',"
                    "CAST(:r AS uuid),:d,CAST(:r AS text),CAST(:r AS text))"
                ),
                {"m": member, "r": N["a1"], "d": 0 if member == N["a1"] else 1},
            )
        c.execute(text("UPDATE data_generation SET identity_generation=identity_generation+1"))


def _publish(db):
    repo = StatsSnapshotRepository(db)
    assert repo.tick() == "published"
    with db.connect() as c:
        return c.execute(
            text("SELECT max(id) FROM stats_generation WHERE status='published'")
        ).scalar_one()


def _strip(page):
    d = page.model_dump(mode="json")
    d.pop("generation", None)
    d.pop("next_cursor", None)
    d.pop("snapshot", None)
    return d


def _both(monkeypatch, fn):
    monkeypatch.setattr(gh.settings, "stats_snapshots", False)
    live = fn()
    monkeypatch.setattr(gh.settings, "stats_snapshots", True)
    return live, fn()


@pytest.mark.parametrize("merged", [False, True])
@pytest.mark.parametrize("minutes", [False, True])
def test_snapshot_equals_live(world, monkeypatch, merged, minutes):  # noqa: F811
    g, _, db = world
    monkeypatch.setattr(ah.settings, "public_event_feeds_enabled", True, raising=False)
    if merged:
        _merge(db)
    _publish(db)
    for name in NAMES:
        key = N[name]
        live, snap = _both(monkeypatch, lambda k=key: g.summary(k, minutes=minutes))
        assert snap.snapshot is not None and live.snapshot is None
        assert (live.key, live.label, live.total_listens) == (
            snap.key,
            snap.label,
            snap.total_listens,
        ), name
        for fn in (g.artists, g.tracks):
            for limit in (1, 100):
                live, snap = _both(
                    monkeypatch,
                    lambda k=key, fn=fn, lim=limit: all_pages(fn, k, limit=lim, minutes=minutes),
                )
                assert [i.model_dump(mode="json") for i in live] == [
                    i.model_dump(mode="json") for i in snap
                ], (name, fn.__name__, limit)
        for year in (None, 2026, 2027):
            live, snap = _both(
                monkeypatch, lambda k=key, y=year: g.heatmap(k, year=y, minutes=minutes)
            )
            assert _strip(live) == _strip(snap), (name, year)
        for tz in ("Asia/Kolkata", "Pacific/Apia"):
            live, snap = _both(monkeypatch, lambda k=key, t=tz: g.heatmap(k, tz=t, minutes=minutes))
            assert _strip(live) == _strip(snap), (name, tz)
        live, snap = _both(monkeypatch, lambda k=key: all_pages(g.recent, k, limit=2))
        assert [i.model_dump(mode="json") for i in live] == [
            i.model_dump(mode="json") for i in snap
        ], name


def test_no_snapshot_or_flag_off_uses_live_path(world, monkeypatch):  # noqa: F811
    g, _, db = world
    monkeypatch.setattr(gh.settings, "stats_snapshots", True)
    assert g.summary(N["rock"]).snapshot is None  # nothing published yet
    assert g.summary(N["rock"], snapshot=99).snapshot is None
    gid = _publish(db)
    assert g.summary(N["rock"]).snapshot.id == gid
    monkeypatch.setattr(gh.settings, "stats_snapshots", False)
    assert g.summary(N["rock"], snapshot=gid).snapshot is None


def test_pin_410_and_cursor_generation(world, monkeypatch):  # noqa: F811
    g, _, db = world
    monkeypatch.setattr(gh.settings, "stats_snapshots", True)
    first = _publish(db)
    assert g.summary(N["rock"], snapshot=first).snapshot.id == first
    cursor = g.artists(N["rock"], limit=1, snapshot=first).next_cursor
    assert cursor
    with db.begin() as c:
        c.execute(text("UPDATE data_generation SET ingestion_generation=ingestion_generation+1"))
    second = _publish(db)
    assert g.summary(N["rock"], snapshot=first).snapshot.id == first  # previous is retained
    with pytest.raises(HTTPException) as e:  # cursor from another generation
        g.artists(N["rock"], limit=1, cursor=cursor)
    assert e.value.status_code == 409
    with db.begin() as c:
        c.execute(text("UPDATE stats_generation SET status='retired' WHERE id=:i"), {"i": first})
    with pytest.raises(SnapshotExpired) as s:
        g.summary(N["rock"], snapshot=first)
    assert s.value.current_id == second
