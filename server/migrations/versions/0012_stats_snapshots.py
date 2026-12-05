"""statistics snapshots: generation-scoped resolved facts (contract v1, stats-snapshots spec)

Every table carries `generation_id`. Ids are immutable; the writer (worker) owns all tables, the
API role has SELECT only. Newest `published` stats_generation row is current. Old generations
are `retired` first (readers get 410), then their rows are deleted in batches by the worker.

Revision ID: 0012
Revises: 0011
"""

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None

FACT_TABLES = (
    "stats_listen",
    "stats_artist",
    "stats_track",
    "stats_album",
    "stats_genre",
    "stats_genre_rank",
    "stats_country",
    "stats_label_evidence",
)
ALL_TABLES = ("stats_generation", *FACT_TABLES)

# generation_id is the leading column of every primary key / index, no FK on purpose:
# batched cleanup deletes fact rows before the (tombstone) generation row is touched.
DDL = [
    """CREATE TABLE public.stats_generation (
        id bigserial CONSTRAINT pk_stats_generation PRIMARY KEY,
        built_at timestamptz NOT NULL DEFAULT now(),
        source_ingestion bigint NOT NULL,
        source_enrichment bigint NOT NULL,
        source_identity bigint NOT NULL,
        source_last_updated timestamptz,
        status text NOT NULL CONSTRAINT ck_stats_generation_status
          CHECK (status IN ('building', 'published', 'retired')),
        listen_count int,
        build_seconds real)""",
    "CREATE INDEX stats_generation_status ON public.stats_generation (status, id DESC)",
    """CREATE TABLE public.stats_listen (
        generation_id bigint NOT NULL, id bigint NOT NULL, listened_at timestamptz NOT NULL,
        w_min double precision NOT NULL,
        recording_mbid uuid, release_mbid uuid, release_group_mbid uuid,
        artist_name text, track_name text, release_name text,
        CONSTRAINT pk_stats_listen PRIMARY KEY (generation_id, id))""",
    "CREATE INDEX stats_listen_time ON public.stats_listen (generation_id, listened_at)",
    """CREATE TABLE public.stats_artist (
        generation_id bigint NOT NULL, id bigint NOT NULL, key text NOT NULL, label text,
        mbid text, state text NOT NULL, weight numeric NOT NULL)""",
    """CREATE TABLE public.stats_track (
        generation_id bigint NOT NULL, id bigint NOT NULL, key text NOT NULL, label text,
        mbid text, state text NOT NULL)""",
    """CREATE TABLE public.stats_album (
        generation_id bigint NOT NULL, id bigint NOT NULL, key text NOT NULL, label text,
        mbid text, state text NOT NULL)""",
    """CREATE TABLE public.stats_genre (
        generation_id bigint NOT NULL, id bigint NOT NULL, key text NOT NULL, label text,
        mbid text, state text NOT NULL, weight numeric NOT NULL)""",
    # Rankings-only genre facts: DISTINCT genre per listen, weight is read-time (1 or w_min).
    """CREATE TABLE public.stats_genre_rank (
        generation_id bigint NOT NULL, id bigint NOT NULL, key text NOT NULL, label text,
        mbid text NOT NULL, state text NOT NULL)""",
    """CREATE TABLE public.stats_country (
        generation_id bigint NOT NULL, id bigint NOT NULL, key text NOT NULL, mbid uuid NOT NULL,
        code text NOT NULL, n int NOT NULL)""",
    # Ranking label evidence (ALBUM_RANKING / TRACK_RANKING), one row per (entity id, distinct
    # folded name) over ALL history; history wins over cache per id (resolved at build time).
    # kind: 'release' | 'release_group' (albums), 'recording' (tracks, history only).
    # Range-dependent decisions (which buckets are unnamed, conflicts across a bucket's ids)
    # stay at read time: group by the bucket's ids over the selected range.
    """CREATE TABLE public.stats_label_evidence (
        generation_id bigint NOT NULL, kind text NOT NULL CHECK (kind IN
          ('release', 'release_group', 'recording')),
        entity_id uuid NOT NULL, folded text NOT NULL, title text NOT NULL,
        src text NOT NULL CHECK (src IN ('history', 'cache')))""",
]
INDEXES = [
    f"CREATE INDEX {t}_gen_id ON public.{t} (generation_id, id)"
    for t in ("stats_artist", "stats_track", "stats_album", "stats_genre", "stats_genre_rank")
] + [
    "CREATE INDEX stats_country_gen_id ON public.stats_country (generation_id, id)",
    "CREATE INDEX stats_label_evidence_gen_ent ON public.stats_label_evidence "
    "(generation_id, kind, entity_id)",
]


def upgrade() -> None:
    for stmt in DDL + INDEXES:
        op.execute(stmt)
    tables = ", ".join(f"public.{t}" for t in ALL_TABLES)
    op.execute(f"REVOKE ALL ON {tables} FROM PUBLIC, music_api")
    op.execute("REVOKE ALL ON SEQUENCE public.stats_generation_id_seq FROM PUBLIC, music_api")
    op.execute(f"GRANT SELECT ON {tables} TO music_api")
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {tables} TO music_writer")
    op.execute("GRANT USAGE, SELECT ON SEQUENCE public.stats_generation_id_seq TO music_writer")


def downgrade() -> None:
    for t in reversed(ALL_TABLES):
        op.execute(f"DROP TABLE IF EXISTS public.{t}")
