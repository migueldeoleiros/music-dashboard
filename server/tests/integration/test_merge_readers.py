"""Public readers (S10-S17) through the effective identity map.

Fixture story: `name:daft punk` is merged into MBID ROOT. Listens: name-only credit, MBID credit,
a mixed listen crediting both (+ a guest), id-less "Homework" by both members, and an unrelated
artist that reuses the album id G under a different title.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text

from music_dashboard.application import artist_history as mod
from music_dashboard.application.artist_history import ArtistHistory
from music_dashboard.domain.identity_keys import Grouped, Pair, decode_name_key, encode_name_key
from music_dashboard.infrastructure.persistence import artist_queries as q
from music_dashboard.infrastructure.persistence.public_history_queries import SQLPublicHistory
from tests.integration.merge_support import seed_identity

pytestmark = pytest.mark.integration

ROOT = "056e4f3e-d505-4dad-8ec1-d04f521cbb56"
OTHER = "11111111-2222-4333-8444-555555555555"
G = "7a5e0d3c-2b62-4f6c-9d0e-6a2b9a3b1c01"  # Discovery (also reused by OTHER, title "Different")
G2 = "7a5e0d3c-2b62-4f6c-9d0e-6a2b9a3b1c02"  # RAM
R1, R2, R3, R4 = (str(uuid.uuid4()) for _ in range(4))
NAME = "name:daft punk"
FIXTURES = Path(__file__).resolve().parents[3] / "contracts" / "fixtures" / "entity-merge"
IMG = "https://coverartarchive.org/release/x/1.jpg"


def listen(c, at, track, album, credits, raw=None, rec=None, rg=None):
    lid = c.execute(
        text(
            """INSERT INTO listens(user_name,listened_at,recording_msid,track_name,artist_name,
               release_name,release_group_mbid,recording_mbid)
               VALUES ('t',CAST(:at AS timestamptz),CAST(:m AS uuid),:t,:an,:al,
               CAST(:rg AS uuid),CAST(:rec AS uuid)) RETURNING id"""
        ),
        {
            "at": at,
            "m": str(uuid.uuid4()),
            "t": track,
            "an": raw or credits[0][0],
            "al": album,
            "rg": rg,
            "rec": rec,
        },
    ).scalar_one()
    for i, (name, mbid) in enumerate(credits):
        c.execute(
            text("INSERT INTO listen_artists VALUES (:l,:p,:n,CAST(:m AS uuid))"),
            {"l": lid, "p": i, "n": name, "m": mbid},
        )
    return lid


def commit(c, source, target, idem=None, name_from="target", image_from="target"):
    version = c.execute(text("SELECT identity_generation FROM data_generation")).scalar_one()
    return (
        c.execute(
            text("SELECT * FROM public.entity_merge_commit(:s,:t,:i,:v,true,:nf,:imf)"),
            {
                "s": source,
                "t": target,
                "i": idem or uuid.uuid4(),
                "v": version,
                "nf": name_from,
                "imf": image_from,
            },
        )
        .mappings()
        .one()
    )


def undo(c, op_id):
    c.execute(text("SELECT * FROM entity_merge_undo(:o,'t')"), {"o": op_id})


class Env:
    def __init__(self, db, engine):
        self.db, self.engine = db, engine
        self.hist = ArtistHistory(engine)
        self.feed = SQLPublicHistory(engine)

    def merge(self, source=NAME, target=ROOT, **kw):
        with self.db.begin() as c:
            return commit(c, source, target, **kw)

    def undo(self, op):
        with self.db.begin() as c:
            undo(c, op["operation_id"])

    def snapshot(self):
        """Every reader's output, generation fields normalized (they advance with the graph)."""
        h = self.hist
        out = {}
        for key in (ROOT, NAME, OTHER):
            out[f"summary:{key}"] = h.summary(key).model_dump()
            for dim in ("albums", "tracks"):
                for minutes in (False, True):
                    page = h.rankings(key, dim, limit=100, minutes=minutes).model_dump()
                    out[f"rank:{key}:{dim}:{minutes}"] = page
            out[f"heat:{key}"] = h.heatmap(key, year=2026).model_dump()
            out[f"recent:{key}"] = h.recent(key, limit=100).model_dump()
        out["credits"] = h.credits_batch(
            "albums", [G, G2, 'name:["daft punk", "homework"]', 'name:["other artist", "homework"]']
        )
        out["credits_t"] = h.credits_batch("tracks", [R3, 'name:["daft punk", "da funk"]'])
        out["feed"] = self.feed.fetch("UTC", 100, reference=datetime(2026, 2, 1, tzinfo=UTC))
        return json.loads(re.sub(r'"generation": "[^"]*"', '"generation": "-"', _dump(out)))


