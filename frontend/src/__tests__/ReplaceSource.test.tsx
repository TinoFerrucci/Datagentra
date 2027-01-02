import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it, vi } from 'vitest'
import App from '@/App'

const { slots, cursor, clicks, chat } = vi.hoisted(() => ({
  chat: { busy: false, deleting: false, active: 'A' },
  slots: [] as unknown[],
  cursor: { index: 0 },
  clicks: new Map<string, () => void>(),
}))

vi.mock('@/lib/logger', () => ({ logger: { debug: vi.fn(), info: vi.fn(), warn: vi.fn(), error: vi.fn() } }))

vi.mock('@/hooks/useDatagentra', async (importOriginal) => {
  const original = await importOriginal<typeof import('@/hooks/useDatagentra')>()
  return {
    ...original,
    useDatagentra: () => ({
      ...original.useDatagentra(),
      isLoading: chat.busy,
      messages: chat.busy && chat.active === 'A'
        ? [{ id: 'a', type: 'agent', content: 'Partial', timestamp: new Date(0), isStreaming: true }]
        : [],
      answeringConversationId: chat.busy ? 'A' : null,
      isDeleting: chat.deleting,
      activeConversationId: chat.busy ? chat.active : null,
      conversations: chat.busy ? [{ id: 'A', title: 'Sales' }, { id: 'B', title: 'Products' }] : [],
      dataSources: [
        { id: 'sqlite_default', type: 'sqlite', name: 'E-commerce (default)', active: true },
        { id: 'upload', type: 'csv', name: 'ventas.csv', active: false },
      ],
    }),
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
      const props = args[1] as { onClick?: () => void; 'aria-label'?: string }
      if (args[0] === 'button' && props.onClick && props['aria-label']) clicks.set(props['aria-label'], props.onClick)
      return runtime.jsxDEV(...args)
    },
  }
})

function render() {
  cursor.index = 0
  clicks.clear()
  return renderToStaticMarkup(<App />)
}

it('offers to replace an uploaded CSV from the list of sources, and only that one', () => {
  vi.stubGlobal('localStorage', { getItem: () => null, setItem: () => {} })
  vi.stubGlobal('window', { matchMedia: () => ({ matches: false }) })

  // Where the focus goes after a replacement, which removes the button that opened the window.
  expect(render()).toMatch(/<button id="connect-database"[^>]*aria-label="Connect database"/)
  expect([...clicks.keys()].filter((label) => label.startsWith('Replace '))).toEqual(['Replace ventas.csv with a new CSV'])
  clicks.get('Replace ventas.csv with a new CSV')!()

  const dialog = render()
  expect(dialog).toContain('Replace ventas.csv</h2>')
  clicks.get('Close add data source')!()
  expect(render()).not.toContain('Replace ventas.csv</h2>')
  vi.unstubAllGlobals()
})

it.each(['A', 'B'])('keeps the other conversations available during an answer in A (viewing %s)', (active) => {
  vi.stubGlobal('localStorage', { getItem: () => null, setItem: () => {} })
  vi.stubGlobal('window', { matchMedia: () => ({ matches: false }) })
  slots.length = 0
  chat.busy = true
  chat.active = active
  const html = render()
  const buttons = html.match(/<button\b.*?<\/button>/g)!
  const disabled = (text: string) => buttons.filter((b) => b.includes(text)).map((b) => b.includes('disabled=""'))
  expect(disabled('title="New conversation"')).toEqual([false, false])
  expect(disabled('>Sales<')).toEqual([false])
  expect(disabled('>Products<')).toEqual([false])
  expect(disabled('aria-label="Delete conversation"')).toEqual([true, false])
  expect(disabled('>Stop<')).toEqual([false])
  expect(html.includes('Still answering in another conversation.')).toBe(active === 'B')
  chat.deleting = true
  expect(render()).toContain('Deleting this conversation...')
  chat.deleting = false
  chat.busy = false
  vi.unstubAllGlobals()
})
