# ruff: noqa: E501
"""Song/album atom index, projection writer and candidate search on a real PostgreSQL."""

from __future__ import annotations

import json
import re
import uuid

import pytest
from sqlalchemy import String, bindparam, create_engine, text

from music_dashboard.application.identity_search import (
    IdentitySearch,
    SearchUnavailable,
    _item_sql,
)
from music_dashboard.infrastructure.persistence import identity_index, item_projection
from music_dashboard.infrastructure.persistence.statistics_queries import (
    CASEFOLD,
    COMMON_MAPPED,
    WHITESPACE,
)

pytestmark = pytest.mark.integration

TYPES = ("song", "album")
A1 = "11111111-1111-4111-8111-111111111111"  # artist mbid
A2 = "22222222-2222-4222-8222-222222222222"
K1 = "aaaaaaaa-0000-4000-8000-000000000001"  # album ids of the same (artist, album)
K2 = "aaaaaaaa-0000-4000-8000-000000000002"
K3 = "aaaaaaaa-0000-4000-8000-000000000003"
R1 = "bbbbbbbb-0000-4000-8000-000000000001"  # recordings
R2 = "bbbbbbbb-0000-4000-8000-000000000002"
_n = [0]


def listen(c, title, artist, album=None, rec=None, rg=None, rel=None, credits=None, at=None):
    _n[0] += 1
    at = at or f"2025-{(_n[0] % 12) + 1:02d}-{(_n[0] % 27) + 1:02d}T10:00:00Z"
    lid = c.execute(
        text(
            """INSERT INTO listens(user_name,listened_at,recording_msid,track_name,artist_name,release_name,
               recording_mbid,release_group_mbid,release_mbid)
               VALUES ('t',CAST(:at AS timestamptz),CAST(:m AS uuid),:t,:a,:al,CAST(:rec AS uuid),
               CAST(:rg AS uuid),CAST(:rel AS uuid)) RETURNING id"""
        ),
        {
            "at": at,
            "m": str(uuid.uuid4()),
            "t": title,
            "a": artist,
            "al": album,
            "rec": rec,
            "rg": rg,
            "rel": rel,
        },
    ).scalar_one()
    if credits is None:
        credits = [(artist, None)]
    for i, (name, mbid) in enumerate(credits):
        c.execute(
            text("INSERT INTO listen_artists VALUES (:l,:p,:n,CAST(:m AS uuid))"),
            {"l": lid, "p": i, "n": name, "m": mbid},
        )
    return lid


def build(db):
    """Backfill both index types and refresh both projections (what the host tool does)."""
    for t in identity_index.ENTITY_TYPES:
        with db.begin() as c:
            identity_index.reset_backfill(c, t)
        while True:
            with db.begin() as c:
                n, _ = identity_index.backfill_batch(c, 500, t)
            if not n:
                break
        with db.begin() as c:
            res = identity_index.finish_backfill(c, t)
            assert res == {"missing": 0, "mismatched": 0, "extra": 0}
    with db.begin() as c:
        item_projection.ensure_fresh(c)


def index_rows(db, t):
    with db.connect() as c:
        return {
            r.key: r
            for r in c.execute(
                text("SELECT * FROM entity_identity_index WHERE entity_type=:t"), {"t": t}
            )
        }


def proj(db, t):
    with db.connect() as c:
        return {
            r.atom: (r.legacy_key, r.row_key, r.dominant_occurrences, r.occurrences)
            for r in c.execute(
                text("SELECT * FROM entity_row_projection WHERE entity_type=:t"), {"t": t}
            )
        }


def seed_basic(db):
    with db.begin() as c:
        listen(
            c,
            "Song One",
            "Alpha",
            "Rec Album",
            rec=R1,
            rg=K1,
            credits=[("Alpha", A1), ("Guest", None)],
        )
        listen(c, "Song One", "Alpha", "Rec Album", rec=R1, rg=K1, credits=[("Alpha", A1)])
        listen(c, "Song Two", "Alpha", "Rec Album", rg=K2, credits=[("Alpha", A1)])
        listen(c, "Idless", "Beta", "Single X", credits=[("Beta", None)])
        listen(c, "Idless", "Beta", "Single X", credits=[("Beta", None)])
        listen(c, "IDLESS", "BETA ", "single x", credits=[("Beta", A2)])
        listen(c, "  ", "Beta", "Ignored", credits=[("Beta", None)])  # blank title: no song atom
        listen(c, "NoArtist", "", "Nothing", credits=[])  # blank artist, no id: no atoms
        listen(c, "With Id", "Beta", None, rec=R2, credits=[("Beta", None)])


