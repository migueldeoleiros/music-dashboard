"""Stats snapshot persistence (migration 0012, worker job): build, publish, retention, grants."""
# ruff: noqa: E501

import os
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

from music_dashboard.domain.metadata.entities import CachedLookup
from music_dashboard.infrastructure.persistence import identity_index
from music_dashboard.infrastructure.persistence.database import resolve_url
from music_dashboard.infrastructure.persistence.repositories import stats_snapshot as mod
from music_dashboard.infrastructure.persistence.repositories.listening_sync import (
    SyncRepository,
)
from music_dashboard.infrastructure.persistence.repositories.metadata import SqlMetadataRepository
from music_dashboard.infrastructure.persistence.repositories.stats_snapshot import (
    FACT_TABLES,
    StatsSnapshotRepository,
    is_newer,
)
from tests.integration.merge_support import merge_ops

pytestmark = pytest.mark.integration

R1, R2, ART_A, ART_B, GENRE = (str(uuid.uuid4()) for _ in range(5))
REL, RG = str(uuid.uuid4()), str(uuid.uuid4())


def add_listen(c, rec, artist, mbid=None, at="2026-01-01T00:00:00Z", release="Album", rel=None):
    lid = c.execute(
        text(
            "INSERT INTO listens(user_name,listened_at,recording_msid,recording_mbid,track_name,"
            "artist_name,release_name,release_mbid,release_group_mbid) VALUES ('u',"
            "CAST(:at AS timestamptz),gen_random_uuid(),CAST(:r AS uuid),'Song',:a,:rel,"
            "CAST(:rm AS uuid),CAST(:rg AS uuid)) RETURNING id"
        ),
        {"at": at, "r": rec, "a": artist, "rel": release, "rm": rel, "rg": RG if rel else None},
    ).scalar_one()
    c.execute(
        text("INSERT INTO listen_artists VALUES (:l,0,:n,CAST(:m AS uuid))"),
        {"l": lid, "n": artist, "m": mbid},
    )
    return lid


@pytest.fixture
def writer_url():
    url = os.environ.get("TEST_WRITER_DATABASE_URL")
    if not url:
        pytest.skip("TEST_WRITER_DATABASE_URL not set")
    return resolve_url(url)


@pytest.fixture
def db(migrated_db, writer_url):
    with migrated_db.begin() as c:
        add_listen(c, R1, "Alpha", ART_A, rel=REL)
        add_listen(c, R1, "Alpha", ART_A, at="2026-01-02T00:00:00Z", rel=REL)
        add_listen(c, R2, "Beta", ART_B, at="2026-01-03T00:00:00Z", release="")
        c.execute(text("INSERT INTO genres(genre_mbid,name) VALUES (:g,'rock')"), {"g": GENRE})
        c.execute(
            text(
                "INSERT INTO entity_genres(entity_type,entity_mbid,genre_mbid,votes)"
                " VALUES ('recording',CAST(:r AS uuid),:g,3)"
            ),
            {"r": R1, "g": GENRE},
        )
        c.execute(
            text("INSERT INTO artist_countries(artist_mbid,country_code) VALUES (:a,'US')"),
            {"a": ART_A},
        )
        c.execute(
            text(
                "INSERT INTO release_title_cache VALUES ('release_group',CAST(:g AS uuid),'Cached')"
            ),
            {"g": RG},
        )
        identity_index.recompute_all(c)
        c.execute(text("INSERT INTO data_generation (id) VALUES (1) ON CONFLICT DO NOTHING"))
        c.execute(text("UPDATE data_generation SET ingestion_generation=1"))
    return migrated_db


@pytest.fixture
def writer(writer_url):
    eng = create_engine(writer_url)
    yield eng
    eng.dispose()


@pytest.fixture
def repo(db, writer):
    return StatsSnapshotRepository(writer)


def bump(db, column="ingestion_generation"):
    with db.begin() as c:
        c.execute(text(f"UPDATE data_generation SET {column}={column}+1"))


def gens(db):
    with db.connect() as c:
        return [
            tuple(r) for r in c.execute(text("SELECT id,status FROM stats_generation ORDER BY id"))
        ]


def rows(db, gid, table="stats_listen"):
    with db.connect() as c:
        return c.execute(
            text(f"SELECT count(*) FROM {table} WHERE generation_id=:g"), {"g": gid}
        ).scalar_one()


