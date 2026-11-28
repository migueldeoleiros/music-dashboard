# ruff: noqa: E501
"""entity merge: durable merge ops, effective map, identity index/words/search state, definer functions

Contract: contracts/entity-merge.md (§3, §5, §11, §12). Artist merges only (generic names/CHECKs so
song/album are CHECK extensions).

* `entity_merge_ops` append-only operation records (host audit; the API role has NO grant).
* `entity_effective_map` derived group map, rebuilt in the SAME transaction as every op change.
* `entity_identity_index` / `entity_identity_words` / `entity_search_state`: bounded candidate
  search source (raw-derived, maintained by sync/rebuild; backfilled by the host tool).
* `data_generation.identity_generation`.
* `public.entity_merge_commit(...)`: the ONLY write the API role can run (SECURITY DEFINER);
  `entity_merge_undo` / `entity_effective_repair` / `entity_effective_rebuild` are owner-only.
* pg_trgm is attempted (guarded); the trigram index is built by the host tool, never here.

Supported rollback: image rollback WITHOUT downgrade (old code ignores the new tables/column).
Exceptional downgrade copies the merge records to `entity_merge_ops_archive` and fails closed if
that archive already exists (it never overwrites it).

Revision ID: 0010
Revises: 0009
"""

import json
import sys

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None

UUID_RE = "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
# Baked at migration time (frozen data, not an import of application code): full Unicode casefold
# and the Unicode whitespace set used by the readers' FOLD expression.
CASEFOLD = json.dumps(
    {chr(i): chr(i).casefold() for i in range(sys.maxunicode + 1) if chr(i).casefold() != chr(i)},
    ensure_ascii=True,
)
WHITESPACE = "".join(chr(i) for i in range(0x3100) if chr(i).isspace())


def run(sql: str) -> None:
    op.get_bind().exec_driver_sql(sql)


FOLD_FN = f"""
CREATE FUNCTION public.md_fold(p_text text) RETURNS text
LANGUAGE sql IMMUTABLE PARALLEL SAFE
SET search_path = pg_catalog, pg_temp
AS $fn$
  SELECT coalesce((SELECT string_agg(coalesce('{CASEFOLD}'::jsonb ->> ch, ch), '' ORDER BY ord)
           FROM regexp_split_to_table(btrim(normalize(p_text, NFKC), '{WHITESPACE}'), '')
                WITH ORDINALITY AS chars(ch, ord)), '')
$fn$"""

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
  v_hn jsonb := '{{}}'::jsonb;
  v_hi jsonb := '{{}}'::jsonb;
  r record;
