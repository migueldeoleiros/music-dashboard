"""SQL layer of the entity merge (migration 0010): commit/undo/replay/errors/map/grants."""
# ruff: noqa: E501

import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

from music_dashboard.infrastructure.persistence import identity_index

pytestmark = pytest.mark.integration

A, B, C = (str(uuid.uuid4()) for _ in range(3))


def add(c, name, mbid=None, at="2026-01-01T00:00:00Z", n=1):
    for _ in range(n):
        lid = c.execute(
            text("""INSERT INTO listens(user_name,listened_at,recording_msid,track_name,artist_name,release_name)
                    VALUES ('t',CAST(:at AS timestamptz),CAST(:m AS uuid),'t',:n,'al') RETURNING id"""),
            {"at": at, "m": str(uuid.uuid4()), "n": name},
        ).scalar_one()
        c.execute(
            text("INSERT INTO listen_artists VALUES (:l,0,:n,CAST(:m AS uuid))"),
            {"l": lid, "n": name, "m": mbid},
        )


@pytest.fixture
def db(migrated_db):
    with migrated_db.begin() as c:
        add(c, "Alpha", A)
        add(c, "alpha", None)
        add(c, "Gamma", C)
        identity_index.recompute_all(c)
    return migrated_db


def commit(c, s, t, idem=None, version=None, ok=True, nf="target", imf="target"):
    idem = idem or uuid.uuid4()
    if version is None:
        version = c.execute(text("SELECT identity_generation FROM data_generation")).scalar_one()
    return (
        c.execute(
            text("SELECT * FROM public.entity_merge_commit(:s,:t,:i,:v,:ok,:nf,:imf)"),
            {"s": s, "t": t, "i": idem, "v": version, "ok": ok, "nf": nf, "imf": imf},
        )
        .mappings()
        .one()
    )


def err(db, *a, **k):
    with pytest.raises(DBAPIError) as e:
        with db.begin() as c:
            commit(c, *a, **k)
    return str(e.value.orig).splitlines()[0]


def map_rows(db):
    with db.connect() as c:
        return {
            r.member_key: (r.canonical_key, r.canonical_label)
            for r in c.execute(text("SELECT * FROM entity_effective_map"))
        }


@pytest.mark.parametrize("ready", [True, False])
def test_commit_undo_replay_and_errors(db, ready):
    with db.begin() as c:
        c.execute(text("UPDATE entity_search_state SET index_ready=:r"), {"r": ready})
    idem = uuid.uuid4()
    with db.begin() as c:
        r = commit(c, "name:alpha", A, idem=idem)
    assert (r["replayed"], r["mapping_version"], r["canonical_key"]) == (False, 1, A)
    assert map_rows(db)["name:alpha"][0] == A and map_rows(db)[A][0] == A
    with db.begin() as c:  # replay never bumps, even with stale version
        r2 = commit(c, "name:alpha", A, idem=idem, version=0)
    assert r2["replayed"] and r2["operation_id"] == r["operation_id"]
    assert err(db, "name:alpha", C, idem=idem) == "idempotency_conflict"
    assert err(db, "name:gamma", A, version=0) == "artist_not_found"
    assert err(db, C, A, version=0) == "stale_preview"
    assert err(db, A, "name:alpha") == "cycle"
    assert err(db, "name:alpha", C) == "source_not_canonical"
    assert err(db, C, "name:alpha") == "target_not_canonical"
    assert err(db, C, str(uuid.uuid4())) == "artist_not_found"
    assert err(db, C, C) == "invalid_request"
    with db.begin() as c:
        c.execute(text("SELECT * FROM entity_merge_undo(:o,'x')"), {"o": r["operation_id"]})
        v = c.execute(text("SELECT identity_generation FROM data_generation")).scalar_one()
    assert v == 2 and map_rows(db) == {}
    with db.begin() as c:
        u = c.execute(
            text("SELECT * FROM entity_merge_undo(:o,NULL)"), {"o": r["operation_id"]}
        ).one()
    assert u.changed is False
    with db.begin() as c:  # replay after undo keeps status undone
        r3 = commit(c, "name:alpha", A, idem=idem, version=0)
    assert r3["status"] == "undone" and r3["replayed"]


def test_display_holders_and_chain(db):
    with db.begin() as c:
        add(c, "Delta", None)
        identity_index.recompute_all(c)
    with db.begin() as c:
        commit(c, "name:alpha", A, nf="source")
    with db.begin() as c:
        r = commit(c, C, A, nf="target")  # target preserves current holder name:alpha
    assert r["display_name_key"] == "name:alpha"
    m = map_rows(db)
    assert m[C][0] == A and m[A][1] == "alpha"
    with db.begin() as c:
        r = commit(c, "name:delta", A, nf="source", imf="source")
    assert r["display_name_key"] == "name:delta" and r["display_image_key"] == "name:delta"


def test_repair_noop_and_detects_drift(db):
    with db.begin() as c:
        commit(c, "name:alpha", A)
    with db.begin() as c:
        assert (
            c.execute(text("SELECT changed FROM entity_effective_repair('artist')")).scalar_one()
            is False
        )
        c.execute(text("DELETE FROM entity_effective_map WHERE member_key='name:alpha'"))
    with db.begin() as c:
        assert (
            c.execute(text("SELECT changed FROM entity_effective_repair('artist')")).scalar_one()
            is True
        )
    assert "name:alpha" in map_rows(db)


