import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, expect, it, vi } from 'vitest'
import { AddDataSourceModal } from '@/components/AddDataSourceModal'
import { CsvSeparatorQuestion, useDatagentra } from '@/hooks/useDatagentra'

type KeyEvent = { key: string; preventDefault: () => void; stopPropagation: () => void }

const { slots, cursor, dropzone, clicks, editName, correction, keys } = vi.hoisted(() => ({
  // What hears a key in the window, in the row of a rename and in its field.
  keys: {
    dialog: undefined as ((event: KeyEvent) => void) | undefined,
    row: undefined as ((event: KeyEvent) => void) | undefined,
    field: undefined as ((event: KeyEvent) => void) | undefined,
  },
  slots: [] as { value: unknown }[],
  cursor: { index: 0 },
  dropzone: vi.fn<(options: { onDrop: (files: File[], rejected?: { file: File }[]) => Promise<void> }) => void>(),
  clicks: new Map<string, () => Promise<void>>(),
  editName: { current: undefined as ((event: { target: { value: string } }) => void) | undefined },
  correction: {
    change: undefined as ((event: { target: { value: string } }) => void) | undefined,
    submit: undefined as ((event: { preventDefault: () => void }) => Promise<void>) | undefined,
  },
}))

vi.mock('@/lib/logger', () => ({ logger: { info: vi.fn(), error: vi.fn() } }))

vi.mock('react', async (importOriginal) => ({
  ...await importOriginal<typeof import('react')>(),
  useState: (initial: unknown) => {
    const index = cursor.index++
    if (index === slots.length) slots.push({ value: initial })
    const slot = slots[index]
    return [slot.value, (next: unknown) => {
      slot.value = typeof next === 'function' ? next(slot.value) : next
    }]
  },
  // A ref keeps its object from one render to the next, as in React.
  useRef: (initial: unknown) => {
    const index = cursor.index++
    if (index === slots.length) slots.push({ value: { current: initial } })
    return slots[index].value
  },
}))

vi.mock('react-dropzone', () => ({
  useDropzone: (options: Parameters<typeof dropzone>[0]) => {
    dropzone(options)
    return { getRootProps: () => ({}), getInputProps: () => ({ type: 'file' }), isDragActive: false }
  },
}))

vi.mock('react/jsx-dev-runtime', async (importOriginal) => {
  const runtime = await importOriginal<typeof import('react/jsx-dev-runtime')>()
  return {
    ...runtime,
    jsxDEV: (...args: Parameters<typeof runtime.jsxDEV>) => {
      const props = args[1] as {
        children?: unknown
        onClick?: () => Promise<void>
        id?: string
        onChange?: typeof correction.change
        onSubmit?: typeof correction.submit
        'aria-expanded'?: boolean
        'aria-label'?: string
        onKeyDown?: typeof keys.field
      }
      if (args[0] === 'dialog') keys.dialog = props.onKeyDown
      if (args[0] === 'div' && props.onKeyDown) keys.row = props.onKeyDown
      if (args[0] === 'input' && props.onKeyDown) keys.field = props.onKeyDown
      if (args[0] === 'button') {
        const { children, onClick, 'aria-label': label } = props
        // A button with a spinner has its text as the last child.
        const name = label ?? (Array.isArray(children) ? children[children.length - 1] : children)
        if (typeof name === 'string' && onClick) clicks.set(name, onClick)
        if (props['aria-expanded'] !== undefined && onClick) clicks.set('Preview', onClick)
      } else if (args[0] === 'input' && props.id === 'upload-correction') {
        correction.change = props.onChange
      } else if (args[0] === 'input') {
        editName.current = props.onChange
      } else if (args[0] === 'form') {
        correction.submit = props.onSubmit
      }
      return runtime.jsxDEV(...args)
    },
  }
})

function UploadDialog({ replaces, onClose = () => {}, onUpload }: {
  replaces?: { id: string; name: string }
  onClose?: () => void
  onUpload?: ReturnType<typeof useDatagentra>['uploadFile']
}) {
  const upload = useDatagentra()
  return (
    <AddDataSourceModal
      replaces={replaces}
      onClose={onClose}
      onConnect={upload.connectDatabase}
      onSwitchSource={upload.switchDataSource}
      onUpload={onUpload ?? upload.uploadFile}
      onFixUpload={upload.fixUpload}
      onConfirm={upload.confirmUpload}
      onRenameColumn={upload.renameColumn}
      onDropColumn={upload.dropColumn}
      onDiscard={upload.deleteUpload}
    />
  )
}

function render(
  replaces?: { id: string; name: string },
  onClose?: () => void,
  onUpload?: ReturnType<typeof useDatagentra>['uploadFile'],
) {
  cursor.index = 0
  keys.row = undefined
  keys.field = undefined
  clicks.clear()
  editName.current = undefined
  correction.change = undefined
  correction.submit = undefined
  return renderToStaticMarkup(<UploadDialog replaces={replaces} onClose={onClose} onUpload={onUpload} />)
}

