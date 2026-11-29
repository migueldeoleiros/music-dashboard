# ruff: noqa: E501
"""Song/album merge HTTP flow on a real PostgreSQL as the API role."""

import json
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from music_dashboard.app import app
from music_dashboard.infrastructure.persistence import identity_index, item_projection
from music_dashboard.presentation.api.routes import merge as route
from tests.integration.merge_support import add_listen
from tests.integration.test_merge_api import ORIGIN, api, authed, editor  # noqa: F401

pytestmark = pytest.mark.integration

S_KEY = 'name:["daft punk", "one more time (radio edit)"]'
T_KEY = 'name:["daft punk", "one more time"]'
OTHER = 'name:["gamma ray", "one more time"]'


@pytest.fixture
def world(migrated_db, admin_url, api, editor):  # noqa: F811
    eng = create_engine(admin_url)  # refresh() needs a real (non-autocommit) transaction
    with eng.begin() as c:
        for _ in range(3):
            add_listen(c, "Daft Punk", None, album="Discovery", title="One More Time")
        for _ in range(2):
            add_listen(c, "Daft Punk", None, album="Discovery", title="One More Time (Radio Edit)")
        add_listen(c, "Gamma Ray", None, album="Powerplant", title="One More Time")
        identity_index.recompute_all(c, "artist")
        for t in ("song", "album"):
            identity_index.recompute_all(c, t)
            item_projection.refresh(c, t)
    eng.dispose()
    return migrated_db


@pytest.fixture
def client():
    return TestClient(app, base_url=ORIGIN)


def post(client, t, payload):
    return client.post(
        f"/api/merges/{t}s",
        content=json.dumps(payload),
        headers={"Content-Type": "application/json", **authed()},
    )


def body(p, **extra):
    return {
        "source_key": p["source"]["key"],
        "target_key": p["target"]["key"],
        "preview_token": p["preview_token"],
        "mapping_version": p["mapping_version"],
        "idempotency_key": str(uuid.uuid4()),
        **extra,
    }


def test_candidates_preview_commit_replay_and_readers(world, client):
    res = client.get(
        "/api/merges/songs/candidates", params={"source_key": S_KEY, "q": "one more time"}
    )
    assert res.status_code == 200, res.text
    items = res.json()["items"]
    assert [i["key"] for i in items] == [T_KEY]  # same artist only (scope=artist)
    assert items[0]["artists"] == ["Daft Punk"] and res.json()["scope"] == "artist"
    allres = client.get(
        "/api/merges/songs/candidates",
        params={"source_key": S_KEY, "q": "one more time", "scope": "all"},
    )
    assert {i["key"] for i in allres.json()["items"]} == {T_KEY, OTHER}

    pr = client.get("/api/merges/songs/preview", params={"source_key": S_KEY, "target_key": T_KEY})
    assert pr.status_code == 200, pr.text
    p = pr.json()
    assert p["impact"] == {"listens_source": 2, "listens_target": 3, "group_size_after": 2}
    assert [w["code"] for w in p["warnings"]] == ["different_title"]
    res1 = post(client, "song", b1 := body(p))
    assert res1.status_code == 201, res1.text
    r = res1.json()
    assert (r["entity_type"], r["canonical_key"], r["overridden_separation_ids"]) == (
        "song",
        T_KEY,
        [],
    )
    res2 = post(client, "song", b1)  # same idempotency key + request: replay, 200
    assert res2.status_code == 200 and res2.json()["replayed"] is True
    # state: the merged group now ranks as one row
    with world.connect() as c:
        keys = dict(
            c.execute(
                text("SELECT atom, row_key FROM entity_row_projection WHERE entity_type='song'")
            ).all()
        )
    assert keys[S_KEY] == T_KEY
    # stale preview after the version bump
    stale = post(client, "song", body(p))
    assert stale.status_code == 409 and stale.json()["code"] == "stale_preview"


