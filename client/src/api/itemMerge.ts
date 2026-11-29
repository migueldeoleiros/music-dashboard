// Song/album merge adapter. Contract: contracts/entity-merge-songs-albums.md §3, §8, §16.
// DTOs come from the generated schema (API milestone M1); this file is the only place that names them.
import type { components } from './schema'
import { getJson, isAmbiguousCommitFailure, MergeRequestError, postCommit, type CommitParams } from './merge'

type Schemas = components['schemas']
export type ItemAction = Schemas['ItemAction']
export type ItemType = ItemAction['entity_type']
export type UnavailableCode = NonNullable<ItemAction['unavailable_code']>
/** Rows of any DTO that may carry an action (`null`/absent where none applies, e.g. fixture mode). */
export type WithAction<T> = T & { action?: ItemAction | null }

/** §3.1 client-owned text when `action` is null/absent. Server reasons are shown verbatim, never remapped. */
export const MERGE_UNAVAILABLE_HERE = 'Merge is not available here.'
/** Shown only when an unavailable action arrives without reason text (never derived from the code). */
export const MERGE_UNAVAILABLE_GENERIC = 'This item cannot be merged right now.'

export type ItemMergeCandidate = Schemas['ItemMergeCandidate']
export type ItemMergeCandidates = Schemas['ItemMergeCandidatesResponse']
export type ItemScope = ItemMergeCandidates['scope']
export type ItemMergeIdentity = Schemas['ItemMergeIdentity']
export type ItemMergeWarning = Schemas['ItemMergeWarning']
export type SeparationPair = Schemas['SeparationPair']
export type ItemMergePreview = Schemas['ItemMergePreview']
export type ItemMergeResult = Schemas['ItemMergeResult']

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
  } satisfies Schemas['ItemMergeCommitRequest'], isItemMergeResult, signal)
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