afterEach(async () => {
  // What a test left running must not write into the state of the next one.
  if (vi.isFakeTimers()) await vi.advanceTimersByTimeAsync(0)
  slots.length = 0
  dropzone.mockClear()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

const QUESTION = 'Which table looks right?'

type Cell = string | number | boolean
type Option = [separator: string, skip: boolean, columns: string[], rows: Cell[][], mismatched: number, problem?: string, converted?: boolean]

function ambiguous(...options: Option[]) {
  return Response.json({
    detail: 'Ambiguous CSV separator.',
    options: options.map(([separator, skip_blank_header, columns, rows, mismatched_rows, problem = null, converted = true]) => (
      { separator, skip_blank_header, columns, rows, mismatched_rows, problem, converted }
    )),
  }, { status: 422 })
}

it.each([
  ['Use comma', '?separator=comma'],
  ['Use semicolon', '?separator=semicolon'],
  ['Use tab (keep blank header)', '?separator=tab'],
  ['Use tab (skip blank header)', '?separator=tab&skip_blank_header=true'],
])('shows each reading and, on "%s", sends the same file with that separator', async (choice, query) => {
  const file = new File(['a,b;c\n1,2;3\n'], 'datos.CSV', { type: 'text/csv' })
  const fetchUpload = vi.fn(async (url: string, request?: RequestInit) => {
    if (new URL(url).pathname !== '/api/upload') return Response.json({ sources: [], active: null })
    expect((request?.body as FormData).get('file')).toBe(file)
    if (!new URL(url).search) {
      return ambiguous(
        ['semicolon', false, ['a,b', 'c'], [[1.2, '<b>3</b>'], [0, false]], 0],
        ['comma', false, ['a', 'b;c'], [['1', '']], 2],
        ['tab', false, ['a,b;c'], [['1,2;3']], 0],
        ['tab', true, ['1,2;3'], [], 0],
      )
    }
    return Response.json({
      session_id: 'csv-preview', source_type: 'csv', filename: file.name,
      columns_info: { c: { dtype: 'INT', null_pct: 0 } }, preview_rows: [{ c: 3 }],
    })
  })
  vi.stubGlobal('fetch', fetchUpload)
  vi.useFakeTimers()

  expect(render()).not.toContain(QUESTION)
  await dropzone.mock.lastCall![0].onDrop([file])
  const question = render()
  expect(question).toContain(QUESTION)
  expect(question).toContain(file.name)
  expect(question).not.toContain('Ambiguous CSV')
  expect([...question.matchAll(/<h4[^>]*>([^<]*)<\/h4>/g)].map((match) => match[1])).toEqual(
    ['Semicolon', 'Comma', 'Tab (keep blank header)', 'Tab (skip blank header)'],
  )
  expect(question).toContain('a,b</th>')
  expect(question).toContain('&lt;b&gt;3&lt;/b&gt;</td>')
  // Loaded values are shown as they are, zero and false included.
  expect(question).toContain('>1.2</td>')
  expect(question).toContain('>0</td>')
  expect(question).toContain('>false</td>')
  expect(question).toContain('2 columns · 2 sample rows do not match')
  expect(question).not.toContain('as written in the file, not converted')
  expect(vi.getTimerCount()).toBe(0)

  await clicks.get(choice)!()

  const preview = render()
  expect(preview).toContain('Use this source')
  expect(preview).not.toContain(QUESTION)
  const uploads = fetchUpload.mock.calls.map(([url]) => new URL(url)).filter((url) => url.pathname === '/api/upload')
  expect(uploads.map((url) => url.search)).toEqual(['', query])
  expect(vi.getTimerCount()).toBe(0)
})

it('warns when the preview shows values as written in the file, not converted', async () => {
  const file = new File(['total\n' + '1,234\n5,678\n'.repeat(100_000)], 'grande.csv')
  const fetchUpload = vi.fn(async (url: string) => {
    if (new URL(url).pathname !== '/api/upload') return Response.json({ sources: [], active: null })
    return ambiguous(
      ['semicolon', false, ['total'], [['1,234'], ['5,678']], 0, undefined, false],
      ['tab', false, ['total'], [['1,234'], ['5,678']], 0, undefined, false],
    )
  })
  vi.stubGlobal('fetch', fetchUpload)
  vi.useFakeTimers()

  render()
  await dropzone.mock.lastCall![0].onDrop([file])
  const question = render()
  expect(question).toContain(QUESTION)
  expect(question).toContain('Values are shown as written in the file, not converted.')
  expect(question).not.toContain('Cannot be loaded')
  expect(vi.getTimerCount()).toBe(0)
})

it('keeps the question after a choice fails, and Cancel leaves it', async () => {
  const file = new File(['a,b;c\n1,2;3\n4,5,6;7\n'], 'data.csv')
  const rowError = 'CSV row 3 has 3 fields but the header has 2; check the separator and the quotes.'
  const fetchUpload = vi.fn(async (url: string) => {
    if (new URL(url).pathname !== '/api/upload') return Response.json({ sources: [], active: null })
    if (new URL(url).search) return Response.json({ detail: rowError }, { status: 422 })
    return ambiguous(['comma', false, ['a', 'b;c'], [], 1], ['semicolon', false, ['a,b', 'c'], [], 0, 'Cannot be loaded: too wide.'])
  })
  vi.stubGlobal('fetch', fetchUpload)
  vi.useFakeTimers()

  render()
  await dropzone.mock.lastCall![0].onDrop([file])
  const question = render()
  expect(question).toContain('Cannot be loaded: too wide.')
  // The way out when no reading is right.
  expect(question).toContain('title above the table')
  expect(question).toContain('upload the file again')
  // Only the reading that cannot be loaded has its button disabled.
  expect([...question.matchAll(/<button[^>]*disabled=""[^>]*>([^<]*)</g)].map((match) => match[1])).toEqual(['Use semicolon'])
  await clicks.get('Use comma')!()

  const error = render()
  expect(error).toContain(rowError)
  expect(error).toContain(QUESTION)

  clicks.get('Cancel')!()
  const cancelled = render()
  expect(cancelled).toContain('Drop your file here')
  expect(cancelled).not.toContain(QUESTION)
  expect(cancelled).not.toContain(rowError)
  expect(fetchUpload.mock.calls.filter(([url]) => new URL(url).pathname === '/api/upload')).toHaveLength(2)
})

it('replaces a source with the corrected CSV whose separator was chosen', async () => {
  const replaces = { id: 'old-source', name: 'ventas.csv' }
  const file = new File(['a,b;c\n1,2;3\n'], 'ventas.csv')
  const confirmed: unknown[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: string, request?: RequestInit) => {
    const { pathname, search } = new URL(url)
    if (pathname === '/api/upload/confirm') {
      confirmed.push(JSON.parse(request?.body as string))
      return Response.json({ active_source: { id: 'new-source', type: 'csv' } })
    }
    const column = pathname === '/api/upload/fix' ? 'total' : 'c'
    if (column === 'c' && pathname !== '/api/upload') return Response.json({ sources: [], active: null })
    if (column === 'c' && !search) return ambiguous(['semicolon', false, ['a,b', 'c'], [['1,2', '3']], 0])
    return Response.json({
      session_id: 'new-source', source_type: 'csv', filename: file.name,
      columns_info: { [column]: { dtype: 'INT', null_pct: 0 } }, preview_rows: [{ [column]: 3 }],
    })
  }))
  vi.useFakeTimers()

  const dialog = render(replaces)
  expect(dialog).toContain('Replace ventas.csv')
  expect(dialog).not.toContain('Add data source</h2>')
  expect(dropzone.mock.lastCall![0]).toMatchObject({ accept: { 'text/csv': ['.csv'] } })
  expect(Object.keys((dropzone.mock.lastCall![0] as unknown as { accept: object }).accept)).toHaveLength(1)
  await dropzone.mock.lastCall![0].onDrop([file])
  render(replaces)
  await clicks.get('Use semicolon')!()
  render(replaces)
  correction.change!({ target: { value: 'Rename c to total' } })
  render(replaces)
  await correction.submit!({ preventDefault: vi.fn() })
  const corrected = render(replaces)
  expect(corrected).toContain('>total</span>')
  expect(corrected).toContain('Replace source')
  await clicks.get('Replace source')!()

  expect(confirmed).toEqual([{ source_id: 'new-source', replaces: 'old-source' }])
  expect(render(replaces)).toContain('Source activated')
})

