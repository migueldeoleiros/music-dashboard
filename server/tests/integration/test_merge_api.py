# ruff: noqa: E501
"""Merge HTTP flow on a real PostgreSQL as the API role: candidates, preview, commit, errors."""

import base64
import json
import secrets
import threading
import time
import uuid
from pathlib import Path

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from music_dashboard import editor_auth
from music_dashboard.app import app
from music_dashboard.application import artist_merge
from music_dashboard.config import settings
from music_dashboard.infrastructure.persistence import identity_index
from music_dashboard.presentation import editor_auth_tool
from music_dashboard.presentation.api.routes import merge as route
from tests.integration.merge_support import (
    add_credit,
    add_listen,
    merge_ops,
    set_state,
    try_enable_trgm,
)

pytestmark = pytest.mark.integration

ORIGIN = "https://music.test"
FIXTURES = Path(__file__).parents[3] / "contracts/fixtures/entity-merge"
T = "056e4f3e-d505-4dad-8ec1-d04f521cbb56"  # target artist (mbid)
LIVE = "e8a1cf0d-0a41-4d07-bb4f-e5a6a4b1a001"
SRC = "name:daft punk"


def fixture(name):
    return json.loads((FIXTURES / f"{name}.json").read_text())


def same_shape(actual, expected, path="$"):
    """Wire-shape parity with a frozen fixture: same keys in the same order, same JSON types
    (null on either side is compatible: nullable fields)."""
    if actual is None or expected is None:
        return
    assert type(actual) is type(expected), f"{path}: {type(actual)} != {type(expected)}"
    if isinstance(expected, dict):
        assert list(actual) == list(expected), f"{path}: keys {list(actual)} != {list(expected)}"
        for k in expected:
            same_shape(actual[k], expected[k], f"{path}.{k}")
    elif isinstance(expected, list) and expected and actual:
        same_shape(actual[0], expected[0], f"{path}[0]")


@pytest.fixture
def editor(tmp_path, monkeypatch):
    passphrase = secrets.token_urlsafe(18)
    cheap = lambda: PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)  # noqa: E731
    monkeypatch.setattr(editor_auth_tool, "PasswordHasher", cheap)
    editor_auth_tool.store(tmp_path, passphrase)
    monkeypatch.setattr(settings, "editor_auth_dir", str(tmp_path))
    monkeypatch.setattr(settings, "editor_origin", ORIGIN)
    monkeypatch.setattr(settings, "trusted_proxy_peers", "")
    monkeypatch.setattr(settings, "fixture_mode", False)
    editor_auth.editor_auth.cache_clear()
    yield tmp_path
    editor_auth.editor_auth.cache_clear()


@pytest.fixture
def api(migrated_db, api_url, monkeypatch):
    eng = create_engine(api_url)
    monkeypatch.setattr(route, "merge_engine", lambda: eng)
    yield eng
    eng.dispose()


@pytest.fixture
def world(migrated_db, api, editor):
    """Daft Punk MBID (3 listens), name:daft punk (2), a shared listen, a live-act MBID, others."""
    with migrated_db.begin() as c:
        for _ in range(3):
            add_listen(c, "Daft Punk", T, album="Discovery")
        for _ in range(2):
            add_listen(c, "daft punk", None, album="Discovery")
        both = add_listen(c, "Daft Punk", T, album="Random Access Memories")
        add_credit(c, both, 1, "daft punk", None)  # one listen credits both identities
        for _ in range(2):
            add_listen(c, "Daft Punk (live)", LIVE, album="Alive 2007")
        add_listen(c, "Gamma Ray")
        add_listen(c, "Daft Punx")
        c.execute(
            text("INSERT INTO artist_countries (artist_mbid, country_code) VALUES (:m, 'FR')"),
            {"m": T},
        )
        c.execute(
            text("INSERT INTO genres VALUES (:g, 'house'), (:h, 'disco')"),
            {"g": uuid.uuid4(), "h": uuid.uuid4()},
        )
        c.execute(
            text(
                "INSERT INTO entity_genres SELECT 'artist', :m, genre_mbid, 5 - length(name) % 3 FROM genres"
            ),
            {"m": T},
        )
        c.execute(
            text(
                "INSERT INTO artwork (entity_type, entity_mbid, source, image_url, status, match_kind) "
                "VALUES ('artist', :m, 'deezer', 'https://cdn-images.dzcdn.net/images/artist/x/500x500-000000-80-0-0.jpg', 'resolved', 'id')"
            ),
            {"m": T},
        )
        identity_index.recompute_all(c)
        assert identity_index.finish_backfill(c) == {"missing": 0, "mismatched": 0, "extra": 0}
    return migrated_db