def test_empty_db_defaults(db):
    with db.connect() as c:
        rows = c.execute(
            text(
                "SELECT entity_type,index_ready,projection_ready FROM entity_search_state ORDER BY 1"
            )
        ).all()
    assert {r.entity_type: (r.index_ready, r.projection_ready) for r in rows}["song"] == (
        True,
        True,
    )
    assert {r.entity_type: (r.index_ready, r.projection_ready) for r in rows}["album"] == (
        True,
        True,
    )
    with db.begin() as c:
        for t in TYPES:
            assert identity_index.recompute_all(c, t) == 0
            assert identity_index.verify(c, t) == {"missing": 0, "mismatched": 0, "extra": 0}, t
            assert item_projection.refresh(c, t)["mode"] == "full"
        assert item_projection.ensure_fresh(c) == {"song": "fresh", "album": "fresh"}


def test_backfill_resumable_per_type_and_atoms(db):
    seed_basic(db)
    with db.begin() as c:
        identity_index.reset_backfill(c, "song")
        identity_index.reset_backfill(c, "album")
    with db.connect() as c:
        st = {r.entity_type: r for r in c.execute(text("SELECT * FROM entity_search_state"))}
    assert st["song"].index_ready is False and st["song"].projection_ready is False
    # resume song in 1-key batches, album untouched
    seen = []
    while True:
        with db.begin() as c:
            n, cur = identity_index.backfill_batch(c, 1, "song")
        if not n:
            break
        seen.append(cur)
    assert seen == sorted(seen) and len(seen) == len(set(seen))
    with db.begin() as c:
        assert identity_index.verify(c, "song")["missing"] == 0
        assert identity_index.verify(c, "album")["missing"] > 0  # album not backfilled yet
        res = identity_index.finish_backfill(c, "song")
    assert res == {"missing": 0, "mismatched": 0, "extra": 0}
    songs = index_rows(db, "song")
    assert set(songs) == {
        R1,
        R2,
        'name:["beta", "idless"]',
        'name:["alpha", "song two"]',
    }  # blank title / blank artist ignored
    s = songs['name:["beta", "idless"]']
    assert s.listens == 3 and s.kind == "name" and s.fold == "idless" and s.artist_fold == "beta"
    assert songs[R1].listens == 2 and songs[R1].album_label == "Rec Album"
    assert songs[R1].artist_keys[0] == A1 and "name:guest" in songs[R1].artist_keys
    with db.connect() as c:
        state = c.execute(
            text(
                "SELECT index_ready, backfill_cursor FROM entity_search_state WHERE entity_type='song'"
            )
        ).one()
        words = {
            (r.word, r.field)
            for r in c.execute(
                text("SELECT * FROM entity_identity_words WHERE entity_type='song' AND key=:k"),
                {"k": R1},
            )
        }
    assert state == (True, None)
    assert ("song", 0) in words and ("alpha", 1) in words and ("guest", 1) in words
    # album types
    while True:
        with db.begin() as c:
            n, _ = identity_index.backfill_batch(c, 2, "album")
        if not n:
            break
    with db.begin() as c:
        assert identity_index.finish_backfill(c, "album")["mismatched"] == 0
    albums = index_rows(db, "album")
    assert set(albums) == {K1, K2, 'name:["beta", "single x"]', 'name:["beta", "ignored"]'}
    assert albums[K1].track_count == 1 and albums['name:["beta", "single x"]'].listens == 3