def _dump(value):
    def default(o):
        if hasattr(o, "model_dump"):
            return o.model_dump()
        if hasattr(o, "__dict__"):
            return o.__dict__
        return str(o)

    return json.dumps(value, default=default, sort_keys=True)


@pytest.fixture
def env(migrated_db, api_url, monkeypatch):
    with migrated_db.begin() as c:
        listen(c, "2026-01-01T10:00:00Z", "One More Time", "Discovery", [("Daft Punk", None)],
               rec=R1, rg=G)  # fmt: skip
        listen(c, "2026-01-01T11:00:00Z", "Aerodynamic", "Discovery", [("Daft Punk", ROOT)],
               rec=R2, rg=G)  # fmt: skip
        listen(c, "2026-01-02T10:00:00Z", "Da Funk", "Homework", [("Daft Punk", ROOT)])
        listen(c, "2026-01-02T11:00:00Z", "Da Funk", "Homework", [("Daft Punk", None)])
        listen(c, "2026-01-03T10:00:00Z", "Get Lucky", "RAM",
               [("Daft Punk", None), ("Daft Punk", ROOT), ("Pharrell", None)],
               raw="Daft Punk feat. Pharrell", rec=R3, rg=G2)  # fmt: skip
        listen(c, "2026-01-03T12:00:00Z", "Other Song", "Different", [("Other Artist", OTHER)],
               rec=R4, rg=G)  # fmt: skip
        listen(c, "2026-01-04T10:00:00Z", "Da Funk", "Homework", [("Other Artist", None)])
        seed_identity(c, "Daft Punk", listens=3, mbid=ROOT)
        seed_identity(c, "Daft Punk", listens=3, key=NAME)
        seed_identity(c, "Other Artist", listens=2, mbid=OTHER)
        c.execute(
            text(
                "INSERT INTO artwork_name(entity_type,name_key,source,image_url,status,"
                "match_kind,provider_ref) VALUES ('artist',:k,'deezer',:u,'resolved',"
                "'artist_name','1')"
            ),
            {"k": NAME, "u": IMG},
        )
    engine = create_engine(api_url)
    monkeypatch.setattr(mod.settings, "fixture_mode", False)
    monkeypatch.setattr(mod.settings, "public_event_feeds_enabled", True, raising=False)
    yield Env(migrated_db, engine)
    engine.dispose()


def counts(page):
    return {i.key: i.listens for i in page.items}


# ---------------------------------------------------------------- (1) empty-map parity


def test_empty_map_is_legacy_and_commit_undo_restores_every_reader(env):
    with env.engine.connect() as c:
        from music_dashboard.infrastructure.persistence.identity_map import has_effective_map

        assert not has_effective_map(c)
    before = env.snapshot()
    # empty map: legacy scalar selection and plain keys
    assert before[f"summary:{ROOT}"]["key"] == ROOT
    assert before[f"summary:{NAME}"]["resolved_from"] is None
    assert before[f"rank:{ROOT}:albums:False"]["artist_key"] == ROOT
    op = env.merge()
    merged = env.snapshot()
    assert merged != before
    env.undo(op)
    assert env.snapshot() == before
    # other artists' output is unaffected while merged (unrelated artist reusing album id G)
    for k in (f"rank:{OTHER}:albums:False", f"rank:{OTHER}:tracks:False", f"heat:{OTHER}"):
        assert merged[k] == before[k]
    assert merged[f"recent:{OTHER}"] == before[f"recent:{OTHER}"]


def test_generation_has_identity_component_and_cursor_409(env):
    page = env.hist.rankings(ROOT, "albums", limit=1)
    assert re.fullmatch(r"\d+:\d+:0", page.generation) and page.next_cursor
    env.merge()
    with pytest.raises(HTTPException) as e:
        env.hist.rankings(ROOT, "albums", limit=1, cursor=page.next_cursor)
    assert (e.value.status_code, e.value.detail) == (409, "Pagination changed; reload")
    assert env.hist.rankings(ROOT, "albums", limit=1).generation.endswith(":1")


