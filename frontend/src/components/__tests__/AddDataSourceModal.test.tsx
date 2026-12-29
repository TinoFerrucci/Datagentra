import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, expect, it, vi } from 'vitest'
import { AddDataSourceModal } from '@/components/AddDataSourceModal'
import { useDatagentra } from '@/hooks/useDatagentra'

const { slots, cursor, dropzone, clicks } = vi.hoisted(() => ({
  slots: [] as unknown[],
  cursor: { index: 0 },
  dropzone: vi.fn<(options: { onDrop: (files: File[]) => Promise<void> }) => void>(),
  clicks: new Map<string, () => Promise<void>>(),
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
      if (args[0] === 'button') {
        const { children, onClick } = args[1] as { children: unknown; onClick?: () => Promise<void> }
        if (typeof children === 'string' && onClick) clicks.set(children, onClick)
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
      onConfirm={upload.confirmUpload}
      onRenameColumn={upload.renameColumn}
      onDropColumn={upload.dropColumn}
    />
  )
}

function render() {
  cursor.index = 0
  clicks.clear()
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
