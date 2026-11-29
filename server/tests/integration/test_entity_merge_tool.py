# ruff: noqa: E501
"""Generic host tool (song/album/artist) against the disposable database (admin engine = writer stand-in)."""

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from music_dashboard.presentation import entity_merge_tool as tool

pytestmark = pytest.mark.integration

A, B, C = (str(uuid.uuid4()) for _ in range(3))
A, B, C = sorted((A, B, C))


@pytest.fixture
def run(migrated_db, capsys):
    def go(*argv):
        code = tool.main(list(argv), engine=migrated_db)
        out = capsys.readouterr()
        return code, out.out + out.err

    return go


def seed_atom(c, t, atom, plays=1, label=None, artist="daft punk"):
    c.execute(
        text(
            """INSERT INTO entity_identity_index(entity_type,key,kind,fold,label,listens,artist_fold,artist_label,artist_keys,first_at)
               VALUES (:t,:a,CASE WHEN left(:a,5)='name:' THEN 'name' ELSE 'mbid' END,lower(:l),:l,:n,:af,:af,ARRAY[:af],now())"""
        ),
        {"t": t, "a": atom, "l": label or atom[:8], "n": plays, "af": artist},
    )
    c.execute(
        text(
            """INSERT INTO entity_row_projection(entity_type,atom,legacy_key,auto_key,row_key,dominant_occurrences,occurrences)
               VALUES (:t,:a,:a,:a,:a,:n,:n)"""
        ),
        {"t": t, "a": atom, "n": plays},
    )


def insert_op(c, t, kind, s, g, via="editor", overrides=()):
    op = c.execute(
        text(
            """INSERT INTO entity_merge_ops(entity_type,kind,source_key,target_key,request_digest,created_via,
                 display_name_key,display_image_key,version_at_create)
               VALUES (:t,:k,:s,:g,'\\x00',:v,:g,:g,1) RETURNING op_id"""
        ),
        {"t": t, "k": kind, "s": s, "g": g, "v": via},
    ).scalar_one()
    for o in overrides:
        c.execute(text("INSERT INTO entity_merge_overrides VALUES (:o,:s)"), {"o": op, "s": o})
    return op


def rebuild(c, t="album"):
    c.execute(text("SELECT public.entity_effective_rebuild(:t)"), {"t": t})


@pytest.fixture
def db(migrated_db):
    with migrated_db.begin() as c:
        c.execute(text("UPDATE entity_search_state SET index_ready=true, projection_ready=true"))
        for atom in (A, B, C):
            seed_atom(c, "album", atom, plays=3, label=f"Album {atom[:4]}")
    return migrated_db


def gen(db):
    with db.connect() as c:
        return c.execute(text("SELECT identity_generation FROM data_generation")).scalar_one()


def test_separate_list_undo_roundtrip(run, db):
    before = gen(db)
    code, out = run("separate", "--type", "album", A, B, "--reason", "different releases")
    assert (
        code == 0
        and "Created separation op" in out
        and f"identity_generation {before} -> {before + 1}" in out
    )
    code, out = run(
        "separate", "--type", "album", B, A, "--reason", "x"
    )  # idempotent per unordered pair
    assert code == 0 and "already exists" in out and gen(db) == before + 1
    code, out = run("list", "--type", "album", "--kind", "separation")
    assert (
        code == 0
        and "separation" in out
        and f"{A} | {B}" in out
        and "1 operation(s), 0 dormant" in out
    )
    with db.connect() as c:
        assert c.execute(text("SELECT count(*) FROM entity_separation_rules")).scalar_one() == 1
        op = c.execute(
            text("SELECT op_id FROM entity_merge_ops WHERE kind='separation'")
        ).scalar_one()
    code, out = run("undo", str(op), "--reason", "mistake")
    assert code == 0 and f"Undone op {op} (separation). Rules rebuilt." in out
    with db.connect() as c:
        assert c.execute(text("SELECT count(*) FROM entity_separation_rules")).scalar_one() == 0
    code, out = run("undo", str(op))
    assert code == 3 and "already undone" in out
    assert run("undo", "9999")[0] == 1
    assert run("list", "--type", "album", "--status", "undone")[1].count("separation") >= 1


