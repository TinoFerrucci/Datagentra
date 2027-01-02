import { useState, useRef, useEffect } from 'react'
import {
  Database,
  ChevronLeft,
  ChevronRight,
  Moon,
  Sun,
  Plus,
  Trash2,
  MessageSquare,
  Pencil,
  Check,
  X,
  Settings,
  Code2,
  Copy,
  Upload,
  Search,
  Menu,
  PanelRight,
} from 'lucide-react'
import logoUrl from '../statics/logo.png'
import datagentraUrl from '../statics/datagentra.png'
import { useDatagentra } from './hooks/useDatagentra'
import { ChatInterface } from './components/ChatInterface'
import { SchemaExplorer } from './components/SchemaExplorer'
import { SetupWizard } from './components/SetupWizard'
import { SettingsModal } from './components/SettingsModal'
import { AddDataSourceModal } from './components/AddDataSourceModal'
import { cn, foldText } from './lib/utils'
import type { Conversation, DataSource } from './hooks/useDatagentra'

type RightPanel = 'schema' | 'sql'

// The same limits as the max-md and max-lg classes.
const BELOW_MD = 'not all and (min-width: 768px)'
const BELOW_LG = 'not all and (min-width: 1024px)'

// Time for the second tap of a double tap. A mouse has no such limit here, because the
// system lets its double click be slower and a page cannot read by how much. So after a
// click with a mouse the sidebar closes when the pointer leaves it, and if it stays there,
// after the slowest double click that Windows can be set to.
const DOUBLE_TAP_MS = 500
const SLOWEST_DOUBLE_CLICK_MS = 5000

import type { ChatMessage } from './hooks/useDatagentra'

type SqlHistoryItem = {
  index: number
  title: string | null
  sql: string
  failed: boolean
}

export function SqlHistoryPanel({ messages }: { messages: ChatMessage[] }) {
  const [copiedIdx, setCopiedIdx] = useState<number | null>(null)

  const sqlItems: SqlHistoryItem[] = []
  let queryNum = 0
  for (const m of messages) {
    if (m.type !== 'agent' || !m.response) continue
    const r = m.response
    if (r.queries && r.queries.length > 0) {
      for (const q of r.queries) {
        queryNum++
        sqlItems.push({
          index: queryNum,
          title: q.title || null,
          sql: q.sql,
          failed: q.status === 'error',
        })
      }
    } else if (r.sql) {
      queryNum++
      sqlItems.push({ index: queryNum, title: null, sql: r.sql, failed: false })
    }
  }

  const handleCopy = async (sql: string, idx: number) => {
    await navigator.clipboard.writeText(sql)
    setCopiedIdx(idx)
    setTimeout(() => setCopiedIdx(null), 2000)
  }

  if (sqlItems.length === 0) {
    return (
      <div className="flex flex-col items-center justify-center h-40 text-xs text-muted-foreground px-4 text-center">
        No SQL queries yet in this conversation.
      </div>
    )
  }

  return (
    <div className="p-3 space-y-2">
      {sqlItems.map(({ index, title, sql, failed }) => (
        <div key={index} className="rounded-lg border border-border bg-card overflow-hidden">
          <div className="flex items-center justify-between gap-2 px-3 py-1.5 bg-muted/60">
            <div className="flex items-center gap-2 min-w-0">
              <span className="font-mono text-[11px] text-muted-foreground flex-shrink-0">Query {index}</span>
              {title && (
                <span className="text-[11px] font-medium text-foreground truncate">{title}</span>
              )}
              {failed && (
                <span className="inline-flex items-center px-1.5 py-0.5 rounded-md text-[10px] font-medium bg-destructive/10 text-destructive flex-shrink-0">
                  Failed
                </span>
              )}
            </div>
            <button
              onClick={() => handleCopy(sql, index)}
              title="Copy SQL"
              aria-label="Copy SQL"
              className="p-1 rounded-md text-muted-foreground hover:text-foreground hover:bg-muted transition-colors"
            >
              {copiedIdx === index
                ? <Check className="w-3.5 h-3.5 text-accent" />
                : <Copy className="w-3.5 h-3.5" />}
            </button>
          </div>
          <pre className="font-mono text-[11px] tabular-nums px-3 py-2.5 overflow-x-auto text-foreground/80 leading-relaxed whitespace-pre-wrap break-all">
            {sql}
          </pre>
        </div>
      ))}
    </div>
  )
}