BEGIN
  SELECT count(*) INTO v_edges FROM public.entity_merge_ops AS o
   WHERE o.entity_type = p_type AND o.status = 'active';
  IF v_edges > 5000 THEN
    RAISE EXCEPTION USING ERRCODE = 'MD409', MESSAGE = 'group_too_large';
  END IF;
  -- Display holders: latest explicit choice wins, ops applied in op_id order (contract 12.3).
  FOR r IN SELECT o.source_key, o.target_key, o.display_name_from, o.display_image_from
             FROM public.entity_merge_ops AS o
            WHERE o.entity_type = p_type AND o.status = 'active' ORDER BY o.op_id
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
       WHERE o.entity_type = p_type AND o.status = 'active'
      UNION ALL
      SELECT w.member, o.target_key, w.depth + 1 FROM walk AS w
        JOIN public.entity_merge_ops AS o
          ON o.entity_type = p_type AND o.status = 'active' AND o.source_key = w.cur
       WHERE w.depth <= 500
    ) SELECT 1 FROM walk WHERE depth > 500
  ) THEN
    -- defense in depth: a cycle (or a chain deeper than the 500-member group cap) must never be committed
    RAISE EXCEPTION USING ERRCODE = 'MD500', MESSAGE = 'graph_invalid';
  END IF;
  RETURN QUERY
  WITH RECURSIVE walk(member, cur, depth) AS (
    SELECT o.source_key, o.target_key, 1 FROM public.entity_merge_ops AS o
     WHERE o.entity_type = p_type AND o.status = 'active'
    UNION ALL
    SELECT w.member, o.target_key, w.depth + 1 FROM walk AS w
      JOIN public.entity_merge_ops AS o
        ON o.entity_type = p_type AND o.status = 'active' AND o.source_key = w.cur
     WHERE w.depth <= 500
  ), term AS (
    SELECT w.member, w.cur AS root, w.depth FROM walk AS w
     WHERE NOT EXISTS (SELECT 1 FROM public.entity_merge_ops AS o
                        WHERE o.entity_type = p_type AND o.status = 'active' AND o.source_key = w.cur)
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
DECLARE v_rows integer;
BEGIN
  IF EXISTS (SELECT 1 FROM public.entity_effective_compute(p_type) AS c
              GROUP BY c.canonical_key HAVING count(*) > 500) THEN
    RAISE EXCEPTION USING ERRCODE = 'MD409', MESSAGE = 'group_too_large';
  END IF;
  DELETE FROM public.entity_effective_map AS m WHERE m.entity_type = p_type;
  INSERT INTO public.entity_effective_map (entity_type, member_key, canonical_key, canonical_label,
         meta_mbid, depth, display_name_key, display_image_key)
  SELECT c.entity_type, c.member_key, c.canonical_key, c.canonical_label, c.meta_mbid, c.depth,
         c.display_name_key, c.display_image_key
    FROM public.entity_effective_compute(p_type) AS c;
  GET DIAGNOSTICS v_rows = ROW_COUNT;
  RETURN v_rows;
END
$fn$"""

LIVE_FN = f"""
CREATE FUNCTION public.entity_key_live(p_type text, p_key text) RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $fn$
#variable_conflict use_column
DECLARE
  v_ready boolean;
  v_root text;
  v_member text;
BEGIN
  SELECT s.index_ready INTO v_ready FROM public.entity_search_state AS s WHERE s.entity_type = p_type;
  SELECT m.canonical_key INTO v_root FROM public.entity_effective_map AS m
   WHERE m.entity_type = p_type AND m.member_key = p_key;
  v_root := coalesce(v_root, p_key);
  IF coalesce(v_ready, false) THEN
    RETURN EXISTS (
      SELECT 1 FROM public.entity_identity_index AS i
       WHERE i.entity_type = p_type AND i.listens > 0
         AND (i.key = v_root OR i.key IN (SELECT m.member_key FROM public.entity_effective_map AS m
                                           WHERE m.entity_type = p_type AND m.canonical_key = v_root)));
  END IF;
  -- Index not ready: keyed probes on the raw tables (slow path, bounded by the API statement timeout).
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

COMMIT_FN = f"""
CREATE FUNCTION public.entity_merge_commit(
  p_source text, p_target text, p_idem uuid, p_expected_version bigint, p_token_ok boolean,
  p_name_from text, p_image_from text)
RETURNS TABLE (operation_id bigint, source_key text, target_key text, canonical_key text,
               mapping_version bigint, replayed boolean, status text, display_name_from text,
               display_image_from text, display_name_key text, display_image_key text)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $fn$
#variable_conflict use_column
DECLARE
  c_type constant text := 'artist';
  v_name_from text := coalesce(p_name_from, 'target');
  v_image_from text := coalesce(p_image_from, 'target');
  v_version bigint;
  v_digest bytea;
  v_op public.entity_merge_ops%%ROWTYPE;
  v_root text;
  v_edges integer;
  v_nk text;
  v_ik text;
  v_new bigint;
BEGIN
  IF p_source IS NULL OR p_target IS NULL OR p_idem IS NULL OR p_expected_version IS NULL
     OR p_source = p_target OR v_name_from NOT IN ('source', 'target')
     OR v_image_from NOT IN ('source', 'target')
     OR NOT (p_source ~ '{UUID_RE}' OR (left(p_source, 5) = 'name:' AND length(p_source) BETWEEN 6 AND 1005))
     OR NOT (p_target ~ '{UUID_RE}' OR (left(p_target, 5) = 'name:' AND length(p_target) BETWEEN 6 AND 1005)) THEN
    RAISE EXCEPTION USING ERRCODE = 'MD400', MESSAGE = 'invalid_request';
  END IF;
  v_digest := sha256(convert_to(
    '2:v2' || '6:artist'
    || octet_length(convert_to(p_source, 'UTF8'))::text || ':' || p_source
    || octet_length(convert_to(p_target, 'UTF8'))::text || ':' || p_target
    || octet_length(convert_to(v_name_from, 'UTF8'))::text || ':' || v_name_from
    || octet_length(convert_to(v_image_from, 'UTF8'))::text || ':' || v_image_from, 'UTF8'));
  PERFORM set_config('lock_timeout', '3000', true);
  INSERT INTO public.data_generation (id) VALUES (1) ON CONFLICT (id) DO NOTHING;
  SELECT g.identity_generation INTO v_version FROM public.data_generation AS g WHERE g.id = 1 FOR UPDATE;
  -- 1. idempotent replay (never mutates, never bumps)
  SELECT * INTO v_op FROM public.entity_merge_ops AS o WHERE o.idempotency_key = p_idem;
  IF FOUND THEN
    IF v_op.request_digest <> v_digest THEN
      RAISE EXCEPTION USING ERRCODE = 'MD409', MESSAGE = 'idempotency_conflict';
    END IF;
    RETURN QUERY SELECT v_op.op_id, v_op.source_key, v_op.target_key, v_op.target_key,
      v_op.version_at_create, true, v_op.status, v_op.display_name_from, v_op.display_image_from,
      v_op.display_name_key, v_op.display_image_key;
    RETURN;
  END IF;
  -- 2. both endpoints (their groups) must have raw listens
  IF NOT public.entity_key_live(c_type, p_source) OR NOT public.entity_key_live(c_type, p_target) THEN
    RAISE EXCEPTION USING ERRCODE = 'MD404', MESSAGE = 'artist_not_found';
  END IF;
  -- 3. graph version pinned by the preview token
  IF p_token_ok IS NOT TRUE OR p_expected_version <> v_version THEN
    RAISE EXCEPTION USING ERRCODE = 'MD409', MESSAGE = 'stale_preview';
  END IF;
  -- 4. cycle (precise message) before canonical checks
  WITH RECURSIVE up(k, depth) AS (
    SELECT p_target, 0
    UNION ALL
    SELECT o.target_key, u.depth + 1 FROM up AS u
      JOIN public.entity_merge_ops AS o
        ON o.entity_type = c_type AND o.status = 'active' AND o.source_key = u.k
     WHERE u.depth < 70
  ) SELECT u.k INTO v_root FROM up AS u ORDER BY u.depth DESC LIMIT 1;
  IF v_root = p_source THEN
    RAISE EXCEPTION USING ERRCODE = 'MD409', MESSAGE = 'cycle';
  END IF;
  -- 5/6. both ends must be roots; the server never re-targets
  SELECT o.target_key INTO v_root FROM public.entity_merge_ops AS o
   WHERE o.entity_type = c_type AND o.status = 'active' AND o.source_key = p_source;
  IF FOUND THEN
    RAISE EXCEPTION USING ERRCODE = 'MD409', MESSAGE = 'source_not_canonical',
      DETAIL = (SELECT m.canonical_key FROM public.entity_effective_map AS m
                 WHERE m.entity_type = c_type AND m.member_key = p_source);
  END IF;
  SELECT o.target_key INTO v_root FROM public.entity_merge_ops AS o
   WHERE o.entity_type = c_type AND o.status = 'active' AND o.source_key = p_target;
  IF FOUND THEN
    RAISE EXCEPTION USING ERRCODE = 'MD409', MESSAGE = 'target_not_canonical',
      DETAIL = (SELECT m.canonical_key FROM public.entity_effective_map AS m
                 WHERE m.entity_type = c_type AND m.member_key = p_target);
  END IF;
  -- 7. size caps (edges here; group size inside the rebuild)
  SELECT count(*) INTO v_edges FROM public.entity_merge_ops AS o
   WHERE o.entity_type = c_type AND o.status = 'active';
  IF v_edges >= 5000 THEN
    RAISE EXCEPTION USING ERRCODE = 'MD409', MESSAGE = 'group_too_large';
  END IF;
  -- holders resolved NOW so replay can return them verbatim (contract 12.5.7)
  SELECT coalesce((SELECT m.display_name_key FROM public.entity_effective_map AS m
                    WHERE m.entity_type = c_type AND m.member_key = (CASE WHEN v_name_from = 'source' THEN p_source ELSE p_target END)),
                  CASE WHEN v_name_from = 'source' THEN p_source ELSE p_target END) INTO v_nk;
  SELECT coalesce((SELECT m.display_image_key FROM public.entity_effective_map AS m
                    WHERE m.entity_type = c_type AND m.member_key = (CASE WHEN v_image_from = 'source' THEN p_source ELSE p_target END)),
                  CASE WHEN v_image_from = 'source' THEN p_source ELSE p_target END) INTO v_ik;
  v_new := v_version + 1;
  INSERT INTO public.entity_merge_ops (entity_type, kind, source_key, target_key, idempotency_key,
         request_digest, created_via, display_name_from, display_image_from, display_name_key,
         display_image_key, version_at_create)
  VALUES (c_type, 'merge', p_source, p_target, p_idem, v_digest, 'editor', v_name_from, v_image_from,
          v_nk, v_ik, v_new)
  RETURNING * INTO v_op;
  PERFORM public.entity_effective_rebuild(c_type);
  -- the stored holders are the group's effective holders after the rebuild
  SELECT m.display_name_key, m.display_image_key INTO v_nk, v_ik FROM public.entity_effective_map AS m
   WHERE m.entity_type = c_type AND m.member_key = p_target;
  UPDATE public.entity_merge_ops AS o SET display_name_key = v_nk, display_image_key = v_ik
   WHERE o.op_id = v_op.op_id;
  UPDATE public.data_generation AS g SET identity_generation = v_new WHERE g.id = 1;
  RETURN QUERY SELECT v_op.op_id, p_source, p_target, p_target, v_new, false, 'active'::text,
    v_name_from, v_image_from, v_nk, v_ik;
END
$fn$"""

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
  UPDATE public.entity_merge_ops AS o
     SET status = 'undone', undone_at = now(), undone_reason = p_reason WHERE o.op_id = p_op_id;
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
BEGIN
  INSERT INTO public.data_generation (id) VALUES (1) ON CONFLICT (id) DO NOTHING;
  SELECT g.identity_generation INTO v_version FROM public.data_generation AS g WHERE g.id = 1 FOR UPDATE;
  -- root-only commit invariant: ops targeting t must precede t's own (active) source op
  IF EXISTS (SELECT 1 FROM public.entity_merge_ops AS a JOIN public.entity_merge_ops AS b
              ON b.entity_type = a.entity_type AND b.status = 'active' AND b.target_key = a.source_key
             WHERE a.entity_type = p_type AND a.status = 'active' AND b.op_id > a.op_id) THEN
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
  IF v_diff THEN
    PERFORM public.entity_effective_rebuild(p_type);
    UPDATE public.data_generation AS g SET identity_generation = v_version + 1 WHERE g.id = 1;
    RETURN QUERY SELECT true, v_version + 1;
  ELSE
    RETURN QUERY SELECT false, v_version;
  END IF;
END
$fn$"""


def upgrade() -> None:
    run(
        "ALTER TABLE public.data_generation ADD COLUMN identity_generation bigint NOT NULL DEFAULT 0"
    )
    run("""
    CREATE TABLE public.entity_merge_ops (
      op_id bigint GENERATED ALWAYS AS IDENTITY,
      entity_type text NOT NULL,
      kind text NOT NULL DEFAULT 'merge',
      source_key text NOT NULL,
      target_key text NOT NULL,
      status text NOT NULL DEFAULT 'active',
      idempotency_key uuid,
      request_digest bytea NOT NULL,
      created_at timestamptz NOT NULL DEFAULT now(),
      created_via text NOT NULL,
      undone_at timestamptz,
      undone_reason text,
      display_name_from text NOT NULL DEFAULT 'target',
      display_image_from text NOT NULL DEFAULT 'target',
      display_name_key text NOT NULL,
      display_image_key text NOT NULL,
      version_at_create bigint NOT NULL,
      scope jsonb NOT NULL DEFAULT '{}'::jsonb,
      CONSTRAINT pk_entity_merge_ops PRIMARY KEY (op_id),
      CONSTRAINT uq_entity_merge_ops_idempotency_key UNIQUE (idempotency_key),
      CONSTRAINT ck_entity_merge_ops_entity_type CHECK (entity_type IN ('artist')),
      CONSTRAINT ck_entity_merge_ops_kind CHECK (kind IN ('merge')),
      CONSTRAINT ck_entity_merge_ops_distinct CHECK (source_key <> target_key),
      CONSTRAINT ck_entity_merge_ops_status CHECK (status IN ('active','undone')),
      CONSTRAINT ck_entity_merge_ops_created_via CHECK (created_via IN ('editor','host')),
      CONSTRAINT ck_entity_merge_ops_reason CHECK (length(undone_reason) <= 200),
      CONSTRAINT ck_entity_merge_ops_name_from CHECK (display_name_from IN ('source','target')),
      CONSTRAINT ck_entity_merge_ops_image_from CHECK (display_image_from IN ('source','target'))
    )""")
    run(
        "CREATE UNIQUE INDEX ux_merge_active_source ON public.entity_merge_ops (entity_type, source_key) WHERE status = 'active'"
    )
    run(
        "CREATE INDEX ix_entity_merge_ops_target ON public.entity_merge_ops (entity_type, target_key) WHERE status = 'active'"
    )
    run("""
    CREATE TABLE public.entity_effective_map (
      entity_type text NOT NULL,
      member_key text NOT NULL,
      canonical_key text NOT NULL,
      canonical_label text NOT NULL,
      meta_mbid uuid,
      depth smallint NOT NULL,
      display_name_key text NOT NULL,
      display_image_key text NOT NULL,
      CONSTRAINT pk_entity_effective_map PRIMARY KEY (entity_type, member_key)
    )""")
    run(
        "CREATE INDEX ix_entity_effective_map_entity_type_canonical_key ON public.entity_effective_map (entity_type, canonical_key)"
    )
    run("""
    CREATE TABLE public.entity_identity_index (
      entity_type text NOT NULL,
      key text NOT NULL,
      kind text NOT NULL,
      mbid uuid,
      fold text NOT NULL,
      label text NOT NULL,
      labels text[] NOT NULL DEFAULT '{}',
      listens bigint NOT NULL DEFAULT 0,
      first_at timestamptz,
      last_at timestamptz,
      CONSTRAINT pk_entity_identity_index PRIMARY KEY (entity_type, key),
      CONSTRAINT ck_entity_identity_index_kind CHECK (kind IN ('mbid','name')),
      CONSTRAINT ck_entity_identity_index_labels CHECK (cardinality(labels) <= 5)
    )""")
    run(
        "CREATE INDEX ix_entity_identity_index_fold ON public.entity_identity_index (entity_type, fold text_pattern_ops)"
    )
    run("""
    CREATE TABLE public.entity_identity_words (
      entity_type text NOT NULL,
      word text NOT NULL,
      key text NOT NULL,
      CONSTRAINT pk_entity_identity_words PRIMARY KEY (entity_type, key, word)
    )""")
    run(
        "CREATE INDEX ix_entity_identity_words_word ON public.entity_identity_words (entity_type, word text_pattern_ops, key)"
    )
    run("""
    CREATE TABLE public.entity_search_state (
      entity_type text NOT NULL,
      index_ready boolean NOT NULL DEFAULT false,
      trgm_ready boolean NOT NULL DEFAULT false,
      backfill_cursor text,
      updated_at timestamptz NOT NULL DEFAULT now(),
      CONSTRAINT pk_entity_search_state PRIMARY KEY (entity_type)
    )""")
    # Empty database: the dual-write (sync/rebuild) keeps the index exact from the start.
    run(
        "INSERT INTO public.entity_search_state (entity_type, index_ready) "
        "SELECT 'artist', NOT EXISTS (SELECT 1 FROM public.listens)"
    )
    run("""
    DO $$ BEGIN
      CREATE EXTENSION IF NOT EXISTS pg_trgm;
    EXCEPTION WHEN insufficient_privilege OR undefined_file OR feature_not_supported THEN
      RAISE NOTICE 'pg_trgm unavailable: candidate search stays in prefix mode (host tool enable-search retries)';
    END $$""")

    for ddl in (FOLD_FN, COMPUTE_FN, REBUILD_FN, LIVE_FN, COMMIT_FN, UNDO_FN, REPAIR_FN):
        run(ddl)
    for sig in (
        "md_fold(text)",
        "entity_effective_compute(text)",
        "entity_effective_rebuild(text)",
        "entity_key_live(text, text)",
        "entity_merge_undo(bigint, text)",
        "entity_effective_repair(text)",
        "entity_merge_commit(text, text, uuid, bigint, boolean, text, text)",
    ):
        run(f"REVOKE ALL ON FUNCTION public.{sig} FROM PUBLIC, music_api")
    run(
        "GRANT EXECUTE ON FUNCTION public.entity_merge_commit(text, text, uuid, bigint, boolean, text, text) TO music_api"
    )
    # the owner/worker/host tool role (a non-owner in tests) runs everything; the API role only commit
    for sig in (
        "md_fold(text)",
        "entity_effective_compute(text)",
        "entity_effective_rebuild(text)",
        "entity_key_live(text, text)",
        "entity_merge_undo(bigint, text)",
        "entity_effective_repair(text)",
        "entity_merge_commit(text, text, uuid, bigint, boolean, text, text)",
    ):
        run(f"GRANT EXECUTE ON FUNCTION public.{sig} TO music_writer")

    for table in (
        "entity_merge_ops",
        "entity_effective_map",
        "entity_identity_index",
        "entity_identity_words",
        "entity_search_state",
    ):
        run(f"REVOKE ALL ON public.{table} FROM PUBLIC, music_api")
        run(f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{table} TO music_writer")
    for table in (
        "entity_effective_map",
        "entity_identity_index",
        "entity_identity_words",
        "entity_search_state",
    ):
        run(f"GRANT SELECT ON public.{table} TO music_api")
    run("GRANT SELECT ON public.data_generation TO music_api")


def downgrade() -> None:
    # Fail closed: never overwrite an archive left by an earlier downgrade.
    run(
        """DO $$ BEGIN
        IF to_regclass('public.entity_merge_ops_archive') IS NOT NULL THEN
          RAISE EXCEPTION 'entity_merge_ops_archive already exists; move or drop it deliberately before downgrading 0010';
        END IF; END $$"""
    )
    run("CREATE TABLE public.entity_merge_ops_archive AS SELECT * FROM public.entity_merge_ops")
    run("REVOKE ALL ON public.entity_merge_ops_archive FROM PUBLIC, music_api")
    for sig in (
        "entity_merge_commit(text, text, uuid, bigint, boolean, text, text)",
        "entity_effective_repair(text)",
        "entity_merge_undo(bigint, text)",
        "entity_key_live(text, text)",
        "entity_effective_rebuild(text)",
        "entity_effective_compute(text)",
        "md_fold(text)",
    ):
        run(f"DROP FUNCTION public.{sig}")
    for table in (
        "entity_search_state",
        "entity_identity_words",
        "entity_identity_index",
        "entity_effective_map",
        "entity_merge_ops",
    ):
        run(f"DROP TABLE public.{table}")
    run("ALTER TABLE public.data_generation DROP COLUMN identity_generation")