@pytest.fixture
def client():
    return TestClient(app, base_url=ORIGIN)


def authed():
    return {
        "Origin": ORIGIN,
        "Cookie": f"{editor_auth.COOKIE_NAME}={editor_auth.editor_auth().issue()}",
    }


def body(preview, idem=None, **extra):
    return {
        "source_key": preview["source"]["key"],
        "target_key": preview["target"]["key"],
        "preview_token": preview["preview_token"],
        "mapping_version": preview["mapping_version"],
        "idempotency_key": str(idem or uuid.uuid4()),
        **extra,
    }


def do_preview(client, s=SRC, t=T):
    res = client.get("/api/merges/artists/preview", params={"source_key": s, "target_key": t})
    assert res.status_code == 200, res.text
    return res.json()


def post(client, payload, headers=None):
    return client.post(
        "/api/merges/artists",
        content=json.dumps(payload),
        headers={"Content-Type": "application/json", **(headers or authed())},
    )


def code(res):
    return res.status_code, res.json()["code"]


# ------------------------------------------------------------------ preview


def test_preview_matches_fixture_and_contents(world, client):
    res = client.get("/api/merges/artists/preview", params={"source_key": SRC, "target_key": T})
    assert res.status_code == 200 and res.headers["cache-control"] == "no-store"
    p = res.json()
    same_shape(p, fixture("preview")["body"])
    assert p["direction"] == "source_into_target" and p["warnings"] == [] and p["expires_in"] == 600
    assert p["display_defaults"] == {"name_from": "target", "image_from": "target"}
    assert p["mapping_version"] == "0"
    s, t = p["source"], p["target"]
    assert (s["key"], s["kind"], s["mbid"], s["listens"]) == (SRC, "name", None, 3)  # 2 + shared
    assert (t["key"], t["kind"], t["mbid"], t["listens"]) == (T, "mbid", T, 4)
    assert t["country"] == "FR" and sorted(t["genres"]) == ["disco", "house"]
    assert [r["label"] for r in t["genre_refs"]] == t["genres"]  # same order, MBID keys
    assert all(len(r["key"]) == 36 for r in t["genre_refs"]) and s["genre_refs"] == []
    assert (
        t["sample_albums"] == ["Discovery", "Random Access Memories"]
        or len(t["sample_albums"]) == 2
    )
    assert s["sample_albums"] == ["Discovery", "Random Access Memories"]
    assert t["image_source"] == "own" and t["image_url"].startswith("https://")
    assert s["image_source"] == "none" and s["image_url"] is None
    assert s["members"] == [] and t["members"] == [] and s["is_canonical"] and t["is_canonical"]
    assert p["impact"] == {
        "listens_source": 3,
        "listens_target": 4,
        "listens_with_both": 1,
        "group_size_after": 2,
    }
    # token is well-formed and bound to (source, target, version)
    payload = json.loads(base64.urlsafe_b64decode(p["preview_token"].split(".")[0] + "=="))
    assert (payload["v"], payload["s"], payload["t"], payload["mv"]) == (1, SRC, T, "0")
    assert payload["exp"] > time.time()
    # preview never writes
    with world.connect() as c:
        assert c.execute(text("SELECT count(*) FROM entity_merge_ops")).scalar_one() == 0
        assert c.execute(text("SELECT identity_generation FROM data_generation")).scalar_one() == 0


def test_preview_errors(world, client):
    g = client.get
    url = "/api/merges/artists/preview"
    assert code(g(url, params={"source_key": "Bad Key", "target_key": T})) == (
        400,
        "invalid_request",
    )
    assert code(g(url, params={"source_key": T, "target_key": T})) == (400, "invalid_request")
    assert code(g(url, params={"source_key": SRC})) == (400, "invalid_request")  # missing param
    assert code(g(url, params={"source_key": "name:nobody", "target_key": T})) == (
        404,
        "artist_not_found",
    )
    assert code(g(url, params={"source_key": SRC, "target_key": str(uuid.uuid4())})) == (
        404,
        "artist_not_found",
    )


