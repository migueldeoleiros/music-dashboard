"""SQL layer of the song/album merge (migration 0011): commit, separate, undo, partition, grants."""
# ruff: noqa: E501

import random
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "unit"))
import item_merge_reference as ref  # noqa: E402

pytestmark = pytest.mark.integration


def ids(n):
    return sorted(str(uuid.uuid4()) for _ in range(n))


def seed_atom(c, t, atom, plays=1, legacy=None, artist="x"):
    c.execute(
        text(
            """INSERT INTO entity_identity_index(entity_type,key,kind,fold,label,listens,artist_fold)
               VALUES (:t,:a,CASE WHEN left(:a,5)='name:' THEN 'name' ELSE 'mbid' END,lower(:a),:a,:n,:af)"""
        ),
        {"t": t, "a": atom, "n": plays, "af": artist},
    )
    c.execute(
        text(
            """INSERT INTO entity_row_projection(entity_type,atom,legacy_key,auto_key,row_key,
               dominant_occurrences,occurrences) VALUES (:t,:a,:l,:l,:l,:n,:n)"""
        ),
        {"t": t, "a": atom, "l": legacy or atom, "n": plays},
    )


@pytest.fixture
def db(migrated_db):
    with migrated_db.begin() as c:
        c.execute(text("UPDATE entity_search_state SET index_ready=true, projection_ready=true"))
    return migrated_db


def gen(c):
    return c.execute(text("SELECT identity_generation FROM data_generation")).scalar_one()


def commit(c, t, s, g, idem=None, version=None, ok=True, nf="target", imf="target", ov=()):
    version = gen(c) if version is None else version
    return (
        c.execute(
            text(
                "SELECT * FROM public.entity_item_merge_commit(:t,:s,:g,:i,:v,:ok,:nf,:imf,CAST(:o AS bigint[]))"
            ),
            {
                "t": t,
                "s": s,
                "g": g,
                "i": idem or uuid.uuid4(),
                "v": version,
                "ok": ok,
                "nf": nf,
                "imf": imf,
                "o": list(ov),
            },
        )
        .mappings()
        .one()
    )


def err(db, *a, **k):
    with pytest.raises(DBAPIError) as e:
        with db.begin() as c:
            commit(c, *a, **k)
    o = e.value.orig
    return str(o).splitlines()[0], getattr(getattr(o, "diag", None), "message_detail", None)


def separate(c, t, a, b, undo=False):
    return (
        c.execute(
            text("SELECT * FROM public.entity_separate(:t,:a,:b,'because',:u)"),
            {"t": t, "a": a, "b": b, "u": undo},
        )
        .mappings()
        .one()
    )


def rowkeys(db, t):
    with db.connect() as c:
        return dict(
            c.execute(
                text("SELECT atom,row_key FROM entity_row_projection WHERE entity_type=:t"),
                {"t": t},
            ).all()
        )


