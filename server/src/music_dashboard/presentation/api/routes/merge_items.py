"""Song/album merge API (contract entity-merge-songs-albums.md §8). No undo/separation route exists.

M1: with MUSIC_ITEM_MERGE_FIXTURES=true the routes answer from the frozen fixtures (frontend
integration); otherwise they use the real service (`application.item_merge`) when it is wired.
Typed errors are JSONResponse (never HTTPException). Commit guard order: unavailable -> origin ->
session -> bounded body.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

from music_dashboard.application.artist_merge import Busy, MergeFailure, Unavailable
from music_dashboard.application.identity_search import SearchUnavailable
from music_dashboard.application.item_merge import ItemMerge
from music_dashboard.config import settings
from music_dashboard.editor_auth import MAX_BODY_BYTES, NO_STORE, guard_manual_write
from music_dashboard.presentation.api.routes import merge as artist_route
from music_dashboard.presentation.api.routes.refresh import RefreshError
from music_dashboard.presentation.api.schemas.merge_items import (
    ItemMergeCandidatesResponse,
    ItemMergeCommitRequest,
    ItemMergePreview,
    ItemMergeResult,
    Scope,
)

NOUN = {"song": "Song", "album": "Album"}
COMMON_MESSAGES = {
    "invalid_request": (400, "Invalid request"),
    "stale_preview": (409, "Preview is stale; preview again"),
    "cycle": (409, "Merging would create a cycle"),
    "source_not_canonical": (409, "Source is already merged into another item"),
    "target_not_canonical": (409, "Target is already merged into another item"),
    "group_too_large": (409, "Merged group would be too large"),
    "idempotency_conflict": (409, "Idempotency key was used for a different request"),
    "source_unavailable": (409, "This item cannot be merged safely"),
    "separation_conflict": (409, "A host separation applies; acknowledge it in a fresh preview"),
    "editor_auth_unavailable": (503, "Editing is unavailable"),
    "busy": (503, "Busy; try again"),
    "unavailable": (503, "Temporarily unavailable"),
}
ERRORS: dict[int | str, dict[str, Any]] = {
    400: {"model": RefreshError},
    404: {"model": RefreshError},
    409: {"model": RefreshError},
    503: {"model": RefreshError},
}
FIXTURE_DIR = Path(__file__).parents[6] / "contracts/fixtures/entity-merge-songs-albums"
ALBUM_SEPARATED_SOURCE = "a1b2c3d4-0000-4a11-8a01-000000000001"


def typed_error(code: str, entity_type: str, details: list[str] | None = None) -> JSONResponse:
    if code == "not_found":
        status, message, code = 404, f"{NOUN[entity_type]} not found", f"{entity_type}_not_found"
    elif code == "search_unavailable":
        status, message = 503, f"{NOUN[entity_type]} search is not ready"
    else:
        status, message = COMMON_MESSAGES[code]
    headers = dict(NO_STORE)
    if code == "busy":
        headers["Retry-After"] = "2"
    return JSONResponse(
        status_code=status,
        content={"code": code, "message": message, "details": details or []},
        headers=headers,
    )


def ok(model: BaseModel, status: int = 200) -> JSONResponse:
    return JSONResponse(status_code=status, content=model.model_dump(mode="json"), headers=NO_STORE)


@lru_cache(maxsize=64)
def fixture_body(name: str) -> dict[str, Any]:
    body: dict[str, Any] = json.loads((FIXTURE_DIR / f"{name}.json").read_text())["body"]
    return body


def _fixture_ok(name: str, status: int = 200) -> JSONResponse:
    return JSONResponse(status_code=status, content=fixture_body(name), headers=NO_STORE)


async def _body(request: Request) -> ItemMergeCommitRequest | None:
    """Bounded streaming read (<= 4096 bytes) before any parsing; None = invalid."""
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > MAX_BODY_BYTES):
        return None
    if not request.headers.get("content-type", "").lower().startswith("application/json"):
        return None
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY_BYTES:
            return None
    try:
        return ItemMergeCommitRequest.model_validate(json.loads(raw))
    except (ValueError, ValidationError):
        return None


def _fixture_candidates(entity_type: str, q: str, scope: str) -> JSONResponse:
    if entity_type == "album":
        return _fixture_ok("albums_candidates")
    if q.strip().lower().startswith("zzz"):
        return _fixture_ok("songs_candidates_empty")
    return _fixture_ok("songs_candidates_all" if scope == "all" else "songs_candidates")


def _fixture_preview(entity_type: str, source_key: str, target_key: str) -> JSONResponse:
    if entity_type == "album":
        if source_key == ALBUM_SEPARATED_SOURCE:
            return _fixture_ok("albums_preview_separation_conflict")
        return _fixture_ok("albums_preview")
    if source_key == fixture_body("songs_preview_cross_artist")["source"]["key"]:
        return _fixture_ok("songs_preview_cross_artist")
    return _fixture_ok("songs_preview")


def _fixture_commit(entity_type: str, body: ItemMergeCommitRequest) -> JSONResponse:
    if entity_type == "album":
        if body.source_key == ALBUM_SEPARATED_SOURCE:
            if not body.override_separation_ids:
                return typed_error("separation_conflict", entity_type, ["5"])
            return _fixture_ok("albums_commit_created_override", 201)
        return _fixture_ok("albums_commit_replay")
    return _fixture_ok("songs_commit_created", 201)


def build_router(entity_type: str, plural: str) -> APIRouter:
    router = APIRouter(prefix=f"/api/merges/{plural}", tags=["merge"])
    cap = NOUN[entity_type]

    @router.get(
        "/candidates",
        response_model=ItemMergeCandidatesResponse,
        operation_id=f"search{cap}MergeCandidates",
        responses=ERRORS,
    )
    async def candidates(
        source_key: Annotated[str, Query(max_length=1100)],
        q: Annotated[str, Query(max_length=400)],
        limit: Annotated[int, Query(ge=1, le=20)] = 10,
        scope: Scope = "artist",
    ) -> Any:
        if settings.item_merge_fixtures:
            return _fixture_candidates(entity_type, q, scope)
        return await _real(entity_type, "candidates", source_key, q, limit, scope)

    @router.get(
        "/preview",
        response_model=ItemMergePreview,
        operation_id=f"preview{cap}Merge",
        responses=ERRORS,
    )
    async def preview(
        source_key: Annotated[str, Query(max_length=1100)],
        target_key: Annotated[str, Query(max_length=1100)],
    ) -> Any:
        if settings.item_merge_fixtures:
            return _fixture_preview(entity_type, source_key, target_key)
        return await _real(entity_type, "preview", source_key, target_key)

    @router.post(
        "",
        response_model=ItemMergeResult,
        status_code=201,
        operation_id=f"commit{cap}Merge",
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {"$ref": "#/components/schemas/ItemMergeCommitRequest"}
                    }
                },
            }
        },
        responses={
            200: {"model": ItemMergeResult},
            **ERRORS,
            401: {"model": RefreshError},
            403: {"model": RefreshError},
        },
    )
    async def commit(request: Request) -> Any:
        if (denied := guard_manual_write(request)) is not None:
            return denied
        if settings.fixture_mode and not settings.item_merge_fixtures:
            return typed_error("unavailable", entity_type)
        body = await _body(request)
        if body is None:
            return typed_error("invalid_request", entity_type)
        if settings.item_merge_fixtures:
            return _fixture_commit(entity_type, body)
        return await _real(entity_type, "commit", body)

    return router


def _service() -> ItemMerge:
    return ItemMerge(artist_route.merge_engine(), artist_route.token_key)


def _failed(entity_type: str, exc: Exception) -> JSONResponse:
    if isinstance(exc, MergeFailure):
        code = "editor_auth_unavailable" if exc.code == "signing_unavailable" else exc.code
        return typed_error(code, entity_type, exc.details)
    if isinstance(exc, SearchUnavailable):
        return typed_error("search_unavailable", entity_type)
    if isinstance(exc, Busy):
        return typed_error("busy", entity_type)
    return typed_error("unavailable", entity_type)


async def _real(entity_type: str, method: str, *args: Any) -> JSONResponse:
    """Real data layer (application.item_merge). Offline (fixture_mode) there is no database."""
    if settings.fixture_mode:
        return typed_error("unavailable", entity_type)
    svc = _service()
    try:
        if method == "commit":
            result, created = await run_in_threadpool(svc.commit, entity_type, args[0])
            return ok(result, 201 if created else 200)
        model = await run_in_threadpool(getattr(svc, method), entity_type, *args)
        return ok(model)
    except (MergeFailure, SearchUnavailable, Busy, Unavailable) as exc:
        return _failed(entity_type, exc)


songs_router = build_router("song", "songs")
albums_router = build_router("album", "albums")
router = APIRouter()
router.include_router(songs_router)
router.include_router(albums_router)
