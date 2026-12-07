import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { ChartPanel } from '../features/dashboard/ChartPanel'
import { Controls } from '../features/dashboard/Controls'
import { browserTimezone, presetRange, readFilters, readPeriod, rollingYearRange, utcFallback, validateFilters, writeFilters, type Filters, type Period } from '../features/dashboard/filters'
import { CountryArtistsPanel } from '../features/origin-map/CountryArtistsPanel'
import { CountryRankingPanel } from '../features/origin-map/CountryRankingPanel'
import { FloatingNav } from '../components/ui/FloatingNav'
import { useNotify } from '../components/ui/Notice'
import { SyncStatus } from '../components/ui/SyncStatus'
import { SnapshotFreshness, SnapshotProvider } from '../features/dashboard/snapshot'
import { SummaryStats } from '../features/dashboard/SummaryStats'
import { MetricToggle } from '../features/dashboard/MetricToggle'
import { useMetric } from './metric'
import { ArtistPage } from '../features/artist-history/ArtistPage'
import { GenrePage } from '../features/genre-history/GenrePage'
import { SearchPage } from '../features/search/SearchPage'
import { HistoryPage } from '../features/artist-history/HistoryPage'

type State = { filters: Filters; period: Period }
// The request timezone always comes from the browser; it is never read from or written to the URL.
// After the API rejects it, the visible UTC fallback is kept in memory for later navigation in this page session.
const readState = (tz: string = browserTimezone()): State => {
  const filters = readFilters(window.location.search, tz)
  return { filters, period: readPeriod(window.location.search, filters) }
}

function NotFound({ children }: { children: ReactNode }) {
  return <main className="app"><FloatingNav items={['home', 'search']} />{children}<a href="/">Dashboard</a></main>
}

function safeDecode(value: string): string | null {
  try {
    return decodeURIComponent(value)
  } catch {
    return null
  }
}

export function App() {
  const [pathname, setPathname] = useState(window.location.pathname)
  useEffect(() => {
    const update = () => setPathname(window.location.pathname)
    window.addEventListener('popstate', update)
    return () => window.removeEventListener('popstate', update)
  }, [])
  if (pathname === '/history') return <HistoryPage />
  if (pathname === '/search') return <SearchPage />
  const match = /^\/artists\/([^/]+)\/?$/.exec(pathname)
  if (match) {
    const key = safeDecode(match[1])
    if (key === null) return <NotFound><h1>Artist not found</h1></NotFound>
    return <ArtistPage artistKey={key} />
  }
  const genre = /^\/genres\/([^/]+)\/?$/.exec(pathname)
  if (genre) {
    const key = safeDecode(genre[1])
    if (key === null) return <NotFound><h1>Genre not found</h1></NotFound>
    return <GenrePage genreKey={key} />
  }
  if (pathname !== '/') return <NotFound><h1>Page not found</h1></NotFound>
  return <><Dashboard /><FloatingNav items={['history', 'search']} /></>
}

function Dashboard() {
  const [{ filters, period }, setState] = useState(() => readState())
  const zone = useRef(browserTimezone())
  const notify = useNotify()
  // Kept across period changes: the panel refetches with the new shared filters (an empty range shows its empty state).
  const [selectedCountry, setSelectedCountry] = useState<string | null>(null)
  const originsRef = useRef<HTMLElement>(null)
  const closeCountry = useCallback(() => setSelectedCountry(null), [])
  const apply = useCallback((next: Filters, nextPeriod: Period) => {
    window.history.pushState(null, '', writeFilters(next, window.location.search, nextPeriod))
    setState({ filters: next, period: nextPeriod })
  }, [])
  const fallbackTimezone = useCallback(() => {
    zone.current = 'UTC'
    setState(previous => {
      if (previous.filters.tz === 'UTC') return previous
      const next = previous.period === 'custom' ? utcFallback(previous.filters) : presetRange(previous.period, 'UTC')
      window.history.replaceState(null, '', writeFilters(next, window.location.search, previous.period))
      return { filters: next, period: previous.period }
    })
    notify('The API does not support your browser timezone, so dates are shown in UTC.')
  }, [notify])
  useEffect(() => {
    window.history.replaceState(null, '', writeFilters(filters, window.location.search, period))
    const onPopState = () => {
      const next = readState(zone.current)
      window.history.replaceState(null, '', writeFilters(next.filters, window.location.search, next.period))
      setState(next)
    }
    window.addEventListener('popstate', onPopState)
    return () => window.removeEventListener('popstate', onPopState)
    // Initial normalization only; subsequent navigation uses apply / popstate.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])
  const error = validateFilters(filters)
  const metric = useMetric()
  // Minutes apply to rankings, the map and the heatmap; pies and evolution always count listens.
  const counted = (value: Filters): Filters => metric === 'minutes' ? { ...value, metric } : value
  const shared = { filters, onTimezoneRejected: fallbackTimezone }
  const sharedCounted = { filters: counted(filters), onTimezoneRejected: fallbackTimezone }
  // Own filters object: rolling 365 days ending today in the visitor tz; the period never reaches it.
  const heatmap = { filters: counted(rollingYearRange(filters.tz)), onTimezoneRejected: fallbackTimezone }
  return <SnapshotProvider bypass={!!error}><main className="app">
    <ChartPanel path="/api/heatmap" label="Daily listening" variant="heatmap" {...heatmap} />
    <Controls filters={filters} period={period} onChange={apply}><MetricToggle /></Controls>
    {error ? <p className="error" role="alert">{error} Adjust the period above.</p> : <>
      <SummaryStats filters={filters} onTimezoneRejected={fallbackTimezone} />
      <section id="rankings" className="dash-section" aria-label="Rankings"><div className="grid-4">{(['tracks', 'artists', 'albums', 'genres'] as const).map(dimension => <ChartPanel key={dimension} path={`/api/rankings/${dimension}`} label={`Top ${dimension}`} {...sharedCounted} />)}</div></section>
      <section id="origins" ref={originsRef} tabIndex={-1} className="dash-section" aria-label="Artist origins">
        <div className="origins-layout has-panel">
          <ChartPanel path="/api/countries" label="Artist origins" selectedCountry={selectedCountry} onCountrySelect={setSelectedCountry} {...sharedCounted} />
          {selectedCountry ? <CountryArtistsPanel code={selectedCountry} filters={sharedCounted.filters} onClose={closeCountry} restoreFocusRef={originsRef} /> : <CountryRankingPanel filters={sharedCounted.filters} onSelect={setSelectedCountry} />}
        </div>
      </section>
      {/* A single calendar day has no evolution to show: both charts are hidden (and not fetched). */}
      {filters.from !== filters.to && <section id="evolution" className="dash-section" aria-label="Evolution"><div className="grid-2">{(['artists', 'genres'] as const).map(dimension => <ChartPanel key={dimension} path={`/api/evolution/${dimension}`} label={`${dimension === 'artists' ? 'Artist' : 'Genre'} evolution`} {...shared} />)}</div></section>}
      <section id="shares" className="dash-section" aria-label="Shares"><div className="grid-2">{(['artists', 'genres'] as const).map(dimension => <ChartPanel key={dimension} path={`/api/pies/${dimension}`} label={`${dimension === 'artists' ? 'Artist' : 'Genre'} shares`} {...shared} />)}</div></section>
    </>}
    <footer className="app-footer">
      <p className="footer-credit">By <a href="https://github.com/migueldeoleiros/music-dashboard" target="_blank" rel="noreferrer">migueldeoleiros</a> with &lt;3</p>
      <SyncStatus />
      <SnapshotFreshness />
    </footer>
  </main></SnapshotProvider>
}
