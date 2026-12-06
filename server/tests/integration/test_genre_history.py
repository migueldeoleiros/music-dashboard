"""Genre pages: membership parity with /api/rankings/genres, artist tiers, tracks, heatmap."""

import uuid
from datetime import date

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text

from music_dashboard.application import artist_history as ah
from music_dashboard.application.genre_history import GenreHistory
from music_dashboard.domain.statistics.models import StatisticsFilter
from music_dashboard.infrastructure.persistence.statistics_queries import SQLStatisticsQueries

pytestmark = pytest.mark.integration

N = {
    k: str(uuid.uuid4())
    for k in (
        "rock jazz metal blues empty rec1 rec2 rec3 rec4 rg1 rg2 a1 a2 a3 a4 a5 a6 a7 a8 a9".split()
    )
}


def _seed(c):
    for k, label in (
        ("rock", "Rock"),
        ("jazz", "Jazz"),
        ("metal", "Metal"),
        ("blues", "Blues"),
        ("empty", "Empty"),
    ):
        c.execute(text("INSERT INTO genres VALUES (CAST(:i AS uuid),:n)"), {"i": N[k], "n": label})

    def tag(kind, entity, genre, votes):
        c.execute(
            text(
                "INSERT INTO entity_genres(entity_type,entity_mbid,genre_mbid,votes) "
                "VALUES (:k,CAST(:e AS uuid),CAST(:g AS uuid),:v)"
            ),
            {"k": kind, "e": N[entity], "g": N[genre], "v": votes},
        )

    tag("recording", "rec1", "rock", 50)  # winning level has TWO genres (zero-vote Jazz counts)
    tag("recording", "rec1", "jazz", 0)
    tag("release_group", "rg1", "metal", 9)  # shadowed wherever a recording tag exists
    tag("release_group", "rg1", "rock", -1)  # nonpositive votes still count at their level
    tag("recording", "rec3", "jazz", 4)  # shadows artist-level Rock tags (a1, a5)
    tag("artist", "a1", "rock", 3)
    tag("artist", "a2", "rock", 1)
    tag("artist", "a2", "jazz", 1)
    tag("artist", "a5", "rock", 5)  # direct-tag-only: only play is shadowed by rec3 (Jazz)
    tag("artist", "a8", "rock", 5)
    tag("artist", "a9", "rock", 1)
    tag("artist", "a7", "rock", 2)  # never listened: no label, never listed
    tag("artist", "a4", "blues", 2)  # blues has direct-tag-only artist and no plays at all
    names = {"a1": "Ann", "a2": "Bob", "a3": "Cy", "a4": "Di", "a5": "Ed", "a8": "Flo", "a9": "Gus"}

    def listen(n, track, artists, rec=None, rg=None, at="2026-01-05T12:00:00Z"):
        lid = c.execute(
            text(
                "INSERT INTO listens(user_name,listened_at,recording_msid,track_name,artist_name,"
                "release_name,recording_mbid,release_group_mbid) VALUES ('g',"
                "CAST(:at AS timestamptz)+make_interval(mins=>:n),gen_random_uuid(),:t,:an,'Al',"
                "CAST(:r AS uuid),CAST(:g AS uuid)) RETURNING id"
            ),
            {
                "at": at,
                "n": n,
                "t": track,
                "an": " & ".join(names[a] for a in artists),
                "r": N.get(rec),
                "g": N.get(rg),
            },
        ).scalar_one()
        for i, a in enumerate(artists):
            c.execute(
                text("INSERT INTO listen_artists VALUES (:l,:p,:n,CAST(:m AS uuid))"),
                {"l": lid, "p": i, "n": names[a], "m": N[a]},
            )

    listen(1, "Duet", ["a1", "a2", "a1"], rec="rec1", rg="rg1")  # Rock+Jazz, dup credit
    listen(2, "Duet", ["a1", "a2"], rec="rec1", rg="rg1", at="2026-01-06T12:00:00Z")  # repeat
    listen(3, "Fall", ["a1"], rg="rg1", at="2027-02-01T12:00:00Z")  # rg level: Metal + Rock(-1)
    listen(4, "Art", ["a1", "a2"], rec="rec2")  # untagged recording -> artist level
    listen(5, "Shadow", ["a5", "a1"], rec="rec3")  # Jazz only; a5/a1 Rock tags shadowed
    listen(6, "Cy solo", ["a3"], rec="rec4")  # no tags anywhere
    listen(7, "Eight", ["a8"], rec="rec4")  # untagged rec, artist tag -> Rock counted
    listen(8, "Gus", ["a9"], rec="rec3")  # Jazz recording shadows Gus's Rock tag
    listen(9, "Di", ["a4"], rec="rec3")  # Di: Blues tag only, play counts for Jazz
    c.execute(
        text("INSERT INTO recording_durations VALUES (CAST(:r AS uuid),180000)"), {"r": N["rec1"]}
    )
    c.execute(text("UPDATE data_generation SET enrichment_generation=enrichment_generation+1"))


