type Props = {
  /** Years with listens, any order. Shown newest first. */
  years: readonly number[]
  /** Selected calendar year, or null for the default rolling 12 months. */
  selected: number | null
  onSelect: (year: number | null) => void
}

// Subtle year buttons sharing the heatmap legend row. Clicking the selected year goes back to the rolling window.
export function HeatmapPeriodPicker({ years, selected, onSelect }: Props) {
  const list = [...new Set(years)].sort((a, b) => b - a)
  if (list.length === 0) return null
  return <div className="heat-periods" role="group" aria-label="Heatmap year">
    {list.map(year => <button key={year} type="button" aria-pressed={selected === year} onClick={() => onSelect(selected === year ? null : year)}>{year}</button>)}
  </div>
}
