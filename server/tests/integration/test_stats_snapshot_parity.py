"""T-004 parity: legacy SQLStatisticsQueries (oracle) vs the snapshot reader, same source revision.

The reader class is not named by contract v1. It is resolved from env STATS_SNAPSHOT_READER
("module:Class", constructed with an Engine, exposing .query(family, filters) like the legacy
reader) or, failing that, by scanning music_dashboard.infrastructure.persistence for a module
that defines a class named like *Snapshot*Statistics*/*Statistics*Snapshot*. Skips when absent.
Builder: StatsSnapshotRepository (tick/build/publish) on the writer role.
"""
# ruff: noqa: E501

import importlib
import inspect
import os
import pkgutil
import re
import threading
import uuid
from datetime import date

import pytest
from sqlalchemy import create_engine, text

from music_dashboard.domain.statistics.models import StatisticsFilter
from music_dashboard.domain.statistics.policies import (
    COUNTRY_ARTISTS_FAMILY,
    FAMILIES,
    SUMMARY_FAMILY,
)
from music_dashboard.infrastructure.persistence.database import resolve_url
from music_dashboard.infrastructure.persistence.repositories import stats_snapshot as builder_mod
from music_dashboard.infrastructure.persistence.repositories.stats_snapshot import (
    StatsSnapshotRepository,
)
from music_dashboard.infrastructure.persistence.seed import seed_fixtures
from music_dashboard.infrastructure.persistence.statistics_queries import (
    MINUTES_FAMILIES,
    SQLStatisticsQueries,
)

pytestmark = pytest.mark.integration

ALL_FAMILIES = sorted(FAMILIES | {SUMMARY_FAMILY, COUNTRY_ARTISTS_FAMILY})
ZONES = [
    "UTC",
    "America/New_York",
    "Asia/Kolkata",
    "Pacific/Apia",
    "Australia/Lord_Howe",
    "America/Havana",
]
RG1, RG2, REC1, REC2, GEN1, GEN2 = (str(uuid.uuid4()) for _ in range(6))


# -- reader resolution ---------------------------------------------------------------------
def reader_class():
    spec = os.environ.get("STATS_SNAPSHOT_READER")
    if spec:
        mod, name = spec.split(":")
        return getattr(importlib.import_module(mod), name)
    import music_dashboard.infrastructure.persistence as pkg

    pat = re.compile(r"snapshot.*statistics|statistics.*snapshot", re.I)
    for info in pkgutil.walk_packages(pkg.__path__, pkg.__name__ + "."):
        if "stats_snapshot" == info.name.rsplit(".", 1)[-1]:
            continue  # the builder
        try:
            mod = importlib.import_module(info.name)
        except Exception:  # noqa: BLE001
            continue
        for name, obj in inspect.getmembers(mod, inspect.isclass):
            if obj.__module__ == mod.__name__ and pat.search(name) and hasattr(obj, "query"):
                return obj
    return None


@pytest.fixture(scope="module")
def Reader():  # noqa: N802
    cls = reader_class()
    if cls is None:
        pytest.skip("snapshot reader not found (set STATS_SNAPSHOT_READER=module:Class)")
    return cls


@pytest.fixture
def writer_url():
    url = os.environ.get("TEST_WRITER_DATABASE_URL")
    if not url:
        pytest.skip("TEST_WRITER_DATABASE_URL not set")
    return resolve_url(url)


class Env:
    def __init__(self, admin, api_url, writer_url, Reader):  # noqa: N803
        self.admin = admin
        self.api = create_engine(api_url)
        self.writer = create_engine(writer_url)
        self.Reader = Reader
        self.builder = StatsSnapshotRepository(self.writer)

    def legacy(self):
        return SQLStatisticsQueries(self.api)

    def snap(self):
        return self.Reader(self.api)

    def mutate(self, sql, **kw):
        with self.admin.begin() as c:
            for stmt in sql if isinstance(sql, list) else [sql]:
                c.execute(text(stmt), kw)

    def bump(self, col="ingestion_generation"):
        self.mutate(f"UPDATE data_generation SET {col}={col}+1")

    def rebuild(self):
        gid = self.builder.build()
        assert self.builder.publish(gid), "publish rejected: source key not strictly newer"
        return gid

    def span(self):
        with self.admin.connect() as c:
            lo, hi = c.execute(
                text("SELECT min(listened_at)::date, max(listened_at)::date FROM listens")
            ).one()
        return lo, hi

    def close(self):
        self.api.dispose()
        self.writer.dispose()