it('keeps CSV format options off other file types after a rejection', async () => {
  const file = new File(['invalid'], 'data.xlsx')
  const fetchUpload = vi.fn(async (url: string) => {
    expect(new URL(url).search).toBe('')
    return Response.json({ detail: 'Invalid workbook.' }, { status: 422 })
  })
  vi.stubGlobal('fetch', fetchUpload)
  vi.useFakeTimers()

  render()
  await dropzone.mock.lastCall![0].onDrop([file])

  const error = render()
  expect(error).toContain('Invalid workbook.')
  expect(error).not.toContain(QUESTION)
  expect(fetchUpload).toHaveBeenCalledOnce()
})

it('shows a CSV row validation error without offering a separator retry', async () => {
  const file = new File(['nombre;"precio, EUR"\nA;1,50;EXTRA\nB;2,75\n'], 'data.csv')
  const detail = 'CSV row 2 has 3 fields but the header has 2; check the separator and the quotes.'
  const fetchUpload = vi.fn(async () => Response.json({ detail }, { status: 422 }))
  vi.stubGlobal('fetch', fetchUpload)
  vi.useFakeTimers()

  render()
  await dropzone.mock.lastCall![0].onDrop([file])

  const error = render()
  expect(error).toContain(detail)
  expect(error).not.toContain(QUESTION)
  expect(error).not.toContain('Use this source')
  expect(fetchUpload).toHaveBeenCalledOnce()
})

it.each([
  ['rename', 'A column named a already exists.', { old_name: 'b', new_name: 'a' }],
  ['drop', 'Column b was already removed.', { column_name: 'b' }],
])('shows the server reason after a rejected column %s', async (action, detail, body) => {
  const file = new File(['a,b\n1,2\n'], 'data.csv')
  const edit = vi.fn(async (request?: RequestInit) => {
    expect(JSON.parse(request?.body as string)).toEqual({
      session_id: 'csv-preview', ...body,
    })
    return Response.json({ detail }, { status: 422 })
  })
  vi.stubGlobal('fetch', vi.fn(async (url: string, request?: RequestInit) => {
    const path = new URL(url).pathname
    if (path === `/api/upload/${action}-column`) return edit(request)
    if (path !== '/api/upload') return Response.json({ sources: [], active: null })
    return Response.json({
      session_id: 'csv-preview', source_type: 'csv', filename: file.name,
      columns_info: { a: { dtype: 'INT', null_pct: 0 }, b: { dtype: 'INT', null_pct: 0 } },
      preview_rows: [{ a: 1, b: 2 }],
    })
  }))

  render()
  await dropzone.mock.lastCall![0].onDrop([file])
  render()
  if (action === 'rename') {
    clicks.get('Rename column')!()
    render()
  }
  const submit = () => {
    if (action !== 'rename') return clicks.get('Delete column')!()
    editName.current!({ target: { value: 'a' } })
    render()
    return clicks.get('Confirm rename')!()
  }
  await submit()

  const error = render()
  expect(error).toContain(detail)
  expect(error).toContain('Use this source')
  expect(edit).toHaveBeenCalledOnce()

  // A new attempt starts without the previous reason.
  const retry = submit()
  expect(render()).not.toContain(detail)
  await retry
  expect(render()).toContain(detail)
})