def test_separate_atom_not_found_and_usage(run, db):
    code, out = run("separate", "--type", "album", A, str(uuid.uuid4()), "--reason", "r")
    assert code == 5 and "atom_not_found" in out
    assert run("separate", "--type", "album", A, A, "--reason", "r")[0] == 1
    with db.begin() as c:
        c.execute(text("UPDATE entity_identity_index SET listens = 0 WHERE key = :k"), {"k": B})
    assert run("separate", "--type", "album", A, B, "--reason", "r")[0] == 5
    with pytest.raises(SystemExit) as e:
        run("separate", "--type", "artist", A, B, "--reason", "r")
    assert e.value.code == 2


def test_separation_conflicts_with_manual_merge_and_undo_conflicting(run, db):
    with db.begin() as c:
        op1 = insert_op(c, "album", "merge", A, B)
        op2 = insert_op(c, "album", "merge", C, B)  # C and A on separate branches of one tree
        rebuild(c)
    code, out = run("separate", "--type", "album", A, C, "--reason", "r")
    assert code == 4 and f"op {op1} " in out and f"op {op2} " in out and "--undo-conflicting" in out
    with db.connect() as c:
        assert (
            c.execute(
                text("SELECT count(*) FROM entity_merge_ops WHERE kind='separation'")
            ).scalar_one()
            == 0
        )
        assert (
            c.execute(
                text("SELECT count(*) FROM entity_merge_ops WHERE status='active'")
            ).scalar_one()
            == 2
        )
    code, out = run("separate", "--type", "album", A, C, "--reason", "r", "--undo-conflicting")
    assert code == 0 and f"{op1}" in out and f"{op2}" in out and "Created separation op" in out
    with db.connect() as c:
        assert (
            c.execute(
                text("SELECT count(*) FROM entity_effective_map WHERE entity_type='album'")
            ).scalar_one()
            == 0
        )
        assert c.execute(text("SELECT count(*) FROM entity_separation_rules")).scalar_one() == 1


def test_separation_wins_over_manual_merge_projection_and_undo_restores(run, db):
    code, _ = run("separate", "--type", "album", A, B, "--reason", "r")
    assert code == 0
    with db.begin() as c:  # manual merge of two separated atoms (unacknowledged => violation)
        insert_op(c, "album", "merge", A, B)
        rebuild(c)
    code, out = run("verify", "--type", "album", "--separations")
    assert code == 2 and "I-OVR: violation op" in out
    with db.connect() as c:
        merge = c.execute(
            text("SELECT op_id FROM entity_merge_ops WHERE kind='merge'")
        ).scalar_one()
        sep = c.execute(
            text("SELECT op_id FROM entity_merge_ops WHERE kind='separation'")
        ).scalar_one()
    assert f"(separations {sep})" in out and f"op {merge}" in out
    code, out = run("list", "--type", "album", "--kind", "merge")
    assert f"violation={sep}" in out
    # acknowledging the separation clears the violation
    with db.begin() as c:
        c.execute(text("INSERT INTO entity_merge_overrides VALUES (:o,:s)"), {"o": merge, "s": sep})
    code, out = run("verify", "--type", "album", "--separations")
    assert code == 0 and "every active merge acknowledges" in out
    assert f"overrides={sep}" in run("list", "--type", "album", "--kind", "merge")[1]
    # undoing the merge leaves the separation in force
    assert run("undo", str(merge))[0] == 0
    with db.connect() as c:
        assert c.execute(text("SELECT count(*) FROM entity_separation_rules")).scalar_one() == 1
    assert run("verify", "--type", "album", "--separations")[0] == 0


def test_dormant_listing_and_verify_report(run, db):
    ghost = 'name:["daft punk","homework"]'
    with db.begin() as c:
        op = insert_op(c, "album", "merge", ghost, B)
        rebuild(c)
    code, out = run("list", "--type", "album", "--dormant")
    assert code == 0 and str(op) in out and "dormant" in out and "1 operation(s), 1 dormant" in out
    assert "0 operation(s)" in run("list", "--type", "song", "--dormant")[1]
    code, out = run("verify", "--type", "album")
    assert code == 0 and f"dormant: 1 op ({op}: source key not live)" in out
    assert (
        "effective map: 2 rows, no drift" in out and "separation rules: 0 rule(s), no drift" in out
    )


