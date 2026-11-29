# ruff: noqa: E501
"""song/album merge: separations, overrides, projection, item commit/separate functions

Contract: contracts/entity-merge-songs-albums.md (§4-§9, §16). Extends 0010 (artist merge):

* `entity_merge_ops`: entity_type song/album, kind 'separation', per-kind unique indexes.
* `entity_separation_rules` (derived from active separations), `entity_merge_overrides` (host
  audit), `entity_row_projection` + `entity_bucket_primary` (search/eligibility read models).
* identity index columns for song/album atoms; `entity_identity_words.field`.
* `entity_item_merge_commit` is the ONLY new function the API role may run. `entity_separate`,
  the extended `entity_merge_undo`, `entity_effective_*`, `entity_projection_apply` are host only.
* Only `kind='merge'` ops feed `entity_effective_compute`; only `kind='separation'` feeds rules.

Supported rollback: image rollback WITHOUT downgrade (old code ignores new rows/tables). The
exceptional downgrade archives song/album/separation ops and override links.

Revision ID: 0011
Revises: 0010
"""

import importlib.util
from pathlib import Path

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

UUID_RE = "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"


def run(sql: str) -> None:
    op.get_bind().exec_driver_sql(sql)


def _prev():
    spec = importlib.util.spec_from_file_location(
        "md_migration_0010", Path(__file__).with_name("0010_entity_merge.py")
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


KEY_OK_FN = f"""
CREATE FUNCTION public.md_item_key_ok(p_key text) RETURNS boolean
LANGUAGE plpgsql IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $fn$
DECLARE v jsonb;
BEGIN
  IF p_key IS NULL THEN RETURN false; END IF;
  IF p_key ~ '{UUID_RE}' THEN RETURN true; END IF;
  IF left(p_key, 6) <> 'name:[' OR length(p_key) > 2100 THEN RETURN false; END IF;
  BEGIN
    v := substr(p_key, 6)::jsonb;
  EXCEPTION WHEN others THEN
    RETURN false;
  END;
  IF jsonb_typeof(v) <> 'array' THEN RETURN false; END IF;
  IF EXISTS (SELECT 1 FROM jsonb_array_elements(v) AS e WHERE jsonb_typeof(e) <> 'string') THEN
    RETURN false;
  END IF;
  IF jsonb_array_length(v) = 2 THEN
    RETURN (v ->> 0) <> '' AND (v ->> 1) <> '';
  END IF;
  IF jsonb_array_length(v) = 3 THEN
    RETURN (v ->> 0) = '' AND (v ->> 1) <> '' AND (v ->> 2) <> '';
  END IF;
  RETURN false;
END
$fn$"""

# --------------------------------------------------------------------------- compute / rebuild

COMPUTE_FN = f"""
CREATE FUNCTION public.entity_effective_compute(p_type text)
RETURNS TABLE (entity_type text, member_key text, canonical_key text, canonical_label text,
               meta_mbid uuid, depth smallint, display_name_key text, display_image_key text)
LANGUAGE plpgsql STABLE
SET search_path = pg_catalog, pg_temp
AS $fn$
#variable_conflict use_column
DECLARE
  v_edges integer;
  v_cap integer;
  v_hn jsonb := '{{}}'::jsonb;
  v_hi jsonb := '{{}}'::jsonb;
  r record;
BEGIN
  SELECT count(*) INTO v_edges FROM public.entity_merge_ops AS o
   WHERE o.entity_type = p_type AND o.status = 'active' AND o.kind = 'merge';
  v_cap := CASE WHEN p_type = 'artist' THEN 5000 ELSE 2000 END;
  IF v_edges > v_cap THEN
    RAISE EXCEPTION USING ERRCODE = 'MD409', MESSAGE = 'group_too_large';
  END IF;
  FOR r IN SELECT o.source_key, o.target_key, o.display_name_from, o.display_image_from
             FROM public.entity_merge_ops AS o
            WHERE o.entity_type = p_type AND o.status = 'active' AND o.kind = 'merge' ORDER BY o.op_id
  LOOP
    IF r.display_name_from = 'source' THEN
      v_hn := jsonb_set(v_hn, ARRAY[r.target_key], to_jsonb(coalesce(v_hn ->> r.source_key, r.source_key)));
    END IF;
    IF r.display_image_from = 'source' THEN
      v_hi := jsonb_set(v_hi, ARRAY[r.target_key], to_jsonb(coalesce(v_hi ->> r.source_key, r.source_key)));
    END IF;
  END LOOP;
  IF EXISTS (
    WITH RECURSIVE walk(member, cur, depth) AS (
      SELECT o.source_key, o.target_key, 1 FROM public.entity_merge_ops AS o
       WHERE o.entity_type = p_type AND o.status = 'active' AND o.kind = 'merge'
      UNION ALL
      SELECT w.member, o.target_key, w.depth + 1 FROM walk AS w
        JOIN public.entity_merge_ops AS o
          ON o.entity_type = p_type AND o.status = 'active' AND o.kind = 'merge' AND o.source_key = w.cur
       WHERE w.depth <= 500
    ) SELECT 1 FROM walk WHERE depth > 500
  ) THEN
    RAISE EXCEPTION USING ERRCODE = 'MD500', MESSAGE = 'graph_invalid';
  END IF;
  RETURN QUERY
  WITH RECURSIVE walk(member, cur, depth) AS (
    SELECT o.source_key, o.target_key, 1 FROM public.entity_merge_ops AS o
     WHERE o.entity_type = p_type AND o.status = 'active' AND o.kind = 'merge'
    UNION ALL
    SELECT w.member, o.target_key, w.depth + 1 FROM walk AS w
      JOIN public.entity_merge_ops AS o
        ON o.entity_type = p_type AND o.status = 'active' AND o.kind = 'merge' AND o.source_key = w.cur
     WHERE w.depth <= 500
  ), term AS (
    SELECT w.member, w.cur AS root, w.depth FROM walk AS w
     WHERE NOT EXISTS (SELECT 1 FROM public.entity_merge_ops AS o
                        WHERE o.entity_type = p_type AND o.status = 'active' AND o.kind = 'merge'
                          AND o.source_key = w.cur)
  ), members AS (
    SELECT t.member, t.root, t.depth FROM term AS t
    UNION SELECT t.root, t.root, 0 FROM term AS t
  ), rooted AS (
    SELECT DISTINCT m.root,
           coalesce(v_hn ->> m.root, m.root) AS name_key,
           coalesce(v_hi ->> m.root, m.root) AS image_key,
           CASE WHEN m.root ~ '{UUID_RE}' THEN m.root::uuid
                ELSE (SELECT CASE WHEN count(DISTINCT x.member) = 1 THEN min(x.member)::uuid END
                        FROM members AS x WHERE x.root = m.root AND x.member ~ '{UUID_RE}') END AS meta
      FROM members AS m
  )
  SELECT p_type, m.member, rt.root,
         coalesce(i.label, CASE WHEN left(rt.name_key, 5) = 'name:' THEN substr(rt.name_key, 6) ELSE rt.name_key END),
         rt.meta, m.depth::smallint, rt.name_key, rt.image_key
    FROM members AS m JOIN rooted AS rt ON rt.root = m.root
    LEFT JOIN public.entity_identity_index AS i ON i.entity_type = p_type AND i.key = rt.name_key;
END
$fn$"""

REBUILD_FN = """
CREATE FUNCTION public.entity_effective_rebuild(p_type text) RETURNS integer
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $fn$
#variable_conflict use_column
DECLARE v_rows integer; v_cap integer;
BEGIN
  v_cap := CASE WHEN p_type = 'artist' THEN 500 ELSE 100 END;
  IF EXISTS (SELECT 1 FROM public.entity_effective_compute(p_type) AS c
              GROUP BY c.canonical_key HAVING count(*) > v_cap) THEN
    RAISE EXCEPTION USING ERRCODE = 'MD409', MESSAGE = 'group_too_large';
  END IF;
  DELETE FROM public.entity_effective_map AS m WHERE m.entity_type = p_type;
  INSERT INTO public.entity_effective_map (entity_type, member_key, canonical_key, canonical_label,
         meta_mbid, depth, display_name_key, display_image_key)
  SELECT c.entity_type, c.member_key, c.canonical_key, c.canonical_label, c.meta_mbid, c.depth,
         c.display_name_key, c.display_image_key
    FROM public.entity_effective_compute(p_type) AS c;
  GET DIAGNOSTICS v_rows = ROW_COUNT;
  IF p_type IN ('song', 'album') THEN
    -- derived rules mirror the active separations (same transaction as the map)
    DELETE FROM public.entity_separation_rules AS s WHERE s.entity_type = p_type;
    INSERT INTO public.entity_separation_rules (entity_type, atom_lo, atom_hi, op_id)
    SELECT o.entity_type, o.source_key, o.target_key, o.op_id FROM public.entity_merge_ops AS o
     WHERE o.entity_type = p_type AND o.status = 'active' AND o.kind = 'separation';
    PERFORM public.entity_projection_apply(p_type);
  ELSIF p_type = 'artist' THEN
    -- artist merges/undo change the legacy keys of id-less songs/albums: the item projection is
    -- stale until the host/worker refresh (readers degrade to the manual map only)
    UPDATE public.entity_search_state AS s SET projection_ready = false, updated_at = now()
     WHERE s.entity_type IN ('song', 'album') AND s.projection_ready;
  END IF;
  RETURN v_rows;
END
$fn$"""

# --------------------------------------------------------------------------- partition / projection

PARTITION_FN = """
CREATE FUNCTION public.md_item_partition(
  p_type text, p_mode text, p_atoms text[], p_plays bigint[], p_pool text,
  p_extra_pins text[] DEFAULT '{}')
RETURNS TABLE (atom text, canon text)
LANGUAGE plpgsql STABLE
SET search_path = pg_catalog, pg_temp
AS $fn$
#variable_conflict use_column
DECLARE
  r record;
  v_comp text[] := '{}';
  v_anchor text;
  v_veto boolean;
  v_oa text[] := '{}';
  v_oc text[] := '{}';
  v_order text[];
  v_pin boolean;
  x text;
BEGIN
  -- one row per atom (plays summed), pinned first, then plays desc, then atom asc (C collation)
  SELECT array_agg(t.a ORDER BY (NOT t.pin), - t.plays, t.a COLLATE "C") INTO v_order FROM (
    SELECT u.a, sum(u.n) AS plays,
           EXISTS (SELECT 1 FROM public.entity_merge_ops AS o
                    WHERE o.entity_type = p_type AND o.status = 'active' AND o.kind = 'merge'
                      AND (o.source_key = u.a OR o.target_key = u.a)) OR u.a = ANY (p_extra_pins) AS pin
      FROM unnest(p_atoms, p_plays) AS u(a, n) GROUP BY u.a) AS t;
  IF v_order IS NULL THEN RETURN; END IF;
  IF p_mode = 'id' THEN
    v_anchor := coalesce((SELECT o FROM unnest(v_order) WITH ORDINALITY AS q(o, i)
                           WHERE left(o, 5) <> 'name:' ORDER BY i LIMIT 1), v_order[1]);
    v_comp := ARRAY[v_anchor];
    v_oa := ARRAY[v_anchor]; v_oc := ARRAY[v_anchor];
    FOREACH x IN ARRAY v_order LOOP
      IF x = v_anchor THEN CONTINUE; END IF;
      SELECT EXISTS (SELECT 1 FROM public.entity_merge_ops AS o
                      WHERE o.entity_type = p_type AND o.status = 'active' AND o.kind = 'merge'
                        AND (o.source_key = x OR o.target_key = x)) OR x = ANY (p_extra_pins) INTO v_pin;
      SELECT EXISTS (SELECT 1 FROM public.entity_separation_rules AS s
                      WHERE s.entity_type = p_type
                        AND ((s.atom_lo = x AND s.atom_hi = ANY (v_comp))
                          OR (s.atom_hi = x AND s.atom_lo = ANY (v_comp)))) INTO v_veto;
      v_oa := v_oa || x;
      IF v_pin OR v_veto THEN
        v_oc := v_oc || x;
      ELSE
        v_comp := v_comp || x;
        v_oc := v_oc || v_anchor;
      END IF;
    END LOOP;
  ELSE
    FOREACH x IN ARRAY v_order LOOP
      SELECT EXISTS (SELECT 1 FROM public.entity_merge_ops AS o
                      WHERE o.entity_type = p_type AND o.status = 'active' AND o.kind = 'merge'
                        AND (o.source_key = x OR o.target_key = x)) OR x = ANY (p_extra_pins) INTO v_pin;
      SELECT EXISTS (SELECT 1 FROM public.entity_separation_rules AS s
                      WHERE s.entity_type = p_type
                        AND ((s.atom_lo = x AND s.atom_hi = ANY (v_comp))
                          OR (s.atom_hi = x AND s.atom_lo = ANY (v_comp)))) INTO v_veto;
      IF v_pin THEN
        v_oa := v_oa || x; v_oc := v_oc || x;
      ELSIF v_veto THEN
        v_oa := v_oa || x; v_oc := v_oc || x;
      ELSE
        v_comp := v_comp || x;
      END IF;
    END LOOP;
    FOREACH x IN ARRAY v_comp LOOP
      v_oa := v_oa || x;
      v_oc := v_oc || p_pool;  -- 16.1(v): Grouped key whatever the pool size
    END LOOP;
  END IF;
  RETURN QUERY SELECT u.a, u.c FROM unnest(v_oa, v_oc) AS u(a, c);
END
$fn$"""

PROJECTION_APPLY_FN = """
CREATE FUNCTION public.entity_projection_apply(p_type text) RETURNS integer
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $fn$
#variable_conflict use_column
DECLARE
  v_key text;
  v_atoms text[];
  v_plays bigint[];
  v_rows integer := 0;
BEGIN
  IF p_type NOT IN ('song', 'album') THEN RETURN 0; END IF;
  -- 1. reset to the legacy (Phase 2) key
  UPDATE public.entity_row_projection AS p SET auto_key = p.legacy_key
   WHERE p.entity_type = p_type AND p.auto_key IS DISTINCT FROM p.legacy_key;
  -- 2. item stage only inside clusters that hold a separated or pinned atom
  FOR v_key IN
    SELECT DISTINCT p.legacy_key FROM public.entity_row_projection AS p
     WHERE p.entity_type = p_type AND p.atom IN (
       SELECT s.atom_lo FROM public.entity_separation_rules AS s WHERE s.entity_type = p_type
       UNION SELECT s.atom_hi FROM public.entity_separation_rules AS s WHERE s.entity_type = p_type
       UNION SELECT o.source_key FROM public.entity_merge_ops AS o
              WHERE o.entity_type = p_type AND o.status = 'active' AND o.kind = 'merge'
       UNION SELECT o.target_key FROM public.entity_merge_ops AS o
              WHERE o.entity_type = p_type AND o.status = 'active' AND o.kind = 'merge')
  LOOP
    SELECT array_agg(p.atom), array_agg(p.dominant_occurrences) INTO v_atoms, v_plays
      FROM public.entity_row_projection AS p WHERE p.entity_type = p_type AND p.legacy_key = v_key;
    UPDATE public.entity_row_projection AS p SET auto_key = x.canon
      FROM public.md_item_partition(p_type, CASE WHEN left(v_key, 5) = 'name:' THEN 'key' ELSE 'id' END,
                                    v_atoms, v_plays, v_key) AS x
     WHERE p.entity_type = p_type AND p.legacy_key = v_key AND p.atom = x.atom
       AND p.auto_key IS DISTINCT FROM x.canon;
    v_rows := v_rows + 1;
  END LOOP;
  -- 3. manual map last (one hop to the root)
  UPDATE public.entity_row_projection AS p SET row_key = p.auto_key
   WHERE p.entity_type = p_type AND p.row_key IS DISTINCT FROM p.auto_key;
  UPDATE public.entity_row_projection AS p SET row_key = m.canonical_key
    FROM public.entity_effective_map AS m
   WHERE p.entity_type = p_type AND m.entity_type = p_type AND m.member_key = p.auto_key
     AND p.row_key IS DISTINCT FROM m.canonical_key;
  RETURN v_rows;
END
$fn$"""

# --------------------------------------------------------------------------- liveness / atoms

LIVE_FN = f"""
CREATE FUNCTION public.entity_key_live(p_type text, p_key text) RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $fn$
#variable_conflict use_column
DECLARE
  v_ready boolean;
  v_proj boolean;
  v_root text;
  v_member text;
  v_members text[];
BEGIN
  SELECT s.index_ready, s.projection_ready INTO v_ready, v_proj
    FROM public.entity_search_state AS s WHERE s.entity_type = p_type;
  SELECT m.canonical_key INTO v_root FROM public.entity_effective_map AS m
   WHERE m.entity_type = p_type AND m.member_key = p_key;
  v_root := coalesce(v_root, p_key);
  IF p_type IN ('song', 'album') THEN
    -- §2.2: some atom projecting to the key (or a member key of its group) has listens
    SELECT array_agg(k) INTO v_members FROM (
      SELECT v_root AS k UNION SELECT m.member_key FROM public.entity_effective_map AS m
       WHERE m.entity_type = p_type AND m.canonical_key = v_root) AS q;
    IF coalesce(v_proj, false) AND EXISTS (
         SELECT 1 FROM public.entity_row_projection AS p
          WHERE p.entity_type = p_type AND p.row_key = v_root AND p.dominant_occurrences > 0) THEN
      RETURN true;
    END IF;
    RETURN EXISTS (
      SELECT 1 FROM public.entity_identity_index AS i
       WHERE i.entity_type = p_type AND i.listens > 0 AND i.key = ANY (v_members)
         AND (NOT coalesce(v_proj, false)
              OR NOT EXISTS (SELECT 1 FROM public.entity_row_projection AS p
                              WHERE p.entity_type = p_type AND p.atom = i.key)));
  END IF;
  IF coalesce(v_ready, false) THEN
    RETURN EXISTS (
      SELECT 1 FROM public.entity_identity_index AS i
       WHERE i.entity_type = p_type AND i.listens > 0
         AND (i.key = v_root OR i.key IN (SELECT m.member_key FROM public.entity_effective_map AS m
                                           WHERE m.entity_type = p_type AND m.canonical_key = v_root)));
  END IF;
  FOR v_member IN SELECT v_root UNION SELECT m.member_key FROM public.entity_effective_map AS m
                   WHERE m.entity_type = p_type AND m.canonical_key = v_root
  LOOP
    IF v_member ~ '{UUID_RE}' THEN
      IF EXISTS (SELECT 1 FROM public.listen_artists AS a WHERE a.artist_mbid = v_member::uuid) THEN
        RETURN true;
      END IF;
    ELSIF EXISTS (SELECT 1 FROM public.listen_artists AS a
                   WHERE a.artist_mbid IS NULL AND 'name:' || public.md_fold(a.artist_name) = v_member)
       OR EXISTS (SELECT 1 FROM public.listens AS l
                   WHERE NOT EXISTS (SELECT 1 FROM public.listen_artists AS a WHERE a.listen_id = l.id)
                     AND 'name:' || public.md_fold(l.artist_name) = v_member) THEN
      RETURN true;
    END IF;
  END LOOP;
  RETURN false;
END
$fn$"""

GROUP_ATOMS_FN = """
CREATE FUNCTION public.entity_group_atoms(p_type text, p_root text, p_cap integer)
RETURNS SETOF text
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $fn$
  -- atoms whose (post manual map) row key is the root's: the whole group (§6.4); cap+1 rows max
  SELECT q.atom FROM (SELECT DISTINCT p.atom FROM public.entity_row_projection AS p
                       WHERE p.entity_type = p_type AND p.row_key = p_root) AS q
   ORDER BY q.atom COLLATE "C" LIMIT p_cap + 1
$fn$"""

GROUP_CONFLICTS_FN = """
CREATE FUNCTION public.md_item_group_conflicts(p_type text, p_root text) RETURNS bigint[]
LANGUAGE sql STABLE
SET search_path = pg_catalog, pg_temp
AS $fn$
  -- ALL active separations with both atoms inside the group of `p_root` (16.2), capped at 201
  SELECT coalesce(array_agg(x.op_id ORDER BY x.op_id), '{}'::bigint[]) FROM (
    SELECT s.op_id FROM public.entity_separation_rules AS s
     WHERE s.entity_type = p_type
       AND s.atom_lo IN (SELECT p.atom FROM public.entity_row_projection AS p
                          WHERE p.entity_type = p_type AND p.row_key = p_root)
       AND s.atom_hi IN (SELECT p.atom FROM public.entity_row_projection AS p
                          WHERE p.entity_type = p_type AND p.row_key = p_root)
     ORDER BY s.op_id LIMIT 201) AS x
$fn$"""

OVERLAY_FN = """
CREATE FUNCTION public.entity_item_merge_overlay(p_type text, p_source text, p_target text)
RETURNS bigint[]
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $fn$
#variable_conflict use_column
DECLARE
  v_key text;
  v_atoms text[];
  v_plays bigint[];
  v_grp text[];
  v_changed text[];
  v_part text[];
BEGIN
  IF p_type IS NULL OR p_type NOT IN ('song', 'album') OR p_source IS NULL OR p_target IS NULL
     OR p_source = p_target OR NOT public.md_item_key_ok(p_source) OR NOT public.md_item_key_ok(p_target) THEN
    RAISE EXCEPTION USING ERRCODE = 'MD400', MESSAGE = 'invalid_request';
  END IF;
  IF NOT coalesce((SELECT s.projection_ready FROM public.entity_search_state AS s
                    WHERE s.entity_type = p_type), false) THEN
    RAISE EXCEPTION USING ERRCODE = 'MD503', MESSAGE = 'search_unavailable';
  END IF;
  -- READ-ONLY prospective projection: the commit's own partition function (md_item_partition) run on
  -- the clusters that hold the two new pins, with the pins as an extra input; no write, no lock, no
  -- sequence. Everything else keeps its current row key (source group -> target root).
  SELECT coalesce(array_agg(DISTINCT p.legacy_key), '{}') INTO v_changed
    FROM public.entity_row_projection AS p
   WHERE p.entity_type = p_type AND p.atom IN (p_source, p_target);
  SELECT coalesce(array_agg(DISTINCT p.atom), '{}') INTO v_grp
    FROM public.entity_row_projection AS p
   WHERE p.entity_type = p_type AND p.row_key IN (p_source, p_target)
     AND p.legacy_key <> ALL (v_changed);
  FOREACH v_key IN ARRAY v_changed LOOP
    SELECT array_agg(p.atom), array_agg(p.dominant_occurrences) INTO v_atoms, v_plays
      FROM public.entity_row_projection AS p WHERE p.entity_type = p_type AND p.legacy_key = v_key;
    SELECT coalesce(array_agg(x.atom), '{}') INTO v_part
      FROM public.md_item_partition(p_type, CASE WHEN left(v_key, 5) = 'name:' THEN 'key' ELSE 'id' END,
                                    v_atoms, v_plays, v_key, ARRAY[p_source, p_target]) AS x
     WHERE coalesce((SELECT m.canonical_key FROM public.entity_effective_map AS m
                      WHERE m.entity_type = p_type AND m.member_key = x.canon), x.canon)
           IN (p_source, p_target);
    v_grp := v_grp || v_part;
  END LOOP;
  RETURN (SELECT coalesce(array_agg(x.op_id ORDER BY x.op_id), '{}'::bigint[]) FROM (
    SELECT s.op_id FROM public.entity_separation_rules AS s
     WHERE s.entity_type = p_type AND s.atom_lo = ANY (v_grp) AND s.atom_hi = ANY (v_grp)
     ORDER BY s.op_id LIMIT 201) AS x);
END
$fn$"""

# --------------------------------------------------------------------------- commit

ITEM_COMMIT_FN = """
CREATE FUNCTION public.entity_item_merge_commit(
  p_type text, p_source text, p_target text, p_idem uuid, p_expected_version bigint,
  p_token_ok boolean, p_name_from text, p_image_from text, p_override_ids bigint[],
  p_override_match boolean DEFAULT true)
RETURNS TABLE (operation_id bigint, source_key text, target_key text, canonical_key text,
               mapping_version bigint, replayed boolean, status text, display_name_from text,
               display_image_from text, display_name_key text, display_image_key text,
               entity_type text, overridden_separation_ids bigint[])
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $fn$
#variable_conflict use_column
DECLARE
  v_name_from text := coalesce(p_name_from, 'target');
  v_image_from text := coalesce(p_image_from, 'target');
  v_ids bigint[];
  v_version bigint;
  v_digest bytea;
  v_op public.entity_merge_ops%%ROWTYPE;
  v_root text;
  v_edges integer;
  v_nk text;
  v_ik text;
  v_new bigint;
  v_proj boolean;
  v_a text[];
  v_b text[];
  v_conf bigint[];
  v_missing bigint[];
  v_distinct integer;
  v_pkeys text[];
  v_depth integer;
BEGIN
  IF p_type IS NULL OR p_type NOT IN ('song', 'album') THEN
    RAISE EXCEPTION USING ERRCODE = 'MD400', MESSAGE = 'invalid_request';
  END IF;
  v_ids := coalesce(ARRAY(SELECT DISTINCT u FROM unnest(coalesce(p_override_ids, '{}'::bigint[])) AS u ORDER BY u), '{}'::bigint[]);
  IF p_source IS NULL OR p_target IS NULL OR p_idem IS NULL OR p_expected_version IS NULL
     OR p_source = p_target OR v_name_from NOT IN ('source', 'target')
     OR v_image_from NOT IN ('source', 'target') OR cardinality(v_ids) > 200
     OR NOT public.md_item_key_ok(p_source) OR NOT public.md_item_key_ok(p_target) THEN
    RAISE EXCEPTION USING ERRCODE = 'MD400', MESSAGE = 'invalid_request';
  END IF;
  v_digest := sha256(convert_to(
    '2:v3'
    || octet_length(convert_to(p_type, 'UTF8'))::text || ':' || p_type
    || octet_length(convert_to(p_source, 'UTF8'))::text || ':' || p_source
    || octet_length(convert_to(p_target, 'UTF8'))::text || ':' || p_target
    || octet_length(convert_to(v_name_from, 'UTF8'))::text || ':' || v_name_from
    || octet_length(convert_to(v_image_from, 'UTF8'))::text || ':' || v_image_from
    || octet_length(convert_to(array_to_string(v_ids, ','), 'UTF8'))::text || ':' || array_to_string(v_ids, ','),
    'UTF8'));
  PERFORM set_config('lock_timeout', '3000', true);
  INSERT INTO public.data_generation (id) VALUES (1) ON CONFLICT (id) DO NOTHING;
  SELECT g.identity_generation INTO v_version FROM public.data_generation AS g WHERE g.id = 1 FOR UPDATE;
  -- 1. idempotent replay (never mutates, never bumps; works for expired token / stale version)
  SELECT * INTO v_op FROM public.entity_merge_ops AS o WHERE o.idempotency_key = p_idem;
  IF FOUND THEN
    IF v_op.request_digest <> v_digest OR v_op.entity_type <> p_type OR v_op.kind <> 'merge' THEN
      RAISE EXCEPTION USING ERRCODE = 'MD409', MESSAGE = 'idempotency_conflict';
    END IF;
    RETURN QUERY SELECT v_op.op_id, v_op.source_key, v_op.target_key, v_op.target_key,
      v_op.version_at_create, true, v_op.status, v_op.display_name_from, v_op.display_image_from,
      v_op.display_name_key, v_op.display_image_key, v_op.entity_type,
      coalesce(ARRAY(SELECT x.separation_op_id FROM public.entity_merge_overrides AS x
                      WHERE x.op_id = v_op.op_id ORDER BY x.separation_op_id), '{}'::bigint[]);
    RETURN;
  END IF;
  -- 1b. fail closed: membership (the projection) must be ready for ANY new item mutation (B2)
  IF NOT coalesce((SELECT s.projection_ready FROM public.entity_search_state AS s
                    WHERE s.entity_type = p_type), false) THEN
    RAISE EXCEPTION USING ERRCODE = 'MD503', MESSAGE = 'search_unavailable';
  END IF;
  -- 2. signed token + graph version (global generation)
  IF p_token_ok IS NOT TRUE OR p_expected_version <> v_version THEN
    RAISE EXCEPTION USING ERRCODE = 'MD409', MESSAGE = 'stale_preview';
  END IF;
  -- 2b. override set must equal the verified token's `sp` (16.5: after verify, before everything else)
  IF p_override_match IS NOT TRUE THEN
    RAISE EXCEPTION USING ERRCODE = 'MD400', MESSAGE = 'invalid_request';
  END IF;
  -- 3. override ids must be active same-type separations (others rejected)
  IF EXISTS (SELECT 1 FROM unnest(v_ids) AS u
              WHERE NOT EXISTS (SELECT 1 FROM public.entity_merge_ops AS o
                                 WHERE o.op_id = u AND o.entity_type = p_type
                                   AND o.kind = 'separation' AND o.status = 'active')) THEN
    RAISE EXCEPTION USING ERRCODE = 'MD400', MESSAGE = 'invalid_request';
  END IF;
  -- 4. both endpoints (their groups) live
  IF NOT public.entity_key_live(p_type, p_source) OR NOT public.entity_key_live(p_type, p_target) THEN
    RAISE EXCEPTION USING ERRCODE = 'MD404',
      MESSAGE = CASE WHEN p_type = 'song' THEN 'song_not_found' ELSE 'album_not_found' END;
  END IF;
  -- 5. cycle (precise message) before canonical checks
  WITH RECURSIVE up(k, depth) AS (
    SELECT p_target, 0
    UNION ALL
    SELECT o.target_key, u.depth + 1 FROM up AS u
      JOIN public.entity_merge_ops AS o
        ON o.entity_type = p_type AND o.status = 'active' AND o.kind = 'merge' AND o.source_key = u.k
     WHERE u.depth < 70
  ) SELECT u.k INTO v_root FROM up AS u ORDER BY u.depth DESC LIMIT 1;
  IF v_root = p_source THEN
    RAISE EXCEPTION USING ERRCODE = 'MD409', MESSAGE = 'cycle';
  END IF;
  -- 6. both ends must be roots; the server never re-targets
  SELECT o.target_key INTO v_root FROM public.entity_merge_ops AS o
   WHERE o.entity_type = p_type AND o.status = 'active' AND o.kind = 'merge' AND o.source_key = p_source;
  IF FOUND THEN
    RAISE EXCEPTION USING ERRCODE = 'MD409', MESSAGE = 'source_not_canonical',
      DETAIL = (SELECT m.canonical_key FROM public.entity_effective_map AS m
                 WHERE m.entity_type = p_type AND m.member_key = p_source);
  END IF;
  SELECT o.target_key INTO v_root FROM public.entity_merge_ops AS o
   WHERE o.entity_type = p_type AND o.status = 'active' AND o.kind = 'merge' AND o.source_key = p_target;
  IF FOUND THEN
    RAISE EXCEPTION USING ERRCODE = 'MD409', MESSAGE = 'target_not_canonical',
      DETAIL = (SELECT m.canonical_key FROM public.entity_effective_map AS m
                 WHERE m.entity_type = p_type AND m.member_key = p_target);
  END IF;
  -- 7. eligibility of the SOURCE (§3.3 rule 3): id-less Pair key whose bucket has >1 primary identity
  SELECT s.projection_ready INTO v_proj FROM public.entity_search_state AS s WHERE s.entity_type = p_type;
  IF left(p_source, 6) = 'name:[' AND jsonb_array_length(substr(p_source, 6)::jsonb) = 2 THEN
    IF NOT coalesce(v_proj, false) THEN
      RAISE EXCEPTION USING ERRCODE = 'MD409', MESSAGE = 'source_unavailable', DETAIL = 'check_unavailable';
    END IF;
    SELECT b.distinct_primary, b.primary_keys INTO v_distinct, v_pkeys
      FROM public.entity_bucket_primary AS b WHERE b.entity_type = p_type AND b.bucket_key = p_source;
    IF FOUND THEN
      IF v_distinct > 3 OR (SELECT count(DISTINCT coalesce(m.canonical_key, k))
                              FROM unnest(v_pkeys) AS k
                              LEFT JOIN public.entity_effective_map AS m
                                ON m.entity_type = 'artist' AND m.member_key = k) > 1 THEN
        RAISE EXCEPTION USING ERRCODE = 'MD409', MESSAGE = 'source_unavailable', DETAIL = 'ambiguous_artist';
      END IF;
    END IF;
  END IF;
  -- 8. size caps (edges here; group size inside the rebuild; depth <= 32)
  SELECT count(*) INTO v_edges FROM public.entity_merge_ops AS o
   WHERE o.entity_type = p_type AND o.status = 'active' AND o.kind = 'merge';
  IF v_edges >= 2000 THEN
    RAISE EXCEPTION USING ERRCODE = 'MD409', MESSAGE = 'group_too_large';
  END IF;
  WITH RECURSIVE up(k, depth) AS (
    SELECT p_target, 0
    UNION ALL
    SELECT o.target_key, u.depth + 1 FROM up AS u
      JOIN public.entity_merge_ops AS o
        ON o.entity_type = p_type AND o.status = 'active' AND o.kind = 'merge' AND o.source_key = u.k
     WHERE u.depth < 70
  ), down(k, depth) AS (
    SELECT p_source, 0
    UNION ALL
    SELECT o.source_key, d.depth + 1 FROM down AS d
      JOIN public.entity_merge_ops AS o
        ON o.entity_type = p_type AND o.status = 'active' AND o.kind = 'merge' AND o.target_key = d.k
     WHERE d.depth < 70
  ) SELECT (SELECT max(depth) FROM up) + 1 + (SELECT max(depth) FROM down) INTO v_depth;
  IF v_depth > 32 THEN
    RAISE EXCEPTION USING ERRCODE = 'MD409', MESSAGE = 'group_too_large';
  END IF;
  SELECT array_agg(a) INTO v_a FROM public.entity_group_atoms(p_type, p_source, 200) AS a;
  SELECT array_agg(a) INTO v_b FROM public.entity_group_atoms(p_type, p_target, 200) AS a;
  IF cardinality(coalesce(v_a, '{}')) > 200 OR cardinality(coalesce(v_b, '{}')) > 200 THEN
    RAISE EXCEPTION USING ERRCODE = 'MD409', MESSAGE = 'group_too_large', DETAIL = 'atoms';
  END IF;
  -- holders resolved NOW so replay can return them verbatim
  SELECT coalesce((SELECT m.display_name_key FROM public.entity_effective_map AS m
                    WHERE m.entity_type = p_type AND m.member_key = (CASE WHEN v_name_from = 'source' THEN p_source ELSE p_target END)),
                  CASE WHEN v_name_from = 'source' THEN p_source ELSE p_target END) INTO v_nk;
  SELECT coalesce((SELECT m.display_image_key FROM public.entity_effective_map AS m
                    WHERE m.entity_type = p_type AND m.member_key = (CASE WHEN v_image_from = 'source' THEN p_source ELSE p_target END)),
                  CASE WHEN v_image_from = 'source' THEN p_source ELSE p_target END) INTO v_ik;
  v_new := v_version + 1;
  INSERT INTO public.entity_merge_ops (entity_type, kind, source_key, target_key, idempotency_key,
         request_digest, created_via, display_name_from, display_image_from, display_name_key,
         display_image_key, version_at_create)
  VALUES (p_type, 'merge', p_source, p_target, p_idem, v_digest, 'editor', v_name_from, v_image_from,
          v_nk, v_ik, v_new)
  RETURNING * INTO v_op;
  PERFORM public.entity_effective_rebuild(p_type);
  -- 9. PROSPECTIVE conflicts (16.2): the rebuild applied the new pins, so the resulting group is the
  -- projection's own; ALL active separations with both atoms inside it must be acknowledged
  v_conf := public.md_item_group_conflicts(p_type, p_target);
  IF cardinality(v_conf) > 200 THEN
    RAISE EXCEPTION USING ERRCODE = 'MD409', MESSAGE = 'group_too_large', DETAIL = 'separation_conflicts';
  END IF;
  SELECT coalesce(array_agg(c ORDER BY c), '{}'::bigint[]) INTO v_missing
    FROM unnest(v_conf) AS c WHERE c <> ALL (v_ids);
  IF cardinality(v_missing) > 0 THEN
    RAISE EXCEPTION USING ERRCODE = 'MD409', MESSAGE = 'separation_conflict',
      DETAIL = array_to_string(v_missing, ',');
  END IF;
  INSERT INTO public.entity_merge_overrides (op_id, separation_op_id)
  SELECT v_op.op_id, c FROM unnest(v_conf) AS c;
  SELECT m.display_name_key, m.display_image_key INTO v_nk, v_ik FROM public.entity_effective_map AS m
   WHERE m.entity_type = p_type AND m.member_key = p_target;
  UPDATE public.entity_merge_ops AS o SET display_name_key = v_nk, display_image_key = v_ik
   WHERE o.op_id = v_op.op_id;
  UPDATE public.data_generation AS g SET identity_generation = v_new WHERE g.id = 1;
  RETURN QUERY SELECT v_op.op_id, p_source, p_target, p_target, v_new, false, 'active'::text,
    v_name_from, v_image_from, v_nk, v_ik, p_type, v_conf;
END
$fn$"""

# --------------------------------------------------------------------------- separate (host)

SEPARATE_FN = """
CREATE FUNCTION public.entity_separate(
  p_type text, p_a text, p_b text, p_reason text, p_undo_conflicting boolean)
RETURNS TABLE (operation_id bigint, created boolean, undone_op_ids bigint[], mapping_version bigint)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $fn$
#variable_conflict use_column
DECLARE
  v_lo text;
  v_hi text;
  v_version bigint;
  v_op public.entity_merge_ops%%ROWTYPE;
  v_ka text;
  v_kb text;
  v_ra text;
  v_rb text;
  v_conf bigint[];
  v_pathops bigint[];
  v_sorted_digest bytea;
BEGIN
  IF p_type IS NULL OR p_type NOT IN ('song', 'album') OR p_a IS NULL OR p_b IS NULL OR p_a = p_b
     OR NOT public.md_item_key_ok(p_a) OR NOT public.md_item_key_ok(p_b)
     OR (p_reason IS NOT NULL AND length(p_reason) > 200)
     OR (left(p_a, 9) = 'name:["",') OR (left(p_b, 9) = 'name:["",') THEN
    RAISE EXCEPTION USING ERRCODE = 'MD400', MESSAGE = 'invalid_request';
  END IF;
  v_lo := least(p_a COLLATE "C", p_b COLLATE "C");
  v_hi := greatest(p_a COLLATE "C", p_b COLLATE "C");
  INSERT INTO public.data_generation (id) VALUES (1) ON CONFLICT (id) DO NOTHING;
  SELECT g.identity_generation INTO v_version FROM public.data_generation AS g WHERE g.id = 1 FOR UPDATE;
  SELECT * INTO v_op FROM public.entity_merge_ops AS o
   WHERE o.entity_type = p_type AND o.kind = 'separation' AND o.status = 'active'
     AND o.source_key = v_lo AND o.target_key = v_hi;
  IF FOUND THEN  -- idempotent per unordered pair: no write, no bump
    RETURN QUERY SELECT v_op.op_id, false, '{}'::bigint[], v_version;
    RETURN;
  END IF;
  IF NOT coalesce((SELECT s.projection_ready FROM public.entity_search_state AS s
                    WHERE s.entity_type = p_type), false) THEN
    RAISE EXCEPTION USING ERRCODE = 'MD503', MESSAGE = 'search_unavailable';
  END IF;
  -- both atoms must be live: index row with listens (atoms are keyed by themselves)
  IF (SELECT count(*) FROM public.entity_identity_index AS i
       WHERE i.entity_type = p_type AND i.key IN (v_lo, v_hi) AND i.listens > 0) < 2 THEN
    RAISE EXCEPTION USING ERRCODE = 'MD404', MESSAGE = 'atom_not_found';
  END IF;
  -- active manual groups that already contain both atoms (through ANY pair of their memberships):
  -- ops on the forest path between the auto keys
  v_conf := '{}'::bigint[];
  FOR v_ka, v_kb IN
    SELECT DISTINCT a.k, b.k FROM
      (SELECT p.auto_key AS k FROM public.entity_row_projection AS p
        WHERE p.entity_type = p_type AND p.atom = v_lo
       UNION SELECT v_lo WHERE NOT EXISTS (SELECT 1 FROM public.entity_row_projection AS p
                                            WHERE p.entity_type = p_type AND p.atom = v_lo)) AS a,
      (SELECT p.auto_key AS k FROM public.entity_row_projection AS p
        WHERE p.entity_type = p_type AND p.atom = v_hi
       UNION SELECT v_hi WHERE NOT EXISTS (SELECT 1 FROM public.entity_row_projection AS p
                                            WHERE p.entity_type = p_type AND p.atom = v_hi)) AS b
  LOOP
    SELECT coalesce(m.canonical_key, v_ka) INTO v_ra FROM (SELECT 1) AS d
      LEFT JOIN public.entity_effective_map AS m ON m.entity_type = p_type AND m.member_key = v_ka;
    SELECT coalesce(m.canonical_key, v_kb) INTO v_rb FROM (SELECT 1) AS d
      LEFT JOIN public.entity_effective_map AS m ON m.entity_type = p_type AND m.member_key = v_kb;
    IF v_ra = v_rb AND v_ka <> v_kb THEN
      WITH RECURSIVE ua(k, op_id, depth) AS (
        SELECT v_ka, NULL::bigint, 0
        UNION ALL
        SELECT o.target_key, o.op_id, u.depth + 1 FROM ua AS u
          JOIN public.entity_merge_ops AS o
            ON o.entity_type = p_type AND o.status = 'active' AND o.kind = 'merge' AND o.source_key = u.k
         WHERE u.depth < 70
      ), ub(k, op_id, depth) AS (
        SELECT v_kb, NULL::bigint, 0
        UNION ALL
        SELECT o.target_key, o.op_id, u.depth + 1 FROM ub AS u
          JOIN public.entity_merge_ops AS o
            ON o.entity_type = p_type AND o.status = 'active' AND o.kind = 'merge' AND o.source_key = u.k
         WHERE u.depth < 70
      ), pathops AS (
        (SELECT a.op_id FROM ua AS a WHERE a.op_id IS NOT NULL EXCEPT SELECT b.op_id FROM ub AS b WHERE b.op_id IS NOT NULL)
        UNION
        (SELECT b.op_id FROM ub AS b WHERE b.op_id IS NOT NULL EXCEPT SELECT a.op_id FROM ua AS a WHERE a.op_id IS NOT NULL)
      ) SELECT coalesce(array_agg(DISTINCT x.op_id ORDER BY x.op_id), '{}'::bigint[]) INTO v_pathops FROM pathops AS x;
      v_conf := ARRAY(SELECT DISTINCT u FROM unnest(v_conf || v_pathops) AS u ORDER BY u);
    END IF;
  END LOOP;
  IF cardinality(v_conf) > 0 THEN
    IF NOT coalesce(p_undo_conflicting, false) THEN
      RAISE EXCEPTION USING ERRCODE = 'MD409', MESSAGE = 'conflicts_with_merges',
        DETAIL = array_to_string(v_conf, ',');
    END IF;
    UPDATE public.entity_merge_ops AS o
       SET status = 'undone', undone_at = now(), undone_reason = 'separation_created'
     WHERE o.op_id = ANY (v_conf) AND o.status = 'active';
  END IF;
  v_sorted_digest := sha256(convert_to('separation|' || p_type || '|' || v_lo || '|' || v_hi, 'UTF8'));
  INSERT INTO public.entity_merge_ops (entity_type, kind, source_key, target_key, request_digest,
         created_via, display_name_key, display_image_key, version_at_create, scope)
  VALUES (p_type, 'separation', v_lo, v_hi, v_sorted_digest, 'host', v_lo, v_lo, v_version + 1,
          jsonb_build_object('reason', coalesce(p_reason, '')))
  RETURNING * INTO v_op;
  PERFORM public.entity_effective_rebuild(p_type);
  UPDATE public.data_generation AS g SET identity_generation = v_version + 1 WHERE g.id = 1;
  RETURN QUERY SELECT v_op.op_id, true, v_conf, v_version + 1;
END
$fn$"""

# --------------------------------------------------------------------------- undo / repair

UNDO_FN = """
CREATE FUNCTION public.entity_merge_undo(p_op_id bigint, p_reason text)
RETURNS TABLE (operation_id bigint, changed boolean, mapping_version bigint)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $fn$
#variable_conflict use_column
DECLARE
  v_version bigint;
  v_op public.entity_merge_ops%%ROWTYPE;
BEGIN
  IF p_reason IS NOT NULL AND length(p_reason) > 200 THEN
    RAISE EXCEPTION USING ERRCODE = 'MD400', MESSAGE = 'invalid_request';
  END IF;
  INSERT INTO public.data_generation (id) VALUES (1) ON CONFLICT (id) DO NOTHING;
  SELECT g.identity_generation INTO v_version FROM public.data_generation AS g WHERE g.id = 1 FOR UPDATE;
  SELECT * INTO v_op FROM public.entity_merge_ops AS o WHERE o.op_id = p_op_id FOR UPDATE;
  IF NOT FOUND THEN
    RAISE EXCEPTION USING ERRCODE = 'MD404', MESSAGE = 'operation_not_found';
  END IF;
  IF v_op.status = 'undone' THEN
    RETURN QUERY SELECT v_op.op_id, false, v_version;
    RETURN;
  END IF;
  -- fail closed (after the already-undone answer): a fresh song/album undo edits the graph and
  -- reapplies the projection, which must not happen over a stale membership
  IF v_op.entity_type IN ('song', 'album') AND NOT coalesce(
       (SELECT s.projection_ready FROM public.entity_search_state AS s
         WHERE s.entity_type = v_op.entity_type), false) THEN
    RAISE EXCEPTION USING ERRCODE = 'MD503', MESSAGE = 'search_unavailable';
  END IF;
  UPDATE public.entity_merge_ops AS o
     SET status = 'undone', undone_at = now(), undone_reason = p_reason WHERE o.op_id = p_op_id;
  -- rebuild recomputes the map AND (song/album) the separation rules and the item projection
  PERFORM public.entity_effective_rebuild(v_op.entity_type);
  UPDATE public.data_generation AS g SET identity_generation = v_version + 1 WHERE g.id = 1;
  RETURN QUERY SELECT v_op.op_id, true, v_version + 1;
END
$fn$"""

REPAIR_FN = """
CREATE FUNCTION public.entity_effective_repair(p_type text)
RETURNS TABLE (changed boolean, mapping_version bigint)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $fn$
#variable_conflict use_column
DECLARE
  v_version bigint;
  v_diff boolean;
  v_rules boolean := false;
BEGIN
  INSERT INTO public.data_generation (id) VALUES (1) ON CONFLICT (id) DO NOTHING;
  SELECT g.identity_generation INTO v_version FROM public.data_generation AS g WHERE g.id = 1 FOR UPDATE;
  IF EXISTS (SELECT 1 FROM public.entity_merge_ops AS a JOIN public.entity_merge_ops AS b
              ON b.entity_type = a.entity_type AND b.status = 'active' AND b.kind = 'merge'
             AND b.target_key = a.source_key
             WHERE a.entity_type = p_type AND a.status = 'active' AND a.kind = 'merge'
               AND b.op_id > a.op_id) THEN
    RAISE EXCEPTION USING ERRCODE = 'MD500', MESSAGE = 'invariant_violation';
  END IF;
  SELECT EXISTS (
    (SELECT c.member_key, c.canonical_key, c.canonical_label, c.meta_mbid, c.depth,
            c.display_name_key, c.display_image_key FROM public.entity_effective_compute(p_type) AS c
     EXCEPT SELECT m.member_key, m.canonical_key, m.canonical_label, m.meta_mbid, m.depth,
            m.display_name_key, m.display_image_key FROM public.entity_effective_map AS m WHERE m.entity_type = p_type)
    UNION ALL
    (SELECT m.member_key, m.canonical_key, m.canonical_label, m.meta_mbid, m.depth,
            m.display_name_key, m.display_image_key FROM public.entity_effective_map AS m WHERE m.entity_type = p_type
     EXCEPT SELECT c.member_key, c.canonical_key, c.canonical_label, c.meta_mbid, c.depth,
            c.display_name_key, c.display_image_key FROM public.entity_effective_compute(p_type) AS c)
  ) INTO v_diff;
  IF p_type IN ('song', 'album') THEN
    SELECT EXISTS (
      (SELECT o.source_key, o.target_key, o.op_id FROM public.entity_merge_ops AS o
        WHERE o.entity_type = p_type AND o.status = 'active' AND o.kind = 'separation'
       EXCEPT SELECT s.atom_lo, s.atom_hi, s.op_id FROM public.entity_separation_rules AS s WHERE s.entity_type = p_type)
      UNION ALL
      (SELECT s.atom_lo, s.atom_hi, s.op_id FROM public.entity_separation_rules AS s WHERE s.entity_type = p_type
       EXCEPT SELECT o.source_key, o.target_key, o.op_id FROM public.entity_merge_ops AS o
        WHERE o.entity_type = p_type AND o.status = 'active' AND o.kind = 'separation')
    ) INTO v_rules;
  END IF;
  IF v_diff OR v_rules THEN
    PERFORM public.entity_effective_rebuild(p_type);
    UPDATE public.data_generation AS g SET identity_generation = v_version + 1 WHERE g.id = 1;
    RETURN QUERY SELECT true, v_version + 1;
  ELSE
    RETURN QUERY SELECT false, v_version;
  END IF;
END
$fn$"""

NEW_SIGS = (
    "md_item_key_ok(text)",
    "md_item_group_conflicts(text, text)",
    "entity_item_merge_overlay(text, text, text)",
    "md_item_partition(text, text, text[], bigint[], text, text[])",
    "entity_projection_apply(text)",
    "entity_group_atoms(text, text, integer)",
    "entity_separate(text, text, text, text, boolean)",
    "entity_item_merge_commit(text, text, text, uuid, bigint, boolean, text, text, bigint[], boolean)",
)
REPLACED_SIGS = (
    "entity_effective_compute(text)",
    "entity_effective_rebuild(text)",
    "entity_key_live(text, text)",
    "entity_merge_undo(bigint, text)",
    "entity_effective_repair(text)",
)
ITEM_COMMIT_SIG = NEW_SIGS[-1]


def upgrade() -> None:
    # ---- entity_merge_ops: widen CHECKs, per-kind indexes
    run("ALTER TABLE public.entity_merge_ops DROP CONSTRAINT ck_entity_merge_ops_entity_type")
    run(
        "ALTER TABLE public.entity_merge_ops ADD CONSTRAINT ck_entity_merge_ops_entity_type "
        "CHECK (entity_type IN ('artist','song','album'))"
    )
    run("ALTER TABLE public.entity_merge_ops DROP CONSTRAINT ck_entity_merge_ops_kind")
    run(
        "ALTER TABLE public.entity_merge_ops ADD CONSTRAINT ck_entity_merge_ops_kind "
        "CHECK (kind IN ('merge','separation'))"
    )
    run(
        "ALTER TABLE public.entity_merge_ops ADD CONSTRAINT ck_entity_merge_ops_kind_type "
        "CHECK (kind = 'merge' OR entity_type IN ('song','album'))"
    )
    run(
        "ALTER TABLE public.entity_merge_ops ADD CONSTRAINT ck_entity_merge_ops_separation_order "
        "CHECK (kind <> 'separation' OR source_key < target_key COLLATE \"C\")"
    )
    run("DROP INDEX public.ux_merge_active_source")
    run(
        "CREATE UNIQUE INDEX ux_merge_active_source ON public.entity_merge_ops (entity_type, source_key) "
        "WHERE status = 'active' AND kind = 'merge'"
    )
    run(
        "CREATE UNIQUE INDEX ux_separation_active ON public.entity_merge_ops "
        "(entity_type, source_key, target_key) WHERE status = 'active' AND kind = 'separation'"
    )

    # ---- identity index: song/album atom columns
    for col in (
        "artist_fold text",
        "artist_label text",
        "artist_keys text[]",
        "album_label text",
        "track_count integer",
        "duration_ms integer",
    ):
        run(f"ALTER TABLE public.entity_identity_index ADD COLUMN {col}")
    run(
        "CREATE INDEX ix_entity_identity_index_artist_fold ON public.entity_identity_index "
        "(entity_type, artist_fold, fold) WHERE artist_fold IS NOT NULL"
    )
    run(
        "CREATE INDEX ix_entity_identity_index_artist_keys ON public.entity_identity_index "
        "USING gin (artist_keys) WHERE artist_keys IS NOT NULL"
    )
    run("ALTER TABLE public.entity_identity_words ADD COLUMN field smallint NOT NULL DEFAULT 0")
    run("ALTER TABLE public.entity_identity_words DROP CONSTRAINT pk_entity_identity_words")
    run(
        "ALTER TABLE public.entity_identity_words ADD CONSTRAINT pk_entity_identity_words "
        "PRIMARY KEY (entity_type, key, word, field)"
    )
    run(
        "ALTER TABLE public.entity_search_state ADD COLUMN projection_ready boolean NOT NULL DEFAULT false"
    )
    run(
        "INSERT INTO public.entity_search_state (entity_type, index_ready, projection_ready) "
        "SELECT t, NOT EXISTS (SELECT 1 FROM public.listens), NOT EXISTS (SELECT 1 FROM public.listens) "
        "FROM (VALUES ('song'), ('album')) AS v(t)"
    )

    # ---- new tables
    run("""
    CREATE TABLE public.entity_merge_overrides (
      op_id bigint NOT NULL REFERENCES public.entity_merge_ops (op_id),
      separation_op_id bigint NOT NULL REFERENCES public.entity_merge_ops (op_id),
      CONSTRAINT pk_entity_merge_overrides PRIMARY KEY (op_id, separation_op_id)
    )""")
    run("""
    CREATE TABLE public.entity_separation_rules (
      entity_type text NOT NULL,
      atom_lo text NOT NULL,
      atom_hi text NOT NULL,
      op_id bigint NOT NULL,
      CONSTRAINT pk_entity_separation_rules PRIMARY KEY (entity_type, atom_lo, atom_hi)
    )""")
    run(
        "CREATE INDEX ix_entity_separation_rules_hi ON public.entity_separation_rules (entity_type, atom_hi)"
    )
    run("""
    CREATE TABLE public.entity_row_projection (
      entity_type text NOT NULL,
      atom text NOT NULL,
      legacy_key text NOT NULL,
      auto_key text NOT NULL,
      row_key text NOT NULL,
      dominant_occurrences bigint NOT NULL DEFAULT 0,
      occurrences bigint NOT NULL DEFAULT 0,
      is_dominant boolean NOT NULL DEFAULT true,
      CONSTRAINT pk_entity_row_projection PRIMARY KEY (entity_type, atom, legacy_key),
      CONSTRAINT ck_entity_row_projection_entity_type CHECK (entity_type IN ('song','album'))
    )""")
    run(
        "CREATE INDEX ix_entity_row_projection_row ON public.entity_row_projection (entity_type, row_key)"
    )
    run(
        "CREATE INDEX ix_entity_row_projection_legacy ON public.entity_row_projection (entity_type, legacy_key)"
    )
    run("""
    CREATE TABLE public.entity_bucket_primary (
      entity_type text NOT NULL,
      bucket_key text NOT NULL,
      distinct_primary integer NOT NULL,
      primary_keys text[] NOT NULL DEFAULT '{}',
      CONSTRAINT pk_entity_bucket_primary PRIMARY KEY (entity_type, bucket_key),
      CONSTRAINT ck_entity_bucket_primary_entity_type CHECK (entity_type IN ('song','album')),
      CONSTRAINT ck_entity_bucket_primary_keys CHECK (cardinality(primary_keys) <= 3)
    )""")

    # ---- functions: replace the generic ones, add the item ones
    for sig in REPLACED_SIGS:
        run(f"DROP FUNCTION public.{sig}")
    for ddl in (
        KEY_OK_FN,
        COMPUTE_FN,
        PARTITION_FN,
        REBUILD_FN,
        PROJECTION_APPLY_FN,
        LIVE_FN,
        GROUP_ATOMS_FN,
        GROUP_CONFLICTS_FN,
        OVERLAY_FN,
        ITEM_COMMIT_FN,
        SEPARATE_FN,
        UNDO_FN,
        REPAIR_FN,
    ):
        run(ddl)
    for sig in NEW_SIGS + REPLACED_SIGS:
        run(f"REVOKE ALL ON FUNCTION public.{sig} FROM PUBLIC, music_api")
        run(f"GRANT EXECUTE ON FUNCTION public.{sig} TO music_writer")
    run(f"GRANT EXECUTE ON FUNCTION public.{ITEM_COMMIT_SIG} TO music_api")
    run(
        "GRANT EXECUTE ON FUNCTION public.entity_item_merge_overlay(text, text, text) TO music_api"
    )

    for table in (
        "entity_merge_overrides",
        "entity_separation_rules",
        "entity_row_projection",
        "entity_bucket_primary",
    ):
        run(f"REVOKE ALL ON public.{table} FROM PUBLIC, music_api")
        run(f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{table} TO music_writer")
    for table in ("entity_separation_rules", "entity_row_projection", "entity_bucket_primary"):
        run(f"GRANT SELECT ON public.{table} TO music_api")


def downgrade() -> None:
    # Archive song/album/separation ops and override links into 0011-owned archive tables (the 0010
    # archive stays free for the next downgrade step); fail closed if they already exist.
    run("""DO $$ BEGIN
      IF to_regclass('public.entity_merge_ops_archive_0011') IS NOT NULL
         OR to_regclass('public.entity_merge_overrides_archive') IS NOT NULL THEN
        RAISE EXCEPTION 'an 0011 archive table already exists; move or drop it deliberately before downgrading 0011';
      END IF; END $$""")
    run(
        "CREATE TABLE public.entity_merge_ops_archive_0011 AS "
        "SELECT * FROM public.entity_merge_ops WHERE entity_type IN ('song','album') OR kind = 'separation'"
    )
    run("REVOKE ALL ON public.entity_merge_ops_archive_0011 FROM PUBLIC, music_api")
    run(
        "CREATE TABLE public.entity_merge_overrides_archive AS SELECT * FROM public.entity_merge_overrides"
    )
    run("REVOKE ALL ON public.entity_merge_overrides_archive FROM PUBLIC, music_api")
    run("DELETE FROM public.entity_merge_overrides")
    run(
        "DELETE FROM public.entity_merge_ops WHERE entity_type IN ('song','album') OR kind = 'separation'"
    )
    run("DELETE FROM public.entity_effective_map WHERE entity_type IN ('song','album')")
    run("DELETE FROM public.entity_identity_index WHERE entity_type IN ('song','album')")
    run("DELETE FROM public.entity_identity_words WHERE entity_type IN ('song','album')")
    run("DELETE FROM public.entity_search_state WHERE entity_type IN ('song','album')")

    for sig in reversed(NEW_SIGS):
        run(f"DROP FUNCTION public.{sig}")
    for sig in REPLACED_SIGS:
        run(f"DROP FUNCTION public.{sig}")
    prev = _prev()
    for ddl in (
        prev.COMPUTE_FN,
        prev.REBUILD_FN,
        prev.LIVE_FN,
        prev.UNDO_FN,
        prev.REPAIR_FN,
    ):
        run(ddl)
    for sig in REPLACED_SIGS:
        run(f"REVOKE ALL ON FUNCTION public.{sig} FROM PUBLIC, music_api")
        run(f"GRANT EXECUTE ON FUNCTION public.{sig} TO music_writer")

    for table in (
        "entity_bucket_primary",
        "entity_row_projection",
        "entity_separation_rules",
        "entity_merge_overrides",
    ):
        run(f"DROP TABLE public.{table}")
    run("ALTER TABLE public.entity_search_state DROP COLUMN projection_ready")
    run("ALTER TABLE public.entity_identity_words DROP CONSTRAINT pk_entity_identity_words")
    run("ALTER TABLE public.entity_identity_words DROP COLUMN field")
    run(
        "ALTER TABLE public.entity_identity_words ADD CONSTRAINT pk_entity_identity_words "
        "PRIMARY KEY (entity_type, key, word)"
    )
    run("DROP INDEX public.ix_entity_identity_index_artist_keys")
    run("DROP INDEX public.ix_entity_identity_index_artist_fold")
    for col in (
        "duration_ms",
        "track_count",
        "album_label",
        "artist_keys",
        "artist_label",
        "artist_fold",
    ):
        run(f"ALTER TABLE public.entity_identity_index DROP COLUMN {col}")
    run("DROP INDEX public.ux_separation_active")
    run("DROP INDEX public.ux_merge_active_source")
    run(
        "CREATE UNIQUE INDEX ux_merge_active_source ON public.entity_merge_ops (entity_type, source_key) "
        "WHERE status = 'active'"
    )
    run("ALTER TABLE public.entity_merge_ops DROP CONSTRAINT ck_entity_merge_ops_separation_order")
    run("ALTER TABLE public.entity_merge_ops DROP CONSTRAINT ck_entity_merge_ops_kind_type")
    run("ALTER TABLE public.entity_merge_ops DROP CONSTRAINT ck_entity_merge_ops_kind")
    run(
        "ALTER TABLE public.entity_merge_ops ADD CONSTRAINT ck_entity_merge_ops_kind CHECK (kind IN ('merge'))"
    )
    run("ALTER TABLE public.entity_merge_ops DROP CONSTRAINT ck_entity_merge_ops_entity_type")
    run(
        "ALTER TABLE public.entity_merge_ops ADD CONSTRAINT ck_entity_merge_ops_entity_type "
        "CHECK (entity_type IN ('artist'))"
    )
