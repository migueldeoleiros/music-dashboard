"""Artist merge use cases: candidate search, preview, signed preview token, commit.

Contract entity-merge.md §3.3, §4, §11, §12. Candidate search and preview are read-only
snapshots (REPEATABLE READ READ ONLY, no row locks). Commit calls the SECURITY DEFINER function
`public.entity_merge_commit` as the API role; the function re-validates everything under the
`data_generation` row lock. This module never writes anything itself.
"""
# ruff: noqa: E501

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import time
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from music_dashboard.application.identity_search import (
    IdentitySearch,
    SearchUnavailable,
    normalize_query,
)
from music_dashboard.domain.identity_keys import is_mbid_key, valid_artist_key
from music_dashboard.infrastructure.artwork.store import artwork_dir, public_url
from music_dashboard.infrastructure.artwork.urls import validate_image_url
from music_dashboard.infrastructure.persistence.artwork_resolver import resolve_artwork
from music_dashboard.infrastructure.persistence.statistics_queries import CASEFOLD, WHITESPACE
from music_dashboard.presentation.api.schemas.merge import (
    GenreRef,
    MergeCandidate,
    MergeCandidatesResponse,
    MergeCommitRequest,
    MergeIdentity,
    MergeImpact,
    MergeMember,
    MergePreview,
    MergeResult,
)

ARTIST = "artist"
TOKEN_TTL = 600
MAX_GROUP = 500
MAX_EDGES = 5000
MAX_MEMBERS_SHOWN = 10
IMAGE_KEYS_PER_IDENTITY = 12
UNSUPPORTED_COUNTRIES = {"XW", "XE"}
COMMIT_ERRORS = {
    "invalid_request",
    "artist_not_found",
    "stale_preview",
    "cycle",
    "source_not_canonical",
    "target_not_canonical",
    "group_too_large",
    "idempotency_conflict",
}


class MergeFailure(Exception):
    """A typed, contract-level failure (the route maps `code` to status/message)."""

    def __init__(self, code: str, details: Sequence[str] = ()) -> None:
        super().__init__(code)
        self.code = code
        self.details = list(details)


# --------------------------------------------------------------------------- preview token (§11.2)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def derive_token_key(signing_key: bytes) -> bytes:
    """Distinct label: a preview token can never be (or be mistaken for) a session MAC."""
    return hmac.new(signing_key, b"music-editor-preview-token|v1", hashlib.sha256).digest()