@pytest.mark.parametrize("t", ["song", "album"])
def test_commit_replay_stale_cycle_roots_and_errors(db, t):
    a, b, c3, dead = ids(4)
    with db.begin() as c:
        for x in (a, b, c3):
            seed_atom(c, t, x)
    idem = uuid.uuid4()
    with db.begin() as c:
        r = commit(c, t, a, b, idem=idem)
    assert (r["replayed"], r["mapping_version"], r["canonical_key"], r["entity_type"]) == (
        False,
        1,
        b,
        t,
    )
    assert r["overridden_separation_ids"] == []
    assert rowkeys(db, t)[a] == b and rowkeys(db, t)[b] == b
    with db.begin() as c:  # replay never bumps, even with a stale version
        r2 = commit(c, t, a, b, idem=idem, version=0)
        assert gen(c) == 1
    assert r2["replayed"] and r2["operation_id"] == r["operation_id"]
    assert err(db, t, a, c3, idem=idem)[0] == "idempotency_conflict"
    assert err(db, t, c3, b, version=0)[0] == "stale_preview"
    assert err(db, t, c3, b, ok=False)[0] == "stale_preview"
    assert err(db, t, b, a)[0] == "cycle"
    assert err(db, t, a, c3) == ("source_not_canonical", b)
    assert err(db, t, c3, a) == ("target_not_canonical", b)
    assert err(db, t, c3, dead)[0] == f"{t}_not_found"
    assert err(db, t, c3, c3)[0] == "invalid_request"
    assert err(db, t, "garbage", c3)[0] == "invalid_request"
    assert err(db, "artist", c3, b)[0] == "invalid_request"
    assert err(db, "genre", c3, b)[0] == "invalid_request"
    assert err(db, t, c3, b, nf="x")[0] == "invalid_request"
    with db.begin() as c:
        u = c.execute(
            text("SELECT * FROM entity_merge_undo(:o,'x')"), {"o": r["operation_id"]}
        ).one()
        assert u.changed and gen(c) == 2
    assert rowkeys(db, t)[a] == a  # undo restores the keys
    with db.begin() as c:  # re-merge creates a new op id
        r3 = commit(c, t, a, b)
    assert r3["operation_id"] != r["operation_id"]


def test_wrong_type_artist_function_and_item_function_do_not_cross(db):
    a, b = ids(2)
    with db.begin() as c:
        seed_atom(c, "song", a)
        seed_atom(c, "song", b)
        c.execute(text("UPDATE entity_search_state SET index_ready=true"))
    with pytest.raises(DBAPIError) as e:  # the artist function never writes a song op
        with db.begin() as c:
            c.execute(
                text("SELECT * FROM public.entity_merge_commit(:s,:t,:i,0,true,'target','target')"),
                {"s": a, "t": b, "i": uuid.uuid4()},
            )
    assert str(e.value.orig).splitlines()[0] in {"artist_not_found", "invalid_request"}
    with db.connect() as c:
        assert c.execute(text("SELECT count(*) FROM entity_merge_ops")).scalar_one() == 0


def test_separation_conflict_override_audit_and_undo_restores(db):
    t = "album"
    a, b, c3 = ids(3)
    with db.begin() as c:
        for x in (a, b, c3):
            seed_atom(c, t, x, plays=5)
        sep = separate(c, t, a, b)
    assert sep["created"] and sep["mapping_version"] == 1
    with db.begin() as c:  # separate is idempotent per unordered pair: no write, no bump
        again = separate(c, t, b, a)
        assert not again["created"] and again["operation_id"] == sep["operation_id"] and gen(c) == 1
    sid = int(sep["operation_id"])
    assert err(db, t, a, b)[0] == "separation_conflict"
    name, detail = err(db, t, a, b, ov=[])
    assert (name, detail) == ("separation_conflict", str(sid))
    with db.begin() as c:
        r = commit(c, t, a, b, ov=[sid, sid])
    assert list(r["overridden_separation_ids"]) == [sid]
    with db.connect() as c:
        links = c.execute(text("SELECT op_id,separation_op_id FROM entity_merge_overrides")).all()
        rules = c.execute(text("SELECT atom_lo,atom_hi FROM entity_separation_rules")).all()
    assert links == [(r["operation_id"], sid)] and rules == [(min(a, b), max(a, b))]
    # I-OVR: a later merge whose group contains the pair needs its own acknowledgement
    assert err(db, t, c3, b)[0] == "separation_conflict"  # I-OVR: group holds a,b
    with db.begin() as c:
        c.execute(text("SELECT * FROM entity_merge_undo(:o,'x')"), {"o": r["operation_id"]})
    with db.connect() as c:
        assert c.execute(text("SELECT count(*) FROM entity_separation_rules")).scalar_one() == 1
    assert rowkeys(db, t)[a] == a  # the separation never stopped being stored
    with db.begin() as c:  # undoing a separation removes its rule row in the same transaction
        c.execute(text("SELECT * FROM entity_merge_undo(:o,'x')"), {"o": sid})
        assert c.execute(text("SELECT count(*) FROM entity_separation_rules")).scalar_one() == 0


