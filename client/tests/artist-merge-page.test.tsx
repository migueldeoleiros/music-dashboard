import { QueryClient } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { App } from '../src/app/App'
import { bumpDataEpoch } from '../src/app/dataEpoch'
import { artistHref, replaceRoute } from '../src/app/navigation'
import { unlockEditor } from '../src/api/editor'
import { ArtistPage } from '../src/features/artist-history/ArtistPage'
import { installDialogStub } from './dialog'
import { respond, SOURCE, TARGET_KEY } from './support/merge-fixtures'
import { AppProviders } from './support/providers'

vi.mock('../src/features/dashboard/HeatmapPanel', () => ({ HeatmapPanel: () => null }))
vi.mock('../src/api/editor', async importActual => ({ ...await importActual<typeof import('../src/api/editor')>(), unlockEditor: vi.fn() }))

const ALIAS = SOURCE.key
let client: QueryClient
let urls: string[]
let handler: (url: string, init?: RequestInit) => Response | undefined
const count = (part: string) => urls.filter(url => url.includes(part)).length
const aliasPath = () => `/artists/${encodeURIComponent(ALIAS)}`

beforeEach(() => {
  installDialogStub()
  urls = []
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  handler = () => undefined
  vi.mocked(unlockEditor).mockReset().mockResolvedValue(undefined)
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    urls.push(`${init?.method ?? 'GET'} ${input}`)
    const custom = handler(input, init)
    if (custom) return custom
    const path = decodeURIComponent(input.split('?')[0])
    const resolved = path.includes(ALIAS)
    if (path.includes('/heatmap')) return respond('artist_heatmap_resolved')
    if (path.includes('/rankings/albums')) return respond('artist_rankings_resolved')
    if (path.includes('/rankings/tracks')) return respond('artist_rankings_resolved_tracks')
    if (path.includes('/recent')) return respond('artist_recent_resolved')
    if (path.includes('/api/merges/artists/candidates')) return respond('candidates')
    if (path.includes('/api/merges/artists/preview')) return respond('preview')
    return respond(resolved ? 'artist_summary_resolved' : 'artist_summary_canonical')
  }))
  window.history.replaceState(null, '', '/')
})
afterEach(() => { cleanup(); client.clear(); vi.unstubAllGlobals() })

const page = (key: string) => render(<AppProviders client={client}><ArtistPage artistKey={key} /></AppProviders>)

async function openMergeFromSource() {
  window.history.replaceState(null, '', artistHref(SOURCE.key))
  handler = url => decodeURIComponent(url).startsWith('/api/artists/name:daft punk?') ? respond('artist_summary_canonical', body => { (body as { key: string }).key = SOURCE.key }) : undefined
  render(<AppProviders client={client}><App /></AppProviders>)
  await screen.findByRole('heading', { name: 'Daft Punk' })
  fireEvent.click(screen.getByRole('button', { name: 'Artist actions' }))
  fireEvent.click(screen.getByRole('menuitem', { name: 'Merge…' }))
  fireEvent.change(await screen.findByLabelText('Find the artist to keep'), { target: { value: 'daft' } })
  fireEvent.click(await screen.findByRole('button', { name: 'Daft Punk' }))
  await screen.findByRole('button', { name: 'Merge' })
}

it('a successful merge from the source page replaces the URL, refetches data once and reports it', async () => {
  await openMergeFromSource()
  const base = handler
  handler = (url, init) => init?.method === 'POST' ? respond('commit_created') : base(url, init)
  const before = count('/rankings/tracks')
  fireEvent.click(screen.getByRole('button', { name: 'Merge' }))
  await waitFor(() => expect(window.location.pathname).toBe(artistHref(TARGET_KEY)))
  expect((await screen.findByText(/^Merged/)).textContent).toMatch(/Merged/)
  await waitFor(() => expect(count('/rankings/tracks')).toBeGreaterThan(before))
  expect(screen.queryByRole('dialog', { name: 'Merge artist' })).toBeNull()
  expect(urls.filter(url => url.startsWith('POST'))).toHaveLength(1)
})

it('an alias URL is replaced (not pushed) with the canonical URL and subviews use the canonical key', async () => {
  window.history.pushState(null, '', aliasPath())
  const length = window.history.length
  render(<AppProviders client={client}><App /></AppProviders>)
  await screen.findByRole('heading', { name: 'Daft Punk' })
  await waitFor(() => expect(window.location.pathname).toBe(artistHref(TARGET_KEY)))
  expect(window.history.length).toBe(length)
  await waitFor(() => expect(count(`/api/artists/${TARGET_KEY}/rankings/albums`)).toBeGreaterThan(0))
  expect(urls.filter(url => url.includes('/rankings/') || url.includes('/recent') || url.includes('/heatmap')).every(url => url.includes(TARGET_KEY))).toBe(true)
  expect(await screen.findByText('Homework')).toBeTruthy()
})

it('replaceRoute adds no history entry and notifies the router; Back is unaffected', async () => {
  window.history.pushState(null, '', '/history')
  window.history.pushState(null, '', aliasPath())
  const length = window.history.length
  const listener = vi.fn()
  window.addEventListener('popstate', listener)
  replaceRoute(artistHref(TARGET_KEY))
  window.removeEventListener('popstate', listener)
  expect(listener).toHaveBeenCalledOnce()
  expect(window.history.length).toBe(length)
  expect(window.location.pathname).toBe(artistHref(TARGET_KEY))
})

