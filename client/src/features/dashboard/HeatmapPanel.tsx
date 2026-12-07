import { lazy, Suspense, type ReactNode } from 'react'
import type { HeatmapView } from '../../components/charts/builders'
import { HeatmapSkeleton } from './ChartSkeleton'

const HeatmapChart = lazy(() => import('../../components/charts').then(m => ({ default: m.HeatmapChart })))

// Heatmap body for any [from, to] window. An empty result is still the full neutral grid.
// `controls` (the year picker) sits left of the Less/More legend, in the skeleton too.
export function HeatmapPanel({ data, controls }: { data: HeatmapView; controls?: ReactNode }) {
  return <Suspense fallback={<HeatmapSkeleton label="Daily listening" from={data.range.from} to={data.range.to} controls={controls} />}><HeatmapChart data={data} controls={controls} /></Suspense>
}
