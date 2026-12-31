import type { ChatMessage } from '@/hooks/useDatagentra'

// How far from the end still counts as being at the end.
const NEAR_BOTTOM_PX = 32

/** Whether the chat keeps following the answer after a scroll. */
export function shouldFollow(
  following: boolean,
  previousTop: number,
  { scrollTop, scrollHeight, clientHeight }: { scrollTop: number; scrollHeight: number; clientHeight: number },
): boolean {
  if (scrollHeight - scrollTop - clientHeight <= NEAR_BOTTOM_PX) return true
  // The smooth scroll of the app only goes down, so only going up means that the person left.
  return following && scrollTop >= previousTop
}

/** Whether there is a new question or another conversation, which always go to the end. */
export function startsOver(previous: ChatMessage[], next: ChatMessage[]): boolean {
  const lastQuestion = (messages: ChatMessage[]) => [...messages].reverse().find((m) => m.type === 'user')?.id
  return previous[0]?.id !== next[0]?.id || lastQuestion(previous) !== lastQuestion(next)
}