def test_separation_override_flow_and_error_codes(world, client):
    with world.begin() as c:
        sep = c.execute(
            text("SELECT operation_id FROM public.entity_separate('song',:a,:b,'x',false)"),
            {"a": S_KEY, "b": T_KEY},
        ).scalar_one()
    p = client.get(
        "/api/merges/songs/preview", params={"source_key": S_KEY, "target_key": T_KEY}
    ).json()
    w = [x for x in p["warnings"] if x["code"] == "separation_conflict"]
    assert w and w[0]["severity"] == "override_required" and w[0]["separation_ids"] == [sep]
    assert "reason" not in json.dumps(w)
    missing = post(client, "song", body(p))  # token pins sp=[sep]; empty override != pinned
    assert missing.status_code == 400 and missing.json()["code"] == "invalid_request"
    ok = post(client, "song", body(p, override_separation_ids=[sep]))
    assert ok.status_code == 201 and ok.json()["overridden_separation_ids"] == [sep]
    # error surface
    r = client.get("/api/merges/songs/preview", params={"source_key": "nope", "target_key": T_KEY})
    assert (r.status_code, r.json()["code"]) == (400, "invalid_request")
    ghost = 'name:["nobody", "nothing"]'
    r = client.get("/api/merges/songs/preview", params={"source_key": ghost, "target_key": T_KEY})
    assert (r.status_code, r.json()["code"]) == (404, "song_not_found")
    r = client.get("/api/merges/albums/preview", params={"source_key": ghost, "target_key": T_KEY})
    assert (r.status_code, r.json()["code"]) == (404, "album_not_found")
    r = client.get("/api/merges/songs/preview", params={"source_key": S_KEY, "target_key": S_KEY})
    assert r.status_code == 400
    # an id-less key without a stored bucket stays eligible, credit-less keys are rejected
    r = client.get(
        "/api/merges/songs/preview", params={"source_key": 'name:["", "x"]', "target_key": T_KEY}
    )
    assert r.status_code in (400, 404)


def test_search_unavailable_until_ready(world, client):
    with world.begin() as c:
        c.execute(
            text("UPDATE entity_search_state SET projection_ready=false WHERE entity_type='album'")
        )
    r = client.get(
        "/api/merges/albums/candidates",
        params={"source_key": 'name:["daft punk", "discovery"]', "q": "disc"},
    )
    assert (r.status_code, r.json()["code"]) == (503, "search_unavailable")


def test_commit_requires_editor_session(world, client):
    r = client.post(
        "/api/merges/songs",
        content="{}",
        headers={"Content-Type": "application/json", "Origin": ORIGIN},
    )
    assert r.status_code == 401
    assert route is not None


def test_candidate_and_preview_images_resolve_like_rankings(world, client):
    url = "https://cdn-images.dzcdn.net/images/cover/omt/500x500.jpg"
    with world.begin() as c:
        c.execute(
            text(
                "INSERT INTO artwork_name(entity_type,name_key,source,image_url,status,match_kind,provider_ref) "
                "VALUES ('track',:k,'deezer',:u,'resolved','track_title_artist','42')"
            ),
            {"k": T_KEY, "u": url},
        )
    res = client.get(
        "/api/merges/songs/candidates",
        params={"source_key": S_KEY, "q": "one more time", "scope": "all"},
    )
    imgs = {i["key"]: i["image_url"] for i in res.json()["items"]}
    assert imgs[T_KEY] == url and imgs[OTHER] is None
    p = client.get(
        "/api/merges/songs/preview", params={"source_key": S_KEY, "target_key": T_KEY}
    ).json()
    assert (p["target"]["image_url"], p["target"]["image_source"]) == (url, "own")
    assert p["source"]["image_source"] in ("none", "fallback")


def test_preview_follows_the_16_5_order_and_reports_conflict_overflow(world, client, monkeypatch):
    from music_dashboard.infrastructure.persistence import item_eligibility

    p = client.get("/api/merges/songs/preview", params={"source_key": S_KEY, "target_key": T_KEY})
    assert post(client, "song", body(p.json())).status_code == 201
    orig = item_eligibility.batch
    bad = item_eligibility.unavailable("song", "ambiguous_artist")
    monkeypatch.setattr(item_eligibility, "batch", lambda c, t, keys: {k: bad for k in keys})
    # cycle (the target's root is the source) and canonicality win over eligibility
    r = client.get("/api/merges/songs/preview", params={"source_key": T_KEY, "target_key": S_KEY})
    assert r.status_code == 409 and r.json()["code"] == "cycle", r.text
    r = client.get("/api/merges/songs/preview", params={"source_key": S_KEY, "target_key": OTHER})
    assert r.json()["code"] == "source_not_canonical", r.text
    # a canonical, ineligible source: details = [code, reason]
    r = client.get("/api/merges/songs/preview", params={"source_key": OTHER, "target_key": T_KEY})
    d = r.json()
    assert d["code"] == "source_unavailable" and d["details"][0] == "ambiguous_artist"
    assert d["details"][1] == item_eligibility.REASONS["ambiguous_artist"]

    monkeypatch.setattr(item_eligibility, "batch", orig)
    with world.begin() as c:  # 21 atoms in the target's group, every pair separated: 210 > 200
        atoms = [f'name:["daft punk", "pair {i}"]' for i in range(21)]
        for a in atoms:
            c.execute(
                text(
                    "INSERT INTO entity_row_projection(entity_type,atom,legacy_key,auto_key,row_key,"
                    "dominant_occurrences,occurrences) VALUES ('song',:a,:a,:a,:r,1,1)"
                ),
                {"a": a, "r": T_KEY},
            )
        n = 0
        for i, x in enumerate(sorted(atoms)):
            for y in sorted(atoms)[i + 1 :]:
                n += 1
                c.execute(
                    text("INSERT INTO entity_separation_rules VALUES ('song',:x,:y,:o)"),
                    {"x": x, "y": y, "o": 9000 + n},
                )
    r = client.get("/api/merges/songs/preview", params={"source_key": OTHER, "target_key": T_KEY})
    assert r.status_code == 409 and r.json()["details"][0] == "separation_conflicts", r.text


