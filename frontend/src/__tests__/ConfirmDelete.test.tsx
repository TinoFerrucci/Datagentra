import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import App from '@/App'

type Props = {
  onClick?: (e: { stopPropagation: () => void }) => void
  onChange?: (e: { target: { value: string } }) => void
  onKeyDown?: (e: { key: string; stopPropagation: () => void }) => void
  value?: string
  id?: string
  autoFocus?: boolean
  disabled?: boolean
  'aria-label'?: string
}

const { slots, cursor, elements, effects, hook } = vi.hoisted(() => ({
  effects: [] as (() => void | (() => void))[],
  slots: [] as unknown[],
  cursor: { index: 0 },
  elements: [] as { type: unknown; props: unknown }[],
  hook: {
    conversations: [{ id: 'c1', title: 'Ventas' }, { id: 'c2', title: 'Clientes' }],
    dataSources: [
      { id: 'pg', type: 'postgres', name: 'produccion', active: false },
      { id: 'my', type: 'mysql', name: 'tienda', active: false },
      { id: 'csv', type: 'csv', name: 'ventas.csv', active: false },
      { id: 'xlsx', type: 'xlsx', name: 'costes.xlsx', active: false },
      { id: 'db', type: 'sqlite', name: 'stock.db', active: false },
      { id: 'sqlite_default', type: 'sqlite', name: 'E-commerce (default)', active: true },
    ],
    answeringConversationId: null as string | null,
    deleteConversation: vi.fn(),
    deleteDatabaseConnection: vi.fn(),
    deleteUpload: vi.fn(),
    removeError: null as { id: string; message: string } | null,
    dismissRemoveError: vi.fn(),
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
  // As React does after a render: undo the previous effects, then run the new ones.
  cleanups.forEach((cleanup) => cleanup?.())
  cleanups = effects.map((effect) => effect())
  return html
}

const all = (label: string) =>
  elements.map((e) => e.props as Props).filter((props) => props['aria-label'] === label)

const listeners = new Set<(e: { key: string }) => void>()
const focused: string[] = []
const body = {}

// Only what the page touches. An element found by id records when it, or its row, takes the focus.
const page = {
  body,
  activeElement: body as unknown,
  documentElement: { classList: { add: () => {}, remove: () => {} } },
  addEventListener: (_: string, listener: (e: { key: string }) => void) => listeners.add(listener),
  removeEventListener: (_: string, listener: (e: { key: string }) => void) => listeners.delete(listener),
  getElementById: (id: string) => elements.some((e) => (e.props as Props).id === id)
    ? {
        closest: () => ({ querySelector: () => ({ focus: () => focused.push('row') }) }),
        focus: () => focused.push(id),
      }
    : null,
}

// Presses a key outside any field and renders again. Enter also activates the focused button,
// which here is the one with autoFocus.
function press(key: string) {
  listeners.forEach((listener) => listener({ key }))
  if (key === 'Enter') {
    elements.map((e) => e.props as Props).find((props) => props.autoFocus)?.onClick!({ stopPropagation: () => {} })
  }
  return render()
}

// Presses a key in a field: the page only gets it if the field lets it through.
function pressIn(field: Props, key: string) {
  let stopped = false
  field.onKeyDown!({ key, stopPropagation: () => { stopped = true } })
  if (!stopped) listeners.forEach((listener) => listener({ key }))
  return render()
}

const searchBox = () => all('Search conversations')[0]

// Clicks the nth button with that label and renders the page again.
function click(label: string, nth = 0) {
  all(label)[nth].onClick!({ stopPropagation: () => {} })
  return render()
}

beforeEach(() => {
  slots.length = 0
  hook.removeError = null
  vi.clearAllMocks()
  vi.stubGlobal('localStorage', { getItem: () => null, setItem: () => {} })
  vi.stubGlobal('window', {
    matchMedia: () => ({ matches: false, addEventListener: () => {}, removeEventListener: () => {} }),
  })
  vi.stubGlobal('document', page)
  vi.stubGlobal('fetch', () => new Promise(() => {}))
  vi.useFakeTimers()
  page.activeElement = body
  focused.length = 0
  listeners.clear()
  cleanups = []
  render()
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

it.each([
  ['conversation', 'Delete conversation', 1, hook.deleteConversation, 'c2', 'Clientes'],
  ['PostgreSQL connection', 'Remove data source', 0, hook.deleteDatabaseConnection, 'pg', 'produccion'],
  ['MySQL connection', 'Remove data source', 1, hook.deleteDatabaseConnection, 'my', 'tienda'],
  ['uploaded CSV', 'Remove data source', 2, hook.deleteUpload, 'csv', 'ventas.csv'],
  ['uploaded Excel file', 'Remove data source', 3, hook.deleteUpload, 'xlsx', 'costes.xlsx'],
  ['uploaded SQLite file', 'Remove data source', 4, hook.deleteUpload, 'db', 'stock.db'],
])('deletes a %s only after confirming', (_, trash, nth, remove, id, name) => {
  const trashes = all(trash).length
  const asking = click(trash, nth)
  // The row still says what is about to be deleted.
  expect(asking).toContain(`>${name}</p>`)
  expect(asking).toContain('Delete?')
  expect(remove).not.toHaveBeenCalled()
  expect(all(trash)).toHaveLength(trashes - 1)
  // A repeated Enter must land on Cancel.
  expect(all('Cancel delete')[0].autoFocus).toBe(true)
  expect(all('Confirm delete')[0].autoFocus).toBeUndefined()

  expect(click('Cancel delete')).not.toContain('Delete?')
  expect(all(trash)).toHaveLength(trashes)
  expect(remove).not.toHaveBeenCalled()

  click(trash, nth)
  expect(press('Enter')).not.toContain('Delete?')
  expect(listeners.size).toBe(0)

  click(trash, nth)
  expect(press('Escape')).not.toContain('Delete?')
  expect(listeners.size).toBe(0)
  expect(remove).not.toHaveBeenCalled()

  click(trash, nth)
  expect(click('Confirm delete')).not.toContain('Delete?')
  expect(listeners.size).toBe(0)
  expect(remove).toHaveBeenCalledOnce()
  expect(remove).toHaveBeenCalledWith(id)
})

it('has no trash icon for the E-commerce database, and keeps Replace apart from it', () => {
  expect(all('Remove data source')).toHaveLength(5)
  expect(all('Replace ventas.csv with a new CSV')).toHaveLength(1)
  // The two share one box, so neither lies over the other.
  expect(render()).toMatch(/aria-label="Replace ventas\.csv with a new CSV"[^>]*>(?:(?!<\/button>).)*<\/button><button id="trash-csv"/)
})

it('says in the sidebar which upload could not be removed, and why', () => {
  expect(render()).not.toContain('role="alert"')

  hook.removeError = { id: 'csv', message: 'The file is in use.' }
  expect(render()).toMatch(/role="alert"[^>]*><span[^>]*>Could not remove ventas\.csv\. The file is in use\.</)
  // The row stays, with its trash icon to try again.
  expect(all('Remove data source')).toHaveLength(5)
  click('Dismiss error')
  expect(hook.dismissRemoveError).toHaveBeenCalledOnce()

  // Nothing to say once it is no longer in the list.
  hook.removeError = { id: 'gone', message: 'The file is in use.' }
  expect(render()).not.toContain('role="alert"')
})

it('keeps room for a conversation in a very short window, and scrolls the rest of the sidebar', () => {
  const html = render()
  expect(html).toContain('class="flex flex-col flex-1 min-h-0 overflow-y-auto"')
  expect(html).toContain('class="flex-1 min-h-16 overflow-y-auto px-2 pb-2 space-y-0.5"')
})

it('cannot confirm the deletion of a conversation while it is being answered', () => {
  click('Delete conversation')
  expect(all('Confirm delete')[0].disabled).toBe(false)
  hook.answeringConversationId = 'c1'
  render()
  expect(all('Confirm delete')[0].disabled).toBe(true)
  hook.answeringConversationId = null
  render()
  expect(all('Confirm delete')[0].disabled).toBe(false)
})

it('scrolls the list of sources, and shows the trash icon with the focus and on touch screens', () => {
  const html = render()
  expect(html).toContain('class="space-y-0.5 max-h-[min(10rem,25dvh)] overflow-y-auto -mx-1 px-1 py-0.5"')
  const actions = html.match(/<div class="([^"]*)"><button id="trash-pg"/)![1].split(' ')
  expect(actions).toEqual(expect.arrayContaining(['group-focus-within:flex', '[@media(hover:none)]:flex', 'max-md:flex']))
})

it('asks in only one row at a time', () => {
  click('Delete conversation')
  click('Delete conversation')
  expect(all('Confirm delete')).toHaveLength(1)

  click('Remove data source')
  expect(all('Confirm delete')).toHaveLength(1)
  expect(hook.deleteDatabaseConnection).not.toHaveBeenCalled()
  click('Confirm delete')
  expect(hook.deleteConversation).not.toHaveBeenCalled()
  expect(hook.deleteDatabaseConnection).toHaveBeenCalledOnce()
  expect(hook.deleteDatabaseConnection).toHaveBeenCalledWith('pg')
})

it.each([
  ['Delete conversation', 'trash-c2'],
  ['Remove data source', 'trash-my'],
])('gives the focus back to "%s" after cancelling', (trash, id) => {
  for (const cancel of [() => click('Cancel delete'), () => press('Escape')]) {
    focused.length = 0
    click(trash, 1)
    cancel()
    vi.runAllTimers()
    // The row goes first: it is what makes the hidden trash icon focusable.
    expect(focused).toEqual(['row', id])
  }
})

it('leaves the focus alone after confirming, or when another control has it', () => {
  click('Delete conversation')
  click('Confirm delete')
  vi.runAllTimers()

  click('Delete conversation')
  page.activeElement = {}
  expect(press('Escape')).not.toContain('Delete?')
  vi.runAllTimers()
  expect(focused).toEqual([])
})

it.each([
  ['conversation', 'Delete conversation'],
  ['connection', 'Remove data source'],
])('cancels a pending confirmation of a %s when the search changes', (_, trash) => {
  click(trash, 1)
  expect(render()).toContain('Delete?')

  searchBox().onChange!({ target: { value: 'Client' } })
  expect(render()).not.toContain('Delete?')
})

it('does not restore the confirmation when a search that hid the row is cleared', () => {
  click('Delete conversation', 0)
  searchBox().onChange!({ target: { value: 'Client' } })
  expect(render()).not.toContain('Ventas</span>')

  searchBox().onChange!({ target: { value: '' } })
  const html = render()
  expect(html).toContain('Ventas</span>')
  expect(html).not.toContain('Delete?')
  expect(all('Delete conversation')).toHaveLength(2)
})

it('leaves a confirmation opened in the filtered list open when Escape clears the search', () => {
  searchBox().onChange!({ target: { value: 'e' } })
  render()
  click('Delete conversation', 1)

  expect(pressIn(searchBox(), 'Escape')).toContain('Delete?')
  expect(searchBox().value).toBe('')

  // With nothing left to clear, Escape cancels.
  expect(pressIn(searchBox(), 'Escape')).not.toContain('Delete?')
})

it('leaves the confirmation open when Escape ends a rename', () => {
  click('Rename conversation')
  click('Delete conversation')
  const renameBox = elements.find((e) => e.type === 'input' && (e.props as Props).value === 'Ventas')!

  expect(pressIn(renameBox.props as Props, 'Escape')).toContain('Delete?')
  expect(elements.some((e) => e.type === 'input' && (e.props as Props).value === 'Ventas')).toBe(false)
})