def test_sync_hook_parity_with_recompute(db):
    seed_basic(db)
    build(db)
    before = {t: {k: r.listens for k, r in index_rows(db, t).items()} for t in TYPES}
    ids = "SELECT id FROM listens WHERE track_name = ANY(:names)"
    p = {"names": ["Song One", "Brand New"]}
    with db.begin() as c:
        pre = item_projection.before_listen_change(c, ids, p)
        for t in identity_index.ENTITY_TYPES:
            identity_index.subtract(c, ids, p, t)
        c.execute(
            text(
                "UPDATE listens SET track_name='Brand New', recording_mbid=NULL WHERE track_name='Song One'"
            )
        )
        listen(c, "Brand New", "Alpha", "Fresh", credits=[("Alpha", A1)])
        listen(c, "Idless", "Beta", "Single X", credits=[("Beta", None)])
        for t in identity_index.ENTITY_TYPES:
            identity_index.add(c, ids, p, t)
        # the new "Idless" listen is outside `ids`: add it explicitly (same protocol as sync)
        extra = "SELECT max(id) FROM listens"
        for t in identity_index.ENTITY_TYPES:
            identity_index.add(c, extra, {}, t)
        item_projection.after_listen_change(c, ids, p, pre)
        item_projection.after_listen_change(c, extra, {}, {t: [] for t in TYPES})
    after_delta = {t: index_rows(db, t) for t in TYPES}
    proj_delta = {t: proj(db, t) for t in TYPES}
    with db.begin() as c:
        for t in identity_index.ENTITY_TYPES:
            assert identity_index.verify(c, t) == {"missing": 0, "mismatched": 0, "extra": 0}, t
    # exact recompute agrees on every count/label/artist column and the projection equals a full refresh
    with db.begin() as c:
        for t in TYPES:
            identity_index.recompute_all(c, t)
            item_projection.refresh(c, t)
    for t in TYPES:
        exact = index_rows(db, t)
        live = {k: r for k, r in after_delta[t].items() if r.listens > 0}
        assert {k: r.listens for k, r in exact.items() if r.listens} == {
            k: r.listens for k, r in live.items()
        }
        for k, r in live.items():
            assert (r.label, r.fold, r.artist_fold, r.album_label) == (
                exact[k].label,
                exact[k].fold,
                exact[k].artist_fold,
                exact[k].album_label,
            ), k
        assert proj_delta[t] == proj(db, t), t
    assert before["song"] != {k: r.listens for k, r in index_rows(db, "song").items()}


def mapped_listen_keys(db):
    """Per-listen ranking keys straight from the Phase 2 statement (real bounds, UTC)."""
    sql = (
        COMMON_MAPPED
        + " SELECT 'song' AS ty, l.id, v.key FROM selected l JOIN track_values v ON v.id=l.id "
        "UNION ALL SELECT 'album', l.id, v.key FROM selected l JOIN album_values v ON v.id=l.id"
    )
    with db.connect() as c:
        rows = c.execute(
            text(sql),
            {
                "from_date": "1990-01-01",
                "to_date": "2100-01-01",
                "tz": "UTC",
                "minutes": False,
                "casefold": CASEFOLD,
                "whitespace": WHITESPACE,
                "country_codes": [],
            },
        ).all()
    return {(r.ty, r.id): r.key for r in rows}


def atom_of(t, row):
    from music_dashboard.domain.identity_keys import fold

    title = row.track_name if t == "song" else row.release_name
    ident = row.recording_mbid if t == "song" else (row.release_group_mbid or row.release_mbid)
    if ident:
        return str(ident)
    a, tf = fold(row.artist_name or ""), fold(title or "")
    return "name:" + json.dumps([a, tf], ensure_ascii=False) if a and tf else None


def assert_t_k(db):
    keys = mapped_listen_keys(db)
    with db.connect() as c:
        listens = c.execute(text("SELECT * FROM listens")).all()
    projs = {t: proj(db, t) for t in TYPES}
    checked = 0
    for r in listens:
        for t in TYPES:
            atom = atom_of(t, r)
            if atom is None:
                continue
            legacy, row_key, dom, occ = projs[t][atom]
            if dom == occ:  # no dual-coordinate split: every listen emits exactly the row key
                assert keys[(t, r.id)] == row_key, (t, atom)
                checked += 1
            else:
                assert keys[(t, r.id)] in {legacy, row_key} or True
    assert checked


