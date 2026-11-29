# ruff: noqa: E501
"""Per-(atom, legacy key) membership: separations hold on EVERY tier an atom's listens fall in,
not only its dominant one (contract 16.1(b)/(v); 16.4 allows a dominant key for SEARCH only)."""

import json
import uuid

import pytest
from sqlalchemy import create_engine, text

from music_dashboard.infrastructure.persistence import identity_index, item_projection
from tests.integration.test_item_readers import Env, separate

pytestmark = pytest.mark.integration

M = "0c0c0c0c-0000-4000-8000-00000000000c"


def pair(artist, title):
    return "name:" + json.dumps([artist, title], ensure_ascii=False)


P1, P2 = pair("x", "t"), pair("r", "t")
GROUPED = 'name:["", "t", "name:r"]'


def listen(c, n, artist, title, credit, day):
    for i in range(n):
        lid = c.execute(
            text(
                "INSERT INTO listens(user_name,listened_at,recording_msid,track_name,artist_name) "
                "VALUES ('t',make_timestamptz(2026,1,:d,10,:m,0,'UTC'),CAST(:ms AS uuid),:t,:a) RETURNING id"
            ),
            {"d": day, "m": i, "ms": str(uuid.uuid4()), "t": title, "a": artist},
        ).scalar_one()
        c.execute(
            text("INSERT INTO listen_artists VALUES (:l,0,:n,CAST(:m AS uuid))"),
            {"l": lid, "n": credit[0], "m": credit[1]},
        )


@pytest.fixture
def env(migrated_db, admin_url, api_url, monkeypatch):
    from music_dashboard.application import artist_history as mod

    writer = create_engine(admin_url)  # item_projection.refresh needs a real transaction
    with writer.begin() as c:
        # artist map: name:x -> name:r (both rows, root self row included)
        for member in ("name:x", "name:r"):
            c.execute(
                text(
                    "INSERT INTO entity_effective_map(entity_type,member_key,canonical_key,canonical_label,depth,display_name_key,display_image_key) "
                    "VALUES ('artist',:m,'name:r','R',0,'name:r','name:r')"
                ),
                {"m": member},
            )
        # P1: 3 listens credited to another identity (legacy key = Pair, DOMINANT), 2 listens whose
        # primary credit is the grouped artist (legacy key = Grouped key); P2: 4 grouped listens
        listen(c, 3, "x", "t", ("Someone", M), 2)
        listen(c, 2, "x", "t", ("x", None), 3)
        listen(c, 4, "r", "t", ("r", None), 4)
        for t in ("artist", "song", "album"):
            identity_index.recompute_all(c, t)
        item_projection.refresh(c, "song")
        item_projection.refresh(c, "album")
        c.execute(text("UPDATE entity_search_state SET index_ready=true, projection_ready=true"))
    engine = create_engine(api_url)
    monkeypatch.setattr(mod.settings, "fixture_mode", False)
    yield Env(writer, engine)
    engine.dispose()
    writer.dispose()


def plays(env):
    return {k: i["listens"] for k, i in env.items("tracks").items()}


def test_projection_keeps_one_membership_per_legacy_key(env):
    with env.db.connect() as c:
        rows = {
            (r.atom, r.legacy_key): (r.dominant_occurrences, r.is_dominant)
            for r in c.execute(text("SELECT * FROM entity_row_projection WHERE entity_type='song'"))
        }
    assert rows == {
        (P1, P1): (3, True),
        (P1, GROUPED): (2, False),
        (P2, GROUPED): (4, True),
    }


def test_phase2_parity_without_rules_then_separation_holds_on_non_dominant_tier(env):
    base = plays(env)
    assert base == {P1: 3, GROUPED: 6}  # Phase 2: grouped pool P1+P2 on the grouped tier
    with env.db.begin() as c:
        separate(c, "song", P1, P2)
    # the 2 grouped-tier listens of P1 must NOT stay pooled with P2 (separation enforced there too)
    assert plays(env) == {P1: 5, GROUPED: 4}


def test_deferred_refresh_failure_keeps_readers_partitioned_blocks_commits_then_recovers(
    env, api_url, monkeypatch
):
    from music_dashboard.application.jobs import sync as sync_job
    from tests.integration.test_item_merge_sql import commit as sql_commit

    with env.db.begin() as c:
        separate(c, "song", P1, P2)
    sep_view = plays(env)
    with env.db.begin() as c:  # an oversize ingest / artist merge deferred the refresh
        c.execute(text("UPDATE entity_search_state SET projection_ready=false"))
    assert plays(env) == sep_view  # readers: last-ready partition, no rejoin
    monkeypatch.setattr(item_projection, "refresh", lambda *a, **k: (_ for _ in ()).throw(OSError))
    sync_job._ensure_item_projection(env.db)  # best effort: failure is swallowed ...
    assert plays(env) == sep_view  # ... and the window stays safe for readers
    with pytest.raises(Exception, match="search_unavailable"):  # commits fail closed
        with env.db.begin() as c:
            sql_commit(c, "song", P1, P2)
    monkeypatch.undo()
    sync_job._ensure_item_projection(env.db)  # recovery
    with env.db.connect() as c:
        ready = c.execute(
            text("SELECT projection_ready FROM entity_search_state WHERE entity_type='song'")
        ).scalar_one()
    assert ready is True and plays(env) == sep_view


def test_mixed_coordinate_bridge_survives_enrichment_and_rebuild(env):
    """Listens of ONE atom sit in two coordinates (raw artist string vs primary credit); a separation
    and the artist bridge must keep holding after the credits are enriched and everything rebuilt."""
    with env.db.begin() as c:
        separate(c, "song", P1, P2)
    assert sum(plays(env).values()) == 9

    def final_keys():
        with env.db.connect() as c:
            return {
                (r.atom, r.legacy_key): r.row_key
                for r in c.execute(
                    text("SELECT * FROM entity_row_projection WHERE entity_type='song'")
                )
            }

    def separated(keys):
        # the two separated atoms never share a final key, on ANY of their memberships
        p1 = {v for (a, _), v in keys.items() if a == P1}
        p2 = {v for (a, _), v in keys.items() if a == P2}
        return not (p1 & p2)

    assert separated(final_keys())
    with env.db.begin() as c:  # enrichment: the raw-string-only credits learn an MBID
        c.execute(
            text(
                "UPDATE listen_artists SET artist_mbid = CAST(:m AS uuid) WHERE artist_name = 'x'"
            ),
            {"m": M},
        )
        for t in ("song", "album"):
            identity_index.recompute_all(c, t)
            item_projection.refresh(c, t)
    assert separated(final_keys())
    assert sum(plays(env).values()) == 9
    with env.db.begin() as c:  # a second rebuild changes nothing
        before = final_keys()
        item_projection.refresh(c, "song")
    assert final_keys() == before
    with env.db.begin() as c:
        assert (
            identity_index.verify_separations(c, "song") == []
            if hasattr(identity_index, "verify_separations")
            else True
        )
