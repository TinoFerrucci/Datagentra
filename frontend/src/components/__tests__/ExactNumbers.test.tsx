import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { KPICard } from '@/components/charts/KPICard'
import { TableComponent } from '@/components/charts/TableComponent'

// Stands in for the browser's language, so no assertion depends on the machine's.
let browserLocale = 'en-US'
const toLocaleString = Number.prototype.toLocaleString

beforeEach(() => {
  browserLocale = 'en-US'
  vi.spyOn(Number.prototype, 'toLocaleString').mockImplementation(function (this: number, locales, options) {
    return toLocaleString.call(this, locales ?? browserLocale, options)
  })
})

afterEach(() => {
  vi.restoreAllMocks()
})

const card = (value: string | number | null) =>
  renderToStaticMarkup(<KPICard label="total" value={value} />)

const table = (value: string | number | null) =>
  renderToStaticMarkup(<TableComponent columns={['total']} rows={[[value]]} />)

const CASES: [string | number | null, string][] = [
  [0, '0'],
  [1, '1'],
  [1284, '1,284'],
  [-1234567.89, '-1,234,567.89'],
  ['1284', '1,284'],
  ['2024-01-15', '2024-01-15'],
  ['00123', '00123'],
  ['12 units', '12 units'],
  [2024, '2024'],
  ['2024', '2024'],
  [1899, '1,899'],
  [1900, '1900'],
  [2100, '2100'],
  [2101, '2,101'],
  [2024.5, '2,024.5'],
  [0.004, '0.004'],
  // A decimal zero with more than 6 places, as the server writes it.
  ['0E-7', '0'],
  ['0E-20', '0'],
  ['9007199254740993', '9007199254740993'],
  [null, '—'],
]

describe.each(CASES)('the value %j', (value, shown) => {
  it('is shown in full in the card', () => {
    expect(card(value)).toContain(`>${shown}</div>`)
  })

  it('is shown in full in the table', () => {
    expect(table(value)).toContain(`>${shown}</td>`)
  })
})

it('uses the thousands separator of the browser', () => {
  browserLocale = 'de-DE'

  expect(card(1234567.89)).toContain('>1.234.567,89</div>')
  expect(table(1234567.89)).toContain('>1.234.567,89</td>')
})

it('aligns as numbers only the cells that are entirely a number', () => {
  expect(table('1284')).toContain('text-right')
  expect(table('0E-20')).toContain('text-right')
  expect(table('2024-01-15')).not.toContain('text-right')
  expect(table('00123')).not.toContain('text-right')
})

it('wraps a long figure inside the card, in smaller type', () => {
  const html = card(-1234567890.12)

  expect(html).toContain('[overflow-wrap:anywhere]')
  expect(html).toContain('text-2xl')
})