def test_preview_needs_editor_configuration_for_the_token(world, client, monkeypatch):
    monkeypatch.setattr(route, "token_key", lambda: None)
    res = client.get("/api/merges/artists/preview", params={"source_key": SRC, "target_key": T})
    assert code(res) == (503, "editor_auth_unavailable")


def test_preview_graph_errors_and_group_move(world, client):
    with world.begin() as c:
        merge_ops(c, SRC, T)
    url = "/api/merges/artists/preview"
    res = client.get(url, params={"source_key": SRC, "target_key": LIVE})
    assert code(res) == (409, "source_not_canonical") and res.json()["details"] == [T]
    res = client.get(url, params={"source_key": LIVE, "target_key": SRC})
    assert code(res) == (409, "target_not_canonical") and res.json()["details"] == [T]
    res = client.get(url, params={"source_key": T, "target_key": SRC})
    assert code(res) == (409, "cycle")
    # a root that already has a group can itself be merged (the whole group moves)
    p = do_preview(client, T, LIVE)
    assert p["source"]["group_size"] == 2 and p["impact"]["group_size_after"] == 3
    assert [m["key"] for m in p["source"]["members"]] == [T, SRC]  # root first
    assert p["source"]["label"] == "Daft Punk"


def test_preview_group_too_large(world, client):
    with world.begin() as c:
        for i in range(500):
            add_listen(c, f"member {i:03d}")
        identity_index.recompute_all(c)
        c.execute(
            text(
                "INSERT INTO entity_merge_ops (entity_type, source_key, target_key, request_digest, "
                "created_via, display_name_key, display_image_key, version_at_create) "
                "SELECT 'artist', 'name:member ' || lpad(i::text, 3, '0'), :t, '\\x00', 'host', :t, :t, 1 "
                "FROM generate_series(0, 498) i"
            ),
            {"t": "name:member 499"},
        )
        c.execute(text("SELECT public.entity_effective_rebuild('artist')"))
        c.execute(text("UPDATE data_generation SET identity_generation = 1"))
    res = client.get(
        "/api/merges/artists/preview", params={"source_key": SRC, "target_key": "name:member 499"}
    )
    assert code(res) == (409, "group_too_large")


def test_preview_without_ready_index_uses_keyed_probes(world, client):
    with world.begin() as c:
        set_state(c, False, False)
        c.execute(text("DELETE FROM entity_identity_index"))
    p = do_preview(client)
    assert p["impact"]["listens_source"] == 3 and p["source"]["label"] == "daft punk"
    res = client.get(
        "/api/merges/artists/preview", params={"source_key": "name:nobody", "target_key": T}
    )
    assert code(res) == (404, "artist_not_found")


def test_preview_surfaces_unavailable_when_database_down(world, client, monkeypatch):
    bad = create_engine(
        "postgresql+psycopg://x:y@127.0.0.1:1/none", connect_args={"connect_timeout": 1}
    )
    monkeypatch.setattr(route, "merge_engine", lambda: bad)
    res = client.get("/api/merges/artists/preview", params={"source_key": SRC, "target_key": T})
    assert code(res) == (503, "unavailable")
    res = post(
        client,
        {
            "source_key": SRC,
            "target_key": T,
            "preview_token": "x",
            "mapping_version": "0",
            "idempotency_key": str(uuid.uuid4()),
        },
    )
    assert code(res) == (503, "unavailable")


# ------------------------------------------------------------------ candidates


def test_candidates_fixture_shape_and_modes(world, client):
    res = client.get("/api/merges/artists/candidates", params={"source_key": SRC, "q": "daft"})
    assert res.status_code == 200 and res.headers["cache-control"] == "no-store"
    j = res.json()
    same_shape(j, fixture("candidates_prefix_mode")["body"])
    assert j["search_mode"] == "prefix" and j["mapping_version"] == "0"
    by_key = {i["key"]: i for i in j["items"]}
    assert SRC not in by_key  # source excluded
    assert (
        by_key[T]["match"] == "prefix"
        and by_key[T]["country"] == "FR"
        and by_key[T]["listens"] == 4
    )
    assert by_key[T]["group_size"] == 1 and by_key[T]["sample_albums"]
    assert by_key[T]["image_url"] and by_key[LIVE]["image_url"] is None
    assert [i["key"] for i in j["items"]][0] == T  # listens desc within class
    assert "name:daft punx" in by_key  # prefix mode: still found as a prefix
    assert j["truncated"] is False


