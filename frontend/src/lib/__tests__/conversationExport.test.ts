import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import ReactMarkdown from 'react-markdown'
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

describe('images in the exported Markdown', () => {
  const image = '![x](https://example.invalid/a.png?d=Alice)'
  const render = (md: string) => renderToStaticMarkup(createElement(ReactMarkdown, null, md))
  const exported = (summary: string, response: Partial<AgentResponse> = {}) =>
    buildConversationMarkdown([agent(summary, { ...baseResponse, ...response })], 'My Conversation')

  it.each([
    ['inline', image],
    ['reference', '![x][pic]\n\n[pic]: https://example.invalid/a.png'],
    ['after an escaped mark', `\\${image}`],
    ['after an escaped backslash', `\\\\${image}`],
  ])('does not form an %s image in the summary', (_, summary) => {
    expect(render(summary + '\n\n' + image)).toContain('<img')

    const html = render(exported(`**Total** is 3\n\n- one\n\n${summary}`))

    expect(html).not.toContain('<img')
    expect(html).toContain('<strong>Total</strong>')
    expect(html).toContain('<li>one</li>')
  })

  it.each([
    '<img src="https://example.invalid/a.png">',
    '<IMG\nsrc="https://example.invalid/a.png">',
    '<div>\n<image src="https://example.invalid/a.png">\n</div>',
    '<video poster="https://example.invalid/a.png"></video>',
  ])('leaves no HTML tag in %j', (tag) => {
    const md = exported(tag, { rows: [[tag, 5]] })

    expect(md).not.toMatch(/<[a-z/]/i)
    expect(md).toContain('&lt;')
  })

  it('does not form an image in titles, column names, cells, questions or errors', () => {
    const query = okQuery(image, 'SELECT 1', [image], [[image], ['a < b | c']])
    const md = buildConversationMarkdown(
      [
        { id: 'q', type: 'user', content: image, timestamp: new Date(0) },
        agent('Done.', { ...baseResponse, queries: [query, { ...query, status: 'error', error: image }] }),
        { id: 'e', type: 'error', content: image, dbError: `a\n${image}`, timestamp: new Date(0) },
      ],
      image,
    )

    expect(md.split('example.invalid')).toHaveLength(10)
    expect(render(md)).not.toContain('<img')
    expect(md).toContain('| a < b \\| c |')
  })

  it('keeps the SQL as it is, whatever the summary leaves open', () => {
    const sql = `SELECT '${image}', '<img src=x>'\nFROM sales WHERE a <b`
    const md = buildConversationMarkdown(
      [
        agent('<!-- open\n\n~~~\n\n$$', { ...baseResponse, queries: [okQuery('Sales', sql, ['a'], [[1]])] }),
        { id: 'e', type: 'error', content: 'Failed.', failedSql: sql, timestamp: new Date(0) },
      ],
      'My Conversation',
    )

    expect(md.split('```sql\n' + sql + '\n```')).toHaveLength(3)
  })

  it('keeps SQL that contains a fence inside its own block', () => {
    const sql = `SELECT '\n\`\`\`\n${image}\n'`
    const md = exported('Done.', { sql })

    expect(md).toContain(sql)
    expect(render(md)).not.toContain('<img')
  })

  // Viewers disagree on where a code block starts, so none of these can be left out.
  it.each([
    ['a fence', `\`\`\`\n${image}\n\`\`\``],
    ['a formula around a fence', `$$\n\`\`\`\n$$\n\n${image}`],
    ['a formula around a tilde fence', `$$\n~~~\n$$\n\n${image}`],
    ['a link definition before a fence', `[p]:\n\`\`\`\n\n${image}`],
    ['an HTML tag before a fence', `<img src="x">\n\`\`\`\n\n\`\`\`\n${image}\n\`\`\``],
    ['a footnote with an indented block', `[^1]: note\n\n    ${image}`],
  ])('does not leave an image because of %s, in the summary or in a cell', (_, text) => {
    for (const md of [exported(text), exported('Done.', { rows: [[text, 1]] })]) {
      expect(md).toContain('example.invalid')
      expect(md).not.toMatch(/!\[|<img/)
    }
  })

  it.each([
    ['tildes', '~~~sql\nSELECT 1 WHERE a<b\n~~~'],
    ['backticks', 'Note:\n\n```sql\nSELECT 1\nWHERE a <b AND c>d AND e<previous\n```\n\nx = 1'],
    ['two blocks', '```\na<b\n```\n\n<b>x</b>\n\n  ```\n  c<d\n  ```'],
  ])('keeps a comparison in a code block of the summary as it is: %s', (_, summary) => {
    const queries = [okQuery('Sales', 'SELECT 1', ['a'], [[1]])]
    const expected = summary.replace('<b>x</b>', '&lt;b>x&lt;/b>')

    expect(exported(summary)).toContain(expected)
    expect(exported(summary, { queries })).toContain(expected)
  })

  it('separates a comparison instead of writing an entity when the code block has an equals sign', () => {
    const md = exported('```sql\nSELECT 1 WHERE a<b AND c = 1\n```\n\na<b')

    expect(md).toContain('SELECT 1 WHERE a< b AND c = 1')
    expect(md).toContain('\n\na&lt;b')
  })

  it.each([
    ['an attribute', '<b style="background:url(//example.invalid)">'],
    ['an attribute and no end', '<table\nbackground=//example.invalid'],
    ['a style element', '<style>@import "//example.invalid"'],
    ['a script element', '<SCRIPT>load("//example.invalid")'],
    ['a pre element that is left open', '<pre'],
    ['a textarea element that is left open', '<textarea'],
    ['a closing tag', '</b'],
    ['a comment', '<!-- a'],
    ['an instruction', '<?a'],
  ])('leaves no HTML tag in a code block of the summary with %s', (_, html) => {
    expect(exported(`\`\`\`\n${html}\n\`\`\``)).not.toMatch(/<[a-z/!?]/i)
  })

  it('leaves no HTML tag in a code block when its attribute comes right after the block', () => {
    expect(exported('```\n<table\n```\nbackground=//example.invalid')).not.toMatch(/<[a-z]/i)
  })

  it.each(['```', '~~~', '$$', '%%'])('does not let SQL close a block that earlier text opened with %s', (mark) => {
    const sql = `SELECT '\n${mark}\n\n${image}\n<img src=x>'`
    const queries = [okQuery('Sales', sql, ['a'], [[1]])]

    expect(exported('Done.', { queries })).toContain(sql)
    expect(exported(`${mark}\nopen`, { queries })).not.toMatch(/!\[|<img/)
  })
})
