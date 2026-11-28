# ruff: noqa: E501
"""IdentitySearch on a real PostgreSQL: classes, ties, unicode, exclusion, caps, both modes."""

import pytest
from sqlalchemy import create_engine, text

from music_dashboard.application.identity_search import (
    IdentitySearch,
    SearchUnavailable,
    escape_like,
    normalize_query,
)
from tests.integration.merge_support import (
    TRGM_INDEX,
    merge_ops,
    seed_identity,
    set_state,
    try_enable_trgm,
)

pytestmark = pytest.mark.integration


@pytest.fixture
def api(migrated_db, api_url):
    eng = create_engine(api_url)
    yield eng
    eng.dispose()


@pytest.fixture
def search(api):
    return IdentitySearch(api)


@pytest.fixture
def trgm(migrated_db):
    if not try_enable_trgm(migrated_db):
        pytest.skip("pg_trgm unavailable")
    return True


def names(result):
    return [h.key for h in result.items]


def classes(result):
    return {h.key: h.match for h in result.items}


def seed(db, rows, trgm_ready=False):
    with db.begin() as c:
        for r in rows:
            seed_identity(c, **r) if isinstance(r, dict) else seed_identity(c, r)
        set_state(c, True, trgm_ready)


def test_unavailable_until_index_ready(migrated_db, search):
    with migrated_db.begin() as c:
        set_state(c, False, False)
    with pytest.raises(SearchUnavailable):
        search.search("artist", "da")


def test_normalize_and_escape():
    assert normalize_query(" Ｄaft ") == "Daft"
    assert normalize_query("a") is None and normalize_query("x" * 101) is None
    assert normalize_query("ab\x00") is None and normalize_query("ab\n") is not None  # trimmed
    assert normalize_query("a\tb") is None
    assert escape_like("100%_a\\") == "100\\%\\_a\\\\"


def test_prefix_mode_classes_and_ranking(migrated_db, search):
    seed(
        migrated_db,
        [
            {"label": "Daft", "listens": 1},  # exact
            {"label": "Daft Punk", "listens": 500},  # prefix, big
            {"label": "Daftmore", "listens": 900},  # prefix, bigger
            {"label": "Punk Daft", "listens": 50},  # word prefix
            {"label": "The Daftones", "listens": 70},  # word prefix
            {"label": "Madaft", "listens": 5000},  # substring only: absent in prefix mode
        ],
    )
    r = search.search("artist", "Daft", 10)
    assert r.mode == "prefix"
    assert names(r) == [
        "name:daft",
        "name:daftmore",
        "name:daft punk",
        "name:the daftones",
        "name:punk daft",
    ]
    assert [h.match for h in r.items] == ["exact", "prefix", "prefix", "word_prefix", "word_prefix"]
    assert r.truncated is False


def test_ties_are_deterministic_by_listens_then_key(migrated_db, search):
    seed(
        migrated_db,
        [
            {"label": "Tie B", "listens": 10},
            {"label": "Tie A", "listens": 10},
            {"label": "Tie C", "listens": 11},
        ],
    )
    assert names(search.search("artist", "tie")) == ["name:tie c", "name:tie a", "name:tie b"]


def test_unicode_casefold_and_nfkc(migrated_db, search):
    seed(
        migrated_db,
        [{"label": "Straße"}, {"label": "ÉTÉ Collective"}, {"label": "Ｆｕｌｌ Ｗｉｄｔｈ"}],
    )
    assert names(search.search("artist", "STRASSE")) == ["name:strasse"]
    assert names(search.search("artist", "été")) == ["name:été collective"]
    assert names(search.search("artist", "full w")) == ["name:full width"]


def test_two_char_queries_never_use_substring_or_fuzzy(migrated_db, search, trgm):
    seed(migrated_db, [{"label": "Abba"}, {"label": "Dab Hands"}, {"label": "Madab"}], True)
    r = search.search("artist", "ab")
    assert r.mode == "fuzzy"
    assert classes(r) == {"name:abba": "prefix"}  # 'Madab' / 'Dab Hands' substring excluded


def test_inactive_listens_zero_rows_skipped(migrated_db, search):
    seed(migrated_db, [{"label": "Ghost", "listens": 0}, {"label": "Ghostly", "listens": 1}])
    assert names(search.search("artist", "ghost")) == ["name:ghostly"]


