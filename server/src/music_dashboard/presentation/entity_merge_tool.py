"""Host-side operations for song/album/artist identity ops (writer credentials, never the API).

    python -m music_dashboard.presentation.entity_merge_tool \
        {find|show|separate|list|undo|verify|rebuild-effective|enable-search|backfill-index|refresh-projection}

Generic sibling of `artist_merge_tool`; `--type artist` delegates to it. The database comes from
MUSIC_DATABASE_URL. Exit codes: 0 ok, 1 error/usage, 2 drift or failed verification, 3 already undone,
4 `separate` conflicts with active merges, 5 atom not found / not live.
"""
# ruff: noqa: E501

from __future__ import annotations

import argparse
import importlib
import inspect
import re
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from music_dashboard.domain.identity_keys import fold
from music_dashboard.infrastructure.persistence import identity_index
from music_dashboard.infrastructure.persistence.database import create_db_engine
from music_dashboard.presentation import artist_merge_tool as artist_tool

OK, ERROR, DRIFT, ALREADY_UNDONE, CONFLICT, NOT_FOUND = 0, 1, 2, 3, 4, 5
ITEM_TYPES = ("song", "album")
ALL_TYPES = ("artist", "song", "album")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


# --------------------------------------------------------------------------- helpers


def _diag(exc: DBAPIError) -> tuple[str, str, str | None]:
    """(sqlstate, message, detail) of a database error."""
    orig = exc.orig
    diag = getattr(orig, "diag", None)
    state = getattr(diag, "sqlstate", None) or getattr(orig, "pgcode", None) or ""
    msg = getattr(diag, "message_primary", None) or "database_error"
    return str(state), str(msg), getattr(diag, "message_detail", None)


def _ts(value: datetime | None) -> str:
    if value is None:
        return "-"
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _short(key: str) -> str:
    return key[:8] + "-..." if UUID_RE.match(key) else (key if len(key) <= 40 else key[:37] + "...")


def _table(rows: list[list[str]]) -> list[str]:
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return ["  ".join(cell.ljust(widths[i]) for i, cell in enumerate(r)).rstrip() for r in rows]


def _types(args: argparse.Namespace, default: tuple[str, ...] = ALL_TYPES) -> tuple[str, ...]:
    return (args.type,) if getattr(args, "type", None) else default


# --------------------------------------------------------------------------- adapter to the index/projection writers
# One small seam to the modules another worker owns. Assumed (see the track report):
#   identity_index.{reset_backfill, backfill_batch, finish_backfill, verify} take the entity type as an
#   optional trailing argument (`backfill_batch(c, batch, entity_type)`), defaulting to artist;
#   item_projection.refresh(c, entity_type) (or ensure_fresh) rebuilds atom/legacy_key/occurrences
#   columns for the type. Missing pieces make the command fail with exit 1 instead of guessing.


def _call_index(name: str, c: Connection, *args: Any, entity_type: str) -> Any:
    fn = getattr(identity_index, name)
    params = list(inspect.signature(fn).parameters.values())
    if len(params) > 1 + len(args) or any(p.name == "entity_type" for p in params):
        return fn(c, *args, entity_type)
    if entity_type != "artist":
        raise RuntimeError(f"identity_index.{name} has no entity_type support yet")
    return fn(c, *args)


def _projection_refresh(c: Connection, entity_type: str) -> None:
    for modname in (
        "music_dashboard.infrastructure.persistence.item_projection",
        "music_dashboard.application.item_projection",
    ):
        try:
            mod = importlib.import_module(modname)
        except ImportError:
            continue
        for fname in ("refresh", "ensure_fresh"):
            fn = getattr(mod, fname, None)
            if fn is not None:
                fn(c, entity_type)
                return
    raise RuntimeError("item_projection.refresh/ensure_fresh is not available in this image")


# --------------------------------------------------------------------------- shared queries

_OPS_COLS = (
    "op_id, entity_type, kind, status, source_key, target_key, created_via, created_at, undone_at"
)


