export type CellValue = string | number | null

export type SortDirection = 'asc' | 'desc'

/** A cell counts as empty when it is null, undefined or a blank string. */
export function isEmptyCell(value: CellValue | undefined): boolean {
  return value === null || value === undefined || (typeof value === 'string' && value.trim() === '')
}

function toNumeric(value: CellValue): number | null {
  if (typeof value === 'number') return Number.isFinite(value) ? value : null
  // The server can also send booleans, which have no `trim`.
  if (typeof value !== 'string' || value.trim() === '') return null
  const parsed = Number(value)
  return Number.isFinite(parsed) ? parsed : null
}

/**
 * Numeric-aware comparison of two cells.
 *
 * Numbers and numeric strings compare by value, everything else falls back to
 * locale-aware string order. Empty cells always sort last.
 */
export function compareCellValues(a: CellValue, b: CellValue): number {
  const aEmpty = isEmptyCell(a)
  const bEmpty = isEmptyCell(b)
  if (aEmpty && bEmpty) return 0
  if (aEmpty) return 1
  if (bEmpty) return -1

  const aNum = toNumeric(a)
  const bNum = toNumeric(b)
  if (aNum !== null && bNum !== null) return aNum - bNum

  return String(a).localeCompare(String(b), undefined, { numeric: true, sensitivity: 'base' })
}

/**
 * Returns a new, sorted copy of `rows`. Empty cells stay last in both
 * directions so blank values never jump to the top on a descending sort.
 */
export function sortRows(
  rows: CellValue[][],
  columnIndex: number,
  direction: SortDirection,
): CellValue[][] {
  const sign = direction === 'desc' ? -1 : 1

  return [...rows].sort((rowA, rowB) => {
    const a = rowA[columnIndex] ?? null
    const b = rowB[columnIndex] ?? null
    const aEmpty = isEmptyCell(a)
    const bEmpty = isEmptyCell(b)

    if (aEmpty || bEmpty) {
      if (aEmpty && bEmpty) return 0
      return aEmpty ? 1 : -1
    }

    return sign * compareCellValues(a, b)
  })
}
