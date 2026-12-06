"""Public genre page routes (aggregate-only; no event-feed switch)."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse

from music_dashboard.domain.statistics.policies import SnapshotExpired
from music_dashboard.presentation.api.schemas.history import (
    GenreArtistsPage,
    GenreHeatmap,
    GenreRecentPage,
    GenreSummary,
    GenreTracksPage,
)
from music_dashboard.presentation.api.schemas.statistics import ErrorResponse

router = APIRouter(
    prefix="/api/genres",
    tags=["genre-history"],
    responses={status: {"model": ErrorResponse} for status in (400, 404, 409, 410, 503)},
)
Limit = Annotated[int, Query(ge=1, le=100)]
Cursor = Annotated[str | None, Query(max_length=256)]
Metric = Annotated[Literal["listens", "minutes"], Query(description="Count listens or minutes")]


Pin = Annotated[
    int | None,
    Query(ge=1, description="Statistics snapshot id to pin; 410 if retired or unknown"),
]


def pinned(call: Any) -> Any:
    """Run a service call; a retired/unknown pin answers 410 with the current snapshot id."""
    try:
        return call()
    except SnapshotExpired as exc:
        return JSONResponse(
            status_code=410,
            content={
                "code": "snapshot_expired",
                "message": "Statistics snapshot expired",
                "details": [],
                "current_snapshot_id": exc.current_id,
            },
        )


def genre_service() -> Any:
    from music_dashboard.application.genre_history import GenreHistory

    return GenreHistory()


@router.get("/{genre_key}", response_model=GenreSummary)
def genre_summary(genre_key: str, metric: Metric = "listens", snapshot: Pin = None) -> Any:
    return pinned(
        lambda: genre_service().summary(genre_key, minutes=metric == "minutes", snapshot=snapshot)
    )


@router.get("/{genre_key}/rankings/artists", response_model=GenreArtistsPage)
def genre_artists(
    genre_key: str,
    limit: Limit = 50,
    cursor: Cursor = None,
    metric: Metric = "listens",
    snapshot: Pin = None,
) -> Any:
    return pinned(
        lambda: genre_service().artists(
            genre_key, limit=limit, cursor=cursor, minutes=metric == "minutes", snapshot=snapshot
        )
    )


@router.get("/{genre_key}/rankings/tracks", response_model=GenreTracksPage)
def genre_tracks(
    genre_key: str,
    limit: Limit = 50,
    cursor: Cursor = None,
    metric: Metric = "listens",
    snapshot: Pin = None,
) -> Any:
    return pinned(
        lambda: genre_service().tracks(
            genre_key, limit=limit, cursor=cursor, minutes=metric == "minutes", snapshot=snapshot
        )
    )


@router.get("/{genre_key}/heatmap", response_model=GenreHeatmap)
def genre_heatmap(
    genre_key: str,
    year: Annotated[int | None, Query(ge=1, le=9999)] = None,
    tz: Annotated[str, Query(max_length=100)] = "UTC",
    metric: Metric = "listens",
    snapshot: Pin = None,
) -> Any:
    return pinned(
        lambda: genre_service().heatmap(
            genre_key, year=year, tz=tz, minutes=metric == "minutes", snapshot=snapshot
        )
    )


@router.get("/{genre_key}/recent", response_model=GenreRecentPage)
def genre_recent(
    genre_key: str, limit: Limit = 50, cursor: Cursor = None, snapshot: Pin = None
) -> Any:
    return pinned(
        lambda: genre_service().recent(genre_key, limit=limit, cursor=cursor, snapshot=snapshot)
    )