def dormant_ops(c: Connection, entity_type: str) -> dict[int, str]:
    rows = c.execute(
        text(
            "SELECT op_id, kind, source_key, target_key FROM entity_merge_ops "
            "WHERE entity_type = :t AND status = 'active' ORDER BY op_id"
        ),
        {"t": entity_type},
    ).all()

    def group_live(k: str) -> bool:  # the key's whole group (resolved to its root) has listens
        return bool(
            c.execute(
                text("SELECT public.entity_key_live(:t, :k)"), {"t": entity_type, "k": k}
            ).scalar_one()
        )

    def atom_live(k: str) -> bool:  # the key itself is an atom/row key that listens project to
        return bool(
            c.execute(
                text(
                    "SELECT EXISTS (SELECT 1 FROM entity_identity_index WHERE entity_type = :t AND key = :k AND listens > 0) "
                    "OR EXISTS (SELECT 1 FROM entity_row_projection WHERE entity_type = :t AND auto_key = :k AND occurrences > 0)"
                ),
                {"t": entity_type, "k": k},
            ).scalar_one()
        )

    out: dict[int, str] = {}
    for r in rows:
        if r.kind == "merge":
            if not atom_live(r.source_key):
                out[r.op_id] = "source key not live"
            elif not group_live(r.target_key):
                out[r.op_id] = "root key not live"
        else:
            if not atom_live(r.source_key) or not atom_live(r.target_key):
                out[r.op_id] = "atom not live"
    return out


def violations(c: Connection, entity_type: str) -> dict[int, list[int]]:
    """L-P3-1: active merge ops whose current group holds separated atoms they do not acknowledge."""
    rows = c.execute(
        text(
            """
WITH RECURSIVE m AS (
  SELECT op_id, source_key, target_key FROM entity_merge_ops
   WHERE entity_type = :t AND kind = 'merge' AND status = 'active'
), sub(op, lim, k) AS (
  SELECT op_id, op_id, source_key FROM m
  UNION SELECT op_id, op_id, target_key FROM m
  UNION SELECT s.op, s.lim, c.source_key FROM sub s JOIN m c ON c.target_key = s.k AND c.op_id < s.lim
), grp AS (
  SELECT DISTINCT s.op, p.atom FROM sub s
    JOIN entity_row_projection p ON p.entity_type = :t AND p.auto_key = s.k
), viol AS (
  SELECT DISTINCT g1.op, r.op_id AS sep FROM grp g1
    JOIN entity_separation_rules r ON r.entity_type = :t AND r.atom_lo = g1.atom
    JOIN grp g2 ON g2.op = g1.op AND g2.atom = r.atom_hi
)
SELECT v.op, v.sep FROM viol v
  LEFT JOIN entity_merge_overrides o ON o.op_id = v.op AND o.separation_op_id = v.sep
 WHERE o.op_id IS NULL ORDER BY v.op, v.sep"""
        ),
        {"t": entity_type},
    ).all()
    out: dict[int, list[int]] = {}
    for r in rows:
        out.setdefault(r.op, []).append(r.sep)
    return out


def _count_diff(c: Connection, computed: str, stored: str, p: dict[str, Any]) -> tuple[int, int]:
    missing = c.execute(
        text(f"SELECT count(*) FROM (({computed}) EXCEPT ({stored})) x"), p
    ).scalar_one()
    extra = c.execute(
        text(f"SELECT count(*) FROM (({stored}) EXCEPT ({computed})) x"), p
    ).scalar_one()
    return int(missing), int(extra)


# --------------------------------------------------------------------------- commands