def test_feed_generation_and_stale_cursor(env):
    batch = env.feed.fetch("UTC", 2, reference=datetime(2026, 2, 1, tzinfo=UTC))
    assert re.fullmatch(r"\d+:\d+:0", batch.generation) and batch.boundary
    env.merge()
    with pytest.raises(HTTPException) as e:
        env.feed.fetch("UTC", 2, generation=batch.generation, boundary=batch.boundary)
    assert e.value.status_code == 409


# ---------------------------------------------------------------- (4) merged group


def test_summary_resolves_alias_to_root(env):
    plain = env.hist.summary(ROOT)
    env.merge()
    via_alias, via_root = env.hist.summary(NAME), env.hist.summary(ROOT)
    assert via_alias.key == ROOT and via_alias.resolved_from == NAME
    assert via_root.resolved_from is None
    # 5 distinct listens: mixed listen (two member credits) counts once; OTHER excluded
    assert via_alias.total_listens == via_root.total_listens == 5
    assert plain.total_listens == 3  # root alone: l2, l3, l5
    assert via_root.label == "Daft Punk"
    assert via_root.image_url == IMG  # chain: root has none -> member's own artwork
    body = json.loads((FIXTURES / "artist_summary_resolved.json").read_text())["body"]
    assert set(via_alias.model_dump()) == set(body)
    with pytest.raises(HTTPException) as e:
        env.hist.summary("name:nobody")
    assert e.value.status_code == 404


def test_rankings_albums_tracks_group_and_unrelated_kid(env):
    env.merge()
    grouped = lambda title: encode_name_key(Grouped(ROOT, title))  # noqa: E731
    albums = env.hist.rankings(NAME, "albums", limit=100)
    assert (albums.artist_key, albums.resolved_from) == (ROOT, NAME)
    assert counts(albums) == {G: 2, grouped("homework"): 2, G2: 1}
    tracks = env.hist.rankings(ROOT, "tracks", limit=100)
    assert tracks.resolved_from is None
    assert counts(tracks) == {R1: 1, R2: 1, R3: 1, grouped("da funk"): 2}
    # the unrelated artist keeps album id G (reused kid) and its own 2-element Homework key
    assert counts(env.hist.rankings(OTHER, "albums", limit=100)) == {G: 1}
    # same title, unrelated name-only artist: never merged into the group
    assert counts(env.hist.rankings("name:other artist", "albums", limit=100)) == {
        'name:["other artist", "homework"]': 1
    }
    fixture = json.loads((FIXTURES / "artist_rankings_resolved.json").read_text())["body"]
    assert set(albums.model_dump()) == set(fixture)
    assert isinstance(decode_name_key(grouped("homework")), Grouped)


def test_rankings_minutes_mode_and_pagination_through_alias(env):
    env.merge()
    first = env.hist.rankings(NAME, "albums", limit=2, minutes=True)
    assert first.next_cursor
    # the cursor pins the root: continuing through the root works
    nxt = env.hist.rankings(ROOT, "albums", limit=2, cursor=first.next_cursor, minutes=True)
    assert len(first.items) + len(nxt.items) == 3 and nxt.next_cursor is None
    assert not {i.key for i in first.items} & {i.key for i in nxt.items}


def test_heatmap_counts_distinct_listens(env):
    env.merge()
    h = env.hist.heatmap(NAME, year=2026)
    assert (h.artist_key, h.resolved_from) == (ROOT, NAME)
    assert {str(c.day): c.listens for c in h.cells} == {
        "2026-01-01": 2,
        "2026-01-02": 2,
        "2026-01-03": 1,
    }
    assert h.years == [2026]


