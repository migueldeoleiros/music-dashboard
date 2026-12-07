import { QueryClient } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { setMetric } from '../src/app/metric'
import { RollingHeatmap } from '../src/features/artist-history/RollingHeatmap'
import { HeatmapPeriodPicker } from '../src/features/dashboard/HeatmapPeriodPicker'
import { AppProviders } from './support/providers'

vi.mock('../src/components/charts', () => ({
  HeatmapChart: ({ data, controls }: { data: { cells: { day: string }[]; range: { from: string; to: string; tz: string } }; controls?: React.ReactNode }) =>
    <div><p data-testid="chart">{`${data.range.from}..${data.range.to} ${data.range.tz} cells=${data.cells.map(c => c.day).join(',')}`}</p>{controls}</div>,
}))

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status })
const payload = (year: number, days: string[], years = [2026, 2025, 2022]) => ({ year, years, timezone: 'UTC', week_starts_on: 'monday', cells: days.map(day => ({ day, listens: 1 })) })
let queryClient: QueryClient
const show = (key = 'a') => render(<AppProviders client={queryClient}><RollingHeatmap queryKey={['artist-heatmap', key]} api={`/api/artists/${key}`} /></AppProviders>)
const heatCalls = () => vi.mocked(fetch).mock.calls.map(([url]) => new URL(String(url), 'http://localhost')).filter(url => url.pathname.endsWith('/heatmap'))
const yearsOf = () => heatCalls().map(url => url.searchParams.get('year'))
const chart = () => screen.findByTestId('chart')

beforeEach(() => {
  localStorage.clear()
  vi.setSystemTime(new Date('2026-11-21T12:00:00Z'))
  vi.spyOn(Intl.DateTimeFormat.prototype, 'resolvedOptions').mockReturnValue({ timeZone: 'UTC' } as Intl.ResolvedDateTimeFormatOptions)
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })
  vi.stubGlobal('fetch', vi.fn(async (input: string) => {
    const year = new URL(input, 'http://localhost').searchParams.get('year')
    return json(year === '2025' ? payload(2025, ['2025-12-01', '2025-01-01']) : year ? payload(Number(year), [`${year}-02-02`]) : payload(2026, ['2026-02-02']))
  }))
})
afterEach(() => { cleanup(); queryClient.clear(); vi.unstubAllGlobals(); vi.restoreAllMocks(); vi.useRealTimers(); localStorage.clear() })

it('picker: years newest first, no duplicates, aria-pressed, no rolling button; clicking the selected year clears it', () => {
  const onSelect = vi.fn()
  render(<HeatmapPeriodPicker years={[2022, 2026, 2025, 2026]} selected={2025} onSelect={onSelect} />)
  const buttons = screen.getAllByRole('button')
  expect(buttons.map(b => b.textContent)).toEqual(['2026', '2025', '2022'])
  expect(buttons.map(b => b.getAttribute('aria-pressed'))).toEqual(['false', 'true', 'false'])
  fireEvent.click(buttons[1])
  expect(onSelect).toHaveBeenCalledWith(null)
  fireEvent.click(buttons[2])
  expect(onSelect).toHaveBeenCalledWith(2022)
})

it('rolling mode merges current and previous year (only because it has listens) and trims to 365 days', async () => {
  show()
  expect((await chart()).textContent).toBe('2025-11-22..2026-11-21 UTC cells=2025-12-01,2026-02-02')
  expect(yearsOf()).toEqual([null, '2025'])
  expect(screen.getAllByRole('button').map(b => [b.textContent, b.getAttribute('aria-pressed')])).toEqual([['2026', 'false'], ['2025', 'false'], ['2022', 'false']])
})

it('skips the previous-year request when that year has no listens', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => json(payload(2026, ['2026-02-02'], [2026, 2022]))))
  show()
  await chart()
  expect(yearsOf()).toEqual([null])
})