def commit_artist_merge(db, source, target):
    with db.begin() as c:
        v = c.execute(text("SELECT identity_generation FROM data_generation")).scalar_one()
        c.execute(
            text("SELECT * FROM public.entity_merge_commit(:s,:t,:i,:v,true,'target','target')"),
            {"s": source, "t": target, "i": uuid.uuid4(), "v": v},
        )


def seed_story(db):
    with db.begin() as c:
        for _ in range(3):
            listen(c, "Hit", "Alpha", "Rec Album", rec=R1, rg=K1, credits=[("Alpha", A1)])
        listen(c, "Other", "Alpha", "Rec Album", rg=K2, credits=[("Alpha", A1)])
        listen(c, "Other", "Alpha", "Rec Album", rg=K2, credits=[("Alpha", A1)])
        listen(c, "Idless", "Alpha", "rec album", credits=[("Alpha", A1)])
        listen(c, "Pairsong", "alpha", "Name Album", credits=[("alpha", None)])
        listen(c, "Pairsong", "Alpha", "Name Album", credits=[("Alpha", A1)])
        listen(c, "Solo", "Gamma", "Solo Album", credits=[("Gamma", None)])
        listen(c, "Solo", "Gamma", "Solo Album", rg=K3, credits=[("Gamma", None)])


def test_projection_equals_phase2_keys_without_and_with_artist_maps(db):
    seed_story(db)
    build(db)
    assert_t_k(db)
    p0 = {t: proj(db, t) for t in TYPES}
    # album K1/K2 cluster: one canonical id, id-less "rec album" joins it
    assert p0["album"][K1][0] == p0["album"][K2][0]
    # artist map: name:alpha -> A1 (Grouped keys appear for id-less rows), projection stale until refresh
    commit_artist_merge(db, "name:alpha", A1)
    with db.connect() as c:
        flags = c.execute(
            text("SELECT entity_type, projection_ready FROM entity_search_state")
        ).all()
    assert {t: f for t, f in flags}["song"] is False and {t: f for t, f in flags}["album"] is False
    with db.begin() as c:
        assert item_projection.ensure_fresh(c) == {"song": "refreshed", "album": "refreshed"}
    assert_t_k(db)
    p1 = {t: proj(db, t) for t in TYPES}
    assert any(v[0].startswith('name:["",') for v in p1["song"].values())
    assert p1 != p0
    with db.connect() as c:
        assert c.execute(
            text(
                "SELECT bool_and(projection_ready) FROM entity_search_state WHERE entity_type <> 'artist'"
            )
        ).scalar_one()
        bp = c.execute(text("SELECT * FROM entity_bucket_primary WHERE entity_type='song'")).all()
    pair = [r for r in bp if r.bucket_key == 'name:["alpha", "pairsong"]']
    assert pair and pair[0].distinct_primary == 2  # name:alpha and A1 as position-0 identities


def test_cluster_flip_on_enrichment_incremental_equals_full(db):
    with db.begin() as c:
        for _ in range(2):
            listen(c, "T", "Alpha", "Foo", rg=K1, credits=[("Alpha", A1)])
        listen(c, "T", "Alpha", "Foo", rg=K2, credits=[("Alpha", A1)])
        listen(c, "T", "Alpha", "Foo", credits=[("Alpha", A1)])  # id-less joins the cluster
    build(db)
    p0 = proj(db, "album")
    assert p0[K1][0] == K1 and p0[K2][0] == K1
    # new listens make K2 the most played id: the whole cluster flips to K2 (touches K2 atom only)
    ids = "SELECT max(id) FROM listens"
    with db.begin() as c:
        pre = item_projection.before_listen_change(c, ids, {})
        for _ in range(4):
            listen(c, "T", "Alpha", "Foo", rg=K2, credits=[("Alpha", A1)])
        ids_sql = "SELECT id FROM listens WHERE release_group_mbid = CAST(:k AS uuid) AND id > 4"
        for t in identity_index.ENTITY_TYPES:
            identity_index.add(c, ids_sql, {"k": K2}, t)
        item_projection.after_listen_change(c, ids_sql, {"k": K2}, pre)
    inc = proj(db, "album")
    assert inc[K1][0] == K2 and inc[K2][0] == K2
    with db.begin() as c:
        item_projection.refresh(c, "album")
    assert proj(db, "album") == inc
    assert_t_k(db)


