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

export function buildConversationMarkdown(messages: ChatMessage[], title: string): string {
  const lines: string[] = []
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
          lines.push(msg.content)
          lines.push('')
        }
        queries.forEach((q, qi) => {
          lines.push(`### ${q.title || `Query ${qi + 1}`}`)
          lines.push('')
          if (q.sql) {
            lines.push('```sql')
            lines.push(q.sql)
            lines.push('```')
            lines.push('')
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
          lines.push('```sql')
          lines.push(r.sql)
          lines.push('```')
          lines.push('')
        }
        if (msg.content) {
          lines.push(msg.content)
          lines.push('')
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
        lines.push('**Failed SQL**', '', '```sql', msg.failedSql, '```', '')
      }
    }
  }

  return lines.join('\n')
}
