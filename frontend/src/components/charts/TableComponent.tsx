import { useEffect, useMemo, useState } from 'react'
import { ArrowDown, ArrowUp, ArrowUpDown, ChevronLeft, ChevronRight } from 'lucide-react'
import { cn, formatNumber, isNumeric } from '@/lib/utils'
import { sortRows, type CellValue, type SortDirection } from '@/lib/tableSort'

interface TableComponentProps {
  columns: string[]
  rows: (string | number | null)[][]
  /** Show each value exactly as received, in the compact style of the raw data panel. */
  raw?: boolean
}

const PAGE_SIZE = 25

interface SortState {
  column: number
  direction: SortDirection
}

function fmtCell(v: CellValue): string {
  if (v === null || v === undefined || v === '') return '—'
  if (isNumeric(v) && v !== '') return formatNumber(v)
  return String(v)
}

export function TableComponent({ columns, rows, raw }: TableComponentProps) {
  const [page, setPage] = useState(0)
  const [sort, setSort] = useState<SortState | null>(null)

  const sortedRows = useMemo(
    () => (sort ? sortRows(rows, sort.column, sort.direction) : rows),
    [rows, sort]
  )

  const pageCount = Math.max(1, Math.ceil(sortedRows.length / PAGE_SIZE))
  const currentPage = Math.min(page, pageCount - 1)
  const start = currentPage * PAGE_SIZE
  const visibleRows = sortedRows.slice(start, start + PAGE_SIZE)
  const from = visibleRows.length === 0 ? 0 : start + 1
  const to = start + visibleRows.length

  // A new result set always starts on the first page.
  useEffect(() => {
    setPage(0)
  }, [rows, columns])

  const toggleSort = (column: number) => {
    setPage(0)
    setSort((prev) => {
      if (!prev || prev.column !== column) return { column, direction: 'asc' }
      if (prev.direction === 'asc') return { column, direction: 'desc' }
      return null
    })
  }

  const sortIcon = (column: number) => {
    if (sort?.column !== column) return <ArrowUpDown className="w-3 h-3 opacity-40" />
    return sort.direction === 'asc'
      ? <ArrowUp className="w-3 h-3" />
      : <ArrowDown className="w-3 h-3" />
  }

  return (
    <div className={raw ? undefined : 'rounded-xl border'}>
      <div className={cn('overflow-auto', raw ? 'max-h-64' : 'max-h-96')}>
        <table
          className={cn('border-collapse', raw ? 'text-xs font-mono tabular-nums' : 'text-sm')}
          style={{ width: 'max-content', minWidth: '100%' }}
        >
          <thead className="sticky top-0 bg-muted z-10">
            <tr>
              {columns.map((col, i) => (
                <th
                  key={col}
                  aria-sort={
                    sort?.column === i
                      ? sort.direction === 'asc' ? 'ascending' : 'descending'
                      : 'none'
                  }
                  className={cn(
                    'px-3 text-left text-muted-foreground whitespace-nowrap border-b',
                    raw ? 'py-2 font-medium' : 'py-2.5 font-semibold text-[11px] uppercase tracking-wide',
                  )}
                >
                  <button
                    type="button"
                    onClick={() => toggleSort(i)}
                    className="flex items-center gap-1.5 w-full hover:text-foreground transition-colors"
                    title={`Sort by ${col}`}
                  >
                    {col}
                    {sortIcon(i)}
                  </button>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {visibleRows.map((row, i) => (
              <tr
                key={i}
                className="border-b last:border-b-0 hover:bg-muted/40 transition-colors"
              >
                {row.map((cell, j) =>
                  raw ? (
                    <td key={j} className="px-3 py-2 text-muted-foreground whitespace-nowrap">
                      {cell === null ? <span className="italic opacity-50">null</span> : String(cell)}
                    </td>
                  ) : (
                    <td
                      key={j}
                      className={`px-3 py-2 text-sm whitespace-nowrap ${
                        isNumeric(cell) && cell !== ''
                          ? 'text-right font-mono tabular-nums text-foreground'
                          : 'text-foreground'
                      }`}
                    >
                      {fmtCell(cell)}
                    </td>
                  )
                )}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="flex items-center justify-between gap-2 px-3 py-1.5 bg-muted/50 border-t text-[11px] text-muted-foreground">
        <span className="tabular-nums">
          {sortedRows.length === 0 ? '0 rows' : `${from}–${to} of ${sortedRows.length}`}
        </span>
        <div className="flex items-center gap-1">
          <button
            type="button"
            onClick={() => setPage(currentPage - 1)}
            disabled={currentPage === 0}
            title="Previous page"
            className="p-0.5 rounded hover:bg-muted disabled:opacity-40 disabled:hover:bg-transparent transition-colors"
          >
            <ChevronLeft className="w-3.5 h-3.5" />
          </button>
          <span className="tabular-nums px-1">
            {currentPage + 1} / {pageCount}
          </span>
          <button
            type="button"
            onClick={() => setPage(currentPage + 1)}
            disabled={currentPage >= pageCount - 1}
            title="Next page"
            className="p-0.5 rounded hover:bg-muted disabled:opacity-40 disabled:hover:bg-transparent transition-colors"
          >
            <ChevronRight className="w-3.5 h-3.5" />
          </button>
        </div>
      </div>
    </div>
  )
}
