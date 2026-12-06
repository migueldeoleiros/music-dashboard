"""Map-aware readers + ItemAction eligibility for songs/albums (contract §3, §8.7, §10, §16.6).

Disposable DB only. Item rules are created with the migration's SQL functions (writer helpers);
the projection table is seeded directly (atom/legacy_key) and `entity_projection_apply` derives
auto_key/row_key, exactly as the writers do.
"""

# ruff: noqa: E501

from __future__ import annotations

import json
import threading
import uuid
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import create_engine, text

from music_dashboard.application import artist_history as mod
from music_dashboard.application.artist_history import ArtistHistory
from music_dashboard.domain.statistics.models import StatisticsFilter
from music_dashboard.infrastructure.persistence import item_eligibility
from music_dashboard.infrastructure.persistence.identity_map import MapFlags, map_flags
from music_dashboard.infrastructure.persistence.public_history_queries import SQLPublicHistory
from music_dashboard.infrastructure.persistence.statistics_queries import (
    COMMON,
    SUMMARY,
    SQLStatisticsQueries,
    common_text,
)

pytestmark = pytest.mark.integration

A = "0a0a0a0a-0000-4000-8000-00000000000a"
B = "0b0b0b0b-0000-4000-8000-00000000000b"
R1, R2, R3, R5, R6 = (f"00000000-0000-4000-8000-00000000000{i}" for i in (1, 2, 3, 5, 6))
G1, GB, T1, T2 = (f"1000000{i}-0000-4000-8000-000000000000" for i in (1, 2, 3, 4))
IMG1, IMG2 = (
    "https://coverartarchive.org/release/1/1.jpg",
    "https://coverartarchive.org/release/2/2.jpg",
)
WINDOW = (date(2026, 1, 1), date(2026, 1, 31))


def pair(artist: str, title: str) -> str:
    return "name:" + json.dumps([artist, title], ensure_ascii=False)


LOOSE = pair("artist a", "loose")


def add(c, n, track, album, credits, rec=None, rg=None, day=2):
    for i in range(n):
        lid = c.execute(
            text(
                """INSERT INTO listens(user_name,listened_at,recording_msid,track_name,artist_name,
                   release_name,release_group_mbid,recording_mbid)
                   VALUES ('t',make_timestamptz(2026,1,:d,10,:m,0,'UTC'),CAST(:ms AS uuid),:t,:an,:al,
                   CAST(:rg AS uuid),CAST(:rec AS uuid)) RETURNING id"""
            ),
            {"d": day, "m": i, "ms": str(uuid.uuid4()), "t": track, "an": credits[0][0],
             "al": album, "rg": rg, "rec": rec},
        ).scalar_one()  # fmt: skip
        for pos, (name, mbid) in enumerate(credits):
            c.execute(
                text("INSERT INTO listen_artists VALUES (:l,:p,:n,CAST(:m AS uuid))"),
                {"l": lid, "p": pos, "n": name, "m": mbid},
            )


def atom(c, t, key, label, plays, legacy=None, artist="artist a"):
    c.execute(
        text(
            """INSERT INTO entity_identity_index(entity_type,key,kind,fold,label,listens,artist_fold)
               VALUES (:t,:k,CASE WHEN left(:k,5)='name:' THEN 'name' ELSE 'mbid' END,lower(:l),:l,:n,:af)"""
        ),
        {"t": t, "k": key, "l": label, "n": plays, "af": artist},
    )
    c.execute(
        text(
            """INSERT INTO entity_row_projection(entity_type,atom,legacy_key,auto_key,row_key,
               dominant_occurrences,occurrences) VALUES (:t,:k,:lk,:lk,:lk,:n,:n)"""
        ),
        {"t": t, "k": key, "lk": legacy or key, "n": plays},
    )


def commit(c, t, s, g, nf="target", imf="target", ov=()):
    version = c.execute(text("SELECT identity_generation FROM data_generation")).scalar_one()
    return c.execute(
        text("SELECT * FROM public.entity_item_merge_commit(:t,:s,:g,:i,:v,true,:nf,:imf,CAST(:o AS bigint[]))"),
        {"t": t, "s": s, "g": g, "i": uuid.uuid4(), "v": version, "nf": nf, "imf": imf, "o": list(ov)},
    ).mappings().one()  # fmt: skip


def separate(c, t, a, b):
    return c.execute(
        text("SELECT * FROM public.entity_separate(:t,:a,:b,'t',false)"), {"t": t, "a": a, "b": b}
    ).mappings().one()  # fmt: skip


