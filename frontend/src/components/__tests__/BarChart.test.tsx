import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it, vi } from 'vitest'
import { BarChartComponent } from '@/components/charts/BarChartComponent'

const { screen, drawn } = vi.hoisted(() => ({
  screen: { width: 1280 },
  drawn: [] as {
    yAxis: { width: number; valueFormatter: (v: string, context: { location: string }) => string }[]
    margin: { right: number }
    xAxis: { valueFormatter: (v: string, context: { location: string }) => string }[]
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

it.each([
  ['dates', ['2022-11-25 00:00:00', '2022-06-01 00:00:00', '2022-06-15 00:00:00']],
  ['emails', ['amanda.adams@example.com', 'amanda.clark@example.com']],
])('tells apart on a phone axis the %s that share both ends', (_, names) => {
  const format = draw(360, names).yAxis[0].valueFormatter
  const labels = names.map((name) => format(name, { location: 'tick' }))
  expect(new Set(labels).size).toBe(names.length)
  labels.forEach((label) => expect(label.length).toBeLessThanOrEqual(13))
})

it('keeps the usual cut of the names that it already tells apart', () => {
  const years = ['2022-12-30 03:05:00', '2023-11-30 03:05:00']
  const dates = ['2022-11-25 00:00:00', '2022-06-01 00:00:00']
  const format = draw(360, [...dates, ...years]).yAxis[0].valueFormatter
  expect(years.map((name) => format(name, { location: 'tick' })))
    .toEqual(['2022-…3:05:00', '2023-…3:05:00'])
  expect(new Set(dates.map((name) => format(name, { location: 'tick' }))).size).toBe(2)
})

it('does not move a cut onto the label of another name', () => {
  // The first move that would tell the dates apart gives the label that the last name already has.
  const names = ['2022-11-25 00:00:00', '2022-06-01 00:00:00', '2022-1…:00:00']
  const format = draw(360, names).yAxis[0].valueFormatter
  expect(new Set(names.map((name) => format(name, { location: 'tick' }))).size).toBe(3)
})

it('keeps the usual cut, and the whole name in the tooltip, when no cut tells two names apart', () => {
  // They differ only in the middle, too far from both ends for a label of 13 letters.
  const names = ['Annual report for region North, final version', 'Annual report for region South, final version']
  const format = draw(360, names).yAxis[0].valueFormatter
  expect(names.map((name) => format(name, { location: 'tick' })))
    .toEqual(['Annua…version', 'Annua…version'])
  expect(names.map((name) => format(name, { location: 'tooltip' }))).toEqual(names)
})

it('cuts only the end of a long name on a desktop axis', () => {
  const name = 'TechVision Apex 15 Pro with a very long name'
  const format = draw(1280, [name]).yAxis[0].valueFormatter
  expect(format(name, { location: 'tick' })).toBe('TechVision Apex 15 Pro with…')
})

it('shortens a long name on a vertical axis, but not in its tooltip', () => {
  const name = 'Noise Cancelling Pro'
  const format = draw(1280, ['A', 'B', name]).xAxis[0].valueFormatter
  expect(format(name, { location: 'tick' })).toBe('Noise Cancellin…')
  expect(format(name, { location: 'tooltip' })).toBe(name)
})
