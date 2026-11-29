import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { unlockEditor } from '../src/api/editor'
import { EditorAuthProvider } from '../src/features/editor-auth/EditorAuth'
import { MergeDialog } from '../src/features/merge/MergeDialog'
import { installDialogStub } from './dialog'
import { fixture, respond, SOURCE, TARGET_KEY } from './support/merge-fixtures'

vi.mock('../src/api/editor', async importActual => ({ ...await importActual<typeof import('../src/api/editor')>(), unlockEditor: vi.fn() }))

type Call = { method: string; url: string; body: Record<string, unknown> | null }
let calls: Call[]
let commits: Array<() => Response | Promise<Response>>
const onClose = vi.fn()
const onMerged = vi.fn()
const gets = (part: string) => calls.filter(call => call.method === 'GET' && call.url.includes(part))
const posts = () => calls.filter(call => call.method === 'POST')

beforeEach(() => {
  installDialogStub()
  calls = []
  commits = []
  onClose.mockReset(); onMerged.mockReset()
  vi.mocked(unlockEditor).mockReset().mockResolvedValue(undefined)
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET'
    calls.push({ method, url: input, body: typeof init?.body === 'string' ? JSON.parse(init.body) : null })
    if (method === 'POST') return (commits.shift() ?? (() => respond('commit_created')))()
    if (input.includes('/candidates')) return respond('candidates')
    return respond('preview')
  }))
})
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.useRealTimers() })

function show() {
  render(<EditorAuthProvider><button type="button">Merge…</button><MergeDialog source={SOURCE} onClose={onClose} onMerged={onMerged} /></EditorAuthProvider>)
}
async function search(text = 'daft') {
  fireEvent.change(screen.getByLabelText('Search artists'), { target: { value: text } })
  return screen.findByRole('button', { name: 'Daft Punk' })
}
async function toConfirm() {
  show()
  fireEvent.click(await search())
  await screen.findByRole('button', { name: 'Merge' })
}
const click = () => fireEvent.click(screen.getByRole('button', { name: 'Merge' }))
function unlock() {
  fireEvent.change(screen.getByLabelText('Passphrase'), { target: { value: 'correct horse battery' } })
  fireEvent.click(screen.getByRole('button', { name: 'Unlock and continue' }))
}

it('has an accessible name, searches only after a debounce with ≥2 chars, and shows disambiguating details', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  show()
  expect(screen.getByRole('dialog', { name: 'Merge artist' })).toBeTruthy()
  const input = screen.getByLabelText('Search artists') as HTMLInputElement
  expect(document.activeElement).toBe(input)
  expect(input.maxLength).toBe(100)
  for (const text of ['d', 'da', 'daf', 'daft']) fireEvent.change(input, { target: { value: text } })
  expect(calls).toHaveLength(0)
  await screen.findByRole('button', { name: 'Daft Punk' })
  expect(gets('/candidates')).toHaveLength(1)
  const url = new URL(gets('/candidates')[0].url, 'http://x')
  expect(Object.fromEntries(url.searchParams)).toEqual({ source_key: SOURCE.key, q: 'daft', limit: '10' })
  const list = screen.getByRole('list')
  expect(list.querySelectorAll('li')).toHaveLength(3)
  const live = within(list.parentElement!)
  expect(live.getAllByText(/MBID/)).toHaveLength(2)
  expect(live.getByText(/Matched alias “Punk Daft”/)).toBeTruthy()
  expect(live.getByText(/Also credited as “Daft Punk feat. Pharrell Williams”/)).toBeTruthy()
  expect(live.getByText(/Albums: Alive 2007/)).toBeTruthy()
  expect(live.getByText(/Name only/)).toBeTruthy()
  expect(live.getByText(/FR · electronic, house, disco/)).toBeTruthy()
  expect(screen.getByRole('status').textContent).toMatch(/3 matches/)
  fireEvent.change(input, { target: { value: 'x' } })
  await waitFor(() => expect(screen.getByRole('status').textContent).toMatch(/at least 2/))
  // Empty input: the live region stays mounted but empty and visually hidden (step looks like title + input).
  fireEvent.change(input, { target: { value: '' } })
  await waitFor(() => expect(screen.getByRole('status').textContent).toBe(''))
  expect(screen.getByRole('status').className).toBe('sr-only')
})