def test_override_ids_must_be_active_same_type_separations(db):
    a, b, c3, d = ids(4)
    with db.begin() as c:
        for x in (a, b, c3, d):
            seed_atom(c, "album", x)
            seed_atom(c, "song", x)
        s_song = separate(c, "song", a, b)["operation_id"]
        merge_op = commit(c, "album", c3, d)["operation_id"]
    # a song separation id offered on an album commit, a merge op id, an unknown id
    for bad in (int(s_song), int(merge_op), 999999):
        assert err(db, "album", a, b, ov=[bad])[0] == "invalid_request"
    assert err(db, "album", a, b, ov=[0] * 201)[0] == "invalid_request"


def test_separate_validation_and_live_atoms(db):
    a, b, ghost = ids(3)
    with db.begin() as c:
        seed_atom(c, "song", a)
        seed_atom(c, "song", b)
    for args, code in (
        (("song", a, a), "invalid_request"),
        (("artist", a, b), "invalid_request"),
        (("song", a, 'name:["","t","k"]'), "invalid_request"),
        (("song", a, ghost), "atom_not_found"),
    ):
        with pytest.raises(DBAPIError) as e:
            with db.begin() as c:
                separate(c, *args)
        assert str(e.value.orig).splitlines()[0] == code
    with db.connect() as c:
        assert gen(c) == 0  # failures never bump


def test_separate_over_active_merge_refuses_then_undo_conflicting(db):
    t = "album"
    a, b, c3 = ids(3)
    with db.begin() as c:
        for x in (a, b, c3):
            seed_atom(c, t, x)
        op1 = commit(c, t, a, b)["operation_id"]
        op2 = commit(c, t, b, c3)["operation_id"]
    with pytest.raises(DBAPIError) as e:
        with db.begin() as c:
            separate(c, t, a, c3)
    o = e.value.orig
    assert str(o).splitlines()[0] == "conflicts_with_merges"
    assert o.diag.message_detail == f"{op1},{op2}"
    with db.begin() as c:
        r = separate(c, t, a, c3, undo=True)
    assert list(r["undone_op_ids"]) == [op1, op2]
    with db.connect() as c:
        st = (
            c.execute(text("SELECT status FROM entity_merge_ops WHERE kind='merge'"))
            .scalars()
            .all()
        )
    assert st == ["undone", "undone"]
    # sibling merges off the path stay: merging b into c3 only separates a from c3
    with db.begin() as c:
        op3 = commit(c, t, b, c3)["operation_id"]
        s2 = separate(c, t, a, b)  # a and b are in different groups: no conflict
    assert s2["created"] and not list(s2["undone_op_ids"]) and op3 > op2


def test_mixed_kinds_only_merges_feed_the_graph(db):
    t = "album"
    a, b, c3 = ids(3)
    with db.begin() as c:
        for x in (a, b, c3):
            seed_atom(c, t, x)
        separate(c, t, a, b)
        commit(c, t, a, c3)
    with db.connect() as c:
        m = dict(
            c.execute(
                text(
                    "SELECT member_key,canonical_key FROM entity_effective_map WHERE entity_type=:t"
                ),
                {"t": t},
            ).all()
        )
    assert m == {a: c3, c3: c3}  # the separation endpoints b never become a group member