@pytest.fixture
def world(migrated_db, api_url, monkeypatch):
    with migrated_db.begin() as c:
        _seed(c)
    engine = create_engine(api_url)
    monkeypatch.setattr(ah.settings, "fixture_mode", False)
    yield GenreHistory(engine), SQLStatisticsQueries(engine), migrated_db
    engine.dispose()


def dash(q, minutes):
    f = StatisticsFilter(
        date(1, 1, 1), date(2030, 12, 31), "UTC", 100, metric="minutes" if minutes else "listens"
    )
    return {r["key"]: r["listens"] for r in q.query("rankings/genres", f)["items"]}


def all_pages(fn, key, limit=1, **kw):
    out, cursor = [], None
    while True:
        page = fn(key, limit=limit, cursor=cursor, **kw)
        out += page.items
        cursor = page.next_cursor
        if not cursor:
            return out


@pytest.mark.parametrize("minutes", [False, True])
def test_membership_parity_with_dashboard_genre_ranking(world, minutes):
    g, q, _ = world
    ranking = dash(q, minutes)
    assert ranking[N["rock"]] > 0 and ranking[N["jazz"]] > 0 and ranking[N["metal"]] > 0
    for name in ("rock", "jazz", "metal", "blues", "empty"):
        key = N[name]
        total = g.summary(key, minutes=minutes).total_listens
        assert total == ranking.get(key, 0), name
        cells = g.heatmap(key, year=2026, minutes=minutes).cells
        cells27 = g.heatmap(key, year=2027, minutes=minutes).cells
        assert sum(c.listens for c in cells) + sum(c.listens for c in cells27) == total


def test_listens_values_shadowing_and_repeats(world):
    g, q, _ = world
    # Rock: L1, L2 (recording), L3 (rg -1 vote), L4 (artist), L7 (artist). L5 is shadowed.
    assert g.summary(N["rock"]).total_listens == 5
    assert g.summary(N["jazz"]).total_listens == 6  # L1, L2 (zero vote), L4 (Bob), L5, L8, L9
    assert g.summary(N["metal"]).total_listens == 1  # L3 only; shadowed on L1/L2
    tracks = {t.label: t.listens for t in all_pages(g.tracks, N["rock"], limit=10)}
    assert tracks == {"Duet": 2, "Fall": 1, "Art": 1, "Eight": 1}
    h26, h27 = g.heatmap(N["rock"], year=2026), g.heatmap(N["rock"], year=2027)
    assert h26.years == [2026, 2027]
    assert {str(c.day): c.listens for c in h26.cells} == {"2026-01-05": 3, "2026-01-06": 1}
    assert [c.listens for c in h27.cells] == [1]


def test_artists_credit_once_per_play_and_tiers(world):
    g, _, _ = world
    got = all_pages(g.artists, N["rock"], limit=100)
    by = {a.label: (a.listens, a.tagged_only) for a in got}
    # Ann: L1,L2 (dup credit once), L3, L4 -> 4 (L5 is Jazz). Bob: L1, L2, L4. Flo: L7.
    assert by["Ann"] == (4, False) and by["Bob"] == (3, False) and by["Flo"] == (1, False)
    # Ed has a Rock tag but his only play counts for Jazz. Gus never played; Di is Blues.
    assert by["Ed"] == (0, True) and "Cy" not in by and "Di" not in by
    assert [a.tagged_only for a in got] == sorted(a.tagged_only for a in got)
    # artist rows need not sum to the total: Ann+Bob+Flo = 8 > 5
    assert sum(a.listens for a in got) > g.summary(N["rock"]).total_listens


