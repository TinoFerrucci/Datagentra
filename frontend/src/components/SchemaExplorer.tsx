import { useRef, useState } from 'react'
import { ChevronDown, ChevronRight, Table2, Rows3, Key, Link, GitFork, Search, X } from 'lucide-react'
import { foldText } from '@/lib/utils'
import type { SchemaTable, SchemaColumn } from '@/hooks/useDatagentra'

interface SchemaExplorerProps {
  schema: Record<string, SchemaTable>
  onColumnClick?: (text: string) => void
  /** Whether the schema could not be loaded. */
  failed?: boolean
  onRetry?: () => void
}

// ── Type helpers ──────────────────────────────────────────────────────────────

function normalizeType(type: string): string {
  const u = type.toUpperCase()
  if (u.includes('INT'))                                              return 'INT'
  if (u.includes('FLOAT') || u.includes('REAL') || u.includes('NUMERIC') || u.includes('DECIMAL')) return 'FLOAT'
  if (u.includes('VARCHAR') || u.includes('TEXT') || u.includes('CHAR')) return 'TEXT'
  if (u.includes('TIMESTAMP'))                                        return 'TIMESTAMP'
  if (u.includes('DATE'))                                             return 'DATE'
  if (u.includes('BOOL'))                                             return 'BOOL'
  return u.split('(')[0]
}

// ── Column row ────────────────────────────────────────────────────────────────

function ColumnRow({ col, onColumnClick }: { col: SchemaColumn; onColumnClick?: (t: string) => void }) {
  return (
    <button
      onClick={() => onColumnClick?.(col.name)}
      className="w-full flex items-center gap-1.5 px-3 py-1.5 text-xs rounded-md hover:bg-muted transition-colors group text-left"
      title={col.fk ? `FK → ${col.fk.ref_table}.${col.fk.ref_column}` : `Click to insert "${col.name}"`}
    >
      {/* PK / FK icon */}
      {col.is_pk ? (
        <Key className="w-3 h-3 text-amber-500 flex-shrink-0" />
      ) : col.fk ? (
        <Link className="w-3 h-3 text-accent flex-shrink-0" />
      ) : (
        <span className="w-3 flex-shrink-0" />
      )}

      <span className="flex-1 text-muted-foreground group-hover:text-foreground truncate font-mono">
        {col.name}
      </span>

      {/* FK badge */}
      {col.fk && (
        <span className="text-[10px] text-accent font-mono flex-shrink-0 truncate max-w-[60px]">
          →{col.fk.ref_table}
        </span>
      )}

      {/* Type badge */}
      <span className="px-1.5 py-0.5 rounded bg-muted text-muted-foreground border border-border/60 font-mono text-[10px] flex-shrink-0">
        {normalizeType(col.type)}
      </span>
    </button>
  )
}

// ── Relations panel ───────────────────────────────────────────────────────────

interface Relation {
  from_table: string
  from_col: string
  to_table: string
  to_col: string
}

