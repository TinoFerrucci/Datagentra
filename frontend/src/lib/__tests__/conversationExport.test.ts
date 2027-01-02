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

  it.each(['```', '~~~', '$$', '%%'])('keeps a query intact when an earlier query has the same block mark: %s', (mark) => {
    const firstSql = `SELECT '${mark}' AS mark`
    const secondSql = `SELECT '${mark}' AS mark\nWHERE a <b`
    const queries = [
      okQuery('First', firstSql, ['mark'], [[1]]),
      okQuery('Second', secondSql, ['mark'], [[2]]),
    ]

    const md = exported('Done.', { queries })

    expect(md).toContain(firstSql)
    expect(md).toContain(secondSql)
    expect(md).not.toContain('a &lt;b')
  })

  it.each(['```', '~~~'])('does not leave a Mermaid image node in a %s block', (fence) => {
    const summary = `${fence}mermaid\nflowchart LR\n  A@{ img: "https://example.invalid/a.png?d=dato" }\n${fence}`

    const md = exported(summary)

    expect(md).toContain('example.invalid')
    expect(md).not.toMatch(/@\{\s*img\s*:/i)
  })

  it.each(['`List<String>`', '`<br>`', '`a <b`'])('keeps %s in inline code as it is', (code) => {
    const md = exported(`Use ${code} here`)

    expect(md).toContain(code)
    expect(md).not.toContain('&lt;')
  })

  it('keeps an indented code block as it is', () => {
    const summary = 'Values:\n\n    List<String>\n    <br>\n    a <b'
    const md = exported(summary)

    expect(md).toContain('List<String>')
    expect(md).toContain('<br>')
    expect(md).toContain('a <b')
    expect(md).not.toContain('&lt;')
  })

  it('keeps an autolink as a link without taking its closing angle bracket into the address', () => {
    const summary = 'See <https://example.invalid/a?d=1> now'
    const md = exported(summary)

    expect(md).toContain('<https://example.invalid/a?d=1>')
    expect(render(md)).toContain('<a href="https://example.invalid/a?d=1">')
  })

  const address = 'https://example.invalid/a'

  it.each([
    ['escaped', `\\<xx:![a](${address}.png)>`, '<xx:'],
    ['holding an image', `<xx:![a](${address}.png)>`, '!['],
  ])('does not keep an autolink that is %s', (_, text, gone) => {
    for (const md of [exported(text), exported('Done.', { rows: [[text, 1]] })]) {
      expect(render(md)).not.toContain('<img')
      expect(md).not.toContain(gone)
    }
  })

  it.each(['# ', '> ', '- ', '* ', '+ ', '1. ', '2) ', '<i>', '```', '~~~'])(
    'does not take inline code past a line that starts with %j',
    (start) => {
      expect(exported('Done.', { rows: [[`a \`\n${start} <b \``, 1]] })).toContain('&lt;b')
    },
  )

  const attribute = 'background=//example.invalid/a>'

  it.each([
    ['backticks in two paragraphs', `a \` b\n\n<table \`\n${attribute}`],
    ['backticks around a block start', `a \` b\n<table \`\n${attribute}`],
    ['an escaped backtick', `\\\` <table \`\n${attribute}`],
    ['indented list content', `- a\n\n    <table\n  ${attribute}`],
    ['a fence right after the code', `a \`\n<table \`\n\`\`\`\n${attribute}\n\`\`\``],
  ])('leaves no HTML tag because of %s, in the summary or in a cell', (_, text) => {
    for (const md of [exported(text), exported('Done.', { rows: [[text, 1]] })]) {
      expect(md).not.toMatch(/<table/)
    }
  })

  it('leaves no HTML tag when the attribute is in the next table row', () => {
    const md = exported('Done.', { rows: [['x\n\n    <table', 1], [attribute, 2]] })

    expect(md).not.toMatch(/<table/)
  })

  it('does not let a later query close a block that escaped SQL opened', () => {
    const queries = [
      okQuery('First', "SELECT '\n```\n~~~\n'", ['a'], [[1]]),
      okQuery('Second', `SELECT '\n~~~\n\n${image}\n'`, ['a'], [[2]]),
    ]

    expect(exported('```\nopen', { queries })).not.toContain('![')
  })

  const node = `A@{ img: "${address}.png" }`

  it.each([
    ['right after another block', `\`\`\`sql\nSELECT 1\n\`\`\`\n\`\`\`mermaid\nflowchart LR\n  ${node}\n\`\`\``],
    ['with a brace in an earlier value', `\`\`\`mermaid\nflowchart LR\n  A@{ label: "}", img: "${address}.png" }\n\`\`\``],
    ['with an escaped key', `\`\`\`mermaid\nflowchart LR\n  A@{ "i\\x6dg": "${address}.png" }\n\`\`\``],
  ])('breaks a Mermaid node %s, in every place', (_, text) => {
    const query = okQuery(text, 'SELECT 1', ['a'], [[text]])
    const md = buildConversationMarkdown(
      [
        { id: 'q', type: 'user', content: text, timestamp: new Date(0) },
        agent(text, { ...baseResponse, queries: [query, { ...query, status: 'error', error: text }] }),
        { id: 'e', type: 'error', content: text, timestamp: new Date(0) },
      ],
      text,
    )

    expect(md).not.toContain('@{')
  })

  it('keeps an indented code block right after a heading', () => {
    expect(exported('# T\n    a <b')).toContain('    a <b')
  })

  it.each(['```\nx = 1\n```', '```\nx\n```\ny = 1'])('keeps an autolink right after the block %j', (block) => {
    const link = '<https://example.invalid/a?d=1>'

    expect(exported(`${block}\n${link}`)).toContain(link)
  })

  it.each([
    ['a bullet list', '- Tipos\n\n    Use List<String> here', 'List&lt;String>'],
    ['a numbered list', '1. Tipos\n\n    one<br>two', 'one&lt;br>two'],
    ['a list marker followed by a tab', '-\tTipos\n\n      List<T>', 'List&lt;T>'],
    ['a nested list', '- a\n\n  - b\n\n      List<T>', 'List&lt;T>'],
    ['the outer item after a nested one', '- a\n\n  - b\n\n  c\n\n    List<T>', 'List&lt;T>'],
    ['a list with a lazy line', '- a\nb\n\n    List<T>', 'List&lt;T>'],
    ['a list with an indented fence', '- a\n\n  ```\n  x\n  ```\n\n    List<T>', 'List&lt;T>'],
    ['a paragraph without an empty line before', 'Text\n    List<T>', 'List&lt;T>'],
    ['a line after an indented block', '    code\nList<T>', 'List&lt;T>'],
  ])('escapes text that is not code in %s', (_, summary, expected) => {
    expect(exported(summary)).toContain(expected)
  })

  it.each([
    ['inside a list item', '- a\n\n      a <b'],
    ['after a list has ended', '- a\n\nText:\n\n    a <b'],
    ['after a fence that ends a list', '- a\n\n```\nx\n```\n\n    a <b'],
    ['after code that looks like a list', '    - x\n\n    a <b'],
    ['with a tab', 'Values:\n\n\ta <b'],
    ['with spaces and a tab', 'Values:\n\n  \ta <b'],
    ['in an item whose marker is followed by a tab', '-\ta\n\n        a <b'],
  ])('keeps an indented code block %s', (_, summary) => {
    expect(exported(summary)).toContain('a <b')
  })

  it.each([
    ['a row that starts with a pipe', '| `x | List<T> ` |'],
    ['a quoted row', '> | `x | List<T> ` |'],
    ['a table without outer pipes', 'a | b\n--|--\n`x | List<T> `'],
    ['two rows of a table', 'a | b\n:-|-:\nc | `x\nList<T>` | d'],
  ])('does not take inline code out of a cell in %s', (_, summary) => {
    expect(exported(summary)).toContain('List&lt;T>')
  })

  it.each(['| `List<T>` |', '| `a \\| List<T>` |', '`a | List<T>`'])('keeps the inline code of %j', (summary) => {
    expect(exported(summary)).toContain(summary)
  })

  it('does not open inline code with a backtick inside an autolink', () => {
    expect(exported('<https://example.invalid/`> List<T> `')).toContain('List&lt;T>')
  })

  it.each(['javascript:alert(1)', 'data:text/html,x', 'vbscript:x'])('does not keep the autolink <%s>', (target) => {
    expect(exported(`See <${target}>`)).toContain(`&lt;${target}>`)
  })

  it('keeps an email autolink', () => {
    expect(exported('Write to <ana@example.invalid>')).toContain('<ana@example.invalid>')
  })

  it.each([
    ['unclosed', `\`\`\`mermaid\nflowchart LR\n  ${node}`],
    ['quoted', `> \`\`\`mermaid\n> flowchart LR\n>   ${node}\n> \`\`\``],
  ])('breaks a Mermaid node in an %s block of the summary', (_, summary) => {
    expect(exported(summary)).not.toContain('@{')
  })

  it.each(['`a < b`', '<https://example.invalid/a>', '<ana@example.invalid>'])(
    'still escapes an image and a tag next to %s',
    (safe) => {
      const md = exported(`${safe}${image}<img src=x>${safe}`)

      expect(md).toContain(safe)
      expect(md).not.toMatch(/!\[|<img/)
    },
  )

  it('does not leave an image in inline code', () => {
    expect(exported(`\`${image} <img src=x>\``)).not.toMatch(/!\[|<img/)
  })

  it.each([
    ['a heading', '- Item\n# Heading\n    List<T>'],
    ['a quote', '- Item\n> quote\n\n    List<T>'],
    ['a thematic break', '- Item\n***\n\n    List<T>'],
    ['a paragraph with a margin', '- Item\n\n Text\n\n    List<T>'],
    ['a fence', '- Item\n```\nx\n```\n\n    List<T>'],
    ['a fence with a margin', '- Item\n\n ```\n x\n ```\n\n    List<T>'],
    ['a line of a fence with less indentation', '- Item\n\n  ```\nx\n  ```\n\n    List<T>'],
    ['a paragraph right after a fence', '- Item\n\n  ```\n  x\n  ```\ntext\n\n    List<T>'],
    ['a paragraph right after an indented block', '- Item\n\n      x\ntext\n2. two\n\n      List<T>'],
    ['a sublist, back in the parent', '- a\n\n     - b\n\n   c\n\n      List<T>'],
    ['a sibling with less indentation', '  - a\n- b\n\n    <i>\n\n      List<T>'],
    ['a thematic break that is not a list', '* * *\n\n    List<T>'],
    ['a number in the middle of a paragraph', 'Total:\n2. results\n\n    List<T>'],
    ['an empty marker in the middle of a paragraph', 'Total:\n*\n\n    List<T>'],
    ['a dash in an indented line of a paragraph', 'Text\n    - note\n\n      List<T>'],
    ['a fence that is not closed', '- Item\n```\n\n    List<T>'],
    ['a tilde fence that is not closed', '- Item\n~~~\n\n    List<T>'],
    ['a dash inside a fence', '   ```\n- x\n   ```\n\n    List<T>'],
    ['a number in a paragraph after a fence', '```\nx\n```\ntext\n2. results\n\n      List<T>'],
    ['a marker followed by many spaces', '-     code\n\n      List<T>'],
    ['an empty marker followed by spaces', '-    \n  a\n\n      List<T>'],
  ])('keeps an indented code block after %s', (_, summary) => {
    expect(exported(summary)).toContain('    List<T>')
  })

  it.each([
    ['a list right after a fence', '```\nx\n```\n- b\n\n    List<T>'],
    ['a list that goes on with another kind of marker', '- a\n10. b\n\n      List<T>'],
    ['a list with an empty line in its fence', '- a\n\n  ```\n  x\n\n  y\n  ```\n\n    List<T>'],
    ['a numbered list that goes on', '1. a\n2. b\n\n    List<T>'],
    ['a numbered list right after a paragraph', 'Steps:\n1. a\n\n    List<T>'],
    ['a numbered list right after an indented block', '    x\n2. b\n\n    List<T>'],
    ['the parent of a sublist, with a margin', '- a\n\n     - b\n\n   c\n\n     List<T>'],
  ])('escapes the text of %s', (_, summary) => {
    expect(exported(summary)).toContain('List&lt;T>')
  })
})