def test_recent_dedups_canonical_credits(env):
    env.merge()
    page = env.hist.recent(NAME, limit=100)
    assert (page.artist_key, page.resolved_from) == (ROOT, NAME)
    assert len(page.items) == 5
    mixed = page.items[0]  # newest: Get Lucky
    assert [(a.key, a.label) for a in mixed.artists] == [
        (ROOT, "Daft Punk"),
        ("name:pharrell", "Pharrell"),
    ]
    assert all(a.key == ROOT for i in page.items[1:] for a in i.artists)
    assert page.generation.endswith(":1")
    # pages before projecting: 2 rows, then the rest
    first = env.hist.recent(ROOT, limit=2)
    rest = env.hist.recent(NAME, limit=2, cursor=first.next_cursor)
    last = env.hist.recent(ROOT, limit=2, cursor=rest.next_cursor)
    assert [len(first.items), len(rest.items), len(last.items)] == [2, 2, 1]


def test_credit_links_use_canonical_keys(env):
    env.merge()
    credits = env.hist.credits_batch("albums", [G2, encode_name_key(Grouped(ROOT, "homework")), G])[
        "credits"
    ]
    # RAM: [name:dp, root, Pharrell] -> canonical [root, Pharrell]
    assert [x["key"] for x in credits[G2]] == [ROOT, "name:pharrell"]
    assert credits[G2][0]["label"] == "Daft Punk"
    # grouped id-less key: members' id-less listens agree on the canonical artist
    assert credits[encode_name_key(Grouped(ROOT, "homework"))] == [
        {"key": ROOT, "label": "Daft Punk"}
    ]
    # reused album id across unrelated artists never links
    assert credits[G] == []
    # a non-root canonical in a Grouped key is rejected
    bogus = env.hist.credits_batch("albums", [encode_name_key(Grouped(OTHER, "homework"))])
    assert bogus["credits"][encode_name_key(Grouped(OTHER, "homework"))] == []


def test_public_feed_canonical_credits_dedup_and_artwork(env):
    env.merge()
    batch = env.feed.fetch("UTC", 100, reference=datetime(2026, 2, 1, tzinfo=UTC))
    by_title = {}
    for item in batch.items:
        by_title.setdefault(item.title, []).append(item)
    lucky = by_title["Get Lucky"][0]
    assert [(a.key, a.label) for a in lucky.artists] == [
        (ROOT, "Daft Punk"),
        ("name:pharrell", "Pharrell"),
    ]
    dafunk = [i for i in by_title["Da Funk"] if i.artists[0].key == ROOT]
    assert len(dafunk) == 2
    assert batch.generation.endswith(":1")
    # covers fall back to the group's image via the canonical primary artist
    assert all(i.image_url == IMG for i in by_title["One More Time"])
    fixture = json.loads((FIXTURES / "history_page_canonical.json").read_text())["body"]
    assert set(fixture) >= {"items", "generation"}


# ---------------------------------------------------------------- (2) mixed credit / kid reuse


def test_reused_kid_follows_artist_not_global_mapping(env):
    """G is Discovery for the group and "Different" for OTHER: scoped second tier only."""
    before = counts(env.hist.rankings(OTHER, "albums", limit=100))
    env.merge()
    after = counts(env.hist.rankings(OTHER, "albums", limit=100))
    assert before == after == {G: 1}
    labels = {i.key: i.label for i in env.hist.rankings(OTHER, "albums", limit=100).items}
    assert labels[G] == "Different"
    labels = {i.key: i.label for i in env.hist.rankings(ROOT, "albums", limit=100).items}
    assert labels[G] == "Discovery"


def test_mixed_credit_listen_counts_once_and_weights_stay_whole(env):
    op = env.merge()
    assert env.hist.summary(ROOT).total_listens == 5
    env.undo(op)
    assert env.hist.summary(ROOT).total_listens == 3
    assert env.hist.summary(NAME).total_listens == 3  # l1, l4, l5
    assert env.hist.summary(NAME).resolved_from is None


# ---------------------------------------------------------------- (3) replay / later graph changes


def test_replay_returns_original_holders_after_later_changes(env):
    idem = uuid.uuid4()
    with env.db.begin() as c:
        seed_identity(c, "Pharrell", listens=1, key="name:pharrell")
    first = env.merge(idem=idem, image_from="source")
    env.merge("name:pharrell", ROOT)  # later graph change
    with env.db.begin() as c:
        again = commit(c, NAME, ROOT, idem=idem, image_from="source")
    for field in ("operation_id", "display_name_key", "display_image_key"):
        assert again[field] == first[field]
    # chain resolves to the final root; undoing the first op frees only its source
    assert env.hist.summary(NAME).key == ROOT
    assert env.hist.summary("name:pharrell").key == ROOT
    env.undo(first)
    assert env.hist.summary(NAME).resolved_from is None
    assert env.hist.summary("name:pharrell").key == ROOT
    assert env.hist.summary(NAME).total_listens == 3


