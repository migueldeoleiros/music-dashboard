import type { components } from './schema'
import { ApiRequestError, readErrorBody } from './errors'

export type SearchItem = components['schemas']['SearchResultItem']
export type SearchResponse = components['schemas']['SearchResponse']

/** A search failure. `code` is 'search_unavailable' when the server says search is not ready; null for network/unknown. */
export class SearchRequestError extends ApiRequestError {
  constructor(status: number | null, code: string | null) { super(`Search failed (${code ?? status ?? 'network'})`, code, status) }
  get unavailable() { return this.code === 'search_unavailable' }
}

export async function searchLibrary(q: string, signal?: AbortSignal, limit = 20): Promise<SearchResponse> {
  let response: Response
  try {
    response = await fetch(`/api/search?${new URLSearchParams({ q, limit: String(limit) })}`, { method: 'GET', signal, credentials: 'same-origin', cache: 'no-store', headers: { Accept: 'application/json' } })
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') throw error
    throw new SearchRequestError(null, null)
  }
  if (!response.ok) throw new SearchRequestError(response.status, (await readErrorBody(response)).code)
  try {
    return await response.json() as SearchResponse
  } catch {
    throw new SearchRequestError(null, null)
  }
}