def test_candidates_fuzzy_mode_and_fixture_shape(world, client):
    if not try_enable_trgm(world):
        pytest.skip("pg_trgm unavailable")
    with world.begin() as c:
        set_state(c, True, True)
    j = client.get(
        "/api/merges/artists/candidates", params={"source_key": SRC, "q": "daft punk", "limit": 5}
    ).json()
    same_shape(j, fixture("candidates")["body"])
    assert j["search_mode"] == "fuzzy"
    assert {i["match"] for i in j["items"]} <= {
        "exact",
        "prefix",
        "fuzzy",
        "word_prefix",
        "substring",
    }
    j = client.get("/api/merges/artists/candidates", params={"source_key": SRC, "q": "punx"}).json()
    assert [i["key"] for i in j["items"]][0] == "name:daft punx"


def test_candidates_alias_of_other_group_is_collapsed_to_root(world, client):
    with world.begin() as c:
        merge_ops(c, "name:daft punx", LIVE)
    j = client.get(
        "/api/merges/artists/candidates", params={"source_key": T, "q": "daft punx"}
    ).json()
    item = next(i for i in j["items"] if i["key"] == LIVE)
    assert item["matched_alias"] == "Daft Punx" and item["group_size"] == 2
    assert item["listens"] == 3  # sum of member index counts
    assert "name:daft punx" not in {i["key"] for i in j["items"]}
    # excluding the whole group of a member source
    j = client.get(
        "/api/merges/artists/candidates", params={"source_key": "name:daft punx", "q": "daft"}
    ).json()
    assert LIVE not in {i["key"] for i in j["items"]}


def test_candidates_errors(world, client):
    url = "/api/merges/artists/candidates"
    base = {"source_key": SRC, "q": "daft"}
    assert code(client.get(url, params={**base, "q": "d"})) == (400, "invalid_request")
    assert code(client.get(url, params={**base, "q": "x" * 101})) == (400, "invalid_request")
    assert code(client.get(url, params={**base, "q": "ab\x01"})) == (400, "invalid_request")
    assert code(client.get(url, params={**base, "limit": 21})) == (400, "invalid_request")
    assert code(client.get(url, params={**base, "limit": 0})) == (400, "invalid_request")
    assert code(client.get(url, params={**base, "source_key": "NOPE"})) == (400, "invalid_request")
    assert code(client.get(url, params={**base, "source_key": "name:ghost"})) == (
        404,
        "artist_not_found",
    )
    assert code(client.get(url, params={"q": "daft"})) == (400, "invalid_request")


def test_candidates_search_unavailable_matches_fixture(world, client):
    with world.begin() as c:
        set_state(c, False, False)
    res = client.get("/api/merges/artists/candidates", params={"source_key": SRC, "q": "daft"})
    exp = fixture("candidates_search_unavailable")
    assert res.status_code == exp["status"] and res.json() == exp["body"]


def test_candidates_empty_matches_fixture(world, client):
    j = client.get("/api/merges/artists/candidates", params={"source_key": SRC, "q": "zzzz"}).json()
    same_shape(j, fixture("candidates_empty")["body"])
    assert j["items"] == [] and j["truncated"] is False


# ------------------------------------------------------------------ commit


def test_commit_created_replay_and_after_undo(world, client):
    p = do_preview(client)
    idem = uuid.uuid4()
    res = post(client, body(p, idem))
    assert res.status_code == 201 and res.headers["cache-control"] == "no-store"
    j = res.json()
    exp = fixture("commit_created")["body"]
    same_shape(j, exp)
    assert {k: j[k] for k in exp if k != "operation_id"} == {
        k: v for k, v in exp.items() if k != "operation_id"
    } | {"source_key": SRC} | {
        "target_key": T,
        "canonical_key": T,
        "display_name_key": T,
        "display_image_key": T,
        "mapping_version": "1",
    }
    # replay: 200, same op, same version (never bumps), exactly the replay fixture shape
    res = post(client, body(p, idem))
    assert res.status_code == 200
    r = res.json()
    same_shape(r, fixture("commit_replay")["body"])
    assert r == {**j, "replayed": True}
    # preview of the landed merge now answers 409 (source is not canonical)
    assert code(
        client.get("/api/merges/artists/preview", params={"source_key": SRC, "target_key": T})
    ) == (
        409,
        "source_not_canonical",
    )
    with world.begin() as c:
        c.execute(text("SELECT * FROM entity_merge_undo(:o, 'test')"), {"o": j["operation_id"]})
    res = post(client, body(p, idem))  # token is stale, but replay precedes token checks
    assert res.status_code == 200
    same_shape(res.json(), fixture("commit_replay_undone")["body"])
    assert res.json()["status"] == "undone" and res.json()["mapping_version"] == "1"
    with world.connect() as c:
        assert c.execute(text("SELECT identity_generation FROM data_generation")).scalar_one() == 2