class Env:
    def __init__(self, db, engine):
        self.db, self.engine = db, engine
        self.hist = ArtistHistory(engine)
        self.feed = SQLPublicHistory(engine)
        self.stats = SQLStatisticsQueries(engine)

    def rank(self, dim, metric="listens"):
        self.stats.cache.entries.clear()
        f = StatisticsFilter(*WINDOW, "UTC", 50, None, metric)
        return self.stats.query(f"rankings/{dim}", f)

    def items(self, dim):
        return {i["key"]: i for i in self.rank(dim)["items"]}

    def summary(self):
        self.stats.cache.entries.clear()
        return self.stats.query("summary", StatisticsFilter(*WINDOW, "UTC", 50, None, "listens"))

    def page(self, key, dim):
        return {i.key: i for i in self.hist.rankings(key, dim, limit=100).items}

    def history(self):
        batch = self.feed.fetch("UTC", 100, reference=datetime(2026, 2, 1, tzinfo=UTC))
        return batch.items


@pytest.fixture
def env(migrated_db, api_url, monkeypatch):
    with migrated_db.begin() as c:
        ca, cb = [("Artist A", A)], [("Artist B", B)]
        add(c, 5, "Song One", "Alb One", ca, rec=R1, rg=G1)
        add(c, 2, "Song One - Remaster", "Alb One", ca, rec=R2, rg=G1, day=3)
        add(c, 1, "Other", "Bees", cb, rec=R3, rg=GB, day=4)
        add(c, 2, "Loose", None, ca, day=5)
        add(c, 3, "Twin A", "Twin", ca, rec=R5, rg=T1, day=6)
        add(c, 1, "Twin B", "Twin", ca, rec=R6, rg=T2, day=7)
        for key, label, n in ((R1, "Song One", 5), (R2, "Song One - Remaster", 2),
                              (R3, "Other", 1), (R5, "Twin A", 3), (R6, "Twin B", 1)):  # fmt: skip
            atom(c, "song", key, label, n, artist="artist b" if key == R3 else "artist a")
        atom(c, "song", LOOSE, "Loose", 2)
        atom(c, "album", G1, "Alb One", 7)
        atom(c, "album", GB, "Bees", 1, artist="artist b")
        atom(c, "album", T1, "Twin", 3)
        atom(c, "album", T2, "Twin", 1, legacy=T1)  # same (artist, album) cluster, canonical T1
        c.execute(
            text("""INSERT INTO entity_bucket_primary VALUES
              ('song',:l,1,ARRAY[CAST(:a AS text)])"""),
            {"l": LOOSE, "a": A},
        )
        c.execute(text("UPDATE entity_search_state SET index_ready=true, projection_ready=true"))
        for kind, key, url in (("track", R1, IMG1), ("track", R2, IMG2)):
            c.execute(
                text(
                    "INSERT INTO artwork(entity_type,entity_mbid,source,image_url,status) "
                    "VALUES (:k,CAST(:m AS uuid),'caa',:u,'resolved')"
                ),
                {"k": kind, "m": key, "u": url},
            )
    engine = create_engine(api_url)
    monkeypatch.setattr(mod.settings, "fixture_mode", False)
    monkeypatch.setattr(mod.settings, "public_event_feeds_enabled", True, raising=False)
    yield Env(migrated_db, engine)
    engine.dispose()


def listens(page):
    return {k: i["listens"] if isinstance(i, dict) else i.listens for k, i in page.items()}


# ------------------------------------------------------------------ P1/P3: dashboard tracks/summary


def test_empty_rules_use_baseline_text_and_every_row_has_an_action(env):
    assert common_text(MapFlags()) == COMMON
    items = env.items("tracks")
    assert listens(items) == {R1: 5, R2: 2, R3: 1, LOOSE: 2, R5: 3, R6: 1}
    assert all(i["action"]["merge_source_key"] == i["key"] for i in items.values())
    # artists/genres carry no action
    assert all("action" not in i for i in env.rank("artists")["items"])
    assert env.summary()["tracks"] == 6


def test_manual_song_merge_rankings_summary_label_mbid_image(env):
    with env.db.begin() as c:
        commit(c, "song", R2, R1, nf="source", imf="source")
    items = env.items("tracks")
    assert listens(items) == {R1: 7, R3: 1, LOOSE: 2, R5: 3, R6: 1}
    row = items[R1]
    assert row["label"] == "Song One - Remaster"  # holder label (display from source)
    assert row["mbid"] == R1 and row["metadata_state"] == "resolved"
    assert row["image_url"] == IMG2  # holder (source) image chain
    assert env.summary()["tracks"] == 5  # distinct FINAL keys
    # the rule is invisible to artists/genres/plays
    assert env.summary()["plays"] == 14 and env.summary()["artists"] == 2


