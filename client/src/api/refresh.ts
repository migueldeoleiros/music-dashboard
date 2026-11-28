import type { components } from './schema'

export type RefreshStatus = components['schemas']['RefreshStatus']

/** Failed manual refresh. `code` is the server's machine-readable error code when one was sent. */
export class RefreshRequestError extends Error {
  constructor(message: string, public code: string | null = null) { super(message) }
  get authRequired() { return this.code === 'auth_required' }
}

async function errorCode(response: Response): Promise<string | null> {
  const body: unknown = await response.json().catch(() => null)
  return typeof body === 'object' && body !== null && 'code' in body && typeof body.code === 'string' ? body.code : null
}

export async function fetchRefresh(method: 'GET' | 'POST' = 'GET', signal?: AbortSignal): Promise<RefreshStatus> {
  const response = await fetch('/api/refresh', {
    method, signal, credentials: 'same-origin', cache: 'no-store',
    headers: { Accept: 'application/json' },
  })
  if (!response.ok) {
    if (method === 'GET') throw new Error('Refresh status unavailable. Your charts are still available.')
    const code = await errorCode(response)
    // Only the explicit contract value means "unlock and replay"; every other failure is final.
    if (response.status === 401 && code === 'auth_required') throw new RefreshRequestError('Enter the editor passphrase to refresh.', code)
    if (response.status === 403 && code === 'origin_rejected') throw new RefreshRequestError('Refresh is not allowed from this address.', code)
    if (response.status === 503 && code === 'editor_auth_unavailable') throw new RefreshRequestError('Refreshing is not available right now.', code)
    throw new RefreshRequestError('Refresh could not be requested. Check status before retrying.')
  }
  return await response.json() as RefreshStatus
}