def test_chain_and_later_remerge_resolve_to_final_root(env):
    third = "22222222-3333-4444-8555-666666666666"
    with env.db.begin() as c:
        seed_identity(c, "DP Alt", listens=1, mbid=third)
        listen(c, "2026-01-05T10:00:00Z", "Alt", "Alt Album", [("DP Alt", third)])
    env.merge()
    env.merge(ROOT, third)  # ROOT (with its member) now moves under `third`
    s = env.hist.summary(NAME)
    assert s.key == third and s.resolved_from == NAME and s.total_listens == 6
    assert env.hist.rankings(ROOT, "tracks", limit=100).artist_key == third


# ---------------------------------------------------------------- helpers/units


def test_remap_credits_and_codec_roundtrip():
    from music_dashboard.infrastructure.persistence.identity_map import Canon, remap_credits

    canon = {"a": Canon("r", "R", None, "r"), "b": Canon("r", "R", None, "r")}
    credits = [
        {"key": "a", "label": "x"},
        {"key": "z", "label": "z"},
        {"key": "z", "label": "z"},
        {"key": "b", "label": "y"},
        {"key": None, "label": "?"},
    ]
    assert remap_credits(canon, credits) == [
        {"key": "r", "label": "R"},
        {"key": "z", "label": "z"},
        {"key": "z", "label": "z"},
        {"key": None, "label": "?"},
    ]
    key = encode_name_key(Grouped(ROOT, "t"))
    assert key == f'name:["", "t", "{ROOT}"]' and decode_name_key(key) == Grouped(ROOT, "t")
    assert decode_name_key('name:["a", "t"]') == Pair("a", "t")


def test_legacy_sql_selected_when_map_empty(env):
    p = q.params(ROOT)
    assert q.match(p) is q.MATCH and q.scoped(p) is q.SCOPED
    g = q.params(ROOT, members=[ROOT, NAME])
    assert g["mbids"] == [ROOT] and g["names"] == ["daft punk"]
    assert q.match(g) is q.MATCH_GROUP


def test_grouped_id_less_key_cover_falls_back_to_member_name_keys(env):
    with env.db.begin() as c:
        c.execute(
            text(
                "INSERT INTO artwork_name(entity_type,name_key,source,image_url,status,"
                "match_kind,provider_ref) VALUES ('album',:k,'deezer',:u,'resolved',"
                "'album_title','1')"
            ),
            {"k": encode_name_key(Pair("daft punk", "homework")), "u": IMG},
        )
    env.merge()
    items = {i.key: i for i in env.hist.rankings(ROOT, "albums", limit=100).items}
    assert items[encode_name_key(Grouped(ROOT, "homework"))].image_url == IMG


def _artwork_name(c, kind, key):
    c.execute(
        text(
            "INSERT INTO artwork_name(entity_type,name_key,source,image_url,status,"
            "match_kind,provider_ref) VALUES (:t,:k,'deezer',:u,'resolved','album_title','1')"
        ),
        {"t": kind, "k": key, "u": IMG},
    )


def test_grouped_listen_ignores_other_artists_legacy_album_bucket(env):
    other_rg = str(uuid.uuid4())
    with env.db.begin() as c:
        # Unrelated artist's same-titled album sharing the raw artist string "Daft Punk".
        listen(c, "2026-01-05T10:00:00Z", "X", "Shared", [("Other Artist", OTHER)],
               raw="Daft Punk", rg=other_rg)  # fmt: skip
        listen(c, "2026-01-05T11:00:00Z", "Y", "Shared", [("Daft Punk", ROOT)])
    env.merge()
    keys = {i.key for i in env.hist.rankings(ROOT, "albums", limit=100).items}
    assert encode_name_key(Grouped(ROOT, "shared")) in keys
    assert other_rg not in keys


