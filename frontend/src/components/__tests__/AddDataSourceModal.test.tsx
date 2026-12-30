import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, expect, it, vi } from 'vitest'
import { AddDataSourceModal } from '@/components/AddDataSourceModal'
import { useDatagentra } from '@/hooks/useDatagentra'

const { slots, cursor, dropzone, clicks, editName, correction } = vi.hoisted(() => ({
  slots: [] as unknown[],
  cursor: { index: 0 },
  dropzone: vi.fn<(options: { onDrop: (files: File[]) => Promise<void> }) => void>(),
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
    if (index === slots.length) slots.push(initial)
    return [slots[index], (next: unknown) => {
      slots[index] = typeof next === 'function' ? next(slots[index]) : next
    }]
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
      }
      if (args[0] === 'button') {
        const { children, onClick } = props
        const name = props['aria-label'] ?? children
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

function UploadDialog() {
  const upload = useDatagentra()
  return (
    <AddDataSourceModal
      onClose={() => {}}
      onConnect={upload.connectDatabase}
      onSwitchSource={upload.switchDataSource}
      onUpload={upload.uploadFile}
      onFixUpload={upload.fixUpload}
      onConfirm={upload.confirmUpload}
      onRenameColumn={upload.renameColumn}
      onDropColumn={upload.dropColumn}
    />
  )
}

function render() {
  cursor.index = 0
  clicks.clear()
  editName.current = undefined
  correction.change = undefined
  correction.submit = undefined
  return renderToStaticMarkup(<UploadDialog />)
}

afterEach(() => {
  slots.length = 0
  dropzone.mockClear()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

it.each([
  ['\t\nA\nB\n', 'Tab (keep blank header)', '?separator=tab', [
    { 'Unnamed: 0': 'A', 'Unnamed: 1': '' }, { 'Unnamed: 0': 'B', 'Unnamed: 1': '' },
  ]],
  [' \t \ncity\tprice\nA\t10\n', 'Tab (keep blank header)', '?separator=tab', [
    { ' ': 'city', ' .1': 'price' }, { ' ': 'A', ' .1': '10' },
  ]],
  ['\t\nname\nAlice\nBob\n', 'Comma', '?separator=comma', [{ name: 'Alice' }, { name: 'Bob' }]],
  [' \t \ncity\tprice\nA\t10\n', 'Tab (skip blank header)', '?separator=tab&skip_blank_header=true', [{ city: 'A', price: 10 }]],
  ['a,b;c\n1,2;3\n', 'Semicolon', '?separator=semicolon', [{ 'a,b': 1.2, c: 3 }]],
] as const)('retries %j as %s and opens the preview', async (content, choice, query, rows) => {
  const file = new File([content], 'datos.CSV', { type: 'text/csv' })
  const detail = content.startsWith('a,b;c') ? 'Ambiguous CSV separator.' : 'Ambiguous CSV header.'
  const columns = Object.fromEntries(Object.keys(rows[0]).map((name) => [name, { dtype: 'VARCHAR', null_pct: 0 }]))
  const fetchUpload = vi.fn(async (url: string, request?: RequestInit) => {
    if (new URL(url).pathname !== '/api/upload') return Response.json({ sources: [], active: null })
    expect(request?.method).toBe('POST')
    expect((request?.body as FormData).get('file')).toBe(file)
    if (!new URL(url).search) return Response.json({ detail }, { status: 422 })
    expect(new URL(url).search).toBe(query)
    return Response.json({
      session_id: 'csv-preview', source_type: 'csv', filename: file.name, columns_info: columns, preview_rows: rows,
    })
  })
  vi.stubGlobal('fetch', fetchUpload)
  vi.useFakeTimers()

  expect(render()).not.toContain('Retry with a CSV separator')
  await dropzone.mock.lastCall![0].onDrop([file])
  const error = render()
  expect(error).toContain(detail)
  expect(error).toContain('Retry with a CSV separator')
  expect(error).toContain(file.name)
  expect(vi.getTimerCount()).toBe(0)

  await clicks.get(choice)!()

  const preview = render()
  expect(preview).toContain(`Preview (first ${rows.length} rows)`)
  expect(preview).toContain('Use this source')
  expect(preview).not.toContain(detail)
  expect(fetchUpload.mock.calls.filter(([url]) => new URL(url).pathname === '/api/upload')).toHaveLength(2)
  expect(vi.getTimerCount()).toBe(0)
})

it('keeps the separator options after a retry fails', async () => {
  const file = new File(['a,b;c\n1,2;3\n4,5,6;7\n'], 'data.csv')
  const rowError = 'CSV row 3 has 3 fields but the header has 2; check the separator and the quotes.'
  const fetchUpload = vi.fn(async (url: string) => {
    if (new URL(url).pathname !== '/api/upload') return Response.json({ sources: [], active: null })
    const query = new URL(url).search
    if (query === '?separator=semicolon') {
      return Response.json({
        session_id: 'csv-preview', source_type: 'csv', filename: file.name,
        columns_info: { c: { dtype: 'INT', null_pct: 0 } }, preview_rows: [{ c: 3 }],
      })
    }
    return Response.json({ detail: query ? rowError : 'Ambiguous CSV separator.' }, { status: 422 })
  })
  vi.stubGlobal('fetch', fetchUpload)
  vi.useFakeTimers()

  render()
  await dropzone.mock.lastCall![0].onDrop([file])
  render()
  await clicks.get('Comma')!()

  const error = render()
  expect(error).toContain(rowError)
  expect(error).toContain('Retry with a CSV separator')

  await clicks.get('Semicolon')!()
  expect(render()).toContain('Use this source')
  clicks.get('Cancel')!()
  expect(render()).not.toContain('Retry with a CSV separator')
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
  expect(error).not.toContain('Retry with a CSV separator')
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
  expect(error).not.toContain('Retry with a CSV separator')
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
