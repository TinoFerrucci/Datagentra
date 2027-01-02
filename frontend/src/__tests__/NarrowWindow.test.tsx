import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import App from '@/App'

type Props = {
  onClick?: (e: { detail?: number; stopPropagation: () => void }) => void
  onDoubleClick?: () => void
  autoFocus?: boolean
  onPointerDownCapture?: () => void
  onFocusCapture?: () => void
  inert?: string
  className?: string
  'aria-label'?: string
}

const { slots, cursor, elements, effects, hook } = vi.hoisted(() => ({
  effects: [] as (() => void | (() => void))[],
  slots: [] as unknown[],
  cursor: { index: 0 },
  elements: [] as { type: unknown; props: unknown }[],
  hook: {
    conversations: [{ id: 'c1', title: 'Ventas' }, { id: 'c2', title: 'Costes' }],
    dataSources: [{ id: 'csv', type: 'csv', name: 'ventas', active: false }],
    activeConversationId: null as string | null,
    setupStatus: null as { configured: boolean } | null,
    loadConversation: vi.fn(),
    createConversation: vi.fn(),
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
  // A ref keeps its object from one render to the next, as in React.
  useRef: (initial: unknown) => {
    const index = cursor.index++
    if (index === slots.length) slots.push({ current: initial })
    return slots[index]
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

const OPEN_SIDEBAR = 'Open conversations and data sources'
const CLOSE_SIDEBAR = 'Close conversations and data sources'
const OPEN_PANEL = 'Open schema and SQL'

// The width of the window, and who listens for it to cross a limit.
let width = 1280
let touch = true
const resizes = new Set<() => void>()
const keys = new Set<(e: { key: string }) => void>()
const focused: string[] = []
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

const props = () => elements.map((e) => e.props as Props)
const find = (label: string) => props().find((p) => p['aria-label'] === label)
const tag = (type: string, nth = 0) => elements.filter((e) => e.type === type)[nth].props as Props
const sidebar = () => tag('aside', 0)
const panel = () => tag('aside', 1)
const classes = (p: Props) => p.className!.split(' ')

function click(label: string) {
  find(label)!.onClick!({ stopPropagation: () => {} })
  vi.runAllTimers()
  return render()
}

function press(key: string) {
  keys.forEach((listener) => listener({ key }))
  vi.runAllTimers()
  return render()
}

function open(at: number) {
  width = at
  return render()
}

function resize(to: number) {
  width = to
  resizes.forEach((listener) => listener())
  return render()
}

beforeEach(() => {
  slots.length = 0
  touch = true
  hook.activeConversationId = null
  hook.setupStatus = null
  vi.clearAllMocks()
  resizes.clear()
  keys.clear()
  focused.length = 0
  cleanups = []
  vi.stubGlobal('localStorage', { getItem: () => null, setItem: () => {} })
  vi.stubGlobal('window', {
    addEventListener: () => {},
    removeEventListener: () => {},
    matchMedia: (query: string) => {
      if (query === '(pointer: coarse)') return { matches: touch }
      const limit = Number(/^not all and \(min-width: (\d+)px\)$/.exec(query)![1])
      return {
        get matches() { return width < limit },
        addEventListener: (_: string, listener: () => void) => resizes.add(listener),
        removeEventListener: (_: string, listener: () => void) => resizes.delete(listener),
      }
    },
  })
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  vi.stubGlobal('document', {
    // Somewhere else has the focus, so cancelling a confirmation leaves it there.
    body: {},
    activeElement: null,
    documentElement: { classList: { add: () => {}, remove: () => {} } },
    addEventListener: (_: string, listener: (e: { key: string }) => void) => keys.add(listener),
    removeEventListener: (_: string, listener: (e: { key: string }) => void) => keys.delete(listener),
    getElementById: (id: string) => ({ focus: () => focused.push(id) }),
  })
  vi.stubGlobal('fetch', () => new Promise(() => {}))
  vi.useFakeTimers()
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

it.each([360, 640, 800])('starts with the panel closed at %i px, and opens it over the chat', (at) => {
  open(at)
  expect(classes(panel())).toContain('max-lg:hidden')

  click(OPEN_PANEL)
  expect(classes(panel())).not.toContain('max-lg:hidden')
  expect(classes(panel())).toContain('max-lg:fixed')
  // The focus goes into the panel, and what it covers cannot take it.
  expect(focused).toEqual(['close-panel'])
  expect(tag('main').inert).toBe('')
  expect(sidebar().inert).toBe('')

  click('Collapse panel')
  expect(classes(panel())).toContain('max-lg:hidden')
  expect(focused).toEqual(['close-panel', 'open-panel'])
  expect(tag('main').inert).toBeUndefined()
  expect(sidebar().inert).toBeUndefined()
})

it.each([1024, 1280])('keeps the panel open beside the chat at %i px', (at) => {
  open(at)
  expect(find('Collapse panel')).toBeDefined()
  expect(classes(panel())).toContain('w-72')
  expect(tag('main').inert).toBeUndefined()

  click('Collapse panel')
  expect(classes(panel())).toContain('w-12')
  click('Expand panel')
  expect(classes(panel())).toContain('w-72')
  expect(tag('main').inert).toBeUndefined()
})

it.each([
  ['the welcome screen', null],
  ['the chat', 'c1'],
])('opens and closes the sidebar from %s', (_, active) => {
  hook.activeConversationId = active
  open(360)
  expect(classes(sidebar())).toContain('max-md:hidden')
  expect(classes(find(OPEN_SIDEBAR)!)).toContain('md:hidden')
  expect(find(CLOSE_SIDEBAR)).toBeUndefined()

  click(OPEN_SIDEBAR)
  expect(classes(sidebar())).not.toContain('max-md:hidden')
  expect(find(CLOSE_SIDEBAR)!.autoFocus).toBe(true)
  expect(tag('main').inert).toBe('')

  click(CLOSE_SIDEBAR)
  expect(classes(sidebar())).toContain('max-md:hidden')
  expect(tag('main').inert).toBeUndefined()
  expect(focused).toEqual(['open-sidebar'])
})

it('closes the sidebar when a conversation is chosen or created', () => {
  open(360)
  click(OPEN_SIDEBAR)
  props().find((p) => p.onDoubleClick)!.onClick!({ stopPropagation: () => {} })
  vi.runAllTimers()
  render()
  expect(hook.loadConversation).toHaveBeenCalledWith('c1')
  expect(classes(sidebar())).toContain('max-md:hidden')
  expect(focused).toEqual(['open-sidebar'])

  click(OPEN_SIDEBAR)
  click('New conversation')
  expect(hook.createConversation).toHaveBeenCalledOnce()
  expect(classes(sidebar())).toContain('max-md:hidden')
})

it('leaves the focus alone when a conversation is chosen in a wide window', () => {
  open(1280)
  props().find((p) => p.onDoubleClick)!.onClick!({ stopPropagation: () => {} })
  vi.runAllTimers()
  expect(focused).toEqual([])
})

it.each([
  ['sidebar', OPEN_SIDEBAR, sidebar, 'max-md:hidden'],
  ['panel', OPEN_PANEL, panel, 'max-lg:hidden'],
])('closes the %s with Escape', (_, opener, box, hidden) => {
  open(360)
  click(opener)
  press('a')
  expect(classes(box())).not.toContain(hidden)
  press('Escape')
  expect(classes(box())).toContain(hidden)
  expect(keys.size).toBe(0)
})

it('lets an open delete confirmation use Escape first', () => {
  open(360)
  click(OPEN_SIDEBAR)
  click('Delete conversation')

  expect(press('Escape')).not.toContain('Delete?')
  expect(classes(sidebar())).not.toContain('max-md:hidden')
  press('Escape')
  expect(classes(sidebar())).toContain('max-md:hidden')
})

it('leaves the sidebar open when Escape is pressed under the setup wizard', () => {
  open(360)
  click(OPEN_SIDEBAR)
  // The setup status arrives late, so the wizard can cover an open sidebar.
  hook.setupStatus = { configured: false }
  render()
  press('Escape')
  expect(classes(sidebar())).not.toContain('max-md:hidden')
})

it('closes with a click outside, and forgets a pending confirmation', () => {
  open(360)
  click(OPEN_SIDEBAR)
  click('Delete conversation')
  props().find((p) => classes({ className: p.className ?? '' }).includes('inset-0'))!.onClick!({ stopPropagation: () => {} })
  expect(render()).not.toContain('Delete?')
  expect(classes(sidebar())).toContain('max-md:hidden')
})

it('follows the window when it is resized or zoomed', () => {
  open(1280)
  resize(640)
  expect(classes(panel())).toContain('max-lg:hidden')
  click(OPEN_SIDEBAR)

  resize(800)
  expect(tag('main').inert).toBeUndefined()
  expect(classes(sidebar())).toContain('max-md:hidden')

  resize(1280)
  expect(classes(panel())).toContain('w-72')
  expect(tag('main').inert).toBeUndefined()
})

it.each([
  ['closed', () => {}],
  ['opened', () => { click(OPEN_PANEL) }],
])('keeps the panel collapsed in a wide window after it was narrow, with the panel %s there', (_, whileNarrow) => {
  open(1280)
  click('Collapse panel')

  resize(640)
  expect(classes(panel())).toContain('max-lg:hidden')
  whileNarrow()

  resize(1280)
  expect(classes(panel())).toContain('w-12')
  expect(tag('main').inert).toBeUndefined()

  // Below the limit it starts closed again.
  resize(640)
  expect(classes(panel())).toContain('max-lg:hidden')
})

const row = (nth = 0) => props().filter((p) => p.onDoubleClick)[nth]

// A press inside the sidebar reaches the sidebar first, as it does in React.
function tapInSidebar(target: Props, detail = 1) {
  sidebar().onPointerDownCapture!()
  target.onClick?.({ detail, stopPropagation: () => {} })
}

// A click with the mouse or a finger, where detail counts the clicks in a row.
function tapRow(detail: number, nth = 0) {
  tapInSidebar(row(nth), detail)
  vi.advanceTimersByTime(100)
  return render()
}

// The title in the rename field, if one is open.
const edited = () => elements
  .filter((e) => e.type === 'input' && (e.props as { autoFocus?: boolean }).autoFocus)
  .map((e) => (e.props as { value: string }).value)

it.each([
  [360, 'a finger', true, 100],
  [640, 'a finger', true, 100],
  [360, 'a slow mouse', false, 600],
])('renames with a double click at %i px with %s', (at, _, finger, pause) => {
  touch = finger
  open(at)
  click(OPEN_SIDEBAR)
  tapRow(1)
  vi.advanceTimersByTime(pause - 100)
  render()
  tapRow(2)
  row().onDoubleClick!()
  vi.runAllTimers()
  render()
  expect(edited()).toEqual(['Ventas'])
  expect(classes(sidebar())).not.toContain('max-md:hidden')
})

it('closes the sidebar shortly after a single click, once the chance of a second one is gone', () => {
  open(360)
  click(OPEN_SIDEBAR)
  tapRow(1)
  expect(hook.loadConversation).toHaveBeenCalledWith('c1')
  expect(classes(sidebar())).not.toContain('max-md:hidden')
  vi.advanceTimersByTime(500)
  render()
  expect(classes(sidebar())).toContain('max-md:hidden')
})

it('keeps the sidebar open when the pencil is used right after a click on the row', () => {
  open(360)
  click(OPEN_SIDEBAR)
  tapRow(1)
  tapInSidebar(find('Rename conversation')!)
  vi.runAllTimers()
  render()
  expect(classes(sidebar())).not.toContain('max-md:hidden')
})

it('drops the close of a first row when another one is double clicked', () => {
  open(360)
  click(OPEN_SIDEBAR)
  tapRow(1)
  tapRow(1, 1)
  tapRow(2, 1)
  row(1).onDoubleClick!()
  vi.runAllTimers()
  render()
  expect(edited()).toEqual(['Costes'])
  expect(classes(sidebar())).not.toContain('max-md:hidden')
})

it('leaves the sidebar open after a click with a mouse', () => {
  touch = false
  open(360)
  click(OPEN_SIDEBAR)
  tapRow(1)
  vi.runAllTimers()
  render()
  expect(hook.loadConversation).toHaveBeenCalledWith('c1')
  expect(classes(sidebar())).not.toContain('max-md:hidden')
})

it('keeps the sidebar and asks about the other row when its trash icon is used right after a click', () => {
  open(360)
  click(OPEN_SIDEBAR)
  tapRow(1)
  tapInSidebar(props().filter((p) => p['aria-label'] === 'Delete conversation')[1])
  vi.runAllTimers()
  expect(render()).toContain('aria-label="Delete Costes?"')
  expect(classes(sidebar())).not.toContain('max-md:hidden')
  expect(focused).not.toContain('open-sidebar')
})

it.each([
  ['settings', 'LLM settings', 'Close settings'],
  ['connect database', 'Connect database', 'Close add data source'],
  ['replace file', 'Replace ventas with a new CSV', 'Close add data source'],
])('opens %s over the sidebar right after a click on a row', (_, opener, closer) => {
  open(360)
  click(OPEN_SIDEBAR)
  tapRow(1)
  tapInSidebar(find(opener)!)
  vi.runAllTimers()
  render()
  expect(find(closer)).toBeDefined()
  expect(classes(sidebar())).not.toContain('max-md:hidden')
  expect(focused).not.toContain('open-sidebar')
})

it.each([
  ['a press that ends after the delay starts', () => sidebar().onPointerDownCapture!()],
  ['the keyboard moves the focus', () => sidebar().onFocusCapture!()],
])('keeps the sidebar open when %s right after a click on a row', (_, use) => {
  open(360)
  click(OPEN_SIDEBAR)
  tapRow(1)
  vi.advanceTimersByTime(350)
  use()
  vi.runAllTimers()
  render()
  expect(classes(sidebar())).not.toContain('max-md:hidden')
  expect(focused).not.toContain('open-sidebar')
})

it('does not close again a sidebar reopened right after a click on a row', () => {
  open(360)
  click(OPEN_SIDEBAR)
  tapRow(1)
  tapInSidebar(find(CLOSE_SIDEBAR)!)
  render()
  find(OPEN_SIDEBAR)!.onClick!({ stopPropagation: () => {} })
  render()
  vi.runAllTimers()
  render()
  expect(classes(sidebar())).not.toContain('max-md:hidden')
})

it('does not close a sidebar reopened after Escape right after a click on a row', () => {
  open(360)
  click(OPEN_SIDEBAR)
  tapRow(1)
  keys.forEach((listener) => listener({ key: 'Escape' }))
  render()
  find(OPEN_SIDEBAR)!.onClick!({ stopPropagation: () => {} })
  render()
  vi.runAllTimers()
  render()
  expect(classes(sidebar())).not.toContain('max-md:hidden')
})

it('moves the focus once when a conversation is created right after a click on a row', () => {
  open(360)
  click(OPEN_SIDEBAR)
  tapRow(1)
  tapInSidebar(find('New conversation')!)
  vi.runAllTimers()
  expect(focused).toEqual(['open-sidebar'])
})

it('keeps a later confirmation when the window is widened right after a click on a row', () => {
  open(360)
  click(OPEN_SIDEBAR)
  tapRow(1)
  resize(1280)
  find('Delete conversation')!.onClick!({ stopPropagation: () => {} })
  vi.runAllTimers()
  expect(render()).toContain('Delete?')
  expect(focused).toEqual([])
})

it('keeps a pending deletion when the panel is expanded in a wide window', () => {
  open(1280)
  click('Collapse panel')
  click('Delete conversation')
  expect(click('Expand panel')).toContain('Delete?')
})

describe.each([
  ['sidebar', OPEN_SIDEBAR, sidebar, 'max-md:hidden'],
  ['panel', OPEN_PANEL, panel, 'max-lg:hidden'],
])('with the %s open', (_, opener, box, hidden) => {
  it.each([
    ['settings', 'LLM settings', 'Close settings'],
    ['add data source', 'Connect database', 'Close add data source'],
    ['replace file', 'Replace ventas with a new CSV', 'Close add data source'],
  ])('leaves it open when Escape is pressed under the %s dialog', (_, openDialog, closeDialog) => {
    open(360)
    click(opener)
    // The fake page lets the button be used although the panel covers it.
    click(openDialog)
    press('Escape')
    expect(classes(box())).not.toContain(hidden)

    // The dialogs close through their own buttons, which the test renders too.
    click(closeDialog)
    press('Escape')
    expect(classes(box())).toContain(hidden)
  })
})

it.each([768, 800, 1023])('closes the panel with one Escape over a pending deletion at %i px', (at) => {
  open(at)
  click('Delete conversation')
  expect(click(OPEN_PANEL)).not.toContain('Delete?')
  press('Escape')
  expect(classes(panel())).toContain('max-lg:hidden')
})

it('forgets a pending deletion when narrowing the window hides the sidebar', () => {
  open(1280)
  click('Delete conversation')
  expect(resize(800)).toContain('Delete?')
  expect(resize(640)).not.toContain('Delete?')
})