def cmd_find(engine: Engine, args: argparse.Namespace) -> int:
    q = fold(args.query)
    like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    with engine.connect() as c:
        ready = c.execute(
            text("SELECT index_ready FROM entity_search_state WHERE entity_type = :t"),
            {"t": args.type},
        ).scalar_one_or_none()
        if not ready:
            print(
                f"Index for {args.type} is not ready (run backfill-index --type {args.type}).",
                file=sys.stderr,
            )
            return ERROR
        rows = c.execute(
            text(
                """SELECT i.key, i.label, i.artist_label, i.album_label, i.track_count, i.listens,
                          i.first_at, p.row_key
                     FROM entity_identity_index i
                     LEFT JOIN entity_row_projection p ON p.entity_type = i.entity_type AND p.atom = i.key AND p.is_dominant
                    WHERE i.entity_type = :t AND i.listens > 0
                      AND (i.fold LIKE :q ESCAPE '\\' OR i.key = :raw)
                      AND (CAST(:a AS text) IS NULL OR i.artist_keys @> ARRAY[CAST(:a AS text)])
                    ORDER BY i.listens DESC, i.key LIMIT :n"""
            ),
            {"t": args.type, "q": like, "raw": args.query, "a": args.artist, "n": args.limit},
        ).all()
    print("atom\ttitle\tartists\tyear\tplays\trow_key")
    for r in rows:
        year = str(r.first_at.year) if r.first_at else "-"
        row_key = r.row_key if r.row_key and r.row_key != r.key else "-"
        print(f"{r.key}\t{r.label}\t{r.artist_label or '-'}\t{year}\t{r.listens}\t{row_key}")
    print(f"{len(rows)} atom(s)")
    return OK


def cmd_show(engine: Engine, args: argparse.Namespace) -> int:
    t, key = args.type, args.key
    with engine.connect() as c:
        row = c.execute(
            text(
                "SELECT row_key FROM entity_row_projection WHERE entity_type = :t AND atom = :k "
                "ORDER BY is_dominant DESC, dominant_occurrences DESC LIMIT 1"
            ),
            {"t": t, "k": key},
        ).scalar_one_or_none()
        root = c.execute(
            text(
                "SELECT canonical_key FROM entity_effective_map WHERE entity_type = :t AND member_key = :k"
            ),
            {"t": t, "k": row or key},
        ).scalar_one_or_none()
        row_key = root or row or key
        members = [
            r.member_key
            for r in c.execute(
                text(
                    "SELECT member_key FROM entity_effective_map WHERE entity_type = :t "
                    "AND canonical_key = :r ORDER BY depth, member_key"
                ),
                {"t": t, "r": row_key},
            )
        ]
        atoms = c.execute(
            text(
                "SELECT p.atom, p.auto_key, p.row_key, p.occurrences, i.label FROM entity_row_projection p "
                "LEFT JOIN entity_identity_index i ON i.entity_type = p.entity_type AND i.key = p.atom "
                "WHERE p.entity_type = :t AND (p.row_key = :r OR p.auto_key = ANY(:m)) ORDER BY p.atom LIMIT 200"
            ),
            {"t": t, "r": row_key, "m": [row_key, *members]},
        ).all()
        known = bool(
            row
            or root
            or members
            or atoms
            or c.execute(
                text("SELECT 1 FROM entity_identity_index WHERE entity_type = :t AND key = :k"),
                {"t": t, "k": key},
            ).first()
        )
        if not known:
            print(f"{t} {key}: not found", file=sys.stderr)
            return NOT_FOUND
        keyset = list({row_key, key, *members, *[a.atom for a in atoms]})
        ops = c.execute(
            text(
                f"SELECT {_OPS_COLS} FROM entity_merge_ops WHERE entity_type = :t AND status = 'active' "
                "AND (source_key = ANY(:k) OR target_key = ANY(:k)) ORDER BY op_id"
            ),
            {"t": t, "k": keyset},
        ).all()
        dormant = dormant_ops(c, t)
    print(f"row key: {row_key}")
    print(f"members: {len(members)}")
    for m in members:
        print(f"  {m}")
    print(f"atoms: {len(atoms)}")
    for a in atoms:
        print(f"  {a.atom}\t{a.label or '-'}\t{a.occurrences}\tauto={a.auto_key}")
    print(f"ops: {len(ops)}")
    for o in ops:
        sep = " | " if o.kind == "separation" else " -> "
        flag = " dormant" if o.op_id in dormant else ""
        print(f"  {o.op_id}\t{o.kind}\t{o.status}\t{o.source_key}{sep}{o.target_key}{flag}")
    mine = [o.op_id for o in ops if o.op_id in dormant]
    print("dormant: " + (", ".join(map(str, mine)) if mine else "no"))
    return OK