it('reports prefix mode, empty and unavailable search states', async () => {
  show()
  vi.mocked(fetch).mockImplementation(async () => respond('candidates_prefix_mode'))
  fireEvent.change(screen.getByLabelText('Search artists'), { target: { value: 'daft' } })
  await screen.findByText(/Fuzzy search is off: showing prefix matches only\./)
  vi.mocked(fetch).mockImplementation(async () => respond('candidates_empty'))
  fireEvent.change(screen.getByLabelText('Search artists'), { target: { value: 'zzz' } })
  await waitFor(() => expect(screen.getByRole('status').textContent).toBe('No matching artists.'))
  vi.mocked(fetch).mockImplementation(async () => respond('candidates_search_unavailable'))
  fireEvent.change(screen.getByLabelText('Search artists'), { target: { value: 'qqq' } })
  expect((await screen.findByRole('alert')).textContent).toMatch(/not available/)
})

it('shows explicit source → target confirmation with real name/image previews, defaults to target', async () => {
  await toConfirm()
  expect(gets('/preview')).toHaveLength(1)
  expect(new URL(gets('/preview')[0].url, 'http://x').searchParams.get('target_key')).toBe(TARGET_KEY)
  const summary = document.querySelector('[id$="-summary"]')!.textContent!
  expect(summary).toBe('Merge “Daft Punk” into “Daft Punk”')
  expect(document.body.textContent).not.toMatch(/will be merged|only the server owner|Links to|counted under|join the|group will have/)
  const name = screen.getByRole('group', { name: 'Show name from' })
  const image = screen.getByRole('group', { name: 'Show image from' })
  expect((within(name).getByRole('radio', { name: /Target/ }) as HTMLInputElement).checked).toBe(true)
  expect((within(image).getByRole('radio', { name: /Target/ }) as HTMLInputElement).checked).toBe(true)
  expect(within(image).getByRole('img', { name: 'Daft Punk image' })).toBeTruthy()
  expect(within(image).getByText('No image')).toBeTruthy()
  expect(screen.getByText(/^\d+ \+ \d+ listens( · \d+ shared, counted once)?$/)).toBeTruthy()
  expect(document.querySelector('.merge-sides')!.textContent).not.toMatch(/plays/)
  expect(posts()).toHaveLength(0)
})

it('submits exactly once on click with display choices and a uuid, then reports the result', async () => {
  await toConfirm()
  fireEvent.click(within(screen.getByRole('group', { name: 'Show name from' })).getByRole('radio', { name: /Source/ }))
  fireEvent.click(within(screen.getByRole('group', { name: 'Show image from' })).getByRole('radio', { name: /Source/ }))
  click()
  await waitFor(() => expect(onMerged).toHaveBeenCalledOnce())
  expect(posts()).toHaveLength(1)
  const body = posts()[0].body!
  expect(body).toMatchObject({ source_key: SOURCE.key, target_key: TARGET_KEY, mapping_version: '7', display_name_from: 'source', display_image_from: 'source' })
  expect(body.preview_token).toBe(fixture<{ preview_token: string }>('preview').body.preview_token)
  expect(body.idempotency_key).toMatch(/^[0-9a-f-]{36}$/)
  expect(onMerged.mock.calls[0][0]).toMatchObject({ canonical_key: TARGET_KEY, operation_id: 12 })
})

it('401 opens the one prompt, re-previews after unlock, keeps choices and never auto-submits', async () => {
  commits = [() => respond('error_auth_required'), () => respond('commit_created')]
  await toConfirm()
  fireEvent.click(within(screen.getByRole('group', { name: 'Show name from' })).getByRole('radio', { name: /Source/ }))
  click()
  await screen.findByRole('dialog', { name: 'Editor passphrase' })
  expect(posts()).toHaveLength(1)
  unlock()
  await waitFor(() => expect(gets('/preview')).toHaveLength(2))
  await screen.findByRole('button', { name: 'Merge' })
  await new Promise(resolve => setTimeout(resolve, 30))
  expect(posts()).toHaveLength(1)
  expect(onMerged).not.toHaveBeenCalled()
  expect((within(screen.getByRole('group', { name: 'Show name from' })).getByRole('radio', { name: /Source/ }) as HTMLInputElement).checked).toBe(true)
  const firstKey = posts()[0].body!.idempotency_key
  click()
  await waitFor(() => expect(onMerged).toHaveBeenCalledOnce())
  expect(posts()).toHaveLength(2)
  expect(posts()[1].body!.idempotency_key).not.toBe(firstKey)
  expect(posts()[1].body!.display_name_from).toBe('source')
})