def test_preview_uses_one_snapshot_and_takes_no_writer_locks(world, admin_url, client, monkeypatch):
    """D2: validation, version, identities, overlay and warning details come from ONE transaction.
    D1: that transaction is read only and holds nothing stronger than ACCESS SHARE, so it can never
    block or starve a commit/refresh/sync writer (proved while a preview tx stays open)."""
    from music_dashboard.application import item_merge as im

    opened = []
    orig = im.ItemMerge._snapshot

    def counting(self, timeout_ms):
        opened.append(timeout_ms)
        return orig(self, timeout_ms)

    monkeypatch.setattr(im.ItemMerge, "_snapshot", counting)
    r = client.get("/api/merges/songs/preview", params={"source_key": S_KEY, "target_key": T_KEY})
    assert r.status_code == 200 and len(opened) == 1

    eng = create_engine(admin_url)
    with eng.connect() as held:  # a preview-shaped transaction left OPEN
        tx = held.begin()
        held.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        held.execute(
            text("SELECT public.entity_item_merge_overlay('song',:s,:g)"), {"s": S_KEY, "g": T_KEY}
        )
        modes = {
            m
            for (m,) in held.execute(
                text(
                    "SELECT mode FROM pg_locks WHERE pid = pg_backend_pid() AND locktype='relation'"
                )
            )
        }
        assert modes <= {"AccessShareLock"}, modes
        with (
            eng.begin() as w
        ):  # a writer is not blocked by it (lock_timeout makes a block a failure)
            w.execute(text("SET LOCAL lock_timeout = '500ms'"))
            p = client.get(
                "/api/merges/songs/preview", params={"source_key": S_KEY, "target_key": T_KEY}
            ).json()
            res = w.execute(
                text(
                    "SELECT * FROM public.entity_item_merge_commit('song',:s,:g,:i,:v,true,'target','target','{}')"
                ),
                {"s": S_KEY, "g": T_KEY, "i": str(uuid.uuid4()), "v": int(p["mapping_version"])},
            ).one()
            assert res.replayed is False
            w.execute(text("UPDATE entity_search_state SET updated_at = now()"))
        tx.rollback()
    eng.dispose()


def test_fifty_parallel_previews_do_not_starve_a_commit_or_a_sync(world, admin_url, monkeypatch):
    import threading
    import time

    results, errors = [], []

    def hammer():
        c = TestClient(app, base_url=ORIGIN)
        for _ in range(3):
            res = c.get(
                "/api/merges/songs/preview", params={"source_key": S_KEY, "target_key": T_KEY}
            )
            results.append(res.status_code)

    ts = [threading.Thread(target=hammer) for _ in range(50)]
    for t in ts:
        t.start()
    eng = create_engine(admin_url)
    lat = []
    try:
        t0 = time.perf_counter()  # writer 1: a sync-like ingest transaction
        with eng.begin() as c:
            c.execute(text("SET LOCAL lock_timeout = '2s'"))
            add_listen(c, "Daft Punk", None, album="Discovery", title="One More Time")
        lat.append(time.perf_counter() - t0)
        t0 = time.perf_counter()  # writer 2: a commit
        with eng.begin() as c:
            c.execute(text("SET LOCAL lock_timeout = '2s'"))
            gen = c.execute(text("SELECT identity_generation FROM data_generation")).scalar_one()
            c.execute(
                text(
                    "SELECT * FROM public.entity_item_merge_commit('song',:s,:g,:i,:v,true,'target','target','{}')"
                ),
                {"s": S_KEY, "g": T_KEY, "i": str(uuid.uuid4()), "v": gen},
            )
        lat.append(time.perf_counter() - t0)
    except Exception as exc:  # noqa: BLE001
        errors.append(exc)
    finally:
        for t in ts:
            t.join()
        eng.dispose()
    assert not errors, errors
    # previews after the commit legitimately answer 409 (source no longer canonical); never 5xx
    assert set(results) <= {200, 409} and 200 in results and len(results) == 150, set(results)
    assert max(lat) < 2.0, lat  # bounded: no starvation behind the preview flood
