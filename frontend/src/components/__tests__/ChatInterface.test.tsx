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
      if (!hooks.active) return react.useState(initial)
      const index = slot(() => (typeof initial === 'function' ? initial() : initial))
      return [hooks.slots[index], (next: unknown) => {
        hooks.slots[index] = typeof next === 'function' ? next(hooks.slots[index]) : next
      }]
    },
    useRef: (initial: unknown) =>
      hooks.active ? hooks.slots[slot(() => ({ current: initial }))] : react.useRef(initial),
    useEffect: (effect: () => void, deps?: unknown[]) => {
      if (!hooks.active) return react.useEffect(effect, deps)
      const index = slot<{ deps?: unknown[] }>(() => ({}))
      const last = hooks.slots[index] as { deps?: unknown[] }
      if (!deps || !last.deps || deps.some((dep, i) => !Object.is(dep, last.deps![i]))) hooks.effects.push(effect)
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
      const element = runtime.jsxDEV(...args)
      if (element.props.query?.query_index !== undefined) queryKeys.push(element.key)
      const props = args[1] as { onClick?: () => void; 'aria-label'?: string }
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

function renderChat(messages: ChatMessage[], suggestions: string[] = []) {
  return renderToStaticMarkup(
    <ChatInterface
      messages={messages}
      isLoading={false}
      onAsk={() => {}}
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
  }
  const content = {}
  const observed = new Set<unknown>()
  let resized = () => {}
  vi.stubGlobal('ResizeObserver', class {
    constructor(callback: () => void) { resized = callback }
    observe(target: unknown) { observed.add(target) }
    disconnect() {}
  })
  let messages = initial
  let tree: unknown

  const paint = () => {
    Object.assign(hooks, { active: true, cursor: 0, effects: [] })
    try {
      tree = ChatInterface({
        messages,
        isLoading: false,
        onAsk: () => {},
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

  const wheel = (deltaY: number, deltaX = 0, ctrlKey = false) =>
    fire(() => container().props.onWheel({ deltaY, deltaX, ctrlKey, currentTarget: view }))

  const press = (key: string, shiftKey = false) =>
    fire(() => container().props.onKeyDown({ key, shiftKey, currentTarget: view }))

  const touch = (from: [number, number], to: [number, number]) => {
    fire(() => container().props.onTouchStart({ touches: [{ clientX: from[0], clientY: from[1] }], currentTarget: view }))
    fire(() => container().props.onTouchMove({ touches: [{ clientX: to[0], clientY: to[1] }], currentTarget: view }))
  }

  const scrollbar = (fromY: number, toY: number) => {
    const pointer = { target: view, currentTarget: view, pointerType: 'mouse', clientX: 495, clientY: fromY }
    fire(() => container().props.onPointerDown(pointer))
    fire(() => container().props.onPointerMove({ ...pointer, clientY: toY }))
    fire(() => container().props.onPointerUp({}))
  }

  const scrollbarDown = () => fire(() => container().props.onPointerDown({
    target: view, currentTarget: view, pointerType: 'mouse', clientX: 495, clientY: 100,
  }))

  const focusButton = () => {
    document.activeElement = buttonNode
  }

  render()
  scrollTo(1500)
  scrollIntoView.mockClear()
  const jump = () => fire(jumpButton()!.props.onClick)
  return { render, scrollTo, resize, click, wheel, press, touch, scrollbar, scrollbarDown, focusButton, scrollViewTo, scrollIntoView, focus, jumpButton, jump, view, content, observed }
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

it.each([
  ['the end stays in place', 2000],
  ['the answer grows below', 2200],
])('keeps following when the response pulls the view up and %s during the smooth scroll', (_case, scrollHeight) => {
  const chat = goingDown()

  chat.view.scrollHeight = scrollHeight
  chat.render(answer('One two'))
  chat.scrollIntoView.mockClear()
  chat.scrollTo(800)
  expect(chat.jumpButton()).toBeUndefined()

  chat.render(answer('One two three'))
  expect(chat.scrollIntoView).toHaveBeenCalled()
})

it.each<[string, (chat: ReturnType<typeof mountChat>) => void]>([
  ['wheels down', (chat) => chat.wheel(40)],
  ['swipes sideways', (chat) => chat.wheel(-2, 40)],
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
