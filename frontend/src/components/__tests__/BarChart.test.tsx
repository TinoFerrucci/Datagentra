import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it, vi } from 'vitest'
import { BarChartComponent } from '@/components/charts/BarChartComponent'

const { screen, drawn } = vi.hoisted(() => ({
  screen: { width: 1280 },
  drawn: [] as {
    yAxis: { width: number; valueFormatter: (v: string, context: { location: string }) => string }[]
    margin: { right: number }
  }[],
}))

vi.mock('@mui/material/useMediaQuery', () => ({
  default: (query: string) => {
    const [, not, limit] = /^(not all and )?\(min-width: (\d+)px\)$/.exec(query)!
    return (screen.width >= Number(limit)) !== Boolean(not)
  },
}))
vi.mock('@mui/x-charts/BarChart', () => ({
  BarChart: (props: (typeof drawn)[number]) => {
    drawn.push(props)
    return null
  },
}))

function draw(width: number, names: string[]) {
  screen.width = width
  drawn.length = 0
  renderToStaticMarkup(
    <BarChartComponent
      columns={['product', 'revenue']}
      rows={names.map((name) => [name, 100])}
      chartConfig={{ x_key: 'product', y_keys: ['revenue'] }}
    />,
  )
  return drawn[0]
}

// The label column and the empty right margin must leave room for the bars in a 360 px window.
it.each([
  [360, 100, 16],
  [639, 100, 16],
  [640, 200, 80],
  [1280, 200, 80],
])('sizes a horizontal chart with long names at %i px', (at, width, right) => {
  const chart = draw(at, ['Wireless Noise Cancelling Headphones'])
  expect(chart.yAxis[0].width).toBe(width)
  expect(chart.margin.right).toBe(right)
})

const PRODUCTS = ['TechVision Apex 15 Pro', 'TechVision Apex 15', 'TechVision Apex 14 SE']

it('tells apart on a phone axis the names that start alike', () => {
  const format = draw(360, PRODUCTS).yAxis[0].valueFormatter
  expect(PRODUCTS.map((name) => format(name, { location: 'tick' })))
    .toEqual(['TechV…15 Pro', 'TechV…Apex 15', 'TechV…x 14 SE'])
  expect(format('NovaMobile', { location: 'tick' })).toBe('NovaMobile')
})

it.each([360, 1280])('shows the whole name in the tooltip at %i px', (at) => {
  const name = 'TechVision Apex 15 Pro with a very long name'
  const format = draw(at, [name]).yAxis[0].valueFormatter
  expect(format(name, { location: 'tooltip' })).toBe(name)
})
