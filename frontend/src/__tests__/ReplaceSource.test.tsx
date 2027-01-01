import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it, vi } from 'vitest'
import App from '@/App'

const { slots, cursor, clicks } = vi.hoisted(() => ({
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
