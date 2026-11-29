"""Vectors + property tests for the song/album merge reference (contract §5.1-5.4, §16.1)."""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

import pytest
from item_merge_reference import (
    Listen,
    ManualGraph,
    MergeError,
    Tier,
    grouped_key,
    partition,
    project,
    song_idless_pool,
)

VECTORS_PATH = (
    Path(__file__).resolve().parents[3]
    / "contracts/fixtures/entity-merge-songs-albums/semantics_vectors.json"
)
VECTORS: list[dict[str, Any]] = json.loads(VECTORS_PATH.read_text())["vectors"]


def _seps(raw: list[list[str]]) -> set[frozenset[str]]:
    return {frozenset(p) for p in raw}


def _graph(v: dict[str, Any]) -> ManualGraph:
    g = ManualGraph(
        atoms_of_row={k: list(a) for k, a in v.get("atoms_of_row", {}).items()},
        separations={s["id"]: frozenset(s["pair"]) for s in v.get("separations", [])},
    )
    return g


def _run_ops(g: ManualGraph, v: dict[str, Any]) -> dict[int, int]:
    ids: dict[int, int] = {}
    for o in v["ops"]:
        ids[o["op"]] = g.merge(
            o["source"], o["target"], o.get("override_ids", []), o.get("name_from", "target")
        )
    return ids


def _by_kind(kind: str) -> list[Any]:
    return [pytest.param(v, id=v["id"]) for v in VECTORS if v["kind"] == kind]


def test_vectors_cover_v1_to_v19() -> None:
    assert [v["id"].split("-")[0] for v in VECTORS] == [f"V{i}" for i in range(1, 20)]


@pytest.mark.parametrize("v", _by_kind("album_cluster"))
def test_album_cluster_vectors(v: dict[str, Any]) -> None:
    atoms = [(a["atom"], a["plays"]) for a in v["atoms"]]
    got = partition(atoms, _seps(v["separations"]), set(v["pinned"]), "id")
    assert got == v["expect"]["canonical"]


@pytest.mark.parametrize("v", _by_kind("song_idless_pool"))
def test_song_pool_vectors(v: dict[str, Any]) -> None:
    buckets = [(b["atom"], b["plays"]) for b in v["buckets"]]
    seps, pinned = _seps(v["separations"]), set(v["pinned"])
    keys = song_idless_pool(buckets, v["artist_map"], seps, pinned)
    exp = v["expect"]
    if "keys" in exp:
        assert keys == exp["keys"]
    manual = v.get("manual", {})
    if "final" in exp:
        final = {a: manual.get(k, k) for a, k in keys.items()}
        assert {a: final[a] for a in exp["final"]} == exp["final"]
    if "after_artist_undo" in exp:
        undone = song_idless_pool(buckets, {}, seps, pinned)
        final = {a: manual.get(k, k) for a, k in undone.items()}  # grouped endpoint dormant
        assert final == exp["after_artist_undo"]


@pytest.mark.parametrize("v", _by_kind("manual_graph"))
def test_manual_graph_vectors(v: dict[str, Any]) -> None:
    g = _graph(v)
    if "attempt" in v:
        if v["id"].startswith("V11"):
            _run_ops(g, v)
        a = v["attempt"]
        with pytest.raises(MergeError) as ei:
            g.merge(a["source"], a["target"], a.get("override_ids", []))
        assert ei.value.code == v["expect_error"]
        assert ei.value.details == v.get("expect_error_details", [])
    if "expect_after_ops" in v:
        ids = _run_ops(g, v)
        exp = v["expect_after_ops"]
        assert {k: g.effective()[k] for k in exp["root"]} == exp["root"]
        if "display_name_key" in exp:
            assert g.display_name_keys()[g.root("A")] == exp["display_name_key"]
        for op in v.get("undo", []):
            g.undo(ids[op])
        if "expect_after_undo" in v:
            ex = v["expect_after_undo"]
            assert {k: g.effective()[k] for k in ex["root"]} == ex["root"]
            if "separations_active" in ex:
                assert sorted(g.separations) == ex["separations_active"]


def test_v15_conflicting_ops_on_forest_path() -> None:
    v = next(x for x in VECTORS if x["id"].startswith("V15"))
    assert v["expect_exit"] == 4
    g = ManualGraph(atoms_of_row={"K1": ["g1"], "K2": ["g2"]})
    g.merge("K1", "K2")
    assert g.ops_on_path("K1", "K2") == [1]


