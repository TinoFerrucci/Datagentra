import type { ReactElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, expect, it, vi } from 'vitest'
import { ChatInterface } from '@/components/ChatInterface'
import { TableComponent } from '@/components/charts/TableComponent'
import {
  consumeAskStream,
  type AgentResponse,
  type ChatMessage,
  type QueryPlan,
  type QueryResult,
} from '@/hooks/useDatagentra'

const composer = vi.hoisted(() => ({
  draft: '',
  keyDown: undefined as ((event: { key: string; preventDefault: () => void }) => void) | undefined,
}))

const { queryKeys, clicks } = vi.hoisted(() => ({
  queryKeys: [] as (string | null)[],
  clicks: new Map<string, () => void>(),
}))

// While active, the hooks keep their values here, so the component can be called without a DOM.
const { hooks } = vi.hoisted(() => ({
  hooks: { active: false, cursor: 0, slots: [] as unknown[], effects: [] as (() => void)[] },
}))

vi.mock('react', async (importOriginal) => {
  const react = await importOriginal<typeof import('react')>()
  const slot = <T,>(initial: () => T) => {
    const index = hooks.cursor++
    if (index === hooks.slots.length) hooks.slots.push(initial())
    return index
  }
  return {
    ...react,
    useState: (initial: unknown) => {
      if (!hooks.active) {
        return initial === ''
          ? [composer.draft, (value: string) => { composer.draft = value }]
          : react.useState(initial)
      }
      const index = slot(() => (typeof initial === 'function' ? initial() : initial))
      return [hooks.slots[index], (next: unknown) => {
        hooks.slots[index] = typeof next === 'function' ? next(hooks.slots[index]) : next
      }]
    },
    useRef: (initial: unknown) =>
      hooks.active ? hooks.slots[slot(() => ({ current: initial }))] : react.useRef(initial),
    useEffect: (effect: () => void | (() => void), deps?: unknown[]) => {
      if (!hooks.active) return react.useEffect(effect, deps)
      const index = slot<{ deps?: unknown[] }>(() => ({}))
      const last = hooks.slots[index] as { deps?: unknown[]; cleanup?: void | (() => void) }
      if (!deps || !last.deps || deps.some((dep, i) => !Object.is(dep, last.deps![i]))) {
        hooks.effects.push(() => {
          last.cleanup?.()
          last.cleanup = effect()
        })
      }
      last.deps = deps
    },
  }
})

vi.mock('react/jsx-dev-runtime', async () => {
  const runtime = await vi.importActual<{
    jsxDEV: (...args: unknown[]) => { key: string | null; props: { query?: QueryResult } }
  }>('react/jsx-dev-runtime')
  return {
    ...runtime,
    jsxDEV: (...args: unknown[]) => {
      const props = args[1] as { onKeyDown?: typeof composer.keyDown; onClick?: () => void; 'aria-label'?: string }
      if (args[0] === 'textarea') composer.keyDown = props.onKeyDown
      const element = runtime.jsxDEV(...args)
      if (element.props.query?.query_index !== undefined) queryKeys.push(element.key)
      if (args[0] === 'button' && props.onClick && props['aria-label']) clicks.set(props['aria-label'], props.onClick)
      return element
    },
  }
})

vi.mock('@/lib/logger', () => ({
  logger: {
    debug: vi.fn(),
    info: vi.fn(),
    warn: vi.fn(),
    error: vi.fn(),
  },
}))
vi.mock('@/components/charts/DynamicChart', () => ({
  DynamicChart: ({
    response,
  }: {
    response: { chart_type: string | null; chart_title: string | null; rows: unknown[][] }
  }) => (
    <div data-testid="dynamic-chart" data-chart-type={response.chart_type ?? ''}>
      {response.chart_title} ({response.rows.length})
    </div>
  ),
}))
vi.mock('@/components/SyntaxHighlighter', () => ({
  SyntaxHighlighter: ({ code, language }: { code: string; language: string }) => (
    <pre data-language={language}>{code}</pre>
  ),
}))

function renderChat(messages: ChatMessage[], suggestions: string[] = [], isLoading = false, onAsk = vi.fn(), onStop = vi.fn(), isDeleting = false) {
  return renderToStaticMarkup(
    <ChatInterface
      messages={messages}
      isLoading={isLoading}
      isDeleting={isDeleting}
      onAsk={onAsk}
      onStop={onStop}
      onNew={() => {}}
      llmInfo={null}
      activeSourceName="Test"
      suggestions={suggestions}
      onFetchSuggestions={async () => {}}
    />,
  )
}

it('allows long table and column names to wrap inside a suggestion button', () => {
  const table = 'ventas_por_sucursal_primer_semestre_2024'
  const column = 'identificador_de_la_sucursal_que_realizo_la_venta'
  const suggestion = `What are the most common values of "${column}" in "${table}"?`
  const html = renderChat([], [suggestion])

  const button = html.match(/<button[^>]*>What are the most common values of [^<]+<\/button>/)?.[0]
  expect(button).toContain(suggestion.replace(/"/g, '&quot;'))
  expect(button).toContain('[overflow-wrap:anywhere]')
})

function renderError(error: Partial<ChatMessage>) {
  const message: ChatMessage = {
    id: 'error',
    type: 'error',
    content: 'Summary failed.',
    response: { sql: 'SELECT previously_streamed' } as AgentResponse,
    timestamp: new Date(0),
    ...error,
  }
  return renderChat([message])
}

function ndjsonStream(events: Record<string, unknown>[]): ReadableStream<Uint8Array> {
  const encoder = new TextEncoder()
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (const event of events) {
        controller.enqueue(encoder.encode(`${JSON.stringify(event)}\n`))
      }
      controller.close()
    },
  })
}

const baseSingleResponse: AgentResponse = {
  question: 'Top categories',
  sql: 'SELECT category, revenue FROM sales',
  columns: ['category', 'revenue'],
  rows: [
    ['Electronics', 1200],
    ['Books', 450],
  ],
  summary: 'Electronics leads total revenue.',
  chart_type: 'bar',
  chart_config: { x_key: 'category', y_keys: ['revenue'] },
  chart_title: 'Revenue by Category',
  source: 'sqlite_default',
  llm_provider: 'openai',
  llm_model: 'gpt-4o-mini',
}

async function exportedCsv(columns: string[], rows: AgentResponse['rows']) {
  const createUrl = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:csv')
  const revokeUrl = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
  vi.stubGlobal('document', { createElement: () => ({ click: () => {} }) })
  clicks.clear()
  try {
    const response = { ...baseSingleResponse, columns, rows }
    renderChat([{ id: 'csv', type: 'agent', content: '', response, timestamp: new Date(0) }])
    clicks.get('Export CSV')!()
    const blob = createUrl.mock.calls[0][0] as Blob
    // Blob.text() drops the BOM, so it is checked on the bytes.
    return { bytes: new Uint8Array(await blob.arrayBuffer()), text: await blob.text() }
  } finally {
    createUrl.mockRestore()
    revokeUrl.mockRestore()
    vi.unstubAllGlobals()
  }
}

it('exports a CSV that starts with a BOM and quotes a column name containing a comma', async () => {
  const { bytes, text } = await exportedCsv(['ciudad', 'ROUND(SUM(total), 2)'], [['Düsseldorf', 10.5]])

  expect([...bytes.slice(0, 3)]).toEqual([0xef, 0xbb, 0xbf])
  expect(text).toBe('ciudad,"ROUND(SUM(total), 2)"\nDüsseldorf,10.5')
})

it('quotes CSV column names and cells with quotes or line breaks', async () => {
  const { text } = await exportedCsv(['the "best"', 'two\nlines'], [['a\rb', 'c,d']])

  expect(text).toBe('"the ""best""","two\nlines"\n"a\rb","c,d"')
})

it('keeps nulls empty and writes booleans as text in the CSV', async () => {
  // The server can send booleans even though the row type does not list them.
  const rows = [[null, true, false]] as unknown as AgentResponse['rows']
  const { text } = await exportedCsv(['a', 'b', 'c'], rows)

  expect(text).toBe('a,b,c\n,true,false')
})

it('preserves the source name and identifier from the done event', async () => {
  const onUpdate = vi.fn()
  const source = 'postgres_ab12cd34'
  const sourceName = 'Product catalog'

  await consumeAskStream(
    ndjsonStream([
      { event: 'done', ...baseSingleResponse, source, source_name: sourceName, conversation_id: 'conv' },
    ]),
    onUpdate,
  )

  expect(onUpdate).toHaveBeenCalledWith({
    isStreaming: false,
    streamingStep: undefined,
    content: baseSingleResponse.summary,
    response: expect.objectContaining({ source, source_name: sourceName }),
  }, 'conv')
})

