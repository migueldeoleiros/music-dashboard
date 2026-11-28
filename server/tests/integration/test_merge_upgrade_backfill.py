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
        assert not c.execute(text("SELECT index_ready FROM entity_search_state")).scalar_one()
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
        assert c.execute(text("SELECT index_ready FROM entity_search_state")).scalar_one()
        assert sum(identity_index.verify(c).values()) == 0
    assert tool.main(["verify"], engine=fresh_db) == 0
