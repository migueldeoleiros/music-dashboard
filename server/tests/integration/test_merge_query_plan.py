# ruff: noqa: E501
"""Query-plan + latency evidence for the candidate query on >= 50k seeded identities.

Run with `-s` to see the p95 report. Asserts: the candidate path never scans listens or
listen_artists (it only reads entity_identity_index/words + the effective map), and that
the top-20 p95 stays well inside the 2 s snapshot timeout in both modes.
"""

import json
import statistics
import time

import pytest
from sqlalchemy import create_engine, event, text

from music_dashboard.application.artist_merge import ArtistMerge
from tests.integration.merge_support import try_enable_trgm

pytestmark = pytest.mark.integration

N = 60_000
TERMS = ["da", "the", "ab", "mus", "daft", "love", "x1", "radiohead", "zq"]
ALIAS_ROOT = "name:alias heavy 00000"
HEAVY = 400  # members merged into one root


def seed(db):
    with db.begin() as c:
        c.execute(
            text(
                """
            INSERT INTO entity_identity_index (entity_type, key, kind, mbid, fold, label, labels,
                                               listens, first_at, last_at)
            SELECT 'artist', 'name:' || f, 'name', NULL, f, f, ARRAY[f], 1 + (i % 500),
                   now() - interval '3 years', now()
              FROM (SELECT i, (ARRAY['the','da','daft','love','music','abba','mus','radio','x1','band'])[1 + i % 10]
                            || ' ' || md5(i::text) AS f FROM generate_series(1, :n) i) s"""
            ),
            {"n": N},
        )
        c.execute(
            text(
                """INSERT INTO entity_identity_words
                   SELECT 'artist', w, key FROM entity_identity_index,
                          LATERAL unnest(string_to_array(fold, ' ')) AS w
                    ON CONFLICT DO NOTHING"""
            )
        )
        c.execute(
            text(
                """INSERT INTO entity_identity_index (entity_type, key, kind, fold, label, labels, listens,
                                                      first_at, last_at)
                   SELECT 'artist', 'name:alias heavy ' || lpad(i::text, 5, '0'), 'name',
                          'alias heavy ' || lpad(i::text, 5, '0'), 'Alias Heavy ' || lpad(i::text, 5, '0'),
                          ARRAY['Alias Heavy ' || lpad(i::text, 5, '0')], 10, now(), now()
                     FROM generate_series(0, :h) i"""
            ),
            {"h": HEAVY},
        )
        c.execute(
            text(
                """INSERT INTO entity_identity_words SELECT 'artist', w, key
                     FROM entity_identity_index, LATERAL unnest(string_to_array(fold, ' ')) w
                    WHERE key LIKE 'name:alias heavy %' ON CONFLICT DO NOTHING"""
            )
        )
        c.execute(
            text(
                """INSERT INTO entity_merge_ops (entity_type, source_key, target_key, request_digest,
                          created_via, display_name_key, display_image_key, version_at_create)
                   SELECT 'artist', 'name:alias heavy ' || lpad(i::text, 5, '0'), :root, '\\x00',
                          'host', :root, :root, 1
                     FROM generate_series(1, :h) i"""
            ),
            {"root": ALIAS_ROOT, "h": HEAVY},
        )
        c.execute(text("SELECT public.entity_effective_rebuild('artist')"))
        c.execute(text("UPDATE entity_search_state SET index_ready = true, trgm_ready = false"))
        c.execute(text("ANALYZE entity_identity_index"))
        c.execute(text("ANALYZE entity_identity_words"))


def nodes(plan):
    yield plan
    for p in plan.get("Plans", []):
        yield from nodes(p)


def scanned(plan):
    return [(n["Node Type"], n.get("Relation Name")) for n in nodes(plan) if n.get("Relation Name")]


def p95(xs):
    xs = sorted(xs)
    return xs[max(0, int(len(xs) * 0.95) - 1)]


def measure(api, merge, term, source, captured):
    captured.clear()
    t0 = time.perf_counter()
    merge.candidates(source, term, 20)
    return (time.perf_counter() - t0) * 1000


@pytest.mark.parametrize("mode", ["prefix", "fuzzy"])
def test_candidate_query_plan_and_p95(migrated_db, api_url, mode, capsys):
    seed(migrated_db)
    if mode == "fuzzy":
        if not try_enable_trgm(migrated_db):
            pytest.skip("pg_trgm unavailable")
        with migrated_db.begin() as c:
            c.execute(text("UPDATE entity_search_state SET trgm_ready = true"))
            c.execute(text("ANALYZE entity_identity_index"))
    api = create_engine(api_url)
    captured: list[tuple[str, dict]] = []

    @event.listens_for(api, "before_cursor_execute")
    def grab(conn, cursor, statement, parameters, context, executemany):
        if "WITH cand AS" in statement:
            captured.append(
                (statement, dict(parameters) if isinstance(parameters, dict) else parameters)
            )

    merge = ArtistMerge(api, lambda: b"k" * 32)
    source = "name:" + "abba " + "0" * 0  # any existing key is fine as the (excluded) source
    with migrated_db.connect() as c:
        source = c.execute(
            text("SELECT key FROM entity_identity_index WHERE fold LIKE 'abba %' LIMIT 1")
        ).scalar_one()
    report = {}
    plans = {}
    for term in TERMS + ["alias heavy"]:
        times = [measure(api, merge, term, source, captured) for _ in range(25)]
        report[term] = (statistics.median(times), p95(times), len(captured))
        stmt, params = captured[-1]
        with migrated_db.connect() as c:
            raw = c.exec_driver_sql("EXPLAIN (FORMAT JSON) " + stmt, params).scalar_one()
        plan = (raw if isinstance(raw, list) else json.loads(raw))[0]["Plan"]
        plans[term] = plan
        rels = {r for _, r in scanned(plan)}
        assert not rels & {"listens", "listen_artists"}, (term, rels)
        # no sequential scan of the (large) identity table for prefix classes of >=3-char terms
        seq = [
            r
            for t, r in scanned(plan)
            if t == "Seq Scan" and r in {"entity_identity_index", "entity_identity_words"}
        ]
        if len(term) >= 3 and mode == "prefix":
            assert not seq, (term, seq, json.dumps(plan)[:600])
    with capsys.disabled():
        print(f"\n[{mode}] {N} identities + {HEAVY} alias-heavy group; top-20, ms (median / p95):")
        for term, (med, hi, _) in report.items():
            seqs = [r for t, r in scanned(plans[term]) if t == "Seq Scan"]
            print(f"  {term!r:16} {med:7.1f} / {hi:7.1f}   seq={seqs}")
    assert max(v[1] for v in report.values()) < 1500
    api.dispose()
