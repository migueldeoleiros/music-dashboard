# Pinned song/album merge contract (R5 contract part; frozen for R5 backend and R6 frontend)

Approved spec: `~/.local/share/agent-specs/music-dashboard/entity-merge-roadmap.md` (R5/R6).
**Extends** `contracts/entity-merge.md` (cited `[EM §x]`), which stays normative for everything not
restated here (artist behaviour, generic record §7.1, editor session, token/idempotency/replay,
snapshot rule R-SNAP, lock order §11.3, privilege principles §5, search core §12.1/§12.5.5-6, dialog
re-auth §4.4/§12.5.7, `useEditorAuth`). Nothing in this file changes artist DTOs, routes, fixtures
or SQL signatures; artist fixtures stay byte-identical. Where this file says "unchanged" the Phase 2
behaviour is the baseline. Precedence: this file overrides `[EM §7.2-7.3]` (design-level hooks) and
`[EM §11.10]` last paragraph; those hooks are replaced by §§2-6 below.
Fixtures: `contracts/fixtures/entity-merge-songs-albums/` (index in §15).
**§16 (plan-review amendments) is normative and overrides any conflicting statement in §§1-15.**

Terms. **Song** = a track row of rankings/history. **Album** = an album row of rankings. **Atom** =
raw-derived identity that exists before any merge/grouping: song atom = recording MBID or id-less
pair key `name:[artist fold, title fold]`; album atom = `coalesce(release_group_mbid, release_mbid)`
text (an "id") or id-less pair key. **Row key** = key a ranking row emits today (after automatic
grouping, `[EM §12.2/12.5]`), i.e. what the UI sees. **Root** = row key with no active outgoing merge
edge; ranking rows always carry roots. **Pair/Grouped key** = 2-/3-element `name:[...]` keys, only
encoded/decoded by `domain/identity_keys.py` `[EM §12.5.3]`. **Manual merge** = durable op from the web
dialog. **Separation** = host-only cannot-link between two atoms. **Automatic** = existing grouping
(A1 = legacy `canonical_albums`/`kid_map`; A2 = **automatic-derived**, i.e. induced by artist merges
`[EM §12.2/12.5.1-2]`).

---------------------------------------------------------------------------------------------------
## 1. Scope

1.1 In: manual merge of **songs** and **albums** from row context menus (menu items **Merge**, then
**Search on YouTube Music**); host-only durable **album/song separation**; generic candidate search
(`entity_type` `song|album`); host undo. Out: artist behaviour, web undo/separation, accounts, editing
raw listens, merging songs with albums, title-only or fuzzy-title inference, song/album pages.
1.2 **Raw listens, `listen_artists`, `raw_listens` and original source credits are never rewritten**;
merges/separations are read-time identity records (same stance as `[EM §2.5]`). Checksum test as T-R.
1.3 Public data: candidates/preview and all reader changes are public, unauthenticated, `no-store`
(merge routes). Commit is protected by the Phase 1 editor session and the **shared** passphrase prompt:
`401 auth_required` is the only value that opens it; unlock **never** auto-submits; after unlock the
client re-previews and the user must click Merge again (`[EM §4.4]`, `§12.5.7` Check-result flow).
Separation create/undo and undo of merges are host-only: no web route, no OpenAPI operation, no DB
EXECUTE for `music_api`.
1.4 **Search on YouTube Music** is public, independent of Merge eligibility and of auth; it exists
whenever the row has a title (song title + primary artist; album title + primary artist), via the
existing `ytMusicSearchUrl`, `target="_blank" rel="noopener noreferrer"`. The existing inline history
shortcut (`SongRow` `.song-ytm`) stays unchanged.

---------------------------------------------------------------------------------------------------
## 2. Identity model

| entity_type | atom (raw-derived) | row key emitted by readers (before manual map) | merge source/target key |
|---|---|---|---|
| `song` | recording MBID, else Pair key `name:[artist fold,title fold]` | recording MBID, Pair key, or (artist merged, id-less) Grouped key `name:["",title fold,canonical artist key]` | row key (root) |
| `album` | id = `coalesce(release_group_mbid,release_mbid)`; id-less Pair key | the **anchor id of the automatic cluster** (`kid_map` canonical, §5.2), Pair key, or Grouped key | row key (root) |

2.1 **Same-type only.** `song` keys merge only with `song` keys, `album` with `album`; a UUID is
interpreted by `entity_type` (recording vs album id), never cross-checked. Key validator
`valid_item_key(type,key)`: lower-case canonical UUID, or a Pair/Grouped key accepted by
`identity_keys.decode_name_key` (non-blank artist and title; blank-title legacy keys are rejected).
`source == target` → 400. Titles are never compared to infer identity.
2.2 **Liveness** `[EM §11.4]` analog: a key is live iff some atom projecting to it (or a member key of
its group) has `listens > 0` in `entity_identity_index(entity_type)`. Commit requires both ends live;
ops/rules persist when atoms vanish (**dormant**, §4.8).
2.3 **What a merge means.** Source row's listens are displayed and counted under the target row.
`listens`/plays per row = sum over member keys (a listen maps to exactly one key, so there is no
credit-style dedup `[EM §2.7]`). Genres, countries, artist rankings, pies, heatmaps, coverage are
unchanged (§10 N-rows): metadata attribution always follows each listen's own MBIDs.
2.4 **No automatic bridge**: song/album merges never imply artist merges and vice versa.

---------------------------------------------------------------------------------------------------
## 3. Stable action keys and eligibility

### 3.1 DTO (additive; `extra="forbid"` models regenerate OpenAPI/TS)
```
ItemAction {
  entity_type: "song" | "album",
  merge_source_key: string | null,          // the row key (root) the UI passes as source_key
  unavailable_code: UnavailableCode | null, // null iff merge_source_key != null
  unavailable_reason: string | null         // server-owned English text, <=140 chars, shown verbatim
}
UnavailableCode = "missing_title" | "missing_artist" | "ambiguous_artist" | "check_unavailable"
```
Exactly one of `merge_source_key` / `unavailable_code` is non-null. The client **never** derives a key
from labels/credits/other keys, never offers a source chooser, and never maps codes to new text.
`action` is `null`/absent only where no action applies (artist/genre/country rows, fixture mode); a
song/album row with `action == null` renders Merge as unavailable with client text "Merge is not
available here." (never hides the menu: menus are visible regardless of auth `[roadmap]`).

### 3.2 Which DTOs carry it
| Surface | DTO field | entity | notes |
|---|---|---|---|
| `GET /api/statistics/rankings/tracks` | `RankedEntity.action` | song | key = `RankedEntity.key` when eligible |
| `GET /api/statistics/rankings/albums` | `RankedEntity.action` | album | key = `RankedEntity.key` (canonical id) |
| `RankedEntity` for artists/genres | `action: null` | – | unchanged semantics |
| `GET /api/artists/{key}/rankings/{albums,tracks}` | `ArtistRankedItem.action` | album/song | same keys as dashboard rows of the same bucket |
| `GET /api/artists/{key}/recent` | `PublicSong.action` | song only | |
| `GET /api/history` | `HistoryItem.action` (inherits `PublicSong`) | song only | |
Album actions on history/recent rows do **not** exist in R5/R6 (the row's album text is not an action
target; Open question Q3). `PublicSong.action` default `null` keeps non-ranking consumers valid.
Per-surface key identity: for the same song, history/recent `merge_source_key` equals the track-ranking
key (`ranking_key_projection` `[EM §12.5.3]` is the single source; history's documented differences
(blank title ⇒ no key) become `missing_title`).

### 3.3 Eligibility rules (evaluated server-side, same snapshot as the page; batched per page)
A row is **eligible** (`merge_source_key = root row key`) unless one rule below fires (first match wins
in this order):
1. `missing_title` — title folds to empty (`state='missing'` rows, blank history titles). Reason:
   "This item has no title, so it has no stable identity to merge."
2. `missing_artist` — key would be an id-less Pair key whose artist fold is empty (also credit-less raw
   artist). Reason: "This item has no artist name, so it cannot be identified safely."
