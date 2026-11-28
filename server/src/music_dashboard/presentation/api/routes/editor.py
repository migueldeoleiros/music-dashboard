"""Editor unlock: exchange the shared passphrase for a short signed session cookie.

The only protected action is manual refresh; this route never performs it. All responses are
non-cacheable. Origin, availability and throttling are enforced before any hashing.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from music_dashboard.editor_auth import (
    COOKIE_NAME,
    MAX_BODY_BYTES,
    MAX_PASSPHRASE_CHARS,
    NO_STORE,
    SESSION_SECONDS,
    editor_auth,
    error,
    origin_rejected,
    unavailable,
)
from music_dashboard.presentation.api.routes.refresh import RefreshError

router = APIRouter(prefix="/api/editor", tags=["editor"])


class EditorSession(BaseModel):
    unlocked: bool = True
    expires_in: int = SESSION_SECONDS


def _limited() -> JSONResponse:
    return error(429, "rate_limited", "Too many attempts. Try again later.", {"Retry-After": "300"})


async def _passphrase(request: Request) -> str | None:
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > MAX_BODY_BYTES):
        return None
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            return None
    try:
        value = json.loads(body).get("passphrase")
    except (ValueError, AttributeError):
        return None
    if isinstance(value, str) and 0 < len(value) <= MAX_PASSPHRASE_CHARS:
        return value
    return None


@router.post(
    "/session",
    response_model=EditorSession,
    operation_id="unlockEditor",
    responses={
        400: {"model": RefreshError},
        401: {"model": RefreshError},
        403: {"model": RefreshError},
        429: {"model": RefreshError},
        503: {"model": RefreshError},
    },
)
async def unlock(request: Request) -> Any:
    auth = editor_auth()
    if (denied := unavailable(auth)) is not None:
        return denied
    if (denied := origin_rejected(auth, request)) is not None:
        return denied
    if not auth.throttle.admit(auth.client_identity(request)):
        return _limited()
    # The attempt is counted before the body is read or anything is hashed.
    passphrase = await _passphrase(request)
    if passphrase is None:
        return error(400, "invalid_request", "Invalid request")
    if not auth.throttle.try_acquire():  # bounded concurrent Argon2 verifications
        return _limited()
    try:
        if not await run_in_threadpool(auth.verify_passphrase, passphrase):
            return error(401, "invalid_credentials", "Incorrect passphrase")
    finally:
        auth.throttle.release()
    response = JSONResponse(EditorSession().model_dump(), headers=NO_STORE)
    response.set_cookie(
        COOKIE_NAME,
        auth.issue(),
        max_age=SESSION_SECONDS,
        path="/",
        secure=True,
        httponly=True,
        samesite="strict",
    )
    return response