// Takes the place of a sidebar row until the deletion is confirmed or cancelled.
function ConfirmDelete({ name, disabled, onConfirm, onCancel, paused }: {
  name: string
  disabled?: boolean
  onConfirm: () => void
  onCancel: () => void
  paused: boolean
}) {
  // On the whole page, because a click outside the buttons leaves the focus on nothing.
  useEffect(() => {
    if (paused) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onCancel()
    }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [onCancel, paused])

  return (
    <div
      role="group"
      aria-label={`Delete ${name}?`}
      className="w-full min-w-0 px-2 py-1.5 text-xs cursor-default"
    >
      <div className="flex items-center gap-2">
        <span className="flex-1 text-foreground">Delete?</span>
        <button
          onClick={onConfirm}
          disabled={disabled}
          aria-label="Confirm delete"
          className="font-medium text-destructive hover:text-destructive/80 disabled:opacity-50 disabled:cursor-not-allowed"
        >
          Delete
        </button>
        {/* Last on the first line, where the trash icon was, so a double click or a repeated Enter cancels */}
        <button onClick={onCancel} aria-label="Cancel delete" className="text-muted-foreground hover:text-foreground" autoFocus>
          Cancel
        </button>
      </div>
      <p className="truncate text-muted-foreground" title={name}>{name}</p>
    </div>
  )
}