it.each(['csv', 'xlsx'])('applies a correction to an uploaded %s and refreshes the preview', async (sourceType) => {
  const filename = `data.${sourceType}`
  const row = { amount: 10 }
  const uploaded = {
    session_id: 'correction-preview', source_type: sourceType, filename,
    columns_info: { amount: { dtype: 'INT', null_pct: 0 } }, preview_rows: [row],
  }
  let finish: (response: Response) => void = () => {}
  const fetchData = vi.fn(async (url: string, request?: RequestInit) => {
    const path = new URL(url).pathname
    if (path === '/api/upload') return Response.json(uploaded)
    if (path === '/api/upload/fix') {
      expect(request?.method).toBe('POST')
      expect(JSON.parse(String(request?.body))).toEqual({
        session_id: uploaded.session_id, prompt: 'Rename amount to revenue',
      })
      return new Promise<Response>((resolve) => { finish = resolve })
    }
    return Response.json({ sources: [], active: null })
  })
  vi.stubGlobal('fetch', fetchData)
  vi.useFakeTimers()

  expect(render()).not.toContain('Describe a correction')
  await dropzone.mock.lastCall![0].onDrop([new File(['test'], filename)])
  const editing = render()
  expect(editing).toContain('Describe a correction')
  expect(editing).toContain('Rename')
  expect(editing).toContain('Delete Notes')
  expect(editing).toContain('Convert Order Date to a date')
  expect(editing).toContain('Fill empty Quantity values with 0')
  expect(editing).toMatch(/<button[^>]*type="submit"[^>]*disabled=""[^>]*><span role="status">Apply<\/span><\/button>/)

  correction.change!({ target: { value: '  Rename amount to revenue  ' } })
  clicks.get('Preview')!()
  render()
  const pending = correction.submit!({ preventDefault: vi.fn() })
  const applying = render()
  expect(applying).toContain('Applying…')
  // The field has the focus when Enter sends it: disabled, it would lose it.
  const field = applying.match(/<input id="upload-correction"[^>]*>/)![0]
  expect(field).toContain('readonly=""')
  expect(field).not.toContain('disabled=""')
  expect(applying).toMatch(/<fieldset[^>]*disabled=""[^>]*>[\s\S]*?aria-label="Rename column"[\s\S]*?aria-label="Delete column"/)
  expect(applying).toMatch(/<button[^>]*disabled=""[^>]*>Cancel<\/button>/)
  expect(applying).toMatch(/<button[^>]*disabled=""[^>]*>Use this source<\/button>/)
  expect(applying).toMatch(/<button[^>]*aria-label="Close add data source"[^>]*disabled=""/)

  finish(Response.json({ detail: 'The model did not return a correction.' }, { status: 422 }))
  await pending
  const failed = render()
  expect(failed).toContain('The model did not return a correction.')
  expect(failed).toContain('Rename amount to revenue')
  expect(failed).toContain('>amount</span>')

  const retry = correction.submit!({ preventDefault: vi.fn() })
  finish(Response.json({
    ...uploaded,
    columns_info: { revenue: { dtype: 'INT', null_pct: 0 } },
    preview_rows: [{ revenue: 10 }, { revenue: 20 }],
  }))
  await retry
  const updated = render()
  expect(updated).not.toContain('The model did not return a correction.')
  expect(updated).toContain('>revenue</span>')
  expect(updated).toContain('Preview (first 2 rows)')
  expect(updated).toContain('>revenue</th>')
  expect(updated).toContain('>20</td>')
})

it.each([
  ['a new file', undefined],
  ['a replacement', { id: 'older-upload', name: 'ventas.csv' }],
])('removes only the file just uploaded when the preview of %s is cancelled', async (_, replaces) => {
  const fetchData = vi.fn<(url: string, request?: RequestInit) => Promise<Response>>(async (url) => {
    const path = new URL(url).pathname
    if (path === '/api/upload') {
      return Response.json({
        session_id: 'just-uploaded', source_type: 'csv', filename: 'nuevo.csv',
        columns_info: { a: { dtype: 'INT', null_pct: 0 } }, preview_rows: [{ a: 1 }],
      })
    }
    return Response.json({ sources: [], active: null })
  })
  vi.stubGlobal('fetch', fetchData)
  vi.useFakeTimers()

  render(replaces)
  await dropzone.mock.lastCall![0].onDrop([new File(['a\n1\n'], 'nuevo.csv')])
  render(replaces)
  await clicks.get('Cancel')!()

  expect(render(replaces)).toContain('browse')
  const deleted = fetchData.mock.calls.filter(([, request]) => request?.method === 'DELETE')
  expect(deleted.map(([url]) => new URL(url).pathname)).toEqual(['/api/upload/just-uploaded'])
})

const OLDER = { id: 'older-upload', name: 'ventas.csv' }
const LEAVE = {
  'the X': () => clicks.get('Close add data source')!(),
  Escape: () => keys.dialog!(keyEvent('Escape')),
  'another tab': () => clicks.get('PostgreSQL')!(),
}

// A server that accepts the upload. It returns the paths of the files it was asked to remove.
function uploadServer(sourceType: string, confirm: () => Response | Promise<Response> = () => (
  Response.json({ active_source: { id: 'just-uploaded', type: sourceType } })
), remove: () => Response | Promise<Response> = () => Response.json({ status: 'ok' })) {
  const removed: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: string, request?: RequestInit) => {
    const path = new URL(url).pathname
    if (request?.method === 'DELETE') {
      removed.push(path)
      return remove()
    }
    if (path === '/api/upload/confirm') return confirm()
    if (path === '/api/upload') {
      return Response.json({
        session_id: 'just-uploaded', source_type: sourceType, filename: `nuevo.${sourceType}`,
        columns_info: { a: { dtype: 'INT', null_pct: 0 } }, preview_rows: [{ a: 1 }],
      })
    }
    return Response.json({ sources: [], active: null })
  }))
  vi.useFakeTimers()
  return removed
}

