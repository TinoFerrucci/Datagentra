import { useRef, useEffect, useState } from 'react'
import ReactMarkdown, { type Components } from 'react-markdown'
import {
  Send, Loader2, ChevronDown, ChevronUp, AlertTriangle,
  Database, Cpu, Plus, Copy, Check, Download, Sparkles, ImageDown, FileText, ArrowDown,
} from 'lucide-react'
import logoUrl from '../../statics/logo.png'
import { SyntaxHighlighter } from './SyntaxHighlighter'
import { DynamicChart } from './charts/DynamicChart'
import { TableComponent } from './charts/TableComponent'
import type { AgentResponse, ChatMessage, LLMInfo, QueryPlan, QueryResult } from '@/hooks/useDatagentra'
import { asksToGoUp, shouldFollow, startsOver } from '@/lib/autoScroll'
import { buildConversationMarkdown } from '@/lib/conversationExport'
import { cn } from '@/lib/utils'

interface ChatInterfaceProps {
  messages: ChatMessage[]
  /** Whether an answer is running, in this conversation or in another one */
  isLoading: boolean
  isDeleting: boolean
  onAsk: (question: string) => void
  onStop: () => void
  onNew: () => void
  llmInfo: LLMInfo | null
  activeSourceName: string
  suggestions: string[]
  onFetchSuggestions: () => Promise<void>
  conversationTitle?: string
}