def test_ineligible_source_and_caps(db):
    t = "song"
    pair = 'name:["daft punk","one more time"]'
    other = ids(1)[0]
    with db.begin() as c:
        seed_atom(c, t, pair)
        seed_atom(c, t, other)
        c.execute(
            text(
                "INSERT INTO entity_bucket_primary VALUES ('song',:b,2,ARRAY['name:daft punk','name:other'])"
            ),
            {"b": pair},
        )
    assert err(db, t, pair, other) == ("source_unavailable", "ambiguous_artist")
    with db.begin() as c:  # canonicalization through the artist map removes the ambiguity
        c.execute(
            text(
                """INSERT INTO entity_merge_ops(entity_type,source_key,target_key,request_digest,created_via,
                   display_name_key,display_image_key,version_at_create)
                   VALUES ('artist','name:daft punk','name:other','\\x00','host','name:other','name:other',0)"""
            )
        )
        c.execute(text("SELECT public.entity_effective_rebuild('artist')"))
        c.execute(text("UPDATE entity_search_state SET projection_ready=true"))
        c.execute(text("UPDATE data_generation SET identity_generation = identity_generation + 1"))
    with db.begin() as c:
        assert commit(c, t, pair, other)["canonical_key"] == other
    with db.begin() as c:  # a stale projection makes the id-less check unavailable, never wrong
        c.execute(
            text("UPDATE entity_search_state SET projection_ready=false WHERE entity_type='song'")
        )
        seed_atom(c, t, 'name:["a","b"]')
    assert err(db, t, 'name:["a","b"]', other)[1] in {"check_unavailable", None}


def test_group_cap_edges_and_depth(db):
    t = "album"
    keys = ids(40)
    with db.begin() as c:
        for x in keys:
            seed_atom(c, t, x)
    with db.begin() as c:
        for i in range(32):  # chain k0 -> ... -> k32: depth 32 is the maximum
            commit(c, t, keys[i], keys[i + 1])
    assert err(db, t, keys[32], keys[33])[0] == "group_too_large"


@pytest.mark.parametrize("seed", range(40))
def test_sql_partition_equals_reference_on_random_inputs(db, seed):
    rnd = random.Random(seed)
    mode = rnd.choice(["id", "key"])
    n = rnd.randint(1, 12)
    t = rnd.choice(["song", "album"])
    if mode == "id":
        atoms = sorted(str(uuid.UUID(int=rnd.getrandbits(128))) for _ in range(n))
        atoms += [f'name:["x","p{i}"]' for i in range(rnd.randint(0, 3))]
        pool = "legacy"
    else:
        atoms = [f'name:["a{i}","t"]' for i in range(n)]
        pool = 'name:["","t","R"]'
    plays = {a: rnd.randint(1, 6) for a in atoms}
    pairs = {
        frozenset(rnd.sample(atoms, 2))
        for _ in range(rnd.randint(0, min(6, len(atoms))))
        if len(atoms) >= 2
    }
    pinned = {a for a in atoms if rnd.random() < 0.15}
    with db.begin() as c:
        c.execute(text("DELETE FROM entity_separation_rules"))
        c.execute(text("DELETE FROM entity_merge_ops"))
        c.execute(text("DELETE FROM entity_row_projection"))
        for p in pairs:
            lo, hi = sorted(p)
            c.execute(
                text("INSERT INTO entity_separation_rules VALUES (:t,:lo,:hi,1)"),
                {"t": t, "lo": lo, "hi": hi},
            )
        for i, a in enumerate(sorted(pinned)):
            c.execute(
                text(
                    """INSERT INTO entity_merge_ops(entity_type,source_key,target_key,request_digest,created_via,
                       display_name_key,display_image_key,version_at_create)
                       VALUES (:t,:s,:k,'\\x00','host','x','x',0)"""
                ),
                {"t": t, "s": a, "k": f"zz-pin-{i}"},
            )
        got = dict(
            c.execute(
                text("SELECT * FROM public.md_item_partition(:t,:m,:a,:p,:k)"),
                {
                    "t": t,
                    "m": mode,
                    "a": list(atoms),
                    "p": [plays[a] for a in atoms],
                    "k": pool,
                },
            ).all()
        )
    want = ref.partition([(a, plays[a]) for a in atoms], pairs, pinned, mode, pool)
    assert got == want, (seed, mode, pinned, pairs)


