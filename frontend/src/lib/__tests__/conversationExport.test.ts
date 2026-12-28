import { describe, expect, it } from 'vitest'
import { buildConversationMarkdown } from '@/lib/conversationExport'
import type { AgentResponse, ChatMessage, QueryResult } from '@/hooks/useDatagentra'

const baseResponse: AgentResponse = {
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

function agent(content: string, response: AgentResponse): ChatMessage {
  return { id: 'a', type: 'agent', content, response, timestamp: new Date(0) }
}

function okQuery(title: string, sql: string, columns: string[], rows: (string | number | null)[][]): QueryResult {
  return {
    title,
    sql,
    columns,
    rows,
    chart_type: null,
    chart_config: null,
    chart_title: null,
    status: 'ok',
    error: null,
  }
}

describe('buildConversationMarkdown', () => {
  it('exports a response without queries exactly as before: SQL block, summary and table', () => {
    const md = buildConversationMarkdown([agent(baseResponse.summary, baseResponse)], 'My Conversation')

    const sqlPos = md.indexOf('```sql')
    const summaryPos = md.indexOf('Electronics leads total revenue.')
    const tablePos = md.indexOf('| category | revenue |')

    expect(sqlPos).toBeGreaterThan(-1)
    expect(summaryPos).toBeGreaterThan(sqlPos)
    expect(tablePos).toBeGreaterThan(summaryPos)
    expect(md).toContain('SELECT category, revenue FROM sales')
    expect(md).toContain('| Electronics | 1200 |')
    expect(md).toContain('| Books | 450 |')
    expect(md).not.toContain('### ')
  })

  it('exports multi-query responses with the summary first and each query with its title, SQL and table', () => {
    const queries: QueryResult[] = [
      okQuery('Revenue by category', 'SELECT category, revenue FROM sales', ['category', 'revenue'], [
        ['Electronics', 1200],
        ['Books', 450],
      ]),
      okQuery('Recent orders listing', 'SELECT id, customer FROM orders LIMIT 3', ['id', 'customer'], [
        [1, 'Alice'],
        [2, 'Bob'],
        [3, 'Carol'],
      ]),
    ]
    const response: AgentResponse = {
      ...baseResponse,
      sql: 'SELECT top_level FROM duplicated',
      columns: ['top_level'],
      rows: [['dup']],
      summary: 'Combined overview of revenue and orders.',
      queries,
    }

    const md = buildConversationMarkdown([agent(response.summary, response)], 'My Conversation')

    const summaryPos = md.indexOf('Combined overview of revenue and orders.')
    const q1Pos = md.indexOf('### Revenue by category')
    const q2Pos = md.indexOf('### Recent orders listing')

    expect(summaryPos).toBeGreaterThan(-1)
    expect(q1Pos).toBeGreaterThan(summaryPos)
    expect(q2Pos).toBeGreaterThan(q1Pos)

    // The top-level fallback fields must not duplicate the first query
    expect(md).not.toContain('SELECT top_level FROM duplicated')
    expect(md).not.toContain('| top_level |')
    expect(md.split('SELECT category, revenue FROM sales').length - 1).toBe(1)

    expect(md).toContain('| Electronics | 1200 |')
    expect(md).toContain('| 1 | Alice |')
    expect(md).toContain('| 3 | Carol |')
  })

  it('caps each query table at 10 rows like the single-response export', () => {
    const rows = Array.from({ length: 12 }, (_, i) => [`Row ${i + 1}`, i + 1])
    const response: AgentResponse = {
      ...baseResponse,
      sql: 'SELECT name, n FROM big',
      columns: ['name', 'n'],
      rows,
      summary: 'Big listing.',
      queries: [okQuery('Big listing', 'SELECT name, n FROM big', ['name', 'n'], rows)],
    }

    const md = buildConversationMarkdown([agent(response.summary, response)], 'My Conversation')

    expect(md).toContain('| Row 10 | 10 |')
    expect(md).not.toContain('| Row 11 | 11 |')
    expect(md).toContain('_... and 2 more rows_')
  })

  it('shows the error instead of the table for failed queries without hiding sibling queries', () => {
    const queries: QueryResult[] = [
      {
        title: 'Broken inventory query',
        sql: 'SELECT missing_col FROM inventory',
        columns: ['missing_col'],
        rows: [['should-not-appear']],
        chart_type: null,
        chart_config: null,
        chart_title: null,
        status: 'error',
        error: 'no such column: missing_col',
      },
      okQuery('Active customers', 'SELECT name, spend FROM customers', ['name', 'spend'], [['Acme', 900]]),
    ]
    const response: AgentResponse = {
      ...baseResponse,
      sql: 'SELECT name, spend FROM customers',
      columns: ['name', 'spend'],
      rows: [['Acme', 900]],
      summary: 'Inventory failed, showing active customers.',
      queries,
    }

    const md = buildConversationMarkdown([agent(response.summary, response)], 'My Conversation')

    expect(md).toContain('### Broken inventory query')
    expect(md).toContain('SELECT missing_col FROM inventory')
    expect(md).toContain('> **Query failed:** no such column: missing_col')
    // The failed query shows its error instead of its table
    expect(md).not.toContain('| missing_col |')
    expect(md).not.toContain('should-not-appear')

    expect(md).toContain('### Active customers')
    expect(md).toContain('| name | spend |')
    expect(md).toContain('| Acme | 900 |')
  })
})