it.each([
  ['8f402270-b108-4d57-b8f5-8ba000f883f1', 'Orders & returns.xlsx', 'Orders &amp; returns.xlsx'],
  ['postgres_ab12cd34', 'Product catalog', 'Product catalog'],
  ['8f402270-b108-4d57-b8f5-8ba000f883f1', undefined, 'Uploaded file'],
  ['postgres_ab12cd34', undefined, 'PostgreSQL'],
  ['postgres_default', undefined, 'PostgreSQL'],
  ['mysql_ab12cd34', undefined, 'MySQL'],
  ['sqlite_default', undefined, 'E-commerce'],
])('renders the saved or generic source chip for %s with name %s', (source, sourceName, label) => {
  const response = { ...baseSingleResponse, source, ...(sourceName ? { source_name: sourceName } : {}) }
  const html = renderChat([
    {
      id: 'saved-response',
      type: 'agent',
      content: response.summary,
      response,
      timestamp: new Date(0),
    },
  ])

  expect(html).toContain(`</svg>${label}</span>`)
  expect(html).not.toContain(source)
})

it('shows the driver text and the explicit failed SQL without expanding the error', () => {
  const html = renderError({
    content: 'Query failed after 2 retries.',
    dbError: 'Unknown column <missing>',
    failedSql: 'SELECT missing',
  })

  expect(html).toContain('Query failed after 2 retries.')
  expect(html).toContain('Unknown column &lt;missing&gt;')
  expect(html).toContain('<pre data-language="sql">SELECT missing</pre>')
  expect(html).toContain('aria-label="Copy SQL"')
  expect(html).not.toContain('SELECT previously_streamed')
})

it('does not expose previously streamed SQL for other errors', () => {
  const html = renderError({})

  expect(html).toContain('Summary failed.')
  expect(html).not.toContain('SELECT previously_streamed')
  expect(html).not.toContain('Copy SQL')
})

it.each([
  ['inline', '![Sales chart](https://example.invalid/a.png?d=Alice)'],
  ['reference', '![Sales chart][pic]\n\n[pic]: https://example.invalid/a.png?d=Alice'],
  ['linked', '[![Sales chart](https://example.invalid/a.png?d=Alice)](#total)'],
])('shows the alternative text of an %s image instead of loading it, also while streaming', (_, image) => {
  const content = `**Total** is 3\n\n- one\n- two\n\n${image}`

  for (const isStreaming of [true, false]) {
    const html = renderChat([{ id: 'image', type: 'agent', content, isStreaming, timestamp: new Date(0) }])

    expect(html).not.toContain('example.invalid')
    expect(html).toContain('Sales chart')
    expect(html).toContain('<strong>Total</strong>')
    expect(html.match(/<li>/g)).toHaveLength(2)
  }
})

it('renders a single-query response without queries the same as before', () => {
  const html = renderChat([
    {
      id: 'single-1',
      type: 'agent',
      content: baseSingleResponse.summary,
      response: baseSingleResponse,
      timestamp: new Date(0),
    },
  ])

  expect(html).toContain('Electronics leads total revenue.')
  expect(html).toContain('Revenue by Category (2)')
  expect(html).toContain('SQL used')
  expect(html).toContain('Raw data · 2 rows')
  expect(html).toContain('aria-label="Export CSV"')
  expect(html).not.toContain('Query 1')
})

it('renders two successful queries in order with one summary and each query data, skipping charts for table or null chart_type', () => {
  const queries: QueryResult[] = [
    {
      title: 'Revenue by category',
      sql: 'SELECT category, revenue FROM sales',
      columns: ['category', 'revenue'],
      rows: [
        ['Electronics', 1200],
        ['Books', 450],
      ],
      chart_type: 'bar',
      chart_config: { x_key: 'category', y_keys: ['revenue'] },
      chart_title: 'Category Revenue Chart',
      status: 'ok',
      error: null,
    },
    {
      title: 'Recent orders listing',
      sql: 'SELECT id, customer FROM orders LIMIT 3',
      columns: ['id', 'customer'],
      rows: [
        [1, 'Alice'],
        [2, 'Bob'],
        [3, 'Carol'],
      ],
      chart_type: 'table',
      chart_config: { x_key: 'id', y_keys: ['customer'] },
      chart_title: 'Orders Table',
      status: 'ok',
      error: null,
    },
  ]

  const html = renderChat([
    {
      id: 'multi-ok',
      type: 'agent',
      content: 'Combined overview of revenue and orders.',
      response: {
        ...baseSingleResponse,
        summary: 'Combined overview of revenue and orders.',
        queries,
      },
      timestamp: new Date(0),
    },
  ])

  const summaryPos = html.indexOf('Combined overview of revenue and orders.')
  const q1Pos = html.indexOf('Revenue by category')
  const q2Pos = html.indexOf('Recent orders listing')

  expect(summaryPos).toBeGreaterThan(-1)
  expect(q1Pos).toBeGreaterThan(summaryPos)
  expect(q2Pos).toBeGreaterThan(q1Pos)

  expect(html).toContain('Query 1')
  expect(html).toContain('Query 2')
  expect(html).toContain('Category Revenue Chart (2)')
  expect(html).toContain('Raw data · 2 rows')
  expect(html).toContain('Raw data · 3 rows')
  // chart_type === 'table' must not draw DynamicChart, only the table
  expect(html).not.toContain('Orders Table (3)')
  expect(html).toContain('Alice')
  expect(html).toContain('Carol')
  // Top-level fallback fields must not duplicate Query 1
  expect(html).not.toContain('Revenue by Category (2)')
})

it('renders a failed query with its notice, database error, and SQL without hiding sibling queries', () => {
  const queries: QueryResult[] = [
    {
      title: 'Broken inventory query',
      sql: 'SELECT missing_col FROM inventory',
      columns: [],
      rows: [],
      chart_type: null,
      chart_config: null,
      chart_title: null,
      status: 'error',
      error: 'no such column: missing_col',
    },
    {
      title: 'Active customers',
      sql: 'SELECT name, spend FROM customers',
      columns: ['name', 'spend'],
      rows: [['Acme', 900]],
      chart_type: null,
      chart_config: null,
      chart_title: null,
      status: 'ok',
      error: null,
    },
  ]

  const html = renderChat([
    {
      id: 'multi-mixed',
      type: 'agent',
      content: 'Inventory failed, showing active customers.',
      response: {
        ...baseSingleResponse,
        sql: 'SELECT name, spend FROM customers',
        columns: ['name', 'spend'],
        rows: [['Acme', 900]],
        summary: 'Inventory failed, showing active customers.',
        queries,
      },
      timestamp: new Date(0),
    },
  ])

  expect(html).toContain('Query 1')
  expect(html).toContain('Broken inventory query')
  expect(html).toContain('no such column: missing_col')
  expect(html).toContain('<pre data-language="sql">SELECT missing_col FROM inventory</pre>')

  expect(html).toContain('Query 2')
  expect(html).toContain('Active customers')
  expect(html).toContain('Raw data · 1 rows')
  expect(html).toContain('Acme')
  // chart_type === null must not draw DynamicChart
  expect(html).not.toContain('data-testid="dynamic-chart"')
})

it('streams indexed queries as they arrive, indicates active query, and replaces SQL while clearing prior error on retry', async () => {
  let message: ChatMessage = {
    id: 'stream-1',
    type: 'agent',
    content: '',
    isStreaming: true,
    streamingStep: 'Planning query...',
    timestamp: new Date(0),
  }
  const snapshots: { step?: string; html: string; sql0?: string; err0?: string | null }[] = []

  await consumeAskStream(
    ndjsonStream([
      { event: 'sql', query_index: 0, query_title: 'Sales by region', sql: 'SELECT bad_region FROM sales' },
      {
        event: 'query_error',
        query_index: 0,
        query_title: 'Sales by region',
        db_error: 'no such column: bad_region',
        sql: 'SELECT bad_region FROM sales',
      },
      { event: 'sql', query_index: 0, query_title: 'Sales by region', sql: 'SELECT region, total FROM sales' },
      {
        event: 'data',
        query_index: 0,
        query_title: 'Sales by region',
        columns: ['region', 'total'],
        rows: [['North', 500]],
      },
      {
        event: 'chart',
        query_index: 0,
        query_title: 'Sales by region',
        chart_type: 'bar',
        chart_config: { x_key: 'region', y_keys: ['total'] },
        chart_title: 'Regional Sales',
      },
      { event: 'sql', query_index: 1, query_title: 'Top customer', sql: 'SELECT customer FROM orders LIMIT 1' },
      {
        event: 'data',
        query_index: 1,
        query_title: 'Top customer',
        columns: ['customer'],
        rows: [['Alice']],
      },
      { event: 'summary_chunk', chunk: 'North leads regional sales.' },
    ]),
    (patch) => {
      message = { ...message, ...patch }
      snapshots.push({
        step: message.streamingStep,
        html: renderChat([message]),
        sql0: message.response?.queries?.[0]?.sql,
        err0: message.response?.queries?.[0]?.error,
      })
    },
  )

  // Step 0: first SQL for query 1 arrives with query indicator
  expect(snapshots[0].step).toMatch(/query 1/i)
  expect(snapshots[0].html).toContain('Query 1')
  expect(snapshots[0].html).toContain('Sales by region')

  // Step 1: query_error marks query 1 as failed with error and failed SQL
  expect(snapshots[1].err0).toBe('no such column: bad_region')
  expect(snapshots[1].html).toContain('no such column: bad_region')
  expect(snapshots[1].html).toContain('SELECT bad_region FROM sales')

  // Step 2: second sql with same query_index replaces SQL and clears the error
  expect(snapshots[2].sql0).toBe('SELECT region, total FROM sales')
  expect(snapshots[2].err0).toBeNull()
  expect(snapshots[2].html).not.toContain('no such column: bad_region')
  expect(snapshots[2].html).not.toContain('SELECT bad_region FROM sales')

  // Step 5: second query arrives while streaming and indicator moves to query 2
  expect(snapshots[5].step).toMatch(/query 2/i)
  expect(snapshots[5].html).toContain('Query 1')
  expect(snapshots[5].html).toContain('Query 2')
  expect(snapshots[5].html).toContain('Top customer')
})

