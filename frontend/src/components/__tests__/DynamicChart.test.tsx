import { renderToStaticMarkup } from 'react-dom/server'
import { beforeEach, expect, it, vi } from 'vitest'
import { DynamicChart } from '@/components/charts/DynamicChart'

const { datasets } = vi.hoisted(() => ({ datasets: [] as Record<string, unknown>[][] }))

// MUI X only draws numbers and nulls in bar and line series, so what it receives is what matters.
const { chart } = vi.hoisted(() => ({
  chart: ({ dataset }: { dataset: Record<string, unknown>[] }) => {
    datasets.push(dataset)
    return null
  },
}))
vi.mock('@mui/x-charts/BarChart', () => ({ BarChart: chart }))
vi.mock('@mui/x-charts/LineChart', () => ({ LineChart: chart }))

beforeEach(() => { datasets.length = 0 })

function draw(
  chart_type: 'bar' | 'line' | 'area',
  columns: string[],
  rows: (string | number | null)[][],
  chart_config = { x_key: columns[0], y_keys: columns.slice(1) },
) {
  renderToStaticMarkup(
    <DynamicChart response={{ chart_type, chart_config, chart_title: null, columns, rows }} />
  )
  return datasets[0]
}

it.each(['bar', 'line', 'area'] as const)('draws decimal amounts received as text in a %s chart', (type) => {
  const rows = [['007', '1234.50'], ['008', 500], ['009', null], ['010', ''], ['011', 'n/a'], ['012', '0.00']]

  expect(draw(type, ['categoria', 'total'], rows)).toEqual([
    { categoria: '007', total: 1234.5 },
    { categoria: '008', total: 500 },
    { categoria: '009', total: null },
    { categoria: '010', total: null },
    { categoria: '011', total: null },
    { categoria: '012', total: 0 },
  ])
  expect(rows[0]).toEqual(['007', '1234.50'])
})

it.each(['bar', 'line'] as const)('keeps the labels of a %s chart as text when no value columns are named', (type) => {
  const dataset = draw(type, ['total', 'codigo'], [['10.50', '007']], { x_key: 'codigo', y_keys: [] })

  // Without y_keys every column after the first is a series, the label column included.
  expect(dataset[0].codigo).toBe('007')
})

it('leaves text columns that are not plotted as they are', () => {
  const dataset = draw('bar', ['categoria', 'total', 'codigo'], [['A', '10.50', '007']], {
    x_key: 'categoria',
    y_keys: ['total'],
  })

  expect(dataset).toEqual([{ categoria: 'A', total: 10.5, codigo: '007' }])
})
