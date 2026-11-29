// Contract: contracts/entity-merge.md §4, §8.2, §12.3, §12.5.8. DTOs come from the generated schema.
import type { components } from './schema'
import { ApiRequestError, AuthRequiredError, readErrorBody } from './errors'

type Schemas = components['schemas']
export type DisplaySide = Schemas['MergeCommitRequest']['display_name_from']
export type MatchClass = Schemas['MergeCandidate']['match']
export type MergeCandidate = Schemas['MergeCandidate']
export type MergeIdentity = Schemas['MergeIdentity']
export type MergeCandidates = Schemas['MergeCandidatesResponse']
export type MergePreview = Schemas['MergePreview']
export type MergeResult = Schemas['MergeResult']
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

export async function send(url: string, init: RequestInit): Promise<Response> {
  try {
    return await fetch(url, init)
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') throw error
    throw new MergeRequestError(null, null)
  }
}

export async function failure(response: Response): Promise<MergeRequestError> {
  const { code, details } = await readErrorBody(response)
  return new MergeRequestError(response.status, code, details)
}

export async function getJson<T>(path: string, params: Record<string, string>, signal?: AbortSignal, root = base): Promise<T> {
  const response = await send(`${root}/${path}?${new URLSearchParams(params)}`, { ...read, method: 'GET', signal })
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
  /** Item routes only (contract §6.5): exactly the separation ids the previewed warning listed. */
  overrideSeparationIds?: number[]
}

/** POST is never retried here. Throws AuthRequiredError ONLY for 401 auth_required. */
export async function commitMerge(p: CommitParams, signal?: AbortSignal): Promise<MergeResult> {
  return await postCommit(base, {
    source_key: p.sourceKey, target_key: p.targetKey, preview_token: p.preview.preview_token, mapping_version: p.preview.mapping_version,
    idempotency_key: p.idempotencyKey, display_name_from: p.displayNameFrom ?? 'target', display_image_from: p.displayImageFrom ?? 'target',
  } satisfies Schemas['MergeCommitRequest'], isMergeResult, signal)
}

/** Shared commit transport (artist and item routes): one POST, never retried; 401 auth_required -> AuthRequiredError. */
export async function postCommit<T>(url: string, body: object, isResult: (value: unknown) => value is T, signal?: AbortSignal): Promise<T> {
  const response = await send(url, {
    method: 'POST', signal, credentials: 'same-origin', cache: 'no-store',
    headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  if (!response.ok) {
    const error = await failure(response)
    if (response.status === 401 && error.code === 'auth_required') throw new AuthRequiredError(error.message, 401)
    throw error
  }
  try {
    const result: unknown = await response.json()
    if (isResult(result)) return result
  } catch { /* fall through */ }
  // Success headers but an unreadable/unexpected body: the outcome is unknown, so only a same-key check is safe.
  throw new MergeRequestError(null, null)
}

function isMergeResult(value: unknown): value is MergeResult {
  if (typeof value !== 'object' || value === null) return false
  const v = value as Record<string, unknown>
  return typeof v.source_key === 'string' && typeof v.target_key === 'string' && typeof v.canonical_key === 'string'
    && typeof v.operation_id === 'number' && typeof v.replayed === 'boolean' && (v.status === 'active' || v.status === 'undone')
}