export default function App() {
  const [darkMode, setDarkMode] = useState(() => localStorage.getItem('theme') === 'dark')
  const [rightPanel, setRightPanel] = useState<RightPanel>('schema')
  // Below lg the right panel lies over the chat, so it starts closed there. That is kept
  // apart from the choice made in a wide window, which must survive a resize or a zoom.
  const [narrow, setNarrow] = useState(() => window.matchMedia(BELOW_LG).matches)
  const [panelOpen, setPanelOpen] = useState(false)
  const [wideCollapsed, setWideCollapsed] = useState(false)
  const rightCollapsed = narrow ? !panelOpen : wideCollapsed
  // Only below md: wider windows always show the sidebar.
  const [sidebarOpen, setSidebarOpen] = useState(false)
  const [editingConvId, setEditingConvId] = useState<string | null>(null)
  const [editingTitle, setEditingTitle] = useState('')
  // Id of the conversation or connection whose row is asking to be deleted.
  const [confirmingId, setConfirmingId] = useState<string | null>(null)
  const [showSettings, setShowSettings] = useState(false)
  const [showDBConnect, setShowDBConnect] = useState(false)
  const [replaceSource, setReplaceSource] = useState<DataSource | null>(null)
  const [search, setSearch] = useState('')
  const editInputRef = useRef<HTMLInputElement>(null)
  const searchInputRef = useRef<HTMLInputElement>(null)
  const closeTimer = useRef<ReturnType<typeof setTimeout>>()
  const closeOnLeave = useRef(false)
  // What pressed last in the sidebar: 'mouse' (also a touchpad), 'touch' or 'pen'.
  const pointer = useRef('')
  // A ref, because a delayed close holds the values of the render that scheduled it.
  const dialogOpenRef = useRef(false)

  const {
    messages,
    isLoading,
    answeringConversationId,
    isDeleting,
    ask,
    stop,
    conversations,
    activeConversationId,
    loadConversation,
    createConversation,
    deleteConversation,
    renameConversation,
    dataSources,
    activeSource,
    schema,
    schemaFailed,
    refreshSchema,
    llmInfo,
    setupStatus,
    saveSetup,
    uploadFile,
    fixUpload,
    confirmUpload,
    deleteUpload,
    removeError,
    dismissRemoveError,
    switchDataSource,
    connectDatabase,
    deleteDatabaseConnection,
    renameColumn,
    dropColumn,
    suggestions,
    fetchSuggestions,
  } = useDatagentra()

  useEffect(() => {
    if (darkMode) document.documentElement.classList.add('dark')
    else document.documentElement.classList.remove('dark')
  }, [darkMode])

  // Zooming or resizing crosses the limits with the page open.
  useEffect(() => {
    const md = window.matchMedia(BELOW_MD)
    const lg = window.matchMedia(BELOW_LG)
    const onMd = () => {
      clearTimeout(closeTimer.current)
      closeOnLeave.current = false
      setSidebarOpen(false)
      // A hidden confirmation must not stay waiting for Escape.
      if (md.matches) setConfirmingId(null)
    }
    const onLg = () => {
      setNarrow(lg.matches)
      setPanelOpen(false)
    }
    md.addEventListener('change', onMd)
    lg.addEventListener('change', onLg)
    return () => {
      md.removeEventListener('change', onMd)
      lg.removeEventListener('change', onLg)
    }
  }, [])

  // After the next render, because the element may be hidden or inert until then.
  const focusSoon = (id: string) => setTimeout(() => document.getElementById(id)?.focus(), 0)

  const cancelClose = () => {
    clearTimeout(closeTimer.current)
    closeOnLeave.current = false
  }

  const closeSidebar = () => {
    cancelClose()
    // A dialog can show up by itself, as the setup wizard does, with a close still pending.
    if (!sidebarOpen || dialogOpenRef.current) return
    setSidebarOpen(false)
    setConfirmingId(null)
    focusSoon('open-sidebar')
  }

  const togglePanel = () => {
    // The panel covers the sidebar, where a confirmation would still take Escape.
    if (narrow && rightCollapsed) setConfirmingId(null)
    if (narrow) setPanelOpen(rightCollapsed)
    else setWideCollapsed(!rightCollapsed)
    focusSoon(rightCollapsed ? 'close-panel' : 'open-panel')
  }

  const panelOverChat = narrow && !rightCollapsed
  const overlayOpen = sidebarOpen || panelOverChat
  const closeOverlay = () => (sidebarOpen ? closeSidebar() : togglePanel())
  // What an overlay covers takes no focus and no clicks.
  const inertIf = (covered: boolean) => (covered ? { inert: '' } : {})
  const dialogOpen = showSettings || showDBConnect || replaceSource !== null || (setupStatus !== null && !setupStatus.configured)
  dialogOpenRef.current = dialogOpen

  useEffect(() => {
    if (!overlayOpen) return
    const onKeyDown = (e: KeyboardEvent) => {
      // An open delete confirmation or dialog is on top, so Escape is for it.
      if (e.key !== 'Escape' || confirmingId || dialogOpen) return
      closeOverlay()
    }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  })

  const toggleDark = () => {
    setDarkMode((d) => {
      localStorage.setItem('theme', d ? 'light' : 'dark')
      return !d
    })
  }

  const activeSourceName =
    dataSources.find((s) => s.id === activeSource?.id)?.name ?? 'E-commerce (default)'

  const notRemoved = dataSources.find((s) => s.id === removeError?.id)

  const conversationTitle =
    conversations.find((c) => c.id === activeConversationId)?.title ?? 'Conversation'

  const searchText = foldText(search)
  const visibleConversations = conversations.filter((c) =>
    c.id === editingConvId || foldText(c.title).includes(searchText))

  const changeSearch = (value: string) => {
    setSearch(value)
    setConfirmingId(null)
  }

  // A new conversation must show up in the list, so it drops the filter. It does so after
  // the reply, or a search typed while waiting would hide the new row.
  const newConversation = async () => {
    closeSidebar()
    await createConversation()
    setSearch('')
  }

  // Closes the confirmation and, if that leaves the focus on nothing, gives it back to the trash icon.
  const cancelDelete = (id: string) => {
    setConfirmingId(null)
    setTimeout(() => {
      if (document.activeElement !== document.body) return
      const trash = document.getElementById(`trash-${id}`)
      // The icon is hidden until its row has the focus, so the row's first button takes it before.
      trash?.closest('.group')?.querySelector('button')?.focus()
      trash?.focus()
    }, 0)
  }

  // Closing at once would hide the row before the second click of a double click, which renames.
  const chooseConversation = (id: string, clicks: number) => {
    loadConversation(id)
    // A screen reader can activate a row again with no press that calls off the last close.
    cancelClose()
    const mouse = pointer.current === 'mouse'
    pointer.current = ''
    // No clicks: the row was activated with the keyboard.
    if (!clicks) closeSidebar()
    else if (clicks === 1 && sidebarOpen) {
      closeOnLeave.current = mouse
      closeTimer.current = setTimeout(closeSidebar, mouse ? SLOWEST_DOUBLE_CLICK_MS : DOUBLE_TAP_MS)
    }
  }

  // Inline rename helpers
  const startEdit = (conv: Conversation) => {
    setEditingConvId(conv.id)
    setEditingTitle(conv.title)
    setTimeout(() => editInputRef.current?.select(), 0)
  }

  const commitEdit = async () => {
    if (editingConvId && editingTitle.trim()) {
      await renameConversation(editingConvId, editingTitle.trim())
    }
    setEditingConvId(null)
  }

  const cancelEdit = () => setEditingConvId(null)

  return (
    <div className={cn('flex h-dvh bg-background text-foreground overflow-hidden', darkMode && 'dark')}>
      {/* ================================================================
          LEFT SIDEBAR — Conversations & Data sources
      ================================================================ */}
      <aside
        id="sidebar"
        {...inertIf(panelOverChat)}
        // Any other use of the sidebar calls off the pending close, as soon as it starts: a press
        // may be released after the delay, and the keyboard moves the focus without a click.
        onPointerDownCapture={(e) => {
          cancelClose()
          pointer.current = e.pointerType
        }}
        onFocusCapture={cancelClose}
        onPointerLeave={() => { if (closeOnLeave.current) closeSidebar() }}
        className={cn(
          'w-60 border-r border-border flex flex-col bg-card flex-shrink-0',
          sidebarOpen ? 'max-md:fixed max-md:inset-y-0 max-md:left-0 max-md:z-30 max-md:shadow-xl' : 'max-md:hidden'
        )}
      >
        {/* Brand header */}
        <div className="h-14 px-4 border-b border-border flex items-center justify-between flex-shrink-0">
          <div className="flex items-center gap-2 min-w-0">
            <img src={logoUrl} alt="Datagentra" className="w-6 h-6 object-contain" />
            <span className="font-semibold text-sm tracking-tight truncate">Datagentra</span>
          </div>
          <div className="flex items-center gap-0.5">
            <button
              onClick={newConversation}
              title="New conversation"
              aria-label="New conversation"
              className="p-1.5 rounded-md text-muted-foreground hover:text-foreground hover:bg-muted transition-colors"
            >
              <Plus className="w-4 h-4" />
            </button>
            {sidebarOpen && (
              <button
                onClick={closeSidebar}
                title="Close"
                aria-label="Close conversations and data sources"
                className="md:hidden p-1.5 rounded-md text-muted-foreground hover:text-foreground hover:bg-muted transition-colors"
                autoFocus
              >
                <X className="w-4 h-4" />
              </button>
            )}
          </div>
        </div>

        {/* Conversations */}
        {/* It scrolls when the window is too short even for the least each list takes. */}
        <div className="flex flex-col flex-1 min-h-0 overflow-y-auto">
          <div className="px-3 pt-3 pb-1.5 flex items-center justify-between flex-shrink-0">
            <p className="text-[10px] font-semibold text-muted-foreground uppercase tracking-[0.08em] px-1">
              Conversations
            </p>
          </div>

          <div className="px-3 pb-1.5 flex-shrink-0">
            <div className="flex items-center gap-1.5 px-2 py-1.5 rounded-md border border-border focus-within:border-accent">
              <Search className="w-3.5 h-3.5 flex-shrink-0 text-muted-foreground" />
              <input
                ref={searchInputRef}
                value={search}
                onChange={(e) => changeSearch(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key !== 'Escape') return
                  // Clearing the filter uses up this Escape: an open delete confirmation stays.
                  if (search) e.stopPropagation()
                  setSearch('')
                }}
                placeholder="Search conversations"
                aria-label="Search conversations"
                className="flex-1 min-w-0 bg-transparent text-xs outline-none placeholder:text-muted-foreground"
              />
              {search && (
                <button
                  onClick={() => { changeSearch(''); searchInputRef.current?.focus() }}
                  title="Clear search"
                  aria-label="Clear search"
                  className="text-muted-foreground hover:text-foreground"
                >
                  <X className="w-3 h-3" />
                </button>
              )}
            </div>
          </div>

          <div className="flex-1 min-h-16 overflow-y-auto px-2 pb-2 space-y-0.5">
            {conversations.length === 0 && (
              <p className="text-[11px] text-muted-foreground px-2 py-2 italic">
                No conversations yet
              </p>
            )}
            {conversations.length > 0 && visibleConversations.length === 0 && (
              <p className="text-[11px] text-muted-foreground px-2 py-2 italic">
                No matching conversations
              </p>
            )}
            {visibleConversations.map((conv) => (
              <div
                key={conv.id}
                className={cn(
                  'group relative flex items-center rounded-md text-xs transition-colors cursor-pointer',
                  conv.id === activeConversationId
                    ? 'bg-accent/10 text-accent font-medium'
                    : 'text-muted-foreground hover:bg-muted hover:text-foreground'
                )}
              >
                {editingConvId === conv.id ? (
                  /* Inline rename input */
                  <div className="flex items-center gap-1 w-full px-2 py-1.5">
                    <input
                      ref={editInputRef}
                      value={editingTitle}
                      onChange={(e) => setEditingTitle(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter') commitEdit()
                        if (e.key === 'Escape') {
                          e.stopPropagation()
                          cancelEdit()
                        }
                      }}
                      className="flex-1 min-w-0 bg-transparent border-b border-accent outline-none text-xs"
                      autoFocus
                    />
                    <button onClick={commitEdit} title="Save" aria-label="Save" className="text-accent hover:text-accent/80">
                      <Check className="w-3 h-3" />
                    </button>
                    <button onClick={cancelEdit} title="Cancel" aria-label="Cancel" className="text-muted-foreground hover:text-foreground">
                      <X className="w-3 h-3" />
                    </button>
                  </div>
                ) : confirmingId === conv.id ? (
                  <ConfirmDelete
                    name={conv.title}
                    disabled={conv.id === answeringConversationId}
                    onConfirm={() => { setConfirmingId(null); deleteConversation(conv.id) }}
                    onCancel={() => cancelDelete(conv.id)}
                    paused={dialogOpen}
                  />
                ) : (
                  /* Normal row */
                  <button
                    onClick={(e) => chooseConversation(conv.id, e.detail)}
                    onDoubleClick={() => startEdit(conv)}
                    className="flex items-center gap-2 px-2 py-1.5 w-full text-left min-w-0 max-md:pr-14"
                  >
                    <MessageSquare className="w-3.5 h-3.5 flex-shrink-0" />
                    <span className="truncate flex-1">{conv.title}</span>
                  </button>
                )}

                {/* Hover actions */}
                {editingConvId !== conv.id && confirmingId !== conv.id && (
                  <div className="absolute right-1 hidden max-md:flex group-hover:flex group-focus-within:flex items-center gap-0.5 bg-inherit">
                    <button
                      onClick={(e) => { e.stopPropagation(); startEdit(conv) }}
                      title="Rename"
                      aria-label="Rename conversation"
                      className="p-1 rounded-md text-muted-foreground hover:text-foreground hover:bg-muted transition-colors"
                    >
                      <Pencil className="w-3 h-3" />
                    </button>
                    <button
                      id={`trash-${conv.id}`}
                      onClick={(e) => { e.stopPropagation(); setConfirmingId(conv.id) }}
                      disabled={conv.id === answeringConversationId}
                      title="Delete"
                      aria-label="Delete conversation"
                      className="disabled:opacity-50 disabled:cursor-not-allowed p-1 rounded-md text-muted-foreground hover:text-destructive hover:bg-destructive/10 transition-colors"
                    >
                      <Trash2 className="w-3 h-3" />
                    </button>
                  </div>
                )}
              </div>
            ))}
          </div>

          {/* Data sources */}
          <div className="border-t border-border px-2 py-3 flex-shrink-0">
            <div className="flex items-center justify-between mb-1.5 px-1">
              <p className="text-[10px] font-semibold text-muted-foreground uppercase tracking-[0.08em]">
                Data sources
              </p>
              <button
                id="connect-database"
                onClick={() => setShowDBConnect(true)}
                title="Connect database"
                aria-label="Connect database"
                className="p-1 rounded-md text-muted-foreground hover:text-foreground hover:bg-muted transition-colors"
              >
                <Plus className="w-3.5 h-3.5" />
              </button>
            </div>
            {removeError && notRemoved && (
              <div role="alert" className="flex gap-1.5 items-start mb-1.5 p-2 rounded-md bg-destructive/5 border border-destructive/25 text-[11px] text-destructive">
                <span className="flex-1 min-w-0 break-words">{`Could not remove ${notRemoved.name}. ${removeError.message}`}</span>
                <button onClick={dismissRemoveError} title="Dismiss" aria-label="Dismiss error" className="p-0.5 rounded-md hover:bg-destructive/10">
                  <X className="w-3 h-3" />
                </button>
              </div>
            )}
            <div className="space-y-0.5 max-h-[min(10rem,25dvh)] overflow-y-auto -mx-1 px-1 py-0.5">
              {dataSources.map((source) => {
                const isConnection = source.type === 'postgres' || source.type === 'mysql'
                const isFile = source.type === 'csv' || source.type === 'xlsx'
                const removable = source.id !== 'sqlite_default'
                if (confirmingId === source.id) {
                  const remove = isConnection ? deleteDatabaseConnection : deleteUpload
                  return (
                    <ConfirmDelete
                      key={source.id}
                      name={source.name}
                      onConfirm={() => { setConfirmingId(null); remove(source.id) }}
                      onCancel={() => cancelDelete(source.id)}
                      paused={dialogOpen}
                    />
                  )
                }
                return (
                  <div
                    key={source.id}
                    className="group relative flex items-center"
                  >
                    <button
                      onClick={() => switchDataSource(source.id)}
                      className={cn(
                        'flex-1 flex items-center gap-2 px-2 py-1.5 rounded-md text-xs font-medium transition-colors text-left min-w-0',
                        // Room for the actions while they show, so they cover neither the name nor the dot.
                        removable && (isFile
                          ? 'max-md:pr-12 [@media(hover:none)]:pr-12 group-hover:pr-12 group-focus-within:pr-12'
                          : 'max-md:pr-7 [@media(hover:none)]:pr-7 group-hover:pr-7 group-focus-within:pr-7'),
                        source.active
                          ? 'bg-accent/10 text-accent'
                          : 'text-muted-foreground hover:bg-muted hover:text-foreground'
                      )}
                    >
                      <Database className="w-3.5 h-3.5 flex-shrink-0" />
                      <span className="truncate">{source.name}</span>
                      {source.active && (
                        <span className="ml-auto w-1.5 h-1.5 rounded-full bg-accent flex-shrink-0" />
                      )}
                    </button>
                    {removable && (
                      // Always there on narrow and touch screens, where nothing can be hovered.
                      <div className="absolute right-1 hidden max-md:flex [@media(hover:none)]:flex group-hover:flex group-focus-within:flex items-center gap-0.5">
                        {isFile && (
                          <button
                            onClick={() => setReplaceSource(source)}
                            title="Replace with a new CSV"
                            aria-label={`Replace ${source.name} with a new CSV`}
                            className="p-1 rounded-md bg-muted text-muted-foreground hover:text-foreground transition-colors"
                          >
                            <Upload className="w-3 h-3" />
                          </button>
                        )}
                        <button
                          id={`trash-${source.id}`}
                          onClick={() => setConfirmingId(source.id)}
                          title={isConnection ? 'Remove connection' : 'Remove file'}
                          aria-label="Remove data source"
                          className="p-1 rounded-md text-muted-foreground hover:text-destructive hover:bg-destructive/10 transition-colors"
                        >
                          <Trash2 className="w-3 h-3" />
                        </button>
                      </div>
                    )}
                  </div>
                )
              })}
            </div>
          </div>
        </div>

        {/* Footer: status + settings + theme toggle */}
        <div className="px-4 py-3 border-t border-border flex items-center justify-between flex-shrink-0">
          <div className="flex items-center gap-2 min-w-0">
            <span
              className={cn(
                'w-1.5 h-1.5 rounded-full flex-shrink-0',
                llmInfo ? 'bg-accent' : 'bg-muted-foreground/50'
              )}
            />
            <span className="text-xs text-muted-foreground truncate" title={llmInfo?.model}>
              {llmInfo
                ? `${llmInfo.provider === 'ollama' ? 'Local' : 'OpenAI'}`
                : 'Connecting...'}
            </span>
          </div>
          <div className="flex items-center gap-0.5">
            <button
              onClick={() => setShowSettings(true)}
              title="LLM settings"
              aria-label="LLM settings"
              className="p-1.5 rounded-md text-muted-foreground hover:text-foreground hover:bg-muted transition-colors"
            >
              <Settings className="w-4 h-4" />
            </button>
            <button
              onClick={toggleDark}
              title={darkMode ? 'Switch to light mode' : 'Switch to dark mode'}
              aria-label={darkMode ? 'Switch to light mode' : 'Switch to dark mode'}
              className="p-1.5 rounded-md text-muted-foreground hover:text-foreground hover:bg-muted transition-colors"
            >
              {darkMode ? <Sun className="w-4 h-4" /> : <Moon className="w-4 h-4" />}
            </button>
          </div>
        </div>
      </aside>

      {/* ================================================================
          MAIN CHAT AREA
      ================================================================ */}
      <main {...inertIf(overlayOpen)} className="relative flex-1 flex flex-col min-w-0">
        {/* One button for the chat and the welcome screen, so it keeps the focus between them. */}
        <button
          id="open-sidebar"
          onClick={() => setSidebarOpen(true)}
          title="Conversations and data sources"
          aria-label="Open conversations and data sources"
          aria-controls="sidebar"
          aria-expanded={sidebarOpen}
          className="md:hidden absolute top-3 left-3 z-10 p-2 rounded-md text-muted-foreground hover:text-foreground hover:bg-muted transition-colors"
        >
          <Menu className="w-4 h-4" />
        </button>
        <button
          id="open-panel"
          onClick={togglePanel}
          title="Schema and SQL"
          aria-label="Open schema and SQL"
          aria-controls="right-panel"
          aria-expanded={!rightCollapsed}
          className="lg:hidden absolute top-3 right-3 z-10 p-2 rounded-md text-muted-foreground hover:text-foreground hover:bg-muted transition-colors"
        >
          <PanelRight className="w-4 h-4" />
        </button>

        {activeConversationId ? (
          <ChatInterface
            messages={messages}
            isLoading={isLoading}
            isDeleting={isDeleting}
            onAsk={ask}
            onStop={stop}
            onNew={newConversation}
            llmInfo={llmInfo}
            activeSourceName={activeSourceName}
            suggestions={suggestions}
            onFetchSuggestions={fetchSuggestions}
            conversationTitle={conversationTitle}
          />
        ) : (
          <div className="flex flex-col items-center justify-center h-full gap-6 text-center px-8">
            {darkMode ? (
              <div className="flex items-center gap-2.5">
                <img src={logoUrl} alt="Datagentra" className="w-10 h-10 object-contain" />
                <span className="text-xl tracking-tight font-semibold text-foreground">
                  DATA<span className="font-normal text-accent">GENTRA</span>
                </span>
              </div>
            ) : (
              <img src={datagentraUrl} alt="Datagentra" className="h-12 object-contain opacity-95" />
            )}
            <div className="space-y-1.5">
              <h1 className="text-xl font-semibold tracking-tight text-foreground">
                Ask your data anything
              </h1>
              <p className="text-sm text-muted-foreground max-w-sm">
                Ask questions in plain English to generate SQL, charts, and summaries.
              </p>
            </div>
            <button
              onClick={newConversation}
              className="flex items-center gap-2 px-4 py-2.5 rounded-lg bg-primary text-primary-foreground text-sm font-medium hover:bg-primary/90 transition-colors active:scale-[0.98]"
            >
              <Plus className="w-4 h-4" />
              New conversation
            </button>
          </div>
        )}
      </main>

      {/* ================================================================
          RIGHT PANEL — Schema Explorer / SQL
      ================================================================ */}
      <aside
        id="right-panel"
        className={cn(
          'border-l border-border flex flex-col bg-card transition-all duration-200 flex-shrink-0',
          rightCollapsed
            ? 'w-12 max-lg:hidden'
            : 'w-72 max-lg:fixed max-lg:inset-y-0 max-lg:right-0 max-lg:z-30 max-lg:shadow-xl'
        )}
      >
        {/* Panel header */}
        <div className="h-14 border-b border-border px-3 flex items-center gap-2 flex-shrink-0">
          {!rightCollapsed && (
            <div className="flex items-center bg-muted/70 p-0.5 rounded-lg">
              {(
                [
                  { id: 'schema', icon: <Database className="w-3.5 h-3.5" />, label: 'Schema' },
                  { id: 'sql',    icon: <Code2 className="w-3.5 h-3.5" />,   label: 'SQL' },
                ] as const
              ).map(({ id, icon, label }) => (
                <button
                  key={id}
                  onClick={() => setRightPanel(id)}
                  className={cn(
                    'flex items-center gap-1.5 px-2.5 py-1.5 rounded-md text-xs font-medium transition-colors',
                    rightPanel === id
                      ? 'bg-card text-foreground shadow-sm'
                      : 'text-muted-foreground hover:text-foreground'
                  )}
                >
                  {icon}
                  {label}
                </button>
              ))}
            </div>
          )}
          <button
            id="close-panel"
            onClick={togglePanel}
            title={rightCollapsed ? 'Expand panel' : 'Collapse panel'}
            aria-label={rightCollapsed ? 'Expand panel' : 'Collapse panel'}
            className="ml-auto p-1 rounded-md hover:bg-muted transition-colors text-muted-foreground hover:text-foreground"
          >
            {rightCollapsed ? <ChevronLeft className="w-4 h-4" /> : <ChevronRight className="w-4 h-4" />}
          </button>
        </div>

        {/* Panel content */}
        {!rightCollapsed && (
          <div className="flex-1 overflow-y-auto">
            {rightPanel === 'schema' && (
              <SchemaExplorer
                // A new source starts with an empty search.
                key={activeSource?.id}
                schema={schema}
                failed={schemaFailed}
                onRetry={refreshSchema}
                onColumnClick={(text) => {
                  window.dispatchEvent(new CustomEvent('insert-text', { detail: text }))
                }}
              />
            )}
            {rightPanel === 'sql' && (
              <SqlHistoryPanel messages={messages} />
            )}
          </div>
        )}
      </aside>

      {overlayOpen && (
        <div
          aria-hidden="true"
          onClick={closeOverlay}
          className="fixed inset-0 z-20 bg-foreground/20 dark:bg-black/55"
        />
      )}

      {/* Setup wizard — shown when LLM is not configured */}
      {setupStatus !== null && !setupStatus.configured && (
        <SetupWizard onSave={saveSetup} />
      )}

      {/* Settings modal */}
      {showSettings && (
        <SettingsModal
          current={setupStatus}
          onSave={saveSetup}
          onClose={() => setShowSettings(false)}
        />
      )}

      {/* Add data source modal */}
      {(showDBConnect || replaceSource) && (
        <AddDataSourceModal
          replaces={replaceSource ?? undefined}
          onClose={() => { setShowDBConnect(false); setReplaceSource(null) }}
          onConnect={connectDatabase}
          onSwitchSource={switchDataSource}
          onUpload={uploadFile}
          onFixUpload={fixUpload}
          onConfirm={confirmUpload}
          onRenameColumn={renameColumn}
          onDropColumn={dropColumn}
          onDiscard={deleteUpload}
        />
      )}
    </div>
  )
}
