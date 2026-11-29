"""Re-ingesting a listen identity with different content must keep the song/album index and
projection exactly equal to a full recompute (a separation endpoint may go dormant, never stale)."""

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, text

from music_dashboard.infrastructure.persistence import identity_index, item_projection
from music_dashboard.infrastructure.persistence.repositories.listening_sync import SyncRepository

pytestmark = pytest.mark.integration

T0 = 1_760_000_000
ART = str(uuid.uuid5(uuid.NAMESPACE_DNS, "demo-artist"))
RG_A = str(uuid.uuid5(uuid.NAMESPACE_DNS, "rg-a"))
RG_B = str(
    uuid.uuid5(uuid.NAMESPACE_DNS, "rg-b")
)  # release_mbid == release_group_mbid, like the demo


def payload(i, title, album, rg, rec=None):
    mapping = {
        "release_group_mbid": rg,
        "release_mbid": rg,
        "artists": [{"artist_mbid": ART, "artist_credit_name": "Demo Artist", "join_phrase": ""}],
    }
    if rec:
        mapping["recording_mbid"] = rec
    return {
        "listened_at": T0 + i,
        "recording_msid": str(uuid.uuid5(uuid.NAMESPACE_DNS, f"msid{i}")),
        "user_name": "u",
        "track_metadata": {
            "track_name": title,
            "artist_name": "Demo Artist",
            "release_name": album,
            "mbid_mapping": mapping,
        },
    }


def state(c, t):
    idx = {
        r[0]: r[1]
        for r in c.execute(
            text("SELECT key, listens FROM entity_identity_index WHERE entity_type=:t"), {"t": t}
        )
    }
    proj = {
        r[0]: (r[1], r[2])
        for r in c.execute(
            text(
                "SELECT atom, row_key, occurrences FROM entity_row_projection WHERE entity_type=:t"
            ),
            {"t": t},
        )
    }
    return idx, proj


@pytest.fixture
def db(migrated_db, admin_url):
    eng = create_engine(admin_url)
    yield eng
    eng.dispose()


@pytest.mark.parametrize("source", ["export", "api"])
def test_overwritten_listens_leave_index_and_projection_equal_to_recompute(db, source):
    repo = SyncRepository(db)
    at = datetime(2026, 11, 1, tzinfo=UTC)
    first = [payload(i, f"Set {i % 2}", "Live at Demo", RG_A) for i in range(6)]
    first += [payload(10 + i, f"Night {i % 2}", "Live at Demo (2nd night)", RG_B) for i in range(4)]
    repo.ingest("u", first, "export", at)
    with db.begin() as c:
        identity_index.recompute_all(c, "artist")
        for t in ("song", "album"):
            identity_index.recompute_all(c, t)
            item_projection.refresh(c, t)
        c.execute(text("UPDATE entity_search_state SET index_ready=true, projection_ready=true"))
        c.execute(
            text("SELECT * FROM public.entity_separate('album',:a,:b,'x',false)"),
            {"a": RG_A, "b": RG_B},
        )
    # same (listened_at, msid) identities, different content: the 2nd-night listens become
    # something else entirely (this is what a re-run of a differently-parameterised seed does)
    again = [
        payload(10 + i, f"Other {i}", "Other Album", str(uuid.uuid5(uuid.NAMESPACE_DNS, "rg-c")))
        for i in range(4)
    ]
    repo.ingest("u", again, source, datetime(2026, 11, 2, tzinfo=UTC))
    with db.connect() as c:
        got = {t: state(c, t) for t in ("song", "album")}
        assert got["album"][0].get(RG_B, 0) == 0, got["album"]
        assert RG_B not in got["album"][1], "dormant endpoint must have no projection row"
        assert got["album"][1][RG_A][1] == 6
    # equal to a from-scratch recompute + full refresh
    with db.begin() as c:
        for t in ("song", "album"):
            assert identity_index.verify(c, t) == {"missing": 0, "mismatched": 0, "extra": 0}, t
            item_projection.refresh(c, t)
    with db.connect() as c:
        for t in ("song", "album"):
            assert state(c, t) == got[t], t
