# ruff: noqa: E501
"""Multi-session races of the song/album commit/undo against sync, rebuild and each other, plus the
transitive-bridge guarantee across enrichment and rebuild (real PostgreSQL, real writers)."""

from __future__ import annotations

import threading
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

from music_dashboard.infrastructure.persistence import identity_index, item_projection
from music_dashboard.infrastructure.persistence.repositories.listening_sync import SyncRepository
from music_dashboard.infrastructure.persistence.repositories.rebuild import RebuildRepository
from tests.integration.test_item_merge_sql import commit, gen

pytestmark = pytest.mark.integration

T0 = 1_760_000_000
ART = str(uuid.uuid5(uuid.NAMESPACE_DNS, "race-artist"))
NOW = datetime(2026, 11, 1, tzinfo=UTC)


def listen(i, title, album=None, rg=None, rec=None):
    mapping: dict = {
        "artists": [{"artist_mbid": ART, "artist_credit_name": "Race Artist", "join_phrase": ""}]
    }
    if rg:
        mapping["release_group_mbid"] = rg
        mapping["release_mbid"] = rg
    if rec:
        mapping["recording_mbid"] = rec
    return {
        "listened_at": T0 + i,
        "recording_msid": str(uuid.uuid5(uuid.NAMESPACE_DNS, f"race-msid{i}")),
        "user_name": "u",
        "track_metadata": {
            "track_name": title,
            "artist_name": "Race Artist",
            "release_name": album,
            "mbid_mapping": mapping,
        },
    }


def song(title):
    return f'name:["race artist", "{title}"]'


def album(title):
    return f'name:["race artist", "{title}"]'


def prime(eng):
    with eng.begin() as c:
        for t in ("artist", "song", "album"):
            identity_index.recompute_all(c, t)
            if t != "artist":
                item_projection.refresh(c, t)
        c.execute(text("UPDATE entity_search_state SET index_ready=true, projection_ready=true"))


def snapshot(eng, t):
    with eng.connect() as c:
        proj = {
            r[0]: (r[1], r[2])
            for r in c.execute(
                text(
                    "SELECT atom,row_key,occurrences FROM entity_row_projection WHERE entity_type=:t"
                ),
                {"t": t},
            )
        }
        idx = dict(
            c.execute(
                text("SELECT key,listens FROM entity_identity_index WHERE entity_type=:t"), {"t": t}
            ).all()
        )
        edges = c.execute(
            text(
                "SELECT source_key,target_key FROM entity_merge_ops WHERE entity_type=:t AND kind='merge' AND status='active' ORDER BY op_id"
            ),
            {"t": t},
        ).all()
    return proj, idx, edges


def assert_consistent(eng, t):
    """Maintained state == recompute + full refresh; the map has no drift."""
    before = snapshot(eng, t)[:2]
    with eng.begin() as c:
        assert identity_index.verify(c, t) == {"missing": 0, "mismatched": 0, "extra": 0}
        item_projection.refresh(c, t)
        assert (
            c.execute(
                text("SELECT changed FROM entity_effective_repair(:t)"), {"t": t}
            ).scalar_one()
            is False
        )
    assert snapshot(eng, t)[:2] == before


@pytest.fixture
def eng(migrated_db, admin_url):
    e = create_engine(admin_url)
    yield e
    e.dispose()


def two_songs(eng):
    repo = SyncRepository(eng)
    rows = [listen(i, "alpha") for i in range(3)] + [
        listen(10 + i, "alpha (radio edit)") for i in range(2)
    ]
    rows += [listen(20 + i, "gamma") for i in range(2)]
    repo.ingest("u", rows, "export", NOW)
    prime(eng)
    return repo


def run_pair(a, b, first_holds=True):
    """Start `a` (holds its transaction open 0.8 s after its work) then `b` while it is held."""
    out: dict[str, str] = {}
    started = threading.Event()

    def wrap(label, fn, hold):
        try:
            with a_engine.begin() as c:
                c.execute(text("SET LOCAL lock_timeout = '15s'"))
                fn(c)
                if hold:
                    started.set()
                    c.execute(text("SELECT pg_sleep(0.8)"))
            out[label] = "ok"
        except DBAPIError as e:
            out[label] = str(e.orig).splitlines()[0]
        except Exception as e:  # noqa: BLE001
            out[label] = f"{type(e).__name__}: {e}"

    a_engine = a[0]
    ta = threading.Thread(target=wrap, args=("first", a[1], True))
    tb = threading.Thread(target=wrap, args=("second", b, False))
    ta.start()
    started.wait(10)
    tb.start()
    ta.join(30)
    tb.join(30)
    assert not ta.is_alive() and not tb.is_alive(), "deadlock"
    return out


def test_opposite_item_commits_serialize_one_wins(eng):
    two_songs(eng)
    a, b = song("alpha"), song("alpha (radio edit)")
    with eng.connect() as c:
        version = gen(c)
    out = run_pair(
        (eng, lambda c: commit(c, "song", a, b, version=version)),
        lambda c: commit(c, "song", b, a, version=version),
    )
    assert out["first"] == "ok", out
    assert out["second"] in (
        "stale_preview",
        "cycle",
        "source_not_canonical",
        "target_not_canonical",
    ), out
    proj, _, edges = snapshot(eng, "song")
    assert edges == [(a, b)] and proj[a][0] == b and proj[b][0] == b
    assert_consistent(eng, "song")


