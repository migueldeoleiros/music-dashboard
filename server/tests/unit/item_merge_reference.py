"""Pure-Python reference for song/album merge semantics.

Implements contracts/entity-merge-songs-albums.md §5.1-5.4 as amended by §16.1:
partition rule (ID vs KEY mode, pins P, separations S, all-members veto), per-listen-occurrence
projection (A1/A2 item stage, Grouped-key encoding regardless of pool size, manual map M applied
last, dormant pinned Grouped endpoints) and the manual merge forest (§4).

A SQL implementation is expected to equal this module on every input.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

Mode = Literal["id", "key"]
POOL = "<pool>"  # default pooled-component label in KEY mode (the Grouped key has no anchor atom)


def is_idless(atom: str) -> bool:
    """Id-less atoms are Pair keys ``name:[artist,title]``; everything else is an id."""
    return atom.startswith("name:")


def _vetoed(x: str, comp: Iterable[str], separations: set[frozenset[str]]) -> bool:
    return any(frozenset((x, y)) in separations for y in comp)


def partition(
    atoms: Sequence[tuple[str, int]],
    separations: set[frozenset[str]],
    pinned: set[str],
    mode: Mode,
    pool_key: str = POOL,
) -> dict[str, str]:
    """Partition rule §5.2 / §16.1 for the candidate atoms of ONE automatic cluster/bucket.

    ``atoms``: (atom, plays) with plays = legacy pooled plays of that tier (duplicates summed).
    Returns ``atom -> canonical``.

    Order key: ``(atom not in P, -plays, atom)``; every candidate is tested against ALL members
    of the component (including earlier joiners).

    ID mode (A1, ``grouped_albums``): the anchor is the first *id* in order (id-less Pair atoms are
    joiners only); other pinned atoms and vetoed atoms are singles (canonical = themselves);
    everything else maps to the anchor.

    KEY mode (id-less pools): pinned atoms and vetoed atoms are removed before pooling and keep
    their own Pair key. The pooled component maps to ``pool_key`` (Grouped key) whatever its size
    (Phase 2 parity), except when separation vetoes left a one-member pool: that member keeps its
    Pair key (V8; §5.3 "otherwise keeps the legacy Pair key").
    """
    plays: dict[str, int] = {}
    for atom, n in atoms:
        plays[atom] = plays.get(atom, 0) + n
    order = sorted(plays, key=lambda a: (a not in pinned, -plays[a], a))
    out: dict[str, str] = {}
    if not order:
        return out
    if mode == "id":
        anchor = next((a for a in order if not is_idless(a)), order[0])
        comp = [anchor]
        out[anchor] = anchor
        for x in order:
            if x == anchor:
                continue
            if x in pinned or _vetoed(x, comp, separations):
                out[x] = x
            else:
                comp.append(x)
                out[x] = anchor
        return out
    pool: list[str] = []
    any_veto = False
    for x in order:
        if x in pinned:
            out[x] = x
        elif _vetoed(x, pool, separations):
            any_veto = True
            out[x] = x
        else:
            pool.append(x)
    collapse = any_veto and len(pool) == 1
    for x in pool:
        out[x] = x if collapse else pool_key
    return out


def grouped_key(title: str, canonical_artist: str) -> str:
    """3-element Grouped key ``name:["",title fold,canonical artist key]`` (compact JSON)."""
    return "name:" + json.dumps(["", title, canonical_artist], separators=(",", ":"))


def song_idless_pool(
    buckets: Sequence[tuple[str, int]],
    artist_map: Mapping[str, str],
    separations: set[frozenset[str]],
    pinned: set[str],
) -> dict[str, str]:
    """A2 for id-less songs: ``atom -> K_auto`` (Pair or Grouped key).

    ``artist_map`` maps ``name:<artist fold>`` -> canonical artist key R. An atom's artist is
    pooled when it is mapped, or when it already equals a canonical target (fixture convention:
    compared case-insensitively, since vectors write R upper-case and the fold lower-case).
    Pools are keyed by (title, R); each pool goes through KEY-mode ``partition``.
    """
    targets = {r.lower(): r for r in artist_map.values()}
    pools: dict[tuple[str, str], list[tuple[str, int]]] = {}
    out: dict[str, str] = {}
    for atom, n in buckets:
        artist, title = json.loads(atom[len("name:") :])
        root = artist_map.get(f"name:{artist}") or targets.get(artist)
        if root is None:
            out[atom] = atom
        else:
            pools.setdefault((title, root), []).append((atom, n))
    for (title, root), members in pools.items():
        out.update(partition(members, separations, pinned, "key", grouped_key(title, root)))
    return out


@dataclass(frozen=True)
class Listen:
    """One listen occurrence: its atom and the legacy tier (cluster/bucket) Phase 2 put it in."""

    atom: str
    tier: str | None = None  # None: not part of any automatic cluster (identity)


@dataclass(frozen=True)
class Tier:
    """Legacy automatic cluster/bucket: ``mode`` and (KEY mode) the Grouped key it resolved to."""

    mode: Mode
    pool_key: str = POOL


def project(
    listens: Sequence[Listen],
    tiers: Mapping[str, Tier],
    separations: set[frozenset[str]],
    pinned: set[str],
    manual: Mapping[str, str] | None = None,
) -> list[str]:
    """Whole pipeline §5.1/§16.1, per listen occurrence. Returns the final key per listen.

    (a) the legacy tier is given by ``Listen.tier``; (b) per tier, plays = occurrences of each atom
    in that tier and ``partition`` yields K_auto (the same atom in two tiers is partitioned
    independently, V16); (c) ``final = M.get(K_auto, K_auto)`` (M one-hop to root). Manual entries
    whose key is emitted by no occurrence are dormant (never applied, never errors, V18).
    With empty S, P the item stage equals Phase 2 (identity on the legacy key).
    """
    manual = manual or {}
    counts: dict[str, dict[str, int]] = {}
    for li in listens:
        if li.tier is not None:
            t = counts.setdefault(li.tier, {})
            t[li.atom] = t.get(li.atom, 0) + 1
    parts = {
        name: partition(
            list(c.items()), separations, pinned, tiers[name].mode, tiers[name].pool_key
        )
        for name, c in counts.items()
    }
    result: list[str] = []
    for li in listens:
        key = li.atom if li.tier is None else parts[li.tier][li.atom]
        result.append(manual.get(key, key))
    return result


# ---------------------------------------------------------------- manual merge forest (§4)


class MergeError(Exception):
    """Contract error: ``code`` is the 409/400 code, ``details`` its details list."""

    def __init__(self, code: str, details: Sequence[str] = ()) -> None:
        super().__init__(code, list(details))
        self.code = code
        self.details = list(details)


@dataclass
class Op:
    op: int
    source: str
    target: str
    name_from: str = "target"
    override_ids: tuple[int, ...] = ()
    active: bool = True


@dataclass
class ManualGraph:
    """Active manual merge ops as a forest, with separation acknowledgement and display holders."""

    atoms_of_row: dict[str, list[str]] = field(default_factory=dict)
    separations: dict[int, frozenset[str]] = field(default_factory=dict)
    ops: list[Op] = field(default_factory=list)

    def _edges(self) -> dict[str, tuple[str, int]]:
        return {o.source: (o.target, o.op) for o in self.ops if o.active}

    def root(self, row: str) -> str:
        edges = self._edges()
        while row in edges:
            row = edges[row][0]
        return row

    def rows(self) -> set[str]:
        rows = set(self.atoms_of_row)
        for o in self.ops:
            rows.update((o.source, o.target))
        return rows

    def effective(self) -> dict[str, str]:
        """Effective map: every known row -> its root (one hop)."""
        return {r: self.root(r) for r in self.rows()}

    def group_atoms(self, root: str) -> set[str]:
        out: set[str] = set()
        for r, rt in self.effective().items():
            if rt == root:
                out.update(self.atoms_of_row.get(r, ()))
        return out

    def conflicts(self, source: str, target: str) -> list[int]:
        """Active separations with both atoms inside the prospective group (§16.2)."""
        atoms = self.group_atoms(self.root(source)) | self.group_atoms(self.root(target))
        return sorted(i for i, pair in self.separations.items() if pair <= atoms)

    def merge(
        self,
        source: str,
        target: str,
        override_ids: Iterable[int] = (),
        name_from: str = "target",
    ) -> int:
        if source == target:
            raise MergeError("invalid_request")
        if self.root(target) == source:
            raise MergeError("cycle")
        if self.root(source) != source:
            raise MergeError("source_not_canonical", [self.root(source)])
        if self.root(target) != target:
            raise MergeError("target_not_canonical", [self.root(target)])
        ack = set(override_ids)
        missing = [i for i in self.conflicts(source, target) if i not in ack]
        if missing:
            raise MergeError("separation_conflict", [str(i) for i in missing])
        op = Op(len(self.ops) + 1, source, target, name_from, tuple(sorted(ack)))
        self.ops.append(op)
        return op.op

    def undo(self, op_id: int) -> None:
        """Deactivate one op; the rest (and all separations) are untouched."""
        for o in self.ops:
            if o.op == op_id:
                o.active = False

    def display_name_keys(self) -> dict[str, str]:
        """root -> display_name_key, replaying active ops in order (§4.3)."""
        parent: dict[str, str] = {}
        holder: dict[str, str] = {}

        def find(x: str) -> str:
            while x in parent:
                x = parent[x]
            return x

        for o in (o for o in self.ops if o.active):
            sr, tr = find(o.source), find(o.target)
            holder.setdefault(sr, sr)
            holder.setdefault(tr, tr)
            holder[tr] = holder[sr] if o.name_from == "source" else holder[tr]
            parent[sr] = tr
        return {r: holder.get(r, r) for r in {find(x) for x in self.rows()}}

    def ops_on_path(self, a: str, b: str) -> list[int]:
        """Active merge ops on the forest path between two row keys (``--undo-conflicting``)."""
        edges = self._edges()

        def chain(x: str) -> list[tuple[str, int | None]]:
            out: list[tuple[str, int | None]] = []
            cur: str | None = x
            while cur is not None:
                nxt = edges.get(cur)
                out.append((cur, nxt[1] if nxt else None))
                cur = nxt[0] if nxt else None
            return out

        ca, cb = chain(a), chain(b)
        common = {r for r, _ in ca} & {r for r, _ in cb}
        if not common:
            return []
        ops: list[int] = []
        for ch in (ca, cb):
            for row, op in ch:
                if row in common:
                    break
                if op is not None:
                    ops.append(op)
        return sorted(ops)