it('renders indexed tables and charts in their own blocks before done, even when queries arrive out of order', async () => {
  let message: ChatMessage = {
    id: 'stream-out-of-order',
    type: 'agent',
    content: '',
    isStreaming: true,
    timestamp: new Date(0),
  }
  const snapshots: string[] = []
  const keySnapshots: (string | null)[][] = []

  await consumeAskStream(
    ndjsonStream([
      { event: 'sql', query_index: 1, query_title: 'Top customer', sql: 'SELECT customer FROM orders' },
      { event: 'data', query_index: 1, columns: ['customer'], rows: [['Alice']] },
      { event: 'chart', query_index: 1, chart_type: 'table', chart_config: null, chart_title: null },
      { event: 'sql', query_index: 0, query_title: 'Regional sales', sql: 'SELECT region, total FROM sales' },
      { event: 'data', query_index: 0, columns: ['region', 'total'], rows: [['North', 500], ['South', 250]] },
      {
        event: 'chart',
        query_index: 0,
        chart_type: 'bar',
        chart_config: { x_key: 'region', y_keys: ['total'] },
        chart_title: 'Sales by region',
      },
    ]),
    (patch) => {
      message = { ...message, ...patch }
      expect(message.isStreaming).toBe(true)
      queryKeys.length = 0
      snapshots.push(renderChat([message]))
      keySnapshots.push(queryKeys.slice())
    },
  )

  expect(snapshots[0]).toContain('Running query 2')
  expect(snapshots[0]).toContain('Query 2</span>')
  expect(snapshots[0]).not.toContain('Query 1</span>')
  // React uses these keys to preserve the existing block's state on insertion.
  expect(keySnapshots[0]).toEqual(['1'])
  expect(keySnapshots[3]).toEqual(['0', '1'])
  expect(snapshots[1]).toContain('Raw data · 1 rows')
  expect(snapshots[2]).toContain('>Alice</td>')
  expect(snapshots[4]).toMatch(/Regional sales.*Raw data · 2 rows.*Query 2<\/span>.*Top customer.*>Alice<\/td>/)
  const [salesBlock, customerBlock] = snapshots[5].split('Query 2</span>')
  expect(salesBlock).toMatch(/Query 1<\/span>.*Regional sales.*data-chart-type="bar">Sales by region \(2\)/)
  expect(customerBlock).toContain('Top customer')
  expect(customerBlock).toContain('>Alice</td>')
  expect(customerBlock).not.toContain('data-testid="dynamic-chart"')
})

it('renders multi-query blocks from done.queries when a multi-query stream finishes', async () => {
  let message: ChatMessage = {
    id: 'stream-multi-done',
    type: 'agent',
    content: '',
    isStreaming: true,
    streamingStep: 'Planning query...',
    timestamp: new Date(0),
  }
  let finishedConversationId: string | undefined

  const doneQueries: QueryResult[] = [
    {
      title: 'Sales by region',
      sql: 'SELECT region, total FROM sales',
      columns: ['region', 'total'],
      rows: [['North', 500]],
      chart_type: 'bar',
      chart_config: { x_key: 'region', y_keys: ['total'] },
      chart_title: 'Regional Sales',
      status: 'ok',
      error: null,
    },
    {
      title: 'Top customer',
      sql: 'SELECT customer FROM orders LIMIT 1',
      columns: ['customer'],
      rows: [['Alice']],
      chart_type: null,
      chart_config: null,
      chart_title: null,
      status: 'ok',
      error: null,
    },
  ]

  await consumeAskStream(
    ndjsonStream([
      { event: 'sql', query_index: 0, query_title: 'Sales by region', sql: 'SELECT region, total FROM sales' },
      {
        event: 'data',
        query_index: 0,
        query_title: 'Sales by region',
        columns: ['region', 'total'],
        rows: [['North', 500]],
      },
      { event: 'sql', query_index: 1, query_title: 'Draft title', sql: 'SELECT customer FROM orders LIMIT 1' },
      {
        event: 'data',
        query_index: 1,
        query_title: 'Draft title',
        columns: ['customer'],
        rows: [['Alice']],
      },
      { event: 'summary_chunk', chunk: 'North leads regional sales and Alice tops orders.' },
      {
        event: 'done',
        question: 'Regional sales and top customer',
        sql: 'SELECT region, total FROM sales',
        columns: ['region', 'total'],
        rows: [['North', 500]],
        summary: 'North leads regional sales and Alice tops orders.',
        chart_type: 'bar',
        chart_config: { x_key: 'region', y_keys: ['total'] },
        chart_title: 'Regional Sales',
        queries: doneQueries,
        source: 'sqlite_default',
        llm_provider: 'openai',
        llm_model: 'gpt-4o-mini',
        conversation_id: 'conv-multi',
      },
    ]),
    (patch, convId) => {
      message = { ...message, ...patch }
      if (convId !== undefined) finishedConversationId = convId
    },
  )

  const finalHtml = renderChat([message])
  expect(finishedConversationId).toBe('conv-multi')
  expect(message.isStreaming).toBe(false)
  expect(message.streamingStep).toBeUndefined()
  expect(message.response?.queries).toEqual(doneQueries)

  const summaryPos = finalHtml.indexOf('North leads regional sales and Alice tops orders.')
  const q1Pos = finalHtml.indexOf('Sales by region')
  const q2Pos = finalHtml.indexOf('Top customer')
  expect(summaryPos).toBeGreaterThan(-1)
  expect(q1Pos).toBeGreaterThan(summaryPos)
  expect(q2Pos).toBeGreaterThan(q1Pos)
  expect(finalHtml).toContain('Query 1')
  expect(finalHtml).toContain('Regional Sales (1)')
  expect(finalHtml).toContain('Query 2')
  expect(finalHtml).toContain('Alice')
  expect(finalHtml).not.toContain('Draft title')
})

it('renders as a single-query response when done arrives without queries after indexed stream events', async () => {
  let message: ChatMessage = {
    id: 'stream-fallback',
    type: 'agent',
    content: '',
    isStreaming: true,
    streamingStep: 'Planning query...',
    timestamp: new Date(0),
  }
  const htmlSnapshots: string[] = []

  await consumeAskStream(
    ndjsonStream([
      { event: 'sql', query_index: 0, query_title: 'Temporary indexed query', sql: 'SELECT 1' },
      { event: 'data', query_index: 0, columns: ['n'], rows: [[1]] },
      {
        event: 'done',
        ...baseSingleResponse,
        conversation_id: 'conv-1',
      },
    ]),
    (patch) => {
      message = { ...message, ...patch }
      htmlSnapshots.push(renderChat([message]))
    },
  )

  // During streaming it showed the indexed block
  expect(htmlSnapshots[0]).toContain('Query 1')
  expect(htmlSnapshots[0]).toContain('Temporary indexed query')

  // After done without queries, it renders as a single-query response
  const finalHtml = htmlSnapshots[htmlSnapshots.length - 1]
  expect(message.isStreaming).toBe(false)
  expect(message.response?.queries).toBeUndefined()
  expect(finalHtml).toContain('Electronics leads total revenue.')
  expect(finalHtml).toContain('Revenue by Category (2)')
  expect(finalHtml).not.toContain('Query 1')
  expect(finalHtml).not.toContain('Temporary indexed query')
})

