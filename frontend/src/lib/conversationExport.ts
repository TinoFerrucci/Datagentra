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
function pushSql(lines: string[], verbatim: Set<number>, sqlLines: Set<number>, sql: string): void {
  // Longer than any run of backticks in the SQL, so the SQL cannot close its own block.
  const fence = '`'.repeat(Math.max(3, ...(sql.match(/`+/g) ?? []).map((run) => run.length + 1)))
  // With a mark that is also in earlier text, the SQL could close that block and end up outside its own.
  // SQL exported as it is stays inside its own block, so it cannot leave another one open.
  const canLeak = BLOCK_MARKS.some(
    (mark) =>
      sql.includes(mark) &&
      lines.some((line, i) => !(sqlLines.has(i) && verbatim.has(i)) && line.includes(mark)),
  )
  sqlLines.add(lines.length)
  if (!canLeak) verbatim.add(lines.length)
  lines.push(`${fence}sql\n${sql}\n${fence}`, '')
}

const URI_AUTOLINK = /^<[a-z][a-z0-9+.-]{1,31}:[^<>\s]*>/i
const EMAIL_AUTOLINK = /^<[a-z0-9][a-z0-9.!#$%&'*+/=?^_`{|}~-]*@[a-z0-9-]+(?:\.[a-z0-9-]+)*>/i
const UNSAFE_AUTOLINK = /^<(?:javascript|data|vbscript):/i

/** An odd run of backslashes before a character makes it literal. */
function isEscaped(text: string, at: number): boolean {
  let start = at
  while (text[start - 1] === '\\') start--
  return (at - start) % 2 === 1
}

/** The autolink that starts at `at`, if it is one that can stay as it is. */
function safeAutolink(text: string, at: number): string | undefined {
  const rest = text.slice(at)
  const link = (rest.match(URI_AUTOLINK) ?? rest.match(EMAIL_AUTOLINK))?.[0]
  if (!link || UNSAFE_AUTOLINK.test(link) || isEscaped(text, at)) return undefined
  return link
}

/** Turn images, Mermaid `@{` nodes and HTML tags into plain text, so a viewer loads nothing. */
function neutralizeImages(text: string, lessThan = '&lt;'): string {
  return text
    .replace(/!(?=\[)/g, '!\\')
    .replace(/@\{/g, '@ {')
    .replace(/<(?=[a-z/!?])/gi, (mark, at: number, all: string) => (safeAutolink(all, at) ? mark : lessThan))
}

// A fenced block and what follows it up to a blank line, where a tag opened inside could still go on.
const FENCED_CODE = /(^[ \t]*(?:```|~~~)[^]*?^[ \t]*(?:```|~~~)[^]*?(?=\n[ \t\r]*\n|(?![^])))/m
const BLANK_LINE = /(\n[ \t\r]*\n)/
// A line that starts a new block, where inline code cannot go on.
const BLOCK_START = /\n(?= {0,3}(?:[#<>]|[-*+] |\d{1,9}[.)] |```|~~~))/g
// A tag loads nothing without an attribute, except for the ones that take in what comes after them.
const LOADING_HTML = /=|<(?:[/!?]|(?:pre|script|style|textarea)\b)/i

// The line under the header of a table, and a row that starts with a pipe.
const TABLE_DELIMITER = /^[ \t>]*(?=.*\|)[|: \t]*-[-|: \t\r]*$/m
const PIPE_ROW = /^[ \t>]*\|/
// A list marker, the spaces after it and what follows them.
const LIST_MARKER = /^([ \t]*(?:[-*+]|\d{1,9}[.)]))(?=[ \t\r]|$)([ \t]*)(.*)/
// The only markers that can start a list right after a line of a paragraph.
const INTERRUPTING_MARKER = /^[ \t]*(?:[-*+]|1[.)])[ \t]+\S/
const THEMATIC_BREAK = /^[ \t]*([-*_])(?:[ \t]*\1){2,}[ \t\r]*$/
// A heading, a quote or a fence. Like a thematic break, they end a paragraph without an empty line.
const PARAGRAPH_END = /^[ \t]*(?:#{1,6}(?:\s|$)|>|```|~~~)/

/** The list items that the text is in: the column where the content of each one starts, the innermost last. */
type List = number[]

/** The column after `text` at the start of a line. A tab goes on to the next multiple of four. */
function widthOf(text: string): number {
  return [...text].reduce((column, char) => column + (char === '\t' ? 4 - (column % 4) : 1), 0)
}

function indentOf(text: string): number {
  return widthOf(text.match(/^[ \t]*/)?.[0] ?? '')
}

/** Ends the list items whose content starts after `indent`. */
function leaveItems(list: List, indent: number): void {
  while (list.length > 0 && list[list.length - 1] > indent) list.pop()
}

/** Follows the list items through `line` and tells if it is indented enough to be code. */
function followList(list: List, line: string, inParagraph: boolean): boolean {
  const blank = /^[ \t\r]*$/.test(line)
  const indent = indentOf(line)
  const thematic = THEMATIC_BREAK.test(line)
  // Less indented text is out of the item, unless it only goes on with its paragraph.
  if (!blank && (!inParagraph || thematic || PARAGRAPH_END.test(line))) leaveItems(list, indent)
  // Inside a list item, four spaces more than its content make code; less is a paragraph of the item.
  const indented = indent >= (list[list.length - 1] ?? 0) + 4
  const marker = indented || thematic ? null : line.match(LIST_MARKER)
  if (marker && (!inParagraph || list.length > 0 || INTERRUPTING_MARKER.test(line))) {
    const [, start, space, content] = marker
    const end = widthOf(start)
    const column = widthOf(start + space)
    // With nothing after it, or with more than four spaces, the content starts one space after the marker.
    list.push(content.trim() === '' || column - end > 4 ? end + 1 : column)
  }
  return indented
}

/** Follows the lists through a fenced block and the text after it. Markers inside the block are code. */
function followFenced(list: List, text: string): void {
  let fences = 0
  let inParagraph = false
  for (const line of text.split('\n')) {
    const fence = /^[ \t]*(?:```|~~~)/.test(line)
    if (fence) fences++
    if (fences === 1 && !fence) {
      if (line.trim() !== '') leaveItems(list, indentOf(line))
    } else {
      followList(list, line, inParagraph)
      inParagraph = !fence
    }
  }
}

/** Code shows an entity as it is written, so `<` stays or gets a space instead of becoming one. */
function codeLessThan(context: string): string {
  return LOADING_HTML.test(context) ? '< ' : '<'
}

/** Neutralizes images and tags, writing no entity in what looks like inline code. */
function neutralizeInline(text: string, lessThan: string): string {
  let out = ''
  let normalStart = 0
  let i = 0
  const table = TABLE_DELIMITER.test(text)
  const flushNormal = (end: number) => {
    if (end > normalStart) out += neutralizeImages(text.slice(normalStart, end))
  }
  while (i < text.length) {
    if (text[i] === '`' && !isEscaped(text, i)) {
      let run = 1
      while (text[i + run] === '`') run++
      let j = i + run
      let close = -1
      BLOCK_START.lastIndex = j
      const limit = BLOCK_START.exec(text)?.index ?? text.length
      // A viewer splits a table into cells first, so inline code cannot leave its cell.
      const inRow = table || PIPE_ROW.test(text.slice(text.lastIndexOf('\n', i) + 1))
      while (j < limit) {
        if (inRow && (text[j] === '\n' || (text[j] === '|' && !isEscaped(text, j)))) break
        if (text[j] === '`') {
          let end = j + 1
          while (text[end] === '`') end++
          if (end - j === run) {
            close = end
            break
          }
          j = end
        } else {
          j++
        }
      }
      if (close !== -1) {
        flushNormal(i)
        out += neutralizeImages(text.slice(i, close), lessThan)
        i = close
        normalStart = i
        continue
      }
      i += run
      continue
    }
    // A backtick inside an autolink does not open code.
    i += (text[i] === '<' && safeAutolink(text, i)?.length) || 1
  }
  flushNormal(text.length)
  return out
}

/** Indented code behaves like a fenced block: entities are not read there, so `<` is not escaped. */
function neutralizeChunk(text: string, lessThan: string, list: List): string {
  const lines = text.split('\n')
  const segments: { code: boolean; text: string }[] = []
  let inCode = false
  let canStartCode = true
  lines.forEach((line, index) => {
    const blank = /^[ \t\r]*$/.test(line)
    const indented = followList(list, line, !canStartCode && !inCode)
    if (!inCode && canStartCode && indented && !blank) inCode = true
    else if (inCode && !blank && !indented) inCode = false
    const code = inCode
    const piece = line + (index < lines.length - 1 ? '\n' : '')
    const last = segments[segments.length - 1]
    if (last && last.code === code) last.text += piece
    else segments.push({ code, text: piece })
    canStartCode = blank || /^ {0,3}#{1,6}(?:\s|$)/.test(line)
  })
  return segments
    .map((segment) =>
      segment.code ? neutralizeImages(segment.text, lessThan) : neutralizeInline(segment.text, lessThan),
    )
    .join('')
}

/**
 * Neutralizes text paragraph by paragraph. What looks like code may not be code for a viewer, so whether
 * its `<` gets a space depends on the whole paragraph, including what comes `after` the text.
 */
function neutralizeText(text: string, after = '', list: List = []): string {
  const chunks = text.split(BLANK_LINE)
  return chunks
    .map((chunk, i) => {
      if (i % 2 === 1) return chunk
      const context = i === chunks.length - 1 ? chunk + after.split(BLANK_LINE)[0] : chunk
      return neutralizeChunk(chunk, codeLessThan(context), list)
    })
    .join('')
}

/**
 * Adds a summary. Code shows an entity as it is written, so in its code blocks `<` stays or gets a space.
 * The blocks are still neutralized because each viewer finds them in a different place.
 */
function pushSummary(lines: string[], verbatim: Set<number>, summary: string): void {
  const list: List = []
  const parts = summary.split(FENCED_CODE).map((part, i, all) => {
    if (i % 2 === 0) return neutralizeText(part, all[i + 1], list)
    followFenced(list, part)
    return neutralizeImages(part, codeLessThan(part))
  })
  verbatim.add(lines.length)
  lines.push(parts.join(''), '')
}

export function buildConversationMarkdown(messages: ChatMessage[], title: string): string {
  const lines: string[] = []
  const verbatim = new Set<number>()
  const sqlLines = new Set<number>()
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
            pushSql(lines, verbatim, sqlLines, q.sql)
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
          pushSql(lines, verbatim, sqlLines, r.sql)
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
        pushSql(lines, verbatim, sqlLines, msg.failedSql)
      }
    }
  }

  return lines
    .map((line, i) => {
      if (verbatim.has(i)) return line
      if (sqlLines.has(i)) return neutralizeImages(line)
      // The lines up to the next empty one can go on with a tag that this one opens.
      const end = lines.indexOf('', i + 1)
      const after = lines.slice(i + 1, end === -1 ? undefined : end)
      return neutralizeText(line, ['', ...after].join('\n'))
    })
    .join('\n')
}
