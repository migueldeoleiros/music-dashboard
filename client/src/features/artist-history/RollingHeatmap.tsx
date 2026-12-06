import { useQuery } from '@tanstack/react-query'
import type { components } from '../../api/schema'
import { fetchHistoryJson, HistoryApiError, type ArtistHeatmap } from '../../api/history'
import { Panel } from '../../components/ui'
import { HeatmapPanel } from '../dashboard/HeatmapPanel'
import { browserTimezone, todayInZone } from '../dashboard/filters'
import { HeatmapSkeleton } from '../dashboard/ChartSkeleton'
import { metricParams, useMetric } from '../../app/metric'
import { FeedError } from './FeedParts'

// Artist and genre heatmaps share one shape (cells + year); only the base URL differs.
type HeatmapPayload = Pick<ArtistHeatmap, 'cells' | 'year'>
const NO_COVERAGE = { included_listens: 0, excluded_listens: 0, total_listens: 0 }

function addDays(day: string, delta: number) {
  const date = new Date(`${day}T12:00:00Z`)
  date.setUTCDate(date.getUTCDate() + delta)
  return date.toISOString().slice(0, 10)
}

// Rolling last year for one entity (artist or genre). The endpoint is per calendar year, so merge current + previous year.
export function RollingHeatmap({ queryKey, api }: { queryKey: readonly unknown[]; api: string }) {
  const metric = useMetric()
  const query = useQuery({
    queryKey: [...queryKey, browserTimezone(), metric],
    queryFn: async ({ signal }) => {
      const load = async (tz: string, year?: number) => fetchHistoryJson<HeatmapPayload>(`${api}/heatmap?${new URLSearchParams({ tz, ...(year === undefined ? {} : { year: String(year) }), ...metricParams(metric) })}`, signal)
      let tz = browserTimezone()
      let current: HeatmapPayload
      try { current = await load(tz) } catch (error) {
        if (tz === 'UTC' || !(error instanceof HistoryApiError && error.status === 400)) throw error
        tz = 'UTC'
        current = await load(tz)
      }
      const previous = await load(tz, current.year - 1).catch(() => null)
      const to = todayInZone(tz)
      const from = addDays(to, -364)
      const cells = [...(previous?.cells ?? []), ...current.cells].filter(cell => cell.day >= from && cell.day <= to)
      return { cells, range: { from, to, tz }, week_starts_on: 'monday', fixture: false, generation: 0, last_updated: null, coverage: { listens: NO_COVERAGE } } as unknown as components['schemas']['HeatmapResponse']
    },
    retry: false,
  })
  return <Panel title="Daily listening" variant="heatmap">
    {query.isPending && <HeatmapSkeleton label="Daily listening" from={addDays(todayInZone(browserTimezone()), -364)} to={todayInZone(browserTimezone())} />}
    <FeedError error={query.error} retry={() => void query.refetch()} />
    {query.data && <HeatmapPanel data={query.data} />}
  </Panel>
}

