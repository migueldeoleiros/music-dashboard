"""Song/album merge use cases: candidates, preview (token v2), commit.

Contract entity-merge-songs-albums.md §7, §8. Read-only snapshots (REPEATABLE READ READ ONLY);
commit calls the SECURITY DEFINER function `public.entity_item_merge_commit` (the only item write
the API role has). Separation/undo are host-only and absent here. Reuses the artist-merge failure
types, error mapping shape and signing-key derivation.
"""
# ruff: noqa: E501

from __future__ import annotations

import binascii
import hashlib
import hmac
import json
import time
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from music_dashboard.application.artist_merge import (
    TOKEN_TTL,
    Busy,
    MergeFailure,
    Unavailable,
    _b64,
    _unb64,
)
from music_dashboard.application.identity_search import (
    IdentitySearch,
    SearchUnavailable,
    normalize_query,
)
from music_dashboard.domain.identity_keys import is_mbid_key
from music_dashboard.infrastructure.persistence import item_eligibility
from music_dashboard.infrastructure.persistence.artwork_resolver import (
    resolve_artwork,
    resolve_ranked_artwork,
)
from music_dashboard.infrastructure.persistence.statistics_queries import CASEFOLD, WHITESPACE
from music_dashboard.presentation.api.schemas.merge_items import (
    ItemMergeCandidate,
    ItemMergeCandidatesResponse,
    ItemMergeCommitRequest,
    ItemMergeIdentity,
    ItemMergeImpact,
    ItemMergeMember,
    ItemMergePreview,
    ItemMergeResult,
    ItemMergeWarning,
    Scope,
    SeparationAtom,
    SeparationPair,
)

MAX_ATOMS = 200
MAX_MEMBERS_SHOWN = 10
ITEM_COMMIT_ERRORS = {
    "invalid_request",
    "song_not_found",
    "album_not_found",
    "stale_preview",
    "cycle",
    "source_not_canonical",
    "target_not_canonical",
    "group_too_large",
    "idempotency_conflict",
    "source_unavailable",
    "separation_conflict",
}
MESSAGES = {
    "different_artist": "These items are credited to different artists.",
    "different_title": "These items have different titles.",
    "group_moves": "The source is already a merged group; its members move with it.",
    "separation_conflict": "The host separated {n}. Merging overrides that separation.",
}


# --------------------------------------------------------------------------- token v2 (§8.4)