// Uploads a file and renders its preview. It returns what draws the window again.
async function openPreview(replaces?: typeof OLDER) {
  const onClose = vi.fn()
  const draw = () => render(replaces, onClose)
  draw()
  await dropzone.mock.lastCall![0].onDrop([new File(['a\n1\n'], 'nuevo.csv')])
  draw()
  return { draw, onClose }
}

it.each([
  ['csv', 'the X', undefined],
  ['csv', 'Escape', undefined],
  ['xlsx', 'the X', undefined],
  ['xlsx', 'Escape', undefined],
  ['csv', 'the X', OLDER],
  ['csv', 'Escape', OLDER],
  ['csv', 'another tab', undefined],
] as const)('removes only the new %s file when its preview is left with %s (replacing: %o)', async (sourceType, way, replaces) => {
  const removed = uploadServer(sourceType)
  const { onClose } = await openPreview(replaces)

  LEAVE[way]()

  expect(onClose).toHaveBeenCalledTimes(way === 'another tab' ? 0 : 1)
  expect(removed).toEqual(['/api/upload/just-uploaded'])
})

it('keeps the preview on its own tab, and asks only once to remove a cancelled file', async () => {
  const removed = uploadServer('csv')
  const { draw } = await openPreview()
  clicks.get('Local')!()
  draw()
  expect(removed).toEqual([])

  await clicks.get('Cancel')!()
  draw()
  LEAVE['the X']()

  expect(removed).toEqual(['/api/upload/just-uploaded'])
})

it.each(['the X', 'Escape'] as const)('keeps the file that is being activated, or already is, on %s', async (way) => {
  let finish: (response: Response) => void = () => {}
  const removed = uploadServer('csv', () => new Promise<Response>((resolve) => { finish = resolve }))
  const { draw, onClose } = await openPreview()
  const pending = clicks.get('Use this source')!()
  draw()
  LEAVE[way]()

  finish(Response.json({ active_source: { id: 'just-uploaded', type: 'csv' } }))
  await pending
  expect(draw()).toContain('Source activated')
  LEAVE[way]()

  expect(onClose).toHaveBeenCalledTimes(2)
  expect(removed).toEqual([])
})

it('removes the file that could not be activated when the window is closed', async () => {
  const removed = uploadServer('csv', () => Response.json({}, { status: 500 }))
  const { draw } = await openPreview()
  await clicks.get('Use this source')!()
  expect(draw()).toContain('Confirm failed')

  LEAVE['the X']()

  expect(removed).toEqual(['/api/upload/just-uploaded'])
})

it.each([
  ['the server says it is in use', () => Response.json({ detail: 'The file is in use.' }, { status: 409 }), 'The file is in use.'],
  ['the server cannot be reached', () => Promise.reject(new TypeError('Failed to fetch')), 'Could not reach the server. Try again.'],
])('keeps the preview and says why when Cancel cannot remove the file because %s', async (_, failure, reason) => {
  let answer: () => Response | Promise<Response> = failure
  const removed = uploadServer('csv', undefined, () => answer())
  const { draw } = await openPreview()

  await clicks.get('Cancel')!()

  const kept = draw()
  expect(kept).toContain(`Could not remove the file. ${reason}`)
  expect(kept).toContain('Use this source')

  answer = () => Response.json({ status: 'ok' })
  await clicks.get('Cancel')!()
  expect(draw()).toContain('browse')
  expect(removed).toHaveLength(2)
})

it.each(['the X', 'Escape', 'another tab'] as const)('does not keep the window from being left on %s when the file cannot be removed', async (way) => {
  const removed = uploadServer('csv', undefined, () => Response.json({}, { status: 409 }))
  const { onClose } = await openPreview()

  LEAVE[way]()

  expect(onClose).toHaveBeenCalledTimes(way === 'another tab' ? 0 : 1)
  expect(removed).toHaveLength(1)
})

it('does not let the file be used while Cancel removes it', async () => {
  let finish: (response: Response) => void = () => {}
  uploadServer('csv', undefined, () => new Promise<Response>((resolve) => { finish = resolve }))
  const { draw } = await openPreview()

  const pending = clicks.get('Cancel')!()

  const removing = draw()
  expect(removing).toMatch(/<button[^>]*disabled=""[^>]*>Removing...<\/button>/)
  expect(removing).toMatch(/<button[^>]*disabled=""[^>]*>Use this source<\/button>/)
  finish(Response.json({ status: 'ok' }))
  await pending
  expect(draw()).toContain('browse')
})

it('does not let Cancel remove the file while it is being activated', async () => {
  let finish: (response: Response) => void = () => {}
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const path = new URL(url).pathname
    if (path === '/api/upload/confirm') return new Promise<Response>((resolve) => { finish = resolve })
    if (path === '/api/upload') {
      return Response.json({ session_id: 'csv-preview', source_type: 'csv', columns_info: {}, preview_rows: [] })
    }
    return Response.json({ sources: [], active: null })
  }))
  vi.useFakeTimers()

  render()
  await dropzone.mock.lastCall![0].onDrop([new File(['a\n1\n'], 'data.csv')])
  render()
  const pending = clicks.get('Use this source')!()
  expect(render()).toMatch(/<button[^>]*disabled=""[^>]*>Cancel<\/button>/)

  finish(Response.json({ active_source: { id: 'csv-preview', type: 'csv' } }))
  await pending
})

