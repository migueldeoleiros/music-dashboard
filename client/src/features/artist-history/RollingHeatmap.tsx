import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { fetchHistoryJson, HistoryApiError, type ArtistHeatmap } from '../../api/history'
import { Panel } from '../../components/ui'
import type { HeatmapView } from '../../components/charts/builders'
import { HeatmapPanel } from '../dashboard/HeatmapPanel'
import { HeatmapPeriodPicker } from '../dashboard/HeatmapPeriodPicker'
import { addDays, browserTimezone, calendarYearRange, todayInZone } from '../dashboard/filters'
import { HeatmapSkeleton } from '../dashboard/ChartSkeleton'
import { metricParams, useMetric } from '../../app/metric'
import { FeedError } from './FeedParts'

// Artist and genre heatmaps share one shape (cells + year + years); only the base URL differs.
type HeatmapPayload = Pick<ArtistHeatmap, 'cells' | 'year' | 'years'>

const rollingRange = (tz: string) => { const to = todayInZone(tz); return { from: addDays(to, -364), to } }

// One entity (artist or genre): the rolling last 12 months (default) or one calendar year.
// The endpoint is per calendar year: rolling merges the current and, only when the window reaches back and it has listens, the previous year.
export function RollingHeatmap({ queryKey, api }: { queryKey: readonly unknown[]; api: string }) {
  const metric = useMetric()
  const [selected, setSelected] = useState<number | null>(null)
  const [years, setYears] = useState<number[]>([])
  const query = useQuery({
    queryKey: [...queryKey, browserTimezone(), metric, selected ?? 'rolling'],
    queryFn: async ({ signal }): Promise<HeatmapView> => {
      let tz = browserTimezone()
      const load = (year?: number) => fetchHistoryJson<HeatmapPayload>(`${api}/heatmap?${new URLSearchParams({ tz, ...(year === undefined ? {} : { year: String(year) }), ...metricParams(metric) })}`, signal)
      // A 400 means the browser zone is unknown to the server: use UTC for every request of this view.
      const first = async (year?: number) => {
        try { return await load(year) } catch (error) {
          if (tz === 'UTC' || !(error instanceof HistoryApiError && error.status === 400)) throw error
          tz = 'UTC'
          return load(year)
        }
      }
      if (selected !== null) {
        const payload = await first(selected)
        setYears(payload.years)
        return { cells: payload.cells, range: { ...calendarYearRange(selected), tz } }
      }
      const current = await first()
      setYears(current.years) // publish early: the picker must survive a failing previous-year request
      const { from, to } = rollingRange(tz)
      // A failed previous-year request fails the whole view: it must not look like an empty year.
      const previous = Number(from.slice(0, 4)) < Number(to.slice(0, 4)) && current.years.includes(current.year - 1) ? await load(current.year - 1) : null
      const cells = [...(previous?.cells ?? []), ...current.cells].filter(cell => cell.day >= from && cell.day <= to)
      return { cells, range: { from, to, tz } }
    },
    retry: false,
  })
  const tz = browserTimezone()
  const range = selected === null ? rollingRange(tz) : calendarYearRange(selected)
  const picker = <HeatmapPeriodPicker years={years} selected={selected} onSelect={setSelected} />
  return <Panel title="Daily listening" variant="heatmap">
    {query.isPending && <HeatmapSkeleton label="Daily listening" from={range.from} to={range.to} controls={picker} />}
    <FeedError error={query.error} retry={() => void query.refetch()} />
    {query.isError && <div className="heat-foot">{picker}</div>}
    {query.data && <HeatmapPanel data={query.data} controls={picker} />}
  </Panel>
}