def sign_item_token(
    key: bytes, entity_type: str, source: str, target: str, version: str, sp: list[int], exp: int
) -> str:
    payload = json.dumps(
        {
            "v": 2,
            "e": entity_type,
            "s": source,
            "t": target,
            "mv": version,
            "sp": sorted(sp),
            "exp": exp,
        },
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()
    mac = hmac.new(key, b"preview|v2|" + payload, hashlib.sha256).digest()
    return f"{_b64(payload)}.{_b64(mac)}"


def read_item_token(
    key: bytes,
    token: str,
    entity_type: str,
    source: str,
    target: str,
    version: str,
    now: float | None = None,
) -> list[int] | None:
    """Pinned separation ids when MAC, shape, binding and expiry are valid, else None."""
    try:
        encoded, mac_part = token.split(".")
        payload = _unb64(encoded)
        mac = _unb64(mac_part)
    except (ValueError, binascii.Error):
        return None
    expected = hmac.new(key, b"preview|v2|" + payload, hashlib.sha256).digest()
    if not hmac.compare_digest(mac, expected):
        return None
    try:
        body = json.loads(payload)
    except ValueError:
        return None
    if not isinstance(body, dict) or set(body) != {"v", "e", "s", "t", "mv", "sp", "exp"}:
        return None
    exp, sp = body["exp"], body["sp"]
    if body["v"] != 2 or not isinstance(exp, int) or isinstance(exp, bool):
        return None
    if not isinstance(sp, list) or not all(
        isinstance(x, int) and not isinstance(x, bool) for x in sp
    ):
        return None
    current = time.time() if now is None else now
    if not current < exp <= current + TOKEN_TTL + 5:
        return None
    if (body["e"], body["s"], body["t"], body["mv"]) != (entity_type, source, target, version):
        return None
    return list(sp)


def map_item_db_error(exc: DBAPIError) -> MergeFailure | str:
    orig: Any = exc.orig
    sqlstate = getattr(orig, "sqlstate", None)
    diag = getattr(orig, "diag", None)
    message = getattr(diag, "message_primary", None)
    if sqlstate == "55P03":
        return "busy"
    if sqlstate == "MD503":
        return "not_ready"
    if message in ITEM_COMMIT_ERRORS and str(sqlstate or "").startswith("MD"):
        detail = getattr(diag, "message_detail", None)
        if not detail:
            return MergeFailure(message)
        if message == "source_unavailable":  # 16.5: details = [code, reason]
            return MergeFailure(message, [detail, item_eligibility.REASONS.get(detail, detail)])
        return MergeFailure(
            message, detail.split(",") if message == "separation_conflict" else [detail]
        )
    return "unavailable"


def _db_failure(mapped: str) -> Exception:
    if mapped == "busy":
        return Busy()
    return SearchUnavailable() if mapped == "not_ready" else Unavailable()


def key_shape_ok(key: str) -> bool:
    if is_mbid_key(key):
        return True
    if len(key) > 1100 or not key.startswith("name:"):
        return False
    try:
        value = json.loads(key[5:])
    except ValueError:
        return False
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        return False
    if len(value) == 2:
        return bool(value[0] and value[1])
    return len(value) == 3 and value[0] == "" and bool(value[1] and value[2])


def _title_of(key: str) -> str:
    if key.startswith("name:"):
        try:
            value = json.loads(key[5:])
            return str(value[1])
        except (ValueError, IndexError):
            return key
    return key


def _fold(value: str) -> str:
    return unicodedata.normalize("NFKC", value).strip().casefold()


class ItemMerge:
    def __init__(
        self,
        engine: Engine,
        token_key: Callable[[], bytes | None],
        search: IdentitySearch | None = None,
    ) -> None:
        self.engine = engine
        self.token_key = token_key
        self.search = search or IdentitySearch(engine)

    # ------------------------------------------------------------------ snapshots

    @contextmanager
    def _snapshot(self, timeout_ms: int) -> Iterator[Connection]:
        try:
            with self.engine.connect() as c, c.begin():
                c.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                c.execute(
                    text("SELECT set_config('statement_timeout', :v, true)"), {"v": str(timeout_ms)}
                )
                c.execute(text("SELECT set_config('jit', 'off', true)"))
                yield c
        except (MergeFailure, SearchUnavailable):
            raise
        except SQLAlchemyError:
            raise Unavailable from None

    @staticmethod
    def _version(c: Connection) -> int:
        return int(
            c.execute(
                text("SELECT identity_generation FROM data_generation WHERE id = 1")
            ).scalar_one_or_none()
            or 0
        )

    @staticmethod
    def _ready(c: Connection, t: str) -> tuple[bool, bool]:
        row = c.execute(
            text(
                "SELECT index_ready, projection_ready FROM entity_search_state WHERE entity_type = :t"
            ),
            {"t": t},
        ).one_or_none()
        return (bool(row[0]), bool(row[1])) if row else (False, False)

    # ------------------------------------------------------------------ groups

    @staticmethod
    def _root(c: Connection, t: str, key: str) -> str:
        r = c.execute(
            text(
                "SELECT canonical_key FROM entity_effective_map WHERE entity_type = :t AND member_key = :k"
            ),
            {"t": t, "k": key},
        ).scalar_one_or_none()
        return r or key

    @staticmethod
    def _members(c: Connection, t: str, root: str) -> list[str]:
        rows = (
            c.execute(
                text(
                    "SELECT member_key FROM entity_effective_map WHERE entity_type = :t AND canonical_key = :r "
                    "ORDER BY depth, member_key"
                ),
                {"t": t, "r": root},
            )
            .scalars()
            .all()
        )
        return list(rows) or [root]

    @staticmethod
    def _atoms(c: Connection, t: str, root: str, members: list[str], proj: bool) -> list[str]:
        """Atoms whose final row key is the group's (projection), else the member keys."""
        if not proj:
            return members
        rows = (
            c.execute(
                text(
                    "SELECT q.atom FROM (SELECT DISTINCT atom FROM entity_row_projection "
                    "WHERE entity_type = :t AND row_key = :r) q "
                    'ORDER BY q.atom COLLATE "C" LIMIT :n'
                ),
                {"t": t, "r": root, "n": MAX_ATOMS + 1},
            )
            .scalars()
            .all()
        )
        return list(rows) or members

    def _live(self, c: Connection, t: str, root: str, members: list[str], proj: bool) -> bool:
        if (
            proj
            and c.execute(
                text(
                    "SELECT EXISTS (SELECT 1 FROM entity_row_projection WHERE entity_type = :t AND row_key = :r "
                    "AND dominant_occurrences > 0)"
                ),
                {"t": t, "r": root},
            ).scalar_one()
        ):
            return True
        return bool(
            c.execute(
                text(
                    "SELECT EXISTS (SELECT 1 FROM entity_identity_index WHERE entity_type = :t AND listens > 0 "
                    "AND key = ANY(:k))"
                ),
                {"t": t, "k": members},
            ).scalar_one()
        )

    def _identity(
        self, c: Connection, t: str, key: str, atoms: list[str], members: list[str], proj: bool
    ) -> ItemMergeIdentity:
        m = c.execute(
            text(
                "SELECT canonical_label, meta_mbid::text AS meta, display_name_key FROM entity_effective_map "
                "WHERE entity_type = :t AND member_key = :k"
            ),
            {"t": t, "k": key},
        ).one_or_none()
        idx = {
            r.key: r
            for r in c.execute(
                text(
                    "SELECT key, label, labels, listens, artist_label, album_label, track_count, duration_ms, "
                    "extract(year FROM first_at AT TIME ZONE 'UTC')::int AS fy, "
                    "extract(year FROM last_at AT TIME ZONE 'UTC')::int AS ly "
                    "FROM entity_identity_index WHERE entity_type = :t AND key = ANY(:k)"
                ),
                {"t": t, "k": list({*atoms, *members, key})},
            )
        }
        holder_key = m.display_name_key if m else key
        holder = idx.get(holder_key) or idx.get(key)
        if holder is None and atoms:  # Grouped keys have no index row: use the busiest atom
            holder = idx.get(atoms[0])
        label = (m.canonical_label if m else None) or (holder.label if holder else _title_of(key))
        listens = sum(int(idx[a].listens) for a in atoms if a in idx)
        if proj:
            listens = (
                int(
                    c.execute(
                        text(
                            "SELECT coalesce(sum(dominant_occurrences), 0) FROM entity_row_projection "
                            "WHERE entity_type = :t AND row_key = :r"
                        ),
                        {"t": t, "r": key},
                    ).scalar_one()
                )
                or listens
            )
        alts: list[str] = []
        for a in [holder_key, key, *members]:
            if a in idx:
                alts.extend([idx[a].label, *(idx[a].labels or [])])
        alternates = [x for x in dict.fromkeys(alts) if x != label][:3]
        fy = [int(idx[a].fy) for a in atoms if a in idx and idx[a].fy is not None]
        ly = [int(idx[a].ly) for a in atoms if a in idx and idx[a].ly is not None]
        grouped = len(members) > 1
        shown = []
        if grouped:
            for k in members[:MAX_MEMBERS_SHOWN]:
                r = idx.get(k)
                shown.append(
                    ItemMergeMember(
                        key=k,
                        label=r.label if r else _title_of(k),
                        artists=[r.artist_label] if r and r.artist_label else [],
                    )
                )
        image = self._images(c, t, [key]).get(key, (None, "none"))
        return ItemMergeIdentity(
            key=key,
            label=label,
            kind="mbid" if is_mbid_key(key) else "name",
            mbid=key if is_mbid_key(key) else None,
            listens=listens,
            alternate_labels=alternates,
            artists=[holder.artist_label] if holder and holder.artist_label else [],
            album=holder.album_label if holder else None,
            first_year=min(fy) if fy else None,
            last_year=max(ly) if ly else None,
            track_count=holder.track_count if holder and t == "album" else None,
            duration_ms=holder.duration_ms if holder and t == "song" else None,
            group_size=len(members),
            image_url=image[0],
            members=shown,
            image_source=image[1],  # type: ignore[arg-type]
            is_canonical=True,
        )

    @staticmethod
    def _images(c: Connection, t: str, keys: list[str]) -> dict[str, tuple[str, str]]:
        """Display image per root key (contract 4.3): the group's holder/root/member artwork
        (`own`), else the primary artist's cover (`fallback`). Same resolver as the rankings."""
        kind = "track" if t == "song" else "album"
        params = {"casefold": CASEFOLD, "whitespace": WHITESPACE}
        wanted = list(dict.fromkeys(keys))
        own = resolve_artwork(c, kind, wanted, params)
        out = {k: (u, "own") for k, u in own.items()}
        if len(out) < len(wanted):
            ranked = resolve_ranked_artwork(c, kind, wanted, params)
            out.update({k: (u, "fallback") for k, u in ranked.items() if k not in out})
        return out

    # ------------------------------------------------------------------ candidates

    def candidates(
        self, t: str, source_key: str, q: str, limit: int, scope: Scope
    ) -> ItemMergeCandidatesResponse:
        if not key_shape_ok(source_key) or normalize_query(q) is None or not 1 <= limit <= 20:
            raise MergeFailure("invalid_request")
        with self._snapshot(2000) as c:
            version = self._version(c)
            index_ready, proj = self._ready(c, t)
            if not (index_ready and proj):
                raise SearchUnavailable
            root = self._root(c, t, source_key)
            if not self._live(c, t, root, self._members(c, t, root), proj):
                raise MergeFailure("not_found")
            found = self.search.search_items_in(c, t, q, limit, source_key=root, scope=scope)
            images = self._images(c, t, [h.key for h in found.items])
            items = [
                ItemMergeCandidate(
                    key=h.key,
                    label=h.label,
                    kind="mbid" if is_mbid_key(h.key) else "name",
                    mbid=h.key if is_mbid_key(h.key) else None,
                    listens=h.listens,
                    alternate_labels=list(h.aliases)[:3],
                    matched_alias=h.matched_alias,
                    match=h.match,  # type: ignore[arg-type]
                    artists=list(h.artists)[:3],
                    album=h.album,
                    first_year=h.first_year,
                    last_year=h.last_year,
                    track_count=h.track_count,
                    duration_ms=h.duration_ms,
                    group_size=h.group_size,
                    image_url=images[h.key][0] if h.key in images else None,
                )
                for h in found.items
            ]
            return ItemMergeCandidatesResponse(
                items=items,
                truncated=found.truncated,
                search_mode=found.mode,
                scope=scope,
                mapping_version=str(version),
            )

    # ------------------------------------------------------------------ validation / preview

    def _validate(self, c: Connection, t: str, source: str, target: str) -> dict[str, Any]:
        if not (key_shape_ok(source) and key_shape_ok(target)) or source == target:
            raise MergeFailure("invalid_request")
        _, proj = self._ready(c, t)
        s_root, t_root = self._root(c, t, source), self._root(c, t, target)
        s_members, t_members = self._members(c, t, s_root), self._members(c, t, t_root)
        if not (
            self._live(c, t, s_root, s_members, proj) and self._live(c, t, t_root, t_members, proj)
        ):
            raise MergeFailure("not_found")
        # 16.5 order: liveness -> cycle -> canonicality -> eligibility -> caps
        if t_root == source:
            raise MergeFailure("cycle")
        if s_root != source:
            raise MergeFailure("source_not_canonical", [s_root])
        if t_root != target:
            raise MergeFailure("target_not_canonical", [t_root])
        action = item_eligibility.batch(c, t, [source])[source]  # type: ignore[arg-type]
        if action.unavailable_code:
            raise MergeFailure(
                "source_unavailable",
                [action.unavailable_code, action.unavailable_reason or action.unavailable_code],
            )
        s_atoms = self._atoms(c, t, source, s_members, proj)
        t_atoms = self._atoms(c, t, target, t_members, proj)
        edges = c.execute(
            text("SELECT count(*) FROM entity_effective_map WHERE entity_type = :t AND depth > 0"),
            {"t": t},
        ).scalar_one()
        if (
            len(s_atoms) > MAX_ATOMS
            or len(t_atoms) > MAX_ATOMS
            or len(s_members) + len(t_members) > 100
            or edges >= 2000
        ):
            raise MergeFailure("group_too_large")
        return {
            "proj": proj,
            "s_members": s_members,
            "t_members": t_members,
            "s_atoms": s_atoms,
            "t_atoms": t_atoms,
        }

    def _atom_view(self, c: Connection, t: str, atom: str) -> SeparationAtom:
        r = c.execute(
            text(
                "SELECT label, artist_label, extract(year FROM first_at AT TIME ZONE 'UTC')::int AS y "
                "FROM entity_identity_index WHERE entity_type = :t AND key = :k"
            ),
            {"t": t, "k": atom},
        ).one_or_none()
        return SeparationAtom(
            atom=atom,
            label=r.label if r else _title_of(atom),
            artists=[r.artist_label] if r and r.artist_label else [],
            year=r.y if r else None,
        )

    def _prospect(self, t: str, source: str, target: str) -> list[int]:
        """Conflict set of the PROSPECTIVE projection (new pins applied, 16.2): the definer simulates
        the commit in a sub-transaction it always rolls back."""
        try:
            with self.engine.connect() as c, c.begin():
                c.exec_driver_sql("SET TRANSACTION READ WRITE")
                ids = c.execute(
                    text("SELECT public.entity_item_merge_prospect(:t,:s,:g)"),
                    {"t": t, "s": source, "g": target},
                ).scalar_one()
        except DBAPIError as exc:
            mapped = map_item_db_error(exc)
            if isinstance(mapped, MergeFailure):
                raise mapped from None
            raise _db_failure(mapped) from None
        except SQLAlchemyError:
            raise Unavailable from None
        if len(ids) > 200:
            raise MergeFailure("group_too_large", ["separation_conflicts"])
        return [int(x) for x in ids]

    def preview(self, t: str, source: str, target: str) -> ItemMergePreview:
        key = self.token_key()
        with self._snapshot(5000) as c:
            ctx = self._validate(c, t, source, target)
            if key is None:
                raise MergeFailure("signing_unavailable")
            version = self._version(c)
            src = self._identity(c, t, source, ctx["s_atoms"], ctx["s_members"], ctx["proj"])
            tgt = self._identity(c, t, target, ctx["t_atoms"], ctx["t_members"], ctx["proj"])
        conflict_ids = self._prospect(t, source, target)
        with self._snapshot(5000) as c:
            conflicts = list(
                c.execute(
                    text(
                        "SELECT op_id, atom_lo, atom_hi FROM entity_separation_rules "
                        "WHERE entity_type = :t AND op_id = ANY(CAST(:i AS bigint[])) ORDER BY op_id"
                    ),
                    {"t": t, "i": conflict_ids},
                )
            )
            pairs = [
                SeparationPair(
                    separation_id=int(r.op_id),
                    a=self._atom_view(c, t, r.atom_lo),
                    b=self._atom_view(c, t, r.atom_hi),
                )
                for r in conflicts
            ]
        warnings: list[ItemMergeWarning] = []
        if {_fold(a) for a in src.artists} != {_fold(a) for a in tgt.artists}:
            warnings.append(
                ItemMergeWarning(
                    code="different_artist",
                    message=MESSAGES["different_artist"],
                    severity="info",
                    separation_ids=[],
                    pairs=[],
                )
            )
        if _fold(src.label) != _fold(tgt.label):
            warnings.append(
                ItemMergeWarning(
                    code="different_title",
                    message=MESSAGES["different_title"],
                    severity="info",
                    separation_ids=[],
                    pairs=[],
                )
            )
        if src.group_size > 1:
            warnings.append(
                ItemMergeWarning(
                    code="group_moves",
                    message=MESSAGES["group_moves"],
                    severity="info",
                    separation_ids=[],
                    pairs=[],
                )
            )
        ids = [p.separation_id for p in pairs]
        if pairs:
            noun = "these two items" if len(pairs) == 1 else f"{len(pairs)} pairs of these items"
            warnings.append(
                ItemMergeWarning(
                    code="separation_conflict",
                    message=MESSAGES["separation_conflict"].format(n=noun),
                    severity="override_required",
                    separation_ids=ids,
                    pairs=pairs,
                )
            )
        exp = int(time.time()) + TOKEN_TTL
        return ItemMergePreview(
            source=src,
            target=tgt,
            mapping_version=str(version),
            impact=ItemMergeImpact(
                listens_source=src.listens,
                listens_target=tgt.listens,
                group_size_after=src.group_size + tgt.group_size,
            ),
            warnings=warnings,
            preview_token=sign_item_token(key, t, source, target, str(version), ids, exp),
            expires_in=TOKEN_TTL,
        )

    # ------------------------------------------------------------------ commit

    def commit(self, t: str, req: ItemMergeCommitRequest) -> tuple[ItemMergeResult, bool]:
        if (
            not (key_shape_ok(req.source_key) and key_shape_ok(req.target_key))
            or req.source_key == req.target_key
        ):
            raise MergeFailure("invalid_request")
        override = sorted(set(req.override_separation_ids))
        key = self.token_key()
        pinned = (
            read_item_token(
                key, req.preview_token, t, req.source_key, req.target_key, req.mapping_version
            )
            if key is not None
            else None
        )
        # 16.5: a verified token whose `sp` differs from the acknowledged set is a 400, but only
        # AFTER the locked replay lookup and the version check, so the definer decides
        matches = pinned is None or sorted(pinned) == override
        try:
            with self.engine.connect() as c, c.begin():
                c.exec_driver_sql("SET TRANSACTION READ WRITE")
                row = (
                    c.execute(
                        text(
                            "SELECT * FROM public.entity_item_merge_commit(:t,:s,:g,:i,:v,:ok,:nf,:imf,CAST(:o AS bigint[]),:om)"
                        ),
                        {
                            "t": t,
                            "s": req.source_key,
                            "g": req.target_key,
                            "i": req.idempotency_key,
                            "v": int(req.mapping_version),
                            "ok": pinned is not None,
                            "nf": req.display_name_from,
                            "imf": req.display_image_from,
                            "o": override,
                            "om": matches,
                        },
                    )
                    .mappings()
                    .one()
                )
        except DBAPIError as exc:
            mapped = map_item_db_error(exc)
            if isinstance(mapped, MergeFailure):
                raise mapped from None
            raise _db_failure(mapped) from None
        except SQLAlchemyError:
            raise Unavailable from None
        result = ItemMergeResult(
            operation_id=int(row["operation_id"]),
            source_key=row["source_key"],
            target_key=row["target_key"],
            canonical_key=row["canonical_key"],
            mapping_version=str(row["mapping_version"]),
            replayed=bool(row["replayed"]),
            status=row["status"],
            display_name_from=row["display_name_from"],
            display_image_from=row["display_image_from"],
            display_name_key=row["display_name_key"],
            display_image_key=row["display_image_key"],
            entity_type=row["entity_type"],
            overridden_separation_ids=[int(x) for x in row["overridden_separation_ids"]],
        )
        return result, not result.replayed
