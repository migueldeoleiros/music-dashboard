"""Wire DTOs of the artist merge API (contract entity-merge.md §4, §12.3, §12.5.8).

Field order matches the frozen fixtures in contracts/fixtures/entity-merge/.
"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

MatchClass = Literal["exact", "prefix", "word_prefix", "substring", "fuzzy"]
Side = Literal["source", "target"]


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GenreRef(ContractModel):
    """Stable link target for a recognized genre; `key` is the genre MBID."""

    key: str
    label: str


class MergeMember(ContractModel):
    key: str
    label: str


class MergeCandidate(ContractModel):
    key: str
    label: str
    kind: Literal["mbid", "name"]
    mbid: str | None
    listens: int
    alternate_labels: list[str]
    matched_alias: str | None
    match: MatchClass
    country: str | None
    genres: list[str]
    genre_refs: list[GenreRef] = []  # same order as `genres`
    sample_albums: list[str]
    first_year: int | None
    last_year: int | None
    group_size: int
    image_url: str | None


class MergeIdentity(ContractModel):
    key: str
    label: str
    kind: Literal["mbid", "name"]
    mbid: str | None
    listens: int
    alternate_labels: list[str]
    country: str | None
    genres: list[str]
    genre_refs: list[GenreRef] = []  # same order as `genres`
    sample_albums: list[str]
    first_year: int | None
    last_year: int | None
    group_size: int
    image_url: str | None
    members: list[MergeMember] = Field(max_length=10)
    image_source: Literal["own", "fallback", "none"]
    is_canonical: bool


class MergeCandidatesResponse(ContractModel):
    items: list[MergeCandidate]
    truncated: bool
    search_mode: Literal["fuzzy", "prefix"]
    mapping_version: str


class MergeImpact(ContractModel):
    listens_source: int
    listens_target: int
    listens_with_both: int
    group_size_after: int


class MergeWarning(ContractModel):
    code: str
    message: str


class MergeDisplayDefaults(ContractModel):
    name_from: Side = "target"
    image_from: Side = "target"


class MergePreview(ContractModel):
    source: MergeIdentity
    target: MergeIdentity
    direction: Literal["source_into_target"] = "source_into_target"
    mapping_version: str
    impact: MergeImpact
    warnings: list[MergeWarning]
    preview_token: str
    expires_in: int
    display_defaults: MergeDisplayDefaults = MergeDisplayDefaults()


class MergeCommitRequest(ContractModel):
    source_key: str
    target_key: str
    preview_token: str = Field(max_length=2048)
    mapping_version: str = Field(pattern=r"^[0-9]{1,18}$")
    idempotency_key: UUID
    display_name_from: Side = "target"
    display_image_from: Side = "target"


class MergeResult(ContractModel):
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
