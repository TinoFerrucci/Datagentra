import type { ChatMessage } from '@/hooks/useDatagentra'

// How far from the end still counts as being at the end.
const NEAR_BOTTOM_PX = 32

export interface ViewPosition {
  scrollTop: number
  scrollHeight: number
  clientHeight: number
}

/** Whether the chat keeps following the answer after a scroll. */
export function shouldFollow(
  following: boolean,
  previous: ViewPosition,
  next: ViewPosition,
): boolean {
  const end = ({ scrollHeight, clientHeight }: ViewPosition) => scrollHeight - clientHeight
  if (end(next) - next.scrollTop <= NEAR_BOTTOM_PX) return true
  // A temporary size change can make the view taller and clamp its scroll, which the
  // browser may report after the view is back to its old size and the end is the same or larger.
  const clamped = previous.scrollTop - next.scrollTop
  const wasAtEnd = end(previous) - previous.scrollTop <= NEAR_BOTTOM_PX
  if (following && wasAtEnd && clamped > 0 && clamped < NEAR_BOTTOM_PX * 2 && end(next) >= end(previous)) return true
  // The app only scrolls down, and the browser does not anchor the view while it follows,
  // so on its own the view only goes up when its end does.
  return following && (next.scrollTop >= previous.scrollTop || end(next) < end(previous))
}

/** Whether a wheel turn or a key asks to go up, which the position alone cannot tell during a smooth scroll. */
export function asksToGoUp(
  input: { deltaX: number; deltaY: number; ctrlKey: boolean; shiftKey?: boolean } | { key: string; shiftKey: boolean },
): boolean {
  if ('key' in input) return ['ArrowUp', 'PageUp', 'Home'].includes(input.key) || (input.key === ' ' && input.shiftKey)
  // With Ctrl the wheel zooms, with Shift it scrolls sideways, and a sideways swipe is never perfectly level.
  return !input.ctrlKey && !input.shiftKey && input.deltaY < 0 && -input.deltaY > Math.abs(input.deltaX)
}

/** Whether there is a new question or another conversation, which always go to the end. */
export function startsOver(previous: ChatMessage[], next: ChatMessage[]): boolean {
  const lastQuestion = (messages: ChatMessage[]) => [...messages].reverse().find((m) => m.type === 'user')?.id
  return previous[0]?.id !== next[0]?.id || lastQuestion(previous) !== lastQuestion(next)
}