def sign_preview_token(key: bytes, source: str, target: str, version: str, exp: int) -> str:
    payload = json.dumps(
        {"v": 1, "s": source, "t": target, "mv": version, "exp": exp},
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()
    mac = hmac.new(key, b"preview|v1|" + payload, hashlib.sha256).digest()
    return f"{_b64(payload)}.{_b64(mac)}"


def verify_preview_token(
    key: bytes, token: str, source: str, target: str, version: str, now: float | None = None
) -> bool:
    """Constant-time MAC check, then exact (source, target, version) and expiry."""
    try:
        encoded, mac_part = token.split(".")
        payload = _unb64(encoded)
        mac = _unb64(mac_part)
    except (ValueError, binascii.Error):
        return False
    expected = hmac.new(key, b"preview|v1|" + payload, hashlib.sha256).digest()
    if not hmac.compare_digest(mac, expected):
        return False
    try:
        body = json.loads(payload)
    except ValueError:
        return False
    if not isinstance(body, dict) or set(body) != {"v", "s", "t", "mv", "exp"}:
        return False
    exp = body["exp"]
    if body["v"] != 1 or not isinstance(exp, int) or isinstance(exp, bool):
        return False
    current = time.time() if now is None else now
    if not current < exp <= current + TOKEN_TTL + 5:
        return False
    return bool(body["s"] == source and body["t"] == target and body["mv"] == version)


# --------------------------------------------------------------------------- error mapping


def map_db_error(exc: DBAPIError) -> MergeFailure | str:
    """Contract code carried as the exception MESSAGE of the SQL function (DETAIL = root key).

    Returns a MergeFailure for known codes, else "busy" (lock_timeout, 55P03) or "unavailable"."""
    orig: Any = exc.orig
    sqlstate = getattr(orig, "sqlstate", None)
    diag = getattr(orig, "diag", None)
    message = getattr(diag, "message_primary", None)
    if sqlstate == "55P03":
        return "busy"
    if message in COMMIT_ERRORS and str(sqlstate or "").startswith("MD"):
        detail = getattr(diag, "message_detail", None)
        return MergeFailure(message, [detail] if detail else [])
    return "unavailable"


class Busy(Exception):
    """lock_timeout while waiting for the generation row (known-not-committed)."""


class Unavailable(Exception):
    """Ambiguous infrastructure failure."""


# --------------------------------------------------------------------------- read models


@dataclass
class Ident:
    key: str
    label: str
    kind: str
    mbid: str | None
    listens: int
    alternate_labels: list[str]
    first_year: int | None
    last_year: int | None
    group_size: int
    members: list[tuple[str, str]]  # (key, label), root first
    member_keys: list[str]
    meta_mbid: str | None
    image_keys: list[str]
    country: str | None = None
    genres: list[str] = field(default_factory=list)
    genre_refs: list[GenreRef] = field(default_factory=list)
    sample_albums: list[str] = field(default_factory=list)
    image_url: str | None = None
    image_source: str = "none"


_FOLD_SQL = """coalesce((SELECT string_agg(coalesce(CAST(:casefold AS jsonb)->>ch, ch), ''
   ORDER BY ord) FROM regexp_split_to_table(btrim(normalize({col}, NFKC), :whitespace), '')
   WITH ORDINALITY AS chars(ch, ord)), '')"""
_NAME_UNIVERSE = (
    "SELECT artist_name AS name FROM listen_artists WHERE artist_mbid IS NULL "
    "UNION SELECT artist_name FROM listens"
)
_FOLD_PARAMS = {"casefold": CASEFOLD, "whitespace": WHITESPACE}


def _uuids(keys: Sequence[str]) -> list[str]:
    return [k for k in keys if is_mbid_key(k)]


def _names(keys: Sequence[str]) -> list[str]:
    return [k[5:] for k in keys if k.startswith("name:")]


def _label_of(key: str) -> str:
    return key[5:] if key.startswith("name:") else key


class ArtistMerge:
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
        value = c.execute(
            text("SELECT identity_generation FROM data_generation WHERE id = 1")
        ).scalar_one_or_none()
        return int(value or 0)

    @staticmethod
    def _group(c: Connection, key: str) -> tuple[str, list[str]]:
        root = c.execute(
            text(
                "SELECT canonical_key FROM entity_effective_map WHERE entity_type = 'artist' AND member_key = :k"
            ),
            {"k": key},
        ).scalar_one_or_none()
        if root is None:
            return key, [key]
        members = (
            c.execute(
                text(
                    "SELECT member_key FROM entity_effective_map WHERE entity_type = 'artist' "
                    "AND canonical_key = :r ORDER BY depth, member_key"
                ),
                {"r": root},
            )
            .scalars()
            .all()
        )
        return root, list(members)

    @staticmethod
    def _index_ready(c: Connection) -> bool:
        return bool(
            c.execute(
                text("SELECT index_ready FROM entity_search_state WHERE entity_type = 'artist'")
            ).scalar_one_or_none()
        )

    def _live(self, c: Connection, members: list[str], ready: bool) -> bool:
        """Some member key has raw listens (index when ready, else keyed probes on raw tables)."""
        if ready:
            return bool(
                c.execute(
                    text(
                        "SELECT EXISTS (SELECT 1 FROM entity_identity_index WHERE entity_type = 'artist' "
                        "AND listens > 0 AND key = ANY(:k))"
                    ),
                    {"k": members},
                ).scalar_one()
            )
        mbids = _uuids(members)
        if (
            mbids
            and c.execute(
                text(
                    "SELECT EXISTS (SELECT 1 FROM listen_artists WHERE artist_mbid = ANY(CAST(:m AS uuid[])))"
                ),
                {"m": mbids},
            ).scalar_one()
        ):
            return True
        names = [m for m in members if m.startswith("name:")]
        if not names:
            return False
        sql = (
            f"SELECT EXISTS (SELECT 1 FROM ({_NAME_UNIVERSE}) n WHERE 'name:' || "
            f"{_FOLD_SQL.format(col='n.name')} = ANY(:keys))"
        )
        return bool(c.execute(text(sql), {"keys": names, **_FOLD_PARAMS}).scalar_one())

    def _require_live(self, c: Connection, key: str, ready: bool) -> tuple[str, list[str]]:
        root, members = self._group(c, key)
        if not self._live(c, members, ready):
            raise MergeFailure("artist_not_found")
        return root, members

    # ------------------------------------------------------------------ identities

    def _identities(
        self, c: Connection, roots: list[str], *, fallback_images: bool, name_samples: bool
    ) -> dict[str, Ident]:
        if not roots:
            return {}
        grouped: dict[str, list[Any]] = defaultdict(list)
        for r in c.execute(
            text(
                "SELECT canonical_key, member_key, canonical_label, meta_mbid::text AS meta, depth, "
                "display_image_key FROM entity_effective_map WHERE entity_type = 'artist' "
                "AND canonical_key = ANY(:r) ORDER BY canonical_key, depth, member_key"
            ),
            {"r": roots},
        ):
            grouped[r.canonical_key].append(r)
        all_keys = sorted(
            {r for r in roots} | {m.member_key for rows in grouped.values() for m in rows}
        )
        index = {
            r.key: r
            for r in c.execute(
                text(
                    "SELECT key, kind, mbid::text AS mbid, label, labels, listens, "
                    "extract(year FROM first_at AT TIME ZONE 'UTC')::int AS fy, "
                    "extract(year FROM last_at AT TIME ZONE 'UTC')::int AS ly "
                    "FROM entity_identity_index WHERE entity_type = 'artist' AND key = ANY(:k)"
                ),
                {"k": all_keys},
            )
        }
        out: dict[str, Ident] = {}
        for root in roots:
            rows = grouped.get(root, [])
            member_keys = [m.member_key for m in rows] or [root]
            if root in member_keys:  # root first, others by depth then key
                member_keys.remove(root)
            member_keys.insert(0, root)
            canonical = rows[0].canonical_label if rows else None
            root_idx = index.get(root)
            label = canonical or (root_idx.label if root_idx else _label_of(root))
            holder = rows[0].display_image_key if rows else root
            meta = rows[0].meta if rows else (root if is_mbid_key(root) else None)
            labels: list[str] = []
            for key in [holder, root, *member_keys]:
                src = index.get(key)
                if src is not None:
                    labels.extend([src.label, *(src.labels or [])])
            alternates = [x for x in dict.fromkeys(labels) if x != label][:3]
            years_f = [index[k].fy for k in member_keys if k in index and index[k].fy is not None]
            years_l = [index[k].ly for k in member_keys if k in index and index[k].ly is not None]
            grouped_members = len(rows) > 1 or (len(rows) == 1 and rows[0].member_key != root)
            out[root] = Ident(
                key=root,
                label=label,
                kind="mbid" if is_mbid_key(root) else "name",
                mbid=root if is_mbid_key(root) else None,
                listens=sum(int(index[k].listens) for k in member_keys if k in index),
                alternate_labels=alternates,
                first_year=min(years_f) if years_f else None,
                last_year=max(years_l) if years_l else None,
                group_size=len(member_keys),
                members=(
                    [
                        (k, index[k].label if k in index else _label_of(k))
                        for k in member_keys[:MAX_MEMBERS_SHOWN]
                    ]
                    if grouped_members
                    else []
                ),
                member_keys=member_keys,
                meta_mbid=meta,
                image_keys=list(dict.fromkeys([holder, root, *member_keys]))[
                    :IMAGE_KEYS_PER_IDENTITY
                ],
            )
        self._metadata(c, list(out.values()), name_samples)
        self._images(c, list(out.values()), fallback_images)
        return out

    def _metadata(self, c: Connection, idents: list[Ident], name_samples: bool) -> None:
        metas = sorted({i.meta_mbid for i in idents if i.meta_mbid})
        countries: dict[str, str] = {}
        genres: dict[str, list[GenreRef]] = defaultdict(list)
        if metas:
            for r in c.execute(
                text(
                    "SELECT artist_mbid::text AS m, country_code FROM artist_countries WHERE artist_mbid = ANY(CAST(:m AS uuid[]))"
                ),
                {"m": metas},
            ):
                if r.country_code not in UNSUPPORTED_COUNTRIES:
                    countries[r.m] = r.country_code
            for r in c.execute(
                text(
                    "SELECT e.entity_mbid::text AS m, g.genre_mbid::text AS gid, g.name "
                    "FROM entity_genres e "
                    "JOIN genres g ON g.genre_mbid = e.genre_mbid "
                    "WHERE e.entity_type = 'artist' AND e.votes > 0 "
                    "AND e.entity_mbid = ANY(CAST(:m AS uuid[])) "
                    "ORDER BY e.entity_mbid, e.votes DESC, g.name"
                ),
                {"m": metas},
            ):
                if len(genres[r.m]) < 3:
                    genres[r.m].append(GenreRef(key=r.gid, label=r.name))
        for ident in idents:
            if ident.meta_mbid:
                ident.country = countries.get(ident.meta_mbid)
                ident.genre_refs = genres.get(ident.meta_mbid, [])
                ident.genres = [g.label for g in ident.genre_refs]
            ident.sample_albums = self._sample_albums(c, ident, name_samples)

    @staticmethod
    def _sample_albums(c: Connection, ident: Ident, with_names: bool) -> list[str]:
        mbids = _uuids(ident.member_keys)
        names: list[str] = []
        if with_names:  # raw credit strings of the member name keys (no index: bounded by timeout)
            names = [lbl for k, lbl in ident.members if k.startswith("name:")]
            if not ident.members and ident.key.startswith("name:"):
                names = [ident.label, *ident.alternate_labels]
        if not mbids and not names:
            return []
        sql = """
SELECT l.release_name FROM listens l WHERE l.id IN (
  SELECT listen_id FROM listen_artists WHERE artist_mbid = ANY(CAST(:m AS uuid[]))
  UNION SELECT listen_id FROM listen_artists WHERE artist_mbid IS NULL AND artist_name = ANY(:n))
  AND nullif(btrim(l.release_name), '') IS NOT NULL
GROUP BY l.release_name ORDER BY count(*) DESC, l.release_name LIMIT 2"""
        try:
            with c.begin_nested():
                return list(c.execute(text(sql), {"m": mbids, "n": names}).scalars().all())
        except SQLAlchemyError:
            return []  # bounded lookup: may be empty when it fails the budget (contract §11.7)

    @staticmethod
    def _own_images(c: Connection, keys: list[str]) -> dict[str, str]:
        found: dict[str, str] = {}
        for sql, batch in (
            (
                "SELECT entity_mbid::text, image_url FROM artwork WHERE entity_type = 'artist' "
                "AND status = 'resolved' AND entity_mbid = ANY(CAST(:k AS uuid[]))",
                _uuids(keys),
            ),
            (
                "SELECT name_key, image_url FROM artwork_name WHERE entity_type = 'artist' "
                "AND status = 'resolved' AND name_key = ANY(:k)",
                [k for k in keys if k.startswith("name:")],
            ),
        ):
            if batch:
                for key, url in c.execute(text(sql), {"k": batch}):
                    if valid := validate_image_url(url):
                        found[key] = public_url(artwork_dir(), valid)
        return found

    def _images(self, c: Connection, idents: list[Ident], fallback: bool) -> None:
        """Effective image: holder's own artwork, then root/members' own (display only), then the
        existing album-cover fallback (preview only: it scans the artist's listens)."""
        own = self._own_images(c, sorted({k for i in idents for k in i.image_keys}))
        missing: list[Ident] = []
        for ident in idents:
            hit = next((k for k in ident.image_keys if k in own), None)
            if hit is not None:
                ident.image_url, ident.image_source = own[hit], "own"
            else:
                missing.append(ident)
        if fallback and missing:
            found = resolve_artwork(
                c, "artist", sorted({k for i in missing for k in i.image_keys}), dict(_FOLD_PARAMS)
            )
            for ident in missing:
                hit = next((k for k in ident.image_keys if k in found), None)
                if hit is not None:
                    ident.image_url, ident.image_source = found[hit], "fallback"

    # ------------------------------------------------------------------ candidates

    def candidates(self, source_key: str, q: str, limit: int) -> MergeCandidatesResponse:
        if not valid_artist_key(source_key) or normalize_query(q) is None or not 1 <= limit <= 20:
            raise MergeFailure("invalid_request")
        with self._snapshot(2000) as c:
            version = self._version(c)
            # The source must exist; the search itself only needs the (ready) index.
            result_mode = None
            root, members = self._group(c, source_key)
            ready = self._index_ready(c)
            if not self._live(c, members, ready):
                raise MergeFailure("artist_not_found")
            found = self.search.search_in(c, ARTIST, q, limit, exclude_group=root)
            result_mode = found.mode
            idents = self._identities(
                c, [h.key for h in found.items], fallback_images=False, name_samples=False
            )
            items = []
            for hit in found.items:
                i = idents[hit.key]
                items.append(
                    MergeCandidate(
                        key=i.key,
                        label=i.label,
                        kind=i.kind,  # type: ignore[arg-type]
                        mbid=i.mbid,
                        listens=i.listens,
                        alternate_labels=i.alternate_labels,
                        matched_alias=hit.matched_alias,
                        match=hit.match,  # type: ignore[arg-type]
                        country=i.country,
                        genres=i.genres,
                        genre_refs=i.genre_refs,
                        sample_albums=i.sample_albums,
                        first_year=i.first_year,
                        last_year=i.last_year,
                        group_size=i.group_size,
                        image_url=i.image_url,
                    )
                )
            return MergeCandidatesResponse(
                items=items,
                truncated=found.truncated,
                search_mode=result_mode,
                mapping_version=str(version),
            )

    # ------------------------------------------------------------------ preview

    @staticmethod
    def _dto(i: Ident) -> MergeIdentity:
        return MergeIdentity(
            key=i.key,
            label=i.label,
            kind=i.kind,  # type: ignore[arg-type]
            mbid=i.mbid,
            listens=i.listens,
            alternate_labels=i.alternate_labels,
            country=i.country,
            genres=i.genres,
            genre_refs=i.genre_refs,
            sample_albums=i.sample_albums,
            first_year=i.first_year,
            last_year=i.last_year,
            group_size=i.group_size,
            image_url=i.image_url,
            members=[MergeMember(key=k, label=lbl) for k, lbl in i.members],
            image_source=i.image_source,  # type: ignore[arg-type]
            is_canonical=True,
        )

    def validate(self, c: Connection, source: str, target: str) -> tuple[int, list[str], list[str]]:
        """§3.3 minus auth/idempotency/token. Returns (version, source members, target members)."""
        if not (valid_artist_key(source) and valid_artist_key(target)) or source == target:
            raise MergeFailure("invalid_request")
        ready = self._index_ready(c)
        s_root, s_members = self._require_live(c, source, ready)
        t_root, t_members = self._require_live(c, target, ready)
        if t_root == source:
            raise MergeFailure("cycle")
        if s_root != source:
            raise MergeFailure("source_not_canonical", [s_root])
        if t_root != target:
            raise MergeFailure("target_not_canonical", [t_root])
        edges = c.execute(
            text(
                "SELECT count(*) FROM entity_effective_map WHERE entity_type = 'artist' AND depth > 0"
            )
        ).scalar_one()
        if len(s_members) + len(t_members) > MAX_GROUP or edges >= MAX_EDGES:
            raise MergeFailure("group_too_large")
        return self._version(c), s_members, t_members

    @staticmethod
    def _impact(c: Connection, s_members: list[str], t_members: list[str]) -> tuple[int, int, int]:
        s_names, t_names = _names(s_members), _names(t_members)
        names = sorted({*s_names, *t_names})
        if names:
            nm = (
                f"SELECT name, f FROM (SELECT n.name, {_FOLD_SQL.format(col='n.name')} AS f "
                f"FROM ({_NAME_UNIVERSE}) n) x WHERE f = ANY(:names)"
            )
        else:
            nm = "SELECT NULL::text AS name, NULL::text AS f WHERE false"

        def side(m: str, n: str) -> str:
            return f"""
 SELECT listen_id AS id FROM listen_artists WHERE artist_mbid = ANY(CAST(:{m} AS uuid[]))
 UNION SELECT a.listen_id FROM listen_artists a JOIN nm ON nm.name = a.artist_name
        WHERE a.artist_mbid IS NULL AND nm.f = ANY(:{n})
 UNION SELECT l.id FROM listens l JOIN nm ON nm.name = l.artist_name
        WHERE nm.f = ANY(:{n}) AND NOT EXISTS (SELECT 1 FROM listen_artists a WHERE a.listen_id = l.id)"""

        sql = f"""WITH nm AS MATERIALIZED ({nm}), s AS ({side("sm", "sn")}), t AS ({side("tm", "tn")})
 SELECT (SELECT count(*) FROM s) AS ls, (SELECT count(*) FROM t) AS lt,
        (SELECT count(*) FROM s JOIN t USING (id)) AS lb"""
        row = c.execute(
            text(sql),
            {
                "sm": _uuids(s_members),
                "tm": _uuids(t_members),
                "sn": s_names,
                "tn": t_names,
                "names": names,
                **_FOLD_PARAMS,
            },
        ).one()
        return int(row.ls), int(row.lt), int(row.lb)

    def preview(self, source: str, target: str) -> MergePreview:
        key = self.token_key()
        with self._snapshot(5000) as c:
            version, s_members, t_members = self.validate(c, source, target)
            if key is None:
                raise MergeFailure("signing_unavailable")
            idents = self._identities(c, [source, target], fallback_images=True, name_samples=True)
            ls, lt, lb = self._impact(c, s_members, t_members)
        exp = int(time.time()) + TOKEN_TTL
        return MergePreview(
            source=self._dto(idents[source]),
            target=self._dto(idents[target]),
            mapping_version=str(version),
            impact=MergeImpact(
                listens_source=ls,
                listens_target=lt,
                listens_with_both=lb,
                group_size_after=len(s_members) + len(t_members),
            ),
            warnings=[],
            preview_token=sign_preview_token(key, source, target, str(version), exp),
            expires_in=TOKEN_TTL,
        )

    # ------------------------------------------------------------------ commit

    def commit(self, req: MergeCommitRequest) -> tuple[MergeResult, bool]:
        """Returns (result, created). Raises MergeFailure / Busy / Unavailable."""
        if (
            not (valid_artist_key(req.source_key) and valid_artist_key(req.target_key))
            or req.source_key == req.target_key
        ):
            raise MergeFailure("invalid_request")
        key = self.token_key()
        token_ok = key is not None and verify_preview_token(
            key, req.preview_token, req.source_key, req.target_key, req.mapping_version
        )
        try:
            # Isolated connection/transaction; SET TRANSACTION must be the first statement
            # (the API role is read-only by default; mirrors routes/refresh.py).
            with self.engine.connect() as c, c.begin():
                c.exec_driver_sql("SET TRANSACTION READ WRITE")
                row = (
                    c.execute(
                        text(
                            "SELECT * FROM public.entity_merge_commit(:s, :t, :i, :v, :ok, :nf, :imf)"
                        ),
                        {
                            "s": req.source_key,
                            "t": req.target_key,
                            "i": req.idempotency_key,
                            "v": int(req.mapping_version),
                            "ok": token_ok,
                            "nf": req.display_name_from,
                            "imf": req.display_image_from,
                        },
                    )
                    .mappings()
                    .one()
                )
        except DBAPIError as exc:
            mapped = map_db_error(exc)
            if isinstance(mapped, MergeFailure):
                raise mapped from None
            raise (Busy() if mapped == "busy" else Unavailable()) from None
        except SQLAlchemyError:
            raise Unavailable from None
        result = MergeResult(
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
        )
        return result, not result.replayed
