import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it, vi } from 'vitest'
import { BarChartComponent } from '@/components/charts/BarChartComponent'

const { screen, drawn } = vi.hoisted(() => ({
  screen: { phone: false },
  drawn: [] as { yAxis: { width: number }[]; margin: { right: number } }[],
}))

vi.mock('@mui/material/useMediaQuery', () => ({ default: () => screen.phone }))
vi.mock('@mui/x-charts/BarChart', () => ({
  BarChart: (props: (typeof drawn)[number]) => {
    drawn.push(props)
    return null
  },
}))

// The label column and the empty right margin must leave room for the bars in a 360 px window.
it.each([
  [true, 100, 16],
  [false, 200, 80],
])('sizes a horizontal chart with long names (phone: %s)', (phone, width, right) => {
  screen.phone = phone
  drawn.length = 0
  renderToStaticMarkup(
    <BarChartComponent
      columns={['product', 'revenue']}
      rows={[['Wireless Noise Cancelling Headphones', 100]]}
      chartConfig={{ x_key: 'product', y_keys: ['revenue'] }}
    />,
  )
  expect(drawn[0].yAxis[0].width).toBe(width)
  expect(drawn[0].margin.right).toBe(right)
})