def test_api_role_grants(db, api_url):
    api = create_engine(api_url)
    with api.begin() as c:
        c.execute(text("SET TRANSACTION READ WRITE"))
        r = commit(c, "name:alpha", A)
    assert r["canonical_key"] == A
    denied = [
        "SELECT * FROM entity_merge_undo(1,'x')",
        "SELECT * FROM entity_effective_repair('artist')",
        "SELECT entity_effective_rebuild('artist')",
        "SELECT entity_key_live('artist','x')",
        "SELECT * FROM entity_merge_ops",
        "INSERT INTO entity_effective_map VALUES ('artist','x','y','z',NULL,1,'x','x')",
        "UPDATE data_generation SET identity_generation = 99",
    ]
    for sql in denied:
        with pytest.raises(DBAPIError) as e:
            with api.begin() as c:
                c.execute(text("SET TRANSACTION READ WRITE"))
                c.execute(text(sql))
        assert "permission denied" in str(e.value.orig), sql
    with api.connect() as c:
        for t in (
            "entity_effective_map",
            "entity_identity_index",
            "entity_identity_words",
            "entity_search_state",
        ):
            c.execute(text(f"SELECT 1 FROM {t} LIMIT 1"))
    api.dispose()


def _index(db):
    with db.connect() as c:
        return {
            r.key: r.listens
            for r in c.execute(text("SELECT key, listens FROM entity_identity_index"))
        }


def test_index_parity_and_delta(migrated_db):
    with migrated_db.begin() as c:
        add(c, "Alpha", A, n=2)
        add(c, "Zed", None)
        c.execute(
            text(
                "INSERT INTO listens(user_name,listened_at,recording_msid,track_name,artist_name,release_name) "
                "VALUES ('t','2026-01-01',gen_random_uuid(),'t','Solo Credit-less','x')"
            )
        )
        identity_index.recompute_all(c)
        assert identity_index.verify(c) == {"missing": 0, "mismatched": 0, "extra": 0}
    assert _index(migrated_db) == {A: 2, "name:zed": 1, "name:solo credit-less": 1}
    with migrated_db.begin() as c:
        ids = "SELECT id FROM listens WHERE artist_name = 'Alpha'"
        identity_index.subtract(c, ids)
        c.execute(text("DELETE FROM listens WHERE artist_name = 'Alpha'"))
        identity_index.subtract(c, "SELECT id FROM listens WHERE artist_name = 'Zed'")
        identity_index.add(c, "SELECT id FROM listens WHERE artist_name = 'Zed'")
        assert identity_index.finish_backfill(c) == {"missing": 0, "mismatched": 0, "extra": 0}
    assert _index(migrated_db)[A] == 0 and _index(migrated_db)["name:zed"] == 1
    with migrated_db.connect() as c:
        assert (
            c.execute(
                text("SELECT index_ready FROM entity_search_state WHERE entity_type='artist'")
            ).scalar_one()
            is True
        )


def test_deep_chain_beyond_64_levels_commits_and_resolves_to_one_root(migrated_db):
    """Chain n0->n1->...->n69: the walk must reach the root (old cap 64 raised graph_invalid)."""
    names = [f"chain {i:02d}" for i in range(70)]
    with migrated_db.begin() as c:
        for n in names:
            add(c, n)
        identity_index.recompute_all(c)
    for source, target in zip(names, names[1:], strict=False):
        with migrated_db.begin() as c:
            commit(c, f"name:{source}", f"name:{target}")
    rows = map_rows(migrated_db)
    root = f"name:{names[-1]}"
    assert len(rows) == 70  # 69 members + the root itself
    assert {canonical for canonical, _ in rows.values()} == {root}
    with migrated_db.connect() as c:
        depth = c.execute(
            text("SELECT depth FROM entity_effective_map WHERE member_key = :k"),
            {"k": f"name:{names[0]}"},
        ).scalar_one()
        assert depth == 69
        assert (
            c.execute(text("SELECT changed FROM entity_effective_repair('artist')")).scalar_one()
            is False
        )


def test_opposite_commits_a_to_b_and_b_to_a_serialize_without_deadlock(db):
    """Two sessions commit A->B and B->A at once (same preview version). Exactly one wins, the
    other fails with a typed error, the map stays acyclic and nothing deadlocks."""
    import threading

    key_a, key_b = A, "name:alpha"
    with db.connect() as c:
        version = c.execute(text("SELECT identity_generation FROM data_generation")).scalar_one()
    outcome: dict[str, object] = {}
    started = threading.Event()

    def run(label, source, target, hold):
        try:
            with db.begin() as c:
                c.execute(text("SET LOCAL lock_timeout = '10s'"))
                commit(c, source, target, version=version)
                started.set()
                if hold:
                    c.execute(text("SELECT pg_sleep(0.8)"))  # keep the lock while the peer queues
            outcome[label] = "ok"
        except DBAPIError as e:
            outcome[label] = str(e.orig).splitlines()[0]

    first = threading.Thread(target=run, args=("ab", key_a, key_b, True))
    second = threading.Thread(target=run, args=("ba", key_b, key_a, False))
    first.start()
    started.wait(5)
    second.start()
    first.join(20)
    second.join(20)
    assert not first.is_alive() and not second.is_alive(), "deadlock"
    assert sorted(v == "ok" for v in outcome.values()) == [False, True], outcome
    loser = next(v for v in outcome.values() if v != "ok")
    assert str(loser) in {"stale_preview", "cycle", "source_not_canonical", "target_not_canonical"}
    rows = map_rows(db)
    assert len(rows) == 2 and len({canonical for canonical, _ in rows.values()}) == 1
    with db.connect() as c:
        assert (
            c.execute(text("SELECT changed FROM entity_effective_repair('artist')")).scalar_one()
            is False
        )