it('handles unindexed stream events the same as before', async () => {
  let message: ChatMessage = {
    id: 'stream-legacy',
    type: 'agent',
    content: '',
    isStreaming: true,
    streamingStep: 'Planning query...',
    timestamp: new Date(0),
  }

  await consumeAskStream(
    ndjsonStream([
      { event: 'sql', sql: baseSingleResponse.sql },
      { event: 'data', columns: baseSingleResponse.columns, rows: baseSingleResponse.rows },
      {
        event: 'chart',
        chart_type: baseSingleResponse.chart_type,
        chart_config: baseSingleResponse.chart_config,
        chart_title: baseSingleResponse.chart_title,
      },
      { event: 'summary_chunk', chunk: baseSingleResponse.summary },
      { event: 'done', ...baseSingleResponse, conversation_id: 'conv-legacy' },
    ]),
    (patch) => {
      message = { ...message, ...patch }
    },
  )

  const html = renderChat([message])
  expect(message.isStreaming).toBe(false)
  expect(message.response?.queries).toBeUndefined()
  expect(html).toContain('Electronics leads total revenue.')
  expect(html).toContain('Revenue by Category (2)')
  expect(html).not.toContain('Query 1')
})

it('pages through all the rows of an open raw data panel and shows exact values', () => {
  const rows = Array.from({ length: 120 }, (_, i) => [12345 + i, '2024-01-15', i === 0 ? null : 'ok'])
  const html = renderChat([
    {
      id: 'multi-long',
      type: 'agent',
      content: 'Every order.',
      response: {
        ...baseSingleResponse,
        queries: [
          {
            title: 'All orders',
            sql: 'SELECT id, created, note FROM orders',
            columns: ['id', 'created', 'note'],
            rows,
            chart_type: 'table',
            chart_config: null,
            chart_title: null,
            status: 'ok',
            error: null,
          },
        ],
      },
      timestamp: new Date(0),
    },
  ])

  expect(html).toContain('Raw data · 120 rows')
  expect(html).toContain('1–25 of 120')
  expect(html).toContain('1 / 5')
  expect(html).toContain('title="Sort by id"')
  expect(html).toContain('>12345</td>')
  expect(html).toContain('>2024-01-15</td>')
  expect(html).toContain('<span class="italic opacity-50">null</span>')
  expect(html).not.toContain('12.3K')
  expect(html).not.toContain('2.0K')
})

it('shows the exact number in a table used as a chart', () => {
  const html = renderToStaticMarkup(<TableComponent columns={['id', 'note']} rows={[[12345, null]]} />)

  expect(html).toContain(`>${(12345).toLocaleString()}</td>`)
  expect(html).toContain('>—</td>')
})

const TRUNCATION_NOTICE = 'there may be more. Ask for all rows to see the full result.'

const numberedRows = (count: number) => Array.from({ length: count }, (_, i) => [i + 1])

function renderResult(sql: string, rowCount: number, intent?: QueryPlan['intent']) {
  return renderChat([
    {
      id: 'limited',
      type: 'agent',
      content: 'Customers from Spain.',
      response: {
        ...baseSingleResponse,
        sql,
        columns: ['id'],
        rows: numberedRows(rowCount),
        chart_type: null,
        chart_config: null,
        plan: intent ? plan(intent) : undefined,
      },
      timestamp: new Date(0),
    },
  ])
}

const plan = (intent: QueryPlan['intent']): QueryPlan => ({
  intent,
  row_limit: 10,
  needs_chart: false,
  chart_hint: null,
  user_wants_extensive: false,
  reasoning: '',
})

it.each([
  'SELECT id FROM customers LIMIT 10',
  'SELECT id FROM customers LIMIT 10;',
  'select id from customers\nlimit 10 ;\n',
])('warns that there may be more rows when %j returns exactly the limit', (sql) => {
  expect(renderResult(sql, 10, 'listing')).toContain(`Showing the first 10 rows — ${TRUNCATION_NOTICE}`)
})

it('warns on a saved response that has no plan', () => {
  expect(renderResult('SELECT id FROM customers LIMIT 10', 10)).toContain(TRUNCATION_NOTICE)
})

it.each<[string, string, number, QueryPlan['intent']]>([
  ['fewer rows than the limit', 'SELECT id FROM customers LIMIT 10', 7, 'listing'],
  ['a ranking', 'SELECT id FROM customers LIMIT 10', 10, 'ranking'],
  ['a comparison', 'SELECT id FROM customers LIMIT 10', 10, 'comparison'],
  ['a limit only in a subquery', 'SELECT id FROM (SELECT id FROM customers LIMIT 10) AS c', 10, 'listing'],
  ['no limit', 'SELECT id FROM customers', 10, 'listing'],
  ['a single value', 'SELECT COUNT(*) FROM customers LIMIT 1', 1, 'metric'],
])('does not warn for %s', (_case, sql, rowCount, intent) => {
  expect(renderResult(sql, rowCount, intent)).not.toContain(TRUNCATION_NOTICE)
})

it('warns only in the trimmed block while streaming several queries and after done', async () => {
  let message: ChatMessage = {
    id: 'stream-limited',
    type: 'agent',
    content: '',
    isStreaming: true,
    timestamp: new Date(0),
  }
  const snapshots: string[] = []
  const query = (title: string, sql: string, rowCount: number): QueryResult => ({
    title,
    sql,
    columns: ['id'],
    rows: numberedRows(rowCount),
    chart_type: null,
    chart_config: null,
    chart_title: null,
    status: 'ok',
    error: null,
  })
  const queries = [
    query('Customers', 'SELECT id FROM customers LIMIT 10', 10),
    query('Orders', 'SELECT id FROM orders LIMIT 10', 7),
  ]

  await consumeAskStream(
    ndjsonStream([
      { event: 'plan', plan: plan('listing') },
      ...queries.flatMap(({ sql, columns, rows }, query_index) => [
        { event: 'sql', query_index, sql },
        { event: 'data', query_index, columns, rows },
      ]),
      { event: 'done', ...baseSingleResponse, plan: plan('listing'), queries, conversation_id: 'conv' },
    ]),
    (patch) => {
      message = { ...message, ...patch }
      snapshots.push(renderChat([message]))
    },
  )

  for (const html of snapshots.slice(-2)) {
    const [customers, orders] = html.split('Query 2</span>')
    expect(customers).toContain(TRUNCATION_NOTICE)
    expect(orders).not.toContain(TRUNCATION_NOTICE)
  }
})

it.each<[QueryPlan['intent'], boolean]>([
  ['listing', true],
  ['ranking', false],
])('uses the streamed %s plan to decide the notice of a single query', async (intent, warns) => {
  let message: ChatMessage = { id: 'stream-plan', type: 'agent', content: '', timestamp: new Date(0) }

  await consumeAskStream(
    ndjsonStream([
      { event: 'plan', plan: plan(intent) },
      { event: 'sql', sql: 'SELECT id FROM customers LIMIT 10' },
      { event: 'data', columns: ['id'], rows: numberedRows(10) },
    ]),
    (patch) => {
      message = { ...message, ...patch }
    },
  )

  expect(renderChat([message]).includes(TRUNCATION_NOTICE)).toBe(warns)
})

type Element = ReactElement<Record<string, any>> & { ref?: { current: unknown } | null } // eslint-disable-line @typescript-eslint/no-explicit-any

function findElement(node: unknown, matches: (element: Element) => boolean): Element | undefined {
  if (Array.isArray(node)) {
    for (const child of node) {
      const found = findElement(child, matches)
      if (found) return found
    }
    return undefined
  }
  if (!node || typeof node !== 'object' || !('props' in node)) return undefined
  const element = node as Element
  return matches(element) ? element : findElement(element.props.children, matches)
}