def test_privilege_matrix(db, api_url):
    from sqlalchemy import create_engine

    api = create_engine(api_url)
    a, b = ids(2)
    with db.begin() as c:
        seed_atom(c, "song", a)
        seed_atom(c, "song", b)
    probes = {
        "entity_separate": "SELECT public.entity_separate('song',:a,:b,'x',false)",
        "entity_merge_undo": "SELECT public.entity_merge_undo(1,'x')",
        "entity_effective_rebuild": "SELECT public.entity_effective_rebuild('song')",
        "entity_effective_repair": "SELECT public.entity_effective_repair('song')",
        "entity_projection_apply": "SELECT public.entity_projection_apply('song')",
        "entity_group_atoms": "SELECT public.entity_group_atoms('song',:a,5)",
    }
    with api.connect() as c:
        for name, sql in probes.items():
            with pytest.raises(DBAPIError) as e:
                c.execute(text(sql), {"a": a, "b": b})
            assert "permission denied" in str(e.value.orig), name
            c.rollback()
        for table in (
            "entity_merge_ops",
            "entity_merge_overrides",
        ):
            with pytest.raises(DBAPIError):
                c.execute(text(f"SELECT 1 FROM {table}"))
            c.rollback()
        for table in ("entity_separation_rules", "entity_row_projection", "entity_bucket_primary"):
            c.execute(text(f"SELECT 1 FROM {table} LIMIT 1"))
            with pytest.raises(DBAPIError):
                c.execute(text(f"DELETE FROM {table}"))
            c.rollback()
        # the commit function is callable but fails read-only without READ WRITE
        with pytest.raises(DBAPIError):
            c.execute(
                text(
                    "SELECT * FROM public.entity_item_merge_commit('song',:a,:b,:i,0,true,'target','target','{}')"
                ),
                {"a": a, "b": b, "i": uuid.uuid4()},
            )
        c.rollback()
    with api.begin() as c:
        c.exec_driver_sql("SET TRANSACTION READ WRITE")
        r = (
            c.execute(
                text(
                    "SELECT * FROM public.entity_item_merge_commit('song',:a,:b,:i,0,true,'target','target','{}')"
                ),
                {"a": a, "b": b, "i": uuid.uuid4()},
            )
            .mappings()
            .one()
        )
    assert r["canonical_key"] == b
    api.dispose()


# ------------------------------------------------------------------ B1: prospective pins


def _pin_scenario(c, t):
    """A anchors X; B is separated from A; X is separated from C (another cluster)."""
    a, b, x, c3 = ids(4)
    seed_atom(c, t, a, 10, legacy=a)
    seed_atom(c, t, b, 5, legacy=a)
    seed_atom(c, t, x, 3, legacy=a)
    seed_atom(c, t, c3, 1, legacy=c3)
    s1 = separate(c, t, a, b)["operation_id"]
    s2 = separate(c, t, x, c3)["operation_id"]
    return a, b, x, c3, s1, s2


@pytest.mark.parametrize("t", ["song", "album"])
def test_new_pin_that_moves_the_anchor_needs_the_prospective_conflict_acknowledged(
    db, admin_url, t
):
    with db.begin() as c:
        a, b, x, c3, s1, s2 = _pin_scenario(c, t)
    assert rowkeys(db, t)[x] == a and rowkeys(db, t)[b] == b  # before: X rides with A
    # the union of the CURRENT groups ({b} + {c3}) holds no separated pair, yet pinning B makes B
    # the anchor of its cluster and pulls X into C's group: X-C must be acknowledged
    with create_engine(
        admin_url
    ).connect() as c:  # READ-ONLY overlay: no write, no lock, no sequence value consumed
        seq = lambda: c.execute(  # noqa: E731
            text(
                "SELECT last_value FROM pg_sequences WHERE sequencename = 'entity_merge_ops_op_id_seq'"
            )
        ).scalar_one()
        tx = c.begin()
        c.exec_driver_sql("SET TRANSACTION READ ONLY")
        v0, s0 = gen(c), seq()
        assert c.execute(
            text("SELECT public.entity_item_merge_overlay(:t,:s,:g)"), {"t": t, "s": b, "g": c3}
        ).scalar_one() == [s2]
        assert (gen(c), seq()) == (v0, s0)
        tx.rollback()
    assert rowkeys(db, t)[x] == a  # the simulation left no trace
    assert err(db, t, b, c3) == ("separation_conflict", str(s2))
    with db.begin() as c:
        r = commit(c, t, b, c3, ov=[s2])
    assert r["overridden_separation_ids"] == [s2]
    assert rowkeys(db, t)[x] == c3 and rowkeys(db, t)[b] == c3


