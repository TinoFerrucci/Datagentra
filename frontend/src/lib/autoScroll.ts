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
  layoutChanged = false,
): boolean {
  const end = ({ scrollHeight, clientHeight }: ViewPosition) => scrollHeight - clientHeight
  if (end(next) - next.scrollTop <= NEAR_BOTTOM_PX) return true
  // The app only scrolls down. The view also goes up on its own to keep the visible text in
  // place when its end changes or when a response grows below while the text above shrinks.
  return following && (layoutChanged || next.scrollTop >= previous.scrollTop || end(next) !== end(previous))
}

/** Whether a wheel turn or a key asks to go up, which the position alone cannot tell during a smooth scroll. */
export function asksToGoUp(
  input: { deltaX: number; deltaY: number; ctrlKey: boolean } | { key: string; shiftKey: boolean },
): boolean {
  if ('key' in input) return ['ArrowUp', 'PageUp', 'Home'].includes(input.key) || (input.key === ' ' && input.shiftKey)
  // With Ctrl the wheel zooms, and a sideways swipe is never perfectly level.
  return !input.ctrlKey && input.deltaY < 0 && -input.deltaY > Math.abs(input.deltaX)
}

/** Whether there is a new question or another conversation, which always go to the end. */
export function startsOver(previous: ChatMessage[], next: ChatMessage[]): boolean {
  const lastQuestion = (messages: ChatMessage[]) => [...messages].reverse().find((m) => m.type === 'user')?.id
  return previous[0]?.id !== next[0]?.id || lastQuestion(previous) !== lastQuestion(next)
}
