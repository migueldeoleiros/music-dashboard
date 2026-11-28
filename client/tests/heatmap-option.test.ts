import * as echarts from 'echarts/core'
import { HeatmapChart } from 'echarts/charts'
import { GridComponent, TooltipComponent, VisualMapComponent } from 'echarts/components'
import { SVGRenderer } from 'echarts/renderers'
import { expect, it } from 'vitest'
import { buildHeatmapOption, heatColor } from '../src/components/charts/builders'
import { readTheme } from '../src/components/charts/theme'

echarts.use([SVGRenderer, HeatmapChart, GridComponent, TooltipComponent, VisualMapComponent])

const data = {
  cells: [{ day: '2026-01-02', listens: 4 }, { day: '2026-01-03', listens: 1 }],
  range: { from: '2026-01-01', to: '2026-01-07' },
} as unknown as Parameters<typeof buildHeatmapOption>[0]

it('declares the visualMap ECharts requires for heatmap series, keeping per-cell colors', () => {
  const t = readTheme()
  const o = buildHeatmapOption(data, t) as unknown as { visualMap: { show: boolean }; series: { data: { value: number[]; itemStyle: { color: string } }[] }[] }
  expect(o.visualMap.show).toBe(false)
  const cell = o.series[0].data.find(point => point.value[2] === 4)!
  expect(cell.itemStyle.color).toBe(heatColor(t, 4, 4))
})

it('renders with real ECharts without throwing and paints the cell colors', () => {
  const t = readTheme()
  const chart = echarts.init(null, null, { renderer: 'svg', ssr: true, width: 400, height: 140 })
  chart.setOption(buildHeatmapOption(data, t) as never)
  const svg = chart.renderToSVGString()
  chart.dispose()
  expect(svg).toContain('<svg')
  const fills = [...svg.matchAll(/fill="([^"]+)"/g)].map(m => m[1])
  expect(fills).toContain(heatColor(t, 4, 4))
  expect(fills).toContain(heatColor(t, 1, 4))
})
