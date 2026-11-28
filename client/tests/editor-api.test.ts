import { afterEach, expect, it, vi } from 'vitest'
import { UnlockError, unlockEditor } from '../src/api/editor'
import { fetchRefresh, RefreshRequestError } from '../src/api/refresh'

afterEach(() => { vi.unstubAllGlobals() })
const json = (body: unknown, status: number) => new Response(JSON.stringify(body), { status })

it('posts the passphrase once, same-origin, no-store, only as a JSON body', async () => {
  const fetcher = vi.fn(async () => json({ unlocked: true, expires_in: 3600 }, 200))
  vi.stubGlobal('fetch', fetcher)
  await unlockEditor('correct horse battery')
  expect(fetcher).toHaveBeenCalledOnce()
  const [url, init] = fetcher.mock.calls[0] as unknown as [string, RequestInit]
  expect(url).toBe('/api/editor/session')
  expect(init).toMatchObject({ method: 'POST', credentials: 'same-origin', cache: 'no-store', body: JSON.stringify({ passphrase: 'correct horse battery' }) })
})

it.each([
  [401, 'invalid_credentials', 'invalid_credentials'], [429, 'rate_limited', 'rate_limited'], [503, 'editor_auth_unavailable', 'unavailable'],
  [403, 'origin_rejected', 'origin_rejected'], [500, 'whatever', 'failed'],
])('maps login %i/%s to %s without retrying', async (status, code, failure) => {
  const fetcher = vi.fn(async () => json({ code, message: 'x', details: [] }, status))
  vi.stubGlobal('fetch', fetcher)
  await expect(unlockEditor('correct horse battery')).rejects.toMatchObject({ failure })
  expect(fetcher).toHaveBeenCalledOnce()
})

it('maps a network failure to failed and keeps other bodies private', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('offline') }))
  await expect(unlockEditor('correct horse battery')).rejects.toBeInstanceOf(UnlockError)
  vi.stubGlobal('fetch', vi.fn(async () => new Response('<html>private</html>', { status: 502 })))
  await expect(unlockEditor('correct horse battery')).rejects.toMatchObject({ failure: 'failed' })
})

it('flags auth_required only for 401 with the explicit code', async () => {
  for (const [status, code, auth] of [[401, 'auth_required', true], [401, 'other', false], [403, 'auth_required', false], [503, 'auth_required', false]] as const) {
    vi.stubGlobal('fetch', vi.fn(async () => json({ code, message: 'x', details: [] }, status)))
    const error = await fetchRefresh('POST').catch((e: unknown) => e)
    expect(error).toBeInstanceOf(RefreshRequestError)
    expect((error as RefreshRequestError).authRequired).toBe(auth)
  }
  vi.stubGlobal('fetch', vi.fn(async () => new Response('', { status: 401 })))
  expect(((await fetchRefresh('POST').catch((e: unknown) => e)) as RefreshRequestError).authRequired).toBe(false)
})

it('never treats a GET status failure as an unlock request', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => json({ code: 'auth_required', message: 'x', details: [] }, 401)))
  const error = await fetchRefresh('GET').catch((e: unknown) => e)
  expect(error).not.toBeInstanceOf(RefreshRequestError)
})
