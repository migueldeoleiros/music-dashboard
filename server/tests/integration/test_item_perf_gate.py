# ruff: noqa: E501
"""Perf gate (opt-in: MD_PERF=1): candidates p95 < 150 ms at 200k song atoms (synthetic rows)."""

import os
import statistics
import time

import pytest
from sqlalchemy import create_engine, text

from music_dashboard.application.identity_search import IdentitySearch

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.environ.get("MD_PERF"), reason="opt-in perf gate"),
]

N = 200_000


def test_candidates_p95_at_200k_atoms(migrated_db, admin_url, api_url):
    eng = create_engine(admin_url)
    with eng.begin() as c:
        c.execute(
            text(
                """INSERT INTO entity_identity_index(entity_type,key,kind,fold,label,listens,artist_fold,
                       artist_label,artist_keys,first_at,last_at)
                   SELECT 'song','name:["artist '||(g%5000)||'", "title '||g||' word'||(g%700)||'"]','name',
                          'title '||g||' word'||(g%700),'Title '||g,1+g%9,'artist '||(g%5000),
                          'Artist '||(g%5000),ARRAY['name:artist '||(g%5000)],now(),now()
                     FROM generate_series(1,:n) g"""
            ),
            {"n": N},
        )
        c.execute(
            text(
                """INSERT INTO entity_identity_words(entity_type,key,word,field)
                   SELECT 'song',key,w,0 FROM entity_identity_index,
                          LATERAL unnest(string_to_array(fold,' ')) w WHERE entity_type='song'"""
            )
        )
        c.execute(
            text(
                """INSERT INTO entity_row_projection(entity_type,atom,legacy_key,auto_key,row_key,
                       dominant_occurrences,occurrences)
                   SELECT 'song',key,key,key,key,listens,listens FROM entity_identity_index
                    WHERE entity_type='song'"""
            )
        )
        c.execute(text("UPDATE entity_search_state SET index_ready=true, projection_ready=true"))
        c.execute(text("ANALYZE"))
    api = create_engine(api_url)
    search = IdentitySearch(api)
    src = 'name:["artist 7", "title 7 word7"]'
    times: list[float] = []
    per: dict[tuple[str, str], list[float]] = {}
    for i in range(60):
        q = ["title 1234", "word42", "title 9", "artist 77 title"][i % 4]
        for scope in ("artist", "all"):
            t0 = time.perf_counter()
            search.search_items("song", q, 10, source_key=src, scope=scope)
            ms = (time.perf_counter() - t0) * 1000
            times.append(ms)
            per.setdefault((q, scope), []).append(ms)
    for k, v in sorted(per.items()):
        print(f"PERF  {k} max={max(v):.1f}ms median={statistics.median(v):.1f}ms")
    times.sort()
    p95 = times[int(len(times) * 0.95) - 1]
    print(
        f"PERF candidates n={len(times)} p50={statistics.median(times):.1f}ms p95={p95:.1f}ms max={times[-1]:.1f}ms"
    )
    assert p95 < 150

    # Extreme prefix: EVERY atom matches (200k matches before the 200-row cap). The contract bound is
    # time (statement_timeout 2 s in the candidate snapshot), not rows visited: 16.4 as amended.
    ext = []
    for _ in range(10):
        t0 = time.perf_counter()
        res = search.search_items("song", "title", 10, source_key=src, scope="all")
        ext.append((time.perf_counter() - t0) * 1000)
    print(
        f"PERF extreme prefix (200k matches) median={statistics.median(ext):.0f}ms max={max(ext):.0f}ms"
    )
    assert res.truncated and max(ext) < 2000

    # D4: rows VISITED, not only emitted. EXPLAIN (ANALYZE, BUFFERS) of (1) a sparse scope behind a
    # broad prefix (scope=artist: ~40 of 200k atoms qualify) and (2) an alias-heavy source (200 atoms
    # of the source group match the query and are excluded before the window).
    from sqlalchemy import String, bindparam

    from music_dashboard.application.identity_search import _item_sql, escape_like

    with eng.begin() as c:
        c.execute(
            text(
                "UPDATE entity_row_projection SET row_key = :s WHERE entity_type='song' AND atom IN "
                "(SELECT key FROM entity_identity_index WHERE entity_type='song' "
                " AND key LIKE 'name:[\"artist 3\"%' LIMIT 200)"
            ),
            {"s": src},
        )
        c.execute(text("ANALYZE entity_row_projection"))
    cases = {
        "sparse scope": dict(scoped=True, excluding=True, ak=["name:artist 7"]),
        "alias-heavy exclusion": dict(scoped=False, excluding=True),
        "sparse scope, no exclusion": dict(scoped=True, excluding=False, ak=["name:artist 7"]),
    }
    for name, kw in cases.items():
        ak = kw.pop("ak", None)
        sql = _item_sql(
            fuzzy=False, long_query=True, excluding=kw["excluding"], scoped=kw["scoped"]
        )
        stmt = text("EXPLAIN (ANALYZE, BUFFERS, COSTS OFF) " + sql).bindparams(
            *(
                bindparam(n, type_=String(), literal_execute=True)
                for n in ("q", "qp")
                if f":{n}" in sql
            )
        )
        params: dict = {"t": "song", "q": "title", "qp": escape_like("title") + "%"}
        if kw["excluding"]:
            params["excl"] = src
        if ak:
            params["ak"] = ak
        with eng.connect() as c:
            plan = "\n".join(r[0] for r in c.execute(stmt, params))
        ms = float(__import__("re").findall(r"Execution Time: ([0-9.]+)", plan)[0])
        hit = sum(
            int(x)
            for x in __import__("re").findall(
                r"shared hit=(\d+)", plan.splitlines()[-3] if False else plan
            )
        )
        scanned = [int(x) for x in __import__("re").findall(r"Rows Removed by Filter: (\d+)", plan)]
        print(f"PERF D4 {name}: exec={ms:.1f}ms removed_by_filter={scanned} shared_hit_sum={hit}")
        print(plan)
        assert ms < 150, plan

    # Fuzzy mode: index-driven plan (no seq scan of the identity index) on varied folds.
    with eng.begin() as c:
        c.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
        c.execute(
            text(
                "UPDATE entity_identity_index SET fold = substr(md5(key),1,7)||' '||"
                "substr(md5(key||'x'),1,6)||' '||substr(md5(key||'y'),1,5) WHERE entity_type='song'"
            )
        )
        c.execute(
            text(
                "CREATE INDEX ix_entity_identity_index_fold_trgm "
                "ON entity_identity_index USING gin (fold gin_trgm_ops)"
            )
        )
        c.execute(text("ANALYZE entity_identity_index"))
        c.execute(text("SELECT set_config('pg_trgm.similarity_threshold', '0.3', true)"))
        from sqlalchemy import String, bindparam

        from music_dashboard.application.identity_search import _item_sql, escape_like

        for q in ("a1b2c3 4f5e6d", "3f2 a"):
            sql = _item_sql(fuzzy=True, long_query=len(q) >= 4, excluding=False, scoped=False)
            stmt = text("EXPLAIN (ANALYZE, COSTS OFF) " + sql).bindparams(
                *(
                    bindparam(n, type_=String(), literal_execute=True)
                    for n in ("q", "qp", "qs")
                    if f":{n}" in sql
                )
            )
            params = {"t": "song", "q": q, "qp": escape_like(q) + "%"}
            if ":qs" in sql:
                params["qs"] = "%" + escape_like(q) + "%"
            plan = "\n".join(r[0] for r in c.execute(stmt, params))
            m = [float(x) for x in __import__("re").findall(r"Execution Time: ([0-9.]+)", plan)]
            print(f"PERF fuzzy {q!r} exec={m[0]:.1f}ms")
            assert "Seq Scan on entity_identity_index" not in plan, plan
            assert m[0] < 150