function mountChat(initial: ChatMessage[]) {
  hooks.slots = []
  const scrollIntoView = vi.fn()
  const focus = vi.fn()
  const scrollViewTo = vi.fn()
  const buttonNode = {}
  const document = { activeElement: null as unknown }
  vi.stubGlobal('document', document)
  // The view is 500px tall over 2000px of messages, so its end is at scrollTop 1500.
  const view = {
    scrollTop: 1500,
    scrollHeight: 2000,
    clientHeight: 500,
    scrollTo: scrollViewTo,
    getBoundingClientRect: () => ({ left: 0, right: 500 }),
    closest: () => null,
  }
  const content = {}
  const observed = new Set<unknown>()
  let resized = () => {}
  vi.stubGlobal('ResizeObserver', class {
    constructor(callback: () => void) { resized = callback }
    observe(target: unknown) { observed.add(target) }
    disconnect() {}
  })
  const window = new EventTarget()
  vi.stubGlobal('window', window)
  // A textarea moves its cursor to the end when code sets its value.
  let text = ''
  const box = {
    get value() { return text },
    set value(next: string) {
      text = next
      box.selectionStart = box.selectionEnd = next.length
    },
    selectionStart: 0,
    selectionEnd: 0,
    setSelectionRange(start: number, end: number) {
      box.selectionStart = start
      box.selectionEnd = end
    },
    // One line of 24px for each 20 characters.
    get scrollHeight() { return 24 * Math.max(1, Math.ceil(text.length / 20)) },
    style: { height: 'auto' },
  }
  vi.stubGlobal('getComputedStyle', (node: { overflowY?: string }) => ({ overflowY: node.overflowY ?? 'visible' }))
  let messages = initial
  let tree: unknown

  const paint = () => {
    Object.assign(hooks, { active: true, cursor: 0, effects: [] })
    try {
      tree = ChatInterface({
        messages,
        isLoading: false,
        isDeleting: false,
        onAsk: () => {},
        onStop: () => {},
        onNew: () => {},
        llmInfo: null,
        activeSourceName: 'Test',
        suggestions: [],
        onFetchSuggestions: async () => {},
      })
      const attach = (current: unknown, matches: (element: Element) => boolean) => {
        const element = findElement(tree, (element) => element.type === 'div' && Boolean(element.ref) && matches(element))
        if (element) element.ref!.current = current
      }
      attach(view, (element) => Boolean(element.props.onScroll))
      attach(content, (element) => !element.props.onScroll && Boolean(element.props.children))
      attach({ scrollIntoView }, (element) => !element.props.children)
      attach({ focus }, (element) => element.props.role === 'article')
      const button = findElement(tree, (element) => element.type === 'button' && Boolean(element.ref))
      if (button) button.ref!.current = buttonNode
      const textarea = findElement(tree, (element) => element.type === 'textarea')!
      textarea.ref!.current = box
      // As React does, only a value that differs is written.
      if (box.value !== textarea.props.value) box.value = textarea.props.value
      hooks.effects.forEach((effect) => effect())
    } finally {
      hooks.active = false
    }
  }

  // The second pass shows the state that the effects set, without running them again.
  const render = (next = messages) => {
    messages = next
    paint()
    paint()
  }

  const jumpButton = () => findElement(tree, (element) => element.props['aria-label'] === 'Jump to latest')

  // Runs a handler and renders again, as React does after an event that sets state.
  const fire = (handler: () => void) => {
    hooks.active = true
    handler()
    render()
  }

  const container = () => findElement(tree, (element) => Boolean(element.props.onScroll))!

  const scrollTo = (scrollTop: number) => {
    view.scrollTop = scrollTop
    fire(() => container().props.onScroll({ currentTarget: view }))
  }

  const resize = (size: Partial<typeof view>) => {
    Object.assign(view, size)
    fire(resized)
  }

  // A click on something inside the messages that matches only the given selector.
  const click = (selector: string) =>
    fire(() => container().props.onClickCapture({
      target: { closest: (asked: string) => (asked === selector ? {} : null) },
    }))

  const wheel = (deltaY: number, deltaX = 0, ctrlKey = false, target: object = view, shiftKey = false) =>
    fire(() => container().props.onWheel({ deltaY, deltaX, ctrlKey, shiftKey, target, currentTarget: view }))

  const press = (key: string, shiftKey = false, target: object = view) =>
    fire(() => container().props.onKeyDown({ key, shiftKey, target, currentTarget: view }))

  const touch = (from: [number, number], to: [number, number], target: object = view) => {
    const at = ([clientX, clientY]: [number, number]) => ({ touches: [{ clientX, clientY }], target, currentTarget: view })
    fire(() => container().props.onTouchStart(at(from)))
    fire(() => container().props.onTouchMove(at(to)))
  }

  // A press, a move and maybe a release, with the pointer or the mouse events of the view.
  const drag = (
    events: 'Pointer' | 'Mouse',
    down: object = {},
    move: object = {},
    release?: 'onPointerUp' | 'onPointerCancel' | 'onMouseUp',
  ) => {
    const event = {
      target: view, currentTarget: view, clientX: 495, clientY: 100, button: 0, buttons: 1,
      ...(events === 'Pointer' ? { pointerType: 'mouse' } : {}), ...down,
    }
    fire(() => container().props[`on${events}Down`](event))
    if (release) fire(() => container().props[release]({}))
    fire(() => container().props[`on${events}Move`]({ ...event, clientY: 80, ...move }))
  }

  // The message that gets the focus when the button goes away.
  const latest = () => findElement(tree, (element) => element.props.role === 'article' && Boolean(element.ref))
  const textarea = () => findElement(tree, (element) => element.type === 'textarea')

  const anchoring = () => !String(container().props.className).includes('[overflow-anchor:none]')

  const scrollbar = (fromY: number, toY: number) => {
    const pointer = { target: view, currentTarget: view, pointerType: 'mouse', clientX: 495, clientY: fromY, button: 0, buttons: 1 }
    fire(() => container().props.onPointerDown(pointer))
    fire(() => container().props.onPointerMove({ ...pointer, clientY: toY }))
    fire(() => container().props.onPointerUp({}))
  }

  const scrollbarDown = (button = 0) => fire(() => container().props.onPointerDown({
    target: view, currentTarget: view, pointerType: 'mouse', clientX: 495, clientY: 100, button,
  }))

  const focusButton = () => {
    document.activeElement = buttonNode
  }

  const composer = () => textarea()!.props.value as string

  const sendButton = () => findElement(tree, (element) => element.props['aria-label'] === 'Send message')!

  const type = (value: string, cursor = value.length) => {
    box.value = value
    box.setSelectionRange(cursor, cursor)
    fire(() => textarea()!.props.onChange({ target: box }))
  }

  const insert = (name: string) =>
    fire(() => window.dispatchEvent(new CustomEvent('insert-text', { detail: name })))

  const unmount = () => hooks.slots.forEach((slot) => (slot as { cleanup?: () => void } | null)?.cleanup?.())

  render()
  scrollTo(1500)
  scrollIntoView.mockClear()
  const jump = () => fire(jumpButton()!.props.onClick)
  return { render, scrollTo, resize, click, wheel, press, touch, scrollbar, scrollbarDown, drag, latest, textarea, anchoring, container, focusButton, scrollViewTo, scrollIntoView, focus, jumpButton, jump, view, content, observed, box, composer, sendButton, type, insert, unmount }
}

afterEach(() => {
  vi.unstubAllGlobals()
})

const chatMessage = (id: string, type: ChatMessage['type'], content = id): ChatMessage =>
  ({ id, type, content, timestamp: new Date(0) })
const question = chatMessage('q1', 'user')
const answer = (content: string) => [question, chatMessage('a1', 'agent', content)]

it('goes to the end when it opens with a conversation', () => {
  const { render, scrollIntoView } = mountChat([])

  render(answer('Saved'))

  expect(scrollIntoView).toHaveBeenCalledWith({ behavior: 'smooth' })
})

it.each([1500, 1490])('follows the answer while the view is at scrollTop %i', (scrollTop) => {
  const chat = mountChat(answer('One'))

  chat.scrollTo(scrollTop)
  chat.render(answer('One two'))

  expect(chat.scrollIntoView).toHaveBeenCalledWith({ behavior: 'smooth' })
  expect(chat.jumpButton()).toBeUndefined()
})

it('keeps the position of a person who went up, and offers a button to come back', () => {
  const chat = mountChat(answer('One'))

  chat.scrollTo(600)
  chat.render(answer('One two'))
  chat.render(answer('One two three'))

  expect(chat.scrollIntoView).not.toHaveBeenCalled()
  expect(chat.jumpButton()).toBeDefined()

  chat.jump()
  expect(chat.scrollIntoView).toHaveBeenCalledTimes(1)
  expect(chat.jumpButton()).toBeUndefined()

  chat.scrollTo(900) // halfway through the smooth scroll of the button
  chat.render(answer('One two three four'))
  expect(chat.scrollIntoView).toHaveBeenCalledTimes(2)
  expect(chat.jumpButton()).toBeUndefined()
})

it('follows again once the person scrolls back to the end', () => {
  const chat = mountChat(answer('One'))

  chat.scrollTo(600)
  chat.scrollTo(1500)
  chat.render(answer('One two'))

  expect(chat.scrollIntoView).toHaveBeenCalled()
  expect(chat.jumpButton()).toBeUndefined()
})