@pytest.fixture
def env(migrated_db, api_url, writer_url, Reader):  # noqa: N803
    seed_fixtures(migrated_db)
    e = Env(migrated_db, api_url, writer_url, Reader)
    yield e
    e.close()


# -- comparison ----------------------------------------------------------------------------
def strip(r):
    return {k: v for k, v in r.items() if k != "snapshot"}


def ranges(env):
    lo, hi = env.span()
    mid = date.fromordinal((lo.toordinal() + hi.toordinal()) // 2)
    return [(date(1, 1, 1), date(9999, 12, 31)), (lo, hi), (lo, mid), (mid, hi), (hi, hi), (lo, lo)]


def compare(
    env, *, zones=("UTC", "America/New_York"), families=ALL_FAMILIES, limit=10, extra_ranges=()
):
    bad = []
    n = 0
    country = env_country(env)
    for f, t in [*ranges(env), *extra_ranges]:
        for tz in zones:
            for metric in ("listens", "minutes"):
                for fam in families:
                    if (
                        metric == "minutes"
                        and fam not in MINUTES_FAMILIES
                        and fam != SUMMARY_FAMILY
                    ):
                        continue
                    flt = StatisticsFilter(
                        f,
                        t,
                        tz,
                        limit,
                        country_code=country if fam == COUNTRY_ARTISTS_FAMILY else None,
                        metric=metric,
                    )
                    want = env.legacy().query(fam, flt)
                    got = strip(env.snap().query(fam, flt))
                    n += 1
                    if want != got:
                        bad.append(
                            (fam, f, t, tz, metric, [k for k in want if want[k] != got.get(k)])
                        )
    assert not bad, f"{len(bad)}/{n} mismatches, first: {bad[:5]}"
    return n


def env_country(env):
    with env.admin.connect() as c:
        return c.execute(text("SELECT country_code FROM artist_countries LIMIT 1")).scalar() or "US"


# -- tests ---------------------------------------------------------------------------------
def test_seed_all_families_minutes_listens_zones(env):
    env.rebuild()
    assert compare(env, zones=ZONES, limit=10) > 100
    compare(env, zones=("UTC",), limit=1)
    compare(env, zones=("UTC",), limit=100)


def test_dst_and_odd_offset_edges(env):
    """Repeated midnight (Havana), skipped day (Apia 2011-12-30), :30/:45 offsets."""
    with env.admin.begin() as c:
        for at in (
            "2025-11-02T03:59:59Z",
            "2025-11-02T04:00:00Z",
            "2025-11-02T05:00:00Z",
            "2025-11-03T04:59:59Z",
            "2011-12-30T10:00:00Z",
            "2011-12-31T09:59:59Z",
            "2011-12-31T10:00:00Z",
            "2025-10-05T15:29:59Z",
            "2025-10-05T15:30:00Z",
            "2025-10-04T18:44:59Z",
            "2025-10-04T18:45:00Z",
        ):
            c.execute(
                text(
                    "INSERT INTO listens(user_name,listened_at,recording_msid,artist_name,track_name) VALUES ('dst',CAST(:a AS timestamptz),gen_random_uuid(),'Edge','Edge track')"
                ),
                {"a": at},
            )
    env.bump()
    env.rebuild()
    edges = [
        (date(2025, 11, 1), date(2025, 11, 3)),
        (date(2025, 11, 2), date(2025, 11, 2)),
        (date(2011, 12, 29), date(2012, 1, 1)),
        (date(2011, 12, 31), date(2011, 12, 31)),
        (date(2025, 10, 4), date(2025, 10, 6)),
        (date(2025, 10, 5), date(2025, 10, 5)),
    ]
    compare(
        env,
        zones=(
            "America/Havana",
            "Pacific/Apia",
            "Australia/Lord_Howe",
            "Asia/Kolkata",
            "Asia/Kathmandu",
            "UTC",
        ),
        extra_ranges=edges,
        families=["heatmap", "summary", "rankings/artists", "evolution/artists", "pies/artists"],
    )


MUTATIONS = {}


def mutation(fn):
    MUTATIONS[fn.__name__] = fn
    return fn


@mutation
def merge_changes_credit_split(env):
    """A listen crediting A and B; map A->B so the split collapses; then B's credit weight changes."""
    with env.admin.begin() as c:
        lid = c.execute(
            text(
                "INSERT INTO listens(user_name,listened_at,recording_msid,artist_name,track_name,release_name) VALUES ('mg',timestamptz '2026-01-06T10:00Z',gen_random_uuid(),'Merge A & Merge B','Merge song','Merge album') RETURNING id"
            )
        ).scalar_one()
        c.execute(
            text("INSERT INTO listen_artists VALUES (:l,0,'Merge A',NULL),(:l,1,'Merge B',NULL)"),
            {"l": lid},
        )
        c.execute(
            text("INSERT INTO listen_artists SELECT :l2,0,'Merge A',NULL"),
            {
                "l2": c.execute(
                    text(
                        "INSERT INTO listens(user_name,listened_at,recording_msid,artist_name) VALUES ('mg',timestamptz '2026-01-07T10:00Z',gen_random_uuid(),'Merge A') RETURNING id"
                    )
                ).scalar_one()
            },
        )
    env.bump()
    env.rebuild()
    compare(
        env,
        families=["rankings/artists", "pies/artists", "evolution/artists", "countries", "summary"],
    )
    env.mutate(
        "INSERT INTO entity_effective_map(entity_type,member_key,canonical_key,canonical_label,meta_mbid,depth,display_name_key,display_image_key) VALUES ('artist','name:merge a','name:merge b','Merge B',NULL,1,'name:merge b','name:merge b')"
    )
    env.bump("identity_generation")


@mutation
def unresolved_ids(env):
    env.mutate(
        [
            "INSERT INTO listens(user_name,listened_at,recording_msid,artist_name) VALUES ('un',timestamptz '2026-01-08T10:00Z',gen_random_uuid(),NULL)",
            "INSERT INTO listens(user_name,listened_at,recording_msid,artist_name,track_name,release_name) VALUES ('un',timestamptz '2026-01-08T11:00Z',gen_random_uuid(),'Nobody',NULL,NULL)",
            "INSERT INTO listens(user_name,listened_at,recording_msid,artist_name,track_name,release_name,recording_mbid) VALUES ('un',timestamptz '2026-01-09T11:00Z',gen_random_uuid(),'Nobody','Ghost','Ghost LP',gen_random_uuid())",
        ]
    )
    env.bump()


@mutation
def genre_precedence(env):
    env.mutate(
        [
            "INSERT INTO genres(genre_mbid,name) VALUES (CAST(:g1 AS uuid),'Prec One'),(CAST(:g2 AS uuid),'Prec Two')",
            "INSERT INTO listens(user_name,listened_at,recording_msid,recording_mbid,release_group_mbid,artist_name,track_name,release_name) VALUES ('gp',timestamptz '2026-01-10T10:00Z',gen_random_uuid(),CAST(:r AS uuid),CAST(:rg AS uuid),'Prec artist','Prec t','Prec LP')",
            "INSERT INTO entity_genres VALUES ('recording',CAST(:r AS uuid),CAST(:g1 AS uuid),5)",
            "INSERT INTO entity_genres VALUES ('release_group',CAST(:rg AS uuid),CAST(:g2 AS uuid),9),('release_group',CAST(:rg AS uuid),CAST(:g1 AS uuid),9)",
        ],
        g1=GEN1,
        g2=GEN2,
        r=REC1,
        rg=RG1,
    )
    env.bump("enrichment_generation")


@mutation
def duration_fallback_change(env):
    env.mutate(
        "INSERT INTO recording_durations VALUES (CAST(:r AS uuid), 900000) ON CONFLICT DO NOTHING",
        r=REC2,
    )
    env.mutate(
        "INSERT INTO listens(user_name,listened_at,recording_msid,recording_mbid,artist_name,track_name) VALUES ('du',timestamptz '2026-01-11T10:00Z',gen_random_uuid(),CAST(:r AS uuid),'Dur artist','Dur t')",
        r=REC2,
    )
    env.bump("enrichment_generation")


@mutation
def album_canonicalization(env):
    def add(day, artist, album, rg=None):
        return (
            "INSERT INTO listens(user_name,listened_at,recording_msid,artist_name,release_name,release_group_mbid) "
            f"VALUES ('ac',timestamptz '{day}T12:00Z',gen_random_uuid(),'{artist}','{album}',{'CAST(' + repr(rg) + ' AS uuid)' if rg else 'NULL'})"
        )

    env.mutate(
        [
            add("2026-01-12", "Canon", "ＢＥ Canon LP"),
            add("2026-01-12", "Canon", "be canon lp"),
            add("2026-01-02", "canon", "Canon LP", RG2),
            add("2026-01-03", "Canon", "Canon LP ", RG2),
        ]
    )
    env.bump()
    env.rebuild()
    compare(
        env,
        families=["rankings/albums", "summary"],
        extra_ranges=[(date(2026, 1, 12), date(2026, 1, 12))],
    )
    # new history gives the title a second id: canonical id changes for old unnamed listens
    env.mutate([add("2025-12-01", "Canon", "Canon LP", str(uuid.UUID(int=1)))])
    env.bump()


@mutation
def song_album_merge(env):
    """Song/album item merge: effective-map rows (what entity_item_merge_commit writes) + identity bump."""
    flt = StatisticsFilter(date(1, 1, 1), date(9999, 12, 31), "UTC", 10)
    for kind, fam in (("song", "rankings/tracks"), ("album", "rankings/albums")):
        keys = [
            i["key"]
            for i in env.legacy().query(fam, flt)["items"]
            if i["metadata_state"] != "missing"
        ]
        if len(keys) >= 2:
            env.mutate(
                "INSERT INTO entity_effective_map(entity_type,member_key,canonical_key,canonical_label,meta_mbid,depth,display_name_key,display_image_key) "
                "VALUES (:t,:m,:c,'Merged',NULL,1,:c,:c)",
                t=kind,
                m=keys[1],
                c=keys[0],
            )
    env.bump("identity_generation")


@mutation
def title_cache_change(env):
    """Verified release title cached by the worker path: enrichment bump, album label recovery changes."""
    from datetime import UTC, datetime, timedelta

    from music_dashboard.infrastructure.persistence.repositories.title_cache import (
        SqlTitleCacheRepository,
    )

    env.mutate(
        "INSERT INTO listens(user_name,listened_at,recording_msid,artist_name,track_name,release_name,release_mbid) "
        "VALUES ('tc',timestamptz '2026-01-13T10:00Z',gen_random_uuid(),'Cache artist','Cache t',NULL,CAST(:r AS uuid))",
        r=RG2,
    )
    env.bump()
    env.rebuild()
    compare(env, families=["rankings/albums", "summary"])
    now = datetime.now(UTC)
    changed = SqlTitleCacheRepository(env.writer).save_resolved(
        "release", RG2, "Cached title", None, now + timedelta(days=1), now
    )
    assert changed
    assert env.builder.needs_build()


@pytest.mark.parametrize("name", list(MUTATIONS) or ["none"])
def test_mutation_then_rebuild_parity(env, name):
    """Parity across ranges before and after each mutating case and a rebuild."""
    env.rebuild()
    compare(env, families=["summary", "rankings/artists"])
    flt = StatisticsFilter(date(1, 1, 1), date(9999, 12, 31), "UTC", 100)

    def dump():
        return [
            env.legacy().query(f, flt)
            for f in (
                "rankings/artists",
                "rankings/albums",
                "rankings/tracks",
                "rankings/genres",
                "summary",
            )
        ]

    pre = dump()
    MUTATIONS[name](env)
    if name != "title_cache_change":  # that case only changes the source key, not yet the data
        assert dump() != pre, "mutation had no observable effect: vacuous case"
    # stale snapshot still equals legacy only if not mutated; assert rebuild brings parity back
    env.rebuild()
    compare(env, zones=("UTC", "Asia/Kolkata"))


def test_all_mutations_stacked(env):
    env.rebuild()
    for fn in MUTATIONS.values():
        fn(env)
        env.rebuild()
    compare(env, zones=("UTC", "America/New_York"))


def test_concurrent_reads_during_publication(env):
    env.rebuild()
    flt = StatisticsFilter(date(1, 1, 1), date(9999, 12, 31), "UTC", 10)
    fams = [
        "summary",
        "rankings/artists",
        "rankings/albums",
        "rankings/tracks",
        "rankings/genres",
        "heatmap",
        "countries",
        "pies/artists",
        "evolution/genres",
    ]
    before = {f: strip(env.snap().query(f, flt)) for f in fams}
    env.mutate(
        "INSERT INTO listens(user_name,listened_at,recording_msid,artist_name,track_name) VALUES ('cc',timestamptz '2026-02-01T10:00Z',gen_random_uuid(),'Concurrent','CT')"
    )
    env.bump()
    after = {f: strip(env.legacy().query(f, flt)) for f in fams}
    assert before != after
    stop = threading.Event()
    seen, errors = [], []

    def reader(fam):
        r = env.Reader(env.api)
        while not stop.is_set():
            try:
                seen.append((fam, strip(r.query(fam, flt))))
            except Exception as exc:  # noqa: BLE001
                errors.append(repr(exc))
                return

    threads = [threading.Thread(target=reader, args=(f,)) for f in fams]
    for t in threads:
        t.start()
    try:
        env.rebuild()  # build runs while readers hammer the old generation, then atomic publish
        for _ in range(3):  # a few reads after publication
            for f in fams:
                seen.append((f, strip(env.Reader(env.api).query(f, flt))))
    finally:
        stop.set()
        for t in threads:
            t.join(30)
    assert not errors, errors[:3]
    assert seen
    torn = [f for f, r in seen if r != before[f] and r != after[f]]
    assert not torn, f"mixed/torn responses in {set(torn)}"
    assert any(r == after[f] for f, r in seen), "new generation never observed"


def test_rebuild_failure_keeps_old_snapshot(env, monkeypatch):
    env.rebuild()
    flt = StatisticsFilter(date(1, 1, 1), date(9999, 12, 31), "UTC", 10)
    before = strip(env.snap().query("rankings/artists", flt))
    with env.admin.begin() as c:
        gens = c.execute(text("SELECT id, status FROM stats_generation ORDER BY id")).all()
        rows = c.execute(text("SELECT count(*) FROM stats_listen")).scalar_one()
    env.mutate(
        "INSERT INTO listens(user_name,listened_at,recording_msid,artist_name) VALUES ('rf',timestamptz '2026-03-01T10:00Z',gen_random_uuid(),'Fail artist')"
    )
    env.bump()
    monkeypatch.setattr(builder_mod, "EVIDENCE_SQL", "SELECT 1/0")  # fails at the last build step
    with pytest.raises(Exception):  # noqa: B017, PT011
        env.builder.build()
    with env.admin.begin() as c:
        assert c.execute(text("SELECT id, status FROM stats_generation ORDER BY id")).all() == gens
        assert c.execute(text("SELECT count(*) FROM stats_listen")).scalar_one() == rows
    assert strip(env.snap().query("rankings/artists", flt)) == before
    monkeypatch.undo()
    assert env.builder.needs_build()
    env.rebuild()
    compare(env, zones=("UTC",), families=["rankings/artists", "summary"])


def test_snapshot_pin_and_410(env):
    from music_dashboard.domain.statistics.policies import SnapshotExpired

    flt = StatisticsFilter(date(1, 1, 1), date(9999, 12, 31), "UTC", 10)
    g1 = env.rebuild()
    r1 = env.snap().query("rankings/artists", flt)
    assert r1["snapshot"]["id"] == g1
    env.mutate(
        "INSERT INTO listens(user_name,listened_at,recording_msid,artist_name) VALUES ('pn',timestamptz '2026-02-02T10:00Z',gen_random_uuid(),'Pin artist')"
    )
    env.bump()
    g2 = env.rebuild()
    cur = env.snap().query("rankings/artists", flt)
    assert cur["snapshot"]["id"] == g2 and strip(cur) != strip(r1)
    # pin to the previous published generation still serves it, unchanged
    pinned = env.snap().query("rankings/artists", flt, snapshot=g1)
    assert strip(pinned) == strip(r1) and pinned["snapshot"]["id"] == g1
    assert env.snap().query("rankings/artists", flt, snapshot=g2)["snapshot"]["id"] == g2
    # unknown id
    with pytest.raises(SnapshotExpired) as e:
        env.snap().query("rankings/artists", flt, snapshot=g2 + 1000)
    assert e.value.current_id == g2
    # retired: a third publish retires g1 (retention = current + 1 previous)
    env.bump()
    g3 = env.rebuild()
    with pytest.raises(SnapshotExpired) as e:
        env.snap().query("rankings/artists", flt, snapshot=g1)
    assert e.value.current_id == g3
    assert env.snap().query("rankings/artists", flt, snapshot=g2)["snapshot"]["id"] == g2
    # every family honours the pin (410 on all, not just rankings)
    for fam in ALL_FAMILIES:
        with pytest.raises(SnapshotExpired):
            env.snap().query(fam, flt, snapshot=g1)