def test_tier_boundary_pagination_is_stable(world):
    g, _, _ = world
    full = all_pages(g.artists, N["rock"], limit=100)
    assert [a.key for a in full] == [a.key for a in all_pages(g.artists, N["rock"], limit=1)]
    assert [a.key for a in full] == [a.key for a in all_pages(g.artists, N["rock"], limit=2)]
    assert [a.key for a in full] == [a.key for a in all_pages(g.artists, N["rock"], limit=3)]
    assert len(full) == len({a.key for a in full})
    flags = [a.tagged_only for a in full]
    assert flags == [False] * flags.count(False) + [True] * flags.count(True)
    # votes desc, then label: Ed(5), Flo is counted; tagged-only: Ed(5) then Gus(1)
    assert [a.label for a in full if a.tagged_only] == ["Ed", "Gus"]
    # a cursor from another query or genre is stale
    page = g.artists(N["rock"], limit=1)
    with pytest.raises(HTTPException) as e:
        g.artists(N["jazz"], limit=1, cursor=page.next_cursor)
    assert e.value.status_code == 409
    with pytest.raises(HTTPException):
        g.artists(N["rock"], limit=1, cursor=page.next_cursor, minutes=True)


def test_zero_duration_minutes_keep_matching_artists_first(world):
    g, q, db = world
    with db.begin() as c:
        c.execute(text("DELETE FROM recording_durations"))
    assert g.summary(N["rock"], minutes=True).total_listens == 0
    assert dash(q, True)[N["rock"]] == 0
    got = all_pages(g.artists, N["rock"], limit=2, minutes=True)
    assert [a.tagged_only for a in got] == [False] * 3 + [True] * 2
    assert all(a.listens == 0 for a in got)
    assert [t.listens for t in all_pages(g.tracks, N["rock"], limit=2, minutes=True)] == [0] * 4


def test_unknown_vs_empty_vs_direct_only_genre(world):
    g, _, _ = world
    with pytest.raises(HTTPException) as e:
        g.summary(str(uuid.uuid4()))
    assert e.value.status_code == 404
    for call in (g.artists, g.tracks, g.heatmap):
        with pytest.raises(HTTPException) as e:
            call(str(uuid.uuid4()))
        assert e.value.status_code == 404
    for bad in ("nope", "name:x", ""):
        with pytest.raises(HTTPException) as e:
            g.summary(bad)
        assert e.value.status_code == 400
    assert g.summary(N["empty"]).total_listens == 0
    assert g.artists(N["empty"]).items == [] and g.tracks(N["empty"]).items == []
    assert g.heatmap(N["empty"]).cells == []
    blues = g.artists(N["blues"]).items
    assert [(a.label, a.listens, a.tagged_only) for a in blues] == [("Di", 0, True)]
    with pytest.raises(HTTPException) as e:
        g.tracks(N["rock"], limit=0)
    assert e.value.status_code == 400


def test_fixture_mode_unavailable(monkeypatch):
    monkeypatch.setattr(ah.settings, "fixture_mode", True)
    with pytest.raises(HTTPException) as e:
        GenreHistory().summary(N["rock"])
    assert e.value.status_code == 503 and e.value.detail == "Genre data unavailable"


def test_merged_credits_collapse_to_canonical_key_and_keep_parity(world):
    g, q, db = world
    with db.begin() as c:  # Bob merged into Ann (canonical key = Ann's mbid)
        for member in (N["a1"], N["a2"]):
            c.execute(
                text(
                    "INSERT INTO entity_effective_map VALUES "
                    "('artist',CAST(:m AS text),CAST(:r AS text),'Ann',"
                    "CAST(:r AS uuid),:d,CAST(:r AS text),CAST(:r AS text))"
                ),
                {"m": member, "r": N["a1"], "d": 0 if member == N["a1"] else 1},
            )
        c.execute(text("UPDATE data_generation SET identity_generation=identity_generation+1"))
    ranking = dash(q, False)
    assert g.summary(N["rock"]).total_listens == ranking[N["rock"]] == 5
    rows = {a.key: a for a in all_pages(g.artists, N["rock"], limit=2)}
    assert N["a2"] not in rows and rows[N["a1"]].listens == 4  # one credit per canonical key
    assert rows[N["a1"]].label == "Ann"
    # Jazz: only Bob (a non-meta member) is tagged Rock/Jazz at artist level; the group's
    # direct tags come from its metadata MBID (Ann), so Jazz has no direct-only artist.
    assert all(not a.tagged_only for a in all_pages(g.artists, N["jazz"], limit=5))