def test_cross_artist_merge_holder_label_credits_and_artist_pages(env):
    with env.db.begin() as c:
        commit(c, "song", R3, R1, nf="source")  # B's song into A's; holder = B's "Other"
    assert listens(env.items("tracks"))[R1] == 6 and env.items("tracks")[R1]["label"] == "Other"
    # A's page: only A's listens, B's page sees the group row with B's listens
    assert env.page(A, "tracks")[R1].listens == 5
    assert env.page(B, "tracks")[R1].listens == 1
    assert env.page(B, "tracks")[R1].label == "Other"
    assert env.page(B, "tracks")[R1].action.merge_source_key == R1
    # history: every listen of the group shows the holder title + the holder bucket's credits
    rows = [i for i in env.history() if i.action.merge_source_key == R1]
    assert len(rows) == 6 and {i.title for i in rows} == {"Other"}
    assert all([a.label for a in i.artists] == ["Artist B"] for i in rows)
    assert {i.album for i in rows} == {"Alb One", "Bees"}  # album stays raw per listen
    recent = env.hist.recent(A, limit=100).items
    assert {i.title for i in recent if i.action.merge_source_key == R1} == {"Other"}
    # credits lookup: ANY member row key answers with the holder's credits, keyed by requested key
    got = env.hist.credits_batch("tracks", [R1, R3, R2])["credits"]
    assert [x["label"] for x in got[R1]] == ["Artist B"] == [x["label"] for x in got[R3]]
    assert [x["label"] for x in got[R2]] == ["Artist A"]  # R2 not part of the group


def test_default_holder_is_target_and_credits_follow(env):
    with env.db.begin() as c:
        commit(c, "song", R3, R1)  # display from target
    assert env.items("tracks")[R1]["label"] == "Song One"
    got = env.hist.credits_batch("tracks", [R3])["credits"]
    assert [x["label"] for x in got[R3]] == ["Artist A"]
    titles = {i.title for i in env.history() if i.action.merge_source_key == R1}
    assert titles == {"Song One"}


# ------------------------------------------------------------------ P2/P4: albums, partition, pins


def test_album_cluster_until_separated_then_partition_effects(env):
    assert listens(env.items("albums")) == {G1: 7, GB: 1, T1: 4}
    with env.db.begin() as c:
        separate(c, "album", T1, T2)
    items = env.items("albums")
    assert listens(items) == {G1: 7, GB: 1, T1: 3, T2: 1}
    assert items[T2]["mbid"] == T2 and items[T2]["label"] == "Twin"
    # artist page shows the same anchors (global projection, filtered after: 16.6)
    page = env.page(A, "albums")
    assert {k: v.listens for k, v in page.items()} == {G1: 7, T1: 3, T2: 1}
    assert all(v.action.merge_source_key == k for k, v in page.items())


def test_pin_keeps_manual_endpoint_canonical_and_album_merge_sums(env):
    with env.db.begin() as c:
        sid = separate(c, "album", T1, T2)["operation_id"]
    with env.db.begin() as c:
        commit(c, "album", T1, T2, ov=[sid])  # T2 (not the plays winner) becomes the root; pinned
    items = env.items("albums")
    assert listens(items) == {G1: 7, GB: 1, T2: 4}
    assert items[T2]["mbid"] == T2 and items[T2]["metadata_state"] == "resolved"


def test_projection_not_ready_keeps_serving_the_last_ready_partition(env):
    """Deferral (oversize ingest, artist merge/undo) must never rejoin separated albums."""
    with env.db.begin() as c:
        separate(c, "album", T1, T2)
        commit(c, "song", R2, R1)
        c.execute(text("UPDATE entity_search_state SET projection_ready=false"))
    assert listens(env.items("albums")) == {G1: 7, GB: 1, T1: 3, T2: 1}  # partition still applied
    assert listens(env.items("tracks"))[R1] == 7
    assert {k: v.listens for k, v in env.page(A, "albums").items()} == {G1: 7, T1: 3, T2: 1}
    # an artist merge/undo moved the legacy key of the atoms: last-ready partition still wins
    with env.db.begin() as c:
        c.execute(
            text("UPDATE entity_row_projection SET legacy_key='name:stale' WHERE atom=:a"),
            {"a": T2},
        )
    assert listens(env.items("albums")) == {G1: 7, GB: 1, T1: 3, T2: 1}


