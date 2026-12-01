/**
 * Minimal NDJSON (newline-delimited JSON) stream parser.
 *
 * A streaming response arrives in arbitrary chunks, so the last line of a
 * chunk is usually incomplete. The parser keeps that partial line as the
 * remainder so the caller can prepend it to the next chunk.
 */

export interface NdjsonParseResult<T> {
  /** Successfully parsed events, in stream order. */
  events: T[]
  /** Trailing partial line without a newline yet. Feed it back with the next chunk. */
  remainder: string
}

/**
 * Parses every complete line in `buffer` and returns the unparsed tail.
 *
 * Blank lines are skipped. Invalid JSON throws, matching the previous inline
 * behaviour in the ask stream loop: a malformed stream is a hard error.
 */
export function parseNdjsonChunk<T = Record<string, unknown>>(buffer: string): NdjsonParseResult<T> {
  const lines = buffer.split('\n')
  const remainder = lines.pop() ?? ''
  const events: T[] = []

  for (const line of lines) {
    const trimmed = line.trim()
    if (!trimmed) continue
    events.push(JSON.parse(trimmed) as T)
  }

  return { events, remainder }
}
