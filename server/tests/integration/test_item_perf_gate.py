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