def test_verify_detects_map_and_rules_drift_and_rebuild_repairs(run, db):
    run("separate", "--type", "album", A, B, "--reason", "r")
    with db.begin() as c:
        insert_op(c, "album", "merge", A, C)
        rebuild(c)
    assert run("verify", "--type", "album", "--separations")[0] == 0
    with db.begin() as c:
        c.execute(text("DELETE FROM entity_separation_rules"))
        c.execute(text("DELETE FROM entity_effective_map WHERE member_key = :k"), {"k": A})
    code, out = run("verify", "--type", "album")
    assert (
        code == 2
        and "separation rules: 0 rule(s), DRIFT missing=1" in out
        and "effective map" in out
        and "DRIFT missing=1" in out
    )
    before = gen(db)
    code, out = run("rebuild-effective", "--type", "album")
    assert code == 0 and "drift repaired" in out and gen(db) == before + 1
    code, out = run("rebuild-effective", "--type", "album")
    assert code == 0 and "already correct" in out and gen(db) == before + 1
    assert run("verify", "--type", "album", "--separations")[0] == 0


def test_find_and_show(run, db):
    with db.begin() as c:
        insert_op(c, "album", "merge", A, B)
        rebuild(c)
    code, out = run("find", "--type", "album", "album", "--artist", "daft punk")
    assert code == 0 and A in out and "3 atom(s)" in out
    assert "0 atom(s)" in run("find", "--type", "album", "album", "--artist", "nobody")[1]
    code, out = run("show", "--type", "album", A)
    assert code == 0 and f"row key: {B}" in out and "ops: 1" in out and "dormant: no" in out
    assert run("show", "--type", "album", str(uuid.uuid4()))[0] == 5
    with db.begin() as c:
        c.execute(
            text("UPDATE entity_search_state SET index_ready=false WHERE entity_type='album'")
        )
    assert run("find", "--type", "album", "album")[0] == 1


def test_refresh_projection_and_backfill_adapter(run, db, monkeypatch):
    with db.begin() as c:
        c.execute(
            text("UPDATE entity_search_state SET projection_ready=false WHERE entity_type='album'")
        )
    calls = []
    monkeypatch.setattr(tool, "_projection_refresh", lambda c, t: calls.append(t))
    code, out = run("refresh-projection", "--type", "album")
    assert code == 0 and calls == ["album"] and "projection_ready" in out
    with db.connect() as c:
        assert c.execute(
            text("SELECT projection_ready FROM entity_search_state WHERE entity_type='album'")
        ).scalar_one()

    def boom(c, t):
        raise RuntimeError("item_projection missing")

    monkeypatch.setattr(tool, "_projection_refresh", boom)
    assert run("refresh-projection", "--type", "album")[0] == 1
    # backfill adapter: already-ready short-circuit works without the index module supporting types
    assert "already ready" in run("backfill-index", "--type", "album")[1]


def test_artist_type_delegates(run, db):
    code, out = run("verify", "--type", "artist")
    assert "effective map: missing=0 extra=0" in out
    code, out = run("rebuild-effective", "--type", "artist")
    assert code == 0 and "already correct" in out


def test_host_only_privileges(db, api_url):
    from sqlalchemy import create_engine

    api = create_engine(api_url)
    try:
        for sql in (
            "SELECT * FROM public.entity_separate('album', :a, :b, 'r', false)",
            "SELECT * FROM public.entity_merge_undo(1, 'r')",
            "SELECT public.entity_projection_apply('album')",
            "SELECT * FROM public.entity_effective_repair('album')",
        ):
            with pytest.raises(DBAPIError) as e:
                with api.begin() as c:
                    c.execute(text(sql), {"a": A, "b": B} if ":a" in sql else {})
            assert "permission denied" in str(e.value)
    finally:
        api.dispose()