function RelationsPanel({ relations }: { relations: Relation[] }) {
  const [open, setOpen] = useState(false)
  if (relations.length === 0) return null
  return (
    <div className="border-t border-border mt-1">
      <button
        onClick={() => setOpen(o => !o)}
        className="w-full flex items-center gap-2 px-3 py-2 text-xs font-medium text-muted-foreground hover:text-foreground hover:bg-muted transition-colors"
      >
        <GitFork className="w-3.5 h-3.5 flex-shrink-0" />
        <span className="flex-1 text-left">Relationships ({relations.length})</span>
        {open ? <ChevronDown className="w-3.5 h-3.5" /> : <ChevronRight className="w-3.5 h-3.5" />}
      </button>
      {open && (
        <div className="px-3 pb-3 space-y-1.5">
          {relations.map((r, i) => (
            <div key={i} className="flex items-center gap-1 text-[10px] text-muted-foreground font-mono">
              <span className="text-foreground font-medium">{r.from_table}</span>
              <span>.{r.from_col}</span>
              <span className="text-accent mx-0.5">→</span>
              <span className="text-foreground font-medium">{r.to_table}</span>
              <span>.{r.to_col}</span>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}

// ── Main component ────────────────────────────────────────────────────────────

export function SchemaExplorer({ schema, onColumnClick, failed, onRetry }: SchemaExplorerProps) {
  const [expanded, setExpanded] = useState<Record<string, boolean>>({})
  const [search, setSearch] = useState('')
  // Tables opened or closed during a search, apart from `expanded` so that clearing restores it.
  const [searchOpen, setSearchOpen] = useState<Record<string, boolean>>({})
  const searchInputRef = useRef<HTMLInputElement>(null)

  const changeSearch = (value: string) => {
    setSearch(value)
    setSearchOpen({})
  }

  const tables = Object.entries(schema)

  if (tables.length === 0 && failed) {
    return (
      <div className="px-4 py-6 text-center text-sm text-muted-foreground space-y-3">
        <p role="alert">Could not load the schema.</p>
        <button
          onClick={onRetry}
          className="px-3 py-1.5 rounded-lg border border-border text-xs font-medium hover:bg-muted transition-colors"
        >
          Try again
        </button>
      </div>
    )
  }

  if (tables.length === 0) {
    return <div className="px-4 py-6 text-center text-sm text-muted-foreground">No schema available</div>
  }

  // Collect all FK relations for the panel
  const relations: Relation[] = []
  for (const [tableName, tableInfo] of tables) {
    for (const col of tableInfo.columns) {
      if (col.fk) {
        relations.push({ from_table: tableName, from_col: col.name, to_table: col.fk.ref_table, to_col: col.fk.ref_column })
      }
    }
  }

  const searchText = foldText(search)
  // A table whose name matches lists all its columns; any other, only the matching ones.
  const visibleTables = tables.flatMap(([tableName, tableInfo]) => {
    const nameMatches = foldText(tableName).includes(searchText)
    const matches = tableInfo.columns.filter(c => foldText(c.name).includes(searchText))
    if (!nameMatches && matches.length === 0) return []
    return [{ tableName, tableInfo, columns: nameMatches ? tableInfo.columns : matches, hasMatch: matches.length > 0 }]
  })

  return (
    <div className="flex flex-col h-full">
      <div className="px-3 pt-3 flex-shrink-0">
        <div className="flex items-center gap-1.5 px-2 py-1.5 rounded-md border border-border focus-within:border-accent">
          <Search className="w-3.5 h-3.5 flex-shrink-0 text-muted-foreground" />
          <input
            ref={searchInputRef}
            value={search}
            onChange={(e) => changeSearch(e.target.value)}
            onKeyDown={(e) => {
              if (e.key !== 'Escape' || !search) return
              // Clearing the search uses up this Escape: the panel over the chat stays open.
              e.stopPropagation()
              changeSearch('')
            }}
            placeholder="Search tables and columns"
            aria-label="Search tables and columns"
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

      <div className="flex-1 overflow-y-auto space-y-0.5 py-2">
        {visibleTables.length === 0 && (
          <p className="px-4 py-4 text-center text-sm text-muted-foreground">No matching tables or columns</p>
        )}
        {visibleTables.map(({ tableName, tableInfo, columns, hasMatch }) => {
          const isOpen = searchText ? searchOpen[tableName] ?? hasMatch : !!expanded[tableName]
          const toggle = () => {
            const set = searchText ? setSearchOpen : setExpanded
            set(prev => ({ ...prev, [tableName]: !isOpen }))
          }
          const fkCount = tableInfo.columns.filter(c => c.fk).length
          return (
            <div key={tableName}>
              <button
                onClick={toggle}
                className="w-full flex items-center gap-2 px-3 py-2 text-sm rounded-md hover:bg-muted transition-colors group"
              >
                {isOpen
                  ? <ChevronDown className="w-3.5 h-3.5 text-muted-foreground flex-shrink-0" />
                  : <ChevronRight className="w-3.5 h-3.5 text-muted-foreground flex-shrink-0" />}
                <Table2 className="w-3.5 h-3.5 text-muted-foreground group-hover:text-accent transition-colors flex-shrink-0" />
                <span className="font-medium flex-1 text-left truncate text-sm">{tableName}</span>
                {/* FK/PK indicators on hover */}
                <span className="flex items-center gap-1 opacity-0 group-hover:opacity-100 transition-opacity">
                  {fkCount > 0 && (
                    <span className="text-[10px] text-accent flex items-center gap-0.5">
                      <Link className="w-2.5 h-2.5" />{fkCount}
                    </span>
                  )}
                  <span className="text-[10px] text-muted-foreground flex items-center gap-0.5 tabular-nums font-mono">
                    <Rows3 className="w-3 h-3" />
                    {tableInfo.row_count?.toLocaleString() ?? '?'}
                  </span>
                </span>
              </button>

              {isOpen && (
                <div className="ml-4 mb-1 border-l border-border/50 pl-1">
                  {columns.map(col => (
                    <ColumnRow key={col.name} col={col} onColumnClick={onColumnClick} />
                  ))}
                </div>
              )}
            </div>
          )
        })}
      </div>

      <RelationsPanel relations={relations} />
    </div>
  )
}
