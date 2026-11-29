# ruff: noqa: E501
"""Host tool commands against the disposable database (admin engine = music_writer stand-in)."""

import pytest
from sqlalchemy import text

from music_dashboard.application.identity_search import IdentitySearch
from music_dashboard.infrastructure.persistence import identity_index
from music_dashboard.presentation import artist_merge_tool as tool
from tests.integration.merge_support import TRGM_INDEX, add_listen, merge_ops

pytestmark = pytest.mark.integration


@pytest.fixture
def run(migrated_db, capsys):
    def go(*argv):
        code = tool.main(list(argv), engine=migrated_db)
        out = capsys.readouterr()
        return code, out.out + out.err

    return go


@pytest.fixture
def data(migrated_db):
    with migrated_db.begin() as c:
        for n in ("Alpha", "Beta", "Gamma", "Delta"):
            for _ in range(2):
                add_listen(c, n)
        identity_index.reset_backfill(c)


def test_backfill_is_batched_resumable_and_finishes_last(run, data, migrated_db):
    code, out = run("backfill-index", "--batch-size", "2", "--max-batches", "1")
    assert code == 0 and "Stopped after 1 batch" in out
    with migrated_db.connect() as c:
        assert c.execute(text("SELECT count(*) FROM entity_identity_index")).scalar_one() == 2
        assert not c.execute(
            text("SELECT index_ready FROM entity_search_state WHERE entity_type='artist'")
        ).scalar_one()
    code, out = run("backfill-index", "--batch-size", "2")  # resumes from the cursor
    assert code == 0 and "Index ready" in out
    with migrated_db.connect() as c:
        assert c.execute(text("SELECT count(*) FROM entity_identity_index")).scalar_one() == 4
        assert c.execute(
            text("SELECT index_ready FROM entity_search_state WHERE entity_type='artist'")
        ).scalar_one()
    code, out = run("backfill-index")
    assert code == 0 and "already ready" in out
    code, out = run("backfill-index", "--restart", "--batch-size", "3")
    assert code == 0 and "Index ready" in out


def test_verify_detects_index_and_map_drift_and_rebuild_repairs(run, data, migrated_db):
    run("backfill-index")
    code, out = run("verify")
    assert code == 0 and "verify: ok" in out and "search: mode=prefix" in out
    with migrated_db.begin() as c:
        merge_ops(c, "name:alpha", "name:beta")
        c.execute(text("DELETE FROM entity_effective_map WHERE member_key = 'name:alpha'"))
    code, out = run("verify")
    assert code == 2 and "DRIFT" in out and "missing=1" in out
    code, out = run("rebuild-effective")
    assert code == 0 and "repaired" in out
    code, out = run("rebuild-effective")
    assert code == 0 and "already correct" in out
    assert run("verify")[0] == 0
    with migrated_db.begin() as c:
        c.execute(text("DELETE FROM entity_identity_index WHERE key = 'name:gamma'"))
    code, out = run("verify")
    assert code == 2 and "index differs" in out


def test_list_and_undo(run, data, migrated_db):
    with migrated_db.begin() as c:
        op = merge_ops(c, "name:alpha", "name:beta")["operation_id"]
    code, out = run("list")
    assert code == 0 and "name:alpha -> name:beta" in out and "1 operation" in out
    assert "active" in out
    code, out = run("undo", "--op-id", str(op), "--reason", "oops")
    assert code == 0 and "undone" in out
    code, out = run("undo", "--op-id", str(op))
    assert code == 3 and "already undone" in out
    code, out = run("undo", "--op-id", "999")
    assert code == 1 and "operation_not_found" in out
    assert "undone" in run("list")[1]


def test_enable_search_flow(run, data, migrated_db):
    run("backfill-index")
    code, out = run("enable-search")
    if code != 0 and "pg_trgm" in out:
        pytest.skip("pg_trgm unavailable")
    assert code == 0 and "enabled" in out
    with migrated_db.connect() as c:
        assert c.execute(
            text("SELECT trgm_ready FROM entity_search_state WHERE entity_type='artist'")
        ).scalar_one()
    assert "mode=fuzzy" in run("verify")[1]
    assert run("enable-search")[0] == 0  # idempotent


def test_enable_search_drops_invalid_leftover(run, data, migrated_db):
    run("backfill-index")
    assert run("enable-search")[0] == 0
    with migrated_db.begin() as c:
        c.execute(
            text("UPDATE pg_index SET indisvalid = false WHERE indexrelid = CAST(:n AS regclass)"),
            {"n": f"public.{TRGM_INDEX}"},
        )
    code, out = run("verify")
    assert code == 2 and "INVALID" in out
    code, out = run("enable-search")
    assert code == 0 and "Dropping invalid" in out
    assert run("verify")[0] == 0


def test_enable_search_refuses_without_api_select(run, data, migrated_db):
    run("backfill-index")
    with migrated_db.begin() as c:
        c.execute(text("REVOKE SELECT ON entity_identity_index FROM music_api"))
    try:
        code, out = run("enable-search")
        assert code == 1 and "privileges" in out
        with migrated_db.connect() as c:
            assert not c.execute(
                text("SELECT trgm_ready FROM entity_search_state WHERE entity_type='artist'")
            ).scalar_one()
    finally:
        with migrated_db.begin() as c:
            c.execute(text("GRANT SELECT ON entity_identity_index TO music_api"))


def test_commands_never_print_listen_data(run, data):
    run("backfill-index")
    for argv in (("list",), ("verify",)):
        assert "Alpha" not in run(*argv)[1]


def test_search_unavailable_until_backfill_done(run, data, migrated_db):
    run("backfill-index", "--batch-size", "1", "--max-batches", "2")
    from music_dashboard.application.identity_search import SearchUnavailable

    with pytest.raises(SearchUnavailable):
        IdentitySearch(migrated_db).search("artist", "al")
