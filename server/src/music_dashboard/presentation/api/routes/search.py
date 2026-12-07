"""Public library search (tracks, albums, artists, genres) as one ranked list. Read-only."""

from __future__ import annotations

from dataclasses import asdict
from functools import lru_cache
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from music_dashboard.application.global_search import GlobalSearch, InvalidQuery
from music_dashboard.application.identity_search import SearchUnavailable
from music_dashboard.config import settings
from music_dashboard.infrastructure.persistence.database import create_db_engine
from music_dashboard.presentation.api.schemas.statistics import ErrorResponse

router = APIRouter(
    prefix="/api/search",
    tags=["search"],
    responses={status: {"model": ErrorResponse} for status in (400, 503)},
)
NO_STORE = {"Cache-Control": "no-store"}


class SearchCredit(BaseModel):
    key: str | None
    label: str


class SearchResultItem(BaseModel):
    type: Literal["track", "album", "artist", "genre"]
    key: str
    label: str
    artists: list[SearchCredit]
    album: str | None
    image_url: str | None
    matched_alias: str | None


class SearchResponse(BaseModel):
    items: list[SearchResultItem]


@lru_cache(maxsize=1)
def search_engine() -> Engine:
    return create_db_engine(settings.database_url)


def _error(status: int, code: str, message: str, details: list[str] | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"code": code, "message": message, "details": details or []},
        headers=NO_STORE,
    )


@router.get("", response_model=SearchResponse, operation_id="searchLibrary")
async def search(
    q: Annotated[str, Query(max_length=400, description="2-100 characters after trimming")],
    limit: Annotated[int, Query(ge=1, le=20)] = 20,
) -> Any:
    if settings.fixture_mode:
        return _error(503, "search_unavailable", "Search is not ready")
    try:
        items = await run_in_threadpool(GlobalSearch(search_engine()).run, q, limit)
    except InvalidQuery:
        return _error(400, "invalid_request", "Invalid request parameters", ["q: invalid query"])
    except (SearchUnavailable, SQLAlchemyError):
        return _error(503, "search_unavailable", "Search is not ready")
    body = SearchResponse(items=[SearchResultItem.model_validate(asdict(i)) for i in items])
    return JSONResponse(content=body.model_dump(mode="json"), headers=NO_STORE)
