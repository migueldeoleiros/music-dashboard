"""Statistics snapshot tables (migration 0012). Core tables: fact tables have no natural row id.

Writer-owned; the API role has SELECT only. Every row carries `generation_id`.
"""

from __future__ import annotations

from sqlalchemy import (
    REAL,
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    Float,
    Index,
    Integer,
    Numeric,
    PrimaryKeyConstraint,
    Table,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import UUID

from .base import Base

_md = Base.metadata


def _fact(name: str, *columns: Column, index: bool = True) -> Table:  # type: ignore[type-arg]
    table = Table(
        name,
        _md,
        Column("generation_id", BigInteger, nullable=False),
        Column("id", BigInteger, nullable=False),
        *columns,
    )
    if index:
        Index(f"{name}_gen_id", table.c.generation_id, table.c.id)
    return table


StatsGeneration = Table(
    "stats_generation",
    _md,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("built_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("source_ingestion", BigInteger, nullable=False),
    Column("source_enrichment", BigInteger, nullable=False),
    Column("source_identity", BigInteger, nullable=False),
    Column("source_last_updated", DateTime(timezone=True)),
    Column("status", Text, nullable=False),
    Column("listen_count", Integer),
    Column("build_seconds", REAL),
    CheckConstraint("status IN ('building', 'published', 'retired')", name="status"),
)
Index("stats_generation_status", StatsGeneration.c.status, StatsGeneration.c.id.desc())

StatsListen = Table(
    "stats_listen",
    _md,
    Column("generation_id", BigInteger, nullable=False),
    Column("id", BigInteger, nullable=False),
    Column("listened_at", DateTime(timezone=True), nullable=False),
    Column("w_min", Float(53), nullable=False),
    Column("recording_mbid", UUID(as_uuid=True)),
    Column("release_mbid", UUID(as_uuid=True)),
    Column("release_group_mbid", UUID(as_uuid=True)),
    Column("artist_name", Text),
    Column("track_name", Text),
    Column("release_name", Text),
    PrimaryKeyConstraint("generation_id", "id"),
)
Index("stats_listen_time", StatsListen.c.generation_id, StatsListen.c.listened_at)

StatsArtist = _fact(
    "stats_artist",
    Column("key", Text, nullable=False),
    Column("label", Text),
    Column("mbid", Text),
    Column("state", Text, nullable=False),
    Column("weight", Numeric, nullable=False),
)
StatsTrack = _fact(
    "stats_track",
    Column("key", Text, nullable=False),
    Column("label", Text),
    Column("mbid", Text),
    Column("state", Text, nullable=False),
)
StatsAlbum = _fact(
    "stats_album",
    Column("key", Text, nullable=False),
    Column("label", Text),
    Column("mbid", Text),
    Column("state", Text, nullable=False),
)
StatsGenre = _fact(
    "stats_genre",
    Column("key", Text, nullable=False),
    Column("label", Text),
    Column("mbid", Text),
    Column("state", Text, nullable=False),
    Column("weight", Numeric, nullable=False),
)
StatsGenreRank = _fact(
    "stats_genre_rank",
    Column("key", Text, nullable=False),
    Column("label", Text),
    Column("mbid", Text, nullable=False),
    Column("state", Text, nullable=False),
)
StatsCountry = _fact(
    "stats_country",
    Column("key", Text, nullable=False),
    Column("mbid", UUID(as_uuid=True), nullable=False),
    Column("code", Text, nullable=False),
    Column("n", Integer, nullable=False),
)
StatsLabelEvidence = Table(
    "stats_label_evidence",
    _md,
    Column("generation_id", BigInteger, nullable=False),
    Column("kind", Text, nullable=False),
    Column("entity_id", UUID(as_uuid=True), nullable=False),
    Column("folded", Text, nullable=False),
    Column("title", Text, nullable=False),
    Column("src", Text, nullable=False),
)
Index(
    "stats_label_evidence_gen_ent",
    StatsLabelEvidence.c.generation_id,
    StatsLabelEvidence.c.kind,
    StatsLabelEvidence.c.entity_id,
)
