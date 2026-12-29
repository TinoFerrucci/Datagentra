import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { useDatagentra } from '@/hooks/useDatagentra'

// There is no DOM here: keep the hook's state in slots so that each render() sees the previous updates.
const { slots, cursor } = vi.hoisted(() => ({ slots: [] as unknown[], cursor: { index: 0 } }))

vi.mock('react', () => ({
  useState: (initial: unknown) => {
    const index = cursor.index++
    if (index === slots.length) slots.push(initial)
    const set = (next: unknown) => {
      slots[index] = typeof next === 'function' ? next(slots[index]) : next
    }
    return [slots[index], set]
  },
  useCallback: (callback: unknown) => callback,
  useEffect: () => {},
  useRef: (initial: unknown) => {
    const index = cursor.index++
    if (index === slots.length) slots.push({ current: initial })
    return slots[index]
  },
}))

vi.mock('@/lib/logger', () => ({
  logger: { debug: vi.fn(), info: vi.fn(), warn: vi.fn(), error: vi.fn() },
}))

function render() {
  cursor.index = 0
  // eslint-disable-next-line react-hooks/rules-of-hooks -- React is faked above
  return useDatagentra()
}

const DEFAULT_SOURCE = { id: 'sqlite_default', type: 'sqlite' }

const LOST = {
  event: 'error',
  code: 'source_unavailable',
  detail: 'This data source is no longer available.',
}

// The fake server keeps the active source in memory, as the real one does.
let serverSource: { id: string; type: string }
let askBodies: Record<string, unknown>[]
let streamEvent: Record<string, unknown>
let streamReady: Promise<void>
let reloadFailure: 'network' | 'http' | null
// While it is an array, reloads wait in it and then answer what the server had when they were sent.
let held: (() => void)[] | null

const json = (data: unknown, ok = true) => ({ ok, status: ok ? 200 : 500, json: async () => data })

beforeEach(() => {
  slots.length = 0
  serverSource = DEFAULT_SOURCE
  askBodies = []
  streamEvent = { event: 'error', detail: 'Failed.' }
  streamReady = Promise.resolve()
  reloadFailure = null
  held = null
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith('/api/ask/stream')) {
      askBodies.push(JSON.parse(init?.body as string))
      await streamReady
      return new Response(`${JSON.stringify(streamEvent)}\n`)
    }
    const sources = (serverSource === DEFAULT_SOURCE ? [DEFAULT_SOURCE] : [DEFAULT_SOURCE, serverSource])
      .map((s) => ({ ...s, active: s.id === serverSource.id }))
    const response = url.endsWith('/api/schema')
      ? json({ tables: { [serverSource.id]: {} } })
      : json({ sources, active: serverSource, active_source: serverSource })
    if (!init) {
      if (reloadFailure === 'network') throw new TypeError('Failed to fetch')
      if (reloadFailure === 'http') return json({ detail: 'Server error' }, false)
      const queue = held
      if (queue) await new Promise<void>((release) => queue.push(release))
    }
    return response
  }))
})

afterEach(() => vi.unstubAllGlobals())

const flush = () => new Promise((resolve) => setTimeout(resolve))

async function select(id: string, type: string) {
  serverSource = { id, type }
  await render().switchDataSource(id)
}

it.each([
  ['postgres_1234', 'postgres'],
  ['mysql_1234', 'mysql'],
  ['uploaded-db', 'sqlite'],
  [DEFAULT_SOURCE.id, DEFAULT_SOURCE.type],
  ['uploaded-csv', 'csv'],
])('sends session_id for the source %s of type %s', async (id, type) => {
  await select(id, type)

  await render().ask('List products')

  expect(askBodies).toEqual([{ question: 'List products', session_id: id }])
})

it('omits session_id when no data source is loaded', async () => {
  await render().ask('List products')

  expect(askBodies).toEqual([{ question: 'List products' }])
})

it('reloads sources and schema when the source is no longer available', async () => {
  await select('uploaded-db', 'sqlite')
  serverSource = DEFAULT_SOURCE // restart
  streamEvent = LOST

  await render().ask('List products')

  await vi.waitFor(() => {
    expect(render().activeSource).toEqual(DEFAULT_SOURCE)
    expect(render().dataSources).toEqual([{ ...DEFAULT_SOURCE, active: true }])
    expect(Object.keys(render().schema)).toEqual(['sqlite_default'])
  })
  expect(render().messages.slice(-1)[0]).toMatchObject({ type: 'error', content: streamEvent.detail })
})

it.each(['network', 'http'] as const)('forgets the lost source even if reloading fails (%s)', async (failure) => {
  await select('uploaded-db', 'sqlite')
  serverSource = DEFAULT_SOURCE // restart
  streamEvent = LOST
  reloadFailure = failure

  await render().ask('List products')
  await flush()

  expect(render().activeSource).toEqual(DEFAULT_SOURCE)
  expect(render().dataSources).toEqual([{ ...DEFAULT_SOURCE, active: true }])
  expect(render().schema).toEqual({})
  await render().ask('List products')
  expect(askBodies[1]).toEqual({ question: 'List products', session_id: 'sqlite_default' })
})

it.each([
  ['switchDataSource', 'before'],
  ['switchDataSource', 'after'],
  ['confirmUpload', 'before'],
  ['confirmUpload', 'after'],
] as const)('ignores a late reload once %s picks another source (%s it ends)', async (action, timing) => {
  await select('uploaded-db', 'sqlite')
  serverSource = DEFAULT_SOURCE // restart
  streamEvent = LOST
  const stale: (() => void)[] = []
  held = stale
  await render().ask('List products')

  serverSource = { id: 'postgres_1234', type: 'postgres' }
  const own: (() => void)[] = []
  held = timing === 'before' ? own : null
  const selection = render()[action]('postgres_1234')
  if (timing === 'before') await vi.waitFor(() => expect(own).toHaveLength(1))
  else await selection
  stale.forEach((release) => release())
  await flush()

  expect(render().activeSource).toEqual(serverSource)
  expect(Object.keys(render().schema)).not.toContain('sqlite_default')

  held = null
  own.forEach((release) => release())
  await selection
  expect(render().dataSources).toEqual([
    { ...DEFAULT_SOURCE, active: false },
    { ...serverSource, active: true },
  ])
  expect(Object.keys(render().schema)).toEqual(['postgres_1234'])
})

it('keeps a newer selection when the lost source is reported late', async () => {
  await select('uploaded-db', 'sqlite')
  streamEvent = LOST
  let answer = () => {}
  streamReady = new Promise((resolve) => { answer = resolve })
  const asking = render().ask('List products')

  await select('postgres_1234', 'postgres')
  reloadFailure = 'network'
  answer()
  await asking

  expect(render().activeSource).toEqual({ id: 'postgres_1234', type: 'postgres' })
  expect(Object.keys(render().schema)).toEqual(['postgres_1234'])
  expect(render().dataSources).toEqual([
    { ...DEFAULT_SOURCE, active: false },
    { id: 'postgres_1234', type: 'postgres', active: true },
  ])
})

it('keeps the source after any other error', async () => {
  await select('uploaded-db', 'sqlite')
  vi.mocked(fetch).mockClear()

  await render().ask('List products')

  expect(fetch).toHaveBeenCalledTimes(1)
  expect(render().activeSource).toEqual({ id: 'uploaded-db', type: 'sqlite' })
})