it('activates SQLite uploads without showing the correction field', async () => {
  const fetchData = vi.fn(async (url: string) => {
    const path = new URL(url).pathname
    if (path === '/api/upload') return Response.json({ session_id: 'sqlite-preview', source_type: 'sqlite' })
    if (path === '/api/upload/confirm') {
      return Response.json({ active_source: { id: 'sqlite-preview', type: 'sqlite' } })
    }
    return Response.json({ sources: [], active: null })
  })
  vi.stubGlobal('fetch', fetchData)
  vi.useFakeTimers()

  render()
  await dropzone.mock.lastCall![0].onDrop([new File(['test'], 'data.db')])
  const activated = render()
  expect(activated).toContain('Source activated')
  expect(activated).not.toContain('Describe a correction')
  expect(fetchData.mock.calls.some(([url]) => new URL(url).pathname === '/api/upload/confirm')).toBe(true)
})

it.each(['rename', 'drop'])('keeps Apply disabled while a column %s is pending', async (action) => {
  const uploaded = {
    session_id: 'csv-preview', source_type: 'csv', filename: 'data.csv',
    columns_info: { a: { dtype: 'INT', null_pct: 0 }, b: { dtype: 'INT', null_pct: 0 } },
    preview_rows: [{ a: 1, b: 2 }],
  }
  let finish: (response: Response) => void = () => {}
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const path = new URL(url).pathname
    if (path === `/api/upload/${action}-column`) return new Promise<Response>((resolve) => { finish = resolve })
    return Response.json(path === '/api/upload' ? uploaded : { sources: [], active: null })
  }))
  vi.useFakeTimers()
  const disabledApply = /<button[^>]*type="submit"[^>]*disabled=""/

  render()
  await dropzone.mock.lastCall![0].onDrop([new File(['a,b\n1,2\n'], 'data.csv')])
  render()
  correction.change!({ target: { value: 'Drop a' } })
  expect(render()).not.toMatch(disabledApply)
  if (action === 'rename') {
    clicks.get('Rename column')!()
    render()
    editName.current!({ target: { value: 'c' } })
    render()
  }
  const pending = clicks.get(action === 'rename' ? 'Confirm rename' : 'Delete column')!()
  expect(render()).toMatch(disabledApply)

  finish(Response.json(uploaded))
  await pending
  expect(render()).not.toMatch(disabledApply)
})

const keyEvent = (key: string) => ({ key, preventDefault: vi.fn(), stopPropagation: vi.fn() })

it('does not close with Escape while a correction is being applied', async () => {
  let finish: (response: Response) => void = () => {}
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const path = new URL(url).pathname
    if (path === '/api/upload/fix') return new Promise<Response>((resolve) => { finish = resolve })
    return Response.json(path === '/api/upload'
      ? { session_id: 'csv-preview', source_type: 'csv', filename: 'data.csv', columns_info: { a: { dtype: 'INT', null_pct: 0 } }, preview_rows: [] }
      : { sources: [], active: null })
  }))
  vi.useFakeTimers()

  render()
  await dropzone.mock.lastCall![0].onDrop([new File(['a\n1\n'], 'data.csv')])
  render()
  correction.change!({ target: { value: 'Drop a' } })
  render()
  const pending = correction.submit!({ preventDefault: vi.fn() })
  const onClose = vi.fn()
  render(undefined, onClose)
  keys.dialog!(keyEvent('Escape'))
  expect(onClose).not.toHaveBeenCalled()

  finish(Response.json({ detail: 'No correction.' }, { status: 422 }))
  await pending
  render(undefined, onClose)
  keys.dialog!(keyEvent('Escape'))
  expect(onClose).toHaveBeenCalledOnce()
})

it.each(['field', 'button'])('keeps the focus on a rename sent from the %s, so Escape cancels only the rename', async (sentFrom) => {
  let finish: (response: Response) => void = () => {}
  const fetchData = vi.fn(async (url: string) => {
    const path = new URL(url).pathname
    if (path === '/api/upload/rename-column') return new Promise<Response>((resolve) => { finish = resolve })
    return Response.json(path === '/api/upload'
      ? { session_id: 'csv-preview', source_type: 'csv', filename: 'data.csv', columns_info: { a: { dtype: 'INT', null_pct: 0 }, b: { dtype: 'INT', null_pct: 0 } }, preview_rows: [] }
      : { sources: [], active: null })
  })
  vi.stubGlobal('fetch', fetchData)
  vi.useFakeTimers()
  const onClose = vi.fn()
  const confirm = () => sentFrom === 'field' ? keys.field!(keyEvent('Enter')) : clicks.get('Confirm rename')!()
  // A disabled control loses the focus to the page, and Escape would then close the window.
  const expectFocusable = (html: string) => {
    expect(html.match(/<input[^>]*aria-label="New name for b"[^>]*>/)![0]).not.toContain('disabled=""')
    expect(html.match(/<button[^>]*aria-label="Confirm rename"[^>]*>/)![0]).not.toContain('disabled=""')
  }

  render()
  await dropzone.mock.lastCall![0].onDrop([new File(['a,b\n1,2\n'], 'data.csv')])
  render()
  // The last of the two columns, b.
  clicks.get('Rename column')!()
  render()
  editName.current!({ target: { value: 'a' } })
  render()
  confirm()
  const pending = render()
  expectFocusable(pending)
  expect(pending).toMatch(/<input[^>]*aria-label="New name for b"[^>]*readonly=""/)
  expect(pending).toMatch(/<button[^>]*aria-disabled="true"[^>]*aria-label="Confirm rename"/)
  confirm()
  expect(fetchData.mock.calls.filter(([url]) => new URL(url).pathname === '/api/upload/rename-column')).toHaveLength(1)

  finish(Response.json({ detail: 'A column named a already exists.' }, { status: 422 }))
  await vi.waitFor(() => expect(render()).toContain('A column named a already exists.'))
  expectFocusable(render(undefined, onClose))

  // Escape from the field, or from the button, which the row hears.
  const event = keyEvent('Escape')
  const handler = sentFrom === 'field' ? keys.field! : keys.row!
  handler(event)
  // Stopped there, so the window does not hear it.
  expect(event.stopPropagation).toHaveBeenCalledOnce()
  expect(onClose).not.toHaveBeenCalled()
  expect(render()).not.toContain('New name for b')
})

