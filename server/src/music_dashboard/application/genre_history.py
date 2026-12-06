"""Public genre reads. Contract slice: methods are filled in by the backend lane (T-002)."""

from __future__ import annotations

from fastapi import HTTPException

from music_dashboard.presentation.api.schemas.history import (
    GenreArtistsPage,
    GenreHeatmap,
    GenreSummary,
    GenreTracksPage,
)


class GenreHistory:
    def summary(self, genre_key: str, minutes: bool = False) -> GenreSummary:
        raise HTTPException(503, "Genre data unavailable")

    def artists(
        self, genre_key: str, limit: int = 50, cursor: str | None = None, minutes: bool = False
    ) -> GenreArtistsPage:
        raise HTTPException(503, "Genre data unavailable")

    def tracks(
        self, genre_key: str, limit: int = 50, cursor: str | None = None, minutes: bool = False
    ) -> GenreTracksPage:
        raise HTTPException(503, "Genre data unavailable")

    def heatmap(
        self, genre_key: str, year: int | None = None, tz: str = "UTC", minutes: bool = False
    ) -> GenreHeatmap:
        raise HTTPException(503, "Genre data unavailable")