def test_credit_less_listen_resolves_through_map_and_undo(env):
    with env.db.begin() as c:
        listen(c, "2026-01-06T10:00:00Z", "Solo", "Alone", [], raw="Daft Punk")
    ref = datetime(2026, 2, 1, tzinfo=UTC)

    def keys():
        page = env.feed.fetch("UTC", 100, reference=ref)
        return [a.key for i in page.items if i.title == "Solo" for a in i.artists]

    assert keys() == ["name:daft punk"]
    op = env.merge()
    assert keys() == [ROOT]
    env.undo(op)
    assert keys() == ["name:daft punk"]


def test_artwork_chain_own_beats_synthetic_and_blank_title_key(env):
    from music_dashboard.infrastructure.persistence.artwork_resolver import (
        resolve_ranked_artwork,
    )

    assert decode_name_key('name:["daft punk", ""]') is None
    assert decode_name_key('name:["daft punk", ""]', allow_blank_title=True) == Pair(
        "daft punk", ""
    )
    with env.db.begin() as c:
        _artwork_name(c, "track", 'name:["daft punk", "da funk"]')
    env.merge()
    params = {"casefold": q.CASEFOLD, "whitespace": q.WHITESPACE}
    with env.engine.connect() as c:
        got = resolve_ranked_artwork(c, "track", ['name:["daft punk", ""]'], params)
        assert got  # artist fallback for the blank-title legacy key
        grouped = encode_name_key(Grouped(ROOT, "da funk"))
        assert resolve_ranked_artwork(c, "track", [grouped], params)[grouped]
        art = resolve_ranked_artwork(c, "artist", [ROOT], params)
        assert ROOT in art


def _grouped_cover(env, kind, title, key_title, projection="ranking"):
    from music_dashboard.infrastructure.persistence.artwork_resolver import (
        resolve_artwork,
    )

    params = {"casefold": q.CASEFOLD, "whitespace": q.WHITESPACE}
    key = encode_name_key(Grouped(ROOT, key_title))
    with env.engine.connect() as c:
        return resolve_artwork(c, kind, [key], params, projection).get(key)


def test_grouped_artwork_ignores_listen_whose_primary_identity_is_unrelated(env):
    """12.5.1/12.5.4: raw string 'Daft Punk' but an UNMAPPED primary MBID is not in the bucket,
    so its legacy cover must not be used for the grouped key."""
    stranger = str(uuid.uuid4())
    with env.db.begin() as c:
        listen(c, "2026-01-06T10:00:00Z", "T", "Orphan", [("Stranger", stranger)], raw="Daft Punk")
        _artwork_name(c, "album", 'name:["daft punk", "orphan"]')
    env.merge()
    assert _grouped_cover(env, "album", "Orphan", "orphan") is None


def test_grouped_artwork_uses_only_raw_keys_of_contributing_listens(env):
    with env.db.begin() as c:
        # Contributing: id-less listen, primary credit is a group member, raw string differs.
        listen(c, "2026-01-06T11:00:00Z", "T", "Solo", [("Daft Punk", ROOT)], raw="Daft Punk & Co")
        # Primary-credit spelling only (not a raw key) must not be a candidate.
        _artwork_name(c, "album", 'name:["daft punk", "solo"]')
    env.merge()
    assert _grouped_cover(env, "album", "Solo", "solo") is None
    with env.db.begin() as c:
        _artwork_name(c, "album", 'name:["daft punk & co", "solo"]')
    assert _grouped_cover(env, "album", "Solo", "solo")


def test_grouped_artwork_excludes_album_listen_attached_to_an_id(env):
    """An album listen that carries a release id projects to that id, not the id-less bucket."""
    with env.db.begin() as c:
        listen(
            c, "2026-01-06T12:00:00Z", "T", "Attached", [("Daft Punk", ROOT)], rg=str(uuid.uuid4())
        )
        _artwork_name(c, "album", 'name:["daft punk", "attached"]')
    env.merge()
    assert _grouped_cover(env, "album", "Attached", "attached") is None


BASELINE = "6a0b206"  # last commit before the merge work
ADDITIVE = {"resolved_from", "artist_key", "action", "genre_refs"}  # 4.5 + item-merge + genre pages


def _strip(value):
    if isinstance(value, dict):
        return {k: _strip(v) for k, v in value.items() if k not in ADDITIVE}
    if isinstance(value, list):
        return [_strip(v) for v in value]
    return value


