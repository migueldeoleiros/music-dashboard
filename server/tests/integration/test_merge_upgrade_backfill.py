"""Upgrade a populated 0009 database to 0010, then run an interrupted, resumed backfill while
ordinary listens keep arriving; the index must end exactly equal to a full recompute."""

import pytest
from alembic import command
from sqlalchemy import text

from music_dashboard.infrastructure.persistence import identity_index
from music_dashboard.presentation import artist_merge_tool as tool
from tests.integration.conftest import alembic_cfg
from tests.integration.merge_support import add_listen

pytestmark = pytest.mark.integration


def test_upgraded_volume_interrupted_backfill_with_concurrent_writes(fresh_db, admin_url):
    cfg = alembic_cfg(admin_url)
    command.upgrade(cfg, "0009")
    with fresh_db.begin() as c:  # pre-existing history, written before 0010 exists
        for i in range(40):
            add_listen(c, f"Artist {i % 15}", album=f"Album {i % 7}")
    command.upgrade(cfg, "head")
    with fresh_db.connect() as c:
        assert not c.execute(
            text("SELECT index_ready FROM entity_search_state WHERE entity_type='artist'")
        ).scalar_one()
        assert c.execute(text("SELECT count(*) FROM entity_effective_map")).scalar_one() == 0
    assert (
        tool.main(["backfill-index", "--batch-size", "4", "--max-batches", "2"], engine=fresh_db)
        == 0
    )
    with fresh_db.begin() as c:  # new listens while the backfill is interrupted (sync path)
        ids = [add_listen(c, f"Artist {i % 4}", album="Late") for i in range(6)]
        ids.append(add_listen(c, "Brand new artist"))
        identity_index.add(c, "SELECT unnest(CAST(:ids AS bigint[]))", {"ids": ids})
    assert tool.main(["backfill-index", "--batch-size", "5"], engine=fresh_db) == 0
    with fresh_db.begin() as c:
        assert c.execute(
            text("SELECT index_ready FROM entity_search_state WHERE entity_type='artist'")
        ).scalar_one()
        assert sum(identity_index.verify(c).values()) == 0
    assert tool.main(["verify"], engine=fresh_db) == 0


def test_delta_writers_are_serialized_so_key_swaps_cannot_deadlock(migrated_db):
    import sqlalchemy

    engine = migrated_db.execution_options(isolation_level="READ COMMITTED")  # not AUTOCOMMIT
    first = engine.connect()
    second = engine.connect()
    try:
        t1 = first.begin()
        identity_index.lock_shared(first)
        t2 = second.begin()
        second.execute(text("SET LOCAL lock_timeout = '300ms'"))
        with pytest.raises(sqlalchemy.exc.OperationalError):  # waits instead of interleaving
            identity_index.lock_shared(second)
        t2.rollback()
        t1.rollback()
    finally:
        first.close()
        second.close()


def test_downgrade_preserves_ops_in_archive_and_fails_closed_on_existing_archive(
    fresh_db, admin_url
):
    cfg = alembic_cfg(admin_url)
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0010")  # 0011 has its own downgrade tests
    with fresh_db.begin() as c:
        c.execute(
            text(
                "INSERT INTO entity_merge_ops(entity_type, source_key, target_key,"
                " idempotency_key, request_digest, status, created_via, display_name_key,"
                " display_image_key, version_at_create) VALUES ('artist','name:a','name:b',"
                "gen_random_uuid(),'d','active','host','name:b','name:b',1)"
            )
        )
    # An archive from an earlier downgrade must never be overwritten: fail closed, change nothing.
    with fresh_db.begin() as c:
        c.execute(text("CREATE TABLE entity_merge_ops_archive AS SELECT 1 AS keep_me"))
    with pytest.raises(Exception, match="already exists"):
        command.downgrade(cfg, "0009")
    with fresh_db.connect() as c:
        assert c.execute(text("SELECT keep_me FROM entity_merge_ops_archive")).scalar_one() == 1
        assert c.execute(text("SELECT count(*) FROM entity_merge_ops")).scalar_one() == 1
        assert c.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0010"
    with fresh_db.begin() as c:
        c.execute(text("DROP TABLE entity_merge_ops_archive"))
    command.downgrade(cfg, "0009")
    with fresh_db.connect() as c:
        assert c.execute(text("SELECT count(*) FROM entity_merge_ops_archive")).scalar_one() == 1


def _seed_item_ops(fresh_db):
    from tests.integration.test_item_merge_sql import commit, ids, seed_atom, separate

    a, b, c3 = ids(3)
    with fresh_db.begin() as c:
        c.execute(text("UPDATE entity_search_state SET index_ready=true, projection_ready=true"))
        for x in (a, b, c3):
            seed_atom(c, "song", x, plays=3)
        sep = int(separate(c, "song", a, b)["operation_id"])
        merged = commit(c, "song", a, b, ov=[sep])
        second = commit(c, "song", c3, b, ov=[sep])  # I-OVR: the group holds the pair
    return sep, int(merged["operation_id"]), int(second["operation_id"])


def test_0011_downgrade_archives_item_ops_and_override_links(fresh_db, admin_url):
    cfg = alembic_cfg(admin_url)
    command.upgrade(cfg, "head")
    sep, merged, second = _seed_item_ops(fresh_db)
    command.downgrade(cfg, "0010")
    with fresh_db.connect() as c:
        assert c.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0010"
        archived = {
            r[0]: r[1]
            for r in c.execute(
                text("SELECT op_id, kind FROM entity_merge_ops_archive_0011 ORDER BY op_id")
            )
        }
        assert archived[sep] == "separation" and archived[merged] == "merge" and len(archived) == 3
        assert archived[second] == "merge"
        assert c.execute(
            text("SELECT op_id, separation_op_id FROM entity_merge_overrides_archive ORDER BY 1")
        ).all() == [(merged, sep), (second, sep)]
        assert c.execute(text("SELECT count(*) FROM entity_merge_ops")).scalar_one() == 0
        # the artist-level 0010 archive name stays free for the next downgrade step
        assert c.execute(text("SELECT to_regclass('entity_merge_ops_archive')")).scalar() is None
        assert not c.execute(
            text("SELECT has_table_privilege('music_api','entity_merge_ops_archive_0011','SELECT')")
        ).scalar_one()


@pytest.mark.parametrize(
    "existing", ["entity_merge_ops_archive_0011", "entity_merge_overrides_archive"]
)
def test_0011_downgrade_fails_closed_when_an_archive_exists(fresh_db, admin_url, existing):
    cfg = alembic_cfg(admin_url)
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0011")  # later revisions; a failing downgrade rolls the whole run back
    _seed_item_ops(fresh_db)
    with fresh_db.begin() as c:
        c.execute(text(f"CREATE TABLE {existing} AS SELECT 1 AS keep_me"))
    with pytest.raises(Exception, match="already exists"):
        command.downgrade(cfg, "0010")
    with fresh_db.connect() as c:
        assert c.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0011"
        assert c.execute(text(f"SELECT keep_me FROM {existing}")).scalar_one() == 1
        assert c.execute(text("SELECT count(*) FROM entity_merge_ops")).scalar_one() == 3
    with fresh_db.begin() as c:
        c.execute(text(f"DROP TABLE {existing}"))
    command.downgrade(cfg, "0010")  # deliberate cleanup unblocks it
