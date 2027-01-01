import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, expect, it, vi } from 'vitest'
import App from '@/App'
import { SchemaExplorer } from '@/components/SchemaExplorer'

const { keys, hook } = vi.hoisted(() => ({
  keys: [] as { type: unknown; key: unknown }[],
  hook: { activeSource: { id: 'sqlite_default', type: 'sqlite' } },
}))

vi.mock('@/lib/logger', () => ({ logger: { debug: vi.fn(), info: vi.fn(), warn: vi.fn(), error: vi.fn() } }))

vi.mock('@/hooks/useDatagentra', async (importOriginal) => {
  const original = await importOriginal<typeof import('@/hooks/useDatagentra')>()
  return {
    ...original,
    useDatagentra: () => ({ ...original.useDatagentra(), ...hook }),
  }
})

vi.mock('react/jsx-dev-runtime', async (importOriginal) => {
  const runtime = await importOriginal<typeof import('react/jsx-dev-runtime')>()
  return {
    ...runtime,
    jsxDEV: (...args: Parameters<typeof runtime.jsxDEV>) => {
      keys.push({ type: args[0], key: args[2] })
      return runtime.jsxDEV(...args)
    },
  }
})

function explorerKey() {
  keys.length = 0
  renderToStaticMarkup(<App />)
  return keys.find((e) => e.type === SchemaExplorer)!.key
}

afterEach(() => vi.unstubAllGlobals())

// React drops the state of a component, its search included, when its key changes.
it('gives the schema explorer a new key, and so an empty search, for each data source', () => {
  vi.stubGlobal('localStorage', { getItem: () => null, setItem: () => {} })
  vi.stubGlobal('window', { matchMedia: () => ({ matches: false }) })

  expect(explorerKey()).toBe('sqlite_default')
  hook.activeSource = { id: 'shop', type: 'postgres' }
  expect(explorerKey()).toBe('shop')
})
