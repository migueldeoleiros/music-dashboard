# ruff: noqa: E501
"""Candidate search bounds (16.4 as amended): per-branch window applied AFTER liveness, scope and the
source-group exclusion; a filled window means truncated, never a wrong or source-polluted page."""

import pytest
from sqlalchemy import create_engine, text

from music_dashboard.application import identity_search
from music_dashboard.application.identity_search import IdentitySearch

pytestmark = pytest.mark.integration

SRC = 'name:["a", "title s0"]'


def key(i):
    return f'name:["a", "title {i}"]'


@pytest.fixture
def search(migrated_db, admin_url, api_url):
    eng = create_engine(admin_url)
    with eng.begin() as c:
        for i in [f"s{n}" for n in range(8)] + [f"o{n:02d}" for n in range(12)]:
            k = key(i)
            root = SRC if i.startswith("s") else k
            c.execute(
                text(
                    "INSERT INTO entity_identity_index(entity_type,key,kind,fold,label,listens,artist_fold,"
                    "artist_label,artist_keys,first_at,last_at) VALUES ('song',:k,'name',:f,:l,5,'a','A',"
                    "ARRAY['name:a'],now(),now())"
                ),
                {"k": k, "f": f"title {i}", "l": f"Title {i}"},
            )
            c.execute(
                text(
                    "INSERT INTO entity_identity_words(entity_type,key,word,field) "
                    "SELECT 'song',:k,w,0 FROM unnest(string_to_array(:f,' ')) w"
                ),
                {"k": k, "f": f"title {i}"},
            )
            c.execute(
                text(
                    "INSERT INTO entity_row_projection(entity_type,atom,legacy_key,auto_key,row_key,"
                    "dominant_occurrences,occurrences) VALUES ('song',:k,:k,:k,:r,5,5)"
                ),
                {"k": k, "r": root},
            )
        c.execute(text("UPDATE entity_search_state SET index_ready=true, projection_ready=true"))
    eng.dispose()
    api = create_engine(api_url)
    yield IdentitySearch(api)
    api.dispose()


def test_window_filled_means_truncated_and_source_group_never_consumes_it(search, monkeypatch):
    monkeypatch.setattr(identity_search, "BRANCH_WINDOW", 5)
    res = search.search_items("song", "title", 20, source_key=SRC, scope="all")
    assert res.truncated is True  # 12 candidates > window 5
    got = [h.key for h in res.items]
    assert got and all(
        not k.startswith('name:["a", "title s') for k in got
    )  # 8 source atoms excluded first
    assert len(got) >= 5  # filled from the window, never from source rows


def test_window_not_filled_is_exact_and_not_truncated(search):
    res = search.search_items("song", "title", 20, source_key=SRC, scope="all")
    assert res.truncated is False
    assert sorted(h.key for h in res.items) == sorted(key(f"o{n:02d}") for n in range(12))