@pytest.mark.parametrize("t", ["song", "album"])
def test_override_mismatch_is_decided_after_replay_and_stale(db, t):
    a, b, c3, d = ids(4)
    with db.begin() as c:
        for x in (a, b, c3, d):
            seed_atom(c, t, x)
    idem = uuid.uuid4()
    with db.begin() as c:
        commit(c, t, a, b, idem=idem)
    with db.begin() as c:  # replay of the committed request wins over a (signature-valid) mismatch
        r = (
            c.execute(
                text(
                    "SELECT * FROM public.entity_item_merge_commit(:t,:s,:g,:i,1,true,'target','target','{}',false)"
                ),
                {"t": t, "s": a, "g": b, "i": idem},
            )
            .mappings()
            .one()
        )
        assert r["replayed"] is True
    with pytest.raises(
        DBAPIError
    ) as e:  # same key, different request: idempotency_conflict, not 400
        with db.begin() as c:
            c.execute(
                text(
                    "SELECT * FROM public.entity_item_merge_commit(:t,:s,:g,:i,1,true,'target','target','{}',false)"
                ),
                {"t": t, "s": c3, "g": d, "i": idem},
            )
    assert str(e.value.orig).splitlines()[0] == "idempotency_conflict"
    for version, want in ((0, "stale_preview"), (1, "invalid_request")):
        with pytest.raises(DBAPIError) as e:
            with db.begin() as c:
                c.execute(
                    text(
                        "SELECT * FROM public.entity_item_merge_commit(:t,:s,:g,:i,:v,true,'target','target','{}',false)"
                    ),
                    {"t": t, "s": c3, "g": d, "i": uuid.uuid4(), "v": version},
                )
        assert str(e.value.orig).splitlines()[0] == want


# ------------------------------------------------------------------ B2: fail closed while not ready


@pytest.mark.parametrize("t", ["song", "album"])
def test_mutations_fail_closed_when_membership_not_ready_after_replay(db, t):
    a, b, c3, d = ids(4)
    with db.begin() as c:
        for x in (a, b, c3, d):
            seed_atom(c, t, x)
    idem = uuid.uuid4()
    with db.begin() as c:
        first = commit(c, t, a, b, idem=idem)
        c.execute(text("UPDATE entity_search_state SET projection_ready=false"))
    with db.begin() as c:  # replay is answered from the stored op, not blocked by readiness
        again = commit(c, t, a, b, idem=idem)
    assert again["replayed"] and again["operation_id"] == first["operation_id"]
    # new item mutations (ID-sourced too) are refused, nothing is written
    assert err(db, t, c3, d)[0] == "search_unavailable"
    with pytest.raises(DBAPIError) as e:
        with db.begin() as c:
            separate(c, t, c3, d)
    assert str(e.value.orig).splitlines()[0] == "search_unavailable"
    with pytest.raises(DBAPIError) as e:
        with db.begin() as c:
            c.execute(
                text("SELECT public.entity_item_merge_overlay(:t,:s,:g)"),
                {"t": t, "s": c3, "g": d},
            )
    assert str(e.value.orig).splitlines()[0] == "search_unavailable"
    with db.connect() as c:
        assert gen(c) == 1
        assert c.execute(text("SELECT count(*) FROM entity_separation_rules")).scalar_one() == 0
    with db.begin() as c:  # once ready again the same request goes through
        c.execute(text("UPDATE entity_search_state SET projection_ready=true"))
        assert commit(c, t, c3, d)["replayed"] is False