it.each([
  ['a new question is sent', [...answer('One'), chatMessage('q2', 'user')]],
  ['another conversation is opened', [chatMessage('q9', 'user'), chatMessage('a9', 'agent')]],
])('goes to the end when %s, even from further up', (_case, next) => {
  const chat = mountChat(answer('One'))

  chat.scrollTo(600)
  chat.render(next)

  expect(chat.scrollIntoView).toHaveBeenCalledWith({ behavior: 'smooth' })
  expect(chat.jumpButton()).toBeUndefined()
})

it('goes to the end when a question is sent, and keeps the position of a person who went up when it is stopped', () => {
  const chat = mountChat(answer('One'))
  const pending = { ...chatMessage('a2', 'agent', ''), isStreaming: true }
  const sent = [...answer('One'), chatMessage('q2', 'user')]

  chat.scrollTo(600)
  chat.render([...sent, pending])
  expect(chat.scrollIntoView).toHaveBeenCalledOnce()

  chat.wheel(-100)
  chat.scrollTo(400)
  chat.render([...sent, { ...pending, isStreaming: false, stopped: true }])
  expect(chat.scrollIntoView).toHaveBeenCalledOnce()
  expect(chat.jumpButton()).toBeDefined()
})

it('watches the size of the messages and of the room they have', () => {
  const chat = mountChat(answer('One'))

  expect(chat.observed).toEqual(new Set([chat.view, chat.content]))
})

it('marks the SQL and the raw data toggles as panels that open', () => {
  const html = renderChat([{ ...chatMessage('a1', 'agent'), response: baseSingleResponse }])

  expect(html.match(/<button[^>]*aria-expanded="false"[^>]*><span[^>]*>(SQL used|Raw data)/g)).toHaveLength(2)
})

it('offers the button when a panel opens below the end, and does not drag the person past it', () => {
  const chat = mountChat(answer('Done'))

  chat.click('[aria-expanded]')
  chat.resize({ scrollHeight: 2400 })
  expect(chat.jumpButton()).toBeDefined()

  chat.scrollTo(1700) // further down, but the end is now at 1900
  expect(chat.jumpButton()).toBeDefined()

  chat.render(answer('Done and more'))
  expect(chat.scrollIntoView).not.toHaveBeenCalled()
})

it('follows again when the panel is closed', () => {
  const chat = mountChat(answer('One'))

  chat.click('[aria-expanded]')
  chat.resize({ scrollHeight: 2400 })
  chat.click('[aria-expanded]')
  chat.resize({ scrollHeight: 2000 })
  expect(chat.jumpButton()).toBeUndefined()

  chat.render(answer('One two'))
  expect(chat.scrollIntoView).toHaveBeenCalled()
})

it('keeps following when the open panel leaves the end in view', () => {
  const chat = mountChat(answer('One'))

  chat.click('[aria-expanded]')
  chat.resize({ scrollTop: 0, scrollHeight: 450 })
  expect(chat.jumpButton()).toBeUndefined()

  chat.render(answer('One two'))
  expect(chat.scrollIntoView).toHaveBeenCalled()
})

it('keeps following after a click that opens nothing', () => {
  const chat = mountChat(answer('One'))

  chat.click('button')
  chat.render(answer('One two'))

  expect(chat.scrollIntoView).toHaveBeenCalled()
})

it('stays at the end when the composer grows or the window shrinks', () => {
  const chat = mountChat(answer('One'))

  chat.resize({ clientHeight: 400 })

  expect(chat.scrollIntoView).toHaveBeenCalledWith({ behavior: 'smooth' })
  expect(chat.jumpButton()).toBeUndefined()
})

it('does not move a person who went up when sizes change, until the end comes into view', () => {
  const chat = mountChat(answer('One'))

  chat.scrollTo(600)
  chat.resize({ clientHeight: 400 })
  expect(chat.scrollIntoView).not.toHaveBeenCalled()
  expect(chat.jumpButton()).toBeDefined()

  chat.resize({ clientHeight: 1400 })
  expect(chat.jumpButton()).toBeUndefined()
})

it('watches the messages that the first question brings to an empty conversation', () => {
  const chat = mountChat([])
  expect(chat.observed).not.toContain(chat.content)

  chat.render([question])

  expect(chat.observed).toContain(chat.content)
})

it('draws the button above the sticky header of a result table', () => {
  const level = (markup: string) => Number(/\bz-(\d+)\b/.exec(markup)?.[1] ?? 0)
  const table = renderToStaticMarkup(<TableComponent columns={['id']} rows={[[1]]} raw />)
  const chat = mountChat(answer('One'))

  chat.scrollTo(600)

  expect(level(chat.jumpButton()!.props.className)).toBeGreaterThan(level(table.match(/<thead[^>]*>/)![0]))
})

// The button was used and the smooth scroll is at 900px.
function goingDown() {
  const chat = mountChat(answer('One'))
  chat.scrollTo(600)
  chat.jump()
  chat.scrollTo(900)
  chat.scrollIntoView.mockClear()
  return chat
}

it.each<[string, (chat: ReturnType<typeof mountChat>) => void]>([
  ['the wheel', (chat) => chat.wheel(-40)],
  ['the up arrow', (chat) => chat.press('ArrowUp')],
  ['Page Up', (chat) => chat.press('PageUp')],
  ['Home', (chat) => chat.press('Home')],
  ['Shift and space', (chat) => chat.press(' ', true)],
])('leaves a person who goes up with %s during the smooth scroll, though the view moved down', (_case, goUp) => {
  const chat = goingDown()

  goUp(chat)
  chat.scrollTo(920)
  chat.render(answer('One two'))

  expect(chat.scrollIntoView).not.toHaveBeenCalled()
  expect(chat.jumpButton()).toBeDefined()
})

it.each<[string, (chat: ReturnType<typeof mountChat>) => void]>([
  ['a finger swipes the view up', (chat) => chat.touch([100, 100], [100, 140])],
  ['the scrollbar is dragged up', (chat) => chat.scrollbar(100, 80)],
  ['the scrollbar track scrolls up', (chat) => chat.scrollbarDown()],
])('leaves a person who goes up with %s during the smooth scroll, though the view moved down', (_case, goUp) => {
  const chat = mountChat(answer('One'))
  chat.scrollTo(600)
  chat.jump()
  chat.scrollTo(700)
  chat.view.scrollTop = 760
  chat.scrollIntoView.mockClear()

  goUp(chat)
  chat.scrollTo(720)
  chat.render(answer('One two'))

  expect(chat.scrollIntoView).not.toHaveBeenCalled()
  expect(chat.jumpButton()).toBeDefined()
})

it.each<[string, (chat: ReturnType<typeof mountChat>) => void]>([
  ['swipes the view down', (chat) => chat.touch([100, 140], [100, 100])],
  ['drags the scrollbar down', (chat) => chat.scrollbar(100, 120)],
])('keeps following a person who %s', (_case, act) => {
  const chat = goingDown()

  act(chat)
  chat.render(answer('One two'))

  expect(chat.scrollIntoView).toHaveBeenCalled()
})

it('keeps the browser from moving the view on its own only while it follows', () => {
  const chat = mountChat(answer('One'))
  expect(chat.anchoring()).toBe(false)

  // Whoever reads further up keeps their place while the text above changes.
  chat.scrollTo(600)
  expect(chat.anchoring()).toBe(true)

  chat.jump()
  expect(chat.anchoring()).toBe(false)
})

it.each([
  ['the end stays in place', 2000],
  ['the answer grows below', 2200],
])('leaves a person who goes up without a gesture after an update, when %s', (_case, scrollHeight) => {
  const chat = goingDown()

  chat.view.scrollHeight = scrollHeight
  chat.render(answer('One two'))
  chat.scrollIntoView.mockClear()
  chat.scrollTo(800)
  chat.render(answer('One two three'))

  expect(chat.scrollIntoView).not.toHaveBeenCalled()
  expect(chat.jumpButton()).toBeDefined()
})

it('compares a scroll with the position that a change of size left', () => {
  const chat = mountChat(answer('One'))

  chat.resize({ scrollTop: 1200, scrollHeight: 1700 })
  chat.scrollTo(1100)

  expect(chat.jumpButton()).toBeDefined()
})

it('restores the scroll that measuring the composer clamped from the end', () => {
  const chat = mountChat(answer('One'))
  const composer = {
    style: {} as Record<string, string>,
    get scrollHeight() {
      chat.view.scrollTop = 1460
      return 72
    },
  }

  chat.textarea()!.props.onInput({ currentTarget: composer })
  chat.render(answer('One two'))

  expect(chat.view.scrollTop).toBe(1500)
  expect(chat.scrollIntoView).toHaveBeenCalledWith({ behavior: 'smooth' })
})

it('offers the button after a short move up from the end without a recognised gesture', () => {
  const chat = mountChat(answer('One'))

  chat.scrollTo(1460)
  chat.render(answer('One two'))

  expect(chat.scrollIntoView).not.toHaveBeenCalled()
  expect(chat.jumpButton()).toBeDefined()
})