def test_empty_map_output_equals_baseline_code_on_same_database(env, api_url, tmp_path):
    """True parity: the pre-merge reader code (6a0b206) and this tree return the same data."""
    import os
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[3]
    archive = subprocess.run(
        ["git", "archive", BASELINE, "server/src"], cwd=root, capture_output=True
    )
    if archive.returncode:
        pytest.skip(f"baseline commit {BASELINE} not available")
    subprocess.run(["tar", "-x", "-C", str(tmp_path)], input=archive.stdout, check=True)
    with env.db.begin() as c:
        for mbid, code in ((ROOT, "FR"), (OTHER, "US")):
            c.execute(
                text("INSERT INTO artist_countries(artist_mbid,country_code) VALUES (:m,:c)"),
                {"m": mbid, "c": code},
            )
    with env.db.begin() as c:  # credit-less listen: the only intended change (11.4)
        c.execute(
            text(
                """INSERT INTO listens(user_name,listened_at,recording_msid,track_name,artist_name,
                   release_name) VALUES ('t',CAST('2026-01-05T09:00:00Z' AS timestamptz),
                   CAST(:m AS uuid),'Solo','Daft Punk','Solo LP')"""
            ),
            {"m": str(uuid.uuid4())},
        )
    script = Path(__file__).with_name("parity_snapshot.py")
    results = []
    for src in (tmp_path / "server" / "src", root / "server" / "src"):
        run = subprocess.run(
            [
                sys.executable,
                str(script),
                str(env.engine.url.render_as_string(hide_password=False)),
                R3,
            ],
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "PYTHONPATH": os.pathsep.join(
                    [str(src), str(root / "server")]
                    + [
                        p
                        for p in os.environ.get("PYTHONPATH", "").split(os.pathsep)
                        if p and not p.startswith(str(root / "server" / "src"))
                    ]
                ),
            },
        )
        assert run.returncode == 0, run.stderr[-800:]
        results.append(json.loads(run.stdout.splitlines()[-1]))
    base, new = results
    new = _strip(new)
    # Intended change (11.4): the credit-less row gets its `name:` fallback credit key and, through
    # it, the artist artwork. Normalize ONLY that, then compare the full feeds.
    base_feed, new_feed = base.pop("feed"), new.pop("feed")
    changed = [
        item for item in base_feed["items"] if any(a["key"] is None for a in item["artists"])
    ]
    assert len(changed) == 1 and changed[0]["artists"][0]["label"] == "Daft Punk"
    changed[0]["artists"][0]["key"] = NAME
    changed[0]["image_url"] = IMG
    # Intended change (album titles): one MBID carrying "Discovery" (2 listens, 2 songs) and
    # "Different" (1 listen) is now titled by the best-supported spelling, not alphabetically.
    for name, payload in base.items():
        if ":rankings/albums:" in name:
            for item in payload["items"]:
                if item["key"] == G and item["label"] == "Different":
                    item["label"] = "Discovery"
    assert base_feed == new_feed  # rows, order, credits, artwork, cursors
    assert base == new
    assert len(base) > 30
    for k in (
        "rankings/artists",
        "rankings/albums",
        "rankings/tracks",
        "countries",
        "countries/artists",
    ):
        rows = [v.get("items") or v.get("countries") for kk, v in base.items() if f":{k}:" in kk]
        assert rows and all(rows), k  # the compared surfaces are not vacuous


def test_idless_album_listen_attached_to_canonical_id_is_no_ranking_contributor(env):
    """Ranking projection (statistics grouped_albums): the group has an id for album 'Attach', so
    the id-less 'Attach' listen attaches to that id and must not supply a Grouped-key cover.
    History projection has no canonical-album merge, so the same listen still contributes."""
    with env.db.begin() as c:
        listen(
            c, "2026-01-07T10:00:00Z", "T1", "Attach", [("Daft Punk", ROOT)], rg=str(uuid.uuid4())
        )
        listen(c, "2026-01-07T11:00:00Z", "T2", "Attach", [("Daft Punk", None)], raw="Daft Punk")
        _artwork_name(c, "album", 'name:["daft punk", "attach"]')
    env.merge()
    assert _grouped_cover(env, "album", "Attach", "attach") is None
    assert _grouped_cover(env, "album", "Attach", "attach", "history")
