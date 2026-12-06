import { QueryClient } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { App } from '../src/app/App'
import { genreHref, isGenreKey } from '../src/app/navigation'
import { setMetric } from '../src/app/metric'
import { ArtistPage } from '../src/features/artist-history/ArtistPage'
import { RankingList } from '../src/features/dashboard/RankingList'
import { GenrePage } from '../src/features/genre-history/GenrePage'
import { IdentityDetails } from '../src/features/merge/IdentityDetails'
import { AppProviders } from './support/providers'
import { artist, artistsPage, GENRE_KEY, genreFetch, json, OTHER_GENRE_KEY, summary, tracksPage } from './support/genre-fixtures'

vi.mock('../src/components/charts', () => ({ HeatmapChart: () => <p>Daily chart</p> }))

let urls: URL[]
beforeEach(() => { urls = []; localStorage.clear() })
afterEach(() => { cleanup(); vi.unstubAllGlobals(); localStorage.clear(); window.history.replaceState(null, '', '/') })
const wrap = (ui: React.ReactNode) => render(<AppProviders client={new QueryClient()}>{ui}</AppProviders>)
const stub = (routes: Parameters<typeof genreFetch>[0] = {}) => vi.stubGlobal('fetch', genreFetch(routes, urls))
const [A1, A2, A3] = ['aaaaaaaa-0000-4000-8000-000000000001', 'aaaaaaaa-0000-4000-8000-000000000002', 'aaaaaaaa-0000-4000-8000-000000000003']
const track = (key: string, label: string, listens: number) => ({ key, label, listens, image_url: null })

it('routes /genres/<key> to the page and keeps /artists and bad escapes working', async () => {
  stub()
  window.history.replaceState(null, '', genreHref(GENRE_KEY))
  wrap(<App />)
  expect(await screen.findByRole('heading', { name: 'Shoegaze', level: 1 })).toBeTruthy()
  expect(urls.some(url => url.pathname === `/api/genres/${GENRE_KEY}`)).toBe(true)
  cleanup()
  window.history.replaceState(null, '', '/genres/%E0%A4%A')
  wrap(<App />)
  expect(screen.getByRole('heading', { name: 'Genre not found' })).toBeTruthy()
  cleanup()
  window.history.replaceState(null, '', '/artists/name:x')
  vi.stubGlobal('fetch', vi.fn(async () => json({}, 404)))
  wrap(<App />)
  expect(await screen.findByRole('heading', { name: 'Artist not found' })).toBeTruthy()
})

it('genreHref encodes and only MBIDs are link targets', () => {
  expect(genreHref('a b/c')).toBe('/genres/a%20b%2Fc')
  expect(isGenreKey(GENRE_KEY)).toBe(true)
  expect(isGenreKey('name:rock')).toBe(false)
  expect(isGenreKey(null)).toBe(false)
})

it.each([[400, 'Invalid genre link'], [404, 'Genre not found'], [503, 'Genre data unavailable'], [500, 'Could not load genre']])('summary %i shows its own state', async (status, heading) => {
  stub({ summary: () => json({}, status) })
  wrap(<GenrePage genreKey={GENRE_KEY} />)
  expect(await screen.findByRole('heading', { name: heading })).toBeTruthy()
  expect(screen.getByRole('link', { name: 'Home' })).toBeTruthy()
  expect(screen.queryByRole('heading', { name: 'Top songs' })).toBeNull()
  expect(Boolean(screen.queryByRole('button', { name: 'Retry' }))).toBe(status >= 500)
})

it('503 retry recovers', async () => {
  let fail = true
  stub({ summary: () => fail ? json({}, 503) : json(summary()) })
  wrap(<GenrePage genreKey={GENRE_KEY} />)
  fail = false
  fireEvent.click(await screen.findByRole('button', { name: 'Retry' }))
  expect(await screen.findByRole('heading', { name: 'Shoegaze', level: 1 })).toBeTruthy()
})

