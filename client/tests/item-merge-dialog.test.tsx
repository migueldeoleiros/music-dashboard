import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { unlockEditor } from '../src/api/editor'
import { EditorAuthProvider } from '../src/features/editor-auth/EditorAuth'
import { MergeDialog } from '../src/features/merge/MergeDialog'
import { installDialogStub } from './dialog'
import { itemRespond, respond } from './support/merge-fixtures'

vi.mock('../src/api/editor', async importActual => ({ ...await importActual<typeof import('../src/api/editor')>(), unlockEditor: vi.fn() }))

type Call = { method: string; url: string; body: Record<string, unknown> | null }
let calls: Call[]
let commits: Array<() => Response>
let previewName: string
let candidateName: string
const onClose = vi.fn()
const onMerged = vi.fn()
const gets = (part: string) => calls.filter(call => call.method === 'GET' && call.url.includes(part))
const posts = () => calls.filter(call => call.method === 'POST')

beforeEach(() => {
  installDialogStub()
  calls = []; commits = []
  previewName = 'songs_preview'; candidateName = 'songs_candidates'
  onClose.mockReset(); onMerged.mockReset()
  vi.mocked(unlockEditor).mockReset().mockResolvedValue(undefined)
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET'
    calls.push({ method, url: input, body: typeof init?.body === 'string' ? JSON.parse(init.body) : null })
    if (method === 'POST') return (commits.shift() ?? (() => itemRespond(input.includes('albums') ? 'albums_commit_created_override' : 'songs_commit_created')))()
    if (input.includes('/candidates')) return itemRespond(candidateName)
    return itemRespond(previewName)
  }))
})
afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const SONG = { key: '7c1f9d52-8e0a-4a1e-b3c5-2d9e4f6a7b21', label: 'One More Time (Radio Edit)', artists: ['Daft Punk'] }
const ALBUM = { key: 'a1b2c3d4-0000-4a11-8a01-000000000001', label: 'Alive 2007', artists: ['Daft Punk'] }

function show(entityType: 'song' | 'album' = 'song') {
  render(<EditorAuthProvider><MergeDialog entityType={entityType} source={entityType === 'song' ? SONG : ALBUM} onClose={onClose} onMerged={onMerged} /></EditorAuthProvider>)
}
async function toConfirm(entityType: 'song' | 'album' = 'song') {
  show(entityType)
  fireEvent.change(screen.getByLabelText(`Search ${entityType}s`), { target: { value: 'one more' } })
  const list = await screen.findByRole('list')
  fireEvent.click(within(list).getAllByRole('button')[0])
  await screen.findByRole('button', { name: 'Merge' })
}
const mergeButton = () => screen.getByRole('button', { name: /^(Merge|Retry)$/ }) as HTMLButtonElement
const scopeOf = (call: Call) => new URL(call.url, 'http://x').searchParams.get('scope')
const unlock = () => {
  fireEvent.change(screen.getByLabelText('Passphrase'), { target: { value: 'correct horse battery' } })
  fireEvent.click(screen.getByRole('button', { name: 'Unlock and continue' }))
}

it('is named per type, searches scope=artist by default and "Search all artists" sends scope=all and persists', async () => {
  show('song')
  expect(screen.getByRole('dialog', { name: 'Merge song' })).toBeTruthy()
  expect(screen.getByText('Daft Punk')).toBeTruthy() // source line
  const toggle = screen.getByRole('checkbox', { name: 'Search all artists' }) as HTMLInputElement
  expect(toggle.checked).toBe(false)
  const input = screen.getByLabelText('Search songs')
  fireEvent.change(input, { target: { value: 'one more' } })
  await screen.findByRole('list')
  expect(scopeOf(gets('/api/merges/songs/candidates')[0])).toBe('artist')
  fireEvent.click(toggle)
  await waitFor(() => expect(gets('/candidates')).toHaveLength(2))
  expect(scopeOf(gets('/candidates')[1])).toBe('all')
  fireEvent.change(input, { target: { value: 'one more t' } })
  await waitFor(() => expect(gets('/candidates')).toHaveLength(3))
  expect(scopeOf(gets('/candidates')[2])).toBe('all')
  // disambiguation facts (§7.3)
  expect(screen.getAllByText(/Daft Punk · Discovery/).length).toBeGreaterThan(0)
})

it('does not offer the scope toggle for artists', () => {
  render(<EditorAuthProvider><MergeDialog source={{ key: 'k', label: 'K' }} onClose={onClose} onMerged={onMerged} /></EditorAuthProvider>)
  expect(screen.queryByRole('checkbox', { name: 'Search all artists' })).toBeNull()
})

it('search_unavailable shows the per-type message', async () => {
  candidateName = 'error_search_unavailable'
  show('album')
  fireEvent.change(screen.getByLabelText('Search albums'), { target: { value: 'alive' } })
  expect((await screen.findByRole('alert')).textContent).toMatch(/Album search is not available right now\./)
})

it('shows the different_artist info warning as text and commits with an empty override list', async () => {
  previewName = 'songs_preview_cross_artist'
  await toConfirm()
  expect(screen.queryByRole('checkbox', { name: /overrides a host separation/ })).toBeNull()
  expect(document.querySelector('.merge-info')?.textContent).toMatch(/./)
  expect(mergeButton().disabled).toBe(false)
  fireEvent.click(within(screen.getByRole('group', { name: 'Show title from' })).getByRole('radio', { name: /Source/ }))
  fireEvent.click(mergeButton())
  await waitFor(() => expect(onMerged).toHaveBeenCalledOnce())
  expect(posts()).toHaveLength(1)
  expect(posts()[0].url).toBe('/api/merges/songs')
  expect(posts()[0].body).toMatchObject({ override_separation_ids: [], display_name_from: 'source', display_image_from: 'target' })
  expect(onMerged.mock.calls[0][1]).toMatchObject({ label: expect.any(String) })
})