def test_artist_summary_genre_refs_follow_genres_order(world):
    artist = ah.ArtistHistory(world[0]._base.engine).summary(N["a2"])
    assert artist.genres == [r.label for r in artist.genre_refs] == ["Jazz", "Rock"]
    assert {r.label: r.key for r in artist.genre_refs} == {"Jazz": N["jazz"], "Rock": N["rock"]}


def test_name_only_member_of_tagged_group_counts_through_group_metadata(world):
    g, q, db = world
    before = g.summary(N["rock"]).total_listens
    with db.begin() as c:
        lid = c.execute(
            text(
                "INSERT INTO listens(user_name,listened_at,recording_msid,track_name,artist_name)"
                " VALUES ('g','2026-03-01T00:00:00Z',gen_random_uuid(),'Hal song','Hal')"
                " RETURNING id"
            )
        ).scalar_one()
        c.execute(
            text("INSERT INTO listen_artists VALUES (:l,0,'Hal',NULL)"), {"l": lid}
        )  # credit-less of mbid: only a name key
        for member, depth in ((N["a1"], 0), ("name:hal", 1)):
            c.execute(
                text(
                    "INSERT INTO entity_effective_map VALUES ('artist',CAST(:m AS text),"
                    "CAST(:r AS text),'Ann',CAST(:r AS uuid),:d,CAST(:r AS text),CAST(:r AS text))"
                ),
                {"m": member, "r": N["a1"], "d": depth},
            )
        c.execute(text("UPDATE data_generation SET identity_generation=identity_generation+1"))
    after = g.summary(N["rock"]).total_listens
    assert after == before + 1 == dash(q, False)[N["rock"]]  # Hal's play takes Ann's tags
    assert N["a1"] in {a.key for a in all_pages(g.artists, N["rock"], limit=50)}


def test_recent_counted_plays_newest_first_paged_and_private(world, monkeypatch):
    g, _, _ = world
    monkeypatch.setattr(ah.settings, "public_event_feeds_enabled", True, raising=False)
    page = g.recent(N["rock"], limit=10)
    # Rock plays only (the Jazz-shadowed L5/L8/L9 are absent), one row per play, newest first.
    assert [i.title for i in page.items] == ["Fall", "Duet", "Eight", "Art", "Duet"]
    assert len(page.items) == g.summary(N["rock"]).total_listens and page.next_cursor is None
    body = page.model_dump_json()
    assert "2026" not in body and "listened" not in body and 'id"' not in body
    paged, cursor = [], None
    while True:
        part = g.recent(N["rock"], limit=2, cursor=cursor)
        paged += part.items
        cursor = part.next_cursor
        if not cursor:
            break
    assert paged == page.items
    assert [i.title for i in g.recent(N["jazz"], limit=10).items].count("Shadow") == 1
    first = g.recent(N["rock"], limit=1)
    with pytest.raises(HTTPException) as e:
        g.recent(N["jazz"], limit=1, cursor=first.next_cursor)
    assert e.value.status_code == 409
    assert g.recent(N["empty"]).items == []


def test_recent_gate_and_errors(world, monkeypatch):
    g, _, _ = world
    monkeypatch.setattr(ah.settings, "public_event_feeds_enabled", False, raising=False)
    with pytest.raises(HTTPException) as e:
        g.recent(N["rock"])
    assert e.value.status_code == 503
    monkeypatch.setattr(ah.settings, "public_event_feeds_enabled", True, raising=False)
    for key, code in (("nope", 400), (str(uuid.uuid4()), 404)):
        with pytest.raises(HTTPException) as e:
            g.recent(key)
        assert e.value.status_code == code
