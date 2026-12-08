import { setMetric, useMetric, type Metric } from '../../app/metric'
import { IconButton } from './IconButton'
import { Icon, type IconName } from './Icon'

// Fixed order: Home always first.
const TARGETS: { href: string; label: string; icon: IconName }[] = [
  { href: '/', label: 'Home', icon: 'home' },
  { href: '/history', label: 'Listening history', icon: 'history' },
  { href: '/search', label: 'Search', icon: 'search' },
]

const OTHER: Record<Metric, Metric> = { listens: 'minutes', minutes: 'listens' }
const METRIC_ICON_SIZE = 18
const METRIC_ICON: Record<Metric, IconName> = { listens: 'library_music', minutes: 'timelapse' }

/** Switches what the app counts. Both icons stay mounted; CSS spins the active one in and the other out. */
function MetricButton() {
  const metric = useMetric()
  const label = `Counting ${metric}. Switch to ${OTHER[metric]}`
  return <button type="button" className="icon-button icon-button--bare metric-button" aria-label={label} title={label} data-metric={metric} onClick={() => setMetric(OTHER[metric])}>
    <span className="metric-button-disc">
      {(Object.keys(METRIC_ICON) as Metric[]).map(key => <span key={key} className="metric-button-icon" data-active={metric === key}><Icon name={METRIC_ICON[key]} size={METRIC_ICON_SIZE} /></span>)}
    </span>
  </button>
}

/** Top-left floating bubble (one container) with the same items on every page: navigation links and the metric switch. */
export function FloatingNav() {
  return <nav className="floating-nav" aria-label="Page navigation">
    {TARGETS.map(t => <IconButton key={t.href} icon={t.icon} label={t.label} href={t.href} bare />)}
    <MetricButton />
  </nav>
}
