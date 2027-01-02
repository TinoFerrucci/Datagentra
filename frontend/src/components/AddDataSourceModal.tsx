import { useState, useCallback, useRef } from 'react'
import type { FormEvent, KeyboardEvent } from 'react'
import { useDropzone } from 'react-dropzone'
import type { FileRejection } from 'react-dropzone'
import {
  X, Database, Loader2, CheckCircle2, AlertCircle,
  Upload, FileSpreadsheet, Trash2, Pencil, Check,
  ChevronDown, ChevronUp, HardDrive,
} from 'lucide-react'
import { cn } from '@/lib/utils'
import { Modal } from '@/components/Modal'
import { ConfirmRejected, CsvSeparatorQuestion } from '@/hooks/useDatagentra'
import type { CsvSeparatorOption, CsvUploadOptions, ExternalConnection, UploadResult } from '@/hooks/useDatagentra'

interface AddDataSourceModalProps {
  onClose: () => void
  onConnect: (params: {
    db_type: string
    host: string
    port: number
    database: string
    user: string
    password: string
    name?: string
  }) => Promise<ExternalConnection>
  onSwitchSource: (sourceId: string) => Promise<void>
  onUpload: (file: File, options?: CsvUploadOptions) => Promise<UploadResult>
  onFixUpload: (sessionId: string, prompt: string) => Promise<UploadResult>
  onConfirm: (sessionId: string, replaces?: string) => Promise<void>
  onRenameColumn: (sessionId: string, oldName: string, newName: string) => Promise<UploadResult>
  onDropColumn: (sessionId: string, columnName: string) => Promise<UploadResult>
  /** Removes a file that was uploaded but is not going to be used. Resolves to why it could not. */
  onDiscard: (sessionId: string) => Promise<string | null>
  /** The uploaded source that a new CSV file takes the place of. */
  replaces?: { id: string; name: string }
}

type Tab = 'local' | 'postgres' | 'mysql'

const TYPE_BADGE = 'bg-muted text-muted-foreground border border-border/60 font-mono'

function getDtypeBadge(): string {
  return TYPE_BADGE
}

type ColInfo = { dtype: string; null_pct: number; min?: number; max?: number; mean?: number; top_values?: string[] }

export function AddDataSourceModal({
  onClose,
  onConnect,
  onSwitchSource,
  onUpload,
  onFixUpload,
  onConfirm,
  onRenameColumn,
  onDropColumn,
  onDiscard,
  replaces,
}: AddDataSourceModalProps) {
  const [tab, setTab] = useState<Tab>('local')
  const [applying, setApplying] = useState(false)
  // The uploaded file that waits in the preview, not yet in use.
  const preview = useRef<string | null>(null)
  // Goes up each time the local tab is left: what answers after that is not in its preview.
  const visit = useRef(0)

  const setPreview = useCallback((sessionId: string | null) => { preview.current = sessionId }, [])
  const watchVisit = useCallback(() => {
    const started = visit.current
    return () => visit.current === started
  }, [])
  const discardPreview = async () => {
    const sessionId = preview.current
    if (!sessionId) return null
    preview.current = null
    return onDiscard(sessionId)
  }
  const leaveLocalTab = () => {
    visit.current++
    discardPreview()
  }
  const close = () => {
    leaveLocalTab()
    onClose()
  }

  return (
    <Modal titleId="add-data-source-title" onClose={applying ? undefined : close} fallbackFocusId="connect-database">
      <div className="w-full max-w-lg bg-card border border-border rounded-xl overflow-hidden">
        <div className="flex items-center justify-between px-5 py-4 border-b border-border">
          <h2 id="add-data-source-title" className="min-w-0 truncate font-semibold text-base tracking-tight">
            {replaces ? `Replace ${replaces.name}` : 'Add data source'}
          </h2>
          <button
            onClick={close}
            title="Close"
            aria-label="Close add data source"
            disabled={applying}
            className="p-1.5 rounded-md hover:bg-muted transition-colors text-muted-foreground hover:text-foreground disabled:opacity-50"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        {/* Tab selector: a source is only replaced by a local file */}
        <div className={cn('flex border-b border-border px-5 pt-3 gap-1', replaces && 'hidden')}>
          {([
            { id: 'local' as const, icon: <HardDrive className="w-4 h-4" />, label: 'Local' },
            { id: 'postgres' as const, icon: <Database className="w-4 h-4" />, label: 'PostgreSQL' },
            { id: 'mysql' as const, icon: <Database className="w-4 h-4" />, label: 'MySQL' },
          ]).map(({ id, icon, label }) => (
            <button
              key={id}
              onClick={() => {
                if (id !== 'local') leaveLocalTab()
                setTab(id)
              }}
              disabled={applying}
              className={cn(
                'flex items-center gap-1.5 px-3 py-2 text-sm font-medium rounded-t-md border-b-2 -mb-px transition-colors disabled:opacity-50',
                tab === id
                  ? 'border-accent text-accent'
                  : 'border-transparent text-muted-foreground hover:text-foreground'
              )}
            >
              {icon}
              {label}
            </button>
          ))}
        </div>

        <div className="max-h-[70vh] overflow-y-auto">
          {tab === 'local' && (
            <LocalTab
              onUpload={onUpload}
              onFixUpload={onFixUpload}
              onConfirm={onConfirm}
              onRenameColumn={onRenameColumn}
              onDropColumn={onDropColumn}
              setPreview={setPreview}
              discardPreview={discardPreview}
              watchVisit={watchVisit}
              onDiscard={onDiscard}
              applying={applying}
              setApplying={setApplying}
              replaces={replaces}
            />
          )}
          {(tab === 'postgres' || tab === 'mysql') && <RemoteTab dbType={tab} onConnect={onConnect} onSwitchSource={onSwitchSource} />}
        </div>
      </div>
    </Modal>
  )
}