it('cancelling the unlock prompt returns to confirm without re-preview or request', async () => {
  commits = [() => respond('error_auth_required')]
  await toConfirm()
  click()
  await screen.findByRole('dialog', { name: 'Editor passphrase' })
  fireEvent.click(within(screen.getByRole('dialog', { name: 'Editor passphrase' })).getByRole('button', { name: 'Cancel' }))
  await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Editor passphrase' })).toBeNull())
  expect(await screen.findByRole('button', { name: 'Merge' })).toBeTruthy()
  expect((screen.getByRole('button', { name: 'Merge' }) as HTMLButtonElement).disabled).toBe(false)
  expect(posts()).toHaveLength(1)
  expect(gets('/preview')).toHaveLength(1)
  expect(unlockEditor).not.toHaveBeenCalled()
})

it('failed re-preview after unlock leaves Merge unavailable with Retry preview', async () => {
  commits = [() => respond('error_auth_required')]
  await toConfirm()
  click()
  await screen.findByRole('dialog', { name: 'Editor passphrase' })
  vi.mocked(fetch).mockImplementationOnce(async () => { calls.push({ method: 'GET', url: '/preview', body: null }); return respond('error_unavailable') })
  unlock()
  expect((await screen.findByRole('alert', {}, { timeout: 2000 })).textContent).toBeTruthy()
  await screen.findByRole('button', { name: 'Retry preview' })
  expect(screen.queryByRole('button', { name: 'Merge' })).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Retry preview' }))
  await screen.findByRole('button', { name: 'Merge' })
  expect(posts()).toHaveLength(1)
})

it('Escape closes the dialog and sends nothing; it is blocked while a commit is in flight', async () => {
  show()
  const dialog = screen.getByRole('dialog')
  fireEvent(dialog, new Event('cancel', { cancelable: true }))
  expect(onClose).toHaveBeenCalledOnce()
  expect(calls).toHaveLength(0)
  cleanup(); onClose.mockReset()
  let release!: () => void
  commits = [() => new Promise<Response>(resolve => { release = () => resolve(respond('commit_created')) }) as never]
  await toConfirm()
  click()
  await waitFor(() => expect(posts()).toHaveLength(1))
  fireEvent(screen.getByRole('dialog'), new Event('cancel', { cancelable: true }))
  expect(onClose).not.toHaveBeenCalled()
  release()
  await waitFor(() => expect(onMerged).toHaveBeenCalled())
})

it.each(['stale_preview', 'idempotency_conflict'])('%s re-previews and waits for a fresh explicit confirm', async code => {
  commits = [() => respond(`error_${code}`), () => respond('commit_created')]
  await toConfirm()
  click()
  await waitFor(() => expect(gets('/preview')).toHaveLength(2))
  await screen.findByRole('button', { name: 'Merge' })
  expect((await screen.findByRole('alert')).textContent).toMatch(/Review the/)
  await new Promise(resolve => setTimeout(resolve, 30))
  expect(posts()).toHaveLength(1)
})

it.each([['cycle', /loop/], ['target_not_canonical', /merged into another artist/]])('%s returns to search with a message', async (code, message) => {
  commits = [() => respond(`error_${code}`)]
  await toConfirm()
  click()
  expect((await screen.findByRole('alert')).textContent).toMatch(message)
  expect(screen.getByLabelText('Search artists')).toBeTruthy()
  expect(posts()).toHaveLength(1)
})

it('source_not_canonical blocks further merging', async () => {
  commits = [() => respond('error_source_not_canonical')]
  await toConfirm()
  click()
  expect((await screen.findByRole('alert')).textContent).toMatch(/Close this dialog/)
  expect(screen.queryByRole('button', { name: 'Merge' })).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Close' }))
  expect(onClose).toHaveBeenCalled()
})

it.each([['origin_rejected', /not allowed/], ['editor_auth_unavailable', /not available/], ['group_too_large', /too large/], ['invalid_request', /rejected/], ['artist_not_found', /no longer/]])('%s is final: message, no prompt, no retry', async (code, message) => {
  commits = [() => respond(`error_${code}`)]
  await toConfirm()
  click()
  expect((await screen.findByRole('alert')).textContent).toMatch(message)
  expect(screen.queryByRole('dialog', { name: 'Editor passphrase' })).toBeNull()
  await new Promise(resolve => setTimeout(resolve, 30))
  expect(posts()).toHaveLength(1)
})