it('calendar mode requests only the chosen year, shows Jan 1 to Dec 31, and can return to rolling', async () => {
  show()
  await chart()
  vi.mocked(fetch).mockClear()
  fireEvent.click(screen.getByRole('button', { name: '2022' }))
  await waitFor(() => expect(screen.getByTestId('chart').textContent).toBe('2022-01-01..2022-12-31 UTC cells=2022-02-02'))
  expect(yearsOf()).toEqual(['2022'])
  expect(screen.getByRole('button', { name: '2022' }).getAttribute('aria-pressed')).toBe('true')
  fireEvent.click(screen.getByRole('button', { name: '2022' })) // the selected year again: back to rolling
  await waitFor(() => expect(screen.getByTestId('chart').textContent).toContain('2025-11-22..2026-11-21'))
  expect(screen.getByRole('button', { name: '2022' }).getAttribute('aria-pressed')).toBe('false')
})

it('a successful empty year still renders the grid, not an empty state', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => json(payload(2026, [], [2026]))))
  show()
  expect((await chart()).textContent).toBe('2025-11-22..2026-11-21 UTC cells=')
  expect(screen.queryByText(/No listening data/)).toBeNull()
})

it('a failed previous-year request is an error with retry and a usable picker, not an empty grid', async () => {
  let failPrevious = true
  vi.stubGlobal('fetch', vi.fn(async (input: string) => {
    const year = new URL(input, 'http://localhost').searchParams.get('year')
    if (year === '2025' && failPrevious) return json({}, 503)
    return json(year ? payload(Number(year), [`${year}-12-01`]) : payload(2026, ['2026-02-02']))
  }))
  show()
  expect(await screen.findByRole('alert')).toBeTruthy()
  expect(screen.queryByTestId('chart')).toBeNull()
  expect(screen.getAllByRole('button').map(b => b.textContent)).toContain('2022') // picker survives the failure
  failPrevious = false
  fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
  expect((await chart()).textContent).toContain('cells=2025-12-01,2026-02-02')
  // a failed calendar year keeps the picker too
  vi.mocked(fetch).mockImplementation(async () => json({}, 503))
  fireEvent.click(screen.getByRole('button', { name: '2022' }))
  expect(await screen.findByRole('alert')).toBeTruthy()
  expect(screen.getByRole('button', { name: '2022' }).getAttribute('aria-pressed')).toBe('true')
})

it('falls back to UTC for rolling and calendar requests when the server rejects the browser timezone', async () => {
  vi.spyOn(Intl.DateTimeFormat.prototype, 'resolvedOptions').mockReturnValue({ timeZone: 'Not/AZone' } as Intl.ResolvedDateTimeFormatOptions)
  vi.stubGlobal('fetch', vi.fn(async (input: string) => {
    const url = new URL(input, 'http://localhost')
    if (url.searchParams.get('tz') !== 'UTC') return json({ code: 'invalid_request', message: 'bad tz', details: [] }, 400)
    return json(payload(Number(url.searchParams.get('year') ?? 2026), ['2026-02-02']))
  }))
  show()
  expect((await chart()).textContent).toContain(' UTC ')
  fireEvent.click(screen.getByRole('button', { name: '2022' }))
  await waitFor(() => expect(screen.getByTestId('chart').textContent).toContain('2022-01-01..2022-12-31 UTC'))
  expect(heatCalls().at(-1)!.searchParams.get('tz')).toBe('UTC')
})

it('metric change refetches the selected year and keeps the selection; entity change resets it', async () => {
  const { rerender } = show('a')
  await chart()
  fireEvent.click(screen.getByRole('button', { name: '2022' }))
  await waitFor(() => expect(screen.getByTestId('chart').textContent).toContain('2022-01-01'))
  vi.mocked(fetch).mockClear()
  setMetric('minutes')
  await waitFor(() => expect(heatCalls()).toHaveLength(1))
  expect(heatCalls()[0].searchParams.get('year')).toBe('2022')
  expect(heatCalls()[0].searchParams.get('metric')).toBe('minutes')
  expect(screen.getByRole('button', { name: '2022' }).getAttribute('aria-pressed')).toBe('true')
  vi.mocked(fetch).mockClear()
  rerender(<AppProviders client={queryClient}><RollingHeatmap key="b" queryKey={['artist-heatmap', 'b']} api="/api/artists/b" /></AppProviders>)
  await waitFor(() => expect(screen.getByRole('button', { name: '2022' }).getAttribute('aria-pressed')).toBe('false'))
  expect(yearsOf()).toContain(null)
  expect(yearsOf()).not.toContain('2022')
})
