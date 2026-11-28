// Contract: contracts/entity-merge.md §4, §8.2, §12.3, §12.5.8. Hand-written until the schema is regenerated.
import { ApiRequestError, AuthRequiredError, readErrorBody } from './errors'

export type MergeEntityType = 'artist'
export type DisplaySide = 'source' | 'target'
export type MatchClass = 'exact' | 'prefix' | 'word_prefix' | 'substring' | 'fuzzy'

type IdentityBase = {
  key: string; label: string; kind: 'mbid' | 'name'; mbid: string | null; listens: number
  alternate_labels: string[]; country: string | null; genres: string[]; sample_albums: string[]
  first_year: number | null; last_year: number | null; group_size: number; image_url: string | null
}
export type MergeCandidate = IdentityBase & { matched_alias: string | null; match: MatchClass }
export type MergeIdentity = IdentityBase & { members: { key: string; label: string }[]; is_canonical: boolean; image_source: 'own' | 'fallback' | 'none' }
export type MergeCandidates = { items: MergeCandidate[]; truncated: boolean; search_mode: 'fuzzy' | 'prefix'; mapping_version: string }
export type MergePreview = {
  source: MergeIdentity; target: MergeIdentity; direction: 'source_into_target'; mapping_version: string
  impact: { listens_source: number; listens_target: number; listens_with_both: number; group_size_after: number }
  warnings: { code: string; message: string }[]; preview_token: string; expires_in: number
  display_defaults: { name_from: DisplaySide; image_from: DisplaySide }
}
export type MergeResult = {
  operation_id: number; source_key: string; target_key: string; canonical_key: string; mapping_version: string; replayed: boolean
  status?: 'active' | 'undone'; display_name_from: DisplaySide; display_image_from: DisplaySide; display_name_key: string; display_image_key: string
}
export type MergeErrorCode = 'invalid_request' | 'auth_required' | 'origin_rejected' | 'artist_not_found' | 'stale_preview' | 'cycle'
  | 'source_not_canonical' | 'target_not_canonical' | 'group_too_large' | 'idempotency_conflict' | 'editor_auth_unavailable'
  | 'unavailable' | 'busy' | 'search_unavailable'

/** A merge API failure. `code` is null when the response had no recognizable body. */
export class MergeRequestError extends ApiRequestError {
  constructor(status: number | null, code: string | null, details: string[] = []) { super(`Merge request failed (${code ?? status ?? 'network'})`, code, status, details) }
}

/** Outcome unknown (lost response, timeout, 503 unavailable/busy): only an explicit same-key re-check is safe. */
export function isAmbiguousCommitFailure(error: unknown): boolean {
  if (error instanceof MergeRequestError) return error.status === null || error.code === 'unavailable' || error.code === 'busy' || (error.status >= 500 && error.code !== 'editor_auth_unavailable')
  return false
}

const base = '/api/merges/artists'
const read = { credentials: 'same-origin', cache: 'no-store', headers: { Accept: 'application/json' } } as const

async function send(url: string, init: RequestInit): Promise<Response> {
  try {
    return await fetch(url, init)
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') throw error
    throw new MergeRequestError(null, null)
  }
}

async function failure(response: Response): Promise<MergeRequestError> {
  const { code, details } = await readErrorBody(response)
  return new MergeRequestError(response.status, code, details)
}

async function getJson<T>(path: string, params: Record<string, string>, signal?: AbortSignal): Promise<T> {
  const response = await send(`${base}/${path}?${new URLSearchParams(params)}`, { ...read, method: 'GET', signal })
  if (!response.ok) throw await failure(response)
  return await response.json() as T
}

export function searchMergeCandidates(sourceKey: string, q: string, signal?: AbortSignal, limit = 10): Promise<MergeCandidates> {
  return getJson('candidates', { source_key: sourceKey, q, limit: String(limit) }, signal)
}

export function previewMerge(sourceKey: string, targetKey: string, signal?: AbortSignal): Promise<MergePreview> {
  return getJson('preview', { source_key: sourceKey, target_key: targetKey }, signal)
}

export type CommitParams = {
  preview: Pick<MergePreview, 'preview_token' | 'mapping_version'>; sourceKey: string; targetKey: string; idempotencyKey: string
  displayNameFrom?: DisplaySide; displayImageFrom?: DisplaySide
}

/** POST is never retried here. Throws AuthRequiredError ONLY for 401 auth_required. */
export async function commitMerge(p: CommitParams, signal?: AbortSignal): Promise<MergeResult> {
  const response = await send(base, {
    method: 'POST', signal, credentials: 'same-origin', cache: 'no-store',
    headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
    body: JSON.stringify({
      source_key: p.sourceKey, target_key: p.targetKey, preview_token: p.preview.preview_token, mapping_version: p.preview.mapping_version,
      idempotency_key: p.idempotencyKey, display_name_from: p.displayNameFrom ?? 'target', display_image_from: p.displayImageFrom ?? 'target',
    }),
  })
  if (!response.ok) {
    const error = await failure(response)
    if (response.status === 401 && error.code === 'auth_required') throw new AuthRequiredError(error.message, 401)
    throw error
  }
  try {
    return await response.json() as MergeResult
  } catch {
    // Success headers but an unreadable body: the outcome is unknown, so only a same-key check is safe.
    throw new MergeRequestError(null, null)
  }
}
