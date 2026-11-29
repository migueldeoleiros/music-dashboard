"""Wire DTOs of the song/album merge API (contract entity-merge-songs-albums.md §3, §7.3, §8).

Field order matches the frozen fixtures in contracts/fixtures/entity-merge-songs-albums/.
"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from music_dashboard.presentation.api.schemas.merge import (
    ContractModel,
    MatchClass,
    MergeDisplayDefaults,
    Side,
)

ItemType = Literal["song", "album"]
UnavailableCode = Literal[
    "missing_title", "missing_artist", "ambiguous_artist", "check_unavailable"
]
Scope = Literal["artist", "all"]


class ItemAction(ContractModel):
    """Exactly one of merge_source_key / unavailable_code is non-null (§3.1)."""

    entity_type: ItemType
    merge_source_key: str | None
    unavailable_code: UnavailableCode | None
    unavailable_reason: str | None = Field(default=None, max_length=140)


class ItemMergeMember(ContractModel):
    key: str
    label: str
    artists: list[str]


class ItemMergeCandidate(ContractModel):
    key: str
    label: str
    kind: Literal["mbid", "name"]
    mbid: str | None
    listens: int
    alternate_labels: list[str] = Field(max_length=3)
    matched_alias: str | None
    match: MatchClass
    artists: list[str] = Field(max_length=3)
    album: str | None
    first_year: int | None
    last_year: int | None
    track_count: int | None
    duration_ms: int | None
    group_size: int
    image_url: str | None


class ItemMergeIdentity(ContractModel):
    key: str
    label: str
    kind: Literal["mbid", "name"]
    mbid: str | None
    listens: int
    alternate_labels: list[str] = Field(max_length=3)
    artists: list[str] = Field(max_length=3)
    album: str | None
    first_year: int | None
    last_year: int | None
    track_count: int | None
    duration_ms: int | None
    group_size: int
    image_url: str | None
    members: list[ItemMergeMember] = Field(max_length=10)
    image_source: Literal["own", "fallback", "none"]
    is_canonical: bool


class ItemMergeCandidatesResponse(ContractModel):
    items: list[ItemMergeCandidate]
    truncated: bool
    search_mode: Literal["fuzzy", "prefix"]
    scope: Scope
    mapping_version: str


class ItemMergeImpact(ContractModel):
    listens_source: int
    listens_target: int
    group_size_after: int


class SeparationAtom(ContractModel):
    atom: str
    label: str
    artists: list[str]
    year: int | None


class SeparationPair(ContractModel):
    separation_id: int
    a: SeparationAtom
    b: SeparationAtom


class ItemMergeWarning(ContractModel):
    code: Literal["different_artist", "different_title", "group_moves", "separation_conflict"]
    message: str
    severity: Literal["info", "override_required"]
    separation_ids: list[int]
    pairs: list[SeparationPair]


class ItemMergePreview(ContractModel):
    source: ItemMergeIdentity
    target: ItemMergeIdentity
    direction: Literal["source_into_target"] = "source_into_target"
    mapping_version: str
    impact: ItemMergeImpact
    warnings: list[ItemMergeWarning]
    preview_token: str
    expires_in: int
    display_defaults: MergeDisplayDefaults = MergeDisplayDefaults()


class ItemMergeCommitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_key: str
    target_key: str
    preview_token: str = Field(max_length=2048)
    mapping_version: str = Field(pattern=r"^[0-9]{1,18}$")
    idempotency_key: UUID
    display_name_from: Side = "target"
    display_image_from: Side = "target"
    override_separation_ids: list[int] = Field(default_factory=list, max_length=200)


class ItemMergeResult(ContractModel):
    operation_id: int
    source_key: str
    target_key: str
    canonical_key: str
    mapping_version: str
    replayed: bool
    status: Literal["active", "undone"]
    display_name_from: Side
    display_image_from: Side
    display_name_key: str
    display_image_key: str
    entity_type: ItemType
    overridden_separation_ids: list[int]