@pytest.mark.parametrize("t", ["song", "album"])
def test_undo_fails_closed_when_membership_not_ready_but_replays_already_undone(db, t):
    a, b, c3 = ids(3)
    with db.begin() as c:
        for x in (a, b, c3):
            seed_atom(c, t, x)
        op1 = commit(c, t, a, b)["operation_id"]
        op2 = commit(c, t, c3, b)["operation_id"]
        c.execute(text("SELECT * FROM entity_merge_undo(:o,'x')"), {"o": op1})
        c.execute(text("UPDATE entity_search_state SET projection_ready=false"))
    with db.begin() as c:  # already undone: idempotent answer, no write
        assert (
            c.execute(
                text("SELECT changed FROM entity_merge_undo(:o,'x')"), {"o": op1}
            ).scalar_one()
            is False
        )
    v = None
    with db.connect() as c:
        v = gen(c)
    with pytest.raises(
        DBAPIError
    ) as e:  # a FRESH undo would edit the graph over a stale projection
        with db.begin() as c:
            c.execute(text("SELECT * FROM entity_merge_undo(:o,'x')"), {"o": op2})
    assert str(e.value.orig).splitlines()[0] == "search_unavailable"
    with db.connect() as c:
        assert gen(c) == v
        assert (
            c.execute(
                text("SELECT status FROM entity_merge_ops WHERE op_id=:o"), {"o": op2}
            ).scalar_one()
            == "active"
        )


@pytest.mark.parametrize("t", ["song", "album"])
def test_overlay_equals_the_commit_on_random_worlds(db, admin_url, t):
    """The read-only overlay and the commit's rebuild agree on the conflict set for every pair."""
    rng = random.Random(7)
    pool = ids(15)
    real = create_engine(admin_url)  # db is AUTOCOMMIT: transactions/savepoints need a real engine
    with real.begin() as c:
        for i, x in enumerate(pool):
            seed_atom(c, t, x, plays=rng.randint(1, 20), legacy=pool[(i // 5) * 5])
        sep = []
        for _ in range(12):
            k = rng.randrange(3) * 5
            a, b = rng.sample(pool[k : k + 5], 2)  # same cluster: this is where a separation bites
            try:
                with c.begin_nested():
                    sep.append(separate(c, t, a, b)["operation_id"])
            except DBAPIError:
                pass
    checked = nonempty = 0
    roots = sorted(set(rowkeys(db, t).values()))
    assert len(roots) >= 5
    for _ in range(60):
        a, b = rng.sample(roots, 2)
        with real.connect() as c:
            tx = c.begin()
            c.exec_driver_sql("SET TRANSACTION READ ONLY")
            try:
                ov = c.execute(
                    text("SELECT public.entity_item_merge_overlay(:t,:s,:g)"),
                    {"t": t, "s": a, "g": b},
                ).scalar_one()
            finally:
                tx.rollback()
        with real.connect() as c:
            tx = c.begin()
            try:
                try:
                    r = commit(c, t, a, b, ov=ov)
                except DBAPIError:
                    continue  # cycle / non-canonical / not live: not a conflict question
                assert sorted(r["overridden_separation_ids"]) == sorted(ov), (a, b)
                checked += 1
                nonempty += bool(ov)
            finally:
                tx.rollback()
        if ov:  # and without the acknowledgement the commit refuses
            with real.connect() as c:
                tx = c.begin()
                try:
                    with pytest.raises(DBAPIError):
                        commit(c, t, a, b, ov=[])
                finally:
                    tx.rollback()
    assert checked > 5 and nonempty >= 2
    real.dispose()