it('separation conflict: alert panel lists pairs, checkbox starts unchecked, Merge disabled until checked, ids sent as previewed', async () => {
  previewName = 'albums_preview_separation_conflict'; candidateName = 'albums_candidates'
  await toConfirm('album')
  const panel = screen.getByRole('alert')
  expect(panel.textContent).toMatch(/These two were separated by the host: “Alive 2007” \(Daft Punk, 2007\) and “Alive 2007” \(Daft Punk, 2007\)/)
  const box = within(panel).getByRole('checkbox', { name: 'I understand this overrides a host separation' }) as HTMLInputElement
  expect(box.checked).toBe(false)
  expect(mergeButton().disabled).toBe(true)
  fireEvent.click(mergeButton())
  expect(posts()).toHaveLength(0)
  fireEvent.click(box)
  expect(mergeButton().disabled).toBe(false)
  fireEvent.click(mergeButton())
  await waitFor(() => expect(onMerged).toHaveBeenCalledOnce())
  expect(posts()[0].url).toBe('/api/merges/albums')
  expect(posts()[0].body?.override_separation_ids).toEqual([5])
})

it('401 opens the shared prompt, re-previews, resets the override checkbox, keeps choices and never auto-submits', async () => {
  previewName = 'albums_preview_separation_conflict'; candidateName = 'albums_candidates'
  commits = [() => respond('error_auth_required')]
  await toConfirm('album')
  fireEvent.click(within(screen.getByRole('group', { name: 'Show title from' })).getByRole('radio', { name: /Source/ }))
  fireEvent.click(screen.getByRole('checkbox', { name: /overrides a host separation/ }))
  fireEvent.click(mergeButton())
  await screen.findByRole('dialog', { name: 'Editor passphrase' })
  expect(posts()).toHaveLength(1)
  unlock()
  await waitFor(() => expect(gets('/preview')).toHaveLength(2))
  await waitFor(() => expect((screen.getByRole('checkbox', { name: /overrides a host separation/ }) as HTMLInputElement).checked).toBe(false))
  expect(mergeButton().disabled).toBe(true)
  await new Promise(resolve => setTimeout(resolve, 30))
  expect(posts()).toHaveLength(1)
  expect((within(screen.getByRole('group', { name: 'Show title from' })).getByRole('radio', { name: /Source/ }) as HTMLInputElement).checked).toBe(true)
  fireEvent.click(screen.getByRole('checkbox', { name: /overrides a host separation/ }))
  fireEvent.click(mergeButton())
  await waitFor(() => expect(onMerged).toHaveBeenCalledOnce())
  expect(posts()).toHaveLength(2)
  expect(posts()[1].body).toMatchObject({ display_name_from: 'source', override_separation_ids: [5] })
})

it('409 separation_conflict on commit re-previews and resets the acknowledgement', async () => {
  previewName = 'albums_preview_separation_conflict'; candidateName = 'albums_candidates'
  commits = [() => itemRespond('error_separation_conflict')]
  await toConfirm('album')
  fireEvent.click(screen.getByRole('checkbox', { name: /overrides a host separation/ }))
  fireEvent.click(mergeButton())
  await waitFor(() => expect(gets('/preview')).toHaveLength(2))
  await waitFor(() => expect((screen.getByRole('checkbox', { name: /overrides a host separation/ }) as HTMLInputElement).checked).toBe(false))
  expect(screen.getByText(/host separations changed/)).toBeTruthy()
  expect(posts()).toHaveLength(1)
})

it('source_unavailable shows the server reason (details[1]) and returns to search; never remaps the code', async () => {
  const reason = 'Plays under this title are credited to more than one artist identity, so merging could affect unrelated plays.'
  commits = [() => new Response(JSON.stringify({ code: 'source_unavailable', message: 'x', details: ['ambiguous_artist', reason] }), { status: 409 })]
  await toConfirm()
  fireEvent.click(mergeButton())
  expect((await screen.findByRole('alert')).textContent).toBe(reason)
  expect(screen.getByLabelText('Search songs')).toBeTruthy()
})

it('busy is known-not-committed: Retry reuses the same idempotency key and no Check result is offered', async () => {
  commits = [() => respond('error_busy')]
  await toConfirm()
  fireEvent.click(mergeButton())
  await screen.findByText(/server is busy/)
  expect(screen.queryByRole('button', { name: 'Check result' })).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
  await waitFor(() => expect(onMerged).toHaveBeenCalledOnce())
  expect(posts()[1].body?.idempotency_key).toBe(posts()[0].body?.idempotency_key)
})

it('unavailable/network failures offer Check result with the identical body (incl. overrides)', async () => {
  commits = [() => respond('error_unavailable')]
  await toConfirm()
  fireEvent.click(mergeButton())
  fireEvent.click(await screen.findByRole('button', { name: 'Check result' }))
  await waitFor(() => expect(onMerged).toHaveBeenCalledOnce())
  expect(posts()[1].body).toEqual(posts()[0].body)
})

it('truncated candidates show a visible "more available: refine your search" status', async () => {
  vi.mocked(fetch).mockImplementation(async (input: string | URL | Request) => {
    const url = String(input)
    if (url.includes('/candidates')) return itemRespond('songs_candidates', body => { (body as { truncated: boolean }).truncated = true })
    return itemRespond('songs_preview')
  })
  show('song')
  fireEvent.change(screen.getByLabelText('Search songs'), { target: { value: 'one more' } })
  const status = await screen.findByText(/more available: refine your search/)
  expect(status.getAttribute('role')).toBe('status')
  expect(status.className).not.toContain('sr-only')
})