def _describe(r: Any) -> str:
    return (
        f"op {r.op_id} ({r.entity_type} {r.kind} {_short(r.source_key)} -> {_short(r.target_key)})"
    )


def _separate_call(engine: Engine, args: argparse.Namespace, undo: bool) -> Any:
    with engine.begin() as c:
        return c.execute(
            text("SELECT * FROM public.entity_separate(:t, :a, :b, :r, :u)"),
            {"t": args.type, "a": args.atom_a, "b": args.atom_b, "r": args.reason, "u": undo},
        ).one()


def cmd_separate(engine: Engine, args: argparse.Namespace) -> int:
    try:
        try:
            row = _separate_call(engine, args, False)
        except DBAPIError as exc:
            state, msg, detail = _diag(exc)
            if msg != "conflicts_with_merges":
                raise
            ids = [int(x) for x in (detail or "").split(",") if x]
            with engine.connect() as c:
                ops = c.execute(
                    text(
                        f"SELECT {_OPS_COLS} FROM entity_merge_ops WHERE op_id = ANY(:i) ORDER BY op_id"
                    ),
                    {"i": ids},
                ).all()
            if not args.undo_conflicting:
                print(
                    "Refusing: both atoms are already in one active manual group.", file=sys.stderr
                )
            else:
                print(
                    "Both atoms are in one active manual group; undoing the ops on the forest path:"
                )
            for o in ops:
                print(
                    f"  {_describe(o)}",
                    file=sys.stderr if not args.undo_conflicting else sys.stdout,
                )
            if not args.undo_conflicting:
                print(
                    "Re-run with --undo-conflicting to undo these operations in the same transaction.",
                    file=sys.stderr,
                )
                return CONFLICT
            row = _separate_call(engine, args, True)
    except DBAPIError as exc:
        state, msg, detail = _diag(exc)
        print(f"Separate failed: {msg}" + (f" ({detail})" if detail else ""), file=sys.stderr)
        if msg == "atom_not_found":
            return NOT_FOUND
        return CONFLICT if msg == "conflicts_with_merges" else ERROR
    if not row.created:
        print(
            f"Separation op {row.operation_id} already exists ({args.type}, active); nothing changed."
        )
        return OK
    undone = ", ".join(str(i) for i in (row.undone_op_ids or []))
    prefix = f"Undid op {undone}. " if undone else ""
    print(
        f"{prefix}Created separation op {row.operation_id} ({args.type}, active). "
        f"identity_generation {row.mapping_version - 1} -> {row.mapping_version}."
    )
    return OK


def cmd_list(engine: Engine, args: argparse.Namespace) -> int:
    types = _types(args)
    out: list[list[str]] = [
        [
            "op_id",
            "type",
            "kind",
            "status",
            "source -> target (or atom_lo | atom_hi)",
            "via",
            "created_at",
            "undone_at",
            "flags",
        ]
    ]
    dormant_count = 0
    with engine.connect() as c:
        c.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        for t in types:
            rows = c.execute(
                text(
                    f"SELECT {_OPS_COLS} FROM entity_merge_ops WHERE entity_type = :t "
                    "AND (CAST(:k AS text) IS NULL OR kind = :k) AND (CAST(:s AS text) IS NULL OR status = :s) ORDER BY op_id"
                ),
                {"t": t, "k": args.kind, "s": args.status},
            ).all()
            overrides: dict[int, list[int]] = {}
            for o in c.execute(
                text(
                    "SELECT op_id, separation_op_id FROM entity_merge_overrides o JOIN entity_merge_ops m USING (op_id) "
                    "WHERE m.entity_type = :t ORDER BY 1, 2"
                ),
                {"t": t},
            ):
                overrides.setdefault(o.op_id, []).append(o.separation_op_id)
            dormant = dormant_ops(c, t)
            viol = violations(c, t) if t in ITEM_TYPES else {}
            for r in rows:
                is_dormant = r.op_id in dormant
                if args.dormant and not is_dormant:
                    continue
                dormant_count += is_dormant
                sep = " | " if r.kind == "separation" else " -> "
                flags = []
                if r.op_id in overrides:
                    flags.append("overrides=" + ",".join(map(str, overrides[r.op_id])))
                if is_dormant:
                    flags.append("dormant")
                if r.op_id in viol and r.status == "active":
                    flags.append("violation=" + ",".join(map(str, viol[r.op_id])))
                out.append(
                    [
                        str(r.op_id),
                        r.entity_type,
                        r.kind,
                        r.status,
                        f"{r.source_key}{sep}{r.target_key}",
                        r.created_via,
                        _ts(r.created_at),
                        _ts(r.undone_at),
                        ",".join(flags) or "-",
                    ]
                )
    for line in _table(out):
        print(line)
    print(f"{len(out) - 1} operation(s), {dormant_count} dormant")
    return OK