def test_commit_display_source_matches_fixture(world, client):
    p = do_preview(client)
    res = post(client, body(p, display_name_from="source", display_image_from="source"))
    assert res.status_code == 201
    exp = fixture("commit_display_source")["body"]
    same_shape(res.json(), exp)
    j = res.json()
    assert (j["display_name_from"], j["display_image_from"]) == ("source", "source")
    assert (j["display_name_key"], j["display_image_key"], j["canonical_key"]) == (SRC, SRC, T)
    # the effective map shows the source's name under the target's key
    cands = client.get(
        "/api/merges/artists/candidates", params={"source_key": LIVE, "q": "daft punk"}
    ).json()
    assert next(i for i in cands["items"] if i["key"] == T)["label"] == "daft punk"


def test_commit_idempotency_conflict_on_changed_display_choice(world, client):
    p = do_preview(client)
    idem = uuid.uuid4()
    assert post(client, body(p, idem)).status_code == 201
    res = post(client, body(p, idem, display_name_from="source"))
    assert code(res) == (409, "idempotency_conflict")
    assert res.json()["message"] == fixture("error_idempotency_conflict")["body"]["message"]


def test_commit_stale_after_unrelated_merge_and_forged_expired_rotated_tokens(
    world, client, editor
):
    p = do_preview(client)
    q = do_preview(client, "name:daft punx", LIVE)
    assert post(client, body(q)).status_code == 201
    res = post(client, body(p))
    assert code(res) == (409, "stale_preview")
    assert res.json() == fixture("error_stale_preview")["body"]
    p = do_preview(client)
    forged = {**body(p), "preview_token": p["preview_token"][:-3] + "AAA"}
    assert code(post(client, forged)) == (409, "stale_preview")
    # expired token (valid MAC)
    key = route.token_key()
    old = artist_merge.sign_preview_token(key, SRC, T, p["mapping_version"], int(time.time()) - 1)
    assert code(post(client, {**body(p), "preview_token": old})) == (409, "stale_preview")
    # token for other keys / other version
    other = artist_merge.sign_preview_token(
        key, SRC, LIVE, p["mapping_version"], int(time.time()) + 60
    )
    assert code(post(client, {**body(p), "preview_token": other})) == (409, "stale_preview")
    # body mapping_version that differs from the token's
    assert code(post(client, {**body(p), "mapping_version": "99"})) == (409, "stale_preview")
    # signing-key rotation: tokens do not survive
    editor_auth_tool.store(editor, "another long passphrase")
    editor_auth.editor_auth.cache_clear()
    assert code(post(client, body(p))) == (409, "stale_preview")
    # nothing was merged by any of the failed attempts
    with world.connect() as c:
        assert c.execute(text("SELECT count(*) FROM entity_merge_ops")).scalar_one() == 1


def test_commit_graph_errors(world, client):
    p = do_preview(client)
    assert post(client, body(p)).status_code == 201
    p2 = do_preview(client, LIVE, T)  # same-version token usable for the checks below
    key = route.token_key()

    def forge(s, t):
        tok = artist_merge.sign_preview_token(
            key, s, t, p2["mapping_version"], int(time.time()) + 60
        )
        return {
            "source_key": s,
            "target_key": t,
            "preview_token": tok,
            "mapping_version": p2["mapping_version"],
            "idempotency_key": str(uuid.uuid4()),
        }

    res = post(client, forge(SRC, LIVE))
    assert code(res) == (409, "source_not_canonical") and res.json()["details"] == [T]
    assert res.json()["message"] == fixture("error_source_not_canonical")["body"]["message"]
    res = post(client, forge(LIVE, SRC))
    assert code(res) == (409, "target_not_canonical") and res.json()["details"] == [T]
    assert code(post(client, forge(T, SRC))) == (409, "cycle")
    assert code(post(client, forge(LIVE, "name:ghost"))) == (404, "artist_not_found")
    assert code(post(client, forge(LIVE, LIVE))) == (400, "invalid_request")
    assert code(post(client, forge("Bad Key", LIVE))) == (400, "invalid_request")