it('keeps following on the scroll reported after a new line of the composer was measured', () => {
  const chat = mountChat(answer('One'))
  chat.scrollTo(1500)
  const composer = {
    style: {} as Record<string, string>,
    get scrollHeight() {
      chat.view.scrollTop = 1460
      return 72
    },
  }

  chat.textarea()!.props.onInput({ currentTarget: composer })
  chat.view.clientHeight = 460 // the taller composer leaves less room for the messages
  chat.scrollTo(chat.view.scrollTop)
  chat.render(answer('One two'))

  expect(chat.scrollIntoView).toHaveBeenCalled()
  expect(chat.jumpButton()).toBeUndefined()
})

// A node inside a box of a message that is this far down, by default one with its own scroll.
const inside = (chat: ReturnType<typeof mountChat>, scrollTop: number, box: object = {}) => ({
  scrollTop: 0,
  parentElement: { scrollTop, scrollHeight: 900, clientHeight: 384, overflowY: 'auto', parentElement: chat.view, ...box },
  closest: () => null,
})

const gestures: [string, (chat: ReturnType<typeof mountChat>, target: object) => void][] = [
  ['the wheel', (chat, target) => chat.wheel(-40, 0, false, target)],
  ['a key', (chat, target) => chat.press('ArrowUp', false, target)],
  ['a finger', (chat, target) => chat.touch([100, 100], [100, 140], target)],
]

it.each(gestures)('keeps following when %s moves a scrolled table inside the chat', (_case, goUp) => {
  const chat = goingDown()

  goUp(chat, inside(chat, 40))
  chat.render(answer('One two'))

  expect(chat.scrollIntoView).toHaveBeenCalled()
})

it('keeps following while one wheel gesture takes a table down and back to its top', () => {
  const chat = goingDown()
  const target = inside(chat, 0)

  chat.wheel(40, 0, false, target)
  target.parentElement.scrollTop = 40
  chat.wheel(-40, 0, false, target)
  target.parentElement.scrollTop = 0
  chat.wheel(-40, 0, false, target)
  chat.render(answer('One two'))

  expect(chat.scrollIntoView).toHaveBeenCalled()
})

it('keeps following when the wheel moves a scrolled table with overflow-y scroll', () => {
  const chat = goingDown()

  chat.wheel(-40, 0, false, inside(chat, 40, { overflowY: 'scroll' }))
  chat.render(answer('One two'))

  expect(chat.scrollIntoView).toHaveBeenCalled()
})

it('stops following when a finger drags up in short steps', () => {
  const chat = goingDown()
  const at = (clientY: number) => ({
    touches: [{ clientX: 100, clientY }],
    target: chat.view,
    currentTarget: chat.view,
  })

  chat.container().props.onTouchStart(at(100))
  for (const clientY of [104, 108, 112, 116]) {
    chat.container().props.onTouchMove(at(clientY))
  }
  chat.scrollTo(920)
  chat.render(answer('One two'))

  expect(chat.scrollIntoView).not.toHaveBeenCalled()
  expect(chat.jumpButton()).toBeDefined()
})

it('keeps following while one finger takes a table down and back to its top', () => {
  const chat = goingDown()
  const target = inside(chat, 0)
  const at = (clientY: number) => ({ touches: [{ clientX: 100, clientY }], target, currentTarget: chat.view })

  chat.container().props.onTouchStart(at(200))
  chat.container().props.onTouchMove(at(160))
  target.parentElement.scrollTop = 40
  target.parentElement.scrollTop = 0
  chat.container().props.onTouchMove(at(220))
  chat.render(answer('One two'))

  expect(chat.scrollIntoView).toHaveBeenCalled()
})

// The browser passes these on to the chat, and its scroll is what tells.
it.each([gestures[0], gestures[2]])('stops following when %s at the top of a table moves the chat', (_case, goUp) => {
  const chat = goingDown()

  goUp(chat, inside(chat, 0))
  chat.scrollTo(860)
  chat.render(answer('One two'))

  expect(chat.scrollIntoView).not.toHaveBeenCalled()
})

it('stops following when a key starts in a table that is at its top', () => {
  const chat = goingDown()

  chat.press('ArrowUp', false, inside(chat, 0))
  chat.render(answer('One two'))

  expect(chat.scrollIntoView).not.toHaveBeenCalled()
})

it.each<[string, object]>([
  ['a table that only scrolls sideways', { scrollHeight: 384 }],
  ['a box that overflows without a scroll', { overflowY: 'visible' }],
])('stops following when the wheel goes up over %s', (_case, box) => {
  const chat = goingDown()

  chat.wheel(-40, 0, false, inside(chat, 0, box))
  chat.render(answer('One two'))

  expect(chat.scrollIntoView).not.toHaveBeenCalled()
})

it('keeps following a person who presses Shift and space on a button', () => {
  const chat = goingDown()

  chat.press(' ', true, { scrollTop: 0, parentElement: chat.view, closest: (asked: string) => (asked === 'button' ? {} : null) })
  chat.render(answer('One two'))

  expect(chat.scrollIntoView).toHaveBeenCalled()
})

it.each(['ArrowUp', 'PageUp', 'Home'])('stops following when %s is pressed on a button', (key) => {
  const chat = goingDown()

  chat.press(key, false, { scrollTop: 0, parentElement: chat.view, closest: (asked: string) => (asked === 'button' ? {} : null) })
  chat.scrollTo(920)
  chat.render(answer('One two'))

  expect(chat.scrollIntoView).not.toHaveBeenCalled()
  expect(chat.jumpButton()).toBeDefined()
})

it.each<[string, [number, number]]>([
  ['taps, with the finger sliding a few pixels', [100, 109]],
  ['swipes mostly sideways', [160, 120]],
])('keeps following a person who %s', (_case, to) => {
  const chat = goingDown()

  chat.touch([100, 100], to)
  chat.render(answer('One two'))

  expect(chat.scrollIntoView).toHaveBeenCalled()
})

it.each<[string, (chat: ReturnType<typeof mountChat>) => void]>([
  ['a finger', (chat) => chat.touch([100, 100], [100, 140])],
  ['the scrollbar', (chat) => chat.drag('Pointer')],
])('keeps following when %s moves up and there is nothing above', (_case, act) => {
  const chat = mountChat(answer('One'))
  chat.resize({ scrollTop: 0, scrollHeight: 500 })
  chat.scrollIntoView.mockClear()

  act(chat)
  chat.render(answer('One two'))

  expect(chat.scrollIntoView).toHaveBeenCalled()
})

it('stops following when the scrollbar is dragged up with mouse events', () => {
  const chat = goingDown()

  chat.drag('Mouse')
  chat.render(answer('One two'))

  expect(chat.scrollIntoView).not.toHaveBeenCalled()
})

it.each<[string, (chat: ReturnType<typeof mountChat>) => void]>([
  ['presses with a finger on the strip of the scrollbar', (chat) => chat.drag('Pointer', { pointerType: 'touch' })],
  ['drags from something inside the view', (chat) => chat.drag('Pointer', { target: {} })],
  ['drags from left of the last 24px', (chat) => chat.drag('Pointer', { clientX: 475 })],
  // The context menu can keep the release, and a scroll can come before any move.
  ['right clicks on the strip', (chat) => { chat.scrollbarDown(2); chat.scrollTo(920) }],
  ['moves over the chat after releasing outside', (chat) => chat.drag('Pointer', {}, { buttons: 0 })],
  ['moves the mouse after releasing outside', (chat) => chat.drag('Mouse', {}, { buttons: 0 })],
  ['moves after the pointer is released', (chat) => chat.drag('Pointer', {}, {}, 'onPointerUp')],
  ['moves after the pointer is cancelled', (chat) => chat.drag('Pointer', {}, {}, 'onPointerCancel')],
  ['moves after the mouse is released', (chat) => chat.drag('Mouse', {}, {}, 'onMouseUp')],
])('keeps following a person who %s', (_case, act) => {
  const chat = goingDown()

  act(chat)
  chat.render(answer('One two'))

  expect(chat.scrollIntoView).toHaveBeenCalled()
})

it.each<[string, (chat: ReturnType<typeof mountChat>) => void]>([
  ['Jump to latest', (chat) => chat.jump()],
  ['a new question', (chat) => chat.render([...answer('One'), chatMessage('q2', 'user')])],
])('forgets a press on the scrollbar that was never released, on %s', (_case, start) => {
  const chat = mountChat(answer('One'))
  chat.scrollTo(600)
  chat.scrollbarDown()

  start(chat)
  chat.scrollTo(900)

  expect(chat.jumpButton()).toBeUndefined()
})