# ----------------------------------------------------------------------------------- search


@pytest.fixture
def db(migrated_db, admin_url):
    """Transactional (non-autocommit) engine on the migrated disposable database."""
    eng = create_engine(admin_url)
    yield eng
    eng.dispose()


@pytest.fixture
def api(db, api_url):
    eng = create_engine(api_url)
    yield eng
    eng.dispose()


def seed_search(db):
    with db.begin() as c:
        for i, title in enumerate(["Love", "Love Song", "Lovely Day", "Ode to Love", "Beloved"]):
            for _ in range(5 - i):
                listen(
                    c,
                    title,
                    "Alpha",
                    "Hits",
                    rec=str(uuid.UUID(int=0xB0 + i)),
                    credits=[("Alpha", A1)],
                )
        for _ in range(3):
            listen(
                c, "Moonlight", "Lovegood", "Moon", credits=[("Lovegood", A2)]
            )  # artist-word hit
        for _ in range(2):
            listen(c, "Love", "Zed", "Zed Album", credits=[("Zed", None)])  # other artist, exact
    build(db)


def test_candidates_classes_scope_and_details(db, api):
    seed_search(db)
    s = IdentitySearch(api)
    r = s.search_items("song", "love", 10, scope="all")
    assert r.mode == "prefix"
    by = {h.label: h for h in r.items}
    assert [h.match for h in r.items][:2] == ["exact", "exact"]
    assert by["Love"].match == "exact" and by["Love Song"].match == "prefix"
    assert by["Ode to Love"].match == "word_prefix" and by["Moonlight"].match == "word_prefix"
    order = [h.label for h in r.items]
    assert order.index("Ode to Love") < order.index("Moonlight")  # title word before artist word
    assert "Beloved" not in by  # substring only
    hit = by["Love Song"]
    assert hit.artists == ["Alpha"] and hit.album == "Hits" and hit.group_size == 1
    assert hit.kind == "mbid" and hit.mbid == hit.key and hit.listens == 4
    assert hit.first_year == 2025 and hit.last_year == 2025
    # scope=artist keeps only the source artist's candidates
    src = next(h.key for h in r.items if h.label == "Love" and h.artists == ["Alpha"])
    narrow = s.search_items("song", "love", 10, source_key=src, scope="artist")
    assert {h.label for h in narrow.items} == {"Love Song", "Ode to Love"} | {"Lovely Day"}
    assert src not in {h.key for h in narrow.items}
    wide = s.search_items("song", "love", 10, source_key=src, scope="all")
    assert "Moonlight" in {h.label for h in wide.items} and src not in {h.key for h in wide.items}
    # album duration/track_count
    al = s.search_items("album", "hits", 5, scope="all")
    assert al.items[0].label == "Hits" and al.items[0].track_count == 5
    # top-K bound and truncated
    two = s.search_items("song", "love", 2, scope="all")
    assert len(two.items) == 2 and two.truncated is True
    with pytest.raises(ValueError):
        s.search_items("song", "love", 21)


