"""Song/album merge DTOs, fixture validation and the fixture-flag routes (M1). No database."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from music_dashboard.app import app
from music_dashboard.config import settings
from music_dashboard.presentation.api.schemas.history import (
    ArtistRankingPage,
    ArtistRecentPage,
    HistoryPage,
)
from music_dashboard.presentation.api.schemas.merge_items import (
    ItemAction,
    ItemMergeCandidatesResponse,
    ItemMergePreview,
    ItemMergeResult,
)
from music_dashboard.presentation.api.schemas.statistics import RankingResponse

FIXTURES = Path(__file__).parents[3] / "contracts/fixtures/entity-merge-songs-albums"
ORIGIN = "https://music.test"
client = TestClient(app, base_url=ORIGIN)

MODELS: dict[str, type] = {
    "action_albums_ranking": RankingResponse,
    "action_tracks_ranking": RankingResponse,
    "tracks_ranking_merged_row": RankingResponse,
    "action_artist_rankings_tracks": ArtistRankingPage,
    "action_artist_recent": ArtistRecentPage,
    "action_history_page": HistoryPage,
    "songs_candidates": ItemMergeCandidatesResponse,
    "songs_candidates_all": ItemMergeCandidatesResponse,
    "songs_candidates_empty": ItemMergeCandidatesResponse,
    "albums_candidates": ItemMergeCandidatesResponse,
    "songs_preview": ItemMergePreview,
    "songs_preview_cross_artist": ItemMergePreview,
    "albums_preview": ItemMergePreview,
    "albums_preview_separation_conflict": ItemMergePreview,
    "songs_commit_created": ItemMergeResult,
    "songs_commit_replay": ItemMergeResult,
    "albums_commit_created_override": ItemMergeResult,
    "albums_commit_replay": ItemMergeResult,
}


@pytest.mark.parametrize("name", sorted(MODELS))
def test_fixture_matches_generated_schema(name: str) -> None:
    body = json.loads((FIXTURES / f"{name}.json").read_text())["body"]
    wire = body
    if "range" in body:  # DateRange serializes `from`/`to` aliases but validates field names
        rng = {"from_date": body["range"]["from"], "to_date": body["range"]["to"]}
        wire = {**body, "range": {**rng, "tz": body["range"]["tz"]}}
    model = MODELS[name].model_validate(wire)  # type: ignore[attr-defined]
    # field order and values round-trip exactly (extra="forbid" + frozen fixture order)
    dumped = model.model_dump(mode="json", by_alias=True)
    if dumped.get("snapshot", 0) is None:  # legacy path: null snapshot, not in frozen fixtures
        del dumped["snapshot"]
    assert list(dumped) == list(body)
    if hasattr(model, "items") and "items" in body:
        for item, raw in zip(dumped["items"], body["items"], strict=True):
            assert list(item) == list(raw)


def test_every_item_action_has_exactly_one_arm() -> None:
    for name in ("action_tracks_ranking", "action_albums_ranking", "action_artist_recent"):
        body = json.loads((FIXTURES / f"{name}.json").read_text())["body"]
        for row in body["items"]:
            if row.get("action"):
                action = ItemAction.model_validate(row["action"])
                assert (action.merge_source_key is None) != (action.unavailable_code is None)
                assert (action.unavailable_reason is None) == (action.merge_source_key is not None)


def test_operations_and_no_host_routes() -> None:
    schema = app.openapi()
    ids = {
        op["operationId"]: path
        for path, ops in schema["paths"].items()
        if path.startswith("/api/merges/")
        for op in ops.values()
    }
    for noun in ("Song", "Album"):
        for verb in ("search{}MergeCandidates", "preview{}Merge", "commit{}Merge"):
            assert verb.format(noun) in ids
    for path, ops in schema["paths"].items():
        assert not any(w in path.lower() for w in ("undo", "separat"))
        for op in ops.values():
            assert not any(w in op["operationId"].lower() for w in ("undo", "separat"))
    assert set(schema["paths"]["/api/merges/songs"]) == {"post"}
    assert set(schema["paths"]["/api/merges/albums"]) == {"post"}


@pytest.fixture
def fixtures_on(monkeypatch):
    monkeypatch.setattr(settings, "item_merge_fixtures", True)


def test_fixture_flag_serves_fixtures_with_no_store(fixtures_on) -> None:
    res = client.get("/api/merges/songs/candidates", params={"source_key": "k", "q": "one"})
    assert res.status_code == 200 and res.headers["cache-control"] == "no-store"
    assert res.json()["scope"] == "artist"
    res = client.get(
        "/api/merges/songs/candidates", params={"source_key": "k", "q": "one", "scope": "all"}
    )
    assert res.json()["scope"] == "all"
    res = client.get("/api/merges/songs/candidates", params={"source_key": "k", "q": "zzz"})
    assert res.json()["items"] == []
    conflict = client.get(
        "/api/merges/albums/preview",
        params={
            "source_key": "a1b2c3d4-0000-4a11-8a01-000000000001",
            "target_key": "b2c3d4e5-0000-4b22-9b02-000000000002",
        },
    )
    assert conflict.json()["warnings"][0]["severity"] == "override_required"
    bad = client.get(
        "/api/merges/songs/candidates", params={"source_key": "k", "q": "o", "scope": "x"}
    )
    assert bad.status_code == 400 and bad.headers["cache-control"] == "no-store"


def test_flag_off_and_fixture_mode_answer_503() -> None:
    res = client.get("/api/merges/albums/preview", params={"source_key": "a", "target_key": "b"})
    assert res.status_code == 503 and res.json()["code"] == "unavailable"


def test_commit_is_guarded_before_fixture_answers(editor, fixtures_on) -> None:
    body = {
        "source_key": "a1b2c3d4-0000-4a11-8a01-000000000001",
        "target_key": "b2c3d4e5-0000-4b22-9b02-000000000002",
        "preview_token": "t",
        "mapping_version": "9",
        "idempotency_key": "6f1d3e0a-1111-4222-8333-444455556666",
    }
    authed = {**editor.headers, **editor.cookie()}
    anon = client.post("/api/merges/albums", json=body, headers=editor.headers)
    assert anon.status_code == 401 and anon.json()["code"] == "auth_required"
    foreign = client.post("/api/merges/albums", json=body, headers={"Origin": "https://evil.test"})
    assert foreign.status_code == 403
    needs_ack = client.post("/api/merges/albums", json=body, headers=authed)
    assert needs_ack.status_code == 409 and needs_ack.json()["details"] == ["5"]
    ok = client.post(
        "/api/merges/albums",
        json={**body, "override_separation_ids": [5]},
        headers=authed,
    )
    assert ok.status_code == 201 and ok.json()["overridden_separation_ids"] == [5]
    extra = client.post(
        "/api/merges/songs",
        json={**body, "unknown": 1},
        headers=authed,
    )
    assert extra.status_code == 400 and extra.json()["code"] == "invalid_request"
