export const ROLLING_LABEL = 'Last 12 months'

type Props = {
  /** Years with listens, any order. Shown newest first. */
  years: readonly number[]
  /** Selected calendar year, or null for the rolling window. */
  selected: number | null
  onSelect: (year: number | null) => void
}

// Subtle toggle buttons under a heatmap. Lives outside the chart's scroller so it never scrolls away.
export function HeatmapPeriodPicker({ years, selected, onSelect }: Props) {
  const list = [...new Set(years)].sort((a, b) => b - a)
  return <div className="heat-periods" role="group" aria-label="Heatmap period">
    <button type="button" aria-pressed={selected === null} onClick={() => onSelect(null)}>{ROLLING_LABEL}</button>
    {list.map(year => <button key={year} type="button" aria-pressed={selected === year} onClick={() => onSelect(year)}>{year}</button>)}
  </div>
}
