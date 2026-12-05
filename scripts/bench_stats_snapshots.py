#!/usr/bin/env python3
"""T-005: cold concurrent dashboard load, legacy reader vs snapshot reader (disposable DB ONLY).

Never point this at the live database: it refuses hosts/ports that are not 127.0.0.1/localhost
and writes snapshot tables via --writer-url.

  pg_dump md-live-db-1 | psql <disposable>; alembic upgrade head on it, then:
  server/.venv/bin/python scripts/bench_stats_snapshots.py \
      --api-url postgresql+psycopg://music_api:...@127.0.0.1:55441/postgres \
      --writer-url postgresql+psycopg://music_writer:...@127.0.0.1:55441/postgres \
      --reader module:Class [--during-rebuild] [--tz UTC]

One "dashboard load" = the 11 chart requests the client issues (summary, heatmap, countries,
pies x2, evolution x2, rankings x4), fired concurrently on fresh reader instances (empty API
response cache). Reports wall time, slowest endpoint, failures/timeouts, rows read (pg_stat
tuples returned delta) and, for snapshots, build time and table sizes.
"""

# ruff: noqa: E501, E731
import argparse
import importlib
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from music_dashboard.domain.statistics.models import StatisticsFilter

CHARTS = [
    ("summary", 10), ("heatmap", 10), ("countries", 10), ("pies/artists", 10), ("pies/genres", 10),
    ("evolution/artists", 10), ("evolution/genres", 10), ("rankings/artists", 10),
    ("rankings/albums", 10), ("rankings/tracks", 10), ("rankings/genres", 10),
]  # fmt: skip
THRESHOLDS = "11/11 ok, slowest endpoint < 5s, snapshot >= 5x faster all-time, rebuild < 60s, retained < 3x one generation"


def load(name):
    mod, cls = name.split(":")
    return getattr(importlib.import_module(mod), cls)


def read_counters(engine):
    with engine.connect() as c:
        r = c.execute(
            text(
                "SELECT tup_returned, blks_read, blks_hit, temp_bytes FROM pg_stat_database WHERE datname=current_database()"
            )
        ).one()
    return dict(
        zip(("tup_returned", "blks_read", "blks_hit", "temp_bytes"), map(int, r), strict=True)
    )


