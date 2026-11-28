import { QueryClient } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { AppProviders } from './support/providers'
import { SyncStatus } from '../src/components/ui/SyncStatus'
import { fetchHealth } from '../src/api/client'
import { UnlockError, unlockEditor } from '../src/api/editor'
import { fetchRefresh, RefreshRequestError, type RefreshStatus } from '../src/api/refresh'
import { installDialogStub } from './dialog'

vi.mock('../src/api/refresh', async importActual => ({ ...await importActual<typeof import('../src/api/refresh')>(), fetchRefresh: vi.fn() }))
vi.mock('../src/api/editor', async importActual => ({ ...await importActual<typeof import('../src/api/editor')>(), unlockEditor: vi.fn() }))
vi.mock('../src/api/client', () => ({ fetchHealth: vi.fn() }))

const health = { status: 'ok', mode: 'live', last_updated: '2026-01-06T00:00:00Z', sync_lag_seconds: 60 }
const base: RefreshStatus = { enabled: true, request_id: null, status: 'idle', requested_at: null, started_at: null, finished_at: null, cooldown_until: null, retry_after_seconds: null, coalesced: false, detail: null }
const authRequired = () => new RefreshRequestError('Enter the editor passphrase to refresh.', 'auth_required')
const refreshButton = () => screen.findByRole('button', { name: /Updated/ })
const posts = () => vi.mocked(fetchRefresh).mock.calls.filter(call => call[0] === 'POST').length
let client: QueryClient
let nextPost: Array<() => Promise<RefreshStatus>>

beforeEach(() => {
  installDialogStub()
  sessionStorage.clear()
  nextPost = []
  client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity }, mutations: { retry: false } } })
  vi.mocked(fetchHealth).mockReset().mockResolvedValue(health as never)
  vi.mocked(unlockEditor).mockReset().mockResolvedValue(undefined)
  vi.mocked(fetchRefresh).mockReset().mockImplementation(async method => method === 'POST' ? (nextPost.shift() ?? (async () => base))() : base)
})
afterEach(() => { cleanup(); client.clear() })
function show() { render(<AppProviders client={client}><SyncStatus /></AppProviders>) }
async function openPrompt() {
  show()
  fireEvent.click(await refreshButton())
  return screen.findByRole('dialog', { name: 'Editor passphrase' })
}
function enter(passphrase: string) {
  fireEvent.change(screen.getByLabelText('Passphrase'), { target: { value: passphrase } })
  fireEvent.click(screen.getByRole('button', { name: /Unlock and continue/ }))
}

it('shows the control and no dialog to a locked visitor until a protected action is rejected', async () => {
  show()
  expect(await refreshButton()).toBeTruthy()
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(screen.queryByRole('button', { name: /Unlock$|Log in|Sign in/ })).toBeNull()
  expect(unlockEditor).not.toHaveBeenCalled()
})

it('prompts only for auth_required, then logs in and replays the refresh exactly once', async () => {
  nextPost = [async () => { throw authRequired() }, async () => ({ ...base, request_id: 'r1', status: 'pending' })]
  const dialog = await openPrompt()
  expect(dialog.hasAttribute('open')).toBe(true)
  expect(posts()).toBe(1)
  enter('correct horse battery')
  await waitFor(() => expect(posts()).toBe(2))
  expect(unlockEditor).toHaveBeenCalledOnce()
  expect(vi.mocked(unlockEditor).mock.calls[0][0]).toBe('correct horse battery')
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(posts()).toBe(2)
})

it('does not prompt again while unlocked and prompts anew after the session expires', async () => {
  nextPost = [async () => { throw authRequired() }, async () => base, async () => base, async () => { throw authRequired() }]
  await openPrompt()
  enter('correct horse battery')
  await waitFor(() => expect(posts()).toBe(2))
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  await waitFor(() => expect((screen.getByRole('button', { name: /Updated/ }) as HTMLButtonElement).disabled).toBe(false))
  fireEvent.click(screen.getByRole('button', { name: /Updated/ }))
  await waitFor(() => expect(posts()).toBe(3))
  expect(screen.queryByRole('dialog')).toBeNull()
  await waitFor(() => expect((screen.getByRole('button', { name: /Updated/ }) as HTMLButtonElement).disabled).toBe(false))
  fireEvent.click(screen.getByRole('button', { name: /Updated/ }))  // session expired server-side
  await screen.findByRole('dialog', { name: 'Editor passphrase' })
  expect(posts()).toBe(4)
  expect(unlockEditor).toHaveBeenCalledOnce()
})

