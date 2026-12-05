from dataclasses import replace
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from fastapi.responses import JSONResponse

from music_dashboard.application.get_statistics import GetStatistics
from music_dashboard.domain.statistics.models import StatisticsFilter
from music_dashboard.domain.statistics.policies import (
    COUNTRY_ARTISTS_FAMILY,
    SUMMARY_FAMILY,
    InvalidStatisticsRequest,
    SnapshotExpired,
    StatisticsUnavailable,
)
from music_dashboard.presentation.api.dependencies import (
    get_statistics,
    statistics_filter,
    summary_filter,
)
from music_dashboard.presentation.api.schemas.statistics import (
    CountryResponse,
    ErrorResponse,
    EvolutionResponse,
    HeatmapResponse,
    PieResponse,
    RankingResponse,
    SummaryResponse,
)

router = APIRouter(
    prefix="/api",
    tags=["statistics"],
    responses={400: {"model": ErrorResponse}, 410: {"model": ErrorResponse}},
)


Pin = Annotated[
    int | None,
    Query(ge=1, description="Statistics snapshot id to pin; 410 if retired or unknown"),
]


def run(
    use_case: GetStatistics, family: str, filters: StatisticsFilter, snapshot: int | None = None
) -> Any:
    try:
        return use_case.execute(family, filters, snapshot)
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
    except InvalidStatisticsRequest as exc:
        raise HTTPException(400, str(exc)) from None
    except StatisticsUnavailable:
        return JSONResponse(
            status_code=503,
            content={
                "code": "unavailable",
                "message": "Statistics temporarily unavailable",
                "details": [],
            },
        )


def endpoint(family: str) -> Any:
    def get(
        filters: Annotated[StatisticsFilter, Depends(statistics_filter)],
        use_case: Annotated[GetStatistics, Depends(get_statistics)],
        snapshot: Pin = None,
    ) -> Any:
        # `limit` only caps rankings; pies and evolution both select by share (>= 1%).
        return run(use_case, family, filters, snapshot)

    return get


def country_artists(
    code: Annotated[str, Path(description="Uppercase ISO 3166-1 alpha-2 country code")],
    filters: Annotated[StatisticsFilter, Depends(statistics_filter)],
    use_case: Annotated[GetStatistics, Depends(get_statistics)],
    snapshot: Pin = None,
) -> Any:
    # Invalid code -> 400 via the use case (never 404/422), before any database access.
    return run(use_case, COUNTRY_ARTISTS_FAMILY, replace(filters, country_code=code), snapshot)


for family, response in (
    ("rankings/artists", RankingResponse),
    ("rankings/albums", RankingResponse),
    ("rankings/tracks", RankingResponse),
    ("rankings/genres", RankingResponse),
    ("heatmap", HeatmapResponse),
    ("countries", CountryResponse),
    ("evolution/artists", EvolutionResponse),
    ("evolution/genres", EvolutionResponse),
    ("pies/artists", PieResponse),
    ("pies/genres", PieResponse),
):
    router.add_api_route(
        f"/{family}",
        endpoint(family),
        methods=["GET"],
        response_model=response,
        operation_id=family.replace("/", "_"),
    )


def summary(
    filters: Annotated[StatisticsFilter, Depends(summary_filter)],
    use_case: Annotated[GetStatistics, Depends(get_statistics)],
    snapshot: Pin = None,
) -> Any:
    return run(use_case, SUMMARY_FAMILY, filters, snapshot)


router.add_api_route(
    "/summary",
    summary,
    methods=["GET"],
    response_model=SummaryResponse,
    operation_id="summary",
)

router.add_api_route(
    "/countries/{code}/artists",
    country_artists,
    methods=["GET"],
    response_model=RankingResponse,
    operation_id="countries_artists",
)