it('shows loading, then layout; known genre without plays still renders empty feeds', async () => {
  stub({ summary: () => json(summary({ total_listens: 0 })) })
  wrap(<GenrePage genreKey={GENRE_KEY} />)
  expect(screen.getByText('Loading genre…')).toBeTruthy()
  expect(await screen.findByText('No plays in this genre yet.')).toBeTruthy()
  for (const title of ['Daily listening', 'Top artists', 'Top songs']) expect(screen.getByRole('heading', { name: title })).toBeTruthy()
  await waitFor(() => expect(screen.getAllByText(/No listening data available/).length).toBeGreaterThanOrEqual(2))
  expect(screen.getByRole('link', { name: 'Listening history' })).toBeTruthy()
})

it('artists: matching first, tagged-only labelled after with no count or rank', async () => {
  stub({ artists: () => json(artistsPage([artist(A1, 'Slowdive', 7), artist(A2, 'Ride', 3), artist(A3, 'Tagged Band', 0, true)])) })
  wrap(<GenrePage genreKey={GENRE_KEY} />)
  const list = (await screen.findByText('Slowdive')).closest('ol') as HTMLElement
  const rows = within(list).getAllByRole('listitem')
  expect(rows.map(row => row.querySelector('.row-link')?.textContent)).toEqual(['Slowdive', 'Ride', 'Tagged Band'])
  expect(rows[1].textContent).toContain('02')
  expect(rows[1].textContent).toContain('3')
  expect(rows[2].textContent).toContain('Tagged, no plays')
  expect(rows[2].querySelector('.entity-value')).toBeNull()
  expect(rows[2].querySelector('.entity-rank')).toBeNull()
  expect(rows[2].querySelector('a')?.getAttribute('href')).toBe(`/artists/${A3}`)
})

it('tagged-only artist can be the hero without a count', async () => {
  stub({ artists: () => json(artistsPage([artist(A3, 'Tagged Band', 0, true)])) })
  wrap(<GenrePage genreKey={GENRE_KEY} />)
  const hero = (await screen.findByText('Tagged Band')).closest('li') as HTMLElement
  expect(hero.textContent).toContain('Tagged, no plays')
  expect(hero.querySelector('.entity-hero-count')).toBeNull()
})

it('tracks use RankingList with one batched artist-credits request', async () => {
  stub({ tracks: () => json(tracksPage([track('t1', 'Alison', 5), track('t2', 'Sugar', 2)])) })
  wrap(<GenrePage genreKey={GENRE_KEY} />)
  expect(await screen.findByText('Alison')).toBeTruthy()
  await waitFor(() => expect(urls.filter(url => url.pathname === '/api/artist-credits')).toHaveLength(1))
  const credits = urls.find(url => url.pathname === '/api/artist-credits')!
  expect(credits.searchParams.get('dimension')).toBe('tracks')
  expect(credits.searchParams.getAll('key')).toEqual(['t1', 't2'])
})

it('paginates each feed with its own cursor', async () => {
  stub({ artists: url => url.searchParams.get('cursor') === 'c1' ? json(artistsPage([artist(A2, 'Second', 1)])) : json(artistsPage([artist(A1, 'First', 2)], 'c1')) })
  wrap(<GenrePage genreKey={GENRE_KEY} />)
  await screen.findByText('First')
  expect(screen.getAllByRole('button', { name: 'Load more' })).toHaveLength(1)
  fireEvent.click(screen.getByRole('button', { name: 'Load more' }))
  expect(await screen.findByText('Second')).toBeTruthy()
  expect(screen.getByText('First')).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Load more' })).toBeNull()
  const artistUrls = urls.filter(url => url.pathname.endsWith('/rankings/artists'))
  expect(artistUrls.map(url => url.searchParams.get('cursor'))).toEqual([null, 'c1'])
  expect(urls.filter(url => url.pathname.endsWith('/rankings/tracks')).every(url => !url.searchParams.has('cursor'))).toBe(true)
})