it('discards the intent on cancel even if a login finishes afterwards', async () => {
  nextPost = [async () => { throw authRequired() }]
  let finish!: () => void
  vi.mocked(unlockEditor).mockImplementation(() => new Promise<void>(resolve => { finish = resolve }))
  await openPrompt()
  enter('correct horse battery')
  await waitFor(() => expect(unlockEditor).toHaveBeenCalledOnce())
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  await act(async () => { finish(); await Promise.resolve() })
  await new Promise(resolve => setTimeout(resolve, 20))
  expect(posts()).toBe(1)
  expect(screen.queryByRole('dialog')).toBeNull()
})

it('cancel by Escape (native close) discards the intent', async () => {
  nextPost = [async () => { throw authRequired() }]
  const dialog = await openPrompt() as HTMLDialogElement
  act(() => dialog.close())
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(unlockEditor).not.toHaveBeenCalled()
  expect(posts()).toBe(1)
})

it('keeps the prompt on a wrong passphrase, shows an alert and replays only after a good login', async () => {
  nextPost = [async () => { throw authRequired() }, async () => base]
  vi.mocked(unlockEditor).mockRejectedValueOnce(new UnlockError('invalid_credentials'))
  await openPrompt()
  enter('wrong passphrase!!')
  expect((await screen.findByRole('alert')).textContent).toBe('Incorrect passphrase.')
  expect(posts()).toBe(1)
  expect(screen.getByRole('dialog', { name: 'Editor passphrase' })).toBeTruthy()
  enter('correct horse battery')
  await waitFor(() => expect(posts()).toBe(2))
  expect(unlockEditor).toHaveBeenCalledTimes(2)
})

it.each([
  ['rate_limited', /Too many attempts/], ['unavailable', /not available/], ['origin_rejected', /not allowed/], ['failed', /Could not unlock/],
] as const)('reports %s on login without replaying or retrying', async (failure, message) => {
  nextPost = [async () => { throw authRequired() }]
  vi.mocked(unlockEditor).mockRejectedValue(new UnlockError(failure))
  await openPrompt()
  enter('correct horse battery')
  expect((await screen.findByRole('alert')).textContent).toMatch(message)
  expect(unlockEditor).toHaveBeenCalledOnce()
  expect(posts()).toBe(1)
})

it('never prompts again when the replay itself is rejected', async () => {
  nextPost = [async () => { throw authRequired() }, async () => { throw authRequired() }]
  await openPrompt()
  enter('correct horse battery')
  await waitFor(() => expect(posts()).toBe(2))
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  await new Promise(resolve => setTimeout(resolve, 20))
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(posts()).toBe(2)
  expect(unlockEditor).toHaveBeenCalledOnce()
  expect(screen.getByRole('status').textContent).toMatch(/passphrase/)
})

it.each([
  ['an ambiguous transport failure', new TypeError('network')],
  ['a generic server failure', new RefreshRequestError('Refresh could not be requested. Check status before retrying.', null)],
  ['an origin rejection', new RefreshRequestError('Refresh is not allowed from this address.', 'origin_rejected')],
  ['unavailable auth', new RefreshRequestError('Refreshing is not available right now.', 'editor_auth_unavailable')],
])('does not prompt or retry after %s', async (_name, error) => {
  nextPost = [async () => { throw error }]
  show()
  fireEvent.click(await refreshButton())
  await waitFor(() => expect(screen.getByRole('status').textContent).not.toBe(''))
  await new Promise(resolve => setTimeout(resolve, 20))
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(unlockEditor).not.toHaveBeenCalled()
  expect(posts()).toBe(1)
})

it('keeps the public status poll running while the prompt is open', async () => {
  nextPost = [async () => { throw authRequired() }]
  await openPrompt()
  const gets = vi.mocked(fetchRefresh).mock.calls.filter(call => call[0] === 'GET').length
  expect(gets).toBeGreaterThanOrEqual(1)
  expect(screen.getByRole('status')).toBeTruthy()
})

it('Escape (native cancel event) discards the intent before a login in flight can replay it', async () => {
  nextPost = [async () => { throw authRequired() }]
  let finish!: () => void
  vi.mocked(unlockEditor).mockImplementation(() => new Promise<void>(resolve => { finish = resolve }))
  const dialog = await openPrompt()
  enter('correct horse battery')
  await waitFor(() => expect(unlockEditor).toHaveBeenCalledOnce())
  act(() => { dialog.dispatchEvent(new Event('cancel')) })
  await act(async () => { finish(); await Promise.resolve() })
  await new Promise(resolve => setTimeout(resolve, 20))
  expect(posts()).toBe(1)
})