3. `ambiguous_artist` — **id-less Pair key only** (recording/album id absent): the listens of that bucket
   (listens with the same artist fold and title fold and no id) have more than one distinct **primary
   identity**, where primary identity = position-0 credit key (mbid, else `name:`+fold; credit-less
   ⇒ `name:`+fold of the raw artist) **after** canonicalization through the effective artist map
   `[EM §12.5.1]`. Same rule as `resolve_credits` primary agreement; extra (feat.) credits never make
   a bucket ambiguous. Reason: "Plays under this title are credited to more than one artist identity,
   so merging could affect unrelated plays."
4. `check_unavailable` — the batched check could not finish within its budget/timeout (the page still
   returns). Reason: "Merge availability could not be checked right now."
Never ambiguous (always eligible): rows keyed by an **id** (recording MBID / album id), and Grouped
keys (canonical artist is part of the key). Rows that are roots of non-trivial groups are eligible
(the whole group moves, `[EM §3.3]`). A row never carries a non-root key (maps apply before emission),
so `source_not_canonical` can only occur on stale pages.
Multi-artist rows: eligibility depends only on the **key's** bucket, not on the credit list shown.
There is no `id_conflict` code: an id-less key names listens that by construction have no id, and a
listen with an id is never in an id-less bucket; cross-bucket ties are removed by §5.
3.4 **Cost budget.** Rule 3 is computed with ONE bounded statement per page for the ≤100 id-less keys of
the page (indexed by artist fold bucket via `entity_identity_index.artist_fold`/`fold`; never scans
`listens` unbounded; statement timeout 1 s → rule 4 for those rows only). Gate: p95 of
`/api/history`, `/api/artists/*/recent`, `/api/artists/*/rankings/*`, dashboard rankings ≤ +20 % /
+20 % / +20 % / +10 % vs baseline `5e6832e` on the 100k-listen set; empty rule set adds no joins.
3.5 **Lifecycle of keys.** Keys are re-derived on every read; the contract promises stability of the
*merge record*, not of keys: (a) enrichment that gives an id-less listen an id moves the listen to the
id atom; ops on the old Pair atom become **dormant** for those listens (not rekeyed; §4.8); (b)
album cluster-canonical flips are prevented by the **pin rule** (§5.2); (c) artist merge/undo turns
Pair ↔ Grouped keys of id-less items (A2): handled by §5.3 so manual records are not silently lost.

---------------------------------------------------------------------------------------------------
## 4. Merge semantics

4.1 **Direction/canonical.** `source → target`; target row key is canonical (root). Edge unique per
source among active merge ops of the type (`ux_merge_active_source` restricted to `kind='merge'`).
Both ends must be roots: source non-root → 409 `source_not_canonical` (`details[0]` = its root);
target non-root → 409 `target_not_canonical` (`details[0]` = its root); the server never re-targets.
4.2 **Cycles/chains.** `resolve(target)==source` → 409 `cycle`. Chains A→B→C resolve to the root C;
a root with members may be a source (whole group moves). Caps: members per group ≤ 100, depth ≤ 32,
active merge edges per type ≤ 2000, atoms per side for conflict evaluation ≤ 200 → 409 `group_too_large`.
4.3 **Display identity** (independent of canonical key) `[EM §12.3, §12.5.7-8]` applies verbatim:
`display_name_from`/`display_image_from ∈ source|target`, default `target`, stored per op with the
resulting holders `display_name_key`/`display_image_key`; holder recursion and `target` = "preserve
target group's current holder". Name = holder row's label; image = holder's own artwork, then root,
then members by `op_id` asc, then existing artwork fallbacks (artist cover fallback uses the holder's
primary artist). **Artist credits shown on a merged group row = credits of the `display_name_key`
member's bucket only** (not a union, and not subject to cross-member agreement), so a cross-artist merge
shows exactly the holder's artists. Keys, ordering, URLs never depend on display choice.
4.4 **Idempotency/replay/ambiguous failure**: `[EM §11.1, §12.5.7]` with digest
`sha256("v3" ‖ e(entity_type) ‖ e(source) ‖ e(target) ‖ e(name_from) ‖ e(image_from) ‖ e(sorted
override ids joined by ",")` (`e(x)` = `<utf8 byte length>:<bytes>`); omitted choices normalized to
`target`, omitted override list normalized to `[]`; replay returns stored holders and stored overrides.
4.5 **Stale preview.** `mapping_version = str(identity_generation)` as before (global). Any song/album
merge, undo, separation create/undo, artist merge/undo, or effective-rebuild that changes rows bumps
it, so all open previews and all cursors go stale (409 → existing recovery). Token v2 (§8.4).
4.6 **Undo (host only)** reverses exactly one op, recomputes map **and** separation rules in the same
transaction, bumps generation; A→B, B→C: undoing A→B leaves B→C; re-merge creates a new op id. Undoing
a manual merge that had overridden a separation leaves the separation effective (it never stopped
being stored); automatic stages never changed, so keys revert with nothing else to do.
4.7 **Transitive behaviour.** Groups are forests exactly as artists. Manual groups are **explicit
edges only**: no rule creates an edge automatically. A later manual merge that joins groups containing
separated atoms is a new conflict and needs its own acknowledgement (§6.5 invariant).
4.8 **Dormant ops.** An active op whose source or root key is not live (§2.2) stays `active` and
dormant: invisible in readers (no listens project to it), preserved in `list`, never auto-undone,
never rekeyed. If the key becomes live again (undo of an artist merge, re-import) it applies again.
Host `list --dormant` and `verify` report them.

---------------------------------------------------------------------------------------------------
## 5. Layered resolution and precedence (normative reference semantics)

Precedence, strongest first: **(1) host separation > (2) manual song/album merge > (3) automatic
grouping** (A1 legacy, A2 automatic-derived). A rule of a lower level may never override a higher one;
the only legal override is a manual merge over a separation with acknowledgement (§6.5).

5.1 **Pipeline per listen** (readers; one snapshot):
`atom → A1 (albums: id cluster) → A2 (artist-induced pooling) → row key K_auto → manual map M → root`.
`final(listen) = M[K_auto] if present else K_auto`; M is a one-hop map to the root (the effective map
stores every member → root). Empty song/album rule sets ⇒ the pre-existing SQL (`COMMON`/
`COMMON_MAPPED` selection unchanged) ⇒ byte-identical output (parity per endpoint).
5.2 **Partition rule (the only way automatic stages combine atoms).** Input: candidate atoms of one
automatic cluster, rule set S (separation pairs as unordered atom pairs, from
`entity_separation_rules`), pinned set P = atoms that are a `source_key` or `target_key` of an active
manual merge of this type (including roots).
```
order = sort(candidates, key = (atom not in P, -plays, atom))      # plays: legacy pooled plays; atom ascending tie-break
anchor = order[0]; comp = [anchor]; singles = []
for x in order[1:]:
    if x in P:                                      singles.append(x); continue   # manual boundary: never auto-joined
    if any(unordered(x, y) in S for y in comp):     singles.append(x); continue   # separation veto, checked against ALL members
    comp.append(x)
canonical(comp) = anchor ;  each single is its own canonical
```
Properties: with `S = ∅` and `P = ∅` it equals the legacy rule (most plays, ties smallest id) for A1 and
the single pooled bucket for A2; checking against all members of `comp` blocks **transitive** rejoining
through any bridge atom; leftovers are not re-clustered among themselves ("anchor-only first fit").
**Pin rule** = the ordering key `atom not in P`: a manual source/target id stays the canonical of its
cluster even if another id out-plays it, so cluster growth/enrichment never silently flips a merge key;
two pinned atoms in one cluster are never auto-joined (both stay canonical of themselves).
5.3 **A1** (`canonical_albums`/`kid_map`): candidates = ids of one (artist coordinate fold, album fold)
cluster (legacy dual-coordinate rule unchanged); id-less Pair atoms of that cluster are **joiners only**
(they attach to `comp`'s canonical unless S forbids joining any member of `comp`, then they keep their
Pair key as a single). **A2** (artist-induced, `[EM §12.2/12.5.1-2]`): candidates = the legacy
sub-buckets pooled by the grouped coordinate `(agrp, album|title fold)`; ids use the same rule as A1;
for id-less songs/albums the pooled component `comp` gets the 3-element Grouped key iff `|comp| ≥ 2`
(otherwise its member keeps the legacy Pair key); pinned and vetoed atoms keep their legacy keys.
There is exactly one pooled component per (agrp, title); leftovers never form a second component, so
Grouped keys are unique. Artist-merge-induced regrouping is classified **automatic-derived** and is
vetoed by S and by P exactly as above; it is never stored and never counted as manual.
5.4 **Manual stage.** M is keyed by **row keys of the automatic stage** (K_auto). A manual op on a Pair
key stays attached to that Pair atom even when an artist merge later pools its siblings, because a
pinned Pair atom is never pooled (5.2) and keeps emitting its Pair key. An op on a Grouped key is
dormant while the artist merge is undone (§4.8).
5.5 **Reference implementation + vectors.** `server/tests/unit/test_item_merge_reference.py` implements
5.1-5.4 in pure Python; `contracts/fixtures/entity-merge-songs-albums/semantics_vectors.json` holds the
required cases; SQL results must equal the reference on randomized property inputs (atoms ≤ 30,
separations ≤ 10, ops ≤ 10) and on every vector.