it('forgets a scrollbar press released outside before the next scroll', () => {
  const chat = goingDown()

  chat.drag('Pointer', {}, { buttons: 0 })
  chat.scrollTo(920)
  chat.render(answer('One two'))

  expect(chat.scrollIntoView).toHaveBeenCalled()
  expect(chat.jumpButton()).toBeUndefined()
})

it.each<[string, (chat: ReturnType<typeof mountChat>) => void]>([
  ['wheels down', (chat) => chat.wheel(40)],
  ['swipes sideways', (chat) => chat.wheel(-2, 40)],
  ['scrolls sideways with Shift and the wheel', (chat) => chat.wheel(-40, 0, false, chat.view, true)],
  ['zooms with the wheel', (chat) => chat.wheel(-40, 0, true)],
  ['presses the down arrow', (chat) => chat.press('ArrowDown')],
  ['presses space', (chat) => chat.press(' ')],
])('keeps following a person who %s', (_case, act) => {
  const chat = goingDown()

  act(chat)
  chat.render(answer('One two'))

  expect(chat.scrollIntoView).toHaveBeenCalled()
})

it('keeps following when there is nothing above to go to', () => {
  const chat = mountChat(answer('One'))

  chat.resize({ scrollTop: 0, scrollHeight: 500 })
  chat.scrollIntoView.mockClear()
  chat.wheel(-40)
  chat.render(answer('One two'))

  expect(chat.scrollIntoView).toHaveBeenCalled()
})

it('keeps following when a wider window pulls the view up during the smooth scroll', () => {
  const chat = goingDown()

  chat.resize({ scrollHeight: 2600 })
  chat.view.scrollHeight = 1700
  chat.scrollTo(800)

  expect(chat.jumpButton()).toBeUndefined()
})

it('stops the smooth scroll where it is when a panel is opened', () => {
  const chat = goingDown()

  chat.click('[aria-expanded]')

  expect(chat.scrollViewTo).toHaveBeenCalledWith({ top: 900, behavior: 'instant' })
})

it('moves the focus to the latest message, as the button that had it goes away', () => {
  const chat = mountChat(answer('One'))
  expect(chat.latest()?.key).toBe('a1')

  chat.scrollTo(600)
  chat.jump()

  expect(chat.focus).toHaveBeenCalledWith({ preventScroll: true })
  expect(renderChat(answer('One'))).toMatch(/<div role="article" tabindex="-1"><div class="flex gap-3">.*One/)
})

it.each<[string, (chat: ReturnType<typeof mountChat>) => void]>([
  ['the window shows the rest', (chat) => chat.resize({ clientHeight: 1400 })],
  ['the person scrolls to the end', (chat) => chat.scrollTo(1500)],
  ['another conversation opens', (chat) => chat.render([chatMessage('q9', 'user')])],
])('keeps the focus in the conversation when %s and the focused button goes away', (_case, act) => {
  const chat = mountChat(answer('One'))
  chat.scrollTo(600)
  chat.focusButton()

  act(chat)

  expect(chat.jumpButton()).toBeUndefined()
  expect(chat.focus).toHaveBeenCalledWith({ preventScroll: true })
})

it('does not take the focus from elsewhere when the button goes away', () => {
  const chat = mountChat(answer('One'))
  chat.scrollTo(600)

  chat.scrollTo(1500)

  expect(chat.focus).not.toHaveBeenCalled()
})

it('writes the clicked column into the empty composer and enables Send', () => {
  const chat = mountChat(answer('One'))
  expect(chat.sendButton().props.disabled).toBe(true)

  chat.insert('total_amount')

  expect(chat.composer()).toBe('total_amount')
  expect(chat.sendButton().props.disabled).toBe(false)
})

it.each<[string, string, number, string]>([
  ['at the end', 'Sum of', 6, 'Sum of total_amount'],
  ['after a space that is already there', 'Sum of ', 7, 'Sum of total_amount'],
  ['between two words', 'Sum of by month', 6, 'Sum of total_amount by month'],
  ['before the text', 'by month', 0, 'total_amount by month'],
  ['after a line break', 'Sum of\n', 7, 'Sum of\ntotal_amount'],
])('inserts the column at the cursor, %s', (_case, written, cursor, expected) => {
  const chat = mountChat(answer('One'))
  chat.type(written, cursor)

  chat.insert('total_amount')

  expect(chat.composer()).toBe(expected)
})

it('leaves the cursor after the inserted column, so the next one follows it', () => {
  const chat = mountChat(answer('One'))
  chat.type('Compare by month', 7)

  chat.insert('total_amount')
  chat.insert('tax')

  expect(chat.composer()).toBe('Compare total_amount tax by month')
})

it('does not delete the selected text', () => {
  const chat = mountChat(answer('One'))
  chat.type('Sum of sales')
  chat.box.setSelectionRange(7, 12)

  chat.insert('total_amount')

  expect(chat.composer()).toBe('Sum of sales total_amount')
})

it('fits the composer height to the inserted text', () => {
  const chat = mountChat(answer('One'))
  chat.type('Show the monthly sum of')

  chat.insert('total_amount')

  expect(chat.box.style.height).toBe('48px')
})

it('keeps the scroll of the messages when an inserted column is measured', () => {
  const chat = mountChat(answer('One'))
  Object.defineProperty(chat.box, 'scrollHeight', {
    get: () => {
      chat.view.scrollTop = 1460
      return 72
    },
  })

  chat.insert('total_amount')

  expect(chat.view.scrollTop).toBe(1500)
})

it('stops listening for columns when the chat goes away', () => {
  const chat = mountChat(answer('One'))
  chat.insert('total_amount')
  chat.unmount()

  chat.insert('tax')

  expect(chat.composer()).toBe('total_amount')
})

it('replaces Send with Stop and keeps the draft until the next submission', () => {
  const ask = vi.fn()
  const stop = vi.fn()
  const enter = { key: 'Enter', preventDefault: vi.fn() }
  const message: ChatMessage = { id: 'a', type: 'agent', content: 'Partial', timestamp: new Date(), isStreaming: true, response: baseSingleResponse }
  // A click captured here works even on a disabled button, so check the attribute too.
  const enabledStop = /<button(?![^>]*disabled="")[^>]*>Stop<\/button>/
  composer.draft = ''
  expect(renderChat([message], [], true, ask, stop)).toMatch(enabledStop)
  composer.draft = 'Next question'
  const busy = renderChat([message], [], true, ask, stop)
  expect(busy).toMatch(enabledStop)
  expect(busy).not.toMatch(/<button[^>]*disabled=""[^>]*title="New conversation"/)
  expect(busy).not.toContain('Send message')
  expect(busy).not.toContain('Analyzing query...')
  expect(busy).not.toContain('Still answering in another conversation.')
  composer.keyDown!(enter)
  expect(ask).not.toHaveBeenCalled()
  clicks.get('Stop')!()
  expect(stop).toHaveBeenCalledOnce()

  const idle = renderChat([{ ...message, isStreaming: false, stopped: true }], [], false, ask, stop)
  expect(idle).toContain('Partial')
  expect(idle).toContain('SQL used')
  expect(idle).toContain('Raw data · 2 rows')
  expect(idle).toContain('Response stopped and not saved.')
  expect(idle).not.toContain('animate-spin')
  expect(idle).toContain('Send message')
  expect(idle).toContain('Next question')
  composer.keyDown!(enter)
  expect(ask).toHaveBeenCalledWith('Next question')
})

it('offers Stop and keeps the draft while another conversation is being answered', () => {
  const ask = vi.fn()
  const stop = vi.fn()
  composer.draft = 'Next question'
  const html = renderChat([chatMessage('a1', 'agent')], [], true, ask, stop)
  expect(html).toContain('Still answering in another conversation.')
  expect(html).toMatch(/<button(?![^>]*disabled="")[^>]*>Stop<\/button>/)
  composer.keyDown!({ key: 'Enter', preventDefault: vi.fn() })
  expect(ask).not.toHaveBeenCalled()
  expect(composer.draft).toBe('Next question')
  clicks.get('Stop')!()
  expect(stop).toHaveBeenCalledOnce()
})

it('keeps the draft and says why while its conversation is being deleted', () => {
  const ask = vi.fn()
  composer.draft = 'Next question'
  const html = renderChat([], [], false, ask, vi.fn(), true)
  expect(html).toContain('Deleting this conversation...')
  expect(html).not.toContain('>Stop</button>')
  expect(html).toMatch(/<button[^>]*disabled=""[^>]*title="Send"/)
  composer.keyDown!({ key: 'Enter', preventDefault: vi.fn() })
  expect(ask).not.toHaveBeenCalled()
  expect(composer.draft).toBe('Next question')
})