def test_build_and_publish_facts(db, repo):
    assert repo.tick() == "published"
    ((gid, status),) = gens(db)
    assert status == "published"
    assert rows(db, gid) == 3
    assert rows(db, gid, "stats_artist") == 3
    assert rows(db, gid, "stats_genre") == 2 and rows(db, gid, "stats_genre_rank") == 2
    assert rows(db, gid, "stats_country") == 2
    with db.connect() as c:
        ev = {
            (r.kind, r.title, r.src)
            for r in c.execute(
                text("SELECT kind,title,src FROM stats_label_evidence WHERE generation_id=:g"),
                {"g": gid},
            )
        }
        meta = c.execute(
            text("SELECT listen_count, build_seconds, source_ingestion FROM stats_generation")
        ).one()
    assert ("release", "Album", "history") in ev and ("recording", "Song", "history") in ev
    # history exists for the group id, so the cached title does not enter evidence
    assert ("release_group", "Album", "history") in ev
    assert not any(src == "cache" for *_, src in ev)
    assert meta.listen_count == 3 and meta.build_seconds > 0 and meta.source_ingestion == 1
    with db.connect() as c:
        country = c.execute(text("SELECT key, mbid::text, code FROM stats_country")).all()
        types = dict(
            c.execute(
                text(
                    "SELECT table_name||'.'||column_name, data_type FROM information_schema.columns "
                    "WHERE column_name='weight' AND table_name IN ('stats_artist','stats_genre')"
                )
            ).all()
        )
        stamped = c.execute(
            text(
                "SELECT source_last_updated = (SELECT last_updated FROM data_generation) "
                "FROM stats_generation"
            )
        ).scalar_one()
    assert {(k, m, code) for k, m, code in country} == {(ART_A, ART_A, "US")}
    assert set(types.values()) == {"numeric"}
    assert stamped is True
    assert repo.tick() == "current"  # same source key: nothing to do
    assert len(gens(db)) == 1


def test_failure_leaves_old_snapshot_readable(db, repo, monkeypatch):
    assert repo.tick() == "published"
    ((old, _),) = gens(db)
    bump(db)
    monkeypatch.setattr(mod, "EVIDENCE_SQL", "INSERT INTO nope SELECT 1")
    with pytest.raises(DBAPIError):
        repo.tick()
    # nothing of the failed build exists (one tx), old generation intact and still current
    assert gens(db) == [(old, "published")]
    assert rows(db, old) == 3
    with db.connect() as c:
        assert (
            c.execute(
                text("SELECT count(*) FROM stats_listen WHERE generation_id<>:g"), {"g": old}
            ).scalar_one()
            == 0
        )
    monkeypatch.undo()
    assert repo.tick() == "published"
    assert [s for _, s in gens(db)] == ["published", "published"]


def test_crash_between_build_and_publish_is_retired(db, repo):
    assert repo.tick() == "published"
    bump(db)
    orphan = repo.build()  # committed 'building', never published
    assert dict(gens(db))[orphan] == "building"
    assert repo.tick() == "published"  # orphan retired + cleaned, new build published
    states = dict(gens(db))
    assert states[orphan] == "retired" and rows(db, orphan) == 0


def test_publish_only_strictly_newer(db, repo):
    assert repo.tick() == "published"
    ((first, _),) = gens(db)
    same = repo.build()  # same source key
    assert repo.publish(same) is False
    assert dict(gens(db))[same] == "retired"
    bump(db)
    newer = repo.build()
    assert repo.publish(newer) is True
    older = repo.build()
    with db.begin() as c:  # forge a build whose key went backwards
        c.execute(
            text("UPDATE stats_generation SET source_enrichment=0, source_ingestion=0 WHERE id=:g"),
            {"g": older},
        )
    assert repo.publish(older) is False
    assert repo.publish(older) is False  # not 'building' anymore
    with db.connect() as c:
        cur = repo.current(c)
    assert cur is not None and cur[0] == newer
    # a source key that is not newer than current never triggers a rebuild (no retry loop)
    assert repo.needs_build() is False and repo.tick() == "current"
    assert is_newer((2, 1, 1), (1, 1, 1)) and not is_newer((1, 1, 1), (1, 1, 1))
    assert not is_newer((2, 0, 1), (1, 1, 1)) and is_newer((1, 1, 1), None)


def test_retention_current_plus_previous_batched(db, repo):
    ids = []
    for _ in range(4):
        assert repo.tick(batch=2) == "published"
        ids.append(gens(db)[-1][0])
        bump(db)
    states = dict(gens(db))
    assert [states[i] for i in ids] == ["retired", "retired", "published", "published"]
    for gone in ids[:2]:
        assert all(rows(db, gone, t) == 0 for t in FACT_TABLES)
    for kept in ids[2:]:
        assert rows(db, kept) == 3 and rows(db, kept, "stats_label_evidence") > 0
    with db.connect() as c:
        cur = repo.current(c)
    assert cur is not None and cur[0] == ids[-1]


