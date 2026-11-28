# ruff: noqa: E501
"""Helpers for the merge/search integration tests (disposable DB only)."""

from __future__ import annotations

import re
import uuid

from sqlalchemy import text

from music_dashboard.domain.identity_keys import fold

SPLIT = re.compile(r"[\s\-_.,;:/&()\[\]\"'+!?*]+")
TRGM_INDEX = "ix_entity_identity_index_fold_trgm"


def seed_identity(c, label, listens=1, key=None, mbid=None, labels=None, fy=2020, ly=2025):
    """Insert one index row (+ word rows) directly. Returns the key."""
    key = key or (mbid and str(mbid)) or "name:" + fold(label)
    names = list(dict.fromkeys([label, *(labels or [])]))
    c.execute(
        text(
            """INSERT INTO entity_identity_index
               (entity_type, key, kind, mbid, fold, label, labels, listens, first_at, last_at)
               VALUES ('artist', :k, :kind, CAST(:m AS uuid), :f, :l, :ls, :n,
                       make_timestamptz(:fy,1,1,0,0,0,'UTC'), make_timestamptz(:ly,6,1,0,0,0,'UTC'))"""
        ),
        {
            "k": key,
            "kind": "mbid" if mbid else "name",
            "m": str(mbid) if mbid else None,
            "f": fold(label),
            "l": label,
            "ls": names,
            "n": listens,
            "fy": fy,
            "ly": ly,
        },
    )
    words = {w for n in names for w in SPLIT.split(fold(n)) if w}
    for w in words:
        c.execute(
            text(
                "INSERT INTO entity_identity_words VALUES ('artist', :w, :k) ON CONFLICT DO NOTHING"
            ),
            {"w": w, "k": key},
        )
    return key


def set_state(c, index_ready=True, trgm_ready=False):
    c.execute(
        text("UPDATE entity_search_state SET index_ready=:i, trgm_ready=:t"),
        {"i": index_ready, "t": trgm_ready},
    )


def try_enable_trgm(engine) -> bool:
    """Create pg_trgm + the GIN index as the admin; False when the extension is unavailable."""
    auto = engine.execution_options(isolation_level="AUTOCOMMIT")
    try:
        with auto.connect() as c:
            c.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
            c.execute(
                text(
                    f"CREATE INDEX IF NOT EXISTS {TRGM_INDEX} "
                    "ON public.entity_identity_index USING gin (fold gin_trgm_ops)"
                )
            )
    except Exception:
        return False
    return True


def add_listen(c, name, mbid=None, album="al", at="2026-01-01T00:00:00Z", credits=True, title="t"):
    lid = c.execute(
        text(
            """INSERT INTO listens(user_name,listened_at,recording_msid,track_name,artist_name,release_name)
               VALUES ('t',CAST(:at AS timestamptz),CAST(:m AS uuid),:title,:n,:al) RETURNING id"""
        ),
        {"at": at, "m": str(uuid.uuid4()), "n": name, "al": album, "title": title},
    ).scalar_one()
    if credits:
        c.execute(
            text("INSERT INTO listen_artists VALUES (:l,0,:n,CAST(:m AS uuid))"),
            {"l": lid, "n": name, "m": str(mbid) if mbid else None},
        )
    return lid


def add_credit(c, listen_id, position, name, mbid=None):
    c.execute(
        text("INSERT INTO listen_artists VALUES (:l,:p,:n,CAST(:m AS uuid))"),
        {"l": listen_id, "p": position, "n": name, "m": str(mbid) if mbid else None},
    )


def merge_ops(c, source, target, nf="target", imf="target"):
    version = c.execute(text("SELECT identity_generation FROM data_generation")).scalar_one()
    return (
        c.execute(
            text("SELECT * FROM public.entity_merge_commit(:s,:t,:i,:v,true,:nf,:imf)"),
            {"s": source, "t": target, "i": uuid.uuid4(), "v": version, "nf": nf, "imf": imf},
        )
        .mappings()
        .one()
    )
