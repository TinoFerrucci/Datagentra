import { useState, useCallback, useEffect, useRef } from 'react'
import { logger } from '@/lib/logger'
import { parseNdjsonChunk } from '@/lib/ndjson'

const API_URL = import.meta.env.VITE_API_URL || 'http://localhost:8000'

const DEFAULT_SUGGESTIONS = [
  'Top 10 products by revenue',
  'Monthly sales trend in 2024',
  'Orders by status',
  'Most active customers',
]

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export type ChartType = 'bar' | 'line' | 'area' | 'pie' | 'metric' | 'scatter' | 'table'

export interface ChartConfig {
  x_key: string
  y_keys: string[]
}

export interface QueryPlan {
  intent: 'ranking' | 'distribution' | 'trend' | 'metric' | 'listing' | 'comparison' | 'exploration'
  row_limit: number | null
  needs_chart: boolean
  chart_hint: ChartType | null
  user_wants_extensive: boolean
  reasoning: string
}

export interface QueryResult {
  query_index?: number
  title: string
  sql: string
  columns: string[]
  rows: (string | number | null)[][]
  chart_type: ChartType | null
  chart_config: ChartConfig | null
  chart_title: string | null
  status: 'ok' | 'error'
  error: string | null
}

export interface AgentResponse {
  question: string
  sql: string
  columns: string[]
  rows: (string | number | null)[][]
  summary: string
  chart_type: ChartType | null
  chart_config: ChartConfig | null
  chart_title: string | null
  plan?: QueryPlan
  queries?: QueryResult[]
  source: string
  source_name?: string
  llm_provider: string
  llm_model: string
}

export interface ChatMessage {
  id: string
  type: 'user' | 'agent' | 'error'
  content: string
  response?: AgentResponse
  dbError?: string
  failedSql?: string
  timestamp: Date
  stopped?: boolean
  isStreaming?: boolean
  streamingStep?: string
}

export interface LocalExchange {
  index: number
  historyLength: number
  user: ChatMessage
  reply: ChatMessage
}

export interface Conversation {
  id: string
  title: string
  created_at: string
  updated_at: string
  message_count: number
}

export interface DataSource {
  id: string
  type: string
  name: string
  active: boolean
}

export interface ExternalConnection {
  id: string
  type: string
  name: string
  host: string
  port: number
  database: string
  table_count: number
}

export interface UploadResult {
  session_id: string
  source_type: string
  filename: string
  table_count: number
  schema_analysis: Record<string, unknown>
  preview_rows: Record<string, unknown>[]
  columns_info: Record<string, unknown>
}

export interface CsvUploadOptions {
  separator: 'comma' | 'semicolon' | 'tab'
  skipBlankHeader?: boolean
}

/** How a CSV would read with one separator, as the server sends it when the separator is not clear. */
export interface CsvSeparatorOption {
  separator: CsvUploadOptions['separator']
  skip_blank_header: boolean
  columns: string[]
  /** The values as they would be loaded; as written in the file if it is large or cannot be loaded. */
  rows: (string | number | boolean)[][]
  mismatched_rows: number
  /** Why the file cannot be loaded this way, if it cannot. */
  problem: string | null
  /** Whether rows are the converted values; false when they are shown as written in the file. */
  converted: boolean
}

export class CsvSeparatorQuestion extends Error {
  constructor(message: string, readonly options: CsvSeparatorOption[]) {
    super(message)
  }
}

/** The server answered that it did not activate the upload. Any other failure leaves that unknown. */
export class ConfirmRejected extends Error {}

export interface SchemaColumn {
  name: string
  type: string
  nullable: boolean
  is_pk?: boolean
  fk?: { ref_table: string; ref_column: string }
}

export interface SchemaTable {
  columns: SchemaColumn[]
  row_count: number
}

export interface LLMInfo {
  provider: string
  model: string
}

export interface SetupStatus {
  configured: boolean
  provider: 'openai' | 'ollama'
  model: string
}

export interface OllamaModel {
  name: string
  size: number
}