def test_exclusion_of_source_group_before_cap_and_collapse(migrated_db, search):
    seed(
        migrated_db,
        [
            {"label": "Neo A", "listens": 100},
            {"label": "Neo B", "listens": 90},
            {"label": "Neo C", "listens": 80},
            {"label": "Neo Other", "listens": 1},
        ],
    )
    with migrated_db.begin() as c:
        merge_ops(c, "name:neo b", "name:neo a")  # group {a (root), b}
    # searching from a member of the group excludes the whole group (root and member)
    r = search.search("artist", "neo", 10, exclude_group="name:neo b")
    assert names(r) == ["name:neo c", "name:neo other"]
    # no exclusion: members collapse into their root, alias recorded
    r = search.search("artist", "neo b", 10)
    assert names(r) == ["name:neo a"]
    assert r.items[0].matched_alias == "Neo B" and r.items[0].match == "exact"
    r = search.search("artist", "neo", 10)
    assert names(r) == ["name:neo a", "name:neo c", "name:neo other"]
    assert r.items[0].matched_alias is None  # root itself is the best-ranked member


def test_alias_cap_per_root_and_truncation(migrated_db, search):
    # one root with 6 aliases would otherwise eat the cap; only 3 alias rows per root enter it
    rows = [{"label": f"Zed {i:02d}", "listens": 1000 - i} for i in range(6)]
    rows += [{"label": f"Zed other {i:03d}", "listens": 1} for i in range(230)]
    seed(migrated_db, rows)
    with migrated_db.begin() as c:
        for i in range(1, 6):
            merge_ops(c, f"name:zed 0{i}", "name:zed 00")
    r = search.search("artist", "zed", 20)
    assert names(r)[0] == "name:zed 00"
    assert r.truncated is True  # > 200 rows / more roots than limit
    assert len(r.items) == 20
    assert len({h.key for h in r.items}) == 20
    # the cap is hit although every root is distinct after collapse
    big = search.search("artist", "zed other", 20)
    assert big.truncated is True
    small = search.search("artist", "zed 0", 20)
    assert names(small) == ["name:zed 00"] and small.truncated is False


def test_limit_validation(search):
    with pytest.raises(ValueError):
        search.search("artist", "ab", 21)
    with pytest.raises(ValueError):
        search.search("artist", "a", 5)


def test_fuzzy_mode_substring_and_similarity(migrated_db, search, trgm):
    seed(
        migrated_db,
        [
            {"label": "Daft Punk", "listens": 10},
            {"label": "Daft Punx", "listens": 3},
            {"label": "Madaft", "listens": 20},
            {"label": "Unrelated Band", "listens": 99},
        ],
        trgm_ready=True,
    )
    r = search.search("artist", "daft punk", 10)
    assert r.mode == "fuzzy"
    assert names(r) == ["name:daft punk", "name:daft punx"]
    assert classes(r) == {"name:daft punk": "exact", "name:daft punx": "fuzzy"}
    r = search.search("artist", "daft", 10)
    assert classes(r) == {
        "name:daft punk": "prefix",
        "name:daft punx": "prefix",
        "name:madaft": "substring",
    }
    assert names(r) == ["name:daft punk", "name:daft punx", "name:madaft"]
    # similarity cutoff: a clearly dissimilar query finds nothing fuzzy
    assert names(search.search("artist", "zzzqqq", 10)) == []
    # '%' and '_' are literals, never wildcards
    assert names(search.search("artist", "d_ft", 10)) == []
    assert names(search.search("artist", "%aft", 10)) == []


def test_fuzzy_similarity_orders_within_class(migrated_db, search, trgm):
    seed(
        migrated_db,
        [
            {"label": "Radiohead", "listens": 1},
            {"label": "Radiohed", "listens": 500},
            {"label": "Radioheadz Tribute Band", "listens": 900},
        ],
        trgm_ready=True,
    )
    r = search.search("artist", "radioheas", 10)
    fuzzy = [h for h in r.items if h.match == "fuzzy"]
    sims = [h.similarity for h in fuzzy]
    assert sims == sorted(sims, reverse=True) and len(fuzzy) >= 2


def test_state_trgm_ready_without_extension_degrades_to_prefix(migrated_db, search, trgm):
    seed(migrated_db, [{"label": "Daft Punk"}, {"label": "Madaft"}], trgm_ready=True)
    assert search.search("artist", "daft").mode == "fuzzy"
    auto = migrated_db.execution_options(isolation_level="AUTOCOMMIT")
    with auto.connect() as c:
        c.execute(text("DROP EXTENSION pg_trgm CASCADE"))  # also drops the GIN index
    r = search.search("artist", "daft")
    assert r.mode == "prefix" and names(r) == ["name:daft punk"]


def test_invalid_trigram_index_degrades_to_prefix(migrated_db, search, trgm):
    seed(migrated_db, [{"label": "Daft Punk"}], trgm_ready=True)
    with migrated_db.begin() as c:
        c.execute(
            text("UPDATE pg_index SET indisvalid = false WHERE indexrelid = CAST(:n AS regclass)"),
            {"n": f"public.{TRGM_INDEX}"},
        )
    assert search.search("artist", "daft").mode == "prefix"
