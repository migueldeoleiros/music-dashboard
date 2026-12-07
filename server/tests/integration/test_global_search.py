# ruff: noqa: E501
"""GlobalSearch on a real PostgreSQL: one ranked list over artists, tracks, albums and genres."""

import uuid

import pytest
from sqlalchemy import create_engine, text

from music_dashboard.application.global_search import GlobalSearch, InvalidQuery
from music_dashboard.application.identity_search import SearchUnavailable
from tests.integration.merge_support import seed_identity, set_state, try_enable_trgm

pytestmark = pytest.mark.integration


@pytest.fixture
def api(migrated_db, api_url):
    eng = create_engine(api_url)
    yield eng
    eng.dispose()


@pytest.fixture
def trgm(migrated_db):
    if not try_enable_trgm(migrated_db):
        pytest.skip("pg_trgm unavailable")


def seed_item(c, entity_type, label, artist="Some Artist", listens=1, root=None):
    key = f'name:["{artist.lower()}", "{label.lower()}"]'
    c.execute(
        text(
            "INSERT INTO entity_identity_index(entity_type,key,kind,fold,label,listens,artist_fold,"
            "artist_label,artist_keys,first_at,last_at) VALUES (:t,:k,'name',:f,:l,:n,:af,:al,"
            "ARRAY[:ak],now(),now())"
        ),
        {
            "t": entity_type,
            "k": key,
            "f": label.lower(),
            "l": label,
            "n": listens,
            "af": artist.lower(),
            "al": artist,
            "ak": "name:" + artist.lower(),
        },
    )
    for field, value in enumerate((label.lower(), artist.lower())):
        for word in value.split():
            c.execute(
                text(
                    "INSERT INTO entity_identity_words(entity_type,key,word,field) "
                    "VALUES (:t,:k,:w,:fi) ON CONFLICT DO NOTHING"
                ),
                {"t": entity_type, "k": key, "w": word, "fi": field},
            )
    c.execute(
        text(
            "INSERT INTO entity_row_projection(entity_type,atom,legacy_key,auto_key,row_key,"
            "dominant_occurrences,occurrences) VALUES (:t,:k,:k,:k,:r,5,5)"
        ),
        {"t": entity_type, "k": key, "r": root or key},
    )
    return key


def seed_genre(c, name, used=True):
    gid = uuid.uuid4()
    c.execute(text("INSERT INTO genres(genre_mbid,name) VALUES (:g,:n)"), {"g": gid, "n": name})
    if used:
        c.execute(
            text(
                "INSERT INTO entity_genres(entity_type,entity_mbid,genre_mbid,votes) "
                "VALUES ('artist',:e,:g,3)"
            ),
            {"e": uuid.uuid4(), "g": gid},
        )
    return str(gid)


def ready(db, trgm_ready=True):
    with db.begin() as c:
        c.execute(
            text(
                "UPDATE entity_search_state SET index_ready=true, projection_ready=true, trgm_ready=:t"
            ),
            {"t": trgm_ready},
        )


def run(api, q, limit=20):
    return GlobalSearch(api).run(q, limit)


def test_one_ranked_list_across_all_types(migrated_db, api, trgm):
    with migrated_db.begin() as c:
        seed_identity(c, "Jazzmatazz", listens=5)
        seed_identity(c, "Miles", listens=5)
        seed_item(c, "song", "Jazz", artist="Miles", listens=10)
        seed_item(c, "album", "Jazz Classics", artist="Various", listens=50)
        seed_item(c, "song", "Late Night Jazz", artist="Miles", listens=99)
        seed_genre(c, "jazz")
        seed_genre(c, "free jazz")
        seed_genre(c, "jazz unused", used=False)
        seed_item(c, "song", "Unrelated", listens=500)
    ready(migrated_db)
    got = [(i.type, i.label) for i in run(api, "jazz")]
    assert got[:2] == [
        ("genre", "jazz"),
        ("track", "Jazz"),
    ]  # exact class first, genres lead their class
    assert ("genre", "jazz unused") not in got
    assert set(got) == {
        ("track", "Jazz"),
        ("genre", "jazz"),
        ("album", "Jazz Classics"),
        ("genre", "free jazz"),
        ("track", "Late Night Jazz"),
        ("artist", "Jazzmatazz"),
    }
    # prefix before word-prefix before substring; each type fills its own class
    labels = [label for _, label in got]
    assert labels.index("Jazz Classics") < labels.index("Late Night Jazz")
    assert labels.index("Jazzmatazz") < labels.index("free jazz")
    track = next(i for i in run(api, "jazz") if i.label == "Jazz")
    assert [(a.key, a.label) for a in track.artists] == [("name:miles", "Miles")]
    assert track.album is None


def test_typos_match_every_type(migrated_db, api, trgm):
    with migrated_db.begin() as c:
        seed_identity(c, "Radiohead", listens=5)
        seed_item(c, "song", "Paranoid Android", listens=5)
        seed_item(c, "album", "Kid A Mnesia", listens=5)
        seed_genre(c, "shoegaze")
    ready(migrated_db)
    assert [(i.type, i.label) for i in run(api, "radiohed")] == [("artist", "Radiohead")]
    assert [(i.type, i.label) for i in run(api, "paranoid androd")] == [
        ("track", "Paranoid Android")
    ]
    assert [(i.type, i.label) for i in run(api, "kid a mnesea")] == [("album", "Kid A Mnesia")]
    assert [(i.type, i.label) for i in run(api, "shoegase")] == [("genre", "shoegaze")]


