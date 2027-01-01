import { type ClassValue, clsx } from 'clsx'
import { twMerge } from 'tailwind-merge'

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs))
}

export const CHART_COLORS = [
  '#00768C', // brand teal
  '#00FF8C', // brand green
  '#0A436D', // brand navy
  '#06b6d4', // cyan-500
  '#10b981', // emerald-500
  '#f59e0b', // amber-500
  '#f43f5e', // rose-500
  '#8b5cf6', // violet-500
]

// Muted fills for gradients (20% opacity approximation in hex)
export const CHART_COLORS_MUTED = [
  '#ccebf0',
  '#ccffe8',
  '#b3d0e4',
  '#cffafe',
  '#d1fae5',
  '#fef3c7',
  '#ffe4e6',
  '#ede9fe',
]

// A whole plain number, or a decimal zero as the server writes it ("0E-20").
// Dates, codes with leading zeros like "00123" and "12 units" stay as text.
const PLAIN_NUMBER = /^(-?(0|[1-9]\d*)(\.\d+)?|0E-\d+)$/

export function formatNumber(n: number | string): string {
  const num = Number(n)
  // Past the safe integer limit, converting would change the digits.
  if (!isNumeric(n) || Math.abs(num) > Number.MAX_SAFE_INTEGER) return String(n)
  // Whole numbers from 1900 to 2100 are read as years: no thousands separator.
  const isYear = Number.isInteger(num) && num >= 1900 && num <= 2100
  return num.toLocaleString(undefined, {
    useGrouping: !isYear,
    // Small values keep their significant digits, so 0.004 does not become 0.
    ...(Math.abs(num) < 1 ? { maximumSignificantDigits: 4 } : { maximumFractionDigits: 2 }),
  })
}

export function isNumeric(val: unknown): boolean {
  return typeof val === 'number' || (typeof val === 'string' && PLAIN_NUMBER.test(val))
}

/** Bar and line series only draw numbers and nulls, and decimal database values arrive as text. */
export function toSeriesValue(val: string | number | null): number | null {
  if (typeof val !== 'string') return val
  return val.trim() !== '' && Number.isFinite(Number(val)) ? Number(val) : null
}

// Lowercase and without optional diacritics (Latin, Greek, Arabic, Hebrew),
// so that "vision" finds "Visión", but marks that change letters in other scripts stay.
// In Cyrillic only the stress accent and the dots of ё are optional (ѓ and ќ are letters).
const CYRILLIC_LETTER = /^\p{Script=Cyrillic}$/u

export const foldText = (text: string | null | undefined) =>
  typeof text === 'string'
    ? text.normalize('NFD')
      .replace(
        /(.)?([\u0300-\u036f]+)/gu,
        (_, base: string | undefined, marks: string) => {
          if (!base || !CYRILLIC_LETTER.test(base)) return base ?? ''
          if (!/[гк]/i.test(base)) marks = marks.replace(/\u0301/g, '')
          if (/е/i.test(base)) marks = marks.replace(/\u0308/g, '')
          return base + marks
        }
      )
      .replace(/[\u0591-\u05bd\u05bf\u05c1-\u05c2\u05c4-\u05c5\u05c7\u0610-\u061a\u064b-\u065f\u0670\u06d6-\u06ed]/g, '')
      .normalize('NFC')
      .toLowerCase()
      .replace(/ς/g, 'σ')
    : ''