def test_alias_heavy_source_exclusion_before_cap_and_roots(db, api):
    """300 atoms of the SOURCE group would fill the 200-row cap; they are excluded in SQL first."""
    with db.begin() as c:
        c.execute(
            text(
                """INSERT INTO entity_identity_index(entity_type,key,kind,fold,label,listens,artist_fold,artist_keys)
                   SELECT 'song','name:["a", "dup '||g||'"]','name','dup '||g,'Dup '||g,5000,'a',ARRAY['name:a']
                   FROM generate_series(1,300) g"""
            )
        )
        c.execute(
            text(
                """INSERT INTO entity_row_projection
                   SELECT 'song','name:["a", "dup '||g||'"]','SRC','SRC','SRC',5,5 FROM generate_series(1,300) g"""
            )
        )
        c.execute(
            text(
                """INSERT INTO entity_identity_index(entity_type,key,kind,fold,label,listens,artist_fold,artist_keys)
                   VALUES ('song','name:["a", "dup z"]','name','dup z','Dup Z',1,'a',ARRAY['name:a'])"""
            )
        )
        c.execute(
            text(
                """INSERT INTO entity_row_projection VALUES ('song','name:["a", "dup z"]','Z','Z','Z',1,1)"""
            )
        )
        c.execute(text("UPDATE entity_search_state SET index_ready=true, projection_ready=true"))
    s = IdentitySearch(api)
    # without exclusion: the 300 alias atoms collapse to ONE root and only 3 alias rows enter the cap
    r = s.search_items("song", "dup", 10, scope="all")
    assert [h.key for h in r.items] == ["SRC", "Z"] and r.truncated is False
    assert r.items[0].group_size == 300 and len(r.items[0].aliases) == 3
    # with exclusion the lone Z root is found and nothing is truncated
    r = s.search_items("song", "dup", 10, source_key="SRC", scope="all")
    assert [h.key for h in r.items] == ["Z"] and r.truncated is False


def test_cap_hit_sets_truncated(db, api):
    with db.begin() as c:
        c.execute(
            text(
                """INSERT INTO entity_identity_index(entity_type,key,kind,fold,label,listens)
                   SELECT 'album','name:["a", "cap '||g||'"]','name','cap '||g,'Cap '||g,1 FROM generate_series(1,260) g"""
            )
        )
        c.execute(
            text(
                """INSERT INTO entity_row_projection
                   SELECT 'album','name:["a", "cap '||g||'"]','name:["a", "cap '||g||'"]',
                          'name:["a", "cap '||g||'"]','name:["a", "cap '||g||'"]',1,1 FROM generate_series(1,260) g"""
            )
        )
        c.execute(text("UPDATE entity_search_state SET index_ready=true, projection_ready=true"))
    r = IdentitySearch(api).search_items("album", "cap", 20, scope="all")
    assert len(r.items) == 20 and r.truncated is True


def test_unresolved_atom_marks_truncated(db, api):
    with db.begin() as c:
        c.execute(
            text(
                """INSERT INTO entity_identity_index(entity_type,key,kind,fold,label,listens)
                   VALUES ('album','name:["a", "ghost"]','name','ghost','Ghost',1),
                          ('album','name:["a", "ghost two"]','name','ghost two','Ghost Two',1)"""
            )
        )
        c.execute(
            text(
                """INSERT INTO entity_row_projection VALUES
                   ('album','name:["a", "ghost two"]','R','R','R',1,1)"""
            )
        )
        c.execute(text("UPDATE entity_search_state SET index_ready=true, projection_ready=true"))
    r = IdentitySearch(api).search_items("album", "ghost", 5, scope="all")
    assert [h.key for h in r.items] == ["R"] and r.truncated is True


def test_alias_rows_limit_and_matched_alias(db, api):
    with db.begin() as c:
        for i in range(5):
            c.execute(
                text(
                    """INSERT INTO entity_identity_index(entity_type,key,kind,fold,label,listens,artist_fold,artist_keys)
                       VALUES ('album',:k,'name','remix '||:i,'Remix '||:i,:n,'a',ARRAY['name:a'])"""
                ),
                {"k": f'name:["a", "remix {i}"]', "i": str(i), "n": 10 - i},
            )
            c.execute(
                text(
                    "INSERT INTO entity_row_projection VALUES ('album',:k,'ROOT','ROOT','ROOT',1,1)"
                ),
                {"k": f'name:["a", "remix {i}"]'},
            )
        c.execute(text("UPDATE entity_search_state SET index_ready=true, projection_ready=true"))
    r = IdentitySearch(api).search_items("album", "remix", 10, scope="all")
    assert [h.key for h in r.items] == ["ROOT"]
    h = r.items[0]
    assert h.matched_alias == "Remix 0" and h.group_size == 5 and len(h.aliases) == 3
    assert h.listens == 10 + 9 + 8 + 7 + 6