def cmd_undo(engine: Engine, args: argparse.Namespace) -> int:
    try:
        with engine.begin() as c:
            kind = c.execute(
                text("SELECT kind FROM entity_merge_ops WHERE op_id = :o"), {"o": args.op_id}
            ).scalar_one_or_none()
            row = c.execute(
                text("SELECT * FROM public.entity_merge_undo(:o, :r)"),
                {"o": args.op_id, "r": args.reason},
            ).one()
    except DBAPIError as exc:
        _, msg, _ = _diag(exc)
        print(f"Undo failed: {msg}", file=sys.stderr)
        return ERROR
    if not row.changed:
        print(f"Operation {args.op_id} was already undone; nothing changed.")
        return ALREADY_UNDONE
    what = "Rules rebuilt." if kind == "separation" else "Map rebuilt."
    print(
        f"Undone op {args.op_id} ({kind}). {what} "
        f"identity_generation {row.mapping_version - 1} -> {row.mapping_version}."
    )
    return OK


def cmd_rebuild_effective(engine: Engine, args: argparse.Namespace) -> int:
    if args.type == "artist":
        return artist_tool.cmd_rebuild_effective(engine, args)
    try:
        with engine.begin() as c:
            row = c.execute(
                text("SELECT * FROM public.entity_effective_repair(:t)"), {"t": args.type}
            ).one()
    except DBAPIError as exc:
        print(f"Repair failed: {_diag(exc)[1]}", file=sys.stderr)
        return ERROR
    print(
        f"Effective map and rules {'rebuilt (drift repaired)' if row.changed else 'already correct'}; "
        f"mapping_version {row.mapping_version}."
    )
    return OK


def _verify_item(c: Connection, t: str, separations: bool) -> bool:
    """Prints the report for one song/album type; True when drift/violation found."""
    drift = False
    p = {"t": t}
    cols = "member_key, canonical_key, canonical_label, meta_mbid, depth, display_name_key, display_image_key"
    rows = c.execute(
        text("SELECT count(*) FROM entity_effective_map WHERE entity_type = :t"), p
    ).scalar_one()
    mi, ex = _count_diff(
        c,
        f"SELECT {cols} FROM public.entity_effective_compute(:t)",
        f"SELECT {cols} FROM entity_effective_map WHERE entity_type = :t",
        p,
    )
    print(
        f"effective map: {rows} rows, "
        + (f"DRIFT missing={mi} extra={ex}" if mi or ex else "no drift")
    )
    drift |= bool(mi or ex)
    nrules = c.execute(
        text("SELECT count(*) FROM entity_separation_rules WHERE entity_type = :t"), p
    ).scalar_one()
    mi, ex = _count_diff(
        c,
        "SELECT source_key, target_key, op_id FROM entity_merge_ops WHERE entity_type = :t AND kind = 'separation' AND status = 'active'",
        "SELECT atom_lo, atom_hi, op_id FROM entity_separation_rules WHERE entity_type = :t",
        p,
    )
    print(
        f"separation rules: {nrules} rule(s), "
        + (f"DRIFT missing={mi} extra={ex}" if mi or ex else "no drift")
    )
    drift |= bool(mi or ex)
    state = c.execute(
        text(
            "SELECT index_ready, projection_ready FROM entity_search_state WHERE entity_type = :t"
        ),
        p,
    ).one_or_none()
    if state is not None and not state.projection_ready:
        print("projection: not ready (run refresh-projection); I-OVR results are unreliable")
    if state is not None and not state.index_ready:
        print(f"index: not ready (run backfill-index --type {t})")
    if separations:
        checked = c.execute(
            text(
                "SELECT count(*) FROM entity_merge_ops WHERE entity_type = :t AND kind = 'merge' AND status = 'active'"
            ),
            p,
        ).scalar_one()
        viol = violations(c, t)
        if viol:
            drift = True
            for op, seps in viol.items():
                print(f"I-OVR: violation op {op} (separations {','.join(map(str, seps))})")
        else:
            print(
                f"I-OVR: every active merge acknowledges all violated separations ({checked} op{'s' if checked != 1 else ''} checked)"
            )
    dormant = dormant_ops(c, t)
    if dormant:
        detail = "; ".join(f"{k}: {v}" for k, v in dormant.items())
        print(f"dormant: {len(dormant)} op{'s' if len(dormant) != 1 else ''} ({detail})")
    else:
        print("dormant: none")
    return drift


