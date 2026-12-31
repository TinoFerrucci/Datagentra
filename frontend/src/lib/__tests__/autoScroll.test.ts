import { expect, it } from 'vitest'
import type { ChatMessage } from '@/hooks/useDatagentra'
import { shouldFollow, startsOver } from '@/lib/autoScroll'

// The end of this view is at scrollTop 1500.
const view = (scrollTop: number) => ({ scrollTop, scrollHeight: 2000, clientHeight: 500 })

it.each([
  ['stays at the end', true, 1500, 1500, true],
  ['moves up a few pixels', true, 1500, 1490, true],
  ['moves up far from the end', true, 1500, 900, false],
  ['is carried down by the smooth scroll of the app', true, 200, 600, true],
  ['is far from the end because the answer grew', true, 600, 600, true],
  ['reads further down without reaching the end', false, 200, 600, false],
  ['stays away from the end after having left', false, 900, 800, false],
  ['comes back near the end', false, 900, 1480, true],
])('decides whether to follow when the person %s', (_case, following, previousTop, scrollTop, expected) => {
  expect(shouldFollow(following, view(previousTop), view(scrollTop))).toBe(expected)
})

it.each<[string, { scrollHeight: number; clientHeight: number }, boolean]>([
  ['the text above got shorter', { scrollHeight: 1800, clientHeight: 500 }, false],
  ['the window got taller', { scrollHeight: 2000, clientHeight: 700 }, false],
  ['the answer grew below as the text above shrank', { scrollHeight: 2200, clientHeight: 500 }, false],
  ['the answer kept the same end after a layout change', { scrollHeight: 2000, clientHeight: 500 }, true],
  ['the window got shorter', { scrollHeight: 2000, clientHeight: 400 }, false],
])('keeps following a move up when %s', (_case, size, layoutChanged) => {
  expect(shouldFollow(true, view(900), { scrollTop: 800, ...size }, layoutChanged)).toBe(true)
})

const message = (id: string, type: ChatMessage['type'], content = ''): ChatMessage =>
  ({ id, type, content, timestamp: new Date(0) })
const thread = [message('q1', 'user'), message('a1', 'agent')]

it.each([
  ['a new question', thread, [...thread, message('q2', 'user')], true],
  ['another conversation', thread, [message('q9', 'user'), message('a9', 'agent')], true],
  ['an emptied conversation', thread, [], true],
  ['more of the same answer', thread, [thread[0], message('a1', 'agent', 'More text')], false],
  ['the answer to the question', [thread[0]], thread, false],
])('tells %s apart', (_case, previous, next, expected) => {
  expect(startsOver(previous, next)).toBe(expected)
})
