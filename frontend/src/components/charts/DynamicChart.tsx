import type { AgentResponse } from '@/hooks/useDatagentra'
import { BarChartComponent } from './BarChartComponent'
import { LineChartComponent } from './LineChartComponent'
import { PieChartComponent } from './PieChartComponent'
import { KPICard } from './KPICard'
import { TableComponent } from './TableComponent'
import { ScatterChartComponent } from './ScatterChartComponent'

type ChartInput = Pick<AgentResponse, 'columns' | 'rows'> & {
  chart_type: AgentResponse['chart_type'] | null
  chart_config: AgentResponse['chart_config'] | null
  chart_title: string | null
}

interface DynamicChartProps {
  response: ChartInput
}

export function DynamicChart({ response }: DynamicChartProps) {
  const { chart_type, chart_config, chart_title, columns, rows } = response

  if (!rows.length || !columns.length || !chart_type) {
    return <p className="text-muted-foreground text-sm italic">No data to visualize.</p>
  }

  if (chart_type === 'metric') {
    return <KPICard label={chart_title || columns[0]} value={rows[0]?.[0] ?? null} />
  }

  if (!chart_config) {
    return <p className="text-muted-foreground text-sm italic">No data to visualize.</p>
  }

  return (
    <div className="space-y-3">
      {chart_title && (
        <p className="text-sm font-semibold text-foreground/80 tracking-tight">{chart_title}</p>
      )}

      {chart_type === 'pie' && (
        <PieChartComponent columns={columns} rows={rows} chartConfig={chart_config} />
      )}

      {(chart_type === 'line' || chart_type === 'area') && (
        <LineChartComponent
          columns={columns}
          rows={rows}
          chartConfig={chart_config}
          variant={chart_type}
        />
      )}

      {chart_type === 'scatter' && (
        <ScatterChartComponent columns={columns} rows={rows} chartConfig={chart_config} />
      )}

      {chart_type === 'table' && (
        <TableComponent columns={columns} rows={rows} />
      )}

      {(chart_type === 'bar' || !['pie', 'line', 'area', 'metric', 'scatter', 'table'].includes(chart_type)) && (
        <BarChartComponent columns={columns} rows={rows} chartConfig={chart_config} />
      )}
    </div>
  )
}