def cmd_verify(engine: Engine, args: argparse.Namespace) -> int:
    types = _types(args)
    drift = False
    for t in types:
        if len(types) > 1:
            print(f"== {t} ==")
        if t == "artist":
            drift |= artist_tool.cmd_verify(engine, args) != OK
            continue
        try:
            with engine.begin() as c:
                c.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                drift |= _verify_item(c, t, args.separations)
        except SQLAlchemyError as exc:
            print(f"Verify failed: {type(exc).__name__}", file=sys.stderr)
            return ERROR
    return DRIFT if drift else OK


def cmd_enable_search(engine: Engine, args: argparse.Namespace) -> int:
    code = artist_tool.cmd_enable_search(engine, args)  # extension + index + artist trgm_ready
    if code != OK:
        return code
    types = _types(args, ITEM_TYPES) if args.type != "artist" else ()
    if types:
        with engine.begin() as c:
            c.execute(
                text(
                    "UPDATE entity_search_state SET trgm_ready = true, updated_at = now() WHERE entity_type = ANY(:t)"
                ),
                {"t": list(types)},
            )
        print(f"trgm_ready set for {', '.join(types)}.")
    return OK


def _state(engine: Engine, t: str) -> Any:
    with engine.connect() as c:
        return c.execute(
            text(
                "SELECT index_ready, backfill_cursor FROM entity_search_state WHERE entity_type = :t"
            ),
            {"t": t},
        ).one_or_none()


def cmd_backfill_index(engine: Engine, args: argparse.Namespace) -> int:
    t = args.type
    if t == "artist":
        return artist_tool.cmd_backfill_index(engine, args)
    try:
        if args.restart:
            with engine.begin() as c:
                _call_index("reset_backfill", c, entity_type=t)
        state = _state(engine, t)
        if state and state.index_ready and not args.restart:
            print("Index already ready; use --restart to rebuild it.")
            return OK
        batches = total = 0
        while args.max_batches is None or batches < args.max_batches:
            with engine.begin() as c:
                written, cursor = _call_index("backfill_batch", c, args.batch_size, entity_type=t)
            if written == 0:
                break
            batches += 1
            total += written
            print(f"batch {batches}: {written} keys (cursor {cursor!r})")
        else:
            print(f"Stopped after {batches} batch(es), {total} keys; rerun to resume.")
            return OK
        with engine.begin() as c:
            result = _call_index("finish_backfill", c, entity_type=t)
    except RuntimeError as exc:
        print(f"backfill-index failed: {exc}", file=sys.stderr)
        return ERROR
    except SQLAlchemyError as exc:
        print(f"backfill-index failed: {type(exc).__name__}; rerun to resume.", file=sys.stderr)
        return ERROR
    print(f"Backfill complete: {total} keys; verify {result}")
    if any(result.values()):
        print("Verification failed; index NOT marked ready.", file=sys.stderr)
        return DRIFT
    print("Index ready. Next: refresh-projection --type " + t)
    return OK


