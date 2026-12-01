import { describe, expect, it } from 'vitest'
import { parseNdjsonChunk } from '@/lib/ndjson'

interface TestEvent {
  event: string
  value?: number
}

describe('parseNdjsonChunk', () => {
  it('parses every complete line in order', () => {
    const result = parseNdjsonChunk<TestEvent>('{"event":"a"}\n{"event":"b"}\n')

    expect(result.events).toEqual([{ event: 'a' }, { event: 'b' }])
    expect(result.remainder).toBe('')
  })

  it('keeps a partial trailing line as the remainder', () => {
    const result = parseNdjsonChunk<TestEvent>('{"event":"a"}\n{"event":"b"')

    expect(result.events).toEqual([{ event: 'a' }])
    expect(result.remainder).toBe('{"event":"b"')
  })

  it('resumes correctly when the remainder is prepended to the next chunk', () => {
    const first = parseNdjsonChunk<TestEvent>('{"event":"a"}\n{"event":"b')
    const second = parseNdjsonChunk<TestEvent>(first.remainder + '","value":2}\n')

    expect(first.events).toEqual([{ event: 'a' }])
    expect(second.events).toEqual([{ event: 'b', value: 2 }])
    expect(second.remainder).toBe('')
  })

  it('skips blank lines', () => {
    const result = parseNdjsonChunk<TestEvent>('\n  \n{"event":"a"}\n\n')

    expect(result.events).toEqual([{ event: 'a' }])
  })

  it('returns an empty result for a chunk with no newline', () => {
    const result = parseNdjsonChunk<TestEvent>('part')

    expect(result.events).toEqual([])
    expect(result.remainder).toBe('part')
  })

  it('throws on an invalid JSON line', () => {
    expect(() => parseNdjsonChunk<TestEvent>('not json\n')).toThrow()
  })

  it('throws on invalid JSON even after valid events were parsed', () => {
    expect(() => parseNdjsonChunk<TestEvent>('{"event":"a"}\n{bad}\n')).toThrow()
  })
})