def test_cleanup_never_touches_published(db, repo):
    assert repo.tick() == "published"
    assert repo.cleanup(batch=1) == 0
    ((gid, _),) = gens(db)
    assert rows(db, gid) == 3


def test_api_role_is_read_only(db, repo, api_url):
    assert repo.tick() == "published"
    api = create_engine(api_url)
    try:
        with api.connect() as c:
            for t in ("stats_generation", *FACT_TABLES):
                assert c.execute(text(f"SELECT count(*) FROM {t}")).scalar_one() >= 0
        for stmt in (
            "INSERT INTO stats_generation(source_ingestion,source_enrichment,source_identity,status) VALUES (1,1,1,'published')",
            "UPDATE stats_generation SET status='retired'",
            "DELETE FROM stats_listen",
            "DELETE FROM stats_label_evidence",
            "TRUNCATE stats_listen",
            "SELECT nextval('stats_generation_id_seq')",
        ):
            with pytest.raises(DBAPIError), api.begin() as c:
                c.execute(text(stmt))
    finally:
        api.dispose()
    assert len(gens(db)) == 1


def test_writer_has_full_access(db, writer):
    with writer.begin() as c:
        for t in ("stats_generation", *FACT_TABLES):
            c.execute(text(f"SELECT 1 FROM {t} LIMIT 1"))
            c.execute(text(f"DELETE FROM {t}"))


# -- rebuild input coverage: each mutation must move the source key (-> new build) ----------
def republish(db, repo):
    assert repo.tick() == "published", "expected the mutation to trigger a rebuild"


def test_input_new_listen_ingestion_bump(db, repo, writer):
    assert repo.tick() == "published"
    assert repo.needs_build() is False
    with db.begin() as c:
        add_listen(c, R2, "Beta", ART_B, at="2026-02-01T00:00:00Z")
    # real sync path bumps ingestion_generation in the same tx as the listen insert
    with writer.begin() as c:
        SyncRepository._bump_generation(c)
    republish(db, repo)
    assert rows(db, gens(db)[-1][0]) == 4


def test_input_duration_change_enrichment_bump(db, repo, writer):
    assert repo.tick() == "published"
    now = datetime.now(UTC)
    lookup = CachedLookup(
        "recording",
        R1,
        "listenbrainz",
        "positive",
        {"metadata": {"recording": {"length": 200000}}},
        now,
        now,
    )
    SqlMetadataRepository(writer).save_lookup(lookup)  # app path: upsert duration + bump
    assert repo.needs_build()
    republish(db, repo)
    gid = gens(db)[-1][0]
    with db.connect() as c:
        wmin = c.execute(
            text(
                "SELECT w_min FROM stats_listen WHERE generation_id=:g AND recording_mbid=:r LIMIT 1"
            ),
            {"g": gid, "r": R1},
        ).scalar_one()
    assert abs(wmin - 200000 / 60000) < 1e-9
    # unchanged length: no bump (and so no pointless rebuild)
    SqlMetadataRepository(writer).save_lookup(lookup)
    assert repo.needs_build() is False


def test_input_artist_merge_identity_bump(db, repo):
    assert repo.tick() == "published"
    before = gens(db)[-1][0]
    with db.begin() as c:
        merge_ops(c, ART_B, ART_A)
    with db.connect() as c:
        key = repo.source_key(c)
    assert key[2] > 0
    republish(db, repo)
    gid = gens(db)[-1][0]
    assert gid > before
    with db.connect() as c:
        keys = {
            r.key
            for r in c.execute(
                text("SELECT key FROM stats_artist WHERE generation_id=:g"), {"g": gid}
            )
        }
    assert keys == {ART_A}  # Beta's credit now resolves to the merged group


def test_raw_sql_writes_without_bump_are_not_detected(db, repo):
    """Documents the gap: only app code paths bump; direct SQL on inputs does not."""
    assert repo.tick() == "published"
    with db.begin() as c:
        c.execute(text("UPDATE recording_durations SET duration_ms=1 WHERE false"))
        c.execute(text("UPDATE artist_countries SET country_code='GB'"))
        c.execute(text("UPDATE release_title_cache SET title='Other'"))
    assert repo.needs_build() is False


def test_source_counters_going_back_do_not_loop(db, repo):
    bump(db)
    assert repo.tick() == "published"
    with db.begin() as c:  # e.g. a restored older database
        c.execute(text("UPDATE data_generation SET ingestion_generation=0"))
    assert repo.needs_build() is False and repo.tick() == "current"
    assert len(gens(db)) == 1