// ---------------------------------------------------------------------------
// LOCAL TAB
// ---------------------------------------------------------------------------

type LocalStep = 'drop' | 'uploading' | 'editing' | 'removing' | 'confirming' | 'done'

function LocalTab({
  onUpload,
  onFixUpload,
  onConfirm,
  onRenameColumn,
  onDropColumn,
  setPreview,
  discardPreview,
  watchVisit,
  onDiscard,
  applying,
  setApplying,
  replaces,
}: Pick<AddDataSourceModalProps, 'onUpload' | 'onFixUpload' | 'onConfirm' | 'onRenameColumn' | 'onDropColumn' | 'onDiscard' | 'replaces'> & {
  setPreview: (sessionId: string | null) => void
  discardPreview: () => Promise<string | null>
  /** Tells, when called later, whether the tab has not been left since. */
  watchVisit: () => () => boolean
  applying: boolean
  setApplying: (applying: boolean) => void
}) {
  const [step, setStep] = useState<LocalStep>('drop')
  const [progress, setProgress] = useState(0)
  const [result, setResult] = useState<UploadResult | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [question, setQuestion] = useState<{ file: File; options: CsvSeparatorOption[] } | null>(null)
  const [correction, setCorrection] = useState('')
  const [pendingColumnEdits, setPendingColumnEdits] = useState(0)

  const isEditable = result?.source_type === 'csv' || result?.source_type === 'xlsx'
  const canApply = step === 'editing' && !applying && pendingColumnEdits === 0 && Boolean(correction.trim())

  const upload = useCallback(async (file: File, options?: CsvUploadOptions) => {
    setStep('uploading')
    setError(null)
    // A chosen separator keeps the question until it loads the file.
    if (!options) setQuestion(null)
    setProgress(20)
    const stillHere = watchVisit()
    try {
      const fakeProgress = setInterval(() => setProgress((p) => Math.min(p + 15, 85)), 300)
      const data = await onUpload(file, options).finally(() => clearInterval(fakeProgress))
      // Its preview will never show. A SQLite file has none: it is activated either way.
      if (!stillHere() && data.source_type !== 'sqlite') {
        onDiscard(data.session_id)
        return
      }
      setProgress(100)
      setResult(data)
      setQuestion(null)

      if (data.source_type === 'sqlite') {
        await onConfirm(data.session_id)
        setStep('done')
      } else {
        setPreview(data.session_id)
        setStep('editing')
      }
    } catch (err) {
      if (err instanceof CsvSeparatorQuestion) {
        setQuestion({ file, options: err.options })
      } else {
        setError(err instanceof Error ? err.message : 'Upload failed')
      }
      setStep('drop')
    }
  }, [onUpload, onConfirm, onDiscard, setPreview, watchVisit])

  const onDrop = useCallback((accepted: File[], rejected: FileRejection[] = []) => {
    if (accepted.length + rejected.length > 1) {
      setError('Several files were dropped. Drop only one at a time.')
    } else if (accepted[0]) {
      return upload(accepted[0])
    } else if (rejected[0]) {
      const help = replaces ? 'Only a .csv file can replace a source.' : 'Drop a .csv, .xlsx, .xls or .db file.'
      setError(`${rejected[0].file.name} can't be used. ${help}`)
    }
  }, [upload, replaces])

  const { getRootProps, getInputProps, isDragActive } = useDropzone({
    onDrop,
    accept: replaces ? { 'text/csv': ['.csv'] } : {
      'text/csv': ['.csv'],
      'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': ['.xlsx'],
      'application/vnd.ms-excel': ['.xls'],
      'application/x-sqlite3': ['.db'],
      'application/octet-stream': ['.db'],
    },
    multiple: false,
    disabled: step !== 'drop',
  })

  const handleConfirm = async () => {
    if (!result || applying) return
    setStep('confirming')
    // While it is activated, closing the window must not remove it.
    setPreview(null)
    setError(null)
    const stillHere = watchVisit()
    try {
      await onConfirm(result.session_id, replaces?.id)
      setStep('done')
    } catch (err) {
      if (!stillHere()) return
      if (err instanceof ConfirmRejected) {
        setError(err.message)
        setPreview(result.session_id)
      } else {
        // With no answer the server may be using the file already, so leaving must not remove it.
        setError('The server did not answer, so the file may already be in use. Try again. Cancel keeps it in Data sources.')
      }
      setStep('editing')
    }
  }

  const handleCancel = async () => {
    if (!result) return
    setStep('removing')
    setError(null)
    const stillHere = watchVisit()
    const failure = await discardPreview()
    if (!stillHere()) return
    if (failure) {
      // The preview stays, to try again.
      setError(`Could not remove the file. ${failure}`)
      setPreview(result.session_id)
      setStep('editing')
      return
    }
    setStep('drop')
    setResult(null)
    setCorrection('')
  }

  const handleCorrection = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!result || !isEditable || !canApply) return
    setApplying(true)
    setError(null)
    try {
      setResult(await onFixUpload(result.session_id, correction.trim()))
      setCorrection('')
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not apply the correction.')
    } finally {
      setApplying(false)
    }
  }

  const editColumn = async (edit: () => Promise<UploadResult>) => {
    setPendingColumnEdits((count) => count + 1)
    setError(null)
    try {
      setResult(await edit())
    } finally {
      setPendingColumnEdits((count) => count - 1)
    }
  }

  const getColumnsInfo = (): Record<string, ColInfo> => {
    if (!result) return {}
    const ci = result.columns_info as Record<string, unknown>
    if (ci && typeof Object.values(ci)[0] === 'object' && 'dtype' in ((Object.values(ci)[0] as Record<string, unknown>) ?? {})) {
      return ci as Record<string, ColInfo>
    }
    const firstTable = Object.values(ci)[0]
    if (firstTable && typeof firstTable === 'object') {
      return firstTable as Record<string, ColInfo>
    }
    return {}
  }

  if (step === 'drop' && question) {
    return (
      <SeparatorQuestion
        filename={question.file.name}
        options={question.options}
        error={error}
        onChoose={(options) => upload(question.file, options)}
        onCancel={() => { setQuestion(null); setError(null) }}
      />
    )
  }

  if (step === 'drop') {
    return (
      <div className="p-5 space-y-4">
        <div
          {...getRootProps()}
          className={cn(
            'border-2 border-dashed rounded-xl p-8 text-center cursor-pointer transition-colors',
            isDragActive
              ? 'border-accent bg-accent/5'
              : 'border-border hover:border-accent/50 hover:bg-muted/50'
          )}
        >
          <input {...getInputProps()} />
          <Upload className="w-10 h-10 mx-auto mb-3 text-muted-foreground" />
          <p className="text-sm font-medium">{replaces ? 'Drop the new CSV file here or click to browse' : 'Drop your file here or click to browse'}</p>
          <p className="text-xs text-muted-foreground mt-1">{replaces ? '.csv' : '.csv · .xlsx · .db (SQLite)'}</p>
          <p className="text-[11px] text-muted-foreground mt-1">Max 50 MB</p>
        </div>
        {error && (
          <div role="alert" className="flex gap-2 items-start p-3 rounded-lg bg-destructive/5 border border-destructive/25 text-sm text-destructive">
            <AlertCircle className="w-4 h-4 mt-0.5 flex-shrink-0" />
            <span className="min-w-0 break-words">{error}</span>
          </div>
        )}
      </div>
    )
  }

  if (step === 'uploading') {
    return (
      <div className="p-5 space-y-3">
        <div className="flex items-center gap-2 text-sm text-muted-foreground">
          <Loader2 className="w-4 h-4 animate-spin" />
          Uploading and analyzing...
        </div>
        <div className="w-full bg-muted rounded-full h-2">
          <div className="h-2 rounded-full bg-accent transition-all duration-300" style={{ width: `${progress}%` }} />
        </div>
      </div>
    )
  }

  if (step === 'done') {
    return (
      <div className="p-5 flex flex-col items-center gap-3 py-10">
        <CheckCircle2 className="w-10 h-10 text-accent" />
        <p className="text-sm font-medium text-accent">Source activated</p>
      </div>
    )
  }

  // step === 'editing' | 'removing' | 'confirming'
  const cols = getColumnsInfo()
  const colEntries = Object.entries(cols)

  return (
    <div className="p-5 space-y-4">
      {/* File info */}
      <div className="flex items-center gap-2 text-sm">
        {result?.source_type === 'csv' || result?.source_type === 'xlsx' ? (
          <FileSpreadsheet className="w-4 h-4 text-accent" />
        ) : (
          <Database className="w-4 h-4 text-muted-foreground" />
        )}
        <span className="font-medium truncate">{result?.filename}</span>
        <span className="text-xs text-muted-foreground ml-auto tabular-nums">
          {colEntries.length} columns
        </span>
      </div>

      {error && (
        <div role="alert" className="flex gap-2 items-start p-3 rounded-lg bg-destructive/5 border border-destructive/25 text-xs text-destructive">
          <AlertCircle className="w-4 h-4 mt-0.5 flex-shrink-0" />
          <span className="min-w-0 break-words">{error}</span>
        </div>
      )}

      {isEditable && (
        <form onSubmit={handleCorrection} className="min-w-0 space-y-2">
          <label htmlFor="upload-correction" className="block text-sm font-medium">Describe a correction</label>
          <p id="upload-correction-examples" className="text-xs text-muted-foreground">
            Try “Rename Amount to Revenue”, “Delete Notes”, “Convert Order Date to a date”, or “Fill empty Quantity values with 0”.
          </p>
          <div className="flex gap-2">
            <input
              id="upload-correction"
              aria-describedby="upload-correction-examples"
              type="text"
              value={correction}
              onChange={(event) => setCorrection(event.target.value)}
              readOnly={applying || step === 'confirming'}
              className={cn(INPUT_CLASS, 'min-w-0 font-sans')}
            />
            <button
              type="submit"
              disabled={!canApply}
              className="flex shrink-0 items-center gap-2 rounded-lg bg-primary px-3 py-2 text-sm font-medium text-primary-foreground hover:bg-primary/90 disabled:opacity-50"
            >
              {applying && <Loader2 aria-hidden="true" className="h-4 w-4 animate-spin" />}
              <span role="status">{applying ? 'Applying…' : 'Apply'}</span>
            </button>
          </div>
        </form>
      )}

      {/* Column editor */}
      {isEditable && (
        <fieldset disabled={applying || step === 'removing'} className="min-w-0 space-y-1 disabled:opacity-60">
          <legend className="text-[10px] font-semibold text-muted-foreground uppercase tracking-[0.08em]">
            Columns ({colEntries.length})
          </legend>
          <div className="divide-y divide-border rounded-lg border border-border overflow-hidden">
            {colEntries.map(([colName, info]) => (
              <ColumnRow
                key={colName}
                name={colName}
                info={info}
                onRename={(oldName, newName) => editColumn(() => onRenameColumn(result!.session_id, oldName, newName))}
                onDrop={(col) => editColumn(() => onDropColumn(result!.session_id, col))}
                onError={(msg) => setError(msg)}
              />
            ))}
          </div>
        </fieldset>
      )}

      {/* Preview */}
      {result && result.preview_rows.length > 0 && (
        <PreviewRows rows={result.preview_rows} />
      )}

      {/* Actions */}
      <div className="flex gap-2 pt-2">
        <button
          onClick={handleCancel}
          // A column edit that ends late would bring this file back over the next one.
          disabled={applying || pendingColumnEdits > 0 || step !== 'editing'}
          className="flex-1 px-4 py-2.5 rounded-lg border border-border text-sm font-medium hover:bg-muted transition-colors disabled:opacity-50"
        >
          {step === 'removing' ? 'Removing...' : 'Cancel'}
        </button>
        <button
          onClick={handleConfirm}
          disabled={applying || step !== 'editing'}
          className="flex-1 px-4 py-2.5 rounded-lg bg-primary hover:bg-primary/90 text-primary-foreground text-sm font-medium transition-colors active:scale-[0.98] disabled:opacity-50 flex items-center justify-center gap-2"
        >
          {step === 'confirming' ? <Loader2 className="w-4 h-4 animate-spin" /> : null}
          {step === 'confirming' ? 'Activating...' : replaces ? 'Replace source' : 'Use this source'}
        </button>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// CSV SEPARATOR QUESTION
// ---------------------------------------------------------------------------

const SEPARATOR_NAMES = { comma: 'Comma', semicolon: 'Semicolon', tab: 'Tab' }

function SeparatorQuestion({
  filename,
  options,
  error,
  onChoose,
  onCancel,
}: {
  filename: string
  options: CsvSeparatorOption[]
  error: string | null
  onChoose: (options: CsvUploadOptions) => Promise<void>
  onCancel: () => void
}) {
  // A blank line with tabs on top makes two tab readings.
  const twoTabs = options.filter((option) => option.separator === 'tab').length > 1

  return (
    <div className="p-5 space-y-4">
      <div className="space-y-1">
        <h3 className="text-sm font-medium">Which table looks right?</h3>
        <p className="text-xs text-muted-foreground break-words">
          The separator of <span className="font-medium">{filename}</span> is not clear, so nothing has been loaded. The best match comes first.
        </p>
        <p className="text-xs text-muted-foreground">
          If there is a title above the table, no option will look right: cancel, delete the lines above the column names and upload the file again.
        </p>
      </div>

      {error && (
        <div role="alert" className="flex gap-2 items-start p-3 rounded-lg bg-destructive/5 border border-destructive/25 text-sm text-destructive">
          <AlertCircle className="w-4 h-4 mt-0.5 flex-shrink-0" />
          <span className="min-w-0 break-words">{error}</span>
        </div>
      )}

      {options.map((option, index) => {
        const blank = twoTabs && option.separator === 'tab' ? ` (${option.skip_blank_header ? 'skip' : 'keep'} blank header)` : ''
        const name = `${SEPARATOR_NAMES[option.separator]}${blank}`
        const mismatched = option.mismatched_rows
        return (
          <section key={name} aria-label={name} className="rounded-lg border border-border overflow-hidden">
            <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 bg-muted/60">
              <div>
                <h4 className="text-xs font-medium">{name}</h4>
                <p className="text-[11px] text-muted-foreground">
                  {`${option.columns.length} ${option.columns.length === 1 ? 'column' : 'columns'} · ${
                    mismatched === 0 ? 'all sample rows match' : `${mismatched} sample ${mismatched === 1 ? 'row does' : 'rows do'} not match`
                  }`}
                </p>
                {option.problem && <p className="text-[11px] text-destructive">{option.problem}</p>}
                {option.converted === false && !option.problem && (
                  <p className="text-[11px] text-muted-foreground">
                    Values are shown as written in the file, not converted. The rest of the file is checked after you choose.
                  </p>
                )}
              </div>
              <button
                type="button"
                autoFocus={index === 0}
                disabled={option.problem !== null}
                onClick={() => onChoose({ separator: option.separator, skipBlankHeader: option.skip_blank_header })}
                className="px-3 py-1.5 rounded-lg border border-border bg-background text-xs font-medium hover:bg-muted focus-visible:ring-2 focus-visible:ring-accent disabled:opacity-50 transition-colors"
              >
                {`Use ${name.toLowerCase()}`}
              </button>
            </div>
            <div
              tabIndex={0}
              role="region"
              aria-label={`Preview with ${name.toLowerCase()}`}
              className="overflow-x-auto focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent"
            >
              <table className="w-full text-[11px] font-mono tabular-nums">
                <thead className="bg-muted">
                  <tr>
                    {option.columns.map((column, i) => (
                      <th key={i} className="px-2 py-1.5 text-left font-medium text-muted-foreground whitespace-nowrap">{column}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {option.rows.map((row, i) => (
                    <tr key={i} className="border-t border-border">
                      {row.map((cell, j) => (
                        <td key={j} className="px-2 py-1.5 text-muted-foreground whitespace-nowrap">
                          {cell === '' ? <span className="italic opacity-40">—</span> : String(cell)}
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        )
      })}

      <button
        type="button"
        onClick={onCancel}
        className="w-full px-4 py-2.5 rounded-lg border border-border text-sm font-medium hover:bg-muted focus-visible:ring-2 focus-visible:ring-accent transition-colors"
      >
        Cancel
      </button>
    </div>
  )
}

// ---------------------------------------------------------------------------
// COLUMN ROW (editable rename + delete)
// ---------------------------------------------------------------------------

function ColumnRow({
  name,
  info,
  onRename,
  onDrop,
  onError,
}: {
  name: string
  info: ColInfo
  onRename: (oldName: string, newName: string) => Promise<void>
  onDrop: (col: string) => Promise<void>
  onError: (msg: string) => void
}) {
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState(name)
  const [loading, setLoading] = useState(false)
  const [cancelled, setCancelled] = useState(false)

  // Closes the field without renaming, and gives the focus back to the pencil that opened it.
  const cancelRename = () => {
    setCancelled(true)
    setEditing(false)
    setDraft(name)
  }

  const commitRename = async () => {
    if (loading) return
    const trimmed = draft.trim()
    if (!trimmed || trimmed === name) { cancelRename(); return }
    setLoading(true)
    try {
      await onRename(name, trimmed)
      setEditing(false)
    } catch (err) {
      onError(err instanceof Error ? err.message : `Failed to rename "${name}"`)
      setDraft(name)
    } finally {
      setLoading(false)
    }
  }

  const handleDrop = async () => {
    setLoading(true)
    try {
      await onDrop(name)
    } catch (err) {
      onError(err instanceof Error ? err.message : `Failed to drop "${name}"`)
    } finally {
      setLoading(false)
    }
  }

  // Escape cancels only this rename, from the field or from its two buttons.
  const cancelOnEscape = (e: KeyboardEvent) => {
    if (e.key !== 'Escape') return
    // Used up here, so the window stays open.
    e.stopPropagation()
    cancelRename()
  }

  return (
    <div className="flex items-center gap-2 px-3 py-2 text-xs group bg-background">
      {editing ? (
        <div className="flex items-center gap-1 flex-1 min-w-0" onKeyDown={cancelOnEscape}>
          <input
            aria-label={`New name for ${name}`}
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => {
              // The focus may move to the pencil during this key, and Enter would press it.
              if (e.key === 'Enter') { e.preventDefault(); commitRename() }
              cancelOnEscape(e)
            }}
            className="flex-1 min-w-0 bg-transparent border-b border-accent outline-none font-mono text-sm"
            autoFocus
            // Not disabled while renaming: losing the focus, Escape would close the window.
            readOnly={loading}
          />
          <button onClick={commitRename} aria-disabled={loading} title="Confirm rename" aria-label="Confirm rename" className="text-accent hover:text-accent/80 flex-shrink-0">
            {loading ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Check className="w-3.5 h-3.5" />}
          </button>
          <button onClick={cancelRename} title="Cancel rename" aria-label="Cancel rename" className="text-muted-foreground hover:text-foreground flex-shrink-0">
            <X className="w-3.5 h-3.5" />
          </button>
        </div>
      ) : (
        <>
          <span className="font-mono text-foreground font-medium flex-1 truncate">{name}</span>
          <span className={cn('px-1.5 py-0.5 rounded text-[10px] flex-shrink-0', getDtypeBadge())}>
            {info.dtype}
          </span>
          {info.null_pct > 0 && (
            <span className="text-[10px] text-amber-600 dark:text-amber-400 flex-shrink-0 tabular-nums">{info.null_pct}% null</span>
          )}
          <div className="flex items-center gap-0.5 flex-shrink-0 opacity-0 group-hover:opacity-100 group-focus-within:opacity-100 transition-opacity">
            <button
              onClick={() => { setEditing(true); setDraft(name) }}
              title="Rename column"
              aria-label="Rename column"
              autoFocus={cancelled}
              className="p-0.5 rounded-md text-muted-foreground hover:text-foreground hover:bg-muted"
            >
              <Pencil className="w-3 h-3" />
            </button>
            <button
              onClick={handleDrop}
              title="Delete column"
              aria-label="Delete column"
              disabled={loading}
              className="p-0.5 rounded-md text-muted-foreground hover:text-destructive hover:bg-destructive/10"
            >
              {loading ? <Loader2 className="w-3 h-3 animate-spin" /> : <Trash2 className="w-3 h-3" />}
            </button>
          </div>
        </>
      )}
    </div>
  )
}

// ---------------------------------------------------------------------------
// PREVIEW ROWS
// ---------------------------------------------------------------------------

function PreviewRows({ rows }: { rows: Record<string, unknown>[] }) {
  const [open, setOpen] = useState(false)
  return (
    <div className="rounded-lg border border-border overflow-hidden">
      <button
        onClick={() => setOpen(!open)}
        aria-expanded={open}
        className="w-full flex items-center justify-between px-3 py-2 bg-muted/60 text-xs font-medium hover:bg-muted/80 transition-colors"
      >
        Preview (first {rows.length} rows)
        {open ? <ChevronUp className="w-3.5 h-3.5 text-muted-foreground" /> : <ChevronDown className="w-3.5 h-3.5 text-muted-foreground" />}
      </button>
      {open && (
        <div className="overflow-auto max-h-40">
          <table className="w-full text-[11px] font-mono tabular-nums">
            <thead className="bg-muted sticky top-0">
              <tr>
                {Object.keys(rows[0]).map((col) => (
                  <th key={col} className="px-2 py-1.5 text-left font-medium text-muted-foreground whitespace-nowrap">{col}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((row, i) => (
                <tr key={i} className="border-t border-border">
                  {Object.values(row).map((v, j) => (
                    <td key={j} className="px-2 py-1.5 text-muted-foreground whitespace-nowrap">
                      {v === null || v === '' ? <span className="italic opacity-40">—</span> : String(v)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}

// ---------------------------------------------------------------------------
// REMOTE TAB (PostgreSQL / MySQL)
// ---------------------------------------------------------------------------

const DEFAULT_PORTS: Record<string, number> = { postgres: 5432, mysql: 3306 }

const INPUT_CLASS =
  'w-full px-3 py-2.5 rounded-lg border border-border bg-background text-sm outline-none focus:border-accent focus:ring-2 focus:ring-accent/15 font-mono transition-colors'

function RemoteTab({
  dbType,
  onConnect,
  onSwitchSource,
}: {
  dbType: 'postgres' | 'mysql'
  onConnect: AddDataSourceModalProps['onConnect']
  onSwitchSource: AddDataSourceModalProps['onSwitchSource']
}) {
  const [host, setHost] = useState('localhost')
  const [port, setPort] = useState(DEFAULT_PORTS[dbType])
  const [database, setDatabase] = useState('')
  const [user, setUser] = useState('')
  const [password, setPassword] = useState('')
  const [name, setName] = useState('')

  const [connecting, setConnecting] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [success, setSuccess] = useState(false)

  const canConnect = host.trim() && database.trim() && user.trim()

  const handleConnect = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!canConnect || connecting) return
    setConnecting(true)
    setError(null)
    try {
      const conn = await onConnect({
        db_type: dbType,
        host: host.trim(),
        port,
        database: database.trim(),
        user: user.trim(),
        password,
        name: name.trim() || undefined,
      })
      setSuccess(true)
      setTimeout(async () => {
        await onSwitchSource(conn.id)
      }, 500)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Connection failed.')
    } finally {
      setConnecting(false)
    }
  }

  if (success) {
    return (
      <div className="p-5 flex flex-col items-center gap-3 py-10">
        <CheckCircle2 className="w-10 h-10 text-accent" />
        <p className="text-sm font-medium text-accent">Connected successfully</p>
      </div>
    )
  }

  return (
    <form onSubmit={handleConnect} className="p-5 space-y-4">
      <div className="grid grid-cols-3 gap-3">
        <div className="col-span-2 space-y-2">
          <label htmlFor="db-host" className="text-sm font-medium">Host</label>
          <input
            id="db-host"
            type="text" value={host} onChange={(e) => setHost(e.target.value)}
            placeholder="localhost"
            className={INPUT_CLASS}
          />
        </div>
        <div className="space-y-2">
          <label htmlFor="db-port" className="text-sm font-medium">Port</label>
          <input
            id="db-port"
            type="number" value={port} onChange={(e) => setPort(Number(e.target.value))}
            className={INPUT_CLASS}
          />
        </div>
      </div>

      <div className="space-y-2">
        <label htmlFor="db-database" className="text-sm font-medium">Database</label>
        <input
          id="db-database"
          type="text" value={database} onChange={(e) => setDatabase(e.target.value)}
          placeholder="my_database"
          className={INPUT_CLASS}
        />
      </div>

      <div className="grid grid-cols-2 gap-3">
        <div className="space-y-2">
          <label htmlFor="db-user" className="text-sm font-medium">User</label>
          <input
            id="db-user"
            type="text" value={user} onChange={(e) => setUser(e.target.value)}
            placeholder="root"
            className={INPUT_CLASS}
          />
        </div>
        <div className="space-y-2">
          <label htmlFor="db-password" className="text-sm font-medium">Password</label>
          <input
            id="db-password"
            type="password" value={password} onChange={(e) => setPassword(e.target.value)}
            placeholder="••••••••"
            className={INPUT_CLASS}
          />
        </div>
      </div>

      <div className="space-y-2">
        <label htmlFor="db-name" className="text-sm font-medium">
          Display name <span className="text-muted-foreground font-normal">(optional)</span>
        </label>
        <input
          id="db-name"
          type="text" value={name} onChange={(e) => setName(e.target.value)}
          placeholder="e.g. Production DB"
          className={cn(INPUT_CLASS, 'font-sans')}
        />
      </div>

      {error && (
        <div role="alert" className="flex items-start gap-2 rounded-lg border border-destructive/25 bg-destructive/5 px-4 py-3 text-sm text-destructive">
          <AlertCircle className="w-4 h-4 mt-0.5 flex-shrink-0" />
          <span>{error}</span>
        </div>
      )}

      <button
        type="submit"
        disabled={!canConnect}
        // Not disabled while connecting, so it keeps the focus; handleConnect does not send twice.
        aria-disabled={connecting}
        className={cn(
          'w-full px-5 py-2.5 rounded-lg text-sm font-medium transition-colors active:scale-[0.98] flex items-center justify-center gap-2',
          canConnect && !connecting
            ? 'bg-primary hover:bg-primary/90 text-primary-foreground'
            : 'bg-muted text-muted-foreground cursor-not-allowed'
        )}
      >
        {connecting ? <><Loader2 className="w-4 h-4 animate-spin" /> Connecting...</> : 'Connect'}
      </button>
    </form>
  )
}
