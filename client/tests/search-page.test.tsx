import { QueryClient } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { App } from '../src/app/App'
import { AppProviders } from './support/providers'
import { GENRE_KEY, json } from './support/genre-fixtures'

vi.mock('../src/components/charts', () => ({ HeatmapChart: () => <p>Daily chart</p> }))

const item = (type: string, key: string, label: string, artists: string[] = [], matched_alias: string | null = null) => ({ type, key, label, artists: artists.map(a => ({ key: null, label: a })), album: type === 'track' ? 'Some Album' : null, image_url: null, matched_alias })
const wait = { timeout: 2000 }
let calls: URL[]
beforeEach(() => { calls = []; localStorage.clear() })
afterEach(() => { cleanup(); vi.unstubAllGlobals(); window.history.replaceState(null, '', '/') })

const stubSearch = (handler: (q: string, signal?: AbortSignal) => Response | Promise<Response>) => vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
  const url = new URL(input, 'http://localhost')
  if (url.pathname !== '/api/search') return json({}, 404)
  calls.push(url)
  return handler(url.searchParams.get('q') ?? '', init?.signal ?? undefined)
}))
const open = () => {
  window.history.replaceState(null, '', '/search')
  render(<AppProviders client={new QueryClient()}><App /></AppProviders>)
}
const type = (value: string) => fireEvent.change(screen.getByRole('searchbox', { name: 'Search library' }), { target: { value } })

it('direct entry shows heading, Home only, and no fetch', () => {
  stubSearch(() => json({ items: [] }))
  open()
  expect(screen.getByRole('heading', { name: 'Search', level: 1 })).toBeTruthy()
  expect(screen.queryByText(/Search songs/)).toBeNull()
  const nav = within(screen.getByRole('navigation', { name: 'Page navigation' }))
  expect(nav.getAllByRole('link').map(l => l.getAttribute('href'))).toEqual(['/'])
  expect(calls).toHaveLength(0)
})

it('puts the settled query in the URL once typing stops, Enter commits at once, Back restores it', async () => {
  stubSearch(() => json({ items: [] }))
  open()
  const pushes = vi.spyOn(window.history, 'pushState')
  type('ab')
  type('abc')
  expect(pushes).not.toHaveBeenCalled()
  await waitFor(() => expect(window.location.search).toBe('?q=abc'), wait)
  expect(pushes).toHaveBeenCalledTimes(1)
  type('abcd')
  fireEvent.keyDown(screen.getByRole('searchbox', { name: 'Search library' }), { key: 'Enter' })
  expect(window.location.search).toBe('?q=abcd')
  expect(pushes).toHaveBeenCalledTimes(2)
  window.history.replaceState(null, '', '/search?q=abc')
  fireEvent(window, new PopStateEvent('popstate'))
  await waitFor(() => expect((screen.getByRole('searchbox', { name: 'Search library' }) as HTMLInputElement).value).toBe('abc'))
  await screen.findByText('No matches.', {}, wait)
  expect(pushes).toHaveBeenCalledTimes(2)
  pushes.mockRestore()
})

it('opens with the query from ?q= and searches it', async () => {
  stubSearch(() => json({ items: [] }))
  window.history.replaceState(null, '', '/search?q=shoegaze')
  render(<AppProviders client={new QueryClient()}><App /></AppProviders>)
  expect((screen.getByRole('searchbox', { name: 'Search library' }) as HTMLInputElement).value).toBe('shoegaze')
  await screen.findByText('No matches.', {}, wait)
  expect(calls.map(c => c.searchParams.get('q'))).toEqual(['shoegaze'])
  expect(window.location.search).toBe('?q=shoegaze')
})

it('debounces and requires two characters', async () => {
  stubSearch(() => json({ items: [] }))
  open()
  type('a')
  expect(screen.getByText(/at least 2 characters/)).toBeTruthy()
  type('ab')
  type('abc')
  expect(calls).toHaveLength(0)
  await screen.findByText('No matches.', {}, wait)
  expect(calls.map(c => c.searchParams.get('q'))).toEqual(['abc'])
})

