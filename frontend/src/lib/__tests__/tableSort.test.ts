import { describe, expect, it } from 'vitest'
import { compareCellValues, sortRows } from '@/lib/tableSort'

describe('compareCellValues', () => {
  it('compares numbers by value', () => {
    expect(compareCellValues(2, 10)).toBeLessThan(0)
    expect(compareCellValues(10, 2)).toBeGreaterThan(0)
    expect(compareCellValues(10, 10)).toBe(0)
  })

  it('compares numeric strings by value, not lexicographically', () => {
    expect(compareCellValues('9', '10')).toBeLessThan(0)
    expect(compareCellValues('1.5', '1.25')).toBeGreaterThan(0)
  })

  it('mixes numbers and numeric strings', () => {
    expect(compareCellValues(3, '2')).toBeGreaterThan(0)
  })

  it('compares non-numeric strings with a locale-aware order', () => {
    expect(compareCellValues('apple', 'banana')).toBeLessThan(0)
    expect(compareCellValues('Banana', 'apple')).toBeGreaterThan(0)
  })

  it('sorts empty cells last', () => {
    expect(compareCellValues(null, 1)).toBeGreaterThan(0)
    expect(compareCellValues(1, null)).toBeLessThan(0)
    expect(compareCellValues('', 'a')).toBeGreaterThan(0)
    expect(compareCellValues(null, '')).toBe(0)
  })
})

describe('sortRows', () => {
  const rows: (string | number | null)[][] = [
    ['b', 10],
    ['a', 2],
    [null, null],
    ['c', 1],
  ]

  it('sorts ascending without mutating the input', () => {
    const sorted = sortRows(rows, 0, 'asc')

    expect(sorted).toEqual([
      ['a', 2],
      ['b', 10],
      ['c', 1],
      [null, null],
    ])
    expect(rows[0]).toEqual(['b', 10])
  })

  it('sorts descending and keeps empty cells last', () => {
    const sorted = sortRows(rows, 0, 'desc')

    expect(sorted).toEqual([
      ['c', 1],
      ['b', 10],
      ['a', 2],
      [null, null],
    ])
  })

  it('sorts numeric columns numerically', () => {
    const sorted = sortRows(rows, 1, 'asc')

    expect(sorted.map((row) => row[1])).toEqual([1, 2, 10, null])
  })
})

describe('sortRows with booleans', () => {
  it('sorts the boolean values that the server can send', () => {
    const rows = [[true], [null], [false]] as unknown as (string | number | null)[][]

    expect(sortRows(rows, 0, 'asc')).toEqual([[false], [true], [null]])
  })
})