# ------------------------------------------------------------------ P5: history / recent actions


def test_history_and_recent_actions_match_ranking_keys_and_codes(env):
    with env.db.begin() as c:
        add(c, 1, "", "No Title", [("Artist A", A)], day=8)
        add(c, 1, "Anon", "Anon LP", [("", None)], day=9)
    rank_keys = {
        i["key"] for i in env.rank("tracks")["items"] if i["action"]["unavailable_code"] is None
    }
    rows = env.history()
    keys = {i.action.merge_source_key for i in rows if i.action.merge_source_key}
    assert rank_keys <= keys
    codes = [i.action.unavailable_code for i in rows if i.action.unavailable_code]
    assert "missing_title" in codes
    reason = next(i.action for i in rows if i.action.unavailable_code == "missing_title")
    assert reason.unavailable_reason == item_eligibility.REASONS["missing_title"]
    assert [i.action.entity_type for i in rows[:1]] == ["song"]


# ------------------------------------------------------------------ P7: artwork holder chain


def test_artwork_holder_chain_then_root_then_members(env):
    with env.db.begin() as c:
        commit(c, "song", R2, R1, imf="source")
    assert env.items("tracks")[R1]["image_url"] == IMG2
    assert env.page(A, "tracks")[R1].image_url == IMG2
    img = {i.title: i.image_url for i in env.history() if i.action.merge_source_key == R1}
    assert set(img.values()) == {IMG2}


# ------------------------------------------------------------------ eligibility


def test_eligibility_rules_and_reasons(env):
    amb = pair("clash band", "clash")
    with env.db.begin() as c:
        c.execute(
            text(
                "INSERT INTO entity_bucket_primary VALUES ('song',:k,2,ARRAY['name:clash band',CAST(:m AS text)])"
            ),
            {"k": amb, "m": B},
        )
        c.execute(
            text("INSERT INTO entity_bucket_primary VALUES ('song',:k,50,ARRAY['x','y','z'])"),
            {"k": pair("hot", "bucket")},
        )
    with env.engine.connect() as c:
        got = item_eligibility.batch(
            c,
            "song",
            [R1, LOOSE, amb, pair("hot", "bucket"), pair("", "t"), pair("a", ""),
             "name:" + json.dumps(["", "t", A]), None],
        )  # fmt: skip
    assert got[R1].merge_source_key == R1
    assert got[LOOSE].merge_source_key == LOOSE
    assert got[amb].unavailable_code == "ambiguous_artist" and got[amb].merge_source_key is None
    assert got[pair("hot", "bucket")].unavailable_code == "ambiguous_artist"  # >3 primaries
    assert got[pair("", "t")].unavailable_code == "missing_artist"
    assert got[pair("a", "")].unavailable_code == "missing_title"
    assert got[None].unavailable_code == "missing_title"
    assert got["name:" + json.dumps(["", "t", A])].merge_source_key  # Grouped: always eligible
    for a in got.values():
        assert (
            a.unavailable_reason is None
            or a.unavailable_reason == item_eligibility.REASONS[a.unavailable_code]
        )
        assert (a.merge_source_key is None) != (a.unavailable_code is None)


def test_ambiguity_after_artist_canonicalization_becomes_eligible(env):
    k = pair("clash band", "clash")
    with env.db.begin() as c:
        c.execute(
            text(
                "INSERT INTO entity_bucket_primary VALUES ('song',:k,2,ARRAY['name:clash band',CAST(:m AS text)])"
            ),
            {"k": k, "m": B},
        )
    with env.engine.connect() as c:
        assert item_eligibility.batch(c, "song", [k])[k].unavailable_code == "ambiguous_artist"
    with env.db.begin() as c:  # both primaries now canonicalize to ONE artist identity
        c.execute(
            text(
                """INSERT INTO entity_effective_map(entity_type,member_key,canonical_key,canonical_label,
                   meta_mbid,depth,display_name_key,display_image_key) VALUES
                   ('artist','name:clash band',CAST(:b AS text),'Artist B',CAST(:b AS uuid),1,:b,:b),
                   ('artist',CAST(:b AS text),CAST(:b AS text),'Artist B',CAST(:b AS uuid),0,:b,:b)"""
            ),
            {"b": B},
        )
    with env.engine.connect() as c:
        assert item_eligibility.batch(c, "song", [k])[k].merge_source_key == k