it('keeps server order, shows type labels, aliases, and real links for artists and genres', async () => {
  stubSearch(() => json({ items: [
    item('genre', GENRE_KEY, 'Shoegaze'),
    item('track', 't1', 'Song', ['A', 'B'], 'Old Name'),
    item('artist', 'name:x y', 'X Y'),
    item('album', 'al', 'Record', ['A']),
  ] }))
  open()
  type('sho')
  const list = await screen.findByRole('list', { name: 'Search results' }, wait)
  const rows = within(list).getAllByRole('listitem')
  expect(rows.map(r => r.querySelector('.song-title')?.firstChild?.textContent)).toEqual(['Shoegaze', 'Song', 'X Y', 'Record'])
  expect(rows[0].textContent).toContain('Genre')
  expect(rows[1].textContent).toContain('Track · also matched as Old Name')
  expect(rows[1].querySelector('.song-artist')?.textContent).toBe('A, B')
  expect(rows[1].querySelector('.song-album')?.textContent).toBe('Some Album')
  expect(rows[1].querySelector('.entity-image, img, [class*="entity-img"]')).toBeTruthy()
  expect(rows[2].textContent).toContain('Artist')
  expect(rows[3].textContent).toContain('Album')
  expect(rows[3].querySelector('.song-artist')?.textContent).toBe('A')
  expect(rows[0].querySelector('.song-ytm')).toBeNull()
  expect(rows[2].querySelector('.song-ytm')).toBeTruthy()
  expect(within(rows[0]).getByRole('link', { name: 'Shoegaze' }).getAttribute('href')).toBe(`/genres/${GENRE_KEY}`)
  expect(within(rows[2]).getByRole('link', { name: 'X Y' }).getAttribute('href')).toBe('/artists/name%3Ax%20y')
  expect(rows[1].querySelector('a.row-link')).toBeNull()
  expect(rows[3].querySelector('a.row-link')).toBeNull()
})

it('ignores a slow stale response and aborts it', async () => {
  let release: (r: Response) => void = () => {}
  let firstSignal: AbortSignal | undefined
  stubSearch((q, signal) => {
    if (q === 'slow') { firstSignal = signal; return new Promise<Response>(resolve => { release = resolve }) }
    return json({ items: [item('artist', 'name:fast', 'Fast One')] })
  })
  open()
  type('slow')
  await waitFor(() => expect(calls).toHaveLength(1), wait)
  type('fast')
  await screen.findByText('Fast One', {}, wait)
  expect(firstSignal?.aborted).toBe(true)
  release(json({ items: [item('artist', 'name:slow', 'Slow One')] }))
  await new Promise(resolve => setTimeout(resolve, 20))
  expect(screen.queryByText('Slow One')).toBeNull()
  expect(screen.getByText('Fast One')).toBeTruthy()
})

it('shows an error with Retry that recovers', async () => {
  let fail = true
  stubSearch(() => fail ? json({ code: 'boom' }, 500) : json({ items: [item('artist', 'name:ok', 'Okay')] }))
  open()
  type('ok')
  expect((await screen.findByRole('alert', {}, wait)).textContent).toContain('Search failed')
  fail = false
  fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
  expect(await screen.findByText('Okay', {}, wait)).toBeTruthy()
})

it('shows a distinct unavailable message and retries', async () => {
  let down = true
  stubSearch(() => down ? json({ code: 'search_unavailable' }, 503) : json({ items: [] }))
  open()
  type('zz')
  expect((await screen.findByRole('alert', {}, wait)).textContent).toContain('Search is not available right now.')
  down = false
  fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
  expect(await screen.findByText('No matches.', {}, wait)).toBeTruthy()
})

it('floating nav has Search on other pages, with Home kept, and none on /search', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => json({}, 404)))
  const hrefs = () => screen.getAllByRole('navigation', { name: 'Page navigation' }).flatMap(n => within(n).getAllByRole('link').map(l => l.getAttribute('href')))
  const cases: [string, string[]][] = [
    ['/', ['/history', '/search']],
    ['/history', ['/', '/search']],
    ['/artists/name:x', ['/', '/history', '/search']],
    [`/genres/${GENRE_KEY}`, ['/', '/history', '/search']],
    ['/artists/%E0%A4%A', ['/', '/search']],
    ['/genres/%E0%A4%A', ['/', '/search']],
    ['/nope', ['/', '/search']],
  ]
  for (const [path, expected] of cases) {
    window.history.replaceState(null, '', path)
    render(<AppProviders client={new QueryClient()}><App /></AppProviders>)
    expect(hrefs(), path).toEqual(expected)
    expect(screen.getByRole('link', { name: 'Search' }).getAttribute('href')).toBe('/search')
    cleanup()
  }
})