def test_commit_vs_sync_ingest_is_serialized_and_consistent(eng):
    repo = two_songs(eng)
    a, b = song("alpha"), song("alpha (radio edit)")
    box: dict[str, object] = {}

    def do_ingest(c):  # a second writer connection; blocks on the generation row until commit ends
        box["n"] = repo.ingest("u", [listen(100 + i, "alpha") for i in range(4)], "api", NOW)

    out = run_pair((eng, lambda c: commit(c, "song", a, b)), do_ingest)
    assert out == {"first": "ok", "second": "ok"}, out
    proj, idx, edges = snapshot(eng, "song")
    assert edges == [(a, b)] and proj[a][0] == b
    assert proj[a][1] == 7 and idx[a] == 7  # 3 old + 4 new plays of the merged-away atom
    assert_consistent(eng, "song")


def test_commit_vs_rebuild_waits_then_rebuild_keeps_the_map(eng):
    two_songs(eng)
    a, b = song("alpha"), song("alpha (radio edit)")
    out = run_pair(
        (eng, lambda c: commit(c, "song", a, b)),
        lambda c: RebuildRepository(eng).rebuild(),
    )
    assert out == {"first": "ok", "second": "ok"}, out
    proj, _, edges = snapshot(eng, "song")
    assert edges == [(a, b)] and proj[a][0] == b and proj[b][0] == b
    assert_consistent(eng, "song")


@pytest.mark.parametrize("undo_first", [True, False])
def test_commit_vs_undo_either_order(eng, undo_first):
    two_songs(eng)
    a, b, g = song("alpha"), song("alpha (radio edit)"), song("gamma")
    with eng.begin() as c:
        op = int(commit(c, "song", a, b)["operation_id"])
    with eng.connect() as c:
        version = gen(c)

    def undo(c):
        c.execute(text("SELECT * FROM entity_merge_undo(:o,'race')"), {"o": op})

    def merge(c):
        commit(c, "song", g, b, version=version)

    out = run_pair((eng, undo), merge) if undo_first else run_pair((eng, merge), undo)
    proj, _, edges = snapshot(eng, "song")
    if undo_first:  # the undo bumped the version the commit was prepared against
        assert out == {"first": "ok", "second": "stale_preview"}, out
        assert edges == [] and proj[a][0] == a and proj[g][0] == g
    else:  # undo is not version-gated: it applies after the commit, only its own edge is removed
        assert out == {"first": "ok", "second": "ok"}, out
        assert edges == [(g, b)] and proj[a][0] == a and proj[g][0] == b
    assert_consistent(eng, "song")


def test_transitive_bridge_constraint_survives_enrichment_and_rebuild(eng):
    """K1~Pair~K2 would bridge two separated release groups. The separation keeps them apart while
    id-less listens are later enriched with MBIDs (api merge) and after a full rebuild."""
    k1, k2 = (str(uuid.uuid5(uuid.NAMESPACE_DNS, x)) for x in ("bridge-k1", "bridge-k2"))
    repo = SyncRepository(eng)
    rows = [listen(i, f"t{i}", "Discovery", k1) for i in range(3)]
    rows += [listen(10 + i, f"u{i}", "Discovery", k2) for i in range(3)]
    rows += [listen(20 + i, f"v{i}", "Discovery") for i in range(4)]  # id-less bridge candidates
    repo.ingest("u", rows, "export", NOW)
    prime(eng)

    def groups():
        proj = snapshot(eng, "album")[0]
        return proj, {a: r[0] for a, r in proj.items()}

    _, rk = groups()
    assert len({rk[k1], rk[k2], rk[album("discovery")]}) == 1, rk  # no rule: one row
    with eng.begin() as c:
        c.execute(
            text("SELECT * FROM public.entity_separate('album',:a,:b,'bridge',false)"),
            {"a": k1, "b": k2},
        )
        item_projection.refresh(c, "album")
    _, rk = groups()
    assert rk[k1] != rk[k2], rk  # the id-less pool cannot bridge them
    # enrichment: the id-less listens receive MBIDs (api source fills missing ids), half each way
    enriched = [listen(20 + i, f"v{i}", "Discovery", k1 if i % 2 else k2) for i in range(4)]
    repo.ingest("u", enriched, "api", datetime(2026, 11, 2, tzinfo=UTC))
    _, rk = groups()
    assert rk[k1] != rk[k2], rk
    assert album("discovery") not in snapshot(eng, "album")[0]  # nothing left id-less
    assert_consistent(eng, "album")
    before = snapshot(eng, "album")[:2]
    RebuildRepository(eng).rebuild()
    _, rk = groups()
    assert rk[k1] != rk[k2], rk
    assert snapshot(eng, "album")[:2] == before  # rebuild reproduces the maintained state
    assert_consistent(eng, "album")
