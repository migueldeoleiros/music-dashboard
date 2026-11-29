// Song/album merge adapter. Contract: contracts/entity-merge-songs-albums.md §3, §8, §16.
// THIN ADAPTER: until the API track's generated types land (M1), the DTOs below are hand-typed from the contract
// fixtures. Switching to `components['schemas'][...]` must only touch this file.
import { getJson, isAmbiguousCommitFailure, MergeRequestError, postCommit, type CommitParams, type DisplaySide, type MatchClass } from './merge'

export type ItemType = 'song' | 'album'
export type UnavailableCode = 'missing_title' | 'missing_artist' | 'ambiguous_artist' | 'check_unavailable'
/** §3.1: exactly one of `merge_source_key` / `unavailable_code` is non-null. */
export type ItemAction = {
  entity_type: ItemType
  merge_source_key: string | null
  unavailable_code: UnavailableCode | null
  unavailable_reason: string | null
}
/** Rows of any DTO that may carry an action (`null`/absent where none applies, e.g. fixture mode). */
export type WithAction<T> = T & { action?: ItemAction | null }

/** §3.1 client-owned text when `action` is null/absent. Server reasons are shown verbatim, never remapped. */
export const MERGE_UNAVAILABLE_HERE = 'Merge is not available here.'
/** Shown only when an unavailable action arrives without reason text (never derived from the code). */
export const MERGE_UNAVAILABLE_GENERIC = 'This item cannot be merged right now.'

export type ItemScope = 'artist' | 'all'
export type ItemMergeCandidate = {
  key: string; label: string; kind: 'mbid' | 'name'; mbid: string | null; listens: number
  alternate_labels: string[]; matched_alias: string | null; match: MatchClass
  artists: string[]; album: string | null; first_year: number | null; last_year: number | null
  track_count: number | null; duration_ms: number | null; group_size: number; image_url: string | null
}
export type ItemMergeCandidates = { items: ItemMergeCandidate[]; truncated: boolean; search_mode: 'fuzzy' | 'prefix'; scope: ItemScope; mapping_version: string }
export type ItemMergeIdentity = Omit<ItemMergeCandidate, 'match' | 'matched_alias'> & {
  members: Array<{ key: string; label: string; artists: string[] }>; is_canonical: boolean; image_source: 'own' | 'fallback' | 'none'
}
export type SeparationAtom = { atom: string; label: string; artists: string[]; year: number | null }
export type SeparationPair = { separation_id: number; a: SeparationAtom; b: SeparationAtom }
export type ItemMergeWarning = {
  code: 'different_artist' | 'different_title' | 'group_moves' | 'separation_conflict'
  message: string; severity: 'info' | 'override_required'; separation_ids: number[]; pairs: SeparationPair[]
}
export type ItemMergePreview = {
  source: ItemMergeIdentity; target: ItemMergeIdentity; direction: 'source_into_target'; mapping_version: string
  impact: { listens_source: number; listens_target: number; group_size_after: number }
  warnings: ItemMergeWarning[]; preview_token: string; expires_in: number
  display_defaults: { name_from: DisplaySide; image_from: DisplaySide }
}
export type ItemMergeResult = {
  operation_id: number; source_key: string; target_key: string; canonical_key: string; mapping_version: string; replayed: boolean
  status: 'active' | 'undone'; display_name_from: DisplaySide; display_image_from: DisplaySide
  display_name_key: string; display_image_key: string; entity_type: ItemType; overridden_separation_ids: number[]
}

const root = (type: ItemType) => `/api/merges/${type === 'song' ? 'songs' : 'albums'}`

export function searchItemMergeCandidates(type: ItemType, sourceKey: string, q: string, scope: ItemScope, signal?: AbortSignal, limit = 10): Promise<ItemMergeCandidates> {
  return getJson('candidates', { source_key: sourceKey, q, limit: String(limit), scope }, signal, root(type))
}

export function previewItemMerge(type: ItemType, sourceKey: string, targetKey: string, signal?: AbortSignal): Promise<ItemMergePreview> {
  return getJson('preview', { source_key: sourceKey, target_key: targetKey }, signal, root(type))
}

/** The override warning of a preview, if any (§6.4). The ids sent on commit are exactly its `separation_ids`. */
export function overrideWarning(preview: ItemMergePreview): ItemMergeWarning | null {
  return preview.warnings.find(warning => warning.severity === 'override_required' || warning.code === 'separation_conflict') ?? null
}
export function overrideIds(preview: ItemMergePreview): number[] {
  return [...(overrideWarning(preview)?.separation_ids ?? [])].sort((a, b) => a - b)
}

/** POST is never retried here. Throws AuthRequiredError ONLY for 401 auth_required. */
export function commitItemMerge(type: ItemType, p: CommitParams, signal?: AbortSignal): Promise<ItemMergeResult> {
  return postCommit(root(type), {
    source_key: p.sourceKey, target_key: p.targetKey, preview_token: p.preview.preview_token, mapping_version: p.preview.mapping_version,
    idempotency_key: p.idempotencyKey, display_name_from: p.displayNameFrom ?? 'target', display_image_from: p.displayImageFrom ?? 'target',
    override_separation_ids: p.overrideSeparationIds ?? [],
  }, isItemMergeResult, signal)
}

/** §16.5: `busy` is known-not-committed for items (retry with the SAME key); only unavailable/network/5xx are ambiguous. */
export function isAmbiguousItemFailure(error: unknown): boolean {
  return !(error instanceof MergeRequestError && error.code === 'busy') && isAmbiguousCommitFailure(error)
}

/** §16.5: `source_unavailable` carries `details = [unavailable_code, unavailable_reason]`; the UI shows `details[1]`. */
export function sourceUnavailableReason(error: unknown): string {
  return error instanceof MergeRequestError && error.details[1]?.trim() ? error.details[1] : MERGE_UNAVAILABLE_GENERIC
}

function isItemMergeResult(value: unknown): value is ItemMergeResult {
  if (typeof value !== 'object' || value === null) return false
  const v = value as Record<string, unknown>
  return typeof v.source_key === 'string' && typeof v.target_key === 'string' && typeof v.canonical_key === 'string'
    && typeof v.operation_id === 'number' && typeof v.replayed === 'boolean' && (v.status === 'active' || v.status === 'undone')
}