def test_cutoff_is_the_exact_global_top(migrated_db, api, trgm):
    with migrated_db.begin() as c:
        for n in range(6):
            seed_item(c, "song", f"Rock {n}", artist="A", listens=100 + n)
            seed_item(c, "album", f"Rock Album {n}", artist="B", listens=10 + n)
            seed_genre(c, f"rock {n}")
    ready(migrated_db)
    full = run(api, "rock", 20)
    assert len(full) == 18
    for limit in (1, 5, 8, 13):
        assert run(api, "rock", limit) == full[:limit]
    assert run(api, "rock", 5) == run(api, "rock", 5)  # deterministic


def test_merged_alias_reports_canonical_label(migrated_db, api, trgm):
    with migrated_db.begin() as c:
        seed_identity(c, "Beyonce", listens=40, key="name:beyonce")
        seed_identity(c, "Beyoncé Knowles", listens=1, key="name:beyoncé knowles")
        c.execute(
            text(
                "INSERT INTO entity_effective_map(entity_type,member_key,canonical_key,canonical_label,depth,"
                "display_name_key,display_image_key) VALUES ('artist','name:beyoncé knowles','name:beyonce',"
                "'Beyonce',1,'name:beyonce','name:beyonce'),('artist','name:beyonce','name:beyonce',"
                "'Beyonce',0,'name:beyonce','name:beyonce')"
            )
        )
        seed_item(c, "song", "Halo", artist="Beyonce", listens=3)
        seed_item(
            c, "song", "Alias Song", artist="Beyonce", listens=1, root='name:["beyonce", "halo"]'
        )
    ready(migrated_db)
    hits = [i for i in run(api, "knowles") if i.type == "artist"]
    assert [(h.key, h.label, h.matched_alias) for h in hits] == [
        ("name:beyonce", "Beyonce", "Beyoncé Knowles")
    ]


def test_short_and_special_queries(migrated_db, api, trgm):
    with migrated_db.begin() as c:
        seed_identity(c, "Daft Punk", listens=5)
        seed_genre(c, "Hip-Hop")
        seed_genre(c, "House")
        seed_genre(c, "ahoy")
    ready(migrated_db)
    assert [i.label for i in run(api, "ho")] == [
        "House",
        "Hip-Hop",
    ]  # prefix, word prefix; no "ahoy"
    assert [i.label for i in run(api, "hop")] == ["Hip-Hop"]  # word prefix
    assert run(api, "d_ft") == []
    assert run(api, "%aft") == []
    assert run(api, "d\\") == []
    for bad in ("a", "   ", "x" * 101, "a\x00b"):
        with pytest.raises(InvalidQuery):
            run(api, bad)
    with pytest.raises(InvalidQuery):
        run(api, "daft", 0)


def test_unavailable_when_not_ready_or_prefix_only(migrated_db, api, trgm):
    with pytest.raises(SearchUnavailable):
        run(api, "anything")  # nothing built yet
    with migrated_db.begin() as c:
        seed_identity(c, "Daft Punk", listens=5)
    ready(migrated_db, trgm_ready=False)
    with pytest.raises(SearchUnavailable):
        run(api, "daft")  # prefix-only is not a fuzzy search
    with migrated_db.begin() as c:
        set_state(c, True, True)
        c.execute(
            text("UPDATE entity_search_state SET projection_ready=false WHERE entity_type='song'")
        )
    assert [i.label for i in run(api, "daft")] == ["Daft Punk"]  # stale projection still serves
    with migrated_db.begin() as c:
        c.execute(text("UPDATE entity_search_state SET index_ready=false WHERE entity_type='song'"))
    with pytest.raises(SearchUnavailable):
        run(api, "daft")  # an index that is not built is still unavailable


def test_http_route(migrated_db, api, trgm, monkeypatch):
    from fastapi.testclient import TestClient

    from music_dashboard.app import app
    from music_dashboard.config import settings
    from music_dashboard.presentation.api.routes import search as route

    monkeypatch.setattr(settings, "fixture_mode", False)
    monkeypatch.setattr(route, "search_engine", lambda: api)
    client = TestClient(app)
    r = client.get("/api/search", params={"q": "jazz"})
    assert r.status_code == 503 and r.json()["code"] == "search_unavailable"
    with migrated_db.begin() as c:
        seed_item(c, "song", "Jazz", artist="Miles", listens=10)
        seed_genre(c, "jazz")
    ready(migrated_db)
    r = client.get("/api/search", params={"q": "jazz", "limit": 5})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert [(i["type"], i["label"]) for i in r.json()["items"]] == [
        ("genre", "jazz"),
        ("track", "Jazz"),
    ]
    for params in ({"q": "a"}, {"q": "jazz", "limit": 21}, {}):
        r = client.get("/api/search", params=params)
        assert r.status_code == 400 and r.json()["code"] == "invalid_request"


def test_genres_ignore_punctuation_and_lead_their_class(migrated_db, api, trgm):
    with migrated_db.begin() as c:
        seed_identity(c, "KPOP", listens=900)
        seed_item(c, "song", "Kpop", artist="Someone", listens=500)
        seed_genre(c, "k-pop")
        seed_genre(c, "k-pop boy group")
    ready(migrated_db)
    got = [(i.type, i.label) for i in run(api, "kpop")]
    assert got[0] == (
        "genre",
        "k-pop",
    )  # exact once punctuation is ignored, ahead of exact artist/track
    assert {("artist", "KPOP"), ("track", "Kpop")} <= set(got[1:3])
    assert ("genre", "k-pop boy group") in got
    assert [i.label for i in run(api, "k pop")][:1] == ["k-pop"]
