import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import App from '@/App'

type Handlers = {
  onClick?: (e: { stopPropagation: () => void }) => void
  onChange?: (e: { target: { value: string } }) => void
  onKeyDown?: (e: { key: string; stopPropagation: () => void }) => void
  onNew?: () => void
  onDoubleClick?: () => void
  value?: string
  'aria-label'?: string
  children?: unknown
}

const { slots, cursor, elements, hook } = vi.hoisted(() => ({
  slots: [] as unknown[],
  cursor: { index: 0 },
  elements: [] as { type: unknown; props: unknown }[],
  hook: {
    conversations: [] as { id: string; title: string }[],
    activeConversationId: null as string | null,
    createConversation: vi.fn(),
    deleteConversation: vi.fn(),
    loadConversation: vi.fn(),
    renameConversation: vi.fn(),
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

function render() {
  cursor.index = 0
  elements.length = 0
  return renderToStaticMarkup(<App />)
}

function find(match: (type: unknown, props: Handlers) => boolean): Handlers {
  const found = elements.find((e) => match(e.type, e.props as Handlers))
  if (!found) throw new Error('element not rendered')
  return found.props as Handlers
}

const labelled = (label: string) => find((_, props) => props['aria-label'] === label)

function search(value: string) {
  render()
  labelled('Search conversations').onChange!({ target: { value } })
  return render()
}

const titles = (html: string) =>
  [...html.matchAll(/<span class="truncate flex-1">(.*?)<\/span>/g)].map((m) => m[1])

// The matches of "vision" are in no alphabetical order, so sorting them would show.
const ALL = ['REVISION anual', 'Visión general', 'Ventas por región', 'Previsión de ventas']

beforeEach(() => {
  slots.length = 0
  vi.clearAllMocks()
  hook.conversations = ALL.map((title, i) => ({ id: `c${i}`, title }))
  hook.activeConversationId = null
  vi.stubGlobal('localStorage', { getItem: () => null, setItem: () => {} })
  vi.stubGlobal('window', { matchMedia: () => ({ matches: false }) })
})

afterEach(() => vi.unstubAllGlobals())

it('shows only the titles that contain the text, ignoring case and accents, in the same order', () => {
  expect(titles(render())).toEqual(ALL)
  expect(titles(search('vision'))).toEqual(['REVISION anual', 'Visión general', 'Previsión de ventas'])
  expect(titles(search('REGIÓN'))).toEqual(['Ventas por región'])
})

it('matches Greek words whatever the sigma form and ignores Arabic and Hebrew diacritics', () => {
  hook.conversations = [
    { id: 'g', title: 'ΕΣΟΔΑ' },
    { id: 'a', title: 'مَبِيعَات' },
    { id: 'h', title: 'שָׁלוֹם' },
  ]
  expect(titles(search('ΕΣ'))).toEqual(['ΕΣΟΔΑ'])
  expect(titles(search('مبيعات'))).toEqual(['مَبِيعَات'])
  expect(titles(search('שלום'))).toEqual(['שָׁלוֹם'])
})

it('does not strip marks that distinguish letters or vowels in other scripts', () => {
  hook.conversations = [
    { id: 'ja', title: 'バスの売上' },
    { id: 'hi', title: 'काम की रिपोर्ट' },
    { id: 'key', title: 'かぎ' },
  ]
  expect(titles(search('バス'))).toEqual(['バスの売上'])
  expect(titles(search('काम'))).toEqual(['काम की रिपोर्ट'])
  expect(titles(search('ハス'))).toEqual([])
  expect(titles(search('कम'))).toEqual([])
  // The search ends in the unmarked letter.
  expect(titles(search('ハ'))).toEqual([])
  expect(titles(search('かき'))).toEqual([])
})

it('keeps Cyrillic marks that distinguish letters', () => {
  hook.conversations = [
    { id: 'ru', title: 'мой' },
    { id: 'uk', title: 'їжак' },
    { id: 'be', title: 'ў' },
  ]
  expect(titles(search('мои'))).toEqual([])
  expect(titles(search('і'))).toEqual([])
  expect(titles(search('у'))).toEqual([])
  expect(titles(search('мой'))).toEqual(['мой'])
  expect(titles(search('ї'))).toEqual(['їжак'])
  expect(titles(search('ў'))).toEqual(['ў'])
})

it('ignores the Cyrillic stress accent and reads ё as е, but not ѓ or ќ as г or к', () => {
  hook.conversations = [
    { id: 'yo', title: 'Отчёт о расчётах' },
    { id: 'stress', title: 'замо\u0301к' },
    { id: 'both', title: 'Ё\u0301лка' },
    { id: 'short', title: 'мо\u0301й' },
    { id: 'mk', title: 'ѓ ќ' },
    { id: 'mkUpper', title: 'Ѓорѓи Ќ' },
  ]
  expect(titles(search('отчет'))).toEqual(['Отчёт о расчётах'])
  expect(titles(search('отчёт'))).toEqual(['Отчёт о расчётах'])
  expect(titles(search('замок'))).toEqual(['замо\u0301к'])
  expect(titles(search('елка'))).toEqual(['Ё\u0301лка'])
  expect(titles(search('мой'))).toEqual(['мо\u0301й'])
  expect(titles(search('мои'))).toEqual([])
  expect(titles(search('г'))).toEqual([])
  expect(titles(search('к'))).toEqual(['замо\u0301к', 'Ё\u0301лка'])
})

it('keeps the rest of the sidebar when a conversation arrived without a title', () => {
  hook.conversations = [
    { id: 'broken', detail: 'Service unavailable' } as never,
    ...hook.conversations,
  ]
  const html = render()
  expect(titles(html)).toEqual(['', ...ALL])
  expect(html).not.toContain('No matching conversations')
})

it('tells apart no match from no conversations', () => {
  const html = search('clientes')
  expect(titles(html)).toEqual([])
  expect(html).toContain('No matching conversations')
  expect(html).not.toContain('No conversations yet')

  hook.conversations = []
  const empty = render()
  expect(empty).toContain('No conversations yet')
  expect(empty).not.toContain('No matching conversations')
})

it('brings back the whole list with Escape or the clear button', () => {
  search('vision')
  labelled('Search conversations').onKeyDown!({ key: 'Escape', stopPropagation: () => {} })
  expect(titles(render())).toEqual(ALL)

  search('vision')
  labelled('Clear search').onClick!({ stopPropagation: () => {} })
  expect(titles(render())).toEqual(ALL)
  expect(() => labelled('Clear search')).toThrow()
})

it.each([
  ['the sidebar button', null, () => labelled('New conversation').onClick!],
  ['the welcome screen button', null, () =>
    find((type, props) => type === 'button' && !props['aria-label'] && JSON.stringify(props.children).includes('New conversation')).onClick!],
  ['the chat', 'c0', () => find((_, props) => !!props.onNew).onNew!],
])('shows the new conversation created from %s, even if a search is typed while it is pending', async (_, active, handler) => {
  let respond = () => {}
  hook.createConversation.mockImplementation(() => new Promise<void>((resolve) => {
    respond = () => {
      hook.conversations = [{ id: 'new', title: 'New conversation' }, ...hook.conversations]
      resolve()
    }
  }))
  hook.activeConversationId = active
  search('ventas')
  ;(handler() as () => void)()
  search('región')
  respond()
  await Promise.resolve()
  expect(hook.createConversation).toHaveBeenCalledOnce()
  expect(titles(render())).toEqual(['New conversation', ...ALL])
})

it('keeps the rename editor visible until cancelled when the title stops matching the search', () => {
  vi.stubGlobal('setTimeout', () => 0)
  hook.conversations = [
    { id: 'c0', title: 'New conversation' },
    ...ALL.map((title, i) => ({ id: `c${i + 1}`, title })),
  ]
  search('new')
  labelled('Rename conversation').onClick!({ stopPropagation: () => {} })
  expect(render()).toContain('value="New conversation"')

  find((type, props) => type === 'input' && props.value === 'New conversation')
    .onChange!({ target: { value: 'Ventas por región' } })
  hook.conversations = hook.conversations.map((c) =>
    c.id === 'c0' ? { ...c, title: 'Presupuesto anual' } : c)
  render()
  expect(find((type, props) => type === 'input' && props.value === 'Ventas por región'))
    .toBeTruthy()
  expect(() => find((type, props) => type === 'input' && props.value === 'Presupuesto anual')).toThrow()

  labelled('Cancel').onClick!({ stopPropagation: () => {} })
  expect(titles(render())).not.toContain('Presupuesto anual')
  expect(() => find((type, props) => type === 'input' && props.value !== 'new')).toThrow()
})

it('saves the renamed conversation after the title stops matching the search', async () => {
  vi.stubGlobal('setTimeout', () => 0)
  hook.conversations = [
    { id: 'c0', title: 'New conversation' },
    ...ALL.map((title, i) => ({ id: `c${i + 1}`, title })),
  ]
  search('new')
  labelled('Rename conversation').onClick!({ stopPropagation: () => {} })
  expect(render()).toContain('value="New conversation"')

  find((type, props) => type === 'input' && props.value === 'New conversation')
    .onChange!({ target: { value: 'Ventas por región' } })
  hook.conversations = hook.conversations.map((c) =>
    c.id === 'c0' ? { ...c, title: 'Presupuesto anual' } : c)
  render()
  expect(find((type, props) => type === 'input' && props.value === 'Ventas por región'))
    .toBeTruthy()
  expect(() => find((type, props) => type === 'input' && props.value === 'Presupuesto anual')).toThrow()

  labelled('Save').onClick!({ stopPropagation: () => {} })
  await Promise.resolve()
  expect(hook.renameConversation).toHaveBeenCalledWith('c0', 'Ventas por región')
  render()
  expect(() => find((type, props) => type === 'input' && props.value === 'Ventas por región')).toThrow()
})

it('opens, renames and deletes the conversation shown in the filtered list', () => {
  search('region')
  const row = find((type, props) => type === 'button' && 'onDoubleClick' in props)
  row.onClick!({ stopPropagation: () => {} })
  expect(hook.loadConversation).toHaveBeenCalledWith('c2')
  labelled('Delete conversation').onClick!({ stopPropagation: () => {} })
  render()
  labelled('Confirm delete').onClick!({ stopPropagation: () => {} })
  render()
  expect(hook.deleteConversation).toHaveBeenCalledWith('c2')

  vi.stubGlobal('setTimeout', () => 0)
  labelled('Rename conversation').onClick!({ stopPropagation: () => {} })
  expect(render()).toContain('value="Ventas por región"')
  labelled('Cancel').onClick!({ stopPropagation: () => {} })
  render()

  find((type, props) => type === 'button' && 'onDoubleClick' in props).onDoubleClick!()
  render()
  find((type, props) => type === 'input' && props.value === 'Ventas por región')
    .onChange!({ target: { value: 'Ventas 2026' } })
  render()
  labelled('Save').onClick!({ stopPropagation: () => {} })
  expect(hook.renameConversation).toHaveBeenCalledWith('c2', 'Ventas 2026')
})
