"""Additive public artist/history DTOs. Never inherit aggregate freshness fields."""

from typing import Literal

from pydantic import Field

from music_dashboard.presentation.api.schemas.merge import GenreRef
from music_dashboard.presentation.api.schemas.merge_items import ItemAction
from music_dashboard.presentation.api.schemas.statistics import (
    ContractModel,
    HeatmapCell,
    SnapshotInfo,
)


class ArtistCredit(ContractModel):
    key: str | None
    label: str


class ArtistCredits(ContractModel):
    # `artists`: credits of the first requested key (single-key compatibility).
    # `credits`: every requested key -> its reliable credits (empty when unresolvable).
    artists: list[ArtistCredit]
    credits: dict[str, list[ArtistCredit]]


class PublicSong(ContractModel):
    title: str
    artists: list[ArtistCredit]
    album: str | None = None
    image_url: str | None = None
    action: ItemAction | None = None


class HistoryItem(PublicSong):
    # Calendar label only: no date/time or internal listen identity.
    group: str


class HistoryPage(ContractModel):
    items: list[HistoryItem]
    next_cursor: str | None
    generation: str
    timezone: str


class ArtistSummary(ContractModel):
    key: str  # canonical root
    resolved_from: str | None = None  # requested key when it differs from `key`
    label: str
    image_url: str | None = None
    genres: list[str]
    genre_refs: list[GenreRef] = []  # same order as `genres`
    total_listens: int = Field(ge=0)


class ArtistRankedItem(ContractModel):
    key: str
    label: str
    listens: int = Field(ge=0)
    image_url: str | None = None
    action: ItemAction | None = None


class ArtistRankingPage(ContractModel):
    dimension: Literal["albums", "tracks"]
    artist_key: str
    resolved_from: str | None = None
    items: list[ArtistRankedItem]
    next_cursor: str | None
    generation: str


class ArtistHeatmap(ContractModel):
    artist_key: str
    resolved_from: str | None = None
    year: int
    years: list[int]
    timezone: str
    week_starts_on: Literal["monday"] = "monday"
    cells: list[HeatmapCell]


class GenreSummary(ContractModel):
    key: str  # genre MBID
    label: str
    # Plays counted for this genre (dashboard ranking rule); metric-weighted, all-time.
    total_listens: int = Field(ge=0)
    # Stats snapshot that served the counts; null on the live path.
    snapshot: SnapshotInfo | None = None


class GenreArtistItem(ContractModel):
    key: str
    label: str
    listens: int = Field(ge=0)
    image_url: str | None = None
    # True: tagged with this genre but no play is counted for it (listens == 0).
    tagged_only: bool


class GenreArtistsPage(ContractModel):
    genre_key: str
    items: list[GenreArtistItem]
    next_cursor: str | None
    generation: str


class GenreTracksPage(ContractModel):
    genre_key: str
    items: list[ArtistRankedItem]
    next_cursor: str | None
    generation: str


class GenreRecentPage(ContractModel):
    genre_key: str
    items: list[PublicSong]
    next_cursor: str | None
    generation: str


class GenreHeatmap(ContractModel):
    genre_key: str
    year: int
    years: list[int]
    timezone: str
    week_starts_on: Literal["monday"] = "monday"
    cells: list[HeatmapCell]


class ArtistRecentPage(ContractModel):
    artist_key: str
    resolved_from: str | None = None
    items: list[PublicSong]
    next_cursor: str | None
    generation: str
