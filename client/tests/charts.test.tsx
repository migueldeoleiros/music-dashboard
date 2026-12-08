import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

type AnyOpt = Record<string, any> // eslint-disable-line @typescript-eslint/no-explicit-any

const h = vi.hoisted(() => ({
  charts: [] as { setOption: ReturnType<typeof vi.fn>; resize: ReturnType<typeof vi.fn>; dispose: ReturnType<typeof vi.fn>; on: ReturnType<typeof vi.fn> }[],
  handlers: {} as Record<string, (p: unknown) => void>,
  zr: {} as Record<string, (e: unknown) => void>,
  inGrid: { value: true },
  // chart pixel -> [bucket index, value]: x/100 buckets, y as the axis value (tests pass the numbers directly)
  convert: (pos: number[]) => pos,
  registerMap: vi.fn(),
}))

vi.mock('../src/components/charts/echarts', () => ({
  echarts: {
    init: vi.fn(() => {
      const c = {
        setOption: vi.fn(),
        resize: vi.fn(),
        getWidth: () => 600,
        getHeight: () => 380,
        dispose: vi.fn(),
        getZr: () => ({ on: (ev: string, fn: (e: unknown) => void) => { h.zr[ev] = fn } }),
        containPixel: () => h.inGrid.value,
        convertFromPixel: (_: string, pos: number[]) => h.convert(pos),
        on: vi.fn((ev: string, fn: (p: unknown) => void) => {
          h.handlers[ev] = fn
        }),
      }
      h.charts.push(c)
      return c
    }),
    registerMap: h.registerMap,
  },
}))

import { buildRollingGrid, emptyRuns, gapBucketAt, labelledPieIndexes, normalizeShares, resampleMonotone, shareSteps, smoothShares, pieGeometry, pieNarrowHeight, seriesAtValue, worldWidth, MAP_PEAK_COLOR } from '../src/components/charts/builders'
import { CountryChart, EvolutionChart, HeatmapChart, PieChart, stableColor } from '../src/components/charts'
import { esc, mixColors, parseColor, readTheme, seriesColor } from '../src/components/charts/theme'

const roCallbacks: (() => void)[] = []
const disconnect = vi.fn()

