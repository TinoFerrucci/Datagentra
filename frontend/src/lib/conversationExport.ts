import type { ChatMessage } from '@/hooks/useDatagentra'

function pushMarkdownTable(
  lines: string[],
  columns: string[],
  rows: (string | number | null)[][],
): void {
  const MAX_ROWS = 10
  lines.push('| ' + columns.join(' | ') + ' |')
  lines.push('| ' + columns.map(() => '---').join(' | ') + ' |')
  rows.slice(0, MAX_ROWS).forEach((row) => {
    lines.push('| ' + row.map((c) => (c === null ? '' : String(c).replace(/\|/g, '\\|'))).join(' | ') + ' |')
  })
  if (rows.length > MAX_ROWS) {
    lines.push('')
    lines.push(`_... and ${rows.length - MAX_ROWS} more rows_`)
  }
  lines.push('')
}

// What opens and closes a block in some viewer: fenced code, formulas and comments.
const BLOCK_MARKS = ['```', '~~~', '$$', '%%']

/** Adds the SQL and notes its line in `verbatim`, the ones that are not escaped at the end. */
function pushSql(lines: string[], verbatim: Set<number>, sql: string): void {
  // Longer than any run of backticks in the SQL, so the SQL cannot close its own block.
  const fence = '`'.repeat(Math.max(3, ...(sql.match(/`+/g) ?? []).map((run) => run.length + 1)))
  // With a mark that is also in earlier text, the SQL could close that block and end up outside its own.
  const canLeak = BLOCK_MARKS.some((mark) => sql.includes(mark) && lines.some((line) => line.includes(mark)))
  if (!canLeak) verbatim.add(lines.length)
  lines.push(`${fence}sql\n${sql}\n${fence}`, '')
}

/** Turn images and HTML tags into plain text, so a viewer loads nothing. */
function neutralizeImages(text: string, lessThan = '&lt;'): string {
  return text.replace(/!(?=\[)/g, '!\\').replace(/<(?=[a-z/!?])/gi, lessThan)
}

// A fenced block and what follows it up to a blank line, where a tag opened inside could still go on.
const FENCED_CODE = /(^[ \t]*(?:```|~~~)[^]*?^[ \t]*(?:```|~~~)[^]*?(?=\n[ \t\r]*\n|(?![^])))/m
// A tag loads nothing without an attribute, except for the ones that take in what comes after them.
const LOADING_HTML = /=|<(?:[/!?]|(?:pre|script|style|textarea)\b)/i

/**
 * Adds a summary. Code shows an entity as it is written, so in its code blocks `<` stays or gets a space.
 * The blocks are still neutralized because each viewer finds them in a different place.
 */
function pushSummary(lines: string[], verbatim: Set<number>, summary: string): void {
  const parts = summary.split(FENCED_CODE).map((part, i) => {
    if (i % 2 === 0) return neutralizeImages(part)
    return neutralizeImages(part, LOADING_HTML.test(part) ? '< ' : '<')
  })
  verbatim.add(lines.length)
  lines.push(parts.join(''), '')
}

export function buildConversationMarkdown(messages: ChatMessage[], title: string): string {
  const lines: string[] = []
  const verbatim = new Set<number>()
  lines.push(`# ${title}`)
  lines.push(`_Exported on ${new Date().toLocaleDateString('en-US', { year: 'numeric', month: 'long', day: 'numeric' })}_`)
  lines.push('')

  let questionNum = 0
  for (let i = 0; i < messages.length; i++) {
    const msg = messages[i]
    if (msg.type === 'user') {
      questionNum++
      lines.push(`## Question ${questionNum}`)
      lines.push('')
      lines.push(`**${msg.content}**`)
      lines.push('')
    } else if (msg.type === 'agent' && msg.response) {
      const r = msg.response
      const queries = r.queries
      if (queries && queries.length > 0) {
        if (msg.content) {
          pushSummary(lines, verbatim, msg.content)
        }
        queries.forEach((q, qi) => {
          lines.push(`### ${q.title || `Query ${qi + 1}`}`)
          lines.push('')
          if (q.sql) {
            pushSql(lines, verbatim, q.sql)
          }
          if (q.status === 'error') {
            lines.push(`> **Query failed:** ${q.error || 'Unknown error'}`)
            lines.push('')
          } else if (q.columns && q.rows && q.rows.length > 0) {
            pushMarkdownTable(lines, q.columns, q.rows)
          }
        })
      } else {
        if (r.sql) {
          pushSql(lines, verbatim, r.sql)
        }
        if (msg.content) {
          pushSummary(lines, verbatim, msg.content)
        }
        if (r.columns && r.rows && r.rows.length > 0) {
          pushMarkdownTable(lines, r.columns, r.rows)
        }
      }
      lines.push('---')
      lines.push('')
    } else if (msg.type === 'error') {
      lines.push(`> **Error:** ${msg.content}`)
      lines.push('')
      if (msg.dbError) {
        lines.push('> **Database error:**')
        for (const line of msg.dbError.split(/\r?\n/)) {
          lines.push(`> ${line}`)
        }
        lines.push('')
      }
      if (msg.failedSql) {
        lines.push('**Failed SQL**', '')
        pushSql(lines, verbatim, msg.failedSql)
      }
    }
  }

  return lines.map((line, i) => (verbatim.has(i) ? line : neutralizeImages(line))).join('\n')
}
