"""Durable entity-merge records and derived read models (contract entity-merge.md §3, §12).

`entity_merge_ops` is host-only audit (no API grant). The effective map and the identity
index/words/search state are API-readable; only the SECURITY DEFINER functions (migration 0010)
and the host tool write them.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    LargeBinary,
    SmallInteger,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class EntityMergeOp(Base):
    __tablename__ = "entity_merge_ops"
    __table_args__ = (
        UniqueConstraint("idempotency_key"),
        CheckConstraint("entity_type IN ('artist','song','album')", name="entity_type"),
        CheckConstraint("kind IN ('merge','separation')", name="kind"),
        CheckConstraint("kind = 'merge' OR entity_type IN ('song','album')", name="kind_type"),
        CheckConstraint(
            "kind <> 'separation' OR source_key < target_key COLLATE \"C\"",
            name="separation_order",
        ),
        CheckConstraint("source_key <> target_key", name="distinct"),
        CheckConstraint("status IN ('active','undone')", name="status"),
        CheckConstraint("created_via IN ('editor','host')", name="created_via"),
        CheckConstraint("length(undone_reason) <= 200", name="reason"),
        CheckConstraint("display_name_from IN ('source','target')", name="name_from"),
        CheckConstraint("display_image_from IN ('source','target')", name="image_from"),
        Index(
            "ux_merge_active_source",
            "entity_type",
            "source_key",
            unique=True,
            postgresql_where=text("status = 'active' AND kind = 'merge'"),
        ),
        Index(
            "ux_separation_active",
            "entity_type",
            "source_key",
            "target_key",
            unique=True,
            postgresql_where=text("status = 'active' AND kind = 'separation'"),
        ),
        Index(
            "ix_entity_merge_ops_target",
            "entity_type",
            "target_key",
            postgresql_where=text("status = 'active'"),
        ),
    )
    op_id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    entity_type: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text, server_default=text("'merge'"))
    source_key: Mapped[str] = mapped_column(Text)
    target_key: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default=text("'active'"))
    idempotency_key: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    request_digest: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    created_via: Mapped[str] = mapped_column(Text)
    undone_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    undone_reason: Mapped[str | None] = mapped_column(Text)
    display_name_from: Mapped[str] = mapped_column(Text, server_default=text("'target'"))
    display_image_from: Mapped[str] = mapped_column(Text, server_default=text("'target'"))
    display_name_key: Mapped[str] = mapped_column(Text)
    display_image_key: Mapped[str] = mapped_column(Text)
    version_at_create: Mapped[int] = mapped_column(BigInteger)
    scope: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))


class EntityEffectiveMap(Base):
    """Every group member INCLUDING the root (self row); ungrouped keys have no row."""

    __tablename__ = "entity_effective_map"
    __table_args__ = (
        Index("ix_entity_effective_map_entity_type_canonical_key", "entity_type", "canonical_key"),
    )
    entity_type: Mapped[str] = mapped_column(Text, primary_key=True)
    member_key: Mapped[str] = mapped_column(Text, primary_key=True)
    canonical_key: Mapped[str] = mapped_column(Text)
    canonical_label: Mapped[str] = mapped_column(Text)
    meta_mbid: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    depth: Mapped[int] = mapped_column(SmallInteger)
    display_name_key: Mapped[str] = mapped_column(Text)
    display_image_key: Mapped[str] = mapped_column(Text)


class EntityIdentityIndex(Base):
    __tablename__ = "entity_identity_index"
    __table_args__ = (
        CheckConstraint("kind IN ('mbid','name')", name="kind"),
        CheckConstraint("cardinality(labels) <= 5", name="labels"),
        Index(
            "ix_entity_identity_index_fold",
            "entity_type",
            "fold",
            postgresql_ops={"fold": "text_pattern_ops"},
        ),
        Index(
            "ix_entity_identity_index_artist_fold",
            "entity_type",
            "artist_fold",
            "fold",
            postgresql_where=text("artist_fold IS NOT NULL"),
        ),
        Index(
            "ix_entity_identity_index_artist_keys",
            "artist_keys",
            postgresql_using="gin",
            postgresql_where=text("artist_keys IS NOT NULL"),
        ),
    )
    entity_type: Mapped[str] = mapped_column(Text, primary_key=True)
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    kind: Mapped[str] = mapped_column(Text)
    mbid: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    fold: Mapped[str] = mapped_column(Text)
    label: Mapped[str] = mapped_column(Text)
    labels: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{}'"))
    listens: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    first_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # song/album atoms only (contract entity-merge-songs-albums §9.1)
    artist_fold: Mapped[str | None] = mapped_column(Text)
    artist_label: Mapped[str | None] = mapped_column(Text)
    artist_keys: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    album_label: Mapped[str | None] = mapped_column(Text)
    track_count: Mapped[int | None] = mapped_column(Integer)
    duration_ms: Mapped[int | None] = mapped_column(Integer)


class EntityIdentityWord(Base):
    __tablename__ = "entity_identity_words"
    __table_args__ = (
        Index(
            "ix_entity_identity_words_word",
            "entity_type",
            "word",
            "key",
            postgresql_ops={"word": "text_pattern_ops"},
        ),
    )
    entity_type: Mapped[str] = mapped_column(Text, primary_key=True)
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    word: Mapped[str] = mapped_column(Text, primary_key=True)
    field: Mapped[int] = mapped_column(SmallInteger, primary_key=True, server_default=text("0"))


class EntitySearchState(Base):
    __tablename__ = "entity_search_state"
    entity_type: Mapped[str] = mapped_column(Text, primary_key=True)
    index_ready: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    trgm_ready: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    projection_ready: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    backfill_cursor: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class EntityMergeOverride(Base):
    """Host/audit link: a merge op acknowledged a separation (no API grant)."""

    __tablename__ = "entity_merge_overrides"
    op_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("entity_merge_ops.op_id"), primary_key=True
    )
    separation_op_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("entity_merge_ops.op_id"), primary_key=True
    )


class EntitySeparationRule(Base):
    """Derived mirror of active separations (rebuilt with the effective map)."""

    __tablename__ = "entity_separation_rules"
    __table_args__ = (Index("ix_entity_separation_rules_hi", "entity_type", "atom_hi"),)
    entity_type: Mapped[str] = mapped_column(Text, primary_key=True)
    atom_lo: Mapped[str] = mapped_column(Text, primary_key=True)
    atom_hi: Mapped[str] = mapped_column(Text, primary_key=True)
    op_id: Mapped[int] = mapped_column(BigInteger)


class EntityRowProjection(Base):
    """(Atom, legacy key) membership -> row key (item stage, then manual map)."""

    __tablename__ = "entity_row_projection"
    __table_args__ = (
        CheckConstraint("entity_type IN ('song','album')", name="entity_type"),
        Index("ix_entity_row_projection_row", "entity_type", "row_key"),
        Index("ix_entity_row_projection_legacy", "entity_type", "legacy_key"),
    )
    entity_type: Mapped[str] = mapped_column(Text, primary_key=True)
    atom: Mapped[str] = mapped_column(Text, primary_key=True)
    legacy_key: Mapped[str] = mapped_column(Text, primary_key=True)
    auto_key: Mapped[str] = mapped_column(Text)
    row_key: Mapped[str] = mapped_column(Text)
    dominant_occurrences: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    occurrences: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    is_dominant: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))


class EntityBucketPrimary(Base):
    """Exact distinct position-0 identities per id-less bucket (eligibility rule 3)."""

    __tablename__ = "entity_bucket_primary"
    __table_args__ = (
        CheckConstraint("entity_type IN ('song','album')", name="entity_type"),
        CheckConstraint("cardinality(primary_keys) <= 3", name="keys"),
    )
    entity_type: Mapped[str] = mapped_column(Text, primary_key=True)
    bucket_key: Mapped[str] = mapped_column(Text, primary_key=True)
    distinct_primary: Mapped[int] = mapped_column(Integer)
    primary_keys: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{}'"))