def cmd_refresh_projection(engine: Engine, args: argparse.Namespace) -> int:
    t = args.type
    try:
        with engine.begin() as c:
            _projection_refresh(c, t)
            c.execute(text("SELECT public.entity_projection_apply(:t)"), {"t": t})
            c.execute(
                text(
                    "UPDATE entity_search_state SET projection_ready = true, updated_at = now() WHERE entity_type = :t"
                ),
                {"t": t},
            )
            n = c.execute(
                text("SELECT count(*) FROM entity_row_projection WHERE entity_type = :t"), {"t": t}
            ).scalar_one()
    except RuntimeError as exc:
        print(f"refresh-projection failed: {exc}", file=sys.stderr)
        return ERROR
    except SQLAlchemyError as exc:
        print(f"refresh-projection failed: {type(exc).__name__}", file=sys.stderr)
        return ERROR
    print(f"Projection refreshed for {t}: {n} atom row(s); projection_ready.")
    return OK


COMMANDS: dict[str, Callable[[Engine, argparse.Namespace], int]] = {
    "find": cmd_find,
    "show": cmd_show,
    "separate": cmd_separate,
    "list": cmd_list,
    "undo": cmd_undo,
    "verify": cmd_verify,
    "rebuild-effective": cmd_rebuild_effective,
    "enable-search": cmd_enable_search,
    "backfill-index": cmd_backfill_index,
    "refresh-projection": cmd_refresh_projection,
}


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="command", required=True)

    f = sub.add_parser("find", help="List atoms to pick separation endpoints")
    f.add_argument("--type", required=True, choices=ITEM_TYPES)
    f.add_argument("query")
    f.add_argument("--artist", default=None, help="credit identity key (mbid or name:...)")
    f.add_argument("--limit", type=int, default=20)
    s = sub.add_parser("show", help="Row key -> members, atoms, active ops, dormancy")
    s.add_argument("--type", required=True, choices=ITEM_TYPES)
    s.add_argument("key")
    sep = sub.add_parser("separate", help="Create a separation between two atoms")
    sep.add_argument("--type", required=True, choices=ITEM_TYPES)
    sep.add_argument("atom_a")
    sep.add_argument("atom_b")
    sep.add_argument("--reason", required=True, help="max 200 characters")
    sep.add_argument("--undo-conflicting", action="store_true")
    ls = sub.add_parser("list", help="Operations incl. overrides, dormancy, violations")
    ls.add_argument("--type", default=None, choices=ALL_TYPES)
    ls.add_argument("--kind", default=None, choices=("merge", "separation"))
    ls.add_argument("--status", default=None, choices=("active", "undone"))
    ls.add_argument("--dormant", action="store_true")
    u = sub.add_parser("undo", help="Undo one merge or separation")
    u.add_argument("op_id", type=int)
    u.add_argument("--reason", default=None, help="max 200 characters")
    v = sub.add_parser("verify", help="Map/rules/I-OVR/dormancy (exit 2 on drift)")
    v.add_argument("--type", default=None, choices=ALL_TYPES)
    v.add_argument("--separations", action="store_true")
    r = sub.add_parser("rebuild-effective", help="Recompute map and rules (bumps only on drift)")
    r.add_argument("--type", required=True, choices=ALL_TYPES)
    e = sub.add_parser("enable-search", help="pg_trgm + trigram index, then trgm_ready")
    e.add_argument("--type", default=None, choices=ALL_TYPES)
    b = sub.add_parser("backfill-index", help="Resumable batched identity-index backfill")
    b.add_argument("--type", required=True, choices=ALL_TYPES)
    b.add_argument("--batch-size", type=int, default=identity_index.BATCH)
    b.add_argument("--max-batches", type=int, default=None)
    b.add_argument("--restart", action="store_true")
    rp = sub.add_parser(
        "refresh-projection",
        help="Refresh entity_row_projection, apply rules, set projection_ready",
    )
    rp.add_argument("--type", required=True, choices=ITEM_TYPES)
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
