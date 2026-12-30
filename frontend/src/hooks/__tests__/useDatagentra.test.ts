import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { useDatagentra, type SchemaTable } from '@/hooks/useDatagentra'

// There is no DOM here: keep the hook's state in slots so that each render() sees the previous updates.
const { slots, cursor, effects } = vi.hoisted(() => ({
  slots: [] as unknown[],
  cursor: { index: 0 },
  effects: [] as (() => void)[],
}))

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
  useEffect: (effect: () => void) => { effects.push(effect) },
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
  effects.length = 0
  // eslint-disable-next-line react-hooks/rules-of-hooks -- React is faked above
  return useDatagentra()
}

const DEFAULT_SOURCE = { id: 'sqlite_default', type: 'sqlite' }
const CSV_SOURCE = { id: 'uploaded-csv', type: 'csv' }
const DEFAULT_QUESTIONS = [
  'Top 10 products by revenue',
  'Monthly sales trend in 2024',
  'Orders by status',
  'Most active customers',
]
const MODEL_QUESTIONS = ['Which venue has the most bookings?']
const BOOKINGS = {
  'Event Bookings': { columns: [{ name: 'Venue Name', type: 'TEXT', nullable: false }], row_count: 12 },
}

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
let schemaSource: typeof DEFAULT_SOURCE | null
let tables: Record<string, SchemaTable> | null
let suggestionResponse: ReturnType<typeof json>
// While it is an array, reloads wait in it and then answer what the server had when they were sent.
let held: (() => void)[] | null

const json = (data: unknown, status = 200) => ({ ok: status === 200, status, json: async () => data })

beforeEach(() => {
  slots.length = 0
  serverSource = DEFAULT_SOURCE
  askBodies = []
  streamEvent = { event: 'error', detail: 'Failed.' }
  streamReady = Promise.resolve()
  reloadFailure = null
  schemaSource = null
  tables = null
  suggestionResponse = json({ questions: MODEL_QUESTIONS })
  held = null
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith('/api/ask/stream')) {
      askBodies.push(JSON.parse(init?.body as string))
      await streamReady
      return new Response(`${JSON.stringify(streamEvent)}\n`)
    }
    const sources = (serverSource === DEFAULT_SOURCE ? [DEFAULT_SOURCE] : [DEFAULT_SOURCE, serverSource])
      .map((s) => ({ ...s, active: s.id === serverSource.id }))
    const sourceId = (schemaSource ?? serverSource).id
    let response = json({ sources, active: serverSource, active_source: serverSource })
    if (url.endsWith('/api/schema')) {
      response = json({ source_id: sourceId, tables: tables ?? { [sourceId]: { columns: [], row_count: 0 } } })
    }
    if (url.endsWith('/api/conversations')) response = json({ conversations: [] })
    if (url.endsWith('/api/suggest')) response = suggestionResponse
    if (!init) {
      if (reloadFailure === 'network') throw new TypeError('Failed to fetch')
      if (reloadFailure === 'http') return json({ detail: 'Server error' }, 500)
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

it('keeps sample suggestions only for sqlite_default without asking the model', async () => {
  expect(render().suggestions).toEqual([])
  effects.forEach((effect) => effect())

  await vi.waitFor(() => {
    expect(render().suggestions).toEqual(DEFAULT_QUESTIONS)
    expect(Object.keys(render().schema)).toEqual([DEFAULT_SOURCE.id])
  })
  expect(fetch).not.toHaveBeenCalledWith(expect.stringContaining('/api/suggest'))
})

it('suggests questions using the table and column names of a confirmed CSV', async () => {
  serverSource = CSV_SOURCE
  tables = BOOKINGS
  await render().confirmUpload(CSV_SOURCE.id)

  expect(render().suggestions).toEqual([
    'Show 10 rows from "Event Bookings"',
    'How many rows are in "Event Bookings"?',
    'What are the most common values of "Venue Name" in "Event Bookings"?',
  ])
  expect(fetch).not.toHaveBeenCalledWith(expect.stringContaining('/api/suggest'))
})

it('uses the first non-primary-key column for the frequency question', async () => {
  tables = {
    orders: {
      columns: [
        { name: 'id', type: 'INTEGER', nullable: false, is_pk: true },
        { name: 'status', type: 'TEXT', nullable: false, is_pk: false },
        { name: 'total', type: 'NUMERIC', nullable: false, is_pk: false },
      ],
      row_count: 12,
    },
  }
  await select('postgres_1234', 'postgres')

  expect(render().suggestions).toEqual([
    'Show 10 rows from "orders"',
    'How many rows are in "orders"?',
    'What are the most common values of "status" in "orders"?',
  ])
})

it('omits the frequency question when every column is part of the primary key', async () => {
  tables = {
    memberships: {
      columns: [
        { name: 'user_id', type: 'INTEGER', nullable: false, is_pk: true },
        { name: 'team_id', type: 'INTEGER', nullable: false, is_pk: true },
      ],
      row_count: 12,
    },
  }
  await select('uploaded-db', 'sqlite')

  expect(render().suggestions).toEqual([
    'Show 10 rows from "memberships"',
    'How many rows are in "memberships"?',
  ])
})

it('limits local suggestions to four and clears them when the schema becomes empty', async () => {
  tables = Object.fromEntries(['sites', 'teams', 'shifts'].map((name) => [name, { columns: [], row_count: 0 }]))
  await select('postgres_1234', 'postgres')

  expect(render().suggestions).toHaveLength(4)

  tables = {}
  await render().refreshSchema()
  expect(render().suggestions).toEqual([])

  await render().fetchSuggestions()
  expect(render().suggestions).toEqual(MODEL_QUESTIONS)
})

it('ignores a schema response whose source does not match the new selection', async () => {
  await select('uploaded-db', 'sqlite')
  schemaSource = serverSource
  const pending: (() => void)[] = []
  held = pending
  const switching = select(CSV_SOURCE.id, CSV_SOURCE.type)
  await vi.waitFor(() => expect(pending).toHaveLength(1))
  expect(render().activeSource).toEqual(CSV_SOURCE)
  expect(render().suggestions).toEqual([])

  held = null
  pending[0]()
  await switching
  expect(render().suggestions).toEqual([])

  schemaSource = null
  tables = BOOKINGS
  await render().refreshSchema()
  expect(render().suggestions[0]).toContain('Event Bookings')
})

it('recovers the active source before requesting suggestions when the initial load failed', async () => {
  reloadFailure = 'network'
  expect(render().activeSource).toBeNull()
  effects.forEach((effect) => effect())
  await flush()
  expect(render().activeSource).toBeNull()
  expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).endsWith('/api/suggest'))).toBe(false)

  reloadFailure = null
  await render().fetchSuggestions()

  expect(render().activeSource).toEqual(DEFAULT_SOURCE)
  expect(render().suggestions).toEqual(MODEL_QUESTIONS)
  expect(Object.keys(render().schema)).toEqual([DEFAULT_SOURCE.id])
})

