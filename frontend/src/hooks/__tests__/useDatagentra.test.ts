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
let stream: ReadableStreamDefaultController<Uint8Array> | undefined
let historyA: { id: string; type: string; content: string }[]
let streamReady: Promise<void>
let reloadFailure: 'network' | 'http' | null
let schemaSource: typeof DEFAULT_SOURCE | null
let tables: Record<string, SchemaTable> | null
let suggestionResponse: ReturnType<typeof json>
let askRefusal: Response | null
let deleteResponse: ReturnType<typeof json>
let conversationList: { id: string }[]
// While it is an array, reloads wait in it and then answer what the server had when they were sent.
let held: (() => void)[] | null
let heldPost: (() => void)[] | null

const json = (data: unknown, status = 200) => ({ ok: status === 200, status, json: async () => data })

beforeEach(() => {
  slots.length = 0
  effects.length = 0
  serverSource = DEFAULT_SOURCE
  askBodies = []
  streamEvent = { event: 'error', detail: 'Failed.' }
  historyA = []
  stream = undefined
  streamReady = Promise.resolve()
  reloadFailure = null
  schemaSource = null
  tables = null
  suggestionResponse = json({ questions: MODEL_QUESTIONS })
  askRefusal = null
  deleteResponse = json({ status: 'ok' })
  conversationList = []
  held = null
  heldPost = null
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith('/api/ask/stream')) {
      askBodies.push(JSON.parse(init?.body as string))
      await streamReady
      if (askRefusal) return askRefusal
      if (askBodies[askBodies.length - 1].conversation_id) {
        return new Response(new ReadableStream<Uint8Array>({ start(controller) { stream = controller } }))
      }
      return new Response(`${JSON.stringify(streamEvent)}\n`)
    }
    const sources = (serverSource === DEFAULT_SOURCE ? [DEFAULT_SOURCE] : [DEFAULT_SOURCE, serverSource])
      .map((s) => ({ ...s, active: s.id === serverSource.id }))
    const sourceId = (schemaSource ?? serverSource).id
    let response = json({ sources, active: serverSource, active_source: serverSource })
    if (url.endsWith('/api/schema')) {
      response = json({ source_id: sourceId, tables: tables ?? { [sourceId]: { columns: [], row_count: 0 } } })
    }
    if (url.endsWith('/api/conversations')) {
      if (init?.method === 'POST') {
        response = json({ id: 'C' })
        const queue = heldPost
        if (queue) await new Promise<void>((release) => queue.push(release))
      } else {
        response = json({ conversations: conversationList })
      }
    }
    if (url.endsWith('/api/conversations/A')) response = json({ messages: historyA })
    if (url.endsWith('/api/conversations/B')) response = json({ messages: [{ id: 'b', type: 'user', content: 'Other' }] })
    if (url.endsWith('/api/suggest')) response = suggestionResponse
    if (init?.method === 'DELETE') response = deleteResponse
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

// What slowapi answers: there is no `detail` in it.
const LIMITED = { error: 'Rate limit exceeded: 10 per 1 minute' }
const LIMIT_MESSAGE = 'Request limit reached: too many in a row. Wait a moment and try again.'

it.each([
  [503, { detail: 'Could not reach the LLM provider.' }, 'Could not reach the LLM provider.'],
  [429, { detail: 'The LLM provider is busy.' }, 'The LLM provider is busy.'],
  [429, LIMITED, LIMIT_MESSAGE],
  [500, {}, 'Request failed (500)'],
])('rejects with the reason and keeps the suggestions on a %s with %o', async (status, body, message) => {
  await select(DEFAULT_SOURCE.id, DEFAULT_SOURCE.type)
  suggestionResponse = json(body, status)

  await expect(render().fetchSuggestions()).rejects.toThrow(message)
  expect(render().suggestions).toEqual(DEFAULT_QUESTIONS)
})

it('rejects with the status when the suggestions error has no JSON body', async () => {
  await select(DEFAULT_SOURCE.id, DEFAULT_SOURCE.type)
  suggestionResponse = { ok: false, status: 502, json: async () => JSON.parse('Bad Gateway') }

  await expect(render().fetchSuggestions()).rejects.toThrow('Request failed (502)')
})

it.each([
  [429, JSON.stringify(LIMITED), LIMIT_MESSAGE],
  [403, JSON.stringify({ detail: 'Origin not allowed.' }), 'Origin not allowed.'],
  [422, JSON.stringify({ detail: [{ msg: 'Field required' }] }), 'Request failed (422)'],
  [502, '<html>Bad Gateway</html>', 'Request failed (502)'],
])('explains in the chat a question refused with %s: %s', async (status, body, message) => {
  askRefusal = new Response(body, { status })

  await render().ask('List products')

  expect(render().messages.slice(-1)[0]).toMatchObject({ type: 'error', content: message })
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

it.each([200, 404])('makes E-commerce active, with its schema and suggestions, after removing the active upload (%s)', async (status) => {
  tables = BOOKINGS
  await select(CSV_SOURCE.id, CSV_SOURCE.type)
  expect(render().suggestions).not.toEqual(DEFAULT_QUESTIONS)
  tables = null
  serverSource = DEFAULT_SOURCE // what the server does on removal, or after a restart
  deleteResponse = json({}, status)

  await render().deleteUpload(CSV_SOURCE.id)

  expect(fetch).toHaveBeenCalledWith(expect.stringMatching(/\/api\/upload\/uploaded-csv$/), { method: 'DELETE' })
  expect(render().activeSource).toEqual(DEFAULT_SOURCE)
  expect(render().dataSources).toEqual([{ ...DEFAULT_SOURCE, active: true }])
  expect(Object.keys(render().schema)).toEqual(['sqlite_default'])
  expect(render().suggestions).toEqual(DEFAULT_QUESTIONS)
})

it.each([
  [409, 'The file is in use.'],
  ['network', 'Could not reach the server. Try again.'],
] as const)('keeps the upload and says why when it cannot be removed (%s)', async (failure, message) => {
  await select(CSV_SOURCE.id, CSV_SOURCE.type)
  vi.mocked(fetch).mockClear()
  if (failure === 'network') vi.mocked(fetch).mockRejectedValueOnce(new TypeError('Failed to fetch'))
  else deleteResponse = json({ detail: message }, failure)

  expect(await render().deleteUpload(CSV_SOURCE.id)).toBe(message)

  expect(fetch).toHaveBeenCalledTimes(1)
  expect(render().removeError).toEqual({ id: CSV_SOURCE.id, message })
  expect(render().activeSource).toEqual(CSV_SOURCE)
  expect(render().dataSources.map((source) => source.id)).toContain(CSV_SOURCE.id)

  serverSource = DEFAULT_SOURCE
  deleteResponse = json({ status: 'ok' })
  expect(await render().deleteUpload(CSV_SOURCE.id)).toBeNull()
  expect(render().removeError).toBeNull()
})

it.each(['network', 'http'] as const)('forgets the removed upload even if reloading fails (%s)', async (failure) => {
  tables = BOOKINGS
  await select(CSV_SOURCE.id, CSV_SOURCE.type)
  await render().fetchSuggestions()
  serverSource = DEFAULT_SOURCE
  reloadFailure = failure

  await render().deleteUpload(CSV_SOURCE.id)

  expect(render().activeSource).toEqual(DEFAULT_SOURCE)
  expect(render().dataSources).toEqual([{ ...DEFAULT_SOURCE, active: true }])
  expect(render().schema).toEqual({})
  expect(render().suggestions).toEqual(DEFAULT_QUESTIONS)
})

it.each([1, 2])('asks again for the schema of E-commerce when it fails %s time(s) after removing the active upload', async (failures) => {
  await select(CSV_SOURCE.id, CSV_SOURCE.type)
  serverSource = DEFAULT_SOURCE
  const server = vi.mocked(fetch).getMockImplementation()!
  let left = failures
  vi.mocked(fetch).mockImplementation(async (url, request) => (
    String(url).endsWith('/api/schema') && left-- > 0 ? json({}, 500) as Response : server(url, request)
  ))

  await render().deleteUpload(CSV_SOURCE.id)

  // One failure is retried; after two, the panel offers to try again.
  expect(render().schemaFailed).toBe(failures === 2)
  expect(Object.keys(render().schema)).toEqual(failures === 2 ? [] : ['sqlite_default'])

  await render().refreshSchema()
  expect(render().schemaFailed).toBe(false)
  expect(Object.keys(render().schema)).toEqual(['sqlite_default'])
})

it('keeps the source after any other error', async () => {
  await select('uploaded-db', 'sqlite')
  vi.mocked(fetch).mockClear()

  await render().ask('List products')

  expect(fetch).toHaveBeenCalledTimes(1)
  expect(render().activeSource).toEqual({ id: 'uploaded-db', type: 'sqlite' })
})

function emit(event: Record<string, unknown>) {
  stream!.enqueue(new TextEncoder().encode(`${JSON.stringify(event)}\n`))
}

const done = { event: 'done', conversation_id: 'A', question: 'Count?', summary: 'Four' }
const failure = { event: 'error', detail: 'Invalid query', sql: 'SELECT missing', db_error: 'Missing column' }

async function finish(asking: Promise<void>, event: Record<string, unknown>) {
  await flush()
  emit(event)
  stream!.close()
  await asking
}

it('keeps a failed query and its SQL only in the originating conversation', async () => {
  await render().loadConversation('A')
  const asking = render().ask('Count?')
  await render().loadConversation('B')
  const before = render().messages
  emit(failure)
  stream!.close()
  await asking
  expect(render().messages).toEqual(before)

  await render().loadConversation('A')
  expect(render().messages).toMatchObject([
    { type: 'user', content: 'Count?' },
    { type: 'error', content: failure.detail, failedSql: failure.sql, dbError: failure.db_error },
  ])
})

it.each(['existing', 'new'])('resumes progress after switching to a %s conversation', async (destination) => {
  await render().loadConversation('A')
  const asking = render().ask('Count?')
  if (destination === 'new') await render().createConversation()
  else await render().loadConversation('B')
  emit({ event: 'summary_chunk', chunk: 'Fo' })
  await flush()
  expect(render().messages.map(m => m.content)).toEqual(destination === 'new' ? [] : ['Other'])
  await render().loadConversation('A')
  expect(render().messages).toMatchObject([{ content: 'Count?' }, { content: 'Fo', isStreaming: true }])
  emit(done)
  stream!.close()
  await asking
  expect(render().messages).toMatchObject([{ content: 'Count?' }, { content: 'Four', isStreaming: false }])
})

it('keeps the delayed placeholder out of a new conversation', async () => {
  await render().loadConversation('A')
  let release!: () => void
  streamReady = new Promise(resolve => { release = resolve })
  const asking = render().ask('Count?')
  expect(render().isLoading).toBe(true)
  await render().createConversation()
  expect(render().isLoading).toBe(true)
  release()
  await flush()
  expect(render().messages).toEqual([])
  emit(done)
  stream!.close()
  await asking
  expect(render()).toMatchObject({ activeConversationId: 'C', isLoading: false })
  expect(render().messages).toEqual([])
  await render().loadConversation('A')
  expect(render().messages.map(m => m.content)).toEqual(['Count?', 'Four'])
})

it('matches only newly saved messages when the same question is asked again', async () => {
  historyA = [{ id: '1', type: 'user', content: 'Count?' }, { id: '2', type: 'agent', content: 'Four' }]
  await render().loadConversation('A')
  const asking = render().ask('Count?')
  await render().loadConversation('B')
  await render().loadConversation('A')
  expect(render().messages).toHaveLength(4)
  historyA = [...historyA, ...historyA.map(m => ({ ...m, id: m.id + 'a' }))]
  await render().loadConversation('A')
  expect(render().messages).toHaveLength(4)
  emit(done)
  stream!.close()
  await asking
  expect(render().messages.map(m => m.content)).toEqual(['Count?', 'Four', 'Count?', 'Four'])
})

it('discards a late error after deletion', async () => {
  await render().loadConversation('A')
  const asking = render().ask('Count?')
  await flush()
  render().stop()
  await render().deleteConversation('A')
  await render().createConversation()
  await finish(asking, failure)
  expect(render().messages).toEqual([])
  // Nothing of it is left in memory: opening it again only shows what the server has.
  await render().loadConversation('A')
  expect(render().messages).toEqual([])
})

it('does not duplicate overlapping answers saved in completion order', async () => {
  await render().loadConversation('A')
  const first = render().ask('Count?')
  await flush()
  const firstStream = stream!
  const second = render().ask('Total?')
  await flush()
  emit({ ...done, question: 'Total?', summary: 'Ten' })
  stream!.close()
  await second
  stream = firstStream
  emit(done)
  stream.close()
  await first

  historyA = [
    { id: '1', type: 'user', content: 'Total?' },
    { id: '2', type: 'agent', content: 'Ten' },
    { id: '3', type: 'user', content: 'Count?' },
    { id: '4', type: 'agent', content: 'Four' },
  ]
  await render().loadConversation('A')
  expect(render().messages.map(m => m.content)).toEqual(['Total?', 'Ten', 'Count?', 'Four'])
})

it('merges a delayed history snapshot taken between saving the question and answer', async () => {
  await render().loadConversation('A')
  const asking = render().ask('Count?')
  await render().loadConversation('B')
  historyA = [{ id: '1', type: 'user', content: 'Count?' }]
  held = []
  const loading = render().loadConversation('A')
  emit(done)
  stream!.close()
  await asking
  held.forEach(release => release())
  await loading
  expect(render().messages.map(m => m.content)).toEqual(['Count?', 'Four'])
})

it('ignores a slow conversation load after creating a new conversation', async () => {
  held = []
  const loading = render().loadConversation('B')
  await render().createConversation()
  held.forEach(release => release())
  await loading
  expect(render().activeConversationId).toBe('C')
  expect(render().messages).toEqual([])
})

it('does not open the latest conversation when its initial load arrives after a new conversation', async () => {
  conversationList = [{ id: 'A' }]
  historyA = [{ id: 'old', type: 'user', content: 'Old' }]
  const pending: (() => void)[] = []
  held = pending
  render()
  effects.forEach((effect) => effect())
  await vi.waitFor(() => expect(pending).toHaveLength(4))

  await render().createConversation()
  expect(render().activeConversationId).toBe('C')

  held = null
  pending.forEach(release => release())
  await flush()
  expect(render().activeConversationId).toBe('C')
  expect(render().messages).toEqual([])
})

it('keeps the conversation loaded while a new conversation is still being created', async () => {
  const pending: (() => void)[] = []
  heldPost = pending
  const creating = render().createConversation()
  await vi.waitFor(() => expect(pending).toHaveLength(1))

  await render().loadConversation('B')
  heldPost = null
  pending[0]()
  await creating

  expect(render().activeConversationId).toBe('B')
  expect(render().messages.map(m => m.content)).toEqual(['Other'])
})

it('keeps the unfinished exchange when an identical second answer is saved first', async () => {
  await render().loadConversation('A')
  const first = render().ask('Count?')
  await flush()
  const firstStream = stream!
  const second = render().ask('Count?')
  await flush()
  emit({ ...done, question: 'Count?', summary: 'Four' })
  stream!.close()
  await second

  stream = firstStream
  emit({ event: 'summary_chunk', chunk: 'Fiv' })
  await flush()
  await render().loadConversation('B')
  historyA = [
    { id: '1', type: 'user', content: 'Count?' },
    { id: '2', type: 'agent', content: 'Four' },
  ]
  await render().loadConversation('A')
  expect(render().messages.map(m => m.content)).toEqual(['Count?', 'Fiv', 'Count?', 'Four'])

  emit({ ...done, question: 'Count?', summary: 'Five' })
  stream!.close()
  await first
  expect(render().messages.map(m => m.content)).toEqual(['Count?', 'Five', 'Count?', 'Four'])
})

it('keeps an unfinished exchange when the same question was already answered and saved', async () => {
  await render().loadConversation('A')
  await finish(render().ask('Count?'), done)
  const second = render().ask('Count?')
  await flush()
  emit({ event: 'summary_chunk', chunk: 'Fiv' })
  await flush()
  await render().loadConversation('B')
  historyA = [
    { id: '1', type: 'user', content: 'Count?' },
    { id: '2', type: 'agent', content: 'Four' },
  ]
  await render().loadConversation('A')
  expect(render().messages.map(m => m.content)).toEqual(['Count?', 'Four', 'Count?', 'Fiv'])

  await finish(second, { ...done, summary: 'Five' })
  expect(render().messages.map(m => m.content)).toEqual(['Count?', 'Four', 'Count?', 'Five'])
})

it('keeps a failed unfinished exchange when an identical second answer is saved first', async () => {
  await render().loadConversation('A')
  const first = render().ask('Count?')
  await flush()
  const firstStream = stream!
  const second = render().ask('Count?')
  await flush()
  emit({ ...done, question: 'Count?', summary: 'Four' })
  stream!.close()
  await second

  stream = firstStream
  await render().loadConversation('B')
  historyA = [
    { id: '1', type: 'user', content: 'Count?' },
    { id: '2', type: 'agent', content: 'Four' },
  ]
  await render().loadConversation('A')
  emit(failure)
  stream!.close()
  await first
  expect(render().messages).toMatchObject([
    { type: 'user', content: 'Count?' },
    { type: 'error', content: failure.detail, failedSql: failure.sql, dbError: failure.db_error },
    { type: 'user', content: 'Count?' },
    { type: 'agent', content: 'Four' },
  ])
})

it.each(['this', 'another'])('keeps a failed exchange when an identical question is answered from %s window', async (window) => {
  await render().loadConversation('A')
  await finish(render().ask('Count?'), failure)
  if (window === 'this') await finish(render().ask('Count?'), done)
  await render().loadConversation('B')
  historyA = [
    { id: '1', type: 'user', content: 'Count?' },
    { id: '2', type: 'agent', content: 'Four' },
  ]
  await render().loadConversation('A')
  expect(render().messages).toMatchObject([
    { type: 'user', content: 'Count?' },
    { type: 'error', content: failure.detail, failedSql: failure.sql, dbError: failure.db_error },
    { type: 'user', content: 'Count?' },
    { type: 'agent', content: 'Four' },
  ])
})

it('does not duplicate exchanges saved interleaved on the server', async () => {
  await render().loadConversation('A')
  const first = render().ask('Count?')
  await flush()
  const firstStream = stream!
  const second = render().ask('Total?')
  await flush()
  emit({ ...done, question: 'Total?', summary: 'Ten' })
  stream!.close()
  await second
  stream = firstStream
  emit({ ...done, question: 'Count?', summary: 'Four' })
  stream.close()
  await first

  historyA = [
    { id: '1', type: 'user', content: 'Count?' },
    { id: '2', type: 'user', content: 'Total?' },
    { id: '3', type: 'agent', content: 'Four' },
    { id: '4', type: 'agent', content: 'Ten' },
  ]
  await render().loadConversation('A')
  expect(render().messages.map(m => m.content)).toEqual(['Count?', 'Total?', 'Four', 'Ten'])
})

it('pairs two identical local exchanges with at most one saved pair each', async () => {
  await render().loadConversation('A')
  const first = render().ask('Count?')
  await flush()
  const firstStream = stream!
  const second = render().ask('Count?')
  await flush()
  const secondStream = stream!
  emit({ ...done, question: 'Count?', summary: 'Four' })
  secondStream.close()
  await second
  stream = firstStream
  emit({ ...done, question: 'Count?', summary: 'Four' })
  stream.close()
  await first

  historyA = [
    { id: '1', type: 'user', content: 'Count?' },
    { id: '2', type: 'agent', content: 'Four' },
  ]
  await render().loadConversation('A')
  expect(render().messages.map(m => m.content)).toEqual(['Count?', 'Four', 'Count?', 'Four'])
})

it.each([1, 2])('pairs two identical local exchanges with at most one saved answer each (saved questions: %i)', async (questions) => {
  await render().loadConversation('A')
  await finish(render().ask('Count?'), done)
  await finish(render().ask('Count?'), done)

  historyA = [
    ...Array.from({ length: questions }, (_, i) => ({ id: `q${i}`, type: 'user', content: 'Count?' })),
    { id: 'a', type: 'agent', content: 'Four' },
  ]
  await render().loadConversation('A')
  expect(render().messages.map(m => m.content)).toEqual(['Count?', 'Four', 'Count?', 'Four'])
})

it('pairs each saved answer with the nearest identical question before it', async () => {
  await render().loadConversation('A')
  const first = render().ask('Count?')
  await flush()
  const firstStream = stream!
  const second = render().ask('Count?')
  await flush()
  emit({ ...done, question: 'Count?', summary: 'Four' })
  stream!.close()
  await second
  stream = firstStream
  emit({ ...done, question: 'Count?', summary: 'Five' })
  stream!.close()
  await first

  historyA = [
    { id: '1', type: 'user', content: 'Count?' },
    { id: '2', type: 'agent', content: 'Four' },
    { id: '3', type: 'user', content: 'Count?' },
    { id: '4', type: 'agent', content: 'Five' },
  ]
  await render().loadConversation('A')
  expect(render().messages.map(m => m.content)).toEqual(['Count?', 'Four', 'Count?', 'Five'])
  await render().loadConversation('A')
  expect(render().messages.map(m => m.content)).toEqual(['Count?', 'Four', 'Count?', 'Five'])
})

it('keeps an unfinished exchange when another saved pair follows its saved question', async () => {
  await render().loadConversation('A')
  const first = render().ask('Count?')
  await flush()
  const firstStream = stream!
  const second = render().ask('Total?')
  await flush()
  emit({ ...done, question: 'Total?', summary: 'Ten' })
  stream!.close()
  await second
  stream = firstStream
  emit({ event: 'summary_chunk', chunk: 'Fiv' })
  await flush()

  historyA = [
    { id: '1', type: 'user', content: 'Count?' },
    { id: '2', type: 'user', content: 'Total?' },
    { id: '3', type: 'agent', content: 'Ten' },
  ]
  await render().loadConversation('A')
  expect(render().messages.map(m => m.content)).toEqual(['Count?', 'Fiv', 'Total?', 'Ten'])
  expect(render().messages[1]).toMatchObject({ isStreaming: true })

  emit(failure)
  stream!.close()
  await first
  expect(render().messages).toMatchObject([
    { type: 'user', content: 'Count?' },
    { type: 'error', content: failure.detail, failedSql: failure.sql, dbError: failure.db_error },
    { type: 'user', content: 'Total?' },
    { type: 'agent', content: 'Ten' },
  ])
})

it('keeps an unfinished identical question when its saved answer is not the following one', async () => {
  await render().loadConversation('A')
  const first = render().ask('Count?')
  await flush()
  const firstStream = stream!
  const second = render().ask('Count?')
  await flush()
  emit({ ...done, question: 'Count?', summary: 'Four' })
  stream!.close()
  await second
  stream = firstStream
  emit({ event: 'summary_chunk', chunk: 'Fiv' })
  await flush()

  historyA = [
    { id: '1', type: 'user', content: 'Count?' },
    { id: '2', type: 'user', content: 'Count?' },
    { id: '3', type: 'agent', content: 'Four' },
  ]
  await render().loadConversation('A')
  expect(render().messages.map(m => m.content)).toEqual(['Count?', 'Fiv', 'Count?', 'Four'])

  emit({ ...done, question: 'Count?', summary: 'Five' })
  stream!.close()
  await first
  expect(render().messages.map(m => m.content)).toEqual(['Count?', 'Five', 'Count?', 'Four'])
})

it('removes two pending saved questions without touching earlier messages on reload', async () => {
  historyA = [
    { id: 'old', type: 'user', content: 'Old' },
    { id: 'old-a', type: 'agent', content: 'Before' },
  ]
  await render().loadConversation('A')
  const first = render().ask('First?')
  await flush()
  const firstStream = stream!
  const second = render().ask('Second?')
  await flush()

  historyA = [
    ...historyA,
    { id: '1', type: 'user', content: 'First?' },
    { id: '2', type: 'user', content: 'Second?' },
  ]
  await render().loadConversation('A')
  expect(render().messages.map(m => m.content)).toEqual(['Old', 'Before', 'First?', '', 'Second?', ''])

  emit({ ...done, question: 'Second?', summary: 'Two' })
  stream!.close()
  await second
  stream = firstStream
  emit({ ...done, question: 'First?', summary: 'One' })
  stream!.close()
  await first
})

it.each(['Total?', 'Count?'])('does not duplicate on a later reload after a hidden question is answered (other: %s)', async (other) => {
  await render().loadConversation('A')
  const first = render().ask('Count?')
  await flush()
  const firstStream = stream!
  const second = render().ask(other)
  await flush()
  emit({ ...done, question: other, summary: 'Ten' })
  stream!.close()
  await second

  historyA = [
    { id: '1', type: 'user', content: 'Count?' },
    { id: '2', type: 'user', content: other },
    { id: '3', type: 'agent', content: 'Ten' },
  ]
  await render().loadConversation('A')
  stream = firstStream
  emit({ ...done, question: 'Count?', summary: 'Five' })
  stream.close()
  await first

  historyA = [...historyA, { id: '4', type: 'agent', content: 'Five' }]
  await render().loadConversation('A')
  expect(render().messages.map(m => m.content)).toEqual(['Count?', other, 'Ten', 'Five'])
})

it('does not duplicate a finished exchange first reloaded between its two writes', async () => {
  await render().loadConversation('A')
  const first = render().ask('Count?')
  await flush()
  const firstStream = stream!
  const second = render().ask('Total?')
  await flush()
  emit({ ...done, question: 'Total?', summary: 'Ten' })
  stream!.close()
  await second
  stream = firstStream
  emit({ ...done, question: 'Count?', summary: 'Five' })
  stream.close()
  await first

  historyA = [
    { id: '1', type: 'user', content: 'Count?' },
    { id: '2', type: 'user', content: 'Total?' },
    { id: '3', type: 'agent', content: 'Ten' },
  ]
  await render().loadConversation('A')
  expect(render().messages.map(m => m.content)).toEqual(['Count?', 'Five', 'Total?', 'Ten'])

  historyA = [...historyA, { id: '4', type: 'agent', content: 'Five' }]
  await render().loadConversation('A')
  expect(render().messages.map(m => m.content)).toEqual(['Count?', 'Total?', 'Ten', 'Five'])
})

it('keeps both pending exchanges when only one saved answer is available', async () => {
  await render().loadConversation('A')
  const first = render().ask('First?')
  await flush()
  const firstStream = stream!
  const second = render().ask('Second?')
  await flush()
  const secondStream = stream!

  historyA = [
    { id: '1', type: 'user', content: 'Second?' },
    { id: '2', type: 'user', content: 'First?' },
    { id: '3', type: 'agent', content: 'One' },
  ]
  await render().loadConversation('A')
  expect(render().messages.map(m => m.content)).toEqual(['First?', 'One', 'Second?', ''])
  expect(render().messages[3]).toMatchObject({ isStreaming: true })

  firstStream.close()
  secondStream.close()
  await Promise.all([first, second])
})

it('uses the saved answer that follows a finished identical question', async () => {
  await render().loadConversation('A')
  const first = render().ask('P1')
  await flush()
  const firstStream = stream!
  const second = render().ask('P2')
  await flush()
  emit({ ...done, question: 'P2', summary: 'R2' })
  stream!.close()
  await second

  historyA = [
    { id: '1', type: 'user', content: 'P1' },
    { id: '2', type: 'user', content: 'P2' },
    { id: '3', type: 'agent', content: 'R2' },
    { id: '4', type: 'agent', content: 'R1' },
  ]
  stream = firstStream
  await render().loadConversation('A')
  expect(render().messages.map(m => m.content)).toEqual(['P1', 'P2', 'R2', 'R1'])
  expect(render().messages.some(m => m.isStreaming)).toBe(false)

  firstStream.close()
  await first
})

it('does not hide a saved question that already has an answer when another finished answer is missing', async () => {
  await render().loadConversation('A')
  const asking = render().ask('Count?')
  await flush()
  emit({ ...done, question: 'Count?', summary: 'Five' })
  stream!.close()
  await asking

  historyA = [
    { id: '1', type: 'user', content: 'Count?' },
    { id: '2', type: 'agent', content: 'Four' },
  ]
  await render().loadConversation('A')
  expect(render().messages.map(m => m.content)).toEqual(['Count?', 'Five', 'Count?', 'Four'])
})

it('does not duplicate identical questions that were both pending on a reload', async () => {
  await render().loadConversation('A')
  const first = render().ask('Count?')
  await flush()
  const firstStream = stream!
  const second = render().ask('Count?')
  await flush()
  const secondStream = stream!

  historyA = [
    { id: '1', type: 'user', content: 'Count?' },
    { id: '2', type: 'user', content: 'Count?' },
  ]
  await render().loadConversation('A')

  stream = firstStream
  emit({ ...done, question: 'Count?', summary: 'Four' })
  stream.close()
  await first
  historyA = [...historyA, { id: '3', type: 'agent', content: 'Four' }]
  await render().loadConversation('A')
  expect(render().messages.map(m => m.content)).toEqual(['Count?', 'Four', 'Count?', ''])

  stream = secondStream
  emit({ ...done, question: 'Count?', summary: 'Five' })
  stream.close()
  await second
  historyA = [...historyA, { id: '4', type: 'agent', content: 'Five' }]
  await render().loadConversation('A')
  expect(render().messages.map(m => m.content)).toEqual(['Count?', 'Count?', 'Four', 'Five'])
})

it.each([true, false])('stops an ask before headers: %s, then accepts another question', async (beforeHeaders) => {
  let signal: AbortSignal
  vi.mocked(fetch).mockImplementationOnce(async (_, init) => {
    signal = init!.signal!
    if (beforeHeaders) {
      return new Promise<Response>((_, reject) => {
        signal.addEventListener('abort', () => reject(signal.reason))
      })
    }
    return new Response(new ReadableStream({
      start(controller) {
        const events = [
          { event: 'sql', sql: 'SELECT 7' },
          { event: 'data', columns: ['n'], rows: [[7]] },
          { event: 'summary_chunk', chunk: 'Seven' },
        ]
        controller.enqueue(new TextEncoder().encode(events.map(event => JSON.stringify(event) + '\n').join('')))
        signal.addEventListener('abort', () => controller.error(signal.reason))
      },
    }))
  })

  const pending = render().ask('First')
  if (!beforeHeaders) await vi.waitFor(() => expect(render().messages[1]?.content).toBe('Seven'))
  expect(render().isLoading).toBe(true)
  render().stop()
  expect(signal!.aborted).toBe(true)
  await pending
  expect(render().isLoading).toBe(false)
  expect(render().messages).toHaveLength(2)
  const stopped = render().messages[1]
  expect(stopped).toMatchObject({ type: 'agent', stopped: true, isStreaming: false, streamingStep: undefined })
  if (!beforeHeaders) {
    expect(stopped.content).toBe('Seven')
    expect(stopped.response).toMatchObject({ sql: 'SELECT 7', columns: ['n'], rows: [[7]] })
  }

  streamEvent = { event: 'done', summary: 'Complete', conversation_id: 'saved' }
  await render().ask('Second')
  expect(render().messages[3]?.content).toBe('Complete')
  expect(render().activeConversationId).toBe('saved')
  expect(render().isLoading).toBe(false)
})

it('ignores a late response when a new ask has already started', async () => {
  let finish!: (response: Response) => void
  vi.mocked(fetch).mockImplementationOnce(() => new Promise<Response>((resolve) => { finish = resolve }))
  const first = render().ask('First')
  render().stop()
  let release!: () => void
  streamReady = new Promise((resolve) => { release = resolve })
  const second = render().ask('Second')
  finish(new Response('{"event":"done","conversation_id":"old","summary":"Late"}\n'))
  await first
  expect(render().isLoading).toBe(true)
  expect(render().activeConversationId).toBeNull()
  expect(render().messages[1]).toMatchObject({ stopped: true, content: '' })
  release()
  await second
  expect(render().messages[3]).toMatchObject({ type: 'error', content: 'Failed.', isStreaming: false })
  expect(render().isLoading).toBe(false)
})

it.each(['stop', 'stop from B', 'error', 'done'])('lets other conversations open during an answer and shows it on return (%s)', async (end) => {
  await render().loadConversation('A')
  const asking = render().ask('Count?')
  await render().loadConversation('B')
  expect(render()).toMatchObject({ activeConversationId: 'B', isLoading: true, answeringConversationId: 'A' })
  await render().deleteConversation('A')
  expect(vi.mocked(fetch).mock.calls.filter(([, init]) => init?.method === 'DELETE')).toEqual([])
  await render().loadConversation('A')
  expect(render().isLoading).toBe(true)
  expect(render().messages).toMatchObject([{ content: 'Count?' }, { isStreaming: true }])

  if (end === 'stop') render().stop()
  await render().loadConversation('B')
  if (end === 'stop from B') render().stop()
  await finish(asking, end === 'done' ? done : failure)
  expect(render()).toMatchObject({ activeConversationId: 'B', messages: [{ content: 'Other' }], isLoading: false, answeringConversationId: null })

  // A question in another conversation does not hide how this one ended.
  await finish(render().ask('Question in B'), failure)
  if (end === 'done') {
    historyA = [{ id: '1', type: 'user', content: 'Count?' }, { id: '2', type: 'agent', content: 'Four' }]
  }
  await render().loadConversation('A')
  expect(render().messages).toHaveLength(2)
  expect(render().messages[0]?.content).toBe('Count?')
  expect(render().messages[1]).toMatchObject({
    stop: { type: 'agent', stopped: true, isStreaming: false },
    'stop from B': { type: 'agent', stopped: true, isStreaming: false },
    error: { type: 'error', content: failure.detail, isStreaming: false },
    done: { type: 'agent', content: 'Four' },
  }[end]!)
})

it.each(['new', 'existing'])('can stop the answer of an unsaved chat from a %s conversation', async (destination) => {
  let release!: () => void
  streamReady = new Promise(resolve => { release = resolve })
  const asking = render().ask('Count?')
  const signal = vi.mocked(fetch).mock.calls[0][1]!.signal!
  if (destination === 'new') await render().createConversation()
  else await render().loadConversation('B')
  const before = render().messages
  expect(render().isLoading).toBe(true)

  render().stop()
  expect(signal.aborted).toBe(true)
  release()
  await asking
  expect(render()).toMatchObject({ isLoading: false, messages: before })
  await finish(render().ask('Total?'), done)
  expect(askBodies).toHaveLength(2)
  expect(render().messages.slice(before.length).map(m => m.content)).toEqual(['Total?', 'Four'])
})

it('returns to the conversation being answered even if another one is still loading', async () => {
  await render().loadConversation('A')
  const asking = render().ask('Count?')
  held = []
  const slow = held
  const loadingB = render().loadConversation('B')
  held = null
  await render().loadConversation('A')
  slow.forEach(release => release())
  await loadingB
  await finish(asking, done)
  expect(render().activeConversationId).toBe('A')
  expect(render().messages.map(m => m.content)).toEqual(['Count?', 'Four'])
})

it('keeps every unsaved answer in its place when the conversation is opened again', async () => {
  await render().loadConversation('A')
  const stopped = render().ask('Stopped')
  await flush()
  emit({ event: 'sql', sql: 'SELECT 7' })
  await flush()
  render().stop()
  await finish(stopped, done)
  await finish(render().ask('Wrong'), failure)
  await finish(render().ask('Count?'), done)
  const shown = [
    { content: 'Stopped' }, { stopped: true, response: { sql: 'SELECT 7' } },
    { content: 'Wrong' }, { type: 'error', content: failure.detail },
    { content: 'Count?' }, { type: 'agent', content: 'Four' },
  ]
  expect(render().messages).toMatchObject(shown)

  historyA = [{ id: '1', type: 'user', content: 'Count?' }, { id: '2', type: 'agent', content: 'Four' }]
  await render().loadConversation('B')
  await render().loadConversation('A')
  expect(render().messages).toMatchObject(shown)
  // The same question again: its saved answer must not take the place of the stopped one, even with the same text.
  const again = render().ask('Count?')
  await flush()
  emit({ event: 'summary_chunk', chunk: 'Five' })
  await flush()
  render().stop()
  await finish(again, done)
  historyA = [...historyA, { id: '3', type: 'user', content: 'Count?' }, { id: '4', type: 'agent', content: 'Five' }]
  await finish(render().ask('Count?'), { ...done, summary: 'Five' })
  await render().loadConversation('A')
  expect(render().messages).toMatchObject([
    ...shown, { content: 'Count?' }, { stopped: true }, { content: 'Count?' }, { content: 'Five' },
  ])
})

it.each([true, false])('does not start a question in a conversation that is being deleted (deleted: %s)', async (works) => {
  await render().loadConversation('A')
  let settle!: () => void
  vi.mocked(fetch).mockImplementationOnce(() => new Promise<Response>((resolve, reject) => {
    settle = () => works ? resolve(new Response('{}')) : reject(new TypeError('Failed to fetch'))
  }))
  const deleting = render().deleteConversation('A')
  expect(render().isDeleting).toBe(true)
  await render().ask('Too late')
  expect(askBodies).toEqual([])
  expect(render()).toMatchObject({ messages: [], answeringConversationId: null })
  settle()
  await deleting
  expect(render()).toMatchObject({ isDeleting: false, activeConversationId: works ? null : 'A' })
  if (works) return
  await finish(render().ask('Count?'), done)
  expect(render().messages.map(m => m.content)).toEqual(['Count?', 'Four'])
})

it.each([['A', 'B'], ['B', 'A']])('closes a deleted conversation only if it is the open one (from %s to %s)', async (from, to) => {
  await render().loadConversation(from)
  let settle!: (response: Response) => void
  vi.mocked(fetch).mockImplementationOnce(() => new Promise<Response>((resolve) => { settle = resolve }))
  const deleting = render().deleteConversation('A')
  await render().loadConversation(to)
  if (to === 'B') await finish(render().ask('Question in B'), failure)
  settle(new Response('{}'))
  await deleting
  expect(render().activeConversationId).toBe(to === 'B' ? 'B' : null)
  expect(render().messages.map(m => m.content)).toEqual(to === 'B' ? ['Other', 'Question in B', failure.detail] : [])
})

it('ignores an earlier conversation load that returns after Stop', async () => {
  let finish!: (response: Response) => void
  vi.mocked(fetch).mockImplementationOnce(() => new Promise<Response>((resolve) => { finish = resolve }))
  const loading = render().loadConversation('B')
  const pending = render().ask('First')
  render().stop()
  finish(new Response(JSON.stringify({ messages: [] })))
  await Promise.all([loading, pending])
  expect(render().messages[1]?.stopped).toBe(true)
})