// Event shape of the /api/ask/stream NDJSON protocol. Each event carries only
// the fields its `event` discriminator needs.
export type StreamEvent =
  | {
      event: 'plan'
      plan: QueryPlan
    }
  | {
      event: 'sql'
      sql: string
      query_index?: number
      query_title?: string
    }
  | {
      event: 'data'
      columns: string[]
      rows: (string | number | null)[][]
      query_index?: number
      query_title?: string
    }
  | {
      event: 'summary_chunk'
      chunk: string
    }
  | {
      event: 'chart'
      chart_type: ChartType | null
      chart_config: ChartConfig | null
      chart_title: string | null
      query_index?: number
      query_title?: string
    }
  | {
      event: 'query_error'
      query_index: number
      query_title?: string
      db_error: string
      sql: string
    }
  | {
      event: 'done'
      question: string
      sql: string
      columns: string[]
      rows: (string | number | null)[][]
      summary: string
      chart_type: ChartType | null
      chart_config: ChartConfig | null
      chart_title: string | null
      plan?: QueryPlan
      queries?: QueryResult[]
      source: string
      source_name?: string
      llm_provider: string
      llm_model: string
      conversation_id: string
    }
  | {
      event: 'error'
      detail: string
      code?: 'source_unavailable'
      db_error?: string
      sql?: string
    }

class AskStreamError extends Error {
  constructor(detail: string, readonly dbError?: string, readonly failedSql?: string, readonly code?: string) {
    super(detail)
  }
}

async function responseError(res: Response): Promise<string> {
  const body = await res.json().catch(() => null)
  if (typeof body?.detail === 'string' && body.detail) return body.detail
  // The server's own request limiter answers {"error": ...}, without `detail`.
  if (res.status === 429) return 'Request limit reached: too many in a row. Wait a moment and try again.'
  return `Request failed (${res.status})`
}

export type StreamMessagePatch = Partial<
  Pick<ChatMessage, 'content' | 'isStreaming' | 'streamingStep' | 'response'>
>

