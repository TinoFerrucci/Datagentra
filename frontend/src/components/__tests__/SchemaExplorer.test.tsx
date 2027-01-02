import { renderToStaticMarkup } from 'react-dom/server'
import { beforeEach, expect, it, vi } from 'vitest'
import { SchemaExplorer } from '@/components/SchemaExplorer'
import type { SchemaTable } from '@/hooks/useDatagentra'

type Handlers = {
  onClick?: () => void
  onChange?: (e: { target: { value: string } }) => void
  onKeyDown?: (e: { key: string; stopPropagation: () => void }) => void
  'aria-label'?: string
  children?: unknown
}

const { slots, cursor, elements } = vi.hoisted(() => ({
  slots: [] as unknown[],
  cursor: { index: 0 },
  elements: [] as { type: unknown; props: unknown }[],
}))

vi.mock('react', async (importOriginal) => ({
  ...await importOriginal<typeof import('react')>(),
  useState: (initial: unknown) => {
    const index = cursor.index++
    if (index === slots.length) slots.push(initial)
    return [slots[index], (next: unknown) => {
      slots[index] = typeof next === 'function' ? next(slots[index]) : next
    }]
  },
}))

vi.mock('react/jsx-dev-runtime', async (importOriginal) => {
  const runtime = await importOriginal<typeof import('react/jsx-dev-runtime')>()
  return {
    ...runtime,
    jsxDEV: (...args: Parameters<typeof runtime.jsxDEV>) => {
      elements.push({ type: args[0], props: args[1] })
      return runtime.jsxDEV(...args)
    },
  }
})

const column = (name: string, extra = {}) => ({ name, type: 'TEXT', nullable: true, is_pk: false, ...extra })
const table = (...columns: ReturnType<typeof column>[]): SchemaTable => ({ columns, row_count: 1 })

const SCHEMA: Record<string, SchemaTable> = {
  customers: table(column('id', { is_pk: true }), column('Email'), column('teléfono')),
  orders: table(column('id'), column('customer_id', { fk: { ref_table: 'customers', ref_column: 'id' } }), column('total')),
  'Categorías': table(column('label')),
}

const onColumnClick = vi.fn()

function render() {
  cursor.index = 0
  elements.length = 0
  return renderToStaticMarkup(<SchemaExplorer schema={SCHEMA} onColumnClick={onColumnClick} />)
}

function find(match: (type: unknown, props: Handlers) => boolean): Handlers {
  const found = elements.find((e) => match(e.type, e.props as Handlers))
  if (!found) throw new Error('element not rendered')
  return found.props as Handlers
}

const labelled = (label: string) => find((_, props) => props['aria-label'] === label)
const field = () => labelled('Search tables and columns')

function search(value: string) {
  render()
  field().onChange!({ target: { value } })
  return render()
}

// The names shown, read from the markup: tables, and the columns under the open ones.
const tables = (html: string) =>
  [...html.matchAll(/<span class="font-medium flex-1 text-left truncate text-sm">(.*?)<\/span>/g)].map((m) => m[1])
const columns = (html: string) =>
  [...html.matchAll(/truncate font-mono">(.*?)<\/span>/g)].map((m) => m[1])

function clickTable(name: string) {
  find((type, props) => type === 'button' && JSON.stringify(props.children).includes(`"children":"${name}"`)).onClick!()
  return render()
}

beforeEach(() => {
  slots.length = 0
  onColumnClick.mockClear()
})

it('has a named search field and a clear button only when there is text', () => {
  const html = render()
  expect(html).toContain('aria-label="Search tables and columns"')
  expect(html).not.toContain('aria-label="Clear search"')
  expect(search('a')).toContain('aria-label="Clear search"')
})

it('finds a table by its name, ignoring case and accents, and opens it with all its columns', () => {
  const html = search('CATEGORIA')
  expect(tables(html)).toEqual(['Categorías'])
  expect(columns(html)).toEqual([])
  expect(columns(clickTable('Categorías'))).toEqual(['label'])
  expect(columns(clickTable('Categorías'))).toEqual([])
})

it('opens the table of a matching column with only the matching columns', () => {
  const html = search('EMAIL')
  expect(tables(html)).toEqual(['customers'])
  expect(columns(html)).toEqual(['Email'])
  expect(columns(search('telefono'))).toEqual(['teléfono'])
  expect(columns(clickTable('customers'))).toEqual([])
  expect(columns(clickTable('customers'))).toEqual(['teléfono'])
})

it('shows all the columns of a table whose name matches, open if a column matches too', () => {
  const html = search('customer')
  expect(tables(html)).toEqual(['customers', 'orders'])
  expect(columns(html)).toEqual(['customer_id'])
  expect(columns(clickTable('customers'))).toEqual(['id', 'Email', 'teléfono', 'customer_id'])

  expect(columns(search('o'))).toContain('Email')
})

it('says when nothing matches and keeps the relationships', () => {
  const html = search('zzz')
  expect(tables(html)).toEqual([])
  expect(html).toContain('No matching tables or columns')
  expect(html).toContain('Relationships (1)')
  expect(search('email')).not.toContain('No matching tables or columns')
})

it('still inserts the name of a clicked column', () => {
  search('email')
  ;(find((_, props) => 'col' in props) as unknown as { onColumnClick: (t: string) => void }).onColumnClick('Email')
  expect(onColumnClick).toHaveBeenCalledWith('Email')
})

it('leaves the tables open or closed as before when the search is cleared', () => {
  render()
  clickTable('orders')
  const before = ['id', 'customer_id', 'total']

  search('email')
  clickTable('customers')
  search('categor')
  clickTable('Categorías')
  labelled('Clear search').onClick!()
  const html = render()
  expect(tables(html)).toEqual(Object.keys(SCHEMA))
  expect(columns(html)).toEqual(before)
})

it('forgets what was opened or closed in a search when the text changes', () => {
  search('email')
  clickTable('customers')
  expect(columns(search('emai'))).toEqual(['Email'])
})

it('uses Escape to clear the text, and leaves it to the panel when there is none', () => {
  const stopPropagation = vi.fn()
  search('email')
  field().onKeyDown!({ key: 'Enter', stopPropagation })
  expect(tables(render())).toEqual(['customers'])
  expect(stopPropagation).not.toHaveBeenCalled()

  field().onKeyDown!({ key: 'Escape', stopPropagation })
  expect(tables(render())).toEqual(Object.keys(SCHEMA))
  expect(stopPropagation).toHaveBeenCalledOnce()

  field().onKeyDown!({ key: 'Escape', stopPropagation })
  expect(stopPropagation).toHaveBeenCalledOnce()
})

it('says the schema did not load, and offers to try again', () => {
  const onRetry = vi.fn()
  elements.length = 0
  cursor.index = 0
  slots.length = 0

  const html = renderToStaticMarkup(<SchemaExplorer schema={{}} failed onRetry={onRetry} />)

  expect(html).toContain('Could not load the schema.')
  const retry = elements.map((element) => element.props as Handlers).find((props) => props.children === 'Try again')!
  retry.onClick!()
  expect(onRetry).toHaveBeenCalledOnce()
})
