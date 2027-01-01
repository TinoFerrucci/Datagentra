import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import App from '@/App'

type Props = {
  onClick?: (e: { stopPropagation: () => void }) => void
  onChange?: (e: { target: { value: string } }) => void
  onKeyDown?: (e: { key: string; stopPropagation: () => void }) => void
  onDrop?: () => Promise<void> | void
  value?: string
  id?: string
  autoFocus?: boolean
  'aria-label'?: string
}

const { slots, cursor, elements, effects, hook } = vi.hoisted(() => ({
  effects: [] as (() => void | (() => void))[],
  slots: [] as unknown[],
  cursor: { index: 0 },
  elements: [] as { type: unknown; props: unknown }[],
  hook: {
    conversations: [{ id: 'c1', title: 'Ventas' }],
    dataSources: [
      { id: 'pg', type: 'postgres', name: 'produccion', active: false },
      { id: 'csv', type: 'csv', name: 'ventas', active: false },
    ],
    setupStatus: null as { configured: boolean } | null,
    deleteConversation: vi.fn(),
    deleteDatabaseConnection: vi.fn(),
    uploadFile: vi.fn(async () => ({
      session_id: 's1',
      source_type: 'csv',
      filename: 'ventas.csv',
      table_count: 1,
      schema_analysis: {},
      preview_rows: [],
      columns_info: { amount: { dtype: 'INTEGER', null_pct: 0 } },
    })),
  },
}))

vi.mock('@/lib/logger', () => ({ logger: { debug: vi.fn(), info: vi.fn(), warn: vi.fn(), error: vi.fn() } }))

vi.mock('@/hooks/useDatagentra', async (importOriginal) => {
  const original = await importOriginal<typeof import('@/hooks/useDatagentra')>()
  return {
    ...original,
    useDatagentra: () => ({ ...original.useDatagentra(), ...hook }),
  }
})

vi.mock('react-dropzone', () => ({
  useDropzone: ({ onDrop }: { onDrop: (files: File[]) => Promise<void> | void }) => ({
    getRootProps: () => ({ onDrop: () => onDrop([{ name: 'ventas.csv' } as File]) }),
    getInputProps: () => ({}),
    isDragActive: false,
  }),
}))

vi.mock('react', async (importOriginal) => ({
  ...await importOriginal<typeof import('react')>(),
  useState: (initial: unknown) => {
    const index = cursor.index++
    if (index === slots.length) slots.push(typeof initial === 'function' ? initial() : initial)
    return [slots[index], (next: unknown) => {
      slots[index] = typeof next === 'function' ? next(slots[index]) : next
    }]
  },
  useEffect: (effect: () => void | (() => void)) => { effects.push(effect) },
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

let cleanups: (void | (() => void))[] = []

function render() {
  cursor.index = 0
  elements.length = 0
  effects.length = 0
  const html = renderToStaticMarkup(<App />)
  cleanups.forEach((cleanup) => cleanup?.())
  cleanups = effects.map((effect) => effect())
  return html
}

const all = (label: string) =>
  elements.map((e) => e.props as Props).filter((props) => props['aria-label'] === label)

const listeners = new Set<(e: { key: string }) => void>()
const body = {}

const page = {
  body,
  activeElement: body as unknown,
  documentElement: { classList: { add: () => {}, remove: () => {} } },
  addEventListener: (_: string, listener: (e: { key: string }) => void) => listeners.add(listener),
  removeEventListener: (_: string, listener: (e: { key: string }) => void) => listeners.delete(listener),
  getElementById: () => null,
}

function click(label: string, nth = 0) {
  all(label)[nth].onClick!({ stopPropagation: () => {} })
  return render()
}

// Presses a key outside any field and renders again.
function press(key: string) {
  listeners.forEach((listener) => listener({ key }))
  return render()
}

beforeEach(() => {
  slots.length = 0
  hook.setupStatus = null
  vi.clearAllMocks()
  vi.stubGlobal('localStorage', { getItem: () => null, setItem: () => {} })
  vi.stubGlobal('window', {
    matchMedia: () => ({ matches: false, addEventListener: () => {}, removeEventListener: () => {} }),
  })
  vi.stubGlobal('document', page)
  vi.stubGlobal('fetch', () => new Promise(() => {}))
  vi.useFakeTimers()
  page.activeElement = body
  listeners.clear()
  cleanups = []
  render()
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

const setup = (configured: boolean) => {
  hook.setupStatus = { configured }
  render()
}

const dialogs: [string, () => void, () => void][] = [
  ['settings', () => click('LLM settings'), () => click('Close settings')],
  ['add data source', () => click('Connect database'), () => click('Close add data source')],
  ['replace file', () => click('Replace ventas with a new CSV'), () => click('Close add data source')],
  ['setup wizard', () => setup(false), () => setup(true)],
]

describe.each([
  ['conversation', 'Delete conversation'],
  ['connection', 'Remove data source'],
])('with a pending %s deletion', (_, trash) => {
  it.each(dialogs)('ignores Escape only while the %s dialog is open', (_, open, close) => {
    click(trash)
    open()
    expect(press('Escape')).toContain('Delete?')

    close()
    expect(press('Escape')).not.toContain('Delete?')
  })
})

it('stops the Escape that ends a column rename, inside an open dialog', async () => {
  click('Connect database')

  const drop = elements.find((e) => typeof (e.props as Props).onDrop === 'function')!
  await (drop.props as Props).onDrop!()
  render()
  click('Rename column')

  const rename = elements.find((e) => e.type === 'input' && (e.props as Props).value === 'amount')!
  const stopPropagation = vi.fn()
  ;(rename.props as Props).onKeyDown!({ key: 'Escape', stopPropagation })
  expect(stopPropagation).toHaveBeenCalledOnce()
  render()
  expect(elements.some((e) => e.type === 'input' && (e.props as Props).value === 'amount')).toBe(false)
})