export async function consumeAskStream(
  stream: ReadableStream<Uint8Array>,
  onUpdate: (patch: StreamMessagePatch, doneConversationId?: string) => void,
  meta?: { question: string; t0: number },
): Promise<void> {
  const reader = stream.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  let summary = ''
  let partialResponse: Partial<AgentResponse> = {}
  const streamQueries = new Map<number, QueryResult>()

  const getOrCreateQuery = (idx: number): QueryResult =>
    streamQueries.get(idx) ?? {
      title: '',
      sql: '',
      columns: [],
      rows: [],
      chart_type: null,
      chart_config: null,
      chart_title: null,
      status: 'ok',
      error: null,
    }

  const getOrderedQueries = (): QueryResult[] =>
    Array.from(streamQueries.entries())
      .sort(([a], [b]) => a - b)
      .map(([query_index, query]) => ({ ...query, query_index }))

  while (true) {
    const { done, value } = await reader.read()
    if (done) break
    const chunk = parseNdjsonChunk<StreamEvent>(buffer + decoder.decode(value, { stream: true }))
    buffer = chunk.remainder

    for (const event of chunk.events) {
      if (event.event === 'plan') {
        logger.debug('Stream: plan received', { plan: event.plan })
        partialResponse = { ...partialResponse, plan: event.plan }
        onUpdate({ streamingStep: 'Generating SQL...', response: partialResponse as AgentResponse })
      } else if (event.event === 'sql') {
        logger.debug('Stream: sql received', { sql: event.sql?.slice(0, 120), queryIndex: event.query_index })
        if (typeof event.query_index === 'number') {
          const prev = getOrCreateQuery(event.query_index)
          const title = event.query_title || prev.title
          streamQueries.set(event.query_index, {
            title,
            sql: event.sql,
            columns: [],
            rows: [],
            chart_type: null,
            chart_config: null,
            chart_title: null,
            status: 'ok',
            error: null,
          })
          partialResponse = { ...partialResponse, queries: getOrderedQueries() }
          const stepLabel = title
            ? `Running query ${event.query_index + 1}: ${title}...`
            : `Running query ${event.query_index + 1}...`
          onUpdate({ streamingStep: stepLabel, response: partialResponse as AgentResponse })
        } else {
          partialResponse = { ...partialResponse, sql: event.sql }
          onUpdate({ streamingStep: 'Running query...', response: partialResponse as AgentResponse })
        }
      } else if (event.event === 'data') {
        logger.debug('Stream: data received', { rows: event.rows?.length, cols: event.columns, queryIndex: event.query_index })
        if (typeof event.query_index === 'number') {
          const prev = getOrCreateQuery(event.query_index)
          const title = event.query_title || prev.title
          streamQueries.set(event.query_index, {
            ...prev,
            title,
            columns: event.columns,
            rows: event.rows,
            status: 'ok',
            error: null,
          })
          partialResponse = { ...partialResponse, queries: getOrderedQueries() }
          onUpdate({
            streamingStep: `Query ${event.query_index + 1}: analysing ${event.rows.length} rows...`,
            response: partialResponse as AgentResponse,
          })
        } else {
          partialResponse = { ...partialResponse, columns: event.columns, rows: event.rows }
          onUpdate({
            streamingStep: `Analysing ${event.rows.length} rows...`,
            response: partialResponse as AgentResponse,
          })
        }
      } else if (event.event === 'query_error') {
        logger.warn('Stream: query_error received', { queryIndex: event.query_index, error: event.db_error })
        const prev = getOrCreateQuery(event.query_index)
        const title = event.query_title || prev.title
        streamQueries.set(event.query_index, {
          title,
          sql: event.sql || prev.sql,
          columns: [],
          rows: [],
          chart_type: null,
          chart_config: null,
          chart_title: null,
          status: 'error',
          error: event.db_error,
        })
        partialResponse = { ...partialResponse, queries: getOrderedQueries() }
        onUpdate({
          streamingStep: `Query ${event.query_index + 1} failed, continuing...`,
          response: partialResponse as AgentResponse,
        })
      } else if (event.event === 'summary_chunk') {
        summary += event.chunk
        onUpdate({ content: summary, streamingStep: 'Writing analysis...' })
      } else if (event.event === 'chart') {
        logger.debug('Stream: chart received', { type: event.chart_type, title: event.chart_title, queryIndex: event.query_index })
        if (typeof event.query_index === 'number') {
          const prev = getOrCreateQuery(event.query_index)
          const title = event.query_title || prev.title
          streamQueries.set(event.query_index, {
            ...prev,
            title,
            chart_type: event.chart_type,
            chart_config: event.chart_config,
            chart_title: event.chart_title,
          })
          partialResponse = { ...partialResponse, queries: getOrderedQueries() }
          onUpdate({ response: partialResponse as AgentResponse })
        } else {
          partialResponse = {
            ...partialResponse,
            chart_type: event.chart_type,
            chart_config: event.chart_config,
            chart_title: event.chart_title,
          }
          onUpdate({ response: partialResponse as AgentResponse })
        }
      } else if (event.event === 'done') {
        if (meta) {
          const elapsed = ((performance.now() - meta.t0) / 1000).toFixed(2)
          logger.info('Ask done', {
            question: meta.question,
            durationSec: elapsed,
            rows: event.rows?.length,
            chartType: event.chart_type,
            provider: event.llm_provider,
            model: event.llm_model,
            convId: event.conversation_id,
          })
        }
        const finalResponse: AgentResponse = {
          question: event.question,
          sql: event.sql,
          columns: event.columns,
          rows: event.rows,
          summary: event.summary,
          chart_type: event.chart_type,
          chart_config: event.chart_config,
          chart_title: event.chart_title,
          plan: event.plan,
          ...(event.queries && event.queries.length > 0 ? { queries: event.queries } : {}),
          source: event.source,
          source_name: event.source_name,
          llm_provider: event.llm_provider,
          llm_model: event.llm_model,
        }
        onUpdate(
          {
            isStreaming: false,
            streamingStep: undefined,
            content: event.summary,
            response: finalResponse,
          },
          event.conversation_id,
        )
        return
      } else if (event.event === 'error') {
        throw new AskStreamError(event.detail, event.db_error, event.sql, event.code)
      }
    }
  }
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function apiMessageToChat(m: Record<string, unknown>): ChatMessage {
  return {
    id: m.id as string,
    type: m.type as ChatMessage['type'],
    content: m.content as string,
    response: m.response as AgentResponse | undefined,
    timestamp: new Date(m.timestamp as string),
  }
}

// The server assigns new IDs and saves concurrent answers in completion order.
// Match each pair only once, excluding history seen before the ask.
export function reconcileExchanges(history: ChatMessage[], local: LocalExchange[]) {
  const usedQuestions = new Set<number>()
  const usedAnswers = new Set<number>()
  const remaining = new Set(local)
  const savedQuestions: number[] = []
  const finished = ({ reply }: LocalExchange) => reply.type !== 'error' && !reply.isStreaming
  // A saved question owns the first free answer before the next free question.
  const answerForQuestion = (questionIndex: number) => {
    for (let j = questionIndex + 1; j < history.length; j++) {
      const message = history[j]
      if (message.type === 'user' && !usedQuestions.has(j)) return -1
      if (message.type === 'agent' && !usedAnswers.has(j)) return j
    }
    return -1
  }
  // Match completed exchanges first: an in-progress one accepts any answer and
  // would otherwise claim the saved pair of an identical question answered first.
  const ordered = [...local].sort((a, b) => Number(finished(b)) - Number(finished(a)))
  for (const exchange of ordered) {
    const { user, reply, historyLength } = exchange
    // The server never saves a failed or stopped answer.
    if (reply.type === 'error' || reply.stopped) continue
    if (finished(exchange)) {
      let questionIndex = -1
      let answerIndex = -1
      for (let j = historyLength; j < history.length && questionIndex < 0; j++) {
        const answer = history[j]
        if (answer.type !== 'agent' || usedAnswers.has(j) || answer.content !== reply.content) continue
        for (let i = j - 1; i >= historyLength; i--) {
          const question = history[i]
          if (question.type !== 'user' || usedQuestions.has(i) || question.content !== user.content) continue
          questionIndex = i
          answerIndex = j
          break
        }
      }
      if (questionIndex >= 0) {
        usedQuestions.add(questionIndex)
        usedAnswers.add(answerIndex)
        remaining.delete(exchange)
        continue
      }
      // A saved question with no answer yet means a reload between the two
      // writes. Keep the local pair and hide the saved question.
      for (let i = historyLength; i < history.length; i++) {
        const question = history[i]
        if (question.type !== 'user' || usedQuestions.has(i) || question.content !== user.content) continue
        if (answerForQuestion(i) >= 0) continue
        usedQuestions.add(i)
        savedQuestions.push(i)
        break
      }
      continue
    }
    for (let i = historyLength; i < history.length; i++) {
      const question = history[i]
      if (question.type !== 'user' || usedQuestions.has(i) || question.content !== user.content) continue
      const answerIndex = answerForQuestion(i)
      usedQuestions.add(i)
      if (answerIndex >= 0) {
        usedAnswers.add(answerIndex)
        remaining.delete(exchange)
      } else {
        savedQuestions.push(i)
      }
      break
    }
  }
  savedQuestions.sort((a, b) => b - a)
  // Descending order leaves the first hidden position of each repeated question.
  const hidden = new Map(savedQuestions.map((index) => [history[index].content, index]))
  for (const index of savedQuestions) history.splice(index, 1)
  const stayed = local.filter((exchange) => remaining.has(exchange))
  for (const exchange of stayed) {
    // The next search must still reach a hidden question, whose answer comes later.
    if (exchange.reply.type !== 'error') exchange.historyLength = hidden.get(exchange.user.content) ?? history.length
  }
  return stayed
}

function schemaSuggestions(schema: Record<string, SchemaTable>): string[] {
  return Object.entries(schema).slice(0, 2).flatMap(([table, { columns }]) => {
    const questions = [
      `Show 10 rows from "${table}"`,
      `How many rows are in "${table}"?`,
    ]
    const column = columns.find((column) => !column.is_pk)
    if (column) questions.push(`What are the most common values of "${column.name}" in "${table}"?`)
    return questions
  }).slice(0, 4)
}

// ---------------------------------------------------------------------------
// Hook
// ---------------------------------------------------------------------------

export function useDatagentra() {
  const activeAsk = useRef<{
    controller: AbortController
    convId: string | null
    updateReply: (patch: Partial<ChatMessage>) => void
  } | null>(null)
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [answering, setAnswering] = useState<{ convId: string | null } | null>(null)
  const [deletingIds, setDeletingIds] = useState<string[]>([])
  const [conversations, setConversations] = useState<Conversation[]>([])
  const [activeConversationId, setActiveConversationId] = useState<string | null>(null)
  const [dataSources, setDataSources] = useState<DataSource[]>([])
  const [activeSource, setActiveSourceState] = useState<{ id: string; type: string } | null>(null)
  const [schema, setSchema] = useState<Record<string, SchemaTable>>({})
  const [schemaFailed, setSchemaFailed] = useState(false)
  const [llmInfo, setLlmInfo] = useState<LLMInfo | null>(null)
  const [setupStatus, setSetupStatus] = useState<SetupStatus | null>(null)
  const [generatedSuggestions, setGeneratedSuggestions] = useState<string[] | null>(null)
  // The upload that could not be removed, and why.
  const [removeError, setRemoveError] = useState<{ id: string; message: string } | null>(null)
  // The chat sends nothing while an answer runs, and can stop it from any conversation.
  const isLoading = answering !== null
  const isDeleting = activeConversationId !== null && deletingIds.includes(activeConversationId)
  const suggestions = generatedSuggestions ?? (
    activeSource?.id === 'sqlite_default' ? DEFAULT_SUGGESTIONS : schemaSuggestions(schema)
  )

  // ---------------------------------------------------------------------------
  // Conversations
  // ---------------------------------------------------------------------------

  const fetchConversations = useCallback(async () => {
    try {
      const res = await fetch(`${API_URL}/api/conversations`)
      const data = await res.json()
      setConversations(data.conversations)
      return data.conversations as Conversation[]
    } catch (err) {
      logger.error('fetchConversations failed', { error: String(err) })
      return []
    }
  }, [])

  const visible = useRef<{ id: string | null; history: ChatMessage[] }>({ id: null, history: [] })
  const exchanges = useRef(new Map<string | null, LocalExchange[]>())
  const navigation = useRef(0)

  const showMessages = useCallback((id: string | null) => {
    if (visible.current.id !== id) return
    const messages = [...visible.current.history]
    const local = exchanges.current.get(id) ?? []
    for (const { index, user, reply } of local) {
      messages.splice(index, 0, user, reply)
    }
    setMessages(messages)
  }, [])

  const openConversation = useCallback((id: string | null, history: ChatMessage[]) => {
    const local = exchanges.current.get(id)
    if (local) exchanges.current.set(id, reconcileExchanges(history, local))
    visible.current = { id, history }
    setActiveConversationId(id)
    showMessages(id)
  }, [showMessages])

  const loadConversation = useCallback(async (convId: string) => {
    const request = ++navigation.current
    try {
      const res = await fetch(`${API_URL}/api/conversations/${convId}`)
      if (!res.ok) return
      const data = await res.json()
      if (request !== navigation.current) return
      openConversation(convId, (data.messages as Record<string, unknown>[]).map(apiMessageToChat))
      logger.info('Conversation loaded', { convId, messageCount: data.messages?.length })
    } catch (err) {
      logger.error('loadConversation failed', { convId, error: String(err) })
    }
  }, [openConversation])

  const createConversation = useCallback(async () => {
    const request = ++navigation.current
    try {
      const res = await fetch(`${API_URL}/api/conversations`, { method: 'POST' })
      const data: Conversation = await res.json()
      setConversations((prev) => [data, ...prev])
      if (request === navigation.current) openConversation(data.id, [])
      logger.info('Conversation created', { convId: data.id })
      return data
    } catch (err) {
      logger.error('createConversation failed', { error: String(err) })
      return null
    }
  }, [openConversation])

  const deleteConversation = useCallback(async (convId: string) => {
    if (activeAsk.current?.convId === convId) return
    setDeletingIds((prev) => [...prev, convId])
    try {
      await fetch(`${API_URL}/api/conversations/${convId}`, { method: 'DELETE' })
      setConversations((prev) => prev.filter((c) => c.id !== convId))
      exchanges.current.delete(convId)
      if (visible.current.id === convId) openConversation(null, [])
      logger.info('Conversation deleted', { convId })
    } catch (err) {
      logger.error('deleteConversation failed', { convId, error: String(err) })
    } finally {
      setDeletingIds((prev) => prev.filter((id) => id !== convId))
    }
  }, [openConversation])

  const renameConversation = useCallback(async (convId: string, title: string) => {
    try {
      await fetch(`${API_URL}/api/conversations/${convId}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ title }),
      })
      setConversations((prev) =>
        prev.map((c) => (c.id === convId ? { ...c, title } : c))
      )
    } catch {
      // ignore
    }
  }, [])

  // ---------------------------------------------------------------------------
  // Data sources / schema
  // ---------------------------------------------------------------------------

  // Only the latest request may write: a slow reload must not undo a newer selection.
  const sourcesRequest = useRef(0)
  const schemaRequest = useRef(0)
  const suggestionsRequest = useRef(0)
  const activeSourceRef = useRef<{ id: string; type: string } | null>(null)
  const schemaFailedRef = useRef(false)

  const markSchemaFailed = useCallback((failed: boolean) => {
    schemaFailedRef.current = failed
    setSchemaFailed(failed)
  }, [])

  const setActiveSource = useCallback((source: { id: string; type: string } | null) => {
    const changed = source?.id !== activeSourceRef.current?.id
    if (changed) {
      schemaRequest.current++
      suggestionsRequest.current++
      setSchema({})
      markSchemaFailed(false)
      setGeneratedSuggestions(null)
    }
    activeSourceRef.current = source
    setActiveSourceState(source)
    return changed
  }, [markSchemaFailed])

  const selectSource = useCallback((source: { id: string; type: string }) => {
    sourcesRequest.current++
    if (!setActiveSource(source)) schemaRequest.current++
  }, [setActiveSource])

  const fetchSchema = useCallback(async () => {
    const sourceId = activeSourceRef.current?.id
    if (!sourceId) return
    const request = ++schemaRequest.current
    markSchemaFailed(false)
    try {
      const res = await fetch(`${API_URL}/api/schema`)
      if (!res.ok) throw new Error(`Request failed (${res.status})`)
      const data: { source_id: string; tables?: Record<string, SchemaTable> } = await res.json()
      if (request !== schemaRequest.current || data.source_id !== sourceId) return
      setSchema(data.tables || {})
    } catch (err) {
      logger.error('fetchSchema failed', { error: String(err) })
      if (request === schemaRequest.current) markSchemaFailed(true)
    }
  }, [markSchemaFailed])

  const fetchDataSources = useCallback(async () => {
    const request = ++sourcesRequest.current
    try {
      const res = await fetch(`${API_URL}/api/datasource`)
      if (!res.ok) throw new Error(`Request failed (${res.status})`)
      const data = await res.json()
      if (request !== sourcesRequest.current) return
      setDataSources(data.sources)
      if (setActiveSource(data.active)) await fetchSchema()
    } catch (err) {
      logger.error('fetchDataSources failed', { error: String(err) })
    }
  }, [fetchSchema, setActiveSource])

  // Forgets a source that the server no longer has without waiting for the reload, which can fail.
  const forgetSource = useCallback((sessionId: string) => {
    const wasActive = activeSourceRef.current?.id === sessionId
    setDataSources((prev) =>
      prev
        .filter((s) => s.id !== sessionId)
        .map((s) => (wasActive ? { ...s, active: s.id === 'sqlite_default' } : s))
    )
    let schemaReload: Promise<void> | undefined
    if (wasActive) {
      selectSource({ id: 'sqlite_default', type: 'sqlite' })
      schemaReload = fetchSchema()
    }
    // One more try if the schema did not load, once the sources have been read again.
    return Promise.all([schemaReload, fetchDataSources()]).then(() => {
      if (wasActive && schemaFailedRef.current) return fetchSchema()
    })
  }, [selectSource, fetchSchema, fetchDataSources])

  const fetchLLMInfo = useCallback(async () => {
    try {
      const res = await fetch(`${API_URL}/api/llm-info`)
      const data = await res.json()
      setLlmInfo(data)
    } catch {
      // ignore
    }
  }, [])

  const fetchSetupStatus = useCallback(async () => {
    try {
      const res = await fetch(`${API_URL}/api/setup/status`)
      const data: SetupStatus = await res.json()
      setSetupStatus(data)
    } catch {
      // ignore
    }
  }, [])

  const fetchSuggestions = useCallback(async () => {
    if (!activeSourceRef.current) {
      await fetchDataSources()
      if (!activeSourceRef.current) {
        throw new Error('Could not load the active data source.')
      }
    }
    const request = ++suggestionsRequest.current
    try {
      const res = await fetch(`${API_URL}/api/suggest`)
      if (!res.ok) {
        const err = new Error(await responseError(res)) as Error & { status?: number }
        err.status = res.status
        throw err
      }
      const data = await res.json()
      if (request === suggestionsRequest.current && data.questions?.length > 0) {
        setGeneratedSuggestions(data.questions)
      }
    } catch (err) {
      logger.warn('fetchSuggestions failed', { error: String(err) })
      throw err
    }
  }, [fetchDataSources])

  const saveSetup = useCallback(async (provider: string, model: string, apiKey?: string) => {
    const res = await fetch(`${API_URL}/api/setup`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ provider, model, ...(apiKey ? { api_key: apiKey } : {}) }),
    })
    if (!res.ok) throw new Error('Failed to save configuration')
    await Promise.all([fetchSetupStatus(), fetchLLMInfo()])
  }, [fetchSetupStatus, fetchLLMInfo])

  // On mount: load everything, then open the most recent conversation
  useEffect(() => {
    fetchSetupStatus()
    Promise.all([fetchDataSources(), fetchLLMInfo(), fetchConversations()]).then(
      ([, , convs]) => {
        if (navigation.current === 0 && convs && convs.length > 0) {
          loadConversation(convs[0].id)
        }
      }
    )
  }, [fetchDataSources, fetchLLMInfo, fetchConversations, loadConversation, fetchSetupStatus])

  // ---------------------------------------------------------------------------
  // Ask
  // ---------------------------------------------------------------------------

  const stop = useCallback(() => {
    if (!activeAsk.current) return
    const { controller, updateReply } = activeAsk.current
    activeAsk.current = null
    controller.abort()
    updateReply({ stopped: true, isStreaming: false, streamingStep: undefined })
    setAnswering(null)
  }, [])

  const ask = useCallback(async (question: string) => {
    if (isDeleting) return
    const controller = new AbortController()
    // Older navigation requests must not replace the question, even after Stop.
    navigation.current++
    const userMsg: ChatMessage = {
      id: crypto.randomUUID(),
      type: 'user',
      content: question,
      timestamp: new Date(),
    }
    const origin = activeConversationId
    const exchange: LocalExchange = {
      index: messages.length,
      historyLength: visible.current.history.length,
      user: userMsg,
      reply: {
        id: crypto.randomUUID(),
        type: 'agent',
        content: '',
        isStreaming: true,
        streamingStep: 'Planning query...',
        timestamp: new Date(),
      },
    }
    const updateReply = (patch: Partial<ChatMessage>) => {
      exchange.reply = { ...exchange.reply, ...patch }
      showMessages(origin)
    }
    activeAsk.current = { controller, convId: origin, updateReply }
    exchanges.current.set(origin, [...(exchanges.current.get(origin) ?? []), exchange])
    showMessages(origin)
    setAnswering({ convId: origin })

    const t0 = performance.now()
    logger.info('Ask started', { question, convId: activeConversationId, source: activeSource?.id })

    const sessionId = activeSource?.id

    try {
      const body: Record<string, unknown> = { question }
      if (sessionId) {
        body.session_id = sessionId
      }
      if (activeConversationId) {
        body.conversation_id = activeConversationId
      }

      const res = await fetch(`${API_URL}/api/ask/stream`, {
        signal: controller.signal,
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      })

      if (!res.ok) throw new Error(await responseError(res))

      if (controller.signal.aborted) return
      await consumeAskStream(
        res.body!,
        (patch, convId) => {
          if (controller.signal.aborted) return
          updateReply(patch)
          if (convId !== undefined) {
            if (origin === null && visible.current.id === null) {
              exchanges.current.set(convId, exchanges.current.get(null)!)
              exchanges.current.delete(null)
              openConversation(convId, [])
            }
            fetchConversations()
          }
        },
        { question, t0 },
      )
    } catch (err) {
      if (controller.signal.aborted) return
      const msg = err instanceof Error ? err.message : 'Something went wrong'
      const errorDetails = err instanceof AskStreamError
        ? { dbError: err.dbError, failedSql: err.failedSql }
        : {}
      logger.error('Ask failed', { question, error: msg, durationMs: performance.now() - t0 })
      if (err instanceof AskStreamError && err.code === 'source_unavailable' && sessionId && sessionId !== 'sqlite_default') {
        // The server lost that source (e.g. it restarted).
        forgetSource(sessionId)
      }
      updateReply({ ...errorDetails, type: 'error', content: msg, isStreaming: false, streamingStep: undefined })
    } finally {
      if (activeAsk.current?.controller === controller) {
        activeAsk.current = null
        setAnswering(null)
      }
    }
  }, [activeSource, activeConversationId, isDeleting, messages.length, showMessages, openConversation, fetchConversations, forgetSource])

  // ---------------------------------------------------------------------------
  // File uploads
  // ---------------------------------------------------------------------------

  const uploadFile = useCallback(async (file: File, options?: CsvUploadOptions): Promise<UploadResult> => {
    logger.info('File upload started', { filename: file.name, sizeMB: (file.size / 1024 / 1024).toFixed(2) })
    const formData = new FormData()
    formData.append('file', file)
    const params = new URLSearchParams()
    if (options) {
      params.set('separator', options.separator)
      if (options.skipBlankHeader) params.set('skip_blank_header', 'true')
    }
    const query = params.toString()
    const res = await fetch(`${API_URL}/api/upload${query ? `?${query}` : ''}`, { method: 'POST', body: formData })
    if (!res.ok) {
      const err = await res.json()
      logger.error('File upload failed', { filename: file.name, error: err.detail })
      if (err.options) throw new CsvSeparatorQuestion(err.detail, err.options)
      throw new Error(err.detail || 'Upload failed')
    }
    const data = await res.json()
    logger.info('File upload success', { filename: file.name, sessionId: data.session_id, tables: data.table_count })
    await fetchDataSources()
    return data
  }, [fetchDataSources])

  const fixUpload = useCallback(async (sessionId: string, prompt: string): Promise<UploadResult> => {
    const res = await fetch(`${API_URL}/api/upload/fix`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sessionId, prompt }),
    })
    if (!res.ok) {
      const err = await res.json()
      throw new Error(err.detail || 'Fix failed')
    }
    return res.json()
  }, [])

  const confirmUpload = useCallback(async (sessionId: string, replaces?: string) => {
    let data
    try {
      const res = await fetch(`${API_URL}/api/upload/confirm`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ source_id: sessionId, replaces }),
      })
      if (!res.ok) throw new ConfirmRejected('Confirm failed')
      data = await res.json()
    } catch (err) {
      // With no answer, the list of sources may already tell what happened.
      if (!(err instanceof ConfirmRejected)) await fetchDataSources()
      throw err
    }
    selectSource(data.active_source)
    await fetchDataSources()
    await fetchSchema()
  }, [selectSource, fetchDataSources, fetchSchema])

  // Never rejects: it returns why the upload could not be removed, or null.
  const deleteUpload = useCallback(async (sessionId: string) => {
    setRemoveError(null)
    let message = 'Could not reach the server. Try again.'
    try {
      const res = await fetch(`${API_URL}/api/upload/${sessionId}`, { method: 'DELETE' })
      // 404: the server no longer has it (e.g. it restarted).
      if (res.ok || res.status === 404) {
        await forgetSource(sessionId)
        return null
      }
      message = `Request failed (${res.status}).`
      message = (await res.json()).detail || message
    } catch (err) {
      logger.error('deleteUpload failed', { sessionId, error: String(err) })
    }
    setRemoveError({ id: sessionId, message })
    return message
  }, [forgetSource])

  const dismissRemoveError = useCallback(() => setRemoveError(null), [])

  const renameColumn = useCallback(async (sessionId: string, oldName: string, newName: string): Promise<UploadResult> => {
    const res = await fetch(`${API_URL}/api/upload/rename-column`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sessionId, old_name: oldName, new_name: newName }),
    })
    if (!res.ok) {
      const err = await res.json()
      throw new Error(err.detail || 'Rename failed')
    }
    return res.json()
  }, [])

  const dropColumn = useCallback(async (sessionId: string, columnName: string): Promise<UploadResult> => {
    const res = await fetch(`${API_URL}/api/upload/drop-column`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sessionId, column_name: columnName }),
    })
    if (!res.ok) {
      const err = await res.json()
      throw new Error(err.detail || 'Drop failed')
    }
    return res.json()
  }, [])

  // ---------------------------------------------------------------------------
  // Switch data source
  // ---------------------------------------------------------------------------

  const switchDataSource = useCallback(async (sourceId: string) => {
    logger.info('Data source switch', { sourceId })
    const res = await fetch(`${API_URL}/api/datasource`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ source_id: sourceId }),
    })
    if (!res.ok) {
      logger.error('Data source switch failed', { sourceId })
      throw new Error('Switch failed')
    }
    const data = await res.json()
    selectSource(data.active_source)
    await fetchSchema()
    await fetchDataSources()
  }, [selectSource, fetchSchema, fetchDataSources])

  const connectDatabase = useCallback(async (params: {
    db_type: string
    host: string
    port: number
    database: string
    user: string
    password: string
    name?: string
  }) => {
    const res = await fetch(`${API_URL}/api/database/connect`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(params),
    })
    if (!res.ok) {
      const err = await res.json()
      throw new Error(err.detail || 'Connection failed')
    }
    const data = await res.json()
    await fetchDataSources()
    return data.connection as ExternalConnection
  }, [fetchDataSources])

  const deleteDatabaseConnection = useCallback(async (connId: string) => {
    const res = await fetch(`${API_URL}/api/database/connections/${connId}`, { method: 'DELETE' })
    if (!res.ok) {
      const err = await res.json()
      throw new Error(err.detail || 'Delete failed')
    }
    await fetchDataSources()
    await fetchSchema()
  }, [fetchDataSources, fetchSchema])

  return {
    // messages
    messages,
    isLoading,
    answeringConversationId: answering?.convId ?? null,
    isDeleting,
    ask,
    stop,
    // conversations
    conversations,
    activeConversationId,
    loadConversation,
    createConversation,
    deleteConversation,
    renameConversation,
    // data sources
    dataSources,
    activeSource,
    switchDataSource,
    // schema & llm
    schema,
    schemaFailed,
    llmInfo,
    uploadFile,
    fixUpload,
    confirmUpload,
    deleteUpload,
    removeError,
    dismissRemoveError,
    renameColumn,
    dropColumn,
    refreshSchema: fetchSchema,
    connectDatabase,
    deleteDatabaseConnection,
    // suggestions
    suggestions,
    fetchSuggestions,
    // setup
    setupStatus,
    saveSetup,
  }
}
