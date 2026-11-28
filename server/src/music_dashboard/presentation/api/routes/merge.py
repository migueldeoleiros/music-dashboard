"""Artist merge API (contract entity-merge.md §4). No undo route exists (host tool only).

Typed errors are returned as JSONResponse (never HTTPException, whose handler in app.py rewrites
every code to `invalid_request`). Commit guard order: unavailable -> origin -> session -> body.
"""

from __future__ import annotations

import json
from functools import lru_cache
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError
from sqlalchemy import Engine

from music_dashboard.application.artist_merge import (
    ArtistMerge,
    Busy,
    MergeFailure,
    Unavailable,
    derive_token_key,
)
from music_dashboard.application.identity_search import SearchUnavailable
from music_dashboard.config import settings
from music_dashboard.editor_auth import (
    MAX_BODY_BYTES,
    NO_STORE,
    editor_auth,
    guard_manual_write,
)
from music_dashboard.infrastructure.persistence.database import create_db_engine
from music_dashboard.presentation.api.routes.refresh import RefreshError
from music_dashboard.presentation.api.schemas.merge import (
    MergeCandidatesResponse,
    MergeCommitRequest,
    MergePreview,
    MergeResult,
)

router = APIRouter(prefix="/api/merges/artists", tags=["merge"])

MESSAGES = {
    "invalid_request": (400, "Invalid request"),
    "artist_not_found": (404, "Artist not found"),
    "stale_preview": (409, "Preview is stale; preview again"),
    "cycle": (409, "Merging would create a cycle"),
    "source_not_canonical": (409, "Source is already merged into another artist"),
    "target_not_canonical": (409, "Target is already merged into another artist"),
    "group_too_large": (409, "Merged group would be too large"),
    "idempotency_conflict": (409, "Idempotency key was used for a different request"),
    "editor_auth_unavailable": (503, "Editing is unavailable"),
    "search_unavailable": (503, "Artist search is not ready"),
    "busy": (503, "Busy; try again"),
    "unavailable": (503, "Temporarily unavailable"),
}
ERRORS: dict[int | str, dict[str, Any]] = {
    400: {"model": RefreshError},
    404: {"model": RefreshError},
    409: {"model": RefreshError},
    503: {"model": RefreshError},
}


@lru_cache(maxsize=1)
def merge_engine() -> Engine:
    return create_db_engine(settings.database_url)


def token_key() -> bytes | None:
    signing = editor_auth().signing_key
    return derive_token_key(signing) if signing else None


def service() -> ArtistMerge:
    return ArtistMerge(merge_engine(), token_key)


def typed_error(code: str, details: list[str] | None = None) -> JSONResponse:
    status, message = MESSAGES[code]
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


def failed(exc: Exception) -> JSONResponse:
    if isinstance(exc, MergeFailure):
        code = "editor_auth_unavailable" if exc.code == "signing_unavailable" else exc.code
        return typed_error(code, exc.details)
    if isinstance(exc, SearchUnavailable):
        return typed_error("search_unavailable")
    if isinstance(exc, Busy):
        return typed_error("busy")
    return typed_error("unavailable")


def _offline() -> bool:
    return settings.fixture_mode  # needs a live database


@router.get(
    "/candidates",
    response_model=MergeCandidatesResponse,
    operation_id="searchMergeCandidates",
    responses=ERRORS,
)
async def candidates(
    source_key: Annotated[str, Query(max_length=1100)],
    q: Annotated[str, Query(max_length=400)],
    limit: Annotated[int, Query(ge=1, le=20)] = 10,
) -> Any:
    if _offline():
        return typed_error("unavailable")
    try:
        return ok(await run_in_threadpool(service().candidates, source_key, q, limit))
    except (MergeFailure, SearchUnavailable, Busy, Unavailable) as exc:
        return failed(exc)


@router.get(
    "/preview",
    response_model=MergePreview,
    operation_id="previewMerge",
    responses=ERRORS,
)
async def preview(
    source_key: Annotated[str, Query(max_length=1100)],
    target_key: Annotated[str, Query(max_length=1100)],
) -> Any:
    if _offline():
        return typed_error("unavailable")
    try:
        return ok(await run_in_threadpool(service().preview, source_key, target_key))
    except (MergeFailure, Busy, Unavailable) as exc:
        return failed(exc)


async def _body(request: Request) -> MergeCommitRequest | None:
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
        return MergeCommitRequest.model_validate(json.loads(raw))
    except (ValueError, ValidationError):
        return None


@router.post(
    "",
    response_model=MergeResult,
    status_code=201,
    operation_id="commitMerge",
    # Body is parsed by hand (guard first, 4 KiB cap); publish its schema for generated clients.
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": {"$ref": "#/components/schemas/MergeCommitRequest"}}
            },
        }
    },
    responses={
        200: {"model": MergeResult},
        **ERRORS,
        401: {"model": RefreshError},
        403: {"model": RefreshError},
    },
)
async def commit(request: Request) -> Any:
    # Protected action: unavailable -> origin -> session. Nothing below runs (no body read, no
    # engine) until the gate passes. The passphrase never touches this route.
    if (denied := guard_manual_write(request)) is not None:
        return denied
    if _offline():
        return typed_error("unavailable")
    body = await _body(request)
    if body is None:
        return typed_error("invalid_request")
    try:
        result, created = await run_in_threadpool(service().commit, body)
    except (MergeFailure, Busy, Unavailable) as exc:
        return failed(exc)
    return ok(result, 201 if created else 200)
