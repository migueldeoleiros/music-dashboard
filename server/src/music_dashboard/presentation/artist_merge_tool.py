"""Host-side operations for artist merges (runs in the server image as music_writer, never the API).

    python -m music_dashboard.presentation.artist_merge_tool \
        {list|undo --op-id N [--reason R]|verify|rebuild-effective|enable-search|backfill-index}

The database comes from MUSIC_DATABASE_URL (same resolution as the other host tools). There is no
web route for any of this. Exit codes: 0 ok, 1 error/usage, 2 drift or failed verification,
3 undo of an already-undone operation.
"""
# ruff: noqa: E501

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from music_dashboard.application.identity_search import TRGM_INDEX
from music_dashboard.infrastructure.persistence import identity_index
from music_dashboard.infrastructure.persistence.database import create_db_engine

ENTITY = "artist"
OK, ERROR, DRIFT, ALREADY_UNDONE = 0, 1, 2, 3


def _code(exc: DBAPIError) -> str:
    diag = getattr(exc.orig, "diag", None)
    return str(getattr(diag, "message_primary", None) or "database_error")


def cmd_list(engine: Engine, args: argparse.Namespace) -> int:
    with engine.connect() as c:
        rows = c.execute(
            text(
                "SELECT op_id, entity_type, source_key, target_key, status, created_via, "
                "created_at, undone_at FROM entity_merge_ops ORDER BY op_id"
            )
        ).all()
    for r in rows:
        undone = r.undone_at.isoformat() if r.undone_at else "-"
        print(
            f"{r.op_id}\t{r.entity_type}\t{r.status}\t{r.source_key} -> {r.target_key}\t"
            f"{r.created_via}\t{r.created_at.isoformat()}\t{undone}"
        )
    print(f"{len(rows)} operation(s)")
    return OK


def cmd_undo(engine: Engine, args: argparse.Namespace) -> int:
    try:
        with engine.begin() as c:
            row = c.execute(
                text("SELECT * FROM public.entity_merge_undo(:o, :r)"),
                {"o": args.op_id, "r": args.reason},
            ).one()
    except DBAPIError as exc:
        print(f"Undo failed: {_code(exc)}", file=sys.stderr)
        return ERROR
    if not row.changed:
        print(f"Operation {args.op_id} was already undone; nothing changed.")
        return ALREADY_UNDONE
    print(f"Operation {args.op_id} undone; mapping_version {row.mapping_version}.")
    return OK


def cmd_rebuild_effective(engine: Engine, args: argparse.Namespace) -> int:
    try:
        with engine.begin() as c:
            row = c.execute(
                text("SELECT * FROM public.entity_effective_repair(:t)"), {"t": ENTITY}
            ).one()
    except DBAPIError as exc:
        print(f"Repair failed: {_code(exc)}", file=sys.stderr)
        return ERROR
    print(
        f"Effective map {'rebuilt (drift repaired)' if row.changed else 'already correct'}; "
        f"mapping_version {row.mapping_version}."
    )
    return OK


def map_drift(c: Connection) -> tuple[int, int]:
    cols = (
        "member_key, canonical_key, canonical_label, meta_mbid, depth, "
        "display_name_key, display_image_key"
    )
    computed = f"SELECT {cols} FROM public.entity_effective_compute(:t)"
    stored = f"SELECT {cols} FROM entity_effective_map WHERE entity_type = :t"
    missing = c.execute(
        text(f"SELECT count(*) FROM (({computed}) EXCEPT ({stored})) x"), {"t": ENTITY}
    )
    extra = c.execute(
        text(f"SELECT count(*) FROM (({stored}) EXCEPT ({computed})) x"), {"t": ENTITY}
    )
    return int(missing.scalar_one()), int(extra.scalar_one())


def search_report(c: Connection) -> dict[str, object]:
    state = c.execute(
        text(
            "SELECT index_ready, trgm_ready, backfill_cursor FROM entity_search_state WHERE entity_type = :t"
        ),
        {"t": ENTITY},
    ).one_or_none()
    ext = c.execute(
        text("SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm')")
    ).scalar_one()
    idx = c.execute(
        text(
            "SELECT x.indisvalid AND x.indisready FROM pg_index x JOIN pg_class k ON k.oid = x.indexrelid "
            "WHERE k.relname = :n"
        ),
        {"n": TRGM_INDEX},
    ).scalar_one_or_none()
    index_ready = bool(state and state.index_ready)
    trgm_ready = bool(state and state.trgm_ready)
    if not index_ready:
        mode = "unavailable"
    elif trgm_ready and ext and idx:
        mode = "fuzzy"
    else:
        mode = "prefix"
    return {
        "mode": mode,
        "index_ready": index_ready,
        "trgm_ready": trgm_ready,
        "extension": bool(ext),
        "trgm_index": "missing" if idx is None else ("valid" if idx else "INVALID"),
        "backfill_cursor": state.backfill_cursor if state else None,
    }


def cmd_verify(engine: Engine, args: argparse.Namespace) -> int:
    drift = False
    try:
        with engine.begin() as c:
            c.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            index = identity_index.verify(c)
            missing, extra = map_drift(c)
            report = search_report(c)
    except SQLAlchemyError as exc:
        print(f"Verify failed: {type(exc).__name__}", file=sys.stderr)
        return ERROR
    print(f"identity index: {index}")
    if any(index.values()):
        drift = True
        print("  DRIFT: index differs from the listens key domain (run backfill-index --restart)")
    print(f"effective map: missing={missing} extra={extra}")
    if missing or extra:
        drift = True
        print("  DRIFT: stored map differs from the active operations (run rebuild-effective)")
    print("search: " + " ".join(f"{k}={v}" for k, v in report.items()))
    if report["trgm_index"] == "INVALID":
        drift = True
        print("  DRIFT: invalid trigram index (run enable-search)")
    if report["trgm_ready"] and report["mode"] != "fuzzy":
        drift = True
        print("  DRIFT: trgm_ready is set but fuzzy search is not usable (run enable-search)")
    print("verify: " + ("DRIFT" if drift else "ok"))
    return DRIFT if drift else OK


