import { AppProviders } from './support/providers'
import { QueryClient } from '@tanstack/react-query'
import { render, screen, cleanup, fireEvent, waitFor, act } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { App } from '../src/app/App'
import { setMetric } from '../src/app/metric'
import { installDialogStub } from './dialog'
import { mockChart, mockSummary } from './support/mock'
import type { ChartPath } from '../src/api/client'

vi.mock('../src/components/ui/SyncStatus', () => ({ SyncStatus: () => <p>Sync status</p> }))
vi.mock('../src/components/charts', () => ({
  stableColor: () => '#88ccaa',
  HeatmapChart: () => <p>Daily chart</p>, CountryChart: () => <p>Country chart</p>,
  EvolutionChart: () => <p>Evolution chart</p>, PieChart: () => <p>Pie chart</p>,
}))

type Years = number[] | null | undefined
let queryClient: QueryClient
let years: Years
let failYear: string | null

beforeEach(() => {
  localStorage.clear()
  installDialogStub()
  years = [2026, 2024, 2022]
  failYear = null
  vi.setSystemTime(new Date('2026-11-21T12:00:00Z'))
  vi.spyOn(Intl.DateTimeFormat.prototype, 'resolvedOptions').mockReturnValue({ timeZone: 'UTC' } as Intl.ResolvedDateTimeFormatOptions)
  window.history.replaceState(null, '', '?preset=7d')
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const parsed = new URL(url, 'http://localhost')
    const filters = { from: parsed.searchParams.get('from') ?? '', to: parsed.searchParams.get('to') ?? '', tz: parsed.searchParams.get('tz') ?? '' }
    if (parsed.pathname === '/api/heatmap' && failYear && filters.from === `${failYear}-01-01`) {
      failYear = null // fail once, then recover
      return new Response(JSON.stringify({ code: 'internal', message: 'boom', details: [] }), { status: 500 })
    }
    let body: unknown = parsed.pathname === '/api/summary' ? mockSummary(filters) : mockChart(parsed.pathname as ChartPath, filters)
    if (parsed.pathname === '/api/heatmap' && years !== undefined) body = { ...(body as object), years }
    else if (parsed.pathname === '/api/heatmap') delete (body as { years?: unknown }).years
    return new Response(JSON.stringify(body), { status: 200 })
  }))
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })
})
afterEach(() => { cleanup(); queryClient.clear(); localStorage.clear(); vi.unstubAllGlobals(); vi.restoreAllMocks(); vi.useRealTimers() })
const showApp = () => render(<AppProviders client={queryClient}><App /></AppProviders>)
const heatCalls = () => vi.mocked(fetch).mock.calls.map(([url]) => new URL(String(url), 'http://localhost')).filter(url => url.pathname === '/api/heatmap')
const lastHeat = () => Object.fromEntries(heatCalls().at(-1)!.searchParams)
const picker = () => screen.queryByRole('group', { name: 'Heatmap period' })
const pickerButtons = () => [...picker()!.querySelectorAll('button')]
const isPressed = (name: string) => screen.getByRole('button', { name }).getAttribute('aria-pressed')
const ready = async () => { showApp(); await screen.findByText('Daily chart') }

it('shows the picker from the heatmap years, newest first, rolling pressed', async () => {
  await ready()
  await waitFor(() => expect(picker()).not.toBeNull())
  expect(pickerButtons().map(b => b.textContent)).toEqual(['Last 12 months', '2026', '2024', '2022'])
  expect(isPressed('Last 12 months')).toBe('true')
  expect(lastHeat()).toMatchObject({ from: '2025-11-22', to: '2026-11-21', tz: 'UTC' })
})

it('selecting a year requests Jan 1 to Dec 31 with the same tz, and Last 12 months restores the rolling range', async () => {
  await ready()
  await waitFor(() => expect(picker()).not.toBeNull())
  fireEvent.click(screen.getByRole('button', { name: '2024' }))
  await waitFor(() => expect(lastHeat()).toMatchObject({ from: '2024-01-01', to: '2024-12-31', tz: 'UTC' }))
  await waitFor(() => expect(isPressed('2024')).toBe('true'))
  expect(isPressed('Last 12 months')).toBe('false')
  fireEvent.click(screen.getByRole('button', { name: 'Last 12 months' }))
  await waitFor(() => expect(isPressed('Last 12 months')).toBe('true'))
  expect(lastHeat()).toMatchObject({ from: '2025-11-22', to: '2026-11-21', tz: 'UTC' })
})

it('changing the dashboard period neither refetches nor resets the heatmap', async () => {
  await ready()
  await waitFor(() => expect(picker()).not.toBeNull())
  fireEvent.click(screen.getByRole('button', { name: '2022' }))
  await waitFor(() => expect(isPressed('2022')).toBe('true'))
  await waitFor(() => expect(lastHeat().from).toBe('2022-01-01'))
  const before = heatCalls().length
  const total = vi.mocked(fetch).mock.calls.length
  fireEvent.click(screen.getByRole('button', { name: '30 days' }))
  await waitFor(() => expect(vi.mocked(fetch).mock.calls.length).toBeGreaterThan(total))
  await act(async () => { await Promise.resolve() })
  expect(heatCalls()).toHaveLength(before)
  expect(isPressed('2022')).toBe('true')
})

it('applies metric=minutes to the selected year request', async () => {
  await ready()
  await waitFor(() => expect(picker()).not.toBeNull())
  fireEvent.click(screen.getByRole('button', { name: '2024' }))
  await waitFor(() => expect(lastHeat().from).toBe('2024-01-01'))
  act(() => setMetric('minutes'))
  await waitFor(() => expect(lastHeat()).toMatchObject({ from: '2024-01-01', to: '2024-12-31', tz: 'UTC', metric: 'minutes' }))
  expect(isPressed('2024')).toBe('true')
})

for (const [label, value] of [['null', null], ['absent', undefined]] as const) {
  it(`hides the picker when years is ${label}; rolling still loads`, async () => {
    years = value
    await ready()
    await waitFor(() => expect(heatCalls().length).toBeGreaterThan(0))
    expect(picker()).toBeNull()
    expect(screen.queryByRole('button', { name: 'Last 12 months' })).toBeNull()
    expect(lastHeat()).toMatchObject({ from: '2025-11-22', to: '2026-11-21', tz: 'UTC' })
  })
}

it('keeps the picker after a failed year fetch and recovers on retry', async () => {
  await ready()
  await waitFor(() => expect(picker()).not.toBeNull())
  failYear = '2024'
  fireEvent.click(screen.getByRole('button', { name: '2024' }))
  expect(await screen.findByRole('button', { name: /retry/i })).toBeTruthy()
  expect(picker()).not.toBeNull()
  expect(isPressed('2024')).toBe('true')
  expect(pickerButtons().map(b => b.textContent)).toEqual(['Last 12 months', '2026', '2024', '2022'])
  fireEvent.click(screen.getByRole('button', { name: /retry/i }))
  expect(await screen.findByText('Daily chart')).toBeTruthy()
  expect(lastHeat()).toMatchObject({ from: '2024-01-01', to: '2024-12-31' })
  expect(picker()).not.toBeNull()
})