def test_v16_reused_kid_across_buckets() -> None:
    # k1 sits in the global cluster {k1:5, k2:9} (anchor k2) and in grouped bucket {k1:1, k3:7}.
    tiers = {"global": Tier("id"), "grouped": Tier("id")}
    listens = (
        [Listen("k1", "global")] * 5
        + [Listen("k2", "global")] * 9
        + [Listen("k1", "grouped")]
        + [Listen("k3", "grouped")] * 7
    )
    got = project(listens, tiers, set(), set())
    assert got[:5] == ["k2"] * 5  # unrelated-bucket listens keep the Phase 2 (global) key
    assert got[14] == "k3"  # grouped-bucket listen of k1 uses the pooled anchor
    assert got[15:] == ["k3"] * 7


def test_one_member_pool_encoding_and_project_dormancy() -> None:
    gk = grouped_key("t", "R")
    listens = [Listen('name:["x","t"]', "p")]
    assert project(listens, {"p": Tier("key", gk)}, set(), set()) == [gk]
    # manual op on a Grouped key that no pool emits is dormant; Pair key untouched
    assert project([Listen('name:["x","t"]')], {}, set(), set(), {gk: "T"}) == ['name:["x","t"]']
    assert project(listens, {"p": Tier("key", gk)}, set(), set(), {gk: "T"}) == ["T"]


# ---------------------------------------------------------------- randomized properties


def _legacy_id(atoms: list[tuple[str, int]]) -> dict[str, str]:
    best = min(atoms, key=lambda ap: (-ap[1], ap[0]))[0]
    return {a: best for a, _ in atoms}


def _gen(rng: random.Random) -> tuple[list[tuple[str, int]], set[frozenset[str]], set[str]]:
    n = rng.randint(1, 30)
    names: list[str] = []
    for i in range(n):
        names.append(f"g{i:02d}" if rng.random() < 0.7 else f'name:["a{i}","t"]')
    atoms = [(a, rng.randint(1, 9)) for a in names]
    seps: set[frozenset[str]] = set()
    if n > 1:
        for _ in range(rng.randint(0, 10)):
            a, b = rng.sample(names, 2)
            seps.add(frozenset((a, b)))
    pinned = {a for a in names if rng.random() < 0.15}
    return atoms, seps, pinned


@pytest.mark.parametrize("seed", range(300))
def test_partition_properties(seed: int) -> None:
    rng = random.Random(seed)
    atoms, seps, pinned = _gen(rng)
    ids = [(a, p) for a, p in atoms if not a.startswith("name:")]
    for mode in ("id", "key"):
        cand = ids if (mode == "id" and ids) else atoms
        if mode == "id" and not ids:
            continue
        # S = P = empty equals the legacy rule
        base = partition(cand, set(), set(), mode)
        if mode == "id":
            assert base == _legacy_id(cand)
        else:
            assert set(base.values()) == {"<pool>"}
        got = partition(cand, seps, pinned, mode)
        # no separated pair shares a component
        for pair in seps:
            a, b = tuple(pair)
            if a in got and b in got:
                assert got[a] != got[b]
        # pinned atoms are never auto-joined (only they may anchor)
        anchors = set(got.values())
        for p in pinned & set(got):
            assert got[p] == p
        assert all(a in got for a, _ in cand)
        if mode == "id":
            assert all(c in dict(cand) for c in anchors)
        # independent of input order
        shuffled = list(cand)
        rng.shuffle(shuffled)
        assert partition(shuffled, seps, pinned, mode) == got


@pytest.mark.parametrize("seed", range(200))
def test_manual_map_one_hop(seed: int) -> None:
    rng = random.Random(10_000 + seed)
    rows = [f"R{i}" for i in range(rng.randint(2, 12))]
    g = ManualGraph(atoms_of_row={r: [f"a{r}"] for r in rows})
    for _ in range(rng.randint(1, 10)):
        s, t = rng.sample(rows, 2)
        try:
            g.merge(s, t)
        except MergeError:
            pass
        if g.ops and rng.random() < 0.2:
            g.undo(rng.choice(g.ops).op)
    eff = g.effective()
    for root in eff.values():
        assert eff[root] == root  # one hop reaches a root
    atoms = [(f"a{r}", rng.randint(1, 5)) for r in rows]
    listens = [Listen(a) for a, _ in atoms]
    manual = {k: v for k, v in eff.items() if k != v}
    assert project(listens, {}, set(), set(), manual) == [a for a, _ in atoms]
    keyed = project([Listen(r) for r in rows], {}, set(), set(), manual)
    assert keyed == [eff[r] for r in rows]
    # separated pair never ends up together without acknowledgement
    g2 = ManualGraph(
        atoms_of_row=g.atoms_of_row, separations={1: frozenset((f"a{rows[0]}", f"a{rows[1]}"))}
    )
    for o in g.ops:
        if not o.active:
            continue
        try:
            g2.merge(o.source, o.target)
        except MergeError:
            pass
    e2 = g2.effective()
    assert e2[rows[0]] != e2[rows[1]]