it.each(['Escape', 'Cancel rename', 'Enter with the same name'])('gives the focus back to the pencil of the column after %s', async (way) => {
  vi.stubGlobal('fetch', vi.fn(async (url: string) => Response.json(new URL(url).pathname === '/api/upload'
    ? { session_id: 'csv-preview', source_type: 'csv', filename: 'data.csv', columns_info: { a: { dtype: 'INT', null_pct: 0 }, b: { dtype: 'INT', null_pct: 0 } }, preview_rows: [] }
    : { sources: [], active: null })))
  vi.useFakeTimers()
  // Whether the pencil of each column takes the focus when it shows up.
  const pencils = (html: string) => [...html.matchAll(/<button[^>]*aria-label="Rename column"[^>]*>/g)].map(([tag]) => tag.includes('autofocus=""'))

  render()
  await dropzone.mock.lastCall![0].onDrop([new File(['a,b\n1,2\n'], 'data.csv')])
  expect(pencils(render())).toEqual([false, false])
  // The last of the two columns, b.
  clicks.get('Rename column')!()
  render()
  const event = keyEvent('Enter')
  if (way === 'Cancel rename') clicks.get('Cancel rename')!()
  else keys.field!(way === 'Escape' ? keyEvent('Escape') : event)

  expect(pencils(render())).toEqual([false, true])
  // The key is used up: the pencil has the focus by then, and Enter would press it and reopen the field.
  expect(event.preventDefault).toHaveBeenCalledTimes(way === 'Enter with the same name' ? 1 : 0)
})

const OLD_SOURCE = { id: 'old-source', name: 'ventas.csv' }
const SEVERAL = 'Several files were dropped. Drop only one at a time.'