def test_timeout_rolls_back_savepoint_and_page_continues(env, monkeypatch):
    monkeypatch.setattr(item_eligibility, "TIMEOUT_MS", 150)
    holder_ready, release = threading.Event(), threading.Event()

    def lock():
        with env.db.connect() as c:
            c.exec_driver_sql("BEGIN")
            c.exec_driver_sql("LOCK TABLE entity_bucket_primary IN ACCESS EXCLUSIVE MODE")
            holder_ready.set()
            release.wait(10)
            c.exec_driver_sql("ROLLBACK")

    t = threading.Thread(target=lock)
    t.start()
    assert holder_ready.wait(10)
    try:
        with env.engine.connect() as c:
            c.execute(text("SET TRANSACTION READ ONLY"))
            c.execute(text("SELECT set_config('statement_timeout','10000',true)"))
            got = item_eligibility.batch(c, "song", [LOOSE, R1])
            assert got[LOOSE].unavailable_code == "check_unavailable"
            assert got[LOOSE].unavailable_reason == item_eligibility.REASONS["check_unavailable"]
            assert got[R1].merge_source_key == R1  # ids need no check
            # same snapshot/transaction still usable, page budget restored
            assert c.execute(text("SELECT 1")).scalar_one() == 1
            assert (
                c.execute(text("SELECT current_setting('statement_timeout')")).scalar_one() == "10s"
            )
    finally:
        release.set()
        t.join()
    with env.engine.connect() as c:  # recovers once the lock is gone
        assert item_eligibility.batch(c, "song", [LOOSE])[LOOSE].merge_source_key == LOOSE


# ------------------------------------------------------------------ plan / perf smoke


def test_empty_rule_plan_adds_no_item_cte(env):
    with env.engine.connect() as c:
        c.execute(text("SET TRANSACTION READ ONLY"))
        assert map_flags(c) == MapFlags()
        params = {
            "from_date": WINDOW[0], "to_date": WINDOW[1], "tz": "UTC", "minutes": False,
            "casefold": "{}", "whitespace": " ", "country_codes": [], "limit": 10,
        }  # fmt: skip
        plan = "\n".join(
            r[0] for r in c.execute(text("EXPLAIN " + common_text(map_flags(c)) + SUMMARY), params)
        )
    assert "entity_row_projection" not in plan and "album_item" not in plan
    with env.db.begin() as c:
        commit(c, "song", R2, R1)
    with env.engine.connect() as c:
        c.execute(text("SET TRANSACTION READ ONLY"))
        flags = map_flags(c)
        assert flags.song and not flags.album and not flags.artist
        assert "track_item" in common_text(flags) and "album_item" not in common_text(flags)


# ------------------------------------------------------------------ parity with the baseline code

BASELINE = "5e6832e"  # main before the song/album work
ADDITIVE = {"action", "genre_refs"}  # genre pages add genre_refs


def _strip(value):
    if isinstance(value, dict):
        return {k: _strip(v) for k, v in value.items() if k not in ADDITIVE}
    if isinstance(value, list):
        return [_strip(v) for v in value]
    return value


def test_empty_rules_output_equals_baseline_code_up_to_action(env, tmp_path):
    """Rankings/summary/artist pages/history/recent/credits/artwork equal main 5e6832e's code on
    the same database (empty song/album rules), apart from the additive `action` field."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    archive = subprocess.run(
        ["git", "archive", BASELINE, "server/src"], cwd=root, capture_output=True
    )
    if archive.returncode:
        pytest.skip(f"baseline commit {BASELINE} not available")
    subprocess.run(["tar", "-x", "-C", str(tmp_path)], input=archive.stdout, check=True)
    with env.db.begin() as c:  # an unrelated, id-less, artist-less shape the readers must keep
        add(c, 1, "Anon", "Anon LP", [("", None)], day=9)
    arg = json.dumps({"artists": [A, B], "tracks": [R1, R3, LOOSE], "albums": [G1, T1, GB]})
    script = Path(__file__).with_name("item_parity_snapshot.py")
    results = []
    for src in (tmp_path / "server" / "src", root / "server" / "src"):
        run = subprocess.run(
            [
                sys.executable,
                str(script),
                str(env.engine.url.render_as_string(hide_password=False)),
                arg,
            ],
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONPATH": os.pathsep.join([str(src), str(root / "server")])},
        )
        assert run.returncode == 0, run.stderr[-800:]
        results.append(json.loads(run.stdout.splitlines()[-1]))
    base, new = results
    assert len(base) > 25
    assert any("action" in json.dumps(v) for v in new.values())  # the field really is there
    assert _strip(new) == base
