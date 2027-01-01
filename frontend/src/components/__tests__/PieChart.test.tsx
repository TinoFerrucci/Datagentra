import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it, vi } from 'vitest'
import { PieChartComponent } from '@/components/charts/PieChartComponent'

const { drawn } = vi.hoisted(() => ({ drawn: [] as { width?: number }[] }))

vi.mock('@mui/x-charts/PieChart', () => ({
  PieChart: (props: (typeof drawn)[number]) => {
    drawn.push(props)
    return <canvas />
  },
}))

// A fixed width would overflow a narrow chat, and without a cap the pie would stretch in a wide one.
it('takes the width of its box, up to a limit', () => {
  const html = renderToStaticMarkup(
    <PieChartComponent
      columns={['product', 'revenue']}
      rows={[['Apex', 100]]}
      chartConfig={{ x_key: 'product', y_keys: ['revenue'] }}
    />,
  )
  expect(drawn[0].width).toBeUndefined()
  expect(html).toContain('<div class="w-full max-w-[320px]"><canvas>')
})