beforeEach(() => {
  h.inGrid.value = true
  h.charts.length = 0
  roCallbacks.length = 0
  disconnect.mockClear()
  vi.stubGlobal(
    'ResizeObserver',
    class {
      constructor(cb: () => void) {
        roCallbacks.push(cb)
      }
      observe() {}
      disconnect = disconnect
    },
  )
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

// The mocked chart converts pixels to [bucket, value] as identity, so tests pass those numbers directly.
const point = (x: number, y: number) => h.zr.mousemove({ offsetX: x, offsetY: y })
const lastOption = (): AnyOpt => h.charts[0].setOption.mock.calls.at(-1)![0]
const base = {
  coverage: {} as never,
  fixture: true,
  generation: 1,
  last_updated: null,
}
const range = { from: '2026-01-01', to: '2026-01-20', tz: 'UTC' }

describe('stableColor', () => {
  it('is deterministic per key; other is grey', () => {
    expect(stableColor('a')).toBe(stableColor('a'))
    expect(stableColor('a')).not.toBe(stableColor('b'))
    expect(stableColor('x', true)).toBe(stableColor('y', true))
  })
})

describe('seriesAtValue', () => {
  const series = [
    { key: 'a', label: 'A', is_other: false, values: [4, 0, 2] },
    { key: 'b', label: 'B', is_other: false, values: [2, 2, 2] },
    { key: 'o', label: 'Other', is_other: true, values: [1, 1, 1] },
  ]
  it('maps a point to its stacked band, interpolating between buckets', () => {
    expect(seriesAtValue(series, 0, 0)).toBe('key:a')
    expect(seriesAtValue(series, 0, 3.9)).toBe('key:a')
    expect(seriesAtValue(series, 0, 4)).toBe('key:b') // bands are half-open [floor, top)
    expect(seriesAtValue(series, 0, 6.5)).toBe('other:o')
    expect(seriesAtValue(series, 0, 7)).toBeNull() // above the stack
    expect(seriesAtValue(series, 1, 0.5)).toBe('key:b') // A is empty in bucket 1
    expect(seriesAtValue(series, 0.5, 1.9)).toBe('key:a') // A is 2 high half way between 4 and 0
    expect(seriesAtValue(series, 0.5, 2.1)).toBe('key:b')
    expect(seriesAtValue(series, 2.4, 1)).toBe('key:a') // clamped to the last bucket
    expect(seriesAtValue(series, 0, -1)).toBeNull()
    expect(seriesAtValue([], 0, 1)).toBeNull()
  })
})

describe('share normalization', () => {
  const series = [
    { key: 'a', label: 'A', is_other: false, values: [6, 0, 0, 1, 0] },
    { key: 'b', label: 'B', is_other: false, values: [2, 3, 0, 0, 0] },
    { key: 'o', label: 'Other', is_other: true, values: [2, 1, 0, 9, 0] },
  ]
  it('each bucket sums to 100; an empty bucket stays all zeros', () => {
    const shares = normalizeShares(series)
    expect(shares.map((v) => v[0])).toEqual([60, 20, 20])
    expect(shares.map((v) => v[2])).toEqual([0, 0, 0])
  })
  it('monotone resample hits the knots, never overshoots or goes negative', () => {
    const out = resampleMonotone([0, 10, 10, 0, 5], 8)
    expect(out).toHaveLength(4 * 8 + 1)
    ;[0, 10, 10, 0, 5].forEach((v, i) => expect(out[i * 8]).toBeCloseTo(v))
    for (const v of out) { expect(v).toBeGreaterThanOrEqual(0); expect(v).toBeLessThanOrEqual(10 + 1e-9) }
    expect(resampleMonotone([3], 8)).toEqual([3])
  })
  it('smoothed stack totals 100 at every sub-step with data, null in empty buckets, never NaN or negative', () => {
    const smooth = smoothShares(series, 5)
    const steps = shareSteps(5)
    expect(smooth[0]).toHaveLength(4 * steps + 1)
    // buckets 0-1 form one run; bucket 2 is empty; bucket 3 is a lone bucket (thin bar); bucket 4 is empty
    for (let i = 0; i < smooth[0].length; i++) {
      const col = smooth.map((v) => v[i])
      if (col.every((v) => v === null)) continue
      let floor = 0
      for (const v of col) {
        expect(v).not.toBeNull()
        expect(Number.isFinite(v as number)).toBe(true)
        expect(v as number).toBeGreaterThanOrEqual(0)
        floor += v as number // boundaries are running sums of non-negatives: areas cannot cross
      }
      expect(floor).toBeCloseTo(100)
    }
    for (const s of smooth) {
      expect(s[2 * steps]).toBeNull() // empty bucket
      expect(s[4 * steps]).toBeNull()
      expect(s[2 * steps + 1]).toBeNull() // nothing ramps toward zero inside the gap
      expect(s[3 * steps]).not.toBeNull()
      expect(s[3 * steps - steps / 2 - 1]).toBeNull() // gap is one bucket wide: data held flat only to its middle
      expect(s[3 * steps - steps / 2]).not.toBeNull() // lone bucket widened to a one-bucket bar
      expect(s[3 * steps + 1]).not.toBeNull()
    }
  })
  it('detects the gap under the pointer and spans empty runs', () => {
    const totals = [3, 0, 0, 2]
    expect(gapBucketAt(totals, 0.4)).toBeNull()
    expect(gapBucketAt(totals, 0.6)).toBe(1)
    expect(gapBucketAt(totals, 1.4)).toBe(1)
    expect(gapBucketAt(totals, 1.6)).toBe(2)
    expect(gapBucketAt(totals, 2.4)).toBe(2)
    expect(gapBucketAt(totals, 2.6)).toBeNull()
    expect(gapBucketAt([3, 1], 0.5)).toBeNull()
    expect(emptyRuns([1, 0, 0, 2, 0])).toEqual([[1, 2], [4, 4]])
    expect(seriesAtValue([{ key: 'a', label: 'A', is_other: false, values: [1, Number.NaN] }], 0.5, 0.2)).toBeNull()
  })
})

describe('EvolutionChart', () => {
  const data = {
    ...base,
    range,
    dimension: 'artists',
    bucket_unit: 'week',
    buckets: [
      { start: '2026-01-05', end: '2026-01-12', partial: false },
      { start: '2026-01-12', end: '2026-01-19', partial: false },
      { start: '2026-01-19', end: '2026-01-26', partial: true },
    ],
    series: [
      { key: 'a', label: 'A', is_other: false, values: [5, 0, 2] },
      { key: 'o', label: 'Other', is_other: true, values: [1, 1, 1] },
    ],
  } as const

  it('100% stacked filled areas with token colors and partial markLine', () => {
    render(<EvolutionChart data={data as never} />)
    const o = lastOption()
    const steps = shareSteps(3)
    expect(o.series[0].data).toHaveLength(2 * steps + 1)
    expect(o.series[0].data[0]).toEqual([0, (5 / 6) * 100])
    expect(o.series[0].data[2 * steps][0]).toBe(2)
    expect(o.yAxis).toMatchObject({ min: 0, max: 100 })
    expect(o.xAxis.axisLabel.formatter(1)).toBe('2026-01-12')
    expect(o.series[0].type).toBe('line')
    for (const s of o.series) {
      expect(s.stack).toBe('total')
      expect(s.areaStyle).toBeTruthy()
      expect(s.smooth).toBe(false) // smoothed in share space instead
      expect(s.showSymbol).toBe(false)
      expect(s.lineStyle.width).toBeLessThanOrEqual(1.5)
    }
    expect(o.color).toEqual([readTheme().series[0], readTheme().other])
    expect(o.series[0].markLine.data).toEqual([{ xAxis: 2 }])
    expect(screen.getByText(/is incomplete/)).toBeTruthy()
    expect(screen.getByRole('img').getAttribute('aria-label')).toMatch(/Evolution of artists/)
  })

  const axisHit = [
    { dataIndex: 0, color: '#111', seriesName: 'other:o' },
    { dataIndex: 0, color: '#222', seriesName: 'key:a' },
  ]
  it('tooltip shows only the hovered area: date, series and value (never all series)', () => {
    render(<EvolutionChart data={data as never} />)
    const o = lastOption()
    expect(o.tooltip.trigger).toBe('axis')
    expect(o.tooltip.formatter(axisHit)).toBe('') // pointer over no area: nothing to show
    point(0, 40)
    const html = o.tooltip.formatter(axisHit)
    expect(html).toContain('2026-01-05 → 2026-01-12')
    expect(html).toContain('>A<')
    expect(html).toContain('<b style="font-variant-numeric:tabular-nums">83.3%</b>')
    expect(html).toContain('5 listens')
    expect(html).not.toContain('Other')
    point(0, 95)
    const other = o.tooltip.formatter(axisHit)
    expect(other).toContain('Other')
    expect(other).not.toContain('>A<')
    point(0, 101) // above the stack
    expect(o.tooltip.formatter(axisHit)).toBe('')
    point(0, 40); h.inGrid.value = false; point(0, 40) // outside the plot
    expect(o.tooltip.formatter(axisHit)).toBe('')
    h.inGrid.value = true; point(0, 40); h.zr.globalout({})
    expect(o.tooltip.formatter(axisHit)).toBe('')
    expect(o.tooltip.backgroundColor).toBe(readTheme().surface)
  })

  it('touch: a tap on an area selects it for the tooltip, and taps open it (triggerOn click)', () => {
    vi.stubGlobal('matchMedia', (query: string) => ({ matches: query === '(pointer: coarse)', media: query, addEventListener() {}, removeEventListener() {} }))
    render(<EvolutionChart data={data as never} />)
    const o = lastOption()
    expect(o.tooltip.triggerOn).toBe('click')
    h.zr.click({ offsetX: 0, offsetY: 40 })
    expect(o.tooltip.formatter(axisHit)).toContain('>A<')
  })

  it('legend is vertical and scrollable beside (wide) or below (narrow) the plot, with room reserved', () => {
    render(<EvolutionChart data={data as never} />)
    const wide = lastOption()
    expect(wide.legend).toMatchObject({ type: 'scroll', orient: 'vertical', right: 8 })
    expect(wide.grid.right).toBeGreaterThanOrEqual(150)
    cleanup(); h.charts.length = 0
    vi.stubGlobal('matchMedia', (query: string) => ({ matches: query === '(max-width: 720px)', media: query, addEventListener() {}, removeEventListener() {} }))
    const many = { ...data, series: Array.from({ length: 12 }, (_, i) => ({ key: `k${i}`, label: `S${i}`, is_other: false, values: [1, 1, 1] })) }
    render(<EvolutionChart data={many as never} />)
    const narrow = lastOption()
    expect(narrow.legend).toMatchObject({ type: 'scroll', orient: 'vertical', left: 'center', bottom: 4 })
    expect(narrow.legend.height).toBeLessThan(12 * 20) // capped: the rest scrolls
    expect(narrow.grid.bottom).toBeGreaterThanOrEqual(narrow.legend.height) // plot never overlaps the legend
  })

  it('empty buckets: shaded gap, null data and a "No data" tooltip', () => {
    const d = { ...data, series: [{ key: 'a', label: 'A', is_other: false, values: [5, 0, 2] }, { key: 'o', label: 'Other', is_other: true, values: [1, 0, 1] }] }
    render(<EvolutionChart data={d as never} />)
    const o = lastOption()
    const steps = shareSteps(3)
    expect(o.series[0].data[steps][1]).toBeNull()
    expect(o.series[0].markArea.data).toEqual([[{ xAxis: 0.5 }, { xAxis: 1.5 }]])
    point(1, 50)
    const html = o.tooltip.formatter([{ dataIndex: steps, seriesName: 'key:a' }])
    expect(html).toContain('2026-01-12 → 2026-01-19')
    expect(html).toContain('No data')
  })

  it('no markArea without partial bucket', () => {
    const d = { ...data, buckets: data.buckets.map((b) => ({ ...b, partial: false })) }
    render(<EvolutionChart data={d as never} />)
    expect(lastOption().series[0].markLine).toBeUndefined()
  })
})

describe('series identity', () => {
  it('evolution names are keys; same-label and Other stay independent', () => {
    const data = {
      ...base,
      range,
      dimension: 'artists',
      bucket_unit: 'day',
      buckets: [{ start: '2026-01-01', end: '2026-01-02', partial: false }],
      series: [
        { key: 'mbid1', label: 'Same', is_other: false, values: [1] },
        { key: 'mbid2', label: 'Same', is_other: false, values: [2] },
        { key: 'other', label: 'Other', is_other: false, values: [3] },
        { key: 'other', label: 'Other', is_other: true, values: [4] },
      ],
    }
    render(<EvolutionChart data={data as never} />)
    const o = lastOption()
    const names = o.series.map((s: AnyOpt) => s.name)
    expect(new Set(names).size).toBe(4)
    expect(o.legend.formatter(names[1])).toBe('Same')
    point(0, 5) // inside the first band (1 of 10 = 10%)
    const html = o.tooltip.formatter([{ dataIndex: 0, marker: '', seriesName: names[0], value: 1 }])
    expect(html).toContain('Same')
    expect(html).toContain('<b style="font-variant-numeric:tabular-nums">10%</b>')
  })

  it('pie data names unique for same-label slices and Other', () => {
    const data = {
      ...base,
      range,
      dimension: 'artists',
      slices: [
        { key: 'a', label: 'Same', listens: 1, share: 0.25, is_other: false },
        { key: 'b', label: 'Same', listens: 1, share: 0.25, is_other: false },
        { key: 'other', label: 'Other', listens: 1, share: 0.25, is_other: false },
        { key: 'other', label: 'Other', listens: 1, share: 0.25, is_other: true },
      ],
    }
    render(<PieChart data={data as never} />)
    const o = lastOption()
    const names = o.series[0].data.map((d: AnyOpt) => d.name)
    expect(new Set(names).size).toBe(4)
    expect(o.legend.formatter(names[0])).toBe('Same')
  })
})

describe('PieChart', () => {
  const data = {
    ...base,
    range,
    dimension: 'genres',
    slices: [
      { key: 'rock', label: 'Rock', listens: 3, share: 0.75, is_other: false },
      { key: 'other', label: 'Other', listens: 1, share: 0.25, is_other: true },
    ],
  }
  it('rounded padded segments, token colors, Other uses --series-other', () => {
    render(<PieChart data={data as never} />)
    const o = lastOption()
    const s = o.series[0]
    expect(s.itemStyle.borderRadius).toBeGreaterThan(0)
    expect(s.padAngle).toBeGreaterThan(0)
    expect(s.label.position).toBe('outside')
    expect(s.labelLine.show).toBe(true)
    expect(s.label.formatter({ name: s.data[0].name, data: { share: 0.75 } })).toBe('Rock 75%') // title + share
    expect(o.legend).toMatchObject({ type: 'scroll', orient: 'vertical' })
    expect(s.emphasis.scale).toBe(true)
    expect(s.emphasis.focus).toBe('self')
    expect(s.data[0].itemStyle.color).toBe(readTheme().series[0])
    expect(s.data[1].itemStyle.color).toBe(readTheme().other)
    expect(screen.getByText('Rock')).toBeTruthy()
  })
  it('labels only the top five named slices (listens desc, key tie-break); Other and the rest stay in legend/tooltip', () => {
    const slices = [
      { key: 'a', label: 'A', listens: 30, share: 0.3, is_other: false },
      { key: 'b', label: 'B', listens: 20, share: 0.2, is_other: false },
      { key: 'c', label: 'C', listens: 10, share: 0.1, is_other: false },
      { key: 'd', label: 'D', listens: 10, share: 0.1, is_other: false },
      { key: 'e', label: 'E', listens: 10, share: 0.1, is_other: false },
      { key: 'f', label: 'F', listens: 10, share: 0.1, is_other: false }, // 6th named: tie lost on key
      { key: 'g', label: 'G', listens: 2, share: 0.02, is_other: false },
      { key: 'other', label: 'Other', listens: 8, share: 0.08, is_other: true }, // large Other: still unlabelled
    ]
    render(<PieChart data={{ ...base, range, dimension: 'artists', slices } as never} />)
    const o = lastOption()
    const s = o.series[0]
    expect(s.data.map((d: AnyOpt) => [d.label.show, d.labelLine.show])).toEqual([
      [true, true], [true, true], [true, true], [true, true], [true, true], [false, false], [false, false], [false, false],
    ]) // prettier-ignore
    expect(s.label.formatter({ name: s.data[0].name, data: { share: 0.3 } })).toBe('A 30%')
    expect(o.legend.formatter(s.data[7].name)).toBe('Other') // unlabelled slices stay in the legend
    const tip = o.tooltip.formatter({ name: s.data[5].name, value: 10, data: s.data[5] })
    expect(tip).toContain('F')
    expect(tip).toContain('10%')
  })
  it('ranks label eligibility by listens/key even if slices arrive unsorted, and fewer than five all get labels', () => {
    const slices = [
      { key: 'z', label: 'Z', listens: 1, share: 0.01, is_other: false },
      { key: 'y', label: 'Y', listens: 5, share: 0.05, is_other: false },
    ]
    expect([...labelledPieIndexes(slices as never)].sort()).toEqual([0, 1])
    const six = Array.from({ length: 6 }, (_, i) => ({ key: `k${5 - i}`, label: 'x', listens: 1, share: 0.01, is_other: false }))
    // equal listens: lowest keys win (k0..k4 = indexes 5..1)
    expect([...labelledPieIndexes(six as never)].sort()).toEqual([1, 2, 3, 4, 5])
  })
  it('pie fills the plot area while keeping leader-label clearance (wide and narrow)', () => {
    const wide = { narrow: false } as never
    const w = pieGeometry(wide, 20, { width: 900, height: 340 })
    expect(w.radius[1]).toBeGreaterThan(68) // larger than the old 40% of half-height
    expect(w.center[0] as number - (w.radius[1] as number)).toBeGreaterThanOrEqual(130) // room for labels on the left
    expect((w.center[0] as number) + (w.radius[1] as number) + 130).toBeLessThanOrEqual(900 - 150 - 24 + 1)
    expect((w.radius[1] as number) + 22).toBeLessThanOrEqual(170)
    const n = pieGeometry({ narrow: true } as never, 20, { width: 360, height: pieNarrowHeight(20) })
    expect(n.radius[1]).toBeGreaterThan(52)
    expect((n.center[0] as number) - (n.radius[1] as number)).toBeGreaterThanOrEqual(92)
    expect((n.center[1] as number) + (n.radius[1] as number)).toBeLessThanOrEqual(232)
    expect(pieGeometry(wide, 3).radius).toEqual(['24%', '40%']) // unmeasured fallback
  })
  it('long titles are clipped in the label (share stays whole) and every slice stays in the legend', () => {
    const slices = [{ key: 'k', label: 'An extremely long artist name indeed', listens: 1, share: 1, is_other: false }]
    render(<PieChart data={{ ...base, range, dimension: 'artists', slices } as never} />)
    const o = lastOption()
    const text = o.series[0].label.formatter({ name: o.series[0].data[0].name, data: { share: 1 } })
    expect(text).toMatch(/^An extremely lo… 100%$/)
    expect(o.legend.formatter(o.series[0].data[0].name)).toBe('An extremely long artist name indeed')
  })
  it('legend scrolls vertically and is height-capped for many slices, wide and narrow', () => {
    const many = Array.from({ length: 100 }, (_, i) => ({ key: `k${i}`, label: `S${i}`, listens: 1, share: 1 / 100, is_other: false }))
    render(<PieChart data={{ ...base, range, dimension: 'artists', slices: many } as never} />)
    const wide = lastOption().legend
    expect(wide).toMatchObject({ type: 'scroll', orient: 'vertical' })
    expect(wide.height).toBeLessThan(30 * 20)
    expect(lastOption().series[0].data.filter((d: AnyOpt) => d.label.show)).toHaveLength(5) // 100 slices, five labels
    expect(pieNarrowHeight(100)).toBeLessThan(pieNarrowHeight(6) + 40) // narrow canvas does not grow per slice past the cap
  })
  it('keeps Other with its exact count, hatched, and explains it in the tooltip', () => {
    render(<PieChart data={data as never} />)
    const o = lastOption()
    const [rock, other] = o.series[0].data
    expect(other.value).toBe(1)
    expect(other.share).toBe(0.25)
    expect(other.itemStyle.decal).toBeTruthy()
    expect(rock.itemStyle.decal).toBeUndefined()
    const tip = (d: AnyOpt) => o.tooltip.formatter({ name: d.name, value: d.value, data: d })
    expect(tip(other)).toContain('All remaining entries combined')
    expect(tip(other)).toContain('25%')
    expect(tip(rock)).not.toContain('remaining')
  })
  it('keeps the chart alternative in the DOM but visually hidden (no visible table or details)', () => {
    const { container } = render(<PieChart data={data as never} />)
    expect(container.querySelector('details')).toBeNull()
    const alt = container.querySelector('figcaption')!
    expect(alt.classList.contains('sr-only')).toBe(true)
    expect(alt.querySelector('table')).toBeTruthy()
    expect(screen.getByRole('img').getAttribute('aria-label')).toContain('Share of genres')
  })
  it('theme is read from CSS tokens at runtime', () => {
    document.documentElement.style.setProperty('--series-1', '#123456')
    document.documentElement.style.setProperty('--accent', '#abcdef')
    try {
      expect(readTheme().series[0]).toBe('#123456')
      expect(readTheme().accent).toBe('#abcdef')
      render(<PieChart data={data as never} />)
      expect(lastOption().series[0].data[0].itemStyle.color).toBe('#123456')
    } finally {
      document.documentElement.style.removeProperty('--series-1')
      document.documentElement.style.removeProperty('--accent')
    }
  })
})

describe('tooltip escaping', () => {
  const evil = '<img src=x onerror=alert(1)>"&\''
  it('escapes pie, evolution, and map labels', () => {
    expect(esc(evil)).not.toMatch(/[<>"']/)
    render(
      <PieChart
        data={{ ...base, range, dimension: 'artists', slices: [{ key: 'k', label: evil, listens: 2, share: 1, is_other: false }] } as never}
      />,
    )
    const pie = lastOption()
    const name = pie.series[0].data[0].name
    const html = pie.tooltip.formatter({ name, value: 2, color: '#fff', data: { share: 1 } })
    expect(html).not.toContain('<img')
    expect(html).toContain('&#60;img')
    cleanup()
    h.charts.length = 0
    render(
      <EvolutionChart
        data={{
          ...base,
          range,
          dimension: 'artists',
          bucket_unit: 'day',
          buckets: [{ start: '2026-01-01', end: '2026-01-02', partial: false }],
          series: [{ key: 'k', label: evil, is_other: false, values: [3] }],
        } as never}
      />,
    )
    const evo = lastOption()
    point(0, 50)
    const html2 = evo.tooltip.formatter([{ dataIndex: 0, color: 'red"><b>', seriesName: evo.series[0].name }])
    expect(html2).not.toContain('<img')
    expect(html2).not.toContain('"><b>')
    expect(html2).toContain('&#60;img')
  })
})

describe('theme helpers', () => {
  it('parses and mixes hex, rgb and hsl colors', () => {
    expect(parseColor('#fff')).toEqual([255, 255, 255, 1])
    expect(parseColor('rgb(142 229 189 / 14%)')).toEqual([142, 229, 189, 0.14])
    expect(parseColor('hsl(0 100% 50%)')!.slice(0, 3).map(Math.round)).toEqual([255, 0, 0])
    expect(mixColors('#000000', '#ffffff', 0.5)).toBe('rgb(128 128 128)')
    expect(mixColors('nonsense', '#ffffff', 0.2)).toBe('nonsense')
  })
  it('falls back when tokens are missing', () => {
    const t = readTheme()
    expect(t.accent).toBeTruthy()
    expect(t.series).toHaveLength(10)
    expect(seriesColor(t, 10)).toBe(t.series[0])
  })
})

describe('rolling heatmap grid', () => {
  it('maps a 365-day window to weeks-as-columns, Monday first', () => {
    // 2026-11-22 (Sunday) back 364 days -> 2025-11-23 (Sunday)
    const g = buildRollingGrid([{ day: '2026-11-16', listens: 6 }], '2025-11-23', '2026-11-22')
    expect(g.points).toHaveLength(365)
    expect(g.points[0]).toEqual([0, 6, 0, '2025-11-23']) // Sunday in row 6 of the first column
    expect(g.points[1]).toEqual([1, 0, 0, '2025-11-24']) // Monday starts column 1
    expect(g.points.at(-1)).toEqual([g.cols - 1, 6, 0, '2026-11-22'])
    expect(g.cols).toBe(53)
    expect(g.points.find((p) => p[3] === '2026-11-16')).toEqual([52, 0, 6, '2026-11-16'])
    expect(g.points.every((p) => p[1] === (new Date(`${p[3]}T00:00:00Z`).getUTCDay() + 6) % 7)).toBe(true)
  })
  it('handles 366-day (leap) windows', () => {
    const g = buildRollingGrid([], '2023-12-31', '2024-12-30') // Sunday start, contains 2024-02-29
    expect(g.points).toHaveLength(366)
    expect(g.points.some((p) => p[3] === '2024-02-29')).toBe(true)
    expect(g.cols).toBe(54)
  })
  it('single-day range works', () => {
    const g = buildRollingGrid([{ day: '2026-11-22', listens: 2 }], '2026-11-22', '2026-11-22')
    expect(g.points).toEqual([[0, 6, 2, '2026-11-22']])
    expect(g.cols).toBe(1)
    expect(g.monthLabels).toEqual(['Nov'])
  })
  it('month labels: on the column holding the 1st, no crowding of the first column', () => {
    const g = buildRollingGrid([], '2026-01-14', '2026-03-05')
    expect(g.monthLabels[0]).toBe('')
    expect(g.monthLabels.filter(Boolean)).toEqual(['Feb', 'Mar'])
  })
  it('uses civil dates exactly across the Apia skipped day', () => {
    const apia = buildRollingGrid([{ day: '2011-12-30', listens: 9 }], '2011-12-29', '2011-12-31')
    expect(apia.points.map((p) => p[3])).toEqual(['2011-12-29', '2011-12-30', '2011-12-31'])
    expect(apia.points[1][2]).toBe(9)
  })
})

describe('HeatmapChart', () => {
  const data = {
    ...base,
    range: { from: '2025-11-23', to: '2026-11-22', tz: 'UTC' },
    week_starts_on: 'monday',
    cells: [
      { day: '2026-02-02', listens: 7 },
      { day: '2026-02-03', listens: 1 },
    ],
  } as const

  it('renders rounded map-ramp cells, empty color for zero days, no picker inside the chart', () => {
    render(<HeatmapChart data={data as never} />)
    const t = readTheme()
    const o = lastOption()
    expect(o.calendar).toBeUndefined()
    expect(o.visualMap).toMatchObject({ show: false }) // required by ECharts for heatmap series; inert (cell colors come from itemStyle)
    expect(o.yAxis.inverse).toBe(true)
    expect(o.series[0].itemStyle.borderRadius).toBeGreaterThan(0)
    const pts = o.series[0].data as { value: [number, number, number, string]; itemStyle: { color: string } }[]
    expect(pts).toHaveLength(365)
    const day = (iso: string) => pts.find((p) => p.value[3] === iso)!
    expect(day('2026-02-02').value[1]).toBe(0) // Monday
    expect(day('2026-02-02').itemStyle.color).toBe(mixColors(t.accent, MAP_PEAK_COLOR, 1)) // peak day: same lime as the map's top countries
    expect(day('2026-02-03').itemStyle.color).not.toBe(t.surface2)
    expect(day('2026-03-01').itemStyle.color).toBe(t.surface2)
    expect(screen.queryByRole('combobox')).toBeNull()
    expect(screen.queryByRole('button')).toBeNull() // the period picker lives outside the chart
    expect(o.yAxis.data).toEqual(['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'])
    const label = o.yAxis.axisLabel.formatter as (v: string) => string
    expect(['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'].map(label)).toEqual(['Mon', '', 'Wed', '', 'Fri', '', 'Sun'])
    expect(screen.getByText('2026-02-02')).toBeTruthy()
    const tip = o.tooltip.formatter({ value: day('2026-02-02').value }) as string
    expect(tip).toContain('Mon 2026-02-02')
    expect(tip).toContain('>7<')
  })
})

describe('CountryChart', () => {
  it('registers ISO-keyed map and passes codes', () => {
    const data = {
      ...base,
      range,
      partial_credit_note: 'note',
      countries: [{ code: 'FR', listens: 5, share: 1 }],
    }
    render(<CountryChart data={data as never} />)
    expect(h.registerMap).toHaveBeenCalled()
    const geo = h.registerMap.mock.calls[0][1]
    expect(geo.features.some((f: AnyOpt) => f.properties.code === 'FR')).toBe(true)
    const s = lastOption().series[0]
    expect(lastOption().geo.nameProperty).toBe('code')
    expect(lastOption().geo.map).toBeTruthy()
    expect(s.data[0]).toMatchObject({ name: 'FR', value: 5 })
    expect(screen.getByRole("rowheader", { name: /France/ })).toBeTruthy()
  })
})

describe('CountryChart colors and selection', () => {
  const data = {
    ...base,
    range,
    partial_credit_note: 'note',
    countries: [
      { code: 'FR', listens: 9, share: 0.9 },
      { code: 'DE', listens: 1, share: 0.1 },
    ],
  }
  it('no-data is muted, data ramps to accent, and the top country uses the lime peak color', () => {
    render(<CountryChart data={data as never} />)
    const t = readTheme()
    const o = lastOption()
    expect(o.geo.itemStyle.areaColor).toBe(t.surface2)
    expect(o.visualMap).toBeUndefined()
    const [fr, de] = o.series[0].data
    expect(fr.itemStyle.areaColor).toBe(mixColors(t.accent, MAP_PEAK_COLOR, 1))
    expect(MAP_PEAK_COLOR).not.toBe(t.accent)
    expect(de.itemStyle.areaColor).not.toBe(t.surface2)
    expect(de.itemStyle.areaColor).not.toBe(fr.itemStyle.areaColor)
  })
  it('paints fills on the shared geo regions (the map series alone never paints them)', () => {
    render(<CountryChart data={data as never} selectedCountry="DE" />)
    const t = readTheme()
    const regions = lastOption().geo.regions as { name: string; itemStyle: { areaColor: string; borderColor: string } }[]
    expect(regions.map(r => r.name)).toEqual(['FR', 'DE'])
    for (const r of regions) expect(r.itemStyle.areaColor).not.toBe(t.surface2)
    expect(regions[0].itemStyle.areaColor).toBe(mixColors(t.accent, MAP_PEAK_COLOR, 1))
    expect(regions[1].itemStyle.borderColor).toBe(t.accent)
  })
  it('fits the world to the canvas: width-limited on phones, height-limited on wide cards, never over 97% of width', () => {
    expect(worldWidth()).toBe('100%')
    expect(worldWidth({ width: 270, height: 280 })).toBe(261)
    expect(worldWidth({ width: 1146, height: 380 })).toBe(Math.floor(368 * 1.56))
    for (const [w, h] of [[270, 280], [325, 280], [800, 380], [1378, 380]]) {
      const width = worldWidth({ width: w, height: h }) as number
      expect(width).toBeLessThanOrEqual(w * 0.97)
      expect(width / 1.56).toBeLessThanOrEqual(h - 12)
    }
    render(<CountryChart data={data as never} />)
    expect(lastOption().geo.layoutSize).toBe(worldWidth({ width: 600, height: 380 }))
  })
  it('does not restyle regions without listens on hover; listened regions keep their emphasis', () => {
    render(<CountryChart data={data as never} />)
    const o = lastOption()
    expect(o.geo.emphasis.itemStyle.areaColor).toBe(o.geo.itemStyle.areaColor)
    expect(o.series[0].data[0].emphasis.itemStyle.areaColor).not.toBe(o.series[0].data[0].itemStyle.areaColor)
  })
  it('highlights selected country with accent outline; null clears', () => {
    const { rerender } = render(<CountryChart data={data as never} selectedCountry="de" />)
    const t = readTheme()
    const [fr, de] = lastOption().series[0].data
    expect(de.itemStyle.borderColor).toBe(t.accent)
    expect(fr.itemStyle.borderColor).toBe(t.border)
    rerender(<CountryChart data={data as never} selectedCountry={null} />)
    expect(lastOption().series[0].data[1].itemStyle.borderColor).toBe(t.border)
  })
  it('click selects countries with listens only; clicking selected clears', () => {
    const onSel = vi.fn()
    const { rerender } = render(<CountryChart data={data as never} onCountrySelect={onSel} />)
    h.handlers.click({ name: 'FR', data: { code: 'FR' } })
    h.handlers.click({ name: 'US' })
    expect(onSel).toHaveBeenCalledTimes(1)
    expect(onSel).toHaveBeenCalledWith('FR')
    rerender(<CountryChart data={data as never} selectedCountry="FR" onCountrySelect={onSel} />)
    h.handlers.click({ name: 'FR', data: { code: 'FR' } })
    expect(onSel).toHaveBeenLastCalledWith(null)
  })
  it('keyboard list toggles selection with aria-pressed', () => {
    const onSel = vi.fn()
    render(<CountryChart data={data as never} selectedCountry="DE" onCountrySelect={onSel} />)
    expect(screen.getByRole('button', { name: 'Germany' }).getAttribute('aria-pressed')).toBe('true')
    fireEvent.click(screen.getByRole('button', { name: 'France' }))
    expect(onSel).toHaveBeenCalledWith('FR')
    fireEvent.click(screen.getByRole('button', { name: 'Germany' }))
    expect(onSel).toHaveBeenLastCalledWith(null)
  })
  it('map tooltip escapes and marks no-data regions', () => {
    render(<CountryChart data={data as never} />)
    const f = lastOption().tooltip.formatter
    expect(f({ name: 'ZZ' })).toContain('no listens')
    expect(f({ name: 'FR', data: { code: 'FR', value: 9, share: 0.9 } })).toContain('France')
  })
})

describe('CountryChart markers', () => {
  it('SG without polygon becomes a marker point, polygon countries do not', () => {
    const data = {
      ...base,
      range,
      partial_credit_note: 'note',
      countries: [
        { code: 'FR', listens: 5, share: 0.5 },
        { code: 'SG', listens: 5, share: 0.5 },
      ],
    }
    render(<CountryChart data={data as never} />)
    const sc = lastOption().series[1]
    expect(sc.type).toBe('scatter')
    expect(sc.coordinateSystem).toBe('geo')
    expect(sc.data).toHaveLength(1)
    expect(sc.data[0].name).toMatch(/Singapore/)
    expect(sc.data[0].value[0]).toBeCloseTo(103.85, 0)
    expect(sc.data[0].value[1]).toBeCloseTo(1.29, 0)
    expect(sc.data[0].value[2]).toBe(5)
    expect(screen.getByText(/shown as marker on map/)).toBeTruthy()
  })
})

describe('CountryChart territory markers', () => {
  it('RE and GF (map-unit supplement) become markers', () => {
    const data = {
      ...base,
      range,
      partial_credit_note: 'note',
      countries: [
        { code: 'RE', listens: 2, share: 0.5 },
        { code: 'GF', listens: 2, share: 0.5 },
      ],
    }
    render(<CountryChart data={data as never} />)
    const sc = lastOption().series[1]
    expect(sc.data).toHaveLength(2)
    expect(sc.data[0].value[0]).toBeCloseTo(55.54, 1)
    expect(sc.data[0].value[1]).toBeCloseTo(-21.11, 1)
  })

  it('HK (admin-0 label point supplement) becomes a marker', () => {
    const data = {
      ...base,
      range,
      partial_credit_note: 'note',
      countries: [{ code: 'HK', listens: 2, share: 1 }],
    }
    render(<CountryChart data={data as never} />)
    const sc = lastOption().series[1]
    expect(sc.data).toHaveLength(1)
    expect(sc.data[0].value[0]).toBeCloseTo(114.2, 0)
    expect(sc.data[0].value[1]).toBeCloseTo(22.4, 0)
    expect(screen.getByText(/shown as marker on map/)).toBeTruthy()
  })
})

describe('lifecycle', () => {
  it('resizes on observer and disposes on unmount', () => {
    const { unmount } = render(
      <PieChart data={{ ...base, range, dimension: 'artists', slices: [] } as never} />,
    )
    roCallbacks[0]()
    expect(h.charts[0].resize).toHaveBeenCalled()
    unmount()
    expect(disconnect).toHaveBeenCalled()
    expect(h.charts[0].dispose).toHaveBeenCalled()
  })
})

describe('genre links in charts', () => {
  const G1 = '11111111-2222-4333-8444-555555555555'
  const G2 = '99999999-2222-4333-8444-555555555555'
  const slices = [
    { key: G1, label: 'Rock', listens: 3, share: 0.4, is_other: false },
    { key: G2, label: 'Rock', listens: 2, share: 0.3, is_other: false }, // duplicate label, different genre
    { key: 'other', label: 'Other', listens: 1, share: 0.1, is_other: true },
    { key: 'name:custom', label: 'Custom', listens: 1, share: 0.1, is_other: false }, // not an MBID: never linked
    { key: 'other', label: 'Other', listens: 1, share: 0.1, is_other: false }, // real genre sharing the synthetic key/label
  ]
  const pie = (dimension: string) => ({ ...base, range, dimension, slices })
  // Real ECharts events: pie items carry the slice id in `name` and an auto `seriesName`; line areas carry the id in `seriesName`.
  const clicked = (p: AnyOpt) => { window.history.replaceState(null, '', '/'); h.handlers.click({ seriesName: 'series\u00000', ...p }); return window.location.pathname }
  const names = () => lastOption().series[0].data.map((d: AnyOpt) => d.name as string)

  it('pie: clicking a slice navigates by key; synthetic Other and non-MBID never navigate', () => {
    render(<PieChart data={pie('genres') as never} />)
    const [first, second, synthetic, custom] = names()
    expect(clicked({ name: first })).toBe(`/genres/${G1}`)
    expect(clicked({ name: second })).toBe(`/genres/${G2}`)
    expect(clicked({ name: synthetic })).toBe('/')
    expect(clicked({ name: custom })).toBe('/')
    expect(clicked({ name: 'Other' })).toBe('/') // label alone never matches
  })

  it('pie: artists dimension has no navigation', () => {
    render(<PieChart data={pie('artists') as never} />)
    expect(screen.queryAllByRole('link')).toHaveLength(0)
    expect(h.handlers.click === undefined || clicked({ name: names()[0] }) === '/').toBe(true)
  })

  it('pie: a real genre named Other (MBID key) navigates while the synthetic slice does not', () => {
    const data = { ...base, range, dimension: 'genres', slices: [
      { key: G1, label: 'Other', listens: 3, share: 0.6, is_other: false },
      { key: G1, label: 'Other', listens: 2, share: 0.4, is_other: true },
    ] }
    render(<PieChart data={data as never} />)
    expect(screen.queryAllByRole('link')).toHaveLength(0) // no chip row: chart clicks only
    const [real, synthetic] = names()
    expect(clicked({ name: real })).toBe(`/genres/${G1}`)
    expect(clicked({ name: synthetic })).toBe('/')
  })

  it('evolution: series click navigates by series name; Other never; no link chips', () => {
    const data = {
      ...base, range, dimension: 'genres', bucket_unit: 'week',
      buckets: [{ start: '2026-01-05', end: '2026-01-12', partial: false }, { start: '2026-01-12', end: '2026-01-19', partial: false }],
      series: [
        { key: G1, label: 'Rock', is_other: false, values: [1, 2] },
        { key: G2, label: 'Rock', is_other: false, values: [1, 1] },
        { key: 'other', label: 'Other', is_other: true, values: [1, 1] },
      ],
    }
    render(<EvolutionChart data={data as never} />)
    const [a, b, o] = lastOption().series.map((s: AnyOpt) => s.name as string)
    expect(clicked({ seriesName: a, name: '1' })).toBe(`/genres/${G1}`)
    expect(clicked({ seriesName: b })).toBe(`/genres/${G2}`)
    expect(clicked({ seriesName: o })).toBe('/')
    expect(screen.queryAllByRole('link')).toHaveLength(0)
  })

  it('evolution: artists dimension has no links', () => {
    const data = { ...base, range, dimension: 'artists', bucket_unit: 'week', buckets: [{ start: '2026-01-05', end: '2026-01-12', partial: false }], series: [{ key: G1, label: 'A', is_other: false, values: [1] }] }
    render(<EvolutionChart data={data as never} />)
    expect(screen.queryAllByRole('link')).toHaveLength(0)
  })
})

describe('HeatmapChart empty results', () => {
  const neutral = (range: { from: string; to: string }, days: number) => {
    render(<HeatmapChart data={{ ...base, range: { ...range, tz: 'UTC' }, week_starts_on: 'monday', cells: [] } as never} />)
    const t = readTheme()
    const pts = lastOption().series[0].data as { value: [number, number, number, string]; itemStyle: { color: string } }[]
    expect(pts).toHaveLength(days)
    expect(pts.every((p) => p.value[2] === 0 && p.itemStyle.color === t.surface2)).toBe(true)
    expect(pts[0].value[3]).toBe(range.from)
    expect(pts.at(-1)!.value[3]).toBe(range.to)
    expect(lastOption().yAxis.data).toHaveLength(7)
  }
  it('draws an all-neutral 365-day rolling grid', () => neutral({ from: '2025-11-23', to: '2026-11-22' }, 365))
  it('draws an all-neutral 366-day leap-year grid, Jan 1 to Dec 31', () => neutral({ from: '2024-01-01', to: '2024-12-31' }, 366))
})