it.each(['error_unavailable', 'error_busy'])('%s is ambiguous: Check result replays the identical body once, never auto', async name => {
  commits = [() => respond(name), () => respond('commit_replay')]
  await toConfirm()
  click()
  await screen.findByText('Could not confirm the result.')
  await new Promise(resolve => setTimeout(resolve, 30))
  expect(posts()).toHaveLength(1)
  expect(gets('/preview')).toHaveLength(1)
  fireEvent.click(screen.getByRole('button', { name: 'Check result' }))
  await waitFor(() => expect(onMerged).toHaveBeenCalledOnce())
  expect(posts()).toHaveLength(2)
  expect(posts()[1].body).toEqual(posts()[0].body)
  expect(gets('/preview')).toHaveLength(1)
  expect(onMerged.mock.calls[0][0].replayed).toBe(true)
})

it('a lost response (network error) is ambiguous too; 401 during Check result needs another click', async () => {
  commits = [() => { throw new TypeError('network') }, () => respond('error_auth_required'), () => respond('commit_replay')]
  await toConfirm()
  click()
  await screen.findByText('Could not confirm the result.')
  fireEvent.click(screen.getByRole('button', { name: 'Check result' }))
  await screen.findByRole('dialog', { name: 'Editor passphrase' })
  unlock()
  await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Editor passphrase' })).toBeNull())
  await screen.findByRole('button', { name: 'Check result' })
  await new Promise(resolve => setTimeout(resolve, 30))
  expect(posts()).toHaveLength(2)
  expect(gets('/preview')).toHaveLength(1)
  fireEvent.click(screen.getByRole('button', { name: 'Check result' }))
  await waitFor(() => expect(onMerged).toHaveBeenCalledOnce())
  expect(posts()[2].body).toEqual(posts()[0].body)
})

it('Check result with a stale token moves to a fresh preview and new confirm', async () => {
  commits = [() => respond('error_unavailable'), () => respond('error_stale_preview')]
  await toConfirm()
  click()
  fireEvent.click(await screen.findByRole('button', { name: 'Check result' }))
  await waitFor(() => expect(gets('/preview')).toHaveLength(2))
  await screen.findByRole('button', { name: 'Merge' })
  expect(posts()).toHaveLength(2)
})

it('a 201 with an unreadable body is ambiguous and offers Check result with the same body', async () => {
  commits = [() => new Response('{"operation_id":', { status: 201 }), () => respond('commit_replay')]
  await toConfirm()
  click()
  await screen.findByText('Could not confirm the result.')
  fireEvent.click(screen.getByRole('button', { name: 'Check result' }))
  await waitFor(() => expect(onMerged).toHaveBeenCalledOnce())
  expect(posts()[1].body).toEqual(posts()[0].body)
})

it('stale_preview resets display choices to the defaults', async () => {
  commits = [() => respond('error_stale_preview')]
  await toConfirm()
  fireEvent.click(within(screen.getByRole('group', { name: 'Show name from' })).getByRole('radio', { name: /Source/ }))
  click()
  await waitFor(() => expect(gets('/preview')).toHaveLength(2))
  await screen.findByRole('button', { name: 'Merge' })
  expect((within(screen.getByRole('group', { name: 'Show name from' })).getByRole('radio', { name: /Target/ }) as HTMLInputElement).checked).toBe(true)
})

it('after cancelling the stacked unlock prompt, focus lands on the enabled Merge button', async () => {
  commits = [() => respond('error_auth_required')]
  await toConfirm()
  click()
  await screen.findByRole('dialog', { name: 'Editor passphrase' })
  fireEvent.click(within(screen.getByRole('dialog', { name: 'Editor passphrase' })).getByRole('button', { name: 'Cancel' }))
  await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Merge' })))
})

it('works without crypto.randomUUID (insecure origin)', async () => {
  const real = globalThis.crypto
  vi.stubGlobal('crypto', { getRandomValues: (array: Uint8Array) => real.getRandomValues(array) })
  await toConfirm()
  click()
  await waitFor(() => expect(onMerged).toHaveBeenCalledOnce())
  expect(posts()[0].body!.idempotency_key).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/)
})

it('a 2xx with a JSON body of the wrong shape is ambiguous, not a success', async () => {
  commits = [() => new Response('{}', { status: 201 }), () => respond('commit_replay')]
  await toConfirm()
  click()
  await screen.findByText('Could not confirm the result.')
  expect(onMerged).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: 'Check result' }))
  await waitFor(() => expect(onMerged).toHaveBeenCalledOnce())
})
