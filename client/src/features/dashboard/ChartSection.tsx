import { useEffect, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { ApiError, fetchChart, type ChartData, type ChartPath } from '../../api/client'
import { useExpireOn410, useSnapshot } from './snapshot'
import { Panel } from '../../components/ui/Panel'
import { ChartSkeleton } from './ChartSkeleton'
import type { Filters } from './filters'

export function EmptyState() { return <div className="empty-state"><span aria-hidden="true">—</span><p>No listening data available for this view and range.</p><small>Try a wider range. Metadata coverage may still be incomplete.</small></div> }

// Shared by sections and by the period bar (coverage indicator reuses a section's cache entry).
export function useChartQuery(path: ChartPath, filters: Filters, enabled = true) {
  const { ready, snapshot } = useSnapshot()
  const pin = snapshot?.id
  // The pin is part of the key: a new snapshot never reuses data of another one.
  const query = useQuery({ queryKey: [path, filters, pin ?? null], queryFn: ({ signal }) => fetchChart(path, filters, signal, pin), enabled: enabled && ready && !!filters.from && !!filters.to, retry: false })
  useExpireOn410(query.error)
  return query
}

export type ChartSectionProps = {
  path: ChartPath
  /** Concise card title: rendered as a heading right above (outside) the card and used as its accessible name. */
  label: string
  /** Explicit filters: the heatmap passes its own rolling window instead of the shared period. */
  filters: Filters
  variant?: 'default' | 'heatmap'
  /** Heatmap year picker. Shown in the skeleton and after an error; once data arrives the body renders it itself. */
  footer?: ReactNode
  onTimezoneRejected: () => void
  children: (data: ChartData) => ReactNode
}

// Generic card: fetch, loading/error states, fixture tag. The visualization is a render prop.
export function ChartSection({ path, label, filters, variant = 'default', footer, onTimezoneRejected, children }: ChartSectionProps) {
  const query = useChartQuery(path, filters)
  useEffect(() => { if (query.error instanceof ApiError && query.error.timezoneRejected && filters.tz !== 'UTC') onTimezoneRejected() }, [query.error, filters.tz, onTimezoneRejected])
  return <Panel title={label} variant={variant === 'heatmap' ? 'heatmap' : path.includes('/rankings/') ? 'ranking' : 'default'} busy={query.isPending}>
    {query.isPending && <ChartSkeleton path={path} label={label} from={filters.from} to={filters.to} controls={footer} />}
    {query.isError && <div className="error" role="alert"><p>{query.error.message}</p>{query.error instanceof ApiError && query.error.body.details.length > 0 && <ul>{query.error.body.details.map(detail => <li key={detail}>{detail}</li>)}</ul>}<button type="button" onClick={() => { void query.refetch() }}>Retry this view</button></div>}
    {query.isError && footer && <div className="heat-foot">{footer}</div>}
    {query.data && children(query.data)}
  </Panel>
}