---------------------------------------------------------------------------------------------------
## 6. Host-only separation

6.1 **Record.** `entity_merge_ops` row with `kind='separation'`, `entity_type ∈ {song,album}`,
`source_key = atom_lo`, `target_key = atom_hi` (unordered pair stored sorted; `lo < hi`),
`created_via='host'`, status `active|undone`, `undone_reason`. Atoms are raw-derived ids or Pair keys,
never Grouped keys. The derived table `entity_separation_rules` (§9.2) mirrors active separations
(rebuilt in the same transaction as the map). Album separation is the product feature; song support
uses the same machinery (Open question Q6).
6.2 **Durability.** Stored independently of `listens`; sync, enrichment, `rebuild` and
`rebuild-effective` never delete or edit separation rows; they survive artist merges/undo (atoms are
raw). Enrichment that moves a listen off an atom leaves the separation dormant for that atom (reported
by `list --dormant`); it does not move to the new id automatically (host re-separates).
6.3 **Blocking transitive regrouping.** S participates in the partition rule (§5.2) for A1 and A2 with
the all-members check, so a new bridge atom (new release group, newly attached id-less bucket, newly
merged artist) can never put two separated atoms in one automatic component.
6.4 **Manual merge conflict** (preview/commit). Let `A` = atoms projecting to any member row key of the
source's whole group, `B` same for the target's group (≤200 each, computed by the API in the preview
snapshot by the shared projection; larger ⇒ `group_too_large`). `conflicts` = active separations with
one atom in `A` and the other in `B`. Non-empty ⇒ preview carries one warning
`separation_conflict` (`severity: "override_required"`, `separation_ids` sorted, `pairs[]` with labels
of both atoms, artists, years) and **no** merge is possible without acknowledgement.
6.5 **Override.** Commit body carries `override_separation_ids` (must equal the token's `sp`, else 400
`invalid_request`). The function re-computes `conflicts` from the atom arrays it receives under the row
lock; `conflicts ⊄ acknowledged` ⇒ 409 `separation_conflict` (`details` = ids still required); extra
acknowledged ids are ignored. Accepted overrides are stored in `entity_merge_overrides(op_id,
separation_op_id)`. **Invariant I-OVR:** every active merge op acknowledges *all* separations
violated by its own post-merge group at commit time (even ones another op already acknowledged).
Because groups only shrink when other ops are undone, no active op can become invalid by undoing
another; therefore no waiver bookkeeping exists. Override suspends only stage 2 conflicts: automatic
stages still keep the separated atoms apart in `K_auto`; the manual edge joins their rows.
6.6 **Undo restores separation.** Undoing the overriding op splits the group on the next read; the
separation was never altered. Undoing a **separation** removes its rule row in the same transaction.
6.7 **Creating a separation over an active manual group** that already contains both atoms is refused
by default (host exit 4, lists op ids); `--undo-conflicting` undoes those ops in the same transaction.
6.8 **Host tool** (new generic `python -m music_dashboard.presentation.entity_merge_tool`, same
runtime rules as `artist_merge_tool`: writer credentials, `docker compose run --rm worker …`, never the
`api` service; `artist_merge_tool` keeps working and delegates for `--type artist`):
| command | purpose |
|---|---|
| `find --type song\|album Q [--artist KEY] [--limit N]` | list atoms (id, label, artists, year, plays, current row key) to pick separation endpoints |
| `show --type T KEY` | row key → members, atoms, active ops/separations, dormant flag |
| `separate --type album\|song ATOM_A ATOM_B --reason R [--undo-conflicting]` | create separation (idempotent per unordered pair; both atoms must be live) |
| `list [--type T] [--kind merge\|separation] [--status S] [--dormant]` | ops incl. overrides and dormancy |
| `undo OP_ID --reason R` | undo merge or separation (generic over `entity_merge_ops`) |
| `verify [--type T] [--separations]` | recompute map + rules vs stored (exit 2 on drift); `--separations` also checks I-OVR/live groups with the shared projection |
| `rebuild-effective --type T` | recompute map and rules; bumps generation only if rows differ |
| `enable-search`, `backfill-index --type song\|album\|artist` | as artists, per type |
Exit codes: 0 ok, 1 error/usage, 2 drift/failed verification, 3 already undone, 4 conflicts with
active merges (separate), 5 atom not found/not live. Output examples:
`contracts/fixtures/entity-merge-songs-albums/host_tool_*.txt`.

---------------------------------------------------------------------------------------------------
## 7. Candidate search

7.1 **Reuse** `IdentitySearch` `[EM §12.1, §12.5.5-6]` with `entity_type ∈ {song,album}` over the
generic `entity_identity_index`/`entity_identity_words`/`entity_search_state` (rows added by 0011,
per-type readiness; `index_ready=false` for a type ⇒ 503 `search_unavailable` for that type only).
Same classes, rank order, caps (200 rows, ≤3 aliases per root, top-K ≤ 20, `truncated`), `search_mode`,
`pg_trgm` degrade. Matching: `fold` = title fold (exact/prefix/substring/fuzzy); `word_prefix` over
title words **and** artist words (stored with a `field` smallint; title-word hits rank before
artist-word hits within the class). Query 2–100 chars, NFKC, no control chars. The source's whole
group is excluded before the cap; groups appear once as their root (`matched_alias` = best member).
7.2 **Scope (decision, Q2):** parameter `scope = artist | all`, default **`artist`**. `artist` =
candidates whose `artist_keys` (≤5 credit identities per atom, stored raw) intersect the member set of
the **source's primary artist group** (artist effective map applied at query time through the small
map; Pair/Grouped keys supply their artist key). `all` = no artist restriction. Justification: the
common case (duplicate recordings, editions, remasters) is same-artist; narrowing keeps noise and the
risk of wrong merges low and keeps queries on a small artist slice; cross-artist cases (feat. credit
variants, localized artist names) are real, so a visible dialog toggle "Search all artists" exposes
`scope=all` without changing identity rules. Cross-artist merges are allowed with an `info` warning
`different_artist` (§8.3).
7.3 **Candidate DTO** (`ItemMergeCandidate`): `key` (root row key, parity-tested against ranking keys),
`label`, `kind: mbid|name`, `mbid|null`, `listens` (sum over member atoms; "credited plays" caveat as
`[EM §11.7]`), `alternate_labels[≤3]`, `matched_alias|null`, `match`, **disambiguation:** `artists[≤3]`
(display labels of the primary credits, canonical per artist map), `album: string|null` (songs: most
played album title), `first_year`, `last_year`, `track_count: int|null` (albums), `duration_ms:
int|null` (songs; recording length if known), `group_size`, `image_url`.
7.4 **Resolution to row keys.** Index rows are atoms; the API resolves each of the ≤40 final hits to
its **row key** (root) with a bounded targeted projection (btree probes on atom ids and the cluster
signature; no unbounded `listens` scan). **Parity test T-K:** for every atom in a seeded set the
resolved key equals the key the dashboard/artist ranking emits for its listens (with and without
artist maps, separations, manual ops). An atom that cannot be resolved within budget is omitted.
7.5 **Budgets.** `statement_timeout` 2 s, snapshot read-only; EXPLAIN gates at ≥200k song atoms /
≥50k album atoms: no seq scan of `listens`/`listen_artists`; p95 of `candidates` (top 20) < 150 ms in
both modes, common 2-/3-char terms and an alias-heavy group included; backfill resumable under write
load (`[EM §12.5.6]` per type).

