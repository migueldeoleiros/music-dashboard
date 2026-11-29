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
    from music_dashboard.application import item_merge as im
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

    def overflow(self, t, s, g):
        raise im.MergeFailure("group_too_large", ["separation_conflicts"])

    monkeypatch.setattr(item_eligibility, "batch", orig)
    monkeypatch.setattr(im.ItemMerge, "_prospect", overflow)
    r = client.get("/api/merges/songs/preview", params={"source_key": OTHER, "target_key": T_KEY})
    assert r.status_code == 409 and r.json()["details"][0] == "separation_conflicts", r.text