def dashboard(factory, engine_factory, flt_for):
    """Fire the 11 requests concurrently, each with its own engine+reader (cold, no shared cache)."""
    results = {}

    def one(item):
        family, limit = item
        eng = engine_factory()
        t = time.monotonic()
        try:
            factory(eng).query(family, flt_for(limit))
            ok, err = True, None
        except Exception as exc:  # noqa: BLE001
            ok, err = False, type(exc).__name__ + ": " + str(exc).splitlines()[0][:120]
        results[family] = {"s": round(time.monotonic() - t, 3), "ok": ok, "err": err}
        eng.dispose()

    t0 = time.monotonic()
    with ThreadPoolExecutor(len(CHARTS)) as pool:
        list(pool.map(one, CHARTS))
    return round(time.monotonic() - t0, 3), results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--api-url", required=True)
    ap.add_argument("--writer-url", required=True)
    ap.add_argument("--reader", required=True, help="module:Class of the snapshot reader")
    ap.add_argument("--tz", default="UTC")
    ap.add_argument("--spans", default="30d,1y,3y,all", help="comma list of Nd/Ny/all")
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--build", action="store_true", help="build+publish a snapshot first")
    ap.add_argument(
        "--during-rebuild", action="store_true", help="also run snapshot loads while a rebuild runs"
    )
    ap.add_argument(
        "--storage", action="store_true", help="measure 2 published + 1 building (run last)"
    )
    args = ap.parse_args()
    for u in (args.api_url, args.writer_url):
        if make_url(u).host not in ("127.0.0.1", "localhost"):
            sys.exit("refusing non-local database")

    from music_dashboard.infrastructure.persistence.repositories.stats_snapshot import (
        StatsSnapshotRepository,
    )
    from music_dashboard.infrastructure.persistence.statistics_queries import SQLStatisticsQueries

    legacy, snap = SQLStatisticsQueries, load(args.reader)
    mk = lambda: create_engine(args.api_url, pool_size=1)  # noqa: E731
    admin = create_engine(args.writer_url)
    out = {"thresholds": THRESHOLDS, "tz": args.tz}

    with admin.connect() as c:
        lo, hi, total, ident = c.execute(
            text(
                "SELECT min(listened_at)::date, max(listened_at)::date, count(*), "
                "(SELECT count(DISTINCT coalesce(artist_mbid::text, artist_name)) FROM listen_artists) FROM listens"
            )
        ).one()
        out["data"] = {
            "listens": total,
            "distinct_artist_identities": ident,
            "first": str(lo),
            "last": str(hi),
        }

    if args.build:
        repo = StatsSnapshotRepository(admin)
        t = time.monotonic()
        gid = repo.build()
        built = round(time.monotonic() - t, 2)
        assert repo.publish(gid)
        with admin.connect() as c:
            sizes = dict(
                c.execute(
                    text(
                        "SELECT relname, pg_total_relation_size(oid) FROM pg_class WHERE relname LIKE 'stats\\_%' AND relkind='r'"
                    )
                ).all()
            )
            one_gen = sum(sizes.values())
            base = c.execute(
                text(
                    "SELECT pg_total_relation_size('listens')+pg_total_relation_size('listen_artists')"
                )
            ).scalar_one()
        import resource

        out["build_peak_rss_mb_python_process"] = round(
            resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1
        )
        out["build"] = {
            "generation": gid,
            "wall_s": built,
            "bytes": one_gen,
            "tables": sizes,
            "listens+listen_artists_bytes": int(base),
        }

    spans = {}
    for s in args.spans.split(","):
        if s == "all":
            spans[s] = (date(1, 1, 1), hi)
        elif s == "ytd":
            spans[s] = (date(hi.year, 1, 1), hi)
        else:
            days = int(s[:-1]) * (365 if s.endswith("y") else 1)
            spans[s] = (hi - timedelta(days=days), hi)
    probe = admin  # counters from the DB
    rows = []
    for label, (f, t) in spans.items():
        for name, factory in (("legacy", legacy), ("snapshot", snap)):
            for rep in range(args.reps):
                flt = lambda limit, f=f, t=t: StatisticsFilter(f, t, args.tz, limit)  # noqa: E731
                before = read_counters(probe)
                wall, res = dashboard(factory, mk, flt)
                after = read_counters(probe)
                slow = max(res.items(), key=lambda kv: kv[1]["s"])
                rows.append(
                    {
                        "span": label,
                        "reader": name,
                        "rep": rep,
                        "wall_s": wall,
                        "ok": sum(r["ok"] for r in res.values()),
                        "slowest": [slow[0], slow[1]["s"]],
                        "errors": sorted({r["err"] for r in res.values() if r["err"]}),
                        "db_delta": {k: after[k] - before[k] for k in before},
                    }
                )
                print(json.dumps(rows[-1]), flush=True)
    out["runs"] = rows

    if args.during_rebuild:
        repo = StatsSnapshotRepository(admin)
        done = threading.Event()
        info = {}

        def rebuild():
            t = time.monotonic()
            with admin.begin() as c:  # bump so the new build is strictly newer
                c.execute(
                    text("UPDATE data_generation SET enrichment_generation=enrichment_generation+1")
                )
            info["gid"] = repo.build()
            info["published"] = repo.publish(info["gid"])
            info["wall_s"] = round(time.monotonic() - t, 2)
            done.set()

        th = threading.Thread(target=rebuild)
        th.start()
        during = []
        flt = lambda limit: StatisticsFilter(
            *spans.get("all", spans[next(iter(spans))]), args.tz, limit
        )  # noqa: E731
        while not done.is_set():
            wall, res = dashboard(snap, mk, flt)
            during.append(
                {
                    "wall_s": wall,
                    "ok": sum(r["ok"] for r in res.values()),
                    "slowest": max(r["s"] for r in res.values()),
                }
            )
        th.join()
        out["during_rebuild"] = {"rebuild": info, "loads": during}
    if args.storage:
        # 2 published + 1 building: the worst retained-storage moment
        repo = StatsSnapshotRepository(admin)
        sz = "SELECT sum(pg_total_relation_size(oid)) FROM pg_class WHERE relname LIKE 'stats\\_%' AND relkind IN ('r','i')"
        with admin.connect() as c:
            one = int(c.execute(text(sz)).scalar_one())
        stages = {"one_published": one}
        for step in ("second_published", "third_building"):
            with admin.begin() as c:
                c.execute(
                    text("UPDATE data_generation SET enrichment_generation=enrichment_generation+1")
                )
            gid = repo.build()
            if step == "second_published":
                repo.publish(gid)
            with admin.connect() as c:
                stages[step] = int(c.execute(text(sz)).scalar_one())
        stages["ratio_peak_vs_one"] = round(stages["third_building"] / one, 2)
        out["storage_bytes"] = stages
    print("RESULT " + json.dumps(out, default=str))


if __name__ == "__main__":
    main()