it('metric toggle refetches summary, feeds and heatmap with metric=minutes', async () => {
  stub({ summary: () => json(summary({ total_listens: 125 })) })
  wrap(<GenrePage genreKey={GENRE_KEY} />)
  expect(await screen.findByText('listens')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Minutes' }))
  await waitFor(() => expect(screen.getByText('2h 05m')).toBeTruthy())
  for (const part of ['', '/rankings/artists', '/rankings/tracks', '/heatmap']) {
    expect(urls.some(url => url.pathname === `/api/genres/${GENRE_KEY}${part}` && url.searchParams.get('metric') === 'minutes')).toBe(true)
  }
  setMetric('listens')
})

it('feed error shows an alert with retry while the header stays', async () => {
  stub({ tracks: () => json({}, 503) })
  wrap(<GenrePage genreKey={GENRE_KEY} />)
  expect(await screen.findByRole('alert')).toBeTruthy()
  expect(screen.getByRole('heading', { name: 'Shoegaze', level: 1 })).toBeTruthy()
})

const ranking = (dimension: 'genres', items: { key: string; label: string }[]) => ({ dimension, items: items.map(item => ({ ...item, mbid: null, metadata_state: 'resolved', listens: 3, image_url: null })) }) as never
it('genre rankings link hero and compact rows by MBID, real "Other" included, non-MBID keys plain', () => {
  const data = ranking('genres', [{ key: GENRE_KEY, label: 'Rock' }, { key: OTHER_GENRE_KEY, label: 'Other' }, { key: 'name:rock', label: 'Rock' }])
  wrap(<RankingList data={data} />)
  const links = screen.getAllByRole('link')
  expect(links.map(link => [link.textContent, link.getAttribute('href')])).toEqual([['Rock', genreHref(GENRE_KEY)], ['Other', genreHref(OTHER_GENRE_KEY)]])
  expect(links[0].closest('li')?.className).toContain('entity-hero')
  expect(links[1].closest('li')?.className).toContain('entity-row')
})

const artistSummary = (patch: object) => ({ key: 'name:x', label: 'Blue', image_url: null, genres: ['rock', 'pop'], genre_refs: [], total_listens: 12, ...patch })
function artistFetch(body: object) {
  vi.stubGlobal('fetch', vi.fn(async (input: string) => {
    if (input.includes('/heatmap')) return json({ year: 2026, years: [2026], timezone: 'UTC', cells: [] })
    if (input.includes('/rankings/') || input.includes('/recent')) return json({ items: [], next_cursor: null, generation: 'g' })
    return json(body)
  }))
}
it('artist page genre line links genre_refs and falls back to text', async () => {
  artistFetch(artistSummary({ genre_refs: [{ key: GENRE_KEY, label: 'rock' }, { key: OTHER_GENRE_KEY, label: 'pop' }] }))
  wrap(<ArtistPage artistKey="name:x" />)
  await screen.findByRole('heading', { name: 'Blue' })
  expect(screen.getByRole('link', { name: 'rock' }).getAttribute('href')).toBe(genreHref(GENRE_KEY))
  expect(screen.getByRole('link', { name: 'pop' }).getAttribute('href')).toBe(genreHref(OTHER_GENRE_KEY))
  cleanup()
  artistFetch(artistSummary({}))
  wrap(<ArtistPage artistKey="name:x" />)
  expect(await screen.findByText('rock · pop')).toBeTruthy()
  expect(screen.queryByRole('link', { name: 'rock' })).toBeNull()
})

const identity = (patch: object) => ({ kind: 'mbid', key: 'k', label: 'A', listens: 1, first_year: null, last_year: null, mbid: null, alternate_labels: [], country: 'US', genres: ['rock', 'pop'], genre_refs: [], sample_albums: [], group_size: 1, ...patch }) as never
it('merge identity details link genre_refs, keep text without refs and when links are off', () => {
  const refs = [{ key: GENRE_KEY, label: 'rock' }, { key: OTHER_GENRE_KEY, label: 'pop' }]
  const { container, rerender } = render(<IdentityDetails identity={identity({ genre_refs: refs })} />)
  expect(screen.getAllByRole('link').map(link => link.getAttribute('href'))).toEqual([genreHref(GENRE_KEY), genreHref(OTHER_GENRE_KEY)])
  expect(container.textContent).toContain('US · rock, pop')
  rerender(<IdentityDetails identity={identity({ genre_refs: refs })} links={false} />)
  expect(screen.queryAllByRole('link')).toHaveLength(0)
  expect(container.textContent).toContain('US · rock, pop')
  rerender(<IdentityDetails identity={identity({})} />)
  expect(screen.queryAllByRole('link')).toHaveLength(0)
  expect(container.textContent).toContain('US · rock, pop')
})

it('metric change discards the old cursor: Load more continues the new metric without a 409 restart', async () => {
  const seen: [string | null, string | null][] = []
  stub({ artists: url => {
    const metric = url.searchParams.get('metric') ?? 'listens'
    const cursor = url.searchParams.get('cursor')
    seen.push([metric, cursor])
    if (cursor && cursor !== `c-${metric}`) return json({}, 409)
    return cursor ? json(artistsPage([artist(A2, `Second ${metric}`, 1)])) : json(artistsPage([artist(A1, `First ${metric}`, 2)], `c-${metric}`))
  } })
  wrap(<GenrePage genreKey={GENRE_KEY} />)
  await screen.findByText('First listens')
  fireEvent.click(screen.getByRole('button', { name: 'Minutes' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Load more' }))
  expect(await screen.findByText('Second minutes')).toBeTruthy()
  expect(screen.getByText('First minutes')).toBeTruthy()
  expect(seen).not.toContainEqual(['minutes', 'c-listens'])
  setMetric('listens')
})

const recent = (title: string, next_cursor: string | null = null) => json({ genre_key: GENRE_KEY, items: [{ title, artists: [{ key: A1, label: 'Slowdive' }], album: null, image_url: null }], next_cursor, generation: 'g1' })

it('recent songs: panel after the rankings, paginated with its own cursor', async () => {
  stub({ recent: url => url.searchParams.get('cursor') === 'r1' ? recent('Souvlaki Space Station') : recent('When the Sun Hits', 'r1') })
  wrap(<GenrePage genreKey={GENRE_KEY} />)
  expect(await screen.findByText('When the Sun Hits')).toBeTruthy()
  const titles = screen.getAllByRole('heading', { level: 2 }).map(heading => heading.textContent)
  expect(titles).toEqual(['Daily listening', 'Top artists', 'Top songs', 'Recent songs'])
  const recentUrl = urls.find(url => url.pathname === `/api/genres/${GENRE_KEY}/recent`)!
  expect(recentUrl.searchParams.get('limit')).toBe('50')
  fireEvent.click(screen.getAllByRole('button', { name: 'Load more' }).at(-1)!)
  expect(await screen.findByText('Souvlaki Space Station')).toBeTruthy()
  expect(screen.getByText('When the Sun Hits')).toBeTruthy()
})

it('recent songs: empty state', async () => {
  stub()
  wrap(<GenrePage genreKey={GENRE_KEY} />)
  expect(await screen.findByText('No recent songs yet.')).toBeTruthy()
})

it('recent songs: 503 (feeds disabled) stays inside the panel, the rest of the page works', async () => {
  stub({ recent: () => json({}, 503), tracks: () => json(tracksPage([track('t1', 'Alison', 5)])) })
  wrap(<GenrePage genreKey={GENRE_KEY} />)
  const alert = await screen.findByRole('alert')
  expect(alert.textContent).toContain('currently unavailable')
  expect(within(alert.closest('section') as HTMLElement).queryByText('No recent songs yet.')).toBeNull()
  expect(screen.getByRole('heading', { name: 'Shoegaze', level: 1 })).toBeTruthy()
  expect(await screen.findByText('Alison')).toBeTruthy()
})