def test_commit_busy_when_generation_row_is_locked(world, client, migrated_db):
    p = do_preview(client)
    holder = migrated_db.connect().execution_options(isolation_level="READ COMMITTED")
    tx = holder.begin()
    holder.execute(text("SELECT 1 FROM data_generation WHERE id = 1 FOR UPDATE"))
    try:
        started = time.monotonic()
        res = post(client, body(p))
        waited = time.monotonic() - started
    finally:
        tx.rollback()
        holder.close()
    assert code(res) == (503, "busy") and res.headers["retry-after"] == "2"
    assert res.json() == fixture("error_busy")["body"]
    assert 2.5 < waited < 6
    assert post(client, body(p)).status_code == 201  # known-not-committed: same request now works


def test_concurrent_same_idempotency_key_one_creates_others_replay(world, client):
    p = do_preview(client)
    idem = uuid.uuid4()
    results = []

    def run():
        results.append(post(client, body(p, idem)).status_code)

    threads = [threading.Thread(target=run) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(results) == [200, 200, 200, 201]
    with world.connect() as c:
        assert c.execute(text("SELECT count(*) FROM entity_merge_ops")).scalar_one() == 1


def test_concurrent_different_merges_exactly_one_wins(world, client):
    a = do_preview(client, SRC, T)
    b = do_preview(client, SRC, LIVE)
    out = []
    threads = [
        threading.Thread(target=lambda x=x: out.append(post(client, body(x)).status_code))
        for x in (a, b)
    ]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(out) == [201, 409]


# ------------------------------------------------------------------ guard order, body bounds


class Spy:
    calls = 0


@pytest.fixture
def spy_engine(monkeypatch):
    spy = Spy()

    def engine():
        spy.calls += 1
        raise AssertionError("engine acquired before the guard/body checks passed")

    monkeypatch.setattr(route, "merge_engine", engine)
    return spy


VALID = {
    "source_key": SRC,
    "target_key": T,
    "preview_token": "x.y",
    "mapping_version": "0",
    "idempotency_key": str(uuid.uuid4()),
}


def test_guard_order_and_no_engine_before_it_passes(editor, client, spy_engine, monkeypatch):
    raw = json.dumps(VALID)
    ctype = {"Content-Type": "application/json"}
    # no cookie -> 401 (the ONLY auth_required)
    res = client.post("/api/merges/artists", content=raw, headers={"Origin": ORIGIN, **ctype})
    assert res.status_code == 401 and res.json() == fixture("error_auth_required")["body"]
    assert res.headers["cache-control"] == "no-store"
    # expired / forged cookie -> 401
    res = client.post(
        "/api/merges/artists",
        content=raw,
        headers={"Origin": ORIGIN, "Cookie": f"{editor_auth.COOKIE_NAME}=v1.1.x", **ctype},
    )
    assert code(res) == (401, "auth_required")
    # wrong / missing origin -> 403 even with a good cookie, and before the cookie is judged
    cookie = authed()["Cookie"]
    res = client.post(
        "/api/merges/artists",
        content=raw,
        headers={"Origin": "https://evil.test", "Cookie": cookie, **ctype},
    )
    assert res.status_code == 403 and res.json() == fixture("error_origin_rejected")["body"]
    res = client.post("/api/merges/artists", content=raw, headers={"Cookie": cookie, **ctype})
    assert code(res) == (403, "origin_rejected")
    res = client.post(
        "/api/merges/artists", content=raw, headers={"Origin": "https://evil.test", **ctype}
    )
    assert code(res) == (403, "origin_rejected")  # origin before session
    # editing unavailable -> 503 before everything else
    monkeypatch.setattr(settings, "editor_auth_dir", None)
    editor_auth.editor_auth.cache_clear()
    res = client.post(
        "/api/merges/artists", content=raw, headers={"Origin": "https://evil.test", **ctype}
    )
    assert res.status_code == 503
    assert res.json() == fixture("error_editor_auth_unavailable")["body"]
    assert spy_engine.calls == 0


def test_body_bounds_and_validation_never_touch_the_engine(editor, client, spy_engine):
    h = {**authed(), "Content-Type": "application/json"}
    big = json.dumps({**VALID, "preview_token": "a" * 4096})
    assert len(big) > 4096
    assert code(client.post("/api/merges/artists", content=big, headers=h)) == (
        400,
        "invalid_request",
    )

    def chunks():  # no Content-Length: the stream itself is bounded
        for _ in range(10):
            yield b" " * 1024

    assert code(client.post("/api/merges/artists", content=chunks(), headers=h)) == (
        400,
        "invalid_request",
    )
    exactly = json.dumps(VALID)
    padded = exactly + " " * (4096 - len(exactly))
    assert len(padded) == 4096
    # 4096 bytes is within the cap: passes body checks and reaches the (spied) engine
    with pytest.raises(AssertionError):
        client.post("/api/merges/artists", content=padded, headers=h)
    spy_engine.calls = 0
    for bad in (
        "not json",
        "[]",
        json.dumps({**VALID, "extra": 1}),
        json.dumps({k: v for k, v in VALID.items() if k != "idempotency_key"}),
        json.dumps({**VALID, "idempotency_key": "nope"}),
        json.dumps({**VALID, "display_name_from": "both"}),
        json.dumps({**VALID, "mapping_version": "-1"}),
    ):
        assert code(client.post("/api/merges/artists", content=bad, headers=h)) == (
            400,
            "invalid_request",
        ), bad
    wrong_type = {**h, "Content-Type": "text/plain"}
    assert code(
        client.post("/api/merges/artists", content=json.dumps(VALID), headers=wrong_type)
    ) == (400, "invalid_request")
    assert spy_engine.calls == 0


def test_error_payloads_match_fixtures():
    for name, c in {
        "error_invalid_request": "invalid_request",
        "error_artist_not_found": "artist_not_found",
        "error_stale_preview": "stale_preview",
        "error_cycle": "cycle",
        "error_group_too_large": "group_too_large",
        "error_idempotency_conflict": "idempotency_conflict",
        "error_unavailable": "unavailable",
        "error_busy": "busy",
        "candidates_search_unavailable": "search_unavailable",
    }.items():
        fx = fixture(name)
        res = route.typed_error(c)
        assert res.status_code == fx["status"], name
        assert json.loads(res.body) == fx["body"], name
        assert all(res.headers.get(k) == v for k, v in fx["headers"].items()), name
    for name, c, d in (
        ("error_source_not_canonical", "source_not_canonical", [T]),
        ("error_target_not_canonical", "target_not_canonical", [LIVE]),
    ):
        res = route.typed_error(c, d)
        assert json.loads(res.body) == fixture(name)["body"]


def test_no_undo_route_and_openapi_still_builds():
    schema = app.openapi()
    ops = [
        op["operationId"]
        for p in schema["paths"].values()
        for op in p.values()
        if isinstance(op, dict)
    ]
    assert not [o for o in ops if "undo" in o.lower()]
    assert not [p for p in schema["paths"] if "undo" in p.lower()]
    assert {
        "/api/merges/artists/candidates",
        "/api/merges/artists/preview",
        "/api/merges/artists",
    } <= set(schema["paths"])
    assert "422" not in json.dumps(
        {
            p: list(v["get"]["responses"])
            for p, v in schema["paths"].items()
            if "merges" in p and "get" in v
        }
    )
    assert "HTTPValidationError" not in schema["components"]["schemas"]
    for model in ("MergeCandidate", "MergeIdentity", "MergePreview", "MergeResult"):
        assert schema["components"]["schemas"][model]["additionalProperties"] is False


def test_fixture_bodies_validate_against_dtos():
    from music_dashboard.presentation.api.schemas import merge as m

    assert (
        m.MergePreview.model_validate(fixture("preview")["body"]).model_dump(mode="json")
        == fixture("preview")["body"]
    )
    for name in ("candidates", "candidates_prefix_mode", "candidates_empty"):
        body_ = fixture(name)["body"]
        assert m.MergeCandidatesResponse.model_validate(body_).model_dump(mode="json") == body_
    for name in (
        "commit_created",
        "commit_display_source",
        "commit_replay",
        "commit_replay_undone",
    ):
        body_ = fixture(name)["body"]
        assert m.MergeResult.model_validate(body_).model_dump(mode="json") == body_