---------------------------------------------------------------------------------------------------
## 8. API

Routers `presentation/api/routes/merge_items.py`, prefixes `/api/merges/songs` and
`/api/merges/albums` (one handler set, `entity_type` from the prefix); DTOs
`presentation/api/schemas/merge_items.py` (`extra="forbid"`, field order = fixtures); service
`application/item_merge.py`. Artist routes untouched. `Cache-Control: no-store` via the existing
middleware path check generalized to `/api/merges/`. Errors via `typed_error` (never `HTTPException`).
Operation ids: `searchSongMergeCandidates`, `previewSongMerge`, `commitSongMerge`, and the `Album`
equivalents. No route/operation contains `undo`, `separate` or `separation` (test).

8.1 **`GET /api/merges/{songs|albums}/candidates`** public. Query: `source_key` (≤1100, validated),
`q`, `limit` 1–20 default 10, `scope` `artist|all` default `artist`. Response
`ItemMergeCandidatesResponse {items: ItemMergeCandidate[], truncated, search_mode: "fuzzy"|"prefix",
scope, mapping_version}`. Errors: 400 `invalid_request`, 404 `song_not_found`|`album_not_found`
(source not live), 503 `search_unavailable`|`unavailable`. Candidates do not check source
eligibility (preview/commit do).
8.2 **`GET /api/merges/{songs|albums}/preview?source_key=&target_key=`** public, one REPEATABLE READ
READ ONLY snapshot, no row lock `[EM §11.3]`. Response `ItemMergePreview`:
```
{ source: ItemMergeIdentity, target: ItemMergeIdentity, direction: "source_into_target",
  mapping_version, impact: {listens_source, listens_target, group_size_after},
  warnings: ItemMergeWarning[], preview_token, expires_in: 600,
  display_defaults: {name_from:"target", image_from:"target"} }
ItemMergeIdentity = ItemMergeCandidate minus {match, matched_alias} + {members[<=10]:{key,label,artists[]},
  is_canonical, image_source:"own"|"fallback"|"none"}
ItemMergeWarning { code, message, severity:"info"|"override_required",
                   separation_ids: int[] (only separation_conflict), pairs: SeparationPair[] (only separation_conflict) }
SeparationPair { separation_id, a: {atom,label,artists[],year}, b: {atom,label,artists[],year} }
```
Warning codes: `different_artist` (info: primary artist groups differ), `different_title` (info: folded titles
differ), `group_moves` (info: source is a root with ≥1 member), `separation_conflict`
(override_required, §6.4). Validation order (preview and commit share it): key shape → 400; both live →
404; source eligibility (§3.3 evaluated for this key) → 409 `source_unavailable` (`details[0]` =
`unavailable_code`); `resolve(target)==source` → 409 `cycle`; roots → 409 `source_not_canonical`/
`target_not_canonical`; caps → 409 `group_too_large`; (commit adds token/version → 409 `stale_preview`,
conflicts → 409 `separation_conflict`). Public preview shows the separation pairs (public data; the
host's free-text reason is never exposed).
8.3 **`POST /api/merges/{songs|albums}`** protected. Body ≤4096 B `application/json`:
`{source_key, target_key, preview_token, mapping_version, idempotency_key: uuid, display_name_from?,
display_image_from?, override_separation_ids?: int[] (≤50, default [])}`. Guard order identical to
artists: `unavailable` (503 `editor_auth_unavailable`) → origin (403) → session (401 `auth_required`) →
bounded body read → engine → `SET TRANSACTION READ WRITE` →
`SELECT * FROM public.entity_item_merge_commit(...)` (§9.3). Responses: 201/200 `ItemMergeResult` =
artist `MergeResult` shape + `entity_type`, `overridden_separation_ids: int[]`. Status/code table =
`[EM §4.3]` plus:
| Status | code | Meaning / client action |
|---|---|---|
| 404 | `song_not_found` / `album_not_found` | key not live; final |
| 409 | `source_unavailable` | source became ineligible (ambiguity appeared); show `details[0]` reason text from a fresh preview error; back to search |
| 409 | `separation_conflict` | acknowledgement missing/insufficient; `details` = required ids; re-run preview (shows warning), user re-confirms |
| 409 | `stale_preview`, `cycle`, `source_not_canonical`, `target_not_canonical`, `group_too_large`, `idempotency_conflict` | as artists |
| 503 | `search_unavailable` (candidates only), `editor_auth_unavailable`, `unavailable`, `busy` | as artists |
Reused: `invalid_request`, `auth_required`, `origin_rejected`. No 422/429. Ambiguous failures follow
`[EM §11.1, §12.5.7]` (same-key **Check result**).
8.4 **Preview token v2.** Payload `{"v":2,"e":"song|album","s":source,"t":target,"mv":mapping_version,
"sp":[sorted separation ids],"exp":epoch}`; MAC label `"preview|v2|"+json` with the derived key of
`[EM §11.2]`; v1 (artist) tokens are invalid on item routes and vice versa (stale_preview). `sp` pins
the *set of separations the user was warned about* (graph version already pins everything else).
8.5 **Cache/generation/pagination.** Every commit/undo/separate/unseparate/rebuild-change increments
`identity_generation` by 1 (never on no-ops), keeps `last_updated` untouched; generation strings and
`ResponseCache` keys follow `[EM §3.5]` unchanged. Cursors of artist rankings/recent/history pin the
generation ⇒ 409 on any change (existing recovery + `bumpDataEpoch`); no new cursors (candidates are
top-K). Dashboard rankings have no cursors.
8.6 **Old keys / `resolved_from`.** No song or album page or URL exists (keys are never in app URLs),
so there is no `resolved_from`. Key resolution surfaces: `/api/artist-credits?dimension=…&key=` accepts
**any** member row key and answers with the credits of its group root's display holder (§4.3);
`credits[key]` is keyed by the requested key. A future song/album page needs a contract amendment
following `[EM §2.4]`.
8.7 **Changed existing responses (additive):** `RankedEntity.action`, `ArtistRankedItem.action`,
`PublicSong.action`; ranking rows for merged groups: `label` = holder label, `mbid` = root atom's MBID
(null for Pair/Grouped roots), `metadata_state` `resolved` iff `mbid`, `listens` summed; `image_url` per
§4.3; summary `tracks` = distinct **final** track keys; everything else unchanged. In fixture mode
(`settings.fixture_mode`) `action` is `null` and merge routes answer 503 `unavailable`.

---------------------------------------------------------------------------------------------------
## 9. Data model deltas (migration `0011_song_album_merge.py`, owner `music_writer`)

9.1 Extend, never rename (`[EM §7.1]`):
- `entity_merge_ops`: `entity_type CHECK IN ('artist','song','album')`; `kind CHECK IN
  ('merge','separation')`; `CHECK (kind='merge' OR entity_type IN ('song','album'))`; for separations
  `CHECK (kind<>'separation' OR source_key < target_key)`; drop/recreate `ux_merge_active_source` as
  `(entity_type, source_key) WHERE status='active' AND kind='merge'`; new `ux_separation_active ON
  (entity_type, source_key, target_key) WHERE status='active' AND kind='separation'`; `scope jsonb`
  stays reserved/`'{}'` (overrides are relational).
- `entity_effective_map`: gains `song`/`album` rows (`member_key` = row key, `canonical_key` = root,
  `canonical_label`, `meta_mbid` = root atom's MBID or NULL, `display_name_key`, `display_image_key`);
  group caps §4.2 enforced by the rebuild function (`entity_effective_compute` parameterized by type).
- `entity_identity_index`: new nullable columns `artist_fold text`, `artist_label text`,
  `artist_keys text[]` (≤5), `album_label text` (songs), `track_count int`, `duration_ms int`; rows for
  `song`/`album` (atom-keyed); `entity_identity_words` gains `field smallint NOT NULL DEFAULT 0`
  (0 title word, 1 artist word); indexes `(entity_type, artist_fold, fold)`, GIN `artist_keys`,
  existing trigram index covers new rows; `entity_search_state` rows for `song` and `album`.
- `entity_merge_overrides(op_id bigint REFERENCES entity_merge_ops, separation_op_id bigint REFERENCES
  entity_merge_ops, PRIMARY KEY (op_id, separation_op_id))` (host/audit only, no `music_api` grant).
- `entity_separation_rules(entity_type text, atom_lo text, atom_hi text, op_id bigint NOT NULL,
  PRIMARY KEY (entity_type, atom_lo, atom_hi))` + `(entity_type, atom_hi)` index; derived from active
  separations; empty ⇒ readers take the legacy SQL path.
- Listens indexes needed by §7.4/§3.4 (`recording_mbid`, `release_group_mbid`, `release_mbid`,
  artist-name lookup): reuse existing ones; the migration adds a missing one only when the plan gate
  (`docs/song-album-merge-query-plans.md`) proves necessity, else a host `ensure-indexes` step.
9.2 Functions (all `SECURITY DEFINER SET search_path = pg_catalog, pg_temp`, schema-qualified, no
dynamic SQL, REVOKE FROM PUBLIC):
`entity_item_merge_commit(p_type text, p_source text, p_target text, p_idem uuid, p_expected_version
bigint, p_token_ok boolean, p_name_from text, p_image_from text, p_override_ids bigint[],
p_source_atoms text[], p_target_atoms text[])` → one op row (`created_via='editor'`) — validation as
§8.2 under the `data_generation` row lock, first the idempotency replay lookup `[EM §11.1]`, then
token/version, cycle, roots, caps, conflict computation (§6.5), op + overrides insert,
`entity_effective_rebuild(p_type)` (recomputes map + rules), generation +1. `entity_separate(p_type,
p_atom_a, p_atom_b, p_reason, p_undo_conflicting boolean)` (host), `entity_merge_undo(op_id,
reason)` extended to separations and to song/album (already generic by op), `entity_effective_rebuild`,
`entity_effective_repair`, `entity_key_live(type,key)` extended per §2.2.
9.3 **Grants.** `music_api`: `SELECT` on `entity_effective_map`, `entity_identity_index`,
`entity_identity_words`, `entity_search_state`, **`entity_separation_rules`**, `data_generation`;
`EXECUTE` on `entity_merge_commit` (artist) and **only** `entity_item_merge_commit` (new). Not granted:
`entity_merge_ops`, `entity_merge_overrides`, `entity_separate`, `entity_merge_undo`,
`entity_effective_rebuild/repair`. `music_writer`: everything. The honest trust boundary of
`[EM §11.2]` is unchanged (a compromised API role can call commit directly, including with arbitrary
atom arrays or `p_token_ok`); it still cannot undo, separate or repair. Tests extend T-P: privilege
matrix, `music_api` cannot write any new table, commit fails read-only, no web route for host ops.
9.4 **Rollback.** As `[EM §11.8]`: supported = image rollback without downgrade (old code ignores new
rows/tables; artist rows untouched; new CHECKs only widen). Downgrade of 0011 archives song/album/
separation ops into `entity_merge_ops_archive_0011` and the override links into
`entity_merge_overrides_archive` (0011-owned names, so the 0010 downgrade keeps `entity_merge_ops_archive`
for artist ops; fails closed if either 0011 archive table already exists), deletes those rows, restores the narrower CHECKs/index, drops the new tables/columns/functions.
9.5 **Writers.** Sync/rebuild keep song/album index rows in step in the same transactions (shared advisory
lock protocol of `identity_index.py`); they never write ops/map/rules. Lock order `[EM §11.3]` extends
with: (3) `data_generation` row, (4) merge tables, (5) rules/overrides; commit/separate/undo take (3)
then (4)/(5) only.

---------------------------------------------------------------------------------------------------
## 10. Reader impact table (all must read through the effective map/rules in ONE snapshot, R-SNAP)

| # | Reader | File:ref | Required change (R5) |
|---|---|---|---|
| P1 | Track ranking keys, `summary.tracks` distinct count | `statistics_queries.py` `track_values`, `TRACK_RANKING`, `SUMMARY` | `final = M[K_auto]`; partition rule for Grouped keys; distinct count over final keys; coverage unchanged |
| P2 | Album ranking keys | `album_values`, `kid_map`, `canonical_albums`, `grouped_albums`, `ALBUM_RANKING` | partition rule (pin, separation veto) in A1 and A2; `M`; label/mbid/state for merged groups §8.7 |
| P3 | Label recovery | `ALBUM_RANKING`/`TRACK_RANKING` label step | merged group label = holder label (`entity_effective_map.canonical_label`), else unchanged |
| P4 | Artist-page rankings + cursors | `artist_queries.rankings`, `ArtistCursorStore` | same projection as P1/P2 inside the artist selection; `action` per row; cursor pins generation |
| P5 | Artist recent, public history | `artist_queries.recent`, `public_history_queries.py`, `public_history.py` | per-row song key via the shared projection (recording MBID, Pair, Grouped, or M root), canonical title/image of the group (Q1), `action`; credit-less behaviour per `[EM §11.4]` |
| P6 | Credit lookup | `artist_credits`/`credits_batch`, `credit_sets`, `name_credit_sets` | key → members' buckets; displayed credits = holder bucket (§4.3); any member key accepted |
| P7 | Artwork | `artwork_resolver.py` `resolve_ranked_artwork`, `song_keys`, `resolve_song_artwork` | holder chain §4.3, then existing fallbacks; Grouped/merged keys per `[EM §12.5.4]` |
| P8 | Response cache/generation | `ResponseCache`, `_snapshot` | unchanged mechanism; every change bumps identity generation |
| P9 | Candidate search + index writers | `identity_search.py`, `identity_index.py`, `listening_sync.py`, `rebuild.py` | song/album rows, per-type readiness, atom resolution §7.4 |
| P10 | Eligibility batch | new `application/item_merge.py` | §3.3, shared by all surfaces |
| P11 | OpenAPI/TS | `contracts/openapi.json`, `client/src/api/schema.d.ts` | regenerate (API-owned) |
| P12 | Client readers | `RankingList.tsx`, `CompactRow`/`EntityRow`, `SongRow.tsx`, `ArtistPage.tsx`, `HistoryPage.tsx`, `useArtistCredits.ts` | §11 |
| N1 | Artists rankings/pies/evolution, genres, countries, country-artists, heatmaps, coverage, artist summary/credits-by-artist | S1-S18 of `[EM §1]` | **no change** (explicit parity rows); song/album merges never alter them |
| N2 | Fixture-mode statistics | `fixture_statistics.py` | `action` null |
Writers kept raw: `listening_sync.py` listen rows, `rebuild.py` projections, `repositories/metadata.py`,
`repositories/artwork.py`, `raw_listens`.

10.1 **Unchanged-default parity.** With no song/album merge ops and no separation rules, every public
response is identical to the Phase 2 baseline except the new `action` fields; the SQL text selected is
the baseline text (`COMMON`/`COMMON_MAPPED` guard extended by two cheap emptiness probes in the same
snapshot). Test: golden before/after on the 100k fixture for each P-row with `generation`/`action`
normalized; `listens`/`listen_artists`/`raw_listens` checksums equal after commit and after undo.
10.2 **Performance/plan gates** (committed evidence in `docs/song-album-merge-query-plans.md`, seeded ≥1M
listens, ≥200k song atoms, ≥50k album atoms, 100k set for cold timings): rankings tracks/albums
empty rule set ≤ +2 % vs `5e6832e`; with a 100-member group and 100 separations ≤ +15 % vs Phase 2
mapped; candidates §7.5; preview p95 < 400 ms; commit < 200 ms at 2000 edges incl. rebuild; eligibility
§3.4. Failing a gate blocks R5 acceptance. Known baseline failures of `[roadmap]` (ttl time-bomb,
title-recovery head 0006, cold-load test at the 5 s timeout) are compared against baseline, not fixed here.

---------------------------------------------------------------------------------------------------
## 11. Frontend contract (R6)

11.1 **Shared pieces reused, not forked:** `components/ui/ActionMenu.tsx` item rendering (`MenuItem`
exported; new item variant `button` with optional `disabledReason?: string` rendered as
`aria-disabled="true"` + visible secondary line + `aria-describedby`; activation of a disabled item does
nothing), `features/merge/MergeDialog.tsx` (parametrized `entityType: 'artist'|'song'|'album'`, copy
table per type), `SearchField`, `features/editor-auth/EditorAuth.tsx` (`requestUnlock`, never
`withEditorAuth` for merge), `api/merge.ts` (+ item functions `searchItemMergeCandidates(type,…,scope)`,
`previewItemMerge`, `commitItemMerge` with `overrideSeparationIds`), `app/dataEpoch.ts`, `ytMusicSearchUrl`.
Artist behaviour and tests unchanged.
11.2 **Row menu.** A row with a menu exposes: `aria-haspopup="menu"`, `aria-keyshortcuts="Shift+F10"`.
Menu (anchored, controlled variant `RowActionMenu`; one per list) items in order: **Merge** then
**Search** (accessible name "Search on YouTube Music", `ytMusicSearchUrl(title, primaryArtist?.label)`;
hidden only when the title is empty). Menu label "Song actions"/"Album actions". When
`action.merge_source_key == null` (or `action == null`) Merge is shown **unavailable** with the
server's `unavailable_reason` (or the §3.1 client text) as visible secondary text; it never opens the
dialog, never offers a source chooser.
11.3 **Triggers** (all three, no dedicated visible button; discoverability is Open question Q8):
- **Right-click** (`contextmenu`): `preventDefault` and open at the pointer, except when `shiftKey` is
  held (native menu stays reachable) or the event target is outside the row. Applies on links inside
  the row.
- **Touch long-press**: pointer events, `pointerType === "touch"` only, 500 ms hold, cancel on movement
  > 10 px, on `pointercancel`/`scroll`/second pointer; on fire open anchored below the row, suppress the
  trailing click once (capture, ≤400 ms) and the Android `contextmenu` duplicate; no `touch-action`
  change (vertical panning stays); rows set `-webkit-touch-callout: none` and `user-select: none` only
  during the press.
- **Keyboard**: `Shift+F10` and the ContextMenu key on any focused element inside the row open the
  menu anchored to the focused element; Arrow/Home/End navigate, Escape closes **and restores focus to
  the element focused at open**, Tab closes (existing `ActionMenu` behaviour).
Preserved: plain click on links navigates; Ctrl/Cmd/Shift/middle clicks open normally and never open
the menu; scrolling/inertia unaffected; the row link remains the accessible navigation; screen-reader
users reach the menu through the keyboard shortcut announced via `aria-keyshortcuts`.
11.4 **Dialog** (`MergeDialog`, native `<dialog>`, names "Merge song" / "Merge album", source shown as
title + artists + year/track count/duration + image): search step (debounced as artists, min 2 chars,
**checkbox "Search all artists"** = `scope=all`, default off, preserved across queries, resets on
open); candidate rows show disambiguation fields of §7.3; `search_unavailable` → "Song/Album search is
not available right now."; confirm step is minimal (no explanatory prose; amended): compact source/target identities, one muted
"S + T listens" line, informational warnings (`different_artist`,
`different_title`, `group_moves` as text), the display-choice fieldsets of `[EM §12.3]` (name/image from
target default), and for `separation_conflict`: a **warning panel** (`role="alert"` on first
appearance) listing every `pairs[]` ("These two were separated by the host: ‘A’ (artist, year) and ‘B’
(artist, year)"), a checkbox **"I understand this overrides a host separation"** that is never
pre-checked and **Merge stays disabled until checked**; commit sends `override_separation_ids` exactly
as previewed. After unlock (`401 auth_required`) the dialog re-previews, returns to confirm, **resets the
override checkbox** (fresh confirmation), keeps display choices, and sends nothing until an explicit
click. Error map: `separation_conflict`/`stale_preview` → re-preview (new warning, checkbox reset);
`source_unavailable` → inline `unavailable_reason` from the failed preview, back to search;
`cycle`/`*_not_canonical`/`group_too_large`/`*_not_found`/`origin_rejected`/`editor_auth_unavailable`/
`invalid_request` → messages per the artist table with noun substitution; `unavailable`/`busy`/network →
**Check result** flow `[EM §12.5.7]` for `unavailable`/network only; `busy` is known-not-committed (§16.5).
11.5 **After success:** `bumpDataEpoch()` + react-query invalidation of everything but `refresh`
(same predicate as artist merge); paged feeds reset (`usePagedFeed`); `credits` caches refetch; the menu
and dialog close; a `role="status"` line "Merged ‘X’ into ‘Y’." is announced; focus returns to the row
now showing the target key if present, else the list container (`tabIndex=-1`). Any 409 pagination
error behaves as today (+ epoch bump). The dialog never mutates local data optimistically.
11.6 **a11y/tests (R6):** menu roles/names, `aria-disabled` + description for unavailable, focus
restoration (focused-at-open element, row link, unmounted row fallback), long-press timing/cancel/click suppression with fake
timers and pointer events, contextmenu with modifiers, Shift+F10 on link, links/modifier clicks intact,
unlock flow (zero commit POSTs until an explicit click; checkbox reset), warning step, Check-result,
`scope` toggle, epoch refetch of rows. Visual/browser verification per `frontend-visual-verification`
(desktop + 390 px touch emulation).

---------------------------------------------------------------------------------------------------
## 12. Track split, milestones, ownership

**M0** this contract + fixtures. **M1** (API track, first commit): DTOs, routers returning fixtures
behind a flag, `action` fields filled from fixtures, OpenAPI/TS regenerated; frontend rebases. **M2**
real data layer (migration 0011, functions, readers, index, host tool). **M3** integration on a
disposable stack via normal local HTTPS (no live-history writes), independent verification, merge.
**Backend/data track (R5)** owns: `server/migrations/versions/0011_song_album_merge.py`,
`application/item_merge.py`, `application/identity_search.py` (extensions only),
`infrastructure/persistence/{statistics_queries,artist_queries,public_history_queries,identity_index,
identity_map,artwork_resolver}.py` edits, `domain/identity_keys.py` (only if a codec helper is needed),
`presentation/api/{routes/merge_items.py,schemas/merge_items.py,schemas/history.py,schemas/statistics.py}`,
`presentation/entity_merge_tool.py`, `app.py` (no-store path), `contracts/openapi.json`,
`client/src/api/schema.d.ts` regeneration, `docs/song-album-merge-ops.md`,
`docs/song-album-merge-query-plans.md`, server tests and the reference implementation + vectors.
**Frontend track (R6)** owns: `client/src/components/ui/{ActionMenu,SongRow,CompactRow,EntityRow}.tsx`,
new `RowActionMenu`/`useRowActions`, `features/merge/*`, `features/dashboard/RankingList.tsx`,
`features/artist-history/{ArtistPage,HistoryPage,useArtistCredits}.tsx|ts`, `api/merge.ts`, styles,
client tests (fetch mocked from the fixtures), visual verification. Neither track edits the other's
files; schema regeneration is API-owned; **shared frozen interfaces**: §3.1 `ItemAction`, §8 routes/
DTOs/codes, §8.4 token v2, §6.5 override fields, fixtures. Changes need a contract amendment here.
Order: R6 starts at M0 on fixtures (menu/trigger/dialog work has no server dependency); R5 starts with
the reference implementation + vectors (§5.5) and migration, so the riskiest semantics are proven
first. Phase 3 merges to main only after independent review + verification; no push; no `md-live` use
before then.

---------------------------------------------------------------------------------------------------
## 13. Test and verification plan

Server (disposable DB only, `docs/development.md` TEST_* variables):
- **T-I identity:** key validators per type; UUID spaces separate; blank title/artist; Pair vs Grouped.
- **T-E eligibility:** each code, id-keyed rows always eligible, ambiguity after artist merge unifies
  primaries (becomes eligible), `check_unavailable` on timeout without failing the page, parity of
  history key vs ranking key, batching bound.
- **T-G graph:** chains, group move, cycle, duplicate source, concurrent commits (exactly one wins),
  stale preview after unrelated merge/separation/artist merge, idempotent replay (+after undo, +expired
  token, digest mismatch incl. override ids), reference parity on random graphs.
- **T-X semantics:** every vector of §5.5 + property test (SQL = reference); pin rule under plays
  flip; two pinned atoms in one cluster; bridge atom after enrichment/rebuild never joins separated
  atoms (A1 and A2); artist merge + separation veto; artist merge then undo with manual op on Pair vs
  Grouped key; id-less attach vetoed; `S=∅,P=∅` equals legacy.
- **T-S separation:** override requires ack (409 `separation_conflict`, exact ids), token `sp` binding,
  I-OVR after undoing overlapping ops, undo restores separation, create over active group (exit 4,
  `--undo-conflicting`), separation survives sync/enrichment/`rebuild`/`rebuild-effective`, dormant report.
- **T-R parity:** empty-rule golden per P-row (normalized `generation`/`action`), raw tables byte-
  identical after commit/undo, minutes mode, summary `tracks`, merged label/image/credits holders,
  four display combinations, 100-member group.
- **T-A auth/API:** all statuses of §8.3 incl. `auth_required` before any engine acquisition (spy),
  oversized/extra-field bodies, forged/rotated/v1 tokens, `override_separation_ids` ≠ token, 404 codes,
  no-store on every merge route, no `undo|separat` operation id, fixture-mode behaviour.
- **T-P privileges** (§9.3), **T-M migration** upgrade/downgrade on a pre-0011 dump of real-shaped data
  (archive fail-closed, backfill resumable, CHECKs widen/narrow), **T-Q plans** (§10.2).
- **T-K parity:** candidate/preview keys equal ranking keys for every seeded atom.
Frontend (R6): §11.6; vitest with fixtures; no weakened existing assertions.
**Independent verifier must prove** (on the final integrated candidate, disposable data, local HTTPS):
(1) empty-rule parity and checksum equality; (2) §5 semantics vs the reference on the vectors and a
fuzz run; (3) separation durability across enrichment/rebuild/refresh with a bridge atom; (4) override
only with acknowledgement bound to the preview, undo restores separation; (5) host-only permissions
(`music_api` cannot undo/separate; no web route); (6) plan/timing gates of §10.2 vs baseline; (7)
migration 0010→0011 on a restored real-data dump + image rollback; (8) browser: right-click, long-press
(touch emulation), Shift+F10, links/modifier clicks/scroll intact, unavailable explanation, unlock
never auto-submits, warning step, cache refresh, focus restoration; (9) no live-history writes and
`md-live` untouched until explicit approval.

---------------------------------------------------------------------------------------------------
## 14. Open questions for the user (recommended default applies unless told otherwise; none blocks work)

1. **Q1 History/recent titles of merged songs:** show the group's canonical title/image (consistent with
   artist credits) vs the raw played title. *Default: canonical title and image; raw titles stay in the DB
   and appear as `alternate_labels` in the dialog.*
2. **Q2 Candidate scope:** default same-artist with "Search all artists" toggle vs global by default.
   *Default: `scope=artist` + toggle (§7.2).*
3. **Q3 Album Merge on history/recent rows:** *Default: no (songs only on history/recent; albums on rankings
   and artist-page album lists).*
4. **Q4 Right-click on links** replaces the browser link menu inside actionable rows (Shift+right-click
   keeps it). *Default: intercept as specified.*
5. **Q5 Enrichment re-keying:** ops on a key that disappears stay dormant, never auto-rekeyed (host
   `list --dormant`). *Default: dormant, no alias-following.*
6. **Q6 Song separations:** host tool supports `song` as well as `album`. *Default: yes (same machinery,
   needed to veto artist-induced id-less song grouping).*
7. **Q7 Cross-artist merges:** allowed with an informational `different_artist` warning vs blocked.
   *Default: allowed + warning (needed for feat./localized credit variants).*
8. **Q8 Discoverability:** no visible ⋯ button on song/album/artist-list rows (right-click, long-press,
   Shift+F10). *Decided: none (user, after first manual check).*

---------------------------------------------------------------------------------------------------
## 15. Fixtures (`contracts/fixtures/entity-merge-songs-albums/`)

Format and conventions as `contracts/fixtures/entity-merge/README.md`: `{"note"?, "status", "headers",
"body"}`; `Cache-Control: no-store` on merge routes; placeholder tokens. See that directory's
`README.md` for the file index; `semantics_vectors.json` is the shared test-vector file for §5.5;
`host_tool_list.txt`, `host_separate_conflict.txt`, `host_verify.txt` are normative output samples for §6.8.

---------------------------------------------------------------------------------------------------
## 16. Amendments from independent plan review (round 1) — normative, overrides §§1-15

16.1 **One projection (replaces §5.1-5.4 where they differ).** The projection is defined **per listen
occurrence**, in this order: (a) Phase 2 legacy projection unchanged (coordinate precedence
`[EM §12.5.1]`, global `kid_map` for non-grouped listens, scoped `grouped_albums` tier for grouped
buckets `[EM §12.5.2]`) yields the legacy key/bucket; (b) the item stage only *subtracts or re-anchors*
inside one legacy automatic cluster/bucket using the partition rule; (c) the manual map applies last.
**With no song/album rules the item stage is the identity function and the Phase 2 SQL text is used.**
Partition rule refinements: (i) the total order is `(atom ∈ P ? 0 : 1, -plays, atom)` with `plays` =
the legacy pooled plays of that tier; (ii) every union tests the candidate against the **full raw-atom
set** of the component, including earlier joiners (id-less Pair joiners are compared with each other and
with ids); (iii) **ID mode** (canonical is an id: A1, `grouped_albums`): a pinned id may be the anchor;
other pinned ids are singles; (iv) **KEY mode** (id-less Pair/Grouped pools): pinned atoms and atoms
cannot-linked with the pooled set are removed *before* pooling and keep their legacy Pair key; they never
anchor (a pool has no anchor atom: its key is the Grouped key); (v) **encoding:** the pooled component
emits the Grouped key whenever the listen's grouped coordinate resolved to it in Phase 2, **regardless of
its size** (so `S=∅,P=∅` equals Phase 2 even for a one-member pool); only removed atoms emit Pair keys.
A pinned Grouped endpoint (manual op on a Grouped key) stays dormant while no pool emits it. Additional
vectors V16-V19 in `semantics_vectors.json` (reused kid across buckets, two separated Pair joiners,
pinned Grouped endpoint, one-member pool). The pure-Python reference models listen occurrences, not
atoms.
16.2 **Conflict computation, invariant, undo (replaces §6.4-6.7 where they differ).** Preview and
commit simulate the **same prospective projection including the new pins** and compute `conflicts` =
**all** active separations with both atoms inside the resulting group (cross-side *and* already inside
either input group). Override ids ≤ 200 (body limit stays 4096 B); more than 200 conflicts ⇒ preview
409 `group_too_large` (`details[0]="separation_conflicts"`), never a token no POST can satisfy.
**I-OVR is a commit-time invariant only.** "Groups only shrink" is false across sync/enrichment/artist
changes, so: (a) undoing another op cannot invalidate an op's acknowledgement, because the
acknowledged ids are stored and a later group is a subset of it only if no atoms were added; (b)
residual **L-P3-1:** a later data change (new atom joining a manual group through the automatic stage,
artist merge/undo moving atoms) can place separated atoms in one manual group without an
acknowledgement. Automatic stages never *add* separated atoms to each other (partition rule); the
residual exists only through manual groups. It is detected, not auto-healed: the index writers and
`verify --separations` report `violation` (op ids + separation ids) and `list` flags it; readers do
not change; the host remedy is `undo` of the op or an explicit re-acknowledged re-merge. No silent
rejoin is introduced by any automatic rule. `separate --undo-conflicting` undoes exactly the active
merge ops **on the forest path between the two atoms' row keys** (listed before execution).
16.3 **Definer authority (replaces §9.2 signature).** `entity_item_merge_commit(p_type text, p_source
text, p_target text, p_idem uuid, p_expected_version bigint, p_token_ok boolean, p_name_from text,
p_image_from text, p_override_ids bigint[], p_override_match boolean DEFAULT true)` — **no caller-supplied atom arrays.** (Round-2 review: `p_override_match` is the server's verdict that the override set equals the verified token's `sp`; the definer applies it after replay and version checks, §16.5. The prospective conflict set is computed by the same partition function the commit uses (`md_item_partition`, with the new pins as an extra input): the commit definer inserts the op, rebuilds and requires every active separation inside the resulting group to be acknowledged; preview calls the READ-ONLY, `STABLE` `entity_item_merge_overlay(type, source, target)`, which runs that partition over the clusters holding the two new pins and takes no write, lock or sequence value, inside the single REPEATABLE READ snapshot of the whole preview (validation, version, identities, conflicts and warning details come from one transaction). Undo of a song/album operation fails closed like commit/separate (`search_unavailable`) while membership is not ready, after its already-undone answer) The function
derives membership itself with `public.entity_group_atoms(type, root, cap)` (definer reads `listens`/
index under the locked snapshot, bounded by the same caps), permits only `song|album`, validates
`p_override_ids` against active **same-type** separations, and ignores/rejects others. Only
`kind='merge'` ops feed graph traversal in `entity_effective_compute`; only `kind='separation'` feeds
`entity_separation_rules` (explicit `WHERE kind=…` in both; test with mixed rows). Remaining honest
boundary: `p_token_ok`/browser auth `[EM §11.2]`. Tests T-P add: direct `music_api` call with
wrong type (`artist` through the item function and vice versa) rejected, non-separation or other-type
override ids rejected, post-0011 privilege matrix on an upgraded pre-0011 dump.
16.4 **Search/eligibility storage and bounds (replaces §7.4/§3.4 mechanics).** Add
`entity_row_projection(entity_type, atom, row_key, dominant_occurrences)` (R5-maintained inside the
sync/rebuild/commit/undo/separate/artist-merge transactions for affected clusters; per-type
`projection_ready` in `entity_search_state`; not ready ⇒ 503 `search_unavailable`) and
`entity_bucket_primary(entity_type, bucket_key, distinct_primary int, primary_keys text[≤3])`
(exact distinct count of position-0 identities per id-less bucket, **after** artist canonicalization at
read time through the small map). Eligibility rule 3 reads only this table (one indexed batch per
page); candidate search joins the projection **before** the 200-row cap, excludes the source group in
SQL, and collapses to roots; `truncated` is true when the cap was hit or any hit was unresolved.
T-K asserts equality at **listen level** (every occurrence's ranking key equals `row_key` of its atom
unless `dominant_occurrences` shows a legacy dual-coordinate split, in which case search shows the
dominant key and preview/commit validate against the live projection). Search work guarantee (one contract; it is **not** a visited-row bound): each match branch (exact, prefix, word, fuzzy) applies liveness, scope and the source-group exclusion, then caps its OUTPUT at `BRANCH_WINDOW` = 1000 rows (+1 to detect overflow); an overflowing branch sets `truncated`, and its retained rows are the index's first rows, not the most-listened (refine the query). The number of rows visited is not capped: a filter the chosen index cannot use is applied while scanning. Work is bounded in time by the 2 s statement timeout (a timeout ends in `search_unavailable`), and plan results are measured, not proven, for the tested workloads at 200k atoms (`MD_PERF=1` gate, `docs/song-album-merge-query-plans.md`): p95 22 ms / max 37 ms for the mixed query set, 28-30 ms for a prefix matching all atoms, sparse scope 10 ms, alias-heavy exclusion 25 ms, against the 150 ms budget. The eligibility statement runs inside a
**savepoint** with its own `statement_timeout`; on timeout the savepoint rolls back and rule 4 applies
to the page's id-less rows while the page transaction continues. Tests: hot bucket, alias-heavy source
exclusion before the cap, timeout recovery in the same snapshot.
16.5 **Single guard/recovery order (replaces §8.2/§8.3/§9.2 ordering).** Commit: unavailable → origin →
session → bounded body parse (shape, `override_separation_ids` ≤ 200) → engine → function: **lock →
replay lookup/digest conflict (works for expired token, stale version, undone op) → verify signed token
and `mapping_version` → normalized override set equals the token's `sp` (mismatch after a verified
token = 400 `invalid_request`) → key shape → liveness → canonicality/cycle → eligibility → caps →
prospective conflict computation → write.** Preview uses the same order minus lock/replay/token. A
stale non-canonical source therefore yields `stale_preview` first (version differs), otherwise
`source_not_canonical`. `source_unavailable` error `details = [unavailable_code, unavailable_reason]`
(UI shows `details[1]`). `busy` is known-not-committed (`[EM §11.7]`): the dialog offers Retry with the
**same** idempotency key and never the Check-result flow; only `unavailable`/network/timeout use Check
result. Tests: competing failures matrix, expired-token replay, stale non-canonical source.
16.6 **Reader semantics frozen.** One snapshot-global identity projection (P1/P2) is computed over all
selected listens; artist pages **filter and aggregate afterwards**, so album anchors equal the
dashboard's. Changed fields are exactly: `SummaryResponse.tracks` (distinct final track keys),
`RankedEntity` and `ArtistRankedItem` rows for merged groups, `ArtistCredits`, `PublicSong` items; the
`ArtistSummary` endpoint, `SummaryResponse.artists/plays/minutes`, coverage, countries, heatmaps are
unchanged (N1 refers to those). History/recent field table (Q1 default): `title` = holder label;
`image_url` = holder image chain; `artists` = holder bucket credits (§4.3); `album` = raw per-listen
text (unchanged); `action.merge_source_key` = root key; YouTube Music query = displayed `title` +
displayed primary artist. Label tie-breaks: label order is by holder, ties by key ascending; a missing
holder label falls back to root's label, then the key text. Cross-artist merge verified on dashboard,
artist rankings, credits, history and recent (T-R).
16.7 **Keyboard access (amended: no opener).** Song/album rows have **no visible or hidden button** of any
kind (no hover/focus-visible opener); the row menu is reached only by right-click, touch long-press and
Shift+F10/ContextMenu on a focused element inside the row (the row link or inline link). The row carries
`aria-haspopup="menu"` and `aria-keyshortcuts="Shift+F10"` (restores §11.2). Unavailable reasons are
keyboard-reachable (focusable `aria-disabled` item with description). Escape/close restores focus to the
element that was focused when the menu opened, else the row's first link, else (row gone after a merge)
the list container (`tabIndex=-1`). Tests drive real Tab order and touch cancel/scroll, not only dispatched
shortcuts. A row with no focusable child becomes its own tab stop (`tabindex=0`, focus ring, still no button) and is
the focus target. Escape belongs to the topmost layer (row menu, then native merge/unlock dialog, then a country sheet);
the menu mounts inside a modal sheet's subtree when opened from it; Tab closes the row menu and keeps focus on the restore target.
16.7a **Artist rows (extension).** Artist rows in artist lists (dashboard artist ranking incl. hero, origin-map
country artist list) use the same row menu ("Artist actions": Merge, Search on YouTube Music = artist URL
builder). Merge opens the existing artist `MergeDialog` with the row's key as source when it is a reliable
artist key (MBID or `name:`), else it is shown unavailable. After success the data epoch bumps as on the
artist page. The artist page's `more_vert` ActionMenu is unchanged.
16.8 **Ownership and sequencing.** R5 owns all projection writers/readers (`listening_sync.py`,
`rebuild.py`, `application/public_history.py`, `application/artist_history.py`, `artwork_resolver.py`,
`identity_index.py`) and deployment grants/`compose` env for the new host tool. Order: (1) R5 closes
the reference implementation + vectors and the schema, (2) R5 commits schema-valid stubs + regenerated
OpenAPI/TS (M1) — R6 builds from hand types + fixtures until then, (3) M2 data layer. Added required
evidence: commit×sync, commit×rebuild, artist-merge-undo×commit interleavings assert map, rules,
projection, index and generation agree; savepoint timeout test; upgrade 0010→0011, **image rollback**,
and downgrade evidence that override audit links survive in the archive (`entity_merge_overrides`
copied to `entity_merge_overrides_archive`). The roadmap's pending manual check of Phase 2 on md-live is
a precondition to merging Phase 3 to main, tracked in the roadmap, not here.
16.9 **Fixture normalization.** Warning objects always include `separation_ids` and `pairs` (empty
arrays for informational warnings); acknowledgement/warning ids are JSON integers; error `details` stay
`string[]`; every HTTP fixture is validated against the generated schema in the R5 M1 commit and the
R6 fixture tests.