def cmd_enable_search(engine: Engine, args: argparse.Namespace) -> int:
    auto = engine.execution_options(isolation_level="AUTOCOMMIT")
    try:
        with auto.connect() as c:
            c.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
            bad = c.execute(
                text(
                    "SELECT NOT (x.indisvalid AND x.indisready) FROM pg_index x "
                    "JOIN pg_class k ON k.oid = x.indexrelid WHERE k.relname = :n"
                ),
                {"n": TRGM_INDEX},
            ).scalar_one_or_none()
            if bad:
                print("Dropping invalid leftover trigram index.")
                c.execute(text(f"DROP INDEX CONCURRENTLY IF EXISTS public.{TRGM_INDEX}"))
            c.execute(
                text(
                    f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {TRGM_INDEX} "
                    "ON public.entity_identity_index USING gin (fold gin_trgm_ops)"
                )
            )
            valid = c.execute(
                text(
                    "SELECT x.indisvalid AND x.indisready FROM pg_index x "
                    "JOIN pg_class k ON k.oid = x.indexrelid WHERE k.relname = :n"
                ),
                {"n": TRGM_INDEX},
            ).scalar_one_or_none()
            if not valid:
                print("Trigram index is not valid; rerun enable-search.", file=sys.stderr)
                return ERROR
            # The API role must be able to read the table and use the operators/functions.
            ok = c.execute(
                text(
                    "SELECT has_table_privilege('music_api', 'public.entity_identity_index', 'SELECT') "
                    "AND has_function_privilege('music_api', 'public.similarity(text, text)', 'EXECUTE') "
                    "AND has_schema_privilege('music_api', "
                    "(SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace "
                    "WHERE e.extname = 'pg_trgm'), 'USAGE')"
                )
            ).scalar_one()
            if not ok:
                print(
                    "music_api cannot use the trigram index/functions (privileges); trgm_ready not set.",
                    file=sys.stderr,
                )
                return ERROR
            c.execute(
                text(
                    "UPDATE entity_search_state SET trgm_ready = true, updated_at = now() "
                    "WHERE entity_type = :t"
                ),
                {"t": ENTITY},
            )
    except SQLAlchemyError as exc:
        print(
            f"enable-search failed: {type(exc).__name__}; search stays in its current mode.",
            file=sys.stderr,
        )
        return ERROR
    print("Fuzzy search enabled (trgm_ready).")
    return OK


def cmd_backfill_index(engine: Engine, args: argparse.Namespace) -> int:
    try:
        if args.restart:
            with engine.begin() as c:
                identity_index.reset_backfill(c)
        with engine.connect() as c:
            state = search_report(c)
        if state["index_ready"] and not args.restart:
            print("Index already ready; use --restart to rebuild it.")
            return OK
        batches = total = 0
        while args.max_batches is None or batches < args.max_batches:
            with engine.begin() as c:  # every batch is its own transaction (resumable)
                written, cursor = identity_index.backfill_batch(c, args.batch_size)
            if written == 0:
                break
            batches += 1
            total += written
            print(f"batch {batches}: {written} keys (cursor {cursor!r})")
        else:
            print(f"Stopped after {batches} batch(es), {total} keys; rerun to resume.")
            return OK
        with engine.begin() as c:
            result = identity_index.finish_backfill(c)
    except SQLAlchemyError as exc:
        print(f"backfill-index failed: {type(exc).__name__}; rerun to resume.", file=sys.stderr)
        return ERROR
    print(f"Backfill complete: {total} keys; verify {result}")
    if any(result.values()):
        print("Verification failed; index NOT marked ready.", file=sys.stderr)
        return DRIFT
    print("Index ready.")
    return OK


COMMANDS: dict[str, Callable[[Engine, argparse.Namespace], int]] = {
    "list": cmd_list,
    "undo": cmd_undo,
    "verify": cmd_verify,
    "rebuild-effective": cmd_rebuild_effective,
    "enable-search": cmd_enable_search,
    "backfill-index": cmd_backfill_index,
}


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="Print operations (no listen data)")
    undo = sub.add_parser("undo", help="Undo exactly one operation")
    undo.add_argument("--op-id", type=int, required=True)
    undo.add_argument("--reason", default=None, help="max 200 characters")
    sub.add_parser("verify", help="Index parity, map parity, search mode (exit 2 on drift)")
    sub.add_parser("rebuild-effective", help="Recompute the effective map (bumps only on drift)")
    sub.add_parser("enable-search", help="Create pg_trgm + the trigram index, then set trgm_ready")
    backfill = sub.add_parser("backfill-index", help="Resumable batched identity-index backfill")
    backfill.add_argument("--batch-size", type=int, default=identity_index.BATCH)
    backfill.add_argument("--max-batches", type=int, default=None, help="stop early (resume later)")
    backfill.add_argument("--restart", action="store_true", help="discard progress and start over")
    return p


def main(argv: list[str] | None = None, engine: Engine | None = None) -> int:
    args = parser().parse_args(argv)
    owned = engine is None
    engine = engine or create_db_engine()
    try:
        return COMMANDS[args.command](engine, args)
    finally:
        if owned:
            engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