it.each(['network', 'http'] as const)('fails without requesting suggestions when no source can be recovered (%s)', async (failure) => {
  reloadFailure = failure
  expect(render().activeSource).toBeNull()
  effects.forEach((effect) => effect())
  await flush()
  expect(render().activeSource).toBeNull()

  await expect(render().fetchSuggestions()).rejects.toThrow('Could not load the active data source.')
  expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).endsWith('/api/suggest'))).toBe(false)
})

it('replaces generated suggestions when a source reload discovers another source', async () => {
  await select('uploaded-db', 'sqlite')
  await render().fetchSuggestions()
  expect(render().suggestions).toEqual(MODEL_QUESTIONS)

  serverSource = CSV_SOURCE
  tables = BOOKINGS
  await render().connectDatabase({ db_type: 'postgres', host: 'localhost', port: 5432, database: 'test', user: 'test', password: '' })

  expect(render().activeSource).toEqual(CSV_SOURCE)
  expect(render().suggestions[0]).toContain('Event Bookings')
  expect(render().suggestions).not.toContain(MODEL_QUESTIONS[0])
})

it.each([false, true])('discards a late suggestion response after switching sources (switch back: %s)', async (switchBack) => {
  await select(DEFAULT_SOURCE.id, DEFAULT_SOURCE.type)
  const pending: (() => void)[] = []
  held = pending
  const generating = render().fetchSuggestions()
  expect(pending).toHaveLength(1)

  held = null
  tables = BOOKINGS
  await select(CSV_SOURCE.id, CSV_SOURCE.type)
  if (switchBack) await select(DEFAULT_SOURCE.id, DEFAULT_SOURCE.type)
  const current = render().suggestions
  pending[0]()
  await generating

  expect(render().suggestions).toEqual(current)
  expect(render().suggestions).not.toContain(MODEL_QUESTIONS[0])
})

it('preserves the 401 status and detail for the suggestions error', async () => {
  await select(DEFAULT_SOURCE.id, DEFAULT_SOURCE.type)
  suggestionResponse = json({ detail: 'Invalid API key.' }, 401)

  await expect(render().fetchSuggestions()).rejects.toMatchObject({ status: 401, message: 'Invalid API key.' })
  expect(render().suggestions).toEqual(DEFAULT_QUESTIONS)
})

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
  await render().fetchSuggestions()
  serverSource = DEFAULT_SOURCE // restart
  streamEvent = LOST
  reloadFailure = failure

  await render().ask('List products')
  await flush()

  expect(render().activeSource).toEqual(DEFAULT_SOURCE)
  expect(render().dataSources).toEqual([{ ...DEFAULT_SOURCE, active: true }])
  expect(render().schema).toEqual({})
  expect(render().suggestions).toEqual(DEFAULT_QUESTIONS)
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
  await render().fetchSuggestions()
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
  expect(render().suggestions).not.toContain(MODEL_QUESTIONS[0])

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