it('menu is always visible with Merge and a public YouTube Music item; locked users are not prompted', async () => {
  page(TARGET_KEY)
  await screen.findByRole('heading', { name: 'Daft Punk' })
  fireEvent.click(screen.getByRole('button', { name: 'Artist actions' }))
  const items = screen.getAllByRole('menuitem')
  expect(items.map(item => item.textContent)).toEqual(['Merge…', 'Search on YouTube Music'])
  const link = items[1] as HTMLAnchorElement
  expect(link.href).toBe('https://music.youtube.com/search?q=Daft%20Punk')
  expect(link.rel).toBe('noopener noreferrer')
  expect(link.target).toBe('_blank')
  fireEvent.click(items[0])
  expect(await screen.findByRole('dialog', { name: 'Merge artist' })).toBeTruthy()
  expect(screen.queryByRole('dialog', { name: 'Editor passphrase' })).toBeNull()
  expect(unlockEditor).not.toHaveBeenCalled()
})

it('Escape on the merge dialog closes it and returns focus to the menu button', async () => {
  page(TARGET_KEY)
  await screen.findByRole('heading', { name: 'Daft Punk' })
  const trigger = screen.getByRole('button', { name: 'Artist actions' })
  fireEvent.click(trigger)
  fireEvent.click(screen.getByRole('menuitem', { name: 'Merge…' }))
  const dialog = await screen.findByRole('dialog', { name: 'Merge artist' })
  fireEvent(dialog, new Event('cancel', { cancelable: true }))
  await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Merge artist' })).toBeNull())
  await waitFor(() => expect(document.activeElement).toBe(trigger))
})

it('a stale cursor replaces the feed pages and refetches the artist summary', async () => {
  let recent = 0
  handler = url => {
    if (!url.includes('/recent')) return undefined
    recent += 1
    if (url.includes('cursor=')) return respond('artist_stale_cursor')
    return respond('artist_recent_resolved', body => { (body as { next_cursor: string }).next_cursor = 'old-cursor' })
  }
  page(TARGET_KEY)
  await screen.findByText('Get Lucky')
  const summaries = () => urls.filter(url => /\/api\/artists\/[^/?]+\?/.test(url)).length
  const before = summaries()
  fireEvent.click(await screen.findByRole('button', { name: 'Load more' }))
  await screen.findByText(/Listening data changed/)
  await waitFor(() => expect(summaries()).toBeGreaterThan(before))
  expect(screen.getAllByText('Get Lucky')).toHaveLength(1)
  expect(recent).toBe(3)
})

it('bumpDataEpoch resets feeds exactly once even when the root is unchanged', async () => {
  let calls = 0
  handler = url => {
    if (url.includes('/recent')) calls += 1
    return undefined
  }
  page(TARGET_KEY)
  await screen.findByText('Get Lucky')
  expect(calls).toBe(1)
  act(() => { bumpDataEpoch() })
  await waitFor(() => expect(calls).toBe(2))
  await new Promise(resolve => setTimeout(resolve, 30))
  expect(calls).toBe(2)
})

it('a replay of an undone merge neither claims success nor changes the URL', async () => {
  await openMergeFromSource()
  const base = handler
  handler = (url, init) => init?.method === 'POST' ? respond('commit_replay_undone') : base(url, init)
  fireEvent.click(screen.getByRole('button', { name: 'Merge' }))
  expect((await screen.findByText(/already undone/)).textContent).not.toMatch(/Merged/)
  expect(window.location.pathname).toBe(artistHref(SOURCE.key))
})

it('a commit resolving after navigation to another artist does not rewrite that URL', async () => {
  await openMergeFromSource()
  const base = handler
  let release!: () => void
  handler = (url, init) => {
    if (init?.method === 'POST') return new Promise<Response>(resolve => { release = () => resolve(respond('commit_created')) }) as never
    if (decodeURIComponent(url).startsWith('/api/artists/name:other?')) return respond('artist_summary_canonical', body => { Object.assign(body as object, { key: 'name:other', label: 'Other' }) })
    return base(url, init)
  }
  fireEvent.click(screen.getByRole('button', { name: 'Merge' }))
  await waitFor(() => expect(urls.some(url => url.startsWith('POST'))).toBe(true))
  act(() => { window.history.pushState(null, '', artistHref('name:other')); window.dispatchEvent(new PopStateEvent('popstate')) })
  await act(async () => { release(); await Promise.resolve() })
  await new Promise(resolve => setTimeout(resolve, 30))
  expect(window.location.pathname).toBe(artistHref('name:other'))
})

it('a failed 409 recovery retries from page one, not the stale cursor', async () => {
  let fresh = 0
  handler = url => {
    if (!url.includes('/recent')) return undefined
    if (url.includes('cursor=')) return respond('artist_stale_cursor')
    fresh += 1
    if (fresh === 2) return new Response('{}', { status: 503 })
    return respond('artist_recent_resolved', body => { (body as { next_cursor: string }).next_cursor = 'old' })
  }
  page(TARGET_KEY)
  fireEvent.click(await screen.findByRole('button', { name: 'Load more' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Retry' }))
  await screen.findByText('Get Lucky')
  expect(urls.filter(url => url.includes('/recent') && url.includes('cursor=')).length).toBe(1)
})