function alertText(markup: string) {
  return markup.match(/role="alert"[^>]*>.*?<span[^>]*>([^<]*)<\/span>/)?.[1].replace(/&#x27;/g, "'")
}

it.each(['notes.txt', 'data.tsv', 'sheet.ods', 'data.json'])('says which types work when %s is rejected', async (name) => {
  const onUpload = vi.fn()

  render(undefined, undefined, onUpload)
  await dropzone.mock.lastCall![0].onDrop([], [{ file: new File(['x'], name) }])

  expect(alertText(render(undefined, undefined, onUpload))).toBe(`${name} can't be used. Drop a .csv, .xlsx, .xls or .db file.`)
  expect(onUpload).not.toHaveBeenCalled()
})

it.each(['book.xlsx', 'notes.txt'])('says only a CSV can replace a source when %s is rejected', async (name) => {
  const onUpload = vi.fn()

  render(OLD_SOURCE, undefined, onUpload)
  await dropzone.mock.lastCall![0].onDrop([], [{ file: new File(['x'], name) }])

  expect(alertText(render(OLD_SOURCE, undefined, onUpload))).toBe(`${name} can't be used. Only a .csv file can replace a source.`)
  expect(onUpload).not.toHaveBeenCalled()
})

it.each([
  ['adding', undefined],
  ['replacing', OLD_SOURCE],
])('asks for a single file when several are dropped while %s', async (_mode, replaces) => {
  const onUpload = vi.fn()

  render(replaces, undefined, onUpload)
  await dropzone.mock.lastCall![0].onDrop([], [{ file: new File(['x'], 'a.csv') }, { file: new File(['x'], 'b.csv') }])

  expect(alertText(render(replaces, undefined, onUpload))).toBe(SEVERAL)
  expect(onUpload).not.toHaveBeenCalled()
})

it.each([
  ['editing view', 'Use this source', () => Promise.resolve({
    session_id: 'csv-preview', source_type: 'csv', filename: 'data.csv',
    table_count: 1, schema_analysis: {}, columns_info: { a: { dtype: 'INT', null_pct: 0 } }, preview_rows: [],
  })],
  ['separator question', QUESTION, () => Promise.reject(new CsvSeparatorQuestion('Ambiguous CSV separator.', []))],
])('uploads the valid file dropped next and leaves the rejection message out of the %s', async (_view, shown, answer) => {
  const file = new File(['a\n1\n'], 'data.csv')
  const onUpload = vi.fn(answer)
  vi.useFakeTimers()

  render(undefined, undefined, onUpload)
  await dropzone.mock.lastCall![0].onDrop([], [{ file: new File(['x'], 'notes.txt') }])
  expect(alertText(render(undefined, undefined, onUpload))).toContain('notes.txt')
  await dropzone.mock.lastCall![0].onDrop([file], [])

  const next = render(undefined, undefined, onUpload)
  expect(next).toContain(shown)
  expect(next).not.toContain('notes.txt')
  expect(onUpload).toHaveBeenCalledOnce()
  expect(onUpload).toHaveBeenCalledWith(file, undefined)
  expect(vi.getTimerCount()).toBe(0)
})

it.each([
  ['adding', undefined],
  ['replacing', OLD_SOURCE],
])('uploads nothing when a CSV and an unsupported file are dropped together while %s', async (_mode, replaces) => {
  const onUpload = vi.fn()

  render(replaces, undefined, onUpload)
  await dropzone.mock.lastCall![0].onDrop([new File(['a\n1\n'], 'data.csv')], [{ file: new File(['x'], 'notes.txt') }])

  expect(alertText(render(replaces, undefined, onUpload))).toBe(SEVERAL)
  expect(onUpload).not.toHaveBeenCalled()
})

// A server that gives each upload the next id, and holds the first answer to the named request.
function holdingServer(held?: 'upload' | 'confirm' | 'remove') {
  const removed: string[] = []
  const holding = { release: undefined as ((response: Response) => void) | undefined }
  let uploads = 0
  vi.stubGlobal('fetch', vi.fn(async (url: string, request?: RequestInit) => {
    const path = new URL(url).pathname
    const kind = request?.method === 'DELETE' ? 'remove' : path === '/api/upload' ? 'upload' : path === '/api/upload/confirm' ? 'confirm' : null
    if (kind === 'remove') removed.push(path.split('/').pop()!)
    const answer = kind === 'upload'
      ? Response.json({
        session_id: `file-${++uploads}`, source_type: 'csv', filename: `file-${uploads}.csv`,
        columns_info: { a: { dtype: 'INT', null_pct: 0 } }, preview_rows: [{ a: 1 }],
      })
      : Response.json({ sources: [], active: null })
    if (kind && kind === held && !holding.release) {
      return new Promise<Response>((resolve) => { holding.release = resolve })
    }
    return answer
  }))
  vi.useFakeTimers()
  return { removed, holding }
}

const drop = () => dropzone.mock.lastCall![0].onDrop([new File(['a\n1\n'], 'nuevo.csv')])

// Leaves the local tab and comes back: React gives the new tab its own state.
function reopenLocalTab(tabStart: number, draw: () => string) {
  clicks.get('PostgreSQL')!()
  slots.splice(tabStart)
  draw()
  clicks.get('Local')!()
  slots.splice(tabStart)
  draw()
}

const firstCellOfTab = () => slots.findIndex((slot) => slot.value === 'drop')

const uploaded = (id: string) => Response.json({
  session_id: id, source_type: 'csv', filename: `${id}.csv`,
  columns_info: { a: { dtype: 'INT', null_pct: 0 } }, preview_rows: [{ a: 1 }],
})

it.each(['Cancel', 'the X', 'Escape', 'another tab'] as const)('discards the file on screen with %s after an upload from a tab that was left answers late', async (way) => {
  const { removed, holding } = holdingServer('upload')
  const draw = () => render()
  draw()
  const tabStart = firstCellOfTab()
  const first = drop()
  draw()
  reopenLocalTab(tabStart, draw)
  await drop()
  draw()

  holding.release!(uploaded('file-late'))
  await first
  expect(draw()).toContain('file-2.csv')
  // The late file has no preview to show it, so it does not stay in the list.
  expect(removed).toEqual(['file-late'])

  await (way === 'Cancel' ? clicks.get('Cancel')! : LEAVE[way])()
  expect(removed).toEqual(['file-late', 'file-2'])
})

it.each([
  ['Cancel', 'remove', Response.json({ detail: 'The file is in use.' }, { status: 409 }), ['file-1', 'file-2']],
  ['Use this source', 'confirm', Response.json({}, { status: 500 }), ['file-2']],
] as const)('keeps discarding the file on screen when "%s" on an earlier one fails late', async (button, held, failure, expected) => {
  const { removed, holding } = holdingServer(held)
  const draw = () => render()
  draw()
  const tabStart = firstCellOfTab()
  await drop()
  draw()
  const first = clicks.get(button)!()
  draw()
  reopenLocalTab(tabStart, draw)
  await drop()
  draw()

  holding.release!(failure)
  await first
  expect(draw()).toContain('file-2.csv')
  await clicks.get('Cancel')!()

  expect(removed).toEqual(expected)
  expect(draw()).toContain('browse')
})

it.each(['Cancel', 'the X', 'Escape', 'another tab'] as const)('does not remove a file that may be in use, after a lost answer, with %s', async (way) => {
  const removed = uploadServer('csv', () => Promise.reject(new TypeError('Failed to fetch')))
  const { draw } = await openPreview(way === 'another tab' ? undefined : OLDER)

  await clicks.get(way === 'another tab' ? 'Use this source' : 'Replace source')!()

  expect(draw()).toContain('the file may already be in use')
  // The list is read again, to show what the server did.
  expect(vi.mocked(fetch).mock.calls.some(([url]) => new URL(url as string).pathname === '/api/datasource')).toBe(true)
  await (way === 'Cancel' ? clicks.get('Cancel')! : LEAVE[way])()
  expect(removed).toEqual([])
})

it('does not let Cancel bring in the next file while a column edit is pending', async () => {
  let finish: (response: Response) => void = () => {}
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const path = new URL(url).pathname
    if (path === '/api/upload/drop-column') return new Promise<Response>((resolve) => { finish = resolve })
    return path === '/api/upload' ? uploaded('file-1') : Response.json({ sources: [], active: null })
  }))
  vi.useFakeTimers()
  const disabledCancel = /<button[^>]*disabled=""[^>]*>Cancel<\/button>/

  render()
  await drop()
  expect(render()).not.toMatch(disabledCancel)
  const pending = clicks.get('Delete column')!()
  expect(render()).toMatch(disabledCancel)

  finish(uploaded('file-1'))
  await pending
  expect(render()).not.toMatch(disabledCancel)
})