function exportCsv(columns: string[], rows: (string | number | null)[][], filename = 'datagentra_export') {
  const escape = (v: string | number | null) => {
    if (v === null) return ''
    const s = String(v)
    return s.includes(',') || s.includes('"') || s.includes('\n') || s.includes('\r')
      ? `"${s.replace(/"/g, '""')}"`
      : s
  }
  const csv = [columns, ...rows].map(r => r.map(escape).join(',')).join('\n')
  // The BOM makes Excel read the file as UTF-8 instead of ANSI.
  const blob = new Blob(['\uFEFF', csv], { type: 'text/csv;charset=utf-8;' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = `${filename}_${Date.now()}.csv`
  a.click()
  URL.revokeObjectURL(url)
}

function exportConversationMd(messages: ChatMessage[], title: string) {
  const md = buildConversationMarkdown(messages, title)
  const blob = new Blob([md], { type: 'text/markdown;charset=utf-8;' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = `${title.replace(/[^a-z0-9]/gi, '_').toLowerCase()}_${Date.now()}.md`
  a.click()
  URL.revokeObjectURL(url)
}

function fitHeight(box: HTMLTextAreaElement, view: HTMLElement | null) {
  const top = view?.scrollTop
  box.style.height = 'auto'
  box.style.height = `${box.scrollHeight}px`
  // Measuring the composer briefly makes the view taller, which can clamp its scroll.
  if (view && top !== undefined && view.scrollTop < top) view.scrollTop = top
}

// A button that goes away while it has the focus would send it back to the document.
function passFocus(from: HTMLElement | null, to: HTMLElement | null) {
  if (from && from === document.activeElement) to?.focus({ preventScroll: true })
}

const positionOf = ({ scrollTop, scrollHeight, clientHeight }: HTMLElement) =>
  ({ scrollTop, scrollHeight, clientHeight })

function CopyButton({ text }: { text: string }) {
  const [copied, setCopied] = useState(false)
  const handle = async () => {
    await navigator.clipboard.writeText(text)
    setCopied(true)
    setTimeout(() => setCopied(false), 2000)
  }
  return (
    <button
      onClick={handle}
      title="Copy SQL"
      aria-label="Copy SQL"
      className="p-1 rounded-md text-muted-foreground hover:text-foreground hover:bg-muted transition-colors"
    >
      {copied ? <Check className="w-3.5 h-3.5 text-accent" /> : <Copy className="w-3.5 h-3.5" />}
    </button>
  )
}

// The limit of a result that may have been cut off: the SQL ends in LIMIT n and returned n rows.
// Rankings ask for a top N, and LIMIT 1 is what the planner uses for single-value totals.
function truncatedAt(sql = '', rowCount = 0, intent?: QueryPlan['intent']) {
  if (intent === 'ranking' || intent === 'comparison') return null
  const limit = Number(/\bLIMIT\s+(\d+)\s*;?\s*$/i.exec(sql)?.[1])
  return limit > 1 && rowCount === limit ? limit : null
}

interface QueryResultBlockProps {
  sql?: string
  columns?: string[]
  rows?: (string | number | null)[][]
  chart_type?: AgentResponse['chart_type']
  chart_config?: AgentResponse['chart_config']
  chart_title?: string | null
  intent?: QueryPlan['intent']
  isMultiQuery?: boolean
  isStreaming?: boolean
  csvFilename?: string
}

function QueryResultBlock({
  sql,
  columns,
  rows,
  chart_type,
  chart_config,
  chart_title,
  intent,
  isMultiQuery,
  isStreaming,
  csvFilename,
}: QueryResultBlockProps) {
  const [showSql, setShowSql] = useState(false)
  const defaultTableOpen = Boolean(
    isMultiQuery && (chart_type === 'table' || (!chart_type && !isStreaming)),
  )
  const [userShowTable, setUserShowTable] = useState<boolean | null>(null)
  const showTable = userShowTable ?? defaultTableOpen
  const [downloadingChart, setDownloadingChart] = useState(false)
  const chartRef = useRef<HTMLDivElement>(null)

  const handleDownloadChart = async () => {
    if (!chartRef.current) return
    setDownloadingChart(true)
    try {
      const { toPng } = await import('html-to-image')
      // CSS variables like hsl(var(--card)) resolve to transparent in getComputedStyle on the element.
      // Read the variable from :root directly to get the actual resolved value.
      const cardHsl = getComputedStyle(document.documentElement).getPropertyValue('--card').trim()
      const bg = cardHsl ? `hsl(${cardHsl})` : '#ffffff'
      const dataUrl = await toPng(chartRef.current, {
        pixelRatio: 2,
        backgroundColor: bg,
        cacheBust: true,
      })
      const a = document.createElement('a')
      a.href = dataUrl
      a.download = `chart_${Date.now()}.png`
      a.click()
    } catch (e) {
      console.error('Chart export failed:', e)
    } finally {
      setDownloadingChart(false)
    }
  }

  const hasRows = Boolean(rows && rows.length > 0)
  const truncatedLimit = truncatedAt(sql, rows?.length, intent)
  const showChart = isMultiQuery
    ? hasRows && Boolean(chart_type) && chart_type !== 'table' && Boolean(chart_config || chart_type === 'metric')
    : hasRows && Boolean(chart_type) && Boolean(chart_config)

  return (
    <>
      {/* Chart */}
      {showChart && rows && (
        <div className="rounded-xl border border-border bg-card overflow-hidden">
          <div className="flex items-center justify-end px-3 pt-2">
            <button
              onClick={handleDownloadChart}
              disabled={downloadingChart}
              title="Download chart as PNG"
              aria-label="Download chart as PNG"
              className="p-1 rounded-md text-muted-foreground hover:text-foreground hover:bg-muted transition-colors disabled:opacity-50"
            >
              {downloadingChart
                ? <Loader2 className="w-3.5 h-3.5 animate-spin" />
                : <ImageDown className="w-3.5 h-3.5" />}
            </button>
          </div>
          <div ref={chartRef} className="p-4 max-sm:p-2 pt-1 bg-card">
            <DynamicChart
              response={{
                columns: columns ?? [],
                rows,
                chart_type: chart_type ?? null,
                chart_config: chart_config ?? null,
                chart_title: chart_title ?? null,
              }}
            />
          </div>
        </div>
      )}

      {/* SQL accordion */}
      {sql && (
        <div className="rounded-lg border border-border overflow-hidden">
          <div className="flex items-center bg-muted/60">
            <button
              onClick={() => setShowSql(!showSql)}
              aria-expanded={showSql}
              className="flex-1 flex items-center justify-between px-3 py-2 text-sm font-medium hover:bg-muted/80 transition-colors"
            >
              <span className="font-mono text-[11px] text-muted-foreground">SQL used</span>
              {showSql ? <ChevronUp className="w-3.5 h-3.5 text-muted-foreground" /> : <ChevronDown className="w-3.5 h-3.5 text-muted-foreground" />}
            </button>
            <div className="px-2">
              <CopyButton text={sql} />
            </div>
          </div>
          {showSql && (
            <div className="text-xs">
              <SyntaxHighlighter code={sql} language="sql" />
            </div>
          )}
        </div>
      )}

      {/* Data table */}
      {rows && rows.length > 0 && columns && (
        <div className="rounded-lg border border-border overflow-hidden">
          <div className="flex items-center bg-muted/60">
            <button
              onClick={() => setUserShowTable(!showTable)}
              aria-expanded={showTable}
              className="flex-1 flex items-center justify-between px-3 py-2 text-sm font-medium hover:bg-muted/80 transition-colors"
            >
              <span className="font-mono text-[11px] text-muted-foreground tabular-nums">
                Raw data · {rows.length} rows
              </span>
              {showTable ? <ChevronUp className="w-3.5 h-3.5 text-muted-foreground" /> : <ChevronDown className="w-3.5 h-3.5 text-muted-foreground" />}
            </button>
            <button
              onClick={() => exportCsv(columns, rows, csvFilename)}
              title="Export CSV"
              aria-label="Export CSV"
              className="px-2 py-2 hover:bg-muted/80 transition-colors text-muted-foreground hover:text-foreground"
            >
              <Download className="w-3.5 h-3.5" />
            </button>
          </div>
          {showTable && <TableComponent columns={columns} rows={rows} raw />}
        </div>
      )}

      {truncatedLimit && (
        <p className="text-[11px] text-muted-foreground">
          Showing the first {truncatedLimit} rows — there may be more. Ask for all rows to see the full result.
        </p>
      )}
    </>
  )
}

function MultiQueryItem({
  query,
  index,
  intent,
  isStreaming,
}: {
  query: QueryResult
  index: number
  intent?: QueryPlan['intent']
  isStreaming?: boolean
}) {
  const queryNumber = index + 1
  const isError = query.status === 'error'

  return (
    <div
      className={cn(
        'rounded-xl border p-4 max-sm:p-2 space-y-3',
        isError ? 'border-destructive/25 bg-destructive/5' : 'border-border bg-card/40',
      )}
    >
      <div className="flex items-center gap-2 min-w-0">
        <span
          className={cn(
            'inline-flex items-center px-2 py-0.5 rounded-md text-[11px] font-mono font-medium flex-shrink-0',
            isError ? 'bg-destructive/10 text-destructive' : 'bg-muted text-muted-foreground',
          )}
        >
          Query {queryNumber}
        </span>
        {query.title && (
          <h3 className="text-sm font-semibold text-foreground tracking-tight truncate">
            {query.title}
          </h3>
        )}
      </div>

      {isError ? (
        <div className="text-destructive text-sm leading-relaxed space-y-3 [overflow-wrap:anywhere]">
          <div className="flex items-center gap-2 font-medium">
            <AlertTriangle className="w-4 h-4 flex-shrink-0" />
            <span>Query execution failed</span>
          </div>
          {query.error && (
            <div>
              <p className="font-medium text-xs">Database error</p>
              <p className="whitespace-pre-wrap text-xs mt-0.5">{query.error}</p>
            </div>
          )}
          {query.sql && (
            <div className="overflow-hidden rounded-lg border border-border">
              <div className="flex items-center justify-between gap-2 bg-muted px-3 py-1">
                <span className="font-medium text-xs text-foreground">Failed SQL</span>
                <CopyButton text={query.sql} />
              </div>
              <div className="overflow-x-auto text-xs">
                <SyntaxHighlighter code={query.sql} language="sql" />
              </div>
            </div>
          )}
        </div>
      ) : (
        <QueryResultBlock
          sql={query.sql}
          columns={query.columns}
          rows={query.rows}
          chart_type={query.chart_type}
          chart_config={query.chart_config}
          chart_title={query.chart_title}
          intent={intent}
          isMultiQuery
          isStreaming={isStreaming}
          csvFilename={`datagentra_query_${queryNumber}`}
        />
      )}
    </div>
  )
}

function legacySourceName(source: string): string {
  if (source === 'sqlite_default') return 'E-commerce'
  if (source.startsWith('postgres_')) return 'PostgreSQL'
  if (source.startsWith('mysql_')) return 'MySQL'
  return 'Uploaded file'
}

// The browser loads an image as soon as it is drawn, so its address could carry data to another site.
const markdownComponents: Components = { img: ({ alt }) => alt }

function AgentMessage({ message }: { message: ChatMessage }) {
  const r = message.response

  if (message.type === 'error') {
    return (
      <div className="flex gap-3">
        <div className="w-7 h-7 rounded-lg border border-border bg-card flex items-center justify-center flex-shrink-0 mt-0.5">
          <AlertTriangle className="w-3.5 h-3.5 text-destructive" />
        </div>
        <div className="min-w-0 flex-1 rounded-xl border border-destructive/25 bg-destructive/5 px-4 py-3 text-destructive text-sm leading-relaxed [overflow-wrap:anywhere]">
          <p>{message.content}</p>
          {message.dbError && (
            <div className="mt-3">
              <p className="font-medium">Database error</p>
              <p className="whitespace-pre-wrap">{message.dbError}</p>
            </div>
          )}
          {message.failedSql && (
            <div className="mt-3 overflow-hidden rounded-lg border border-border">
              <div className="flex items-center justify-between gap-2 bg-muted px-3 py-1">
                <span className="font-medium text-foreground">Failed SQL</span>
                <CopyButton text={message.failedSql} />
              </div>
              <div className="overflow-x-auto">
                <SyntaxHighlighter code={message.failedSql} language="sql" />
              </div>
            </div>
          )}
        </div>
      </div>
    )
  }

  const hasMultiQueries = Boolean(r?.queries && r.queries.length > 0)

  return (
    <div className="flex gap-3">
      <div className="w-7 h-7 rounded-lg border border-border bg-card flex items-center justify-center flex-shrink-0 mt-0.5">
        <img src={logoUrl} alt="" className="w-4 h-4 object-contain" />
      </div>
      <div className="flex-1 min-w-0 space-y-4">
        {/* Metadata chips */}
        {r?.source && (
          <div className="flex flex-wrap gap-1.5">
            <span className="inline-flex max-w-full items-center gap-1 px-2 py-0.5 rounded-md text-[11px] font-medium bg-muted text-muted-foreground [overflow-wrap:anywhere]">
              <Database className="w-3 h-3 shrink-0" />
              {r.source_name || legacySourceName(r.source)}
            </span>
            {r.llm_provider && (
              <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-[11px] font-medium bg-muted text-muted-foreground">
                <Cpu className="w-3 h-3" />
                {r.llm_provider === 'ollama' ? 'Local' : 'OpenAI'} · {r.llm_model}
              </span>
            )}
          </div>
        )}

        {/* Streaming step indicator */}
        {message.isStreaming && message.streamingStep && (
          <div className="flex items-center gap-2 text-muted-foreground text-sm">
            <Loader2 className="w-3.5 h-3.5 animate-spin flex-shrink-0" />
            <span>{message.streamingStep}</span>
          </div>
        )}

        {/* Summary */}
        {message.content && (
          <div className="prose prose-sm dark:prose-invert max-w-none [overflow-wrap:anywhere] [&_pre]:overflow-x-auto">
            <ReactMarkdown components={markdownComponents}>{message.content}</ReactMarkdown>
            {message.isStreaming && (
              <span className="inline-block w-1.5 h-4 bg-current animate-pulse ml-0.5 align-middle opacity-70" />
            )}
          </div>
        )}

        {hasMultiQueries ? (
          <div className="space-y-4">
            {r!.queries!.map((query, index) => (
              <MultiQueryItem
                key={query.query_index ?? index}
                query={query}
                index={query.query_index ?? index}
                intent={r!.plan?.intent}
                isStreaming={message.isStreaming}
              />
            ))}
          </div>
        ) : (
          r && (
            <QueryResultBlock
              sql={r.sql}
              columns={r.columns}
              rows={r.rows}
              chart_type={r.chart_type}
              chart_config={r.chart_config}
              chart_title={r.chart_title}
              intent={r.plan?.intent}
            />
          )
        )}

        {message.stopped && (
          <p role="status" className="text-sm text-muted-foreground">Response stopped and not saved.</p>
        )}
      </div>
    </div>
  )
}

// Whether a box between the target and the view takes the gesture instead of the view.
function takenInside(target: EventTarget, view: Element, takes: (box: Element) => boolean) {
  for (let node = target as Element | null; node && node !== view; node = node.parentElement) {
    if (takes(node)) return true
  }
  return false
}

// A key moves a box while it has somewhere to go up to.
const isScrolledDown = (box: Element) => box.scrollTop > 0

// A wheel or a finger stays with the box it started in, even once that box is back at its top.
// If the browser passes it on to the view, the scroll of the view tells.
const hasOwnScroll = (box: Element) =>
  box.scrollHeight > box.clientHeight && /auto|scroll/.test(getComputedStyle(box).overflowY)

// A tap slides a few pixels, which scrolls nothing.
const TOUCH_SLOP_PX = 10

export function ChatInterface({
  messages,
  isLoading,
  isDeleting,
  onAsk,
  onStop,
  onNew,
  llmInfo,
  activeSourceName,
  suggestions,
  onFetchSuggestions,
  conversationTitle,
}: ChatInterfaceProps) {
  const [input, setInput] = useState('')
  const [fetchingSuggestions, setFetchingSuggestions] = useState(false)
  const [suggestionsError, setSuggestionsError] = useState<string | null>(null)
  const bottomRef = useRef<HTMLDivElement>(null)
  const scrollRef = useRef<HTMLDivElement>(null)
  const contentRef = useRef<HTMLDivElement>(null)
  const inputRef = useRef<HTMLTextAreaElement>(null)
  const followingRef = useRef(true)
  const lastViewRef = useRef({ scrollTop: 0, scrollHeight: 0, clientHeight: 0 })
  const latestRef = useRef<HTMLDivElement>(null)
  const jumpRef = useRef<HTMLButtonElement>(null)
  const touchRef = useRef<{ x: number; y: number } | null>(null)
  const scrollbarDragRef = useRef<{ y: number; moved: boolean } | null>(null)
  const seenMessagesRef = useRef<ChatMessage[]>([])
  const [showJump, setShowJump] = useState(false)

  useEffect(() => {
    if (startsOver(seenMessagesRef.current, messages)) {
      followingRef.current = true
      scrollbarDragRef.current = null
      passFocus(jumpRef.current, latestRef.current)
      setShowJump(false)
    }
    seenMessagesRef.current = messages
    if (followingRef.current) bottomRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [messages, isLoading])

  // Panels, the composer and the window change sizes without any scroll.
  const isEmpty = messages.length === 0
  useEffect(() => {
    const observer = new ResizeObserver(() => {
      const view = scrollRef.current!
      // A size can change without a scroll, and the next scroll is compared with this one.
      lastViewRef.current = positionOf(view)
      if (followingRef.current) {
        bottomRef.current?.scrollIntoView({ behavior: 'smooth' })
      } else {
        // Not following: it starts again only if the end came into view.
        followingRef.current = shouldFollow(false, view, view)
        if (followingRef.current) passFocus(jumpRef.current, latestRef.current)
        setShowJump(!followingRef.current)
      }
    })
    observer.observe(scrollRef.current!)
    if (contentRef.current) observer.observe(contentRef.current)
    return () => observer.disconnect()
  }, [isEmpty])

  // A column clicked in the schema panel goes where the cursor is, even while the panel covers the chat.
  useEffect(() => {
    const insertText = (e: Event) => {
      const box = inputRef.current!
      const at = box.selectionEnd
      const before = box.value.slice(0, at)
      const after = box.value.slice(at)
      const head = before + (/\S$/.test(before) ? ' ' : '') + (e as CustomEvent<string>).detail
      box.value = head + (/^\S/.test(after) ? ' ' : '') + after
      box.setSelectionRange(head.length, head.length)
      fitHeight(box, scrollRef.current)
      setInput(box.value)
    }
    window.addEventListener('insert-text', insertText)
    return () => window.removeEventListener('insert-text', insertText)
  }, [])

  const handleScroll = (e: React.UIEvent<HTMLDivElement>) => {
    if (scrollbarDragRef.current && !scrollbarDragRef.current.moved) {
      scrollbarDragRef.current.moved = true
      followingRef.current = false
    }
    followingRef.current = shouldFollow(followingRef.current, lastViewRef.current, e.currentTarget)
    lastViewRef.current = positionOf(e.currentTarget)
    if (followingRef.current) passFocus(jumpRef.current, latestRef.current)
    setShowJump(!followingRef.current)
  }

  // The browser stops its smooth scroll by itself on these, and the next scroll shows the button.
  const handleScrollIntent = (e: React.WheelEvent<HTMLDivElement> | React.KeyboardEvent<HTMLDivElement>) => {
    const view = e.currentTarget
    if (view.scrollTop <= 0 || !asksToGoUp(e)) return
    if (takenInside(e.target, view, 'key' in e ? isScrolledDown : hasOwnScroll)) return
    // Space on a button presses it and scrolls nothing.
    if ('key' in e && e.key === ' ' && (e.target as Element).closest('button')) return
    followingRef.current = false
  }

  const handleTouchStart = (e: React.TouchEvent<HTMLDivElement>) => {
    const touch = e.touches[0]
    touchRef.current = touch && !takenInside(e.target, e.currentTarget, hasOwnScroll)
      ? { x: touch.clientX, y: touch.clientY }
      : null
  }

  // A finger moving down pulls the view up, even if the smooth scroll moved it further down between events.
  const handleTouchMove = (e: React.TouchEvent<HTMLDivElement>) => {
    const touch = e.touches[0]
    const last = touchRef.current
    if (!touch || !last) return
    const dx = touch.clientX - last.x
    const dy = touch.clientY - last.y
    if (Math.max(Math.abs(dx), Math.abs(dy)) < TOUCH_SLOP_PX) return
    touchRef.current = { x: touch.clientX, y: touch.clientY }
    if (e.currentTarget.scrollTop > 0 && dy > Math.abs(dx)) followingRef.current = false
  }

  const handleTouchEnd = () => {
    touchRef.current = null
  }

  // The scrollbar lives in the last strip of the view, and dragging it down or up also moves the view.
  const handleScrollbarDown = (e: React.PointerEvent<HTMLDivElement> | React.MouseEvent<HTMLDivElement>) => {
    if ('pointerType' in e && e.pointerType !== 'mouse') return
    const view = e.currentTarget
    if (e.button !== 0 || e.target !== view) return
    if (e.clientX >= view.getBoundingClientRect().right - 24) {
      scrollbarDragRef.current = { y: e.clientY, moved: false }
    }
  }

  const handleScrollbarMove = (e: React.PointerEvent<HTMLDivElement> | React.MouseEvent<HTMLDivElement>) => {
    const drag = scrollbarDragRef.current
    if (!drag) return
    // The button can be released outside the view, which then never hears of it.
    if (!(e.buttons & 1)) {
      scrollbarDragRef.current = null
      return
    }
    if (e.clientY < drag.y && e.currentTarget.scrollTop > 0) followingRef.current = false
    drag.y = e.clientY
    drag.moved = true
  }

  const handleScrollbarUp = () => {
    scrollbarDragRef.current = null
  }

  // Whoever opens a panel wants to read it, so the new size must not carry them past it.
  const handleMessagesClick = (e: React.MouseEvent) => {
    if (!(e.target as Element).closest('[aria-expanded]')) return
    followingRef.current = false
    // A smooth scroll already under way would still pass the panel; scrolling to here ends it.
    const view = scrollRef.current!
    view.scrollTo({ top: view.scrollTop, behavior: 'instant' })
  }

  const jumpToLatest = () => {
    followingRef.current = true
    scrollbarDragRef.current = null
    setShowJump(false)
    // The button goes away, so the focus moves to what the person came to read.
    latestRef.current?.focus({ preventScroll: true })
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' })
  }

  const canAsk = !isLoading && !isDeleting
  const answeringElsewhere = isLoading && !messages.some((m) => m.isStreaming)
  const canSend = canAsk && input.trim() !== ''

  const handleSubmit = () => {
    const q = input.trim()
    if (!canSend) return
    setInput('')
    onAsk(q)
  }

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault()
      handleSubmit()
    }
  }

  const handleFetchSuggestions = async () => {
    setFetchingSuggestions(true)
    setSuggestionsError(null)
    try {
      await onFetchSuggestions()
    } catch (err) {
      const status = (err as { status?: number })?.status
      const message = err instanceof Error ? err.message : 'Could not generate suggestions.'
      setSuggestionsError(
        status === 401
          ? `${message} Open Settings to update your API key.`
          : message
      )
    } finally {
      setFetchingSuggestions(false)
    }
  }

  const providerLabel = llmInfo ? (llmInfo.provider === 'ollama' ? 'Local' : 'OpenAI') : null

  return (
    <div className="flex flex-col h-full">
      {/* Header */}
      <div className="flex items-center justify-between h-14 px-6 max-md:pl-14 max-lg:pr-14 border-b border-border flex-shrink-0 gap-4 max-sm:gap-2">
        <div className="min-w-0">
          <h1 className="text-sm font-semibold tracking-tight truncate">
            {conversationTitle || 'New conversation'}
          </h1>
          <p className="text-[11px] text-muted-foreground truncate flex items-center gap-1.5">
            <span className="inline-flex items-center gap-1 rounded bg-muted px-1.5 py-0.5">
              <Database className="w-2.5 h-2.5" />
              {activeSourceName}
            </span>
            {llmInfo && (
              <span className="truncate">{providerLabel} / {llmInfo.model}</span>
            )}
          </p>
        </div>
        <div className="flex items-center gap-2 flex-shrink-0">
          {messages.length > 0 && (
            <button
              onClick={() => exportConversationMd(messages, conversationTitle || 'Conversation')}
              title="Export conversation as Markdown"
              className="flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg border border-border bg-card hover:bg-muted text-xs font-medium transition-colors"
            >
              <FileText className="w-3.5 h-3.5" />
              <span className="max-sm:sr-only">Export</span>
            </button>
          )}
          <button
            onClick={onNew}
            title="New conversation"
            className="flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg border border-border bg-card hover:bg-muted text-xs font-medium transition-colors"
          >
            <Plus className="w-3.5 h-3.5" />
            <span className="max-sm:sr-only">New</span>
          </button>
        </div>
      </div>

      {/* Messages */}
      <div
        ref={scrollRef}
        // While following, the browser must not move the view to keep the visible text in place.
        className={cn('flex-1 overflow-y-auto', !showJump && '[overflow-anchor:none]')}
        onScroll={handleScroll}
        onWheel={handleScrollIntent}
        onKeyDown={handleScrollIntent}
        onTouchStart={handleTouchStart}
        onTouchMove={handleTouchMove}
        onTouchEnd={handleTouchEnd}
        onTouchCancel={handleTouchEnd}
        onPointerDown={handleScrollbarDown}
        onPointerMove={handleScrollbarMove}
        onPointerUp={handleScrollbarUp}
        onPointerCancel={handleScrollbarUp}
        onMouseDown={handleScrollbarDown}
        onMouseMove={handleScrollbarMove}
        onMouseUp={handleScrollbarUp}
        onClickCapture={handleMessagesClick}
      >
        {messages.length === 0 ? (
          <div className="flex flex-col items-center justify-center h-full px-6">
            <div className="max-w-xl mx-auto w-full text-center space-y-6">
              <img
                src={logoUrl}
                alt="Datagentra"
                className="w-10 h-10 object-contain opacity-90 mx-auto"
              />
              <div className="space-y-2">
                <h2 className="text-2xl font-semibold tracking-[-0.025em] text-foreground">
                  Ask anything about your data
                </h2>
                <p className="text-sm text-muted-foreground leading-relaxed">
                  Write a question in plain English and get SQL, charts, and insights.
                </p>
              </div>

              <div className="grid grid-cols-2 gap-2 w-full text-left">
                {suggestions.map((s) => (
                  <button
                    key={s}
                    onClick={() => { setInput(s); inputRef.current?.focus() }}
                    className="rounded-xl border border-border bg-card hover:border-accent/50 hover:bg-card p-3.5 text-left text-xs leading-relaxed text-muted-foreground transition-all [overflow-wrap:anywhere]"
                  >
                    {s}
                  </button>
                ))}
              </div>

              <div className="flex flex-col items-center gap-2">
                <button
                  onClick={handleFetchSuggestions}
                  disabled={fetchingSuggestions}
                  className="inline-flex items-center gap-1.5 text-xs font-medium text-muted-foreground hover:text-foreground transition-colors disabled:opacity-50"
                >
                  {fetchingSuggestions
                    ? <Loader2 className="w-3.5 h-3.5 animate-spin" />
                    : <Sparkles className="w-3.5 h-3.5" />}
                  {fetchingSuggestions ? 'Generating...' : 'Generate from schema'}
                </button>
                {suggestionsError && (
                  <div className="text-xs text-destructive max-w-md text-center [overflow-wrap:anywhere]">
                    {suggestionsError}
                  </div>
                )}
              </div>
            </div>
          </div>
        ) : (
          <div ref={contentRef} className="max-w-3xl mx-auto w-full px-6 max-sm:px-3 py-6 space-y-6">
            {messages.map((msg, index) => (
              <div
                key={msg.id}
                ref={index === messages.length - 1 ? latestRef : undefined}
                role="article"
                tabIndex={-1}
              >
                {msg.type === 'user' ? (
                  <div className="flex justify-end">
                    <div className="max-w-[75%] rounded-xl bg-primary text-primary-foreground px-4 py-2.5 text-sm leading-relaxed [overflow-wrap:anywhere]">
                      {msg.content}
                    </div>
                  </div>
                ) : (
                  <AgentMessage message={msg} />
                )}
              </div>
            ))}

            <div ref={bottomRef} />
          </div>
        )}
      </div>

      <div className="relative">
        {showJump && messages.length > 0 && (
          <button
            ref={jumpRef}
            onClick={jumpToLatest}
            title="Jump to latest"
            aria-label="Jump to latest"
            className="absolute z-20 bottom-3 left-1/2 -translate-x-1/2 flex items-center gap-1.5 whitespace-nowrap px-2.5 py-1.5 rounded-lg border border-accent/50 bg-card hover:bg-muted text-xs font-medium shadow-md transition-colors"
          >
            <ArrowDown className="w-3.5 h-3.5" />
            Jump to latest
          </button>
        )}
      </div>

      {/* Composer */}
      <div className="px-6 max-sm:px-3 pb-5 pt-3 border-t border-border/70 bg-background">
        <div className="max-w-3xl mx-auto">
          <div className="flex gap-2 items-end rounded-xl border border-border bg-card focus-within:border-accent focus-within:ring-2 focus-within:ring-accent/15 px-3.5 py-2.5 transition-all">
            <textarea
              ref={inputRef}
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={handleKeyDown}
              placeholder="Ask a question about your data..."
              rows={1}
              aria-label="Question"
              className="min-w-0 flex-1 bg-transparent text-sm resize-none outline-none placeholder:text-muted-foreground min-h-[24px] max-h-40"
              style={{ height: 'auto' }}
              onInput={(e) => fitHeight(e.currentTarget, scrollRef.current)}
            />
            <button
              onClick={isLoading ? onStop : handleSubmit}
              disabled={!isLoading && !canSend}
              title={isLoading ? 'Stop' : 'Send'}
              aria-label={isLoading ? 'Stop' : 'Send message'}
              className={cn(
                'h-8 rounded-lg flex items-center justify-center transition-all flex-shrink-0 active:scale-[0.98]',
                isLoading ? 'px-3 text-sm font-medium' : 'w-8',
                isLoading || canSend
                  ? 'bg-primary text-primary-foreground hover:bg-primary/90'
                  : 'bg-muted text-muted-foreground cursor-not-allowed'
              )}
            >
              {isLoading ? 'Stop' : <Send className="w-4 h-4" />}
            </button>
          </div>
          <p className="text-[11px] text-muted-foreground mt-2 text-center flex flex-wrap items-center justify-center gap-1">
            {isDeleting && <span>Deleting this conversation...</span>}
            {answeringElsewhere && <span>Still answering in another conversation.</span>}
            {canAsk && (
              <>
                <kbd className="rounded border border-border bg-muted px-1.5 py-0.5 font-mono text-[10px]">Enter</kbd>
                to send
                <span className="mx-0.5">·</span>
              </>
            )}
            <kbd className="rounded border border-border bg-muted px-1.5 py-0.5 font-mono text-[10px]">Shift</kbd>
            <span>+</span>
            <kbd className="rounded border border-border bg-muted px-1.5 py-0.5 font-mono text-[10px]">Enter</kbd>
            for newline
          </p>
        </div>
      </div>
    </div>
  )
}
