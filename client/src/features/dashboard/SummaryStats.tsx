import { useEffect } from 'react'
import { useQuery } from '@tanstack/react-query'
import { ApiError, fetchSummary } from '../../api/client'
import { useExpireOn410, useSnapshot } from './snapshot'
import type { Filters } from './filters'

const number = new Intl.NumberFormat()

type Props = { filters: Filters; onTimezoneRejected: () => void }

// Whole-range totals: only the date range and timezone matter, never the Plays/Minutes metric.
export function SummaryStats({ filters, onTimezoneRejected }: Props) {
  const { from, to, tz } = filters
  const { snapshot, adopt } = useSnapshot()
  const pin = snapshot?.id
  // Unpinned until a snapshot is adopted; then pinned (key excludes the pin: an expiry resets this query).
  const query = useQuery({ queryKey: ['/api/summary', { from, to, tz }], queryFn: ({ signal }) => fetchSummary({ from, to, tz }, signal, pin), retry: false })
  useExpireOn410(query.error)
  const { data: summary, isError, error } = query
  // The first answer names the snapshot (or none on the legacy path); a failure must not block the charts.
  useEffect(() => { if (summary) adopt(summary.snapshot) }, [summary, adopt])
  useEffect(() => { if (isError && !(error instanceof ApiError && error.status === 410)) adopt(null) }, [isError, error, adopt])
  useEffect(() => { if (query.error instanceof ApiError && query.error.timezoneRejected && tz !== 'UTC') onTimezoneRejected() }, [query.error, tz, onTimezoneRejected])
  const data = query.data
  const stats = [
    ['Minutes', data && Math.round(data.minutes)],
    ['Plays', data?.plays],
    ['Tracks', data?.tracks],
    ['Artists', data?.artists],
  ] as const
  // Unknown values (loading or failed) show a dash, never a stale or fake zero.
  return <dl className="summary-stats" aria-label="Listening totals" aria-busy={query.isPending}>
    {stats.map(([label, value]) => <div className="summary-stat" key={label}>
      <dt className="card-title">{label}</dt>
      <dd className="summary-value">{value === undefined ? '—' : number.format(value)}</dd>
    </div>)}
  </dl>
}
