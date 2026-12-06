"""Public genre page routes (aggregate-only; no event-feed switch)."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query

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
    responses={status: {"model": ErrorResponse} for status in (400, 404, 409, 503)},
)
Limit = Annotated[int, Query(ge=1, le=100)]
Cursor = Annotated[str | None, Query(max_length=256)]
Metric = Annotated[Literal["listens", "minutes"], Query(description="Count listens or minutes")]


def genre_service() -> Any:
    from music_dashboard.application.genre_history import GenreHistory

    return GenreHistory()


@router.get("/{genre_key}", response_model=GenreSummary)
def genre_summary(genre_key: str, metric: Metric = "listens") -> Any:
    return genre_service().summary(genre_key, minutes=metric == "minutes")


@router.get("/{genre_key}/rankings/artists", response_model=GenreArtistsPage)
def genre_artists(
    genre_key: str, limit: Limit = 50, cursor: Cursor = None, metric: Metric = "listens"
) -> Any:
    return genre_service().artists(
        genre_key, limit=limit, cursor=cursor, minutes=metric == "minutes"
    )


@router.get("/{genre_key}/rankings/tracks", response_model=GenreTracksPage)
def genre_tracks(
    genre_key: str, limit: Limit = 50, cursor: Cursor = None, metric: Metric = "listens"
) -> Any:
    return genre_service().tracks(
        genre_key, limit=limit, cursor=cursor, minutes=metric == "minutes"
    )


@router.get("/{genre_key}/heatmap", response_model=GenreHeatmap)
def genre_heatmap(
    genre_key: str,
    year: Annotated[int | None, Query(ge=1, le=9999)] = None,
    tz: Annotated[str, Query(max_length=100)] = "UTC",
    metric: Metric = "listens",
) -> Any:
    return genre_service().heatmap(genre_key, year=year, tz=tz, minutes=metric == "minutes")


@router.get("/{genre_key}/recent", response_model=GenreRecentPage)
def genre_recent(genre_key: str, limit: Limit = 50, cursor: Cursor = None) -> Any:
    return genre_service().recent(genre_key, limit=limit, cursor=cursor)
