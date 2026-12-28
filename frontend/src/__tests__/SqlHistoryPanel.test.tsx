import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it, vi } from 'vitest'
import { SqlHistoryPanel } from '@/App'
import type { AgentResponse, ChatMessage, QueryResult } from '@/hooks/useDatagentra'

vi.mock('@/lib/logger', () => ({
  logger: {
    debug: vi.fn(),
    info: vi.fn(),
    warn: vi.fn(),
    error: vi.fn(),
  },
}))
vi.mock('@/components/charts/DynamicChart', () => ({
  DynamicChart: () => null,
}))
vi.mock('@/components/SyntaxHighlighter', () => ({
  SyntaxHighlighter: ({ code }: { code: string }) => <pre>{code}</pre>,
}))

const baseResponse: AgentResponse = {
  question: 'Top categories',
  sql: 'SELECT category, revenue FROM sales',
  columns: ['category', 'revenue'],
  rows: [['Electronics', 1200]],
  summary: 'Electronics leads total revenue.',
  chart_type: null,
  chart_config: null,
  chart_title: null,
  source: 'sqlite_default',
  llm_provider: 'openai',
  llm_model: 'gpt-4o-mini',
}

function agent(response: AgentResponse): ChatMessage {
  return { id: 'a', type: 'agent', content: response.summary, response, timestamp: new Date(0) }
}

function okQuery(title: string, sql: string): QueryResult {
  return {
    title,
    sql,
    columns: [],
    rows: [],
    chart_type: null,
    chart_config: null,
    chart_title: null,
    status: 'ok',
    error: null,
  }
}

function renderPanel(messages: ChatMessage[]) {
  return renderToStaticMarkup(<SqlHistoryPanel messages={messages} />)
}

it('shows one entry per query, in order, with continuous numbering across the conversation', () => {
  const html = renderPanel([
    agent({
      ...baseResponse,
      queries: [
        okQuery('Revenue by category', 'SELECT category FROM sales'),
        okQuery('Recent orders listing', 'SELECT id FROM orders'),
      ],
    }),
    agent({ ...baseResponse, sql: 'SELECT name FROM customers' }),
  ])

  expect(html).toContain('Query 1')
  expect(html).toContain('Query 2')
  expect(html).toContain('Query 3')

  const q1Pos = html.indexOf('Revenue by category')
  const q2Pos = html.indexOf('Recent orders listing')
  const q3Pos = html.indexOf('SELECT name FROM customers')
  expect(q1Pos).toBeGreaterThan(-1)
  expect(q2Pos).toBeGreaterThan(q1Pos)
  expect(q3Pos).toBeGreaterThan(q2Pos)

  expect(html).toContain('SELECT category FROM sales')
  expect(html).toContain('SELECT id FROM orders')
  expect(html).not.toContain('Failed')
  // Copy works on every entry
  expect((html.match(/aria-label="Copy SQL"/g) ?? []).length).toBe(3)
})

it('renders a response without queries as a single entry, exactly as before', () => {
  const html = renderPanel([agent(baseResponse)])

  expect(html).toContain('Query 1')
  expect(html).toContain('SELECT category, revenue FROM sales')
  expect(html).not.toContain('Failed')
  expect((html.match(/aria-label="Copy SQL"/g) ?? []).length).toBe(1)
})

it('marks failed queries as failed and still shows their title, SQL and copy button', () => {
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
    okQuery('Active customers', 'SELECT name, spend FROM customers'),
  ]
  const html = renderPanel([agent({ ...baseResponse, queries })])

  expect(html).toContain('Query 1')
  expect(html).toContain('Broken inventory query')
  expect(html).toContain('SELECT missing_col FROM inventory')
  expect((html.match(/>Failed</g) ?? []).length).toBe(1)

  expect(html).toContain('Query 2')
  expect(html).toContain('Active customers')
  expect(html).toContain('SELECT name, spend FROM customers')
  expect((html.match(/aria-label="Copy SQL"/g) ?? []).length).toBe(2)
})

it('shows the empty state when there is no SQL in the conversation', () => {
  const html = renderPanel([agent({ ...baseResponse, sql: '' })])

  expect(html).toContain('No SQL queries yet in this conversation.')
})