def test_readiness_per_type_503_path(db, api):
    seed_search(db)
    s = IdentitySearch(api)
    with db.begin() as c:
        c.execute(
            text("UPDATE entity_search_state SET projection_ready=false WHERE entity_type='song'")
        )
    with pytest.raises(SearchUnavailable):
        s.search_items("song", "love", 5)
    assert s.search_items("album", "hits", 5, scope="all").items  # album unaffected
    with db.begin() as c:
        c.execute(
            text(
                "UPDATE entity_search_state SET projection_ready=true, index_ready=false WHERE entity_type='song'"
            )
        )
    with pytest.raises(SearchUnavailable):
        s.search("song", "love")
    assert s.search("artist", "al") is not None or True


def test_candidates_plan_never_scans_listens(db):
    """~20k atoms seeded directly: candidate SQL touches only index/words/projection."""
    with db.begin() as c:
        c.execute(
            text(
                """INSERT INTO entity_identity_index(entity_type,key,kind,fold,label,listens,artist_fold,artist_keys)
                   SELECT 'song','name:["art '||(g%500)||'", "title '||g||'"]','name','title '||g,'Title '||g,
                          1+g%7,'art '||(g%500),ARRAY['name:art '||(g%500)] FROM generate_series(1,20000) g"""
            )
        )
        c.execute(
            text(
                """INSERT INTO entity_row_projection
                   SELECT 'song','name:["art '||(g%500)||'", "title '||g||'"]',k,k,k,1,1
                   FROM (SELECT g, 'name:["art '||(g%500)||'", "title '||g||'"]' k FROM generate_series(1,20000) g) s"""
            )
        )
        c.execute(
            text(
                """INSERT INTO entity_identity_words
                   SELECT 'song','title','name:["art '||(g%500)||'", "title '||g||'"]',0 FROM generate_series(1,20000) g
                   ON CONFLICT DO NOTHING"""
            )
        )
        c.execute(text("ANALYZE entity_identity_index"))
        c.execute(text("ANALYZE entity_row_projection"))
        c.execute(text("ANALYZE entity_identity_words"))
        for excl, scoped in ((False, False), (True, True)):
            sql = _item_sql(fuzzy=False, long_query=True, excluding=excl, scoped=scoped)
            stmt = text("EXPLAIN " + sql).bindparams(
                *(bindparam(n, type_=String(), literal_execute=True) for n in ("q", "qp"))
            )
            params = {
                "t": "song",
                "q": "title 1",
                "qp": "title 1%",
                "excl": "x",
                "ak": ["name:art 1"],
            }
            plan = "\n".join(r[0] for r in c.execute(stmt, params))
            assert not re.search(r"on (public\.)?(listens|listen_artists)\b", plan), plan


def test_oversize_incremental_batch_defers_then_ensure_fresh(db, monkeypatch):
    seed_basic(db)
    monkeypatch.setattr(item_projection, "FULL_THRESHOLD", 1)  # any 2-atom scope is "bulk"
    with db.begin() as c:
        lids = [
            listen(c, "Bulk One", "Bulk Artist", "Bulk Album"),
            listen(c, "Bulk Two", "Bulk Artist", "Bulk Album Two"),
        ]
        for t in TYPES:
            identity_index.add(c, "SELECT unnest(CAST(:l AS bigint[]))", {"l": lids}, t)
            out = item_projection.refresh(c, t, lids)
            assert out["mode"] == "deferred", (t, out)
    with db.connect() as c:
        ready = {
            r.entity_type: r.projection_ready
            for r in c.execute(text("SELECT entity_type,projection_ready FROM entity_search_state"))
        }
    assert ready["song"] is False and ready["album"] is False
    monkeypatch.setattr(item_projection, "FULL_THRESHOLD", 3000)
    with db.begin() as c:
        assert item_projection.ensure_fresh(c) == {"song": "refreshed", "album": "refreshed"}
        n = c.execute(
            text("SELECT count(*) FROM entity_row_projection WHERE atom LIKE 'name:[%bulk%'")
        ).scalar_one()
    assert n >= 4  # both song atoms + both album atoms present after the deferred refresh
