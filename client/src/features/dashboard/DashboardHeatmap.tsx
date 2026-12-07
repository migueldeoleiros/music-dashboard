import { useState } from 'react'
import { useChartQuery } from './ChartSection'
import { ChartPanel } from './ChartPanel'
import { HeatmapPeriodPicker } from './HeatmapPeriodPicker'
import { calendarYearRange, rollingYearRange, type Filters } from './filters'

type Props = { tz: string; metric?: Filters['metric']; onTimezoneRejected: () => void }

// Dashboard heatmap: rolling 12 months by default, or one calendar year. Independent of the shared period.
export function DashboardHeatmap({ tz, metric, onTimezoneRejected }: Props) {
  const [selected, setSelected] = useState<number | null>(null)
  const [years, setYears] = useState<number[]>([])
  const filters: Filters = {
    ...(selected === null ? rollingYearRange(tz) : { ...calendarYearRange(selected), tz }),
    ...(metric ? { metric } : {}),
  }
  // Same query key as the panel's own, so this reads its cache entry instead of fetching again.
  const loaded = useChartQuery('/api/heatmap', filters).data
  const latest = loaded && 'years' in loaded ? loaded.years : undefined
  // Keep the last known list: the picker must stay usable while another view loads or fails.
  // null/absent (older server) leaves it empty, so only the rolling window is offered.
  if (latest && latest !== years && (latest.length !== years.length || latest.some((y, i) => y !== years[i]))) setYears(latest)
  const footer = years.length > 0 ? <HeatmapPeriodPicker years={years} selected={selected} onSelect={setSelected} /> : null
  return <ChartPanel path="/api/heatmap" label="Daily listening" variant="heatmap" filters={filters} onTimezoneRejected={onTimezoneRejected} footer={footer} />
}
