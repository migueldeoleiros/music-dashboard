import { lazy, Suspense } from 'react'
import type { HeatmapView } from '../../components/charts/builders'
import { HeatmapSkeleton } from './ChartSkeleton'

const HeatmapChart = lazy(() => import('../../components/charts').then(m => ({ default: m.HeatmapChart })))

// Heatmap body for any [from, to] window. Empty results still draw the neutral grid; errors are handled by the caller.
// The chart (and echarts) load lazily; the empty-grid skeleton holds its place meanwhile.
export function HeatmapPanel({ data }: { data: HeatmapView }) {
  return <Suspense fallback={<HeatmapSkeleton label="Daily listening" from={data.range.from} to={data.range.to} />}><HeatmapChart data={data} /></Suspense>
}
