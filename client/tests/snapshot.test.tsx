import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { fetchChart, fetchCountryArtists, fetchSummary } from '../src/api/client'
import { useChartQuery } from '../src/features/dashboard/ChartSection'
import { SnapshotFreshness, SnapshotProvider } from '../src/features/dashboard/snapshot'
import { SummaryStats } from '../src/features/dashboard/SummaryStats'

const filters = { from: '2026-01-05', to: '2026-01-06', tz: 'UTC' }
const summary = (id: number) => ({ minutes: 1, plays: 2, tracks: 3, artists: 4, snapshot: { id, built_at: `2026-12-0${id}T10:00:00Z` } })
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status })

let calls: string[]
beforeEach(() => { calls = [] })
afterEach(() => { cleanup(); vi.unstubAllGlobals() })

it('adds the snapshot pin to chart, summary and country-artist requests only when given', async () => {
  const fetchMock = vi.fn(async () => json({}))
  vi.stubGlobal('fetch', fetchMock)
  await fetchChart('/api/rankings/artists', filters, undefined, 7)
  await fetchChart('/api/pies/artists', filters)
  await fetchSummary(filters, undefined, 7)
  await fetchCountryArtists('US', filters, undefined, 7)
  const urls = fetchMock.mock.calls.map(call => String((call as unknown[])[0]))
  expect(urls[0]).toContain('snapshot=7')
  expect(urls[1]).not.toContain('snapshot')
  expect(urls[2]).toContain('snapshot=7')
  expect(urls[3]).toContain('snapshot=7')
})

function Harness({ range }: { range: typeof filters }) {
  const chart = useChartQuery('/api/rankings/artists', range)
  return <><SummaryStats filters={range} onTimezoneRejected={() => {}} /><p data-testid="chart">{chart.data ? 'chart ok' : chart.isError ? 'chart error' : 'chart loading'}</p><SnapshotFreshness /></>
}
const tree = (range: typeof filters, client: QueryClient) => <QueryClientProvider client={client}><SnapshotProvider><Harness range={range} /></SnapshotProvider></QueryClientProvider>
const newClient = () => new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })

it('waits for the summary snapshot, pins charts to it and shows the build time', async () => {
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    calls.push(url)
    return url.startsWith('/api/summary') ? json(summary(5)) : json({ items: [] })
  }))
  render(tree(filters, newClient()))
  expect(screen.getByTestId('chart').textContent).toBe('chart loading')
  expect(calls).toHaveLength(1)
  expect(calls[0]).toMatch(/^\/api\/summary\?/)
  expect(calls[0]).not.toContain('snapshot')
  await waitFor(() => expect(screen.getByTestId('chart').textContent).toBe('chart ok'))
  expect(calls.filter(url => url.startsWith('/api/rankings')).every(url => url.includes('snapshot=5'))).toBe(true)
  expect(document.querySelector('.snapshot-freshness time')?.getAttribute('datetime')).toBe('2026-12-05T10:00:00Z')
})

it('without a snapshot in the response (legacy path) charts load unpinned', async () => {
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    calls.push(url)
    return url.startsWith('/api/summary') ? json({ minutes: 1, plays: 2, tracks: 3, artists: 4, snapshot: null }) : json({ items: [] })
  }))
  render(tree(filters, newClient()))
  await waitFor(() => expect(screen.getByTestId('chart').textContent).toBe('chart ok'))
  expect(calls.some(url => url.includes('snapshot'))).toBe(false)
  expect(document.querySelector('.snapshot-freshness')).toBeNull()
})

it('on 410 drops the pin and refetches summary and chart as a unit on the new snapshot', async () => {
  let current = 5
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    calls.push(url)
    const pinned = /snapshot=(\d+)/.exec(url)?.[1]
    if (pinned !== undefined && Number(pinned) !== current) return json({ code: 'snapshot_expired', message: 'Statistics snapshot expired', details: [], current_snapshot_id: current }, 410)
    return url.startsWith('/api/summary') ? json(summary(current)) : json({ items: [] })
  }))
  const client = newClient()
  const view = render(tree(filters, client))
  await waitFor(() => expect(screen.getByTestId('chart').textContent).toBe('chart ok'))
  current = 6 // a rebuild published snapshot 6 and retired 5
  calls.length = 0
  view.rerender(tree({ ...filters, to: '2026-01-07' }, client)) // new range: pinned requests hit 410
  await waitFor(() => expect(document.querySelector('.snapshot-freshness time')?.getAttribute('datetime')).toBe('2026-12-06T10:00:00Z'))
  await waitFor(() => expect(screen.getByTestId('chart').textContent).toBe('chart ok'))
  const last = calls.filter(url => url.startsWith('/api/rankings')).at(-1)
  expect(last).toContain('snapshot=6')
  // The unpinned summary named snapshot 6; it is not refetched afterwards.
  expect(calls.filter(url => url.startsWith('/api/summary')).at(-1)).not.toContain('snapshot')
})
