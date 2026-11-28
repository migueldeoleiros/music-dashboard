export type UnlockFailure = 'invalid_credentials' | 'rate_limited' | 'unavailable' | 'origin_rejected' | 'failed'

export class UnlockError extends Error {
  constructor(public failure: UnlockFailure) { super(failure) }
}

const failures: Record<string, UnlockFailure> = {
  invalid_credentials: 'invalid_credentials', rate_limited: 'rate_limited',
  editor_auth_unavailable: 'unavailable', origin_rejected: 'origin_rejected',
}

/** Exchange the shared passphrase for the HttpOnly session cookie. Never retried automatically. */
export async function unlockEditor(passphrase: string, signal?: AbortSignal): Promise<void> {
  let response: Response
  try {
    response = await fetch('/api/editor/session', {
      method: 'POST', signal, credentials: 'same-origin', cache: 'no-store',
      headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
      body: JSON.stringify({ passphrase }),
    })
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') throw error
    throw new UnlockError('failed')
  }
  if (response.ok) return
  const body: unknown = await response.json().catch(() => null)
  const code = typeof body === 'object' && body !== null && 'code' in body && typeof body.code === 'string' ? body.code : ''
  throw new UnlockError(failures[code] ?? 'failed')
}
