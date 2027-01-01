import { expect, it } from 'vitest'
import type { ChatMessage } from '@/hooks/useDatagentra'
import { asksToGoUp, shouldFollow, startsOver } from '@/lib/autoScroll'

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

it.each([
  ['follows a move up when the text above got shorter', { scrollHeight: 1800, clientHeight: 500 }, true],
  ['follows a move up when the window got taller', { scrollHeight: 2000, clientHeight: 700 }, true],
  ['leaves on a move up when the answer grew below', { scrollHeight: 2200, clientHeight: 500 }, false],
  ['leaves on a move up when the end stayed in place', { scrollHeight: 2000, clientHeight: 500 }, false],
  ['leaves on a move up when the window got shorter', { scrollHeight: 2000, clientHeight: 400 }, false],
])('%s', (_case, size, expected) => {
  expect(shouldFollow(true, view(900), { scrollTop: 800, ...size })).toBe(expected)
})

it.each([
  ['the end stayed in place', { scrollHeight: 2000, clientHeight: 500 }],
  ['the end grew with a new line', { scrollHeight: 2040, clientHeight: 500 }],
])('keeps following when measuring the composer clamped the view up and %s', (_case, size) => {
  expect(shouldFollow(true, view(1500), { scrollTop: 1460, ...size })).toBe(true)
})

it.each<[string, Parameters<typeof asksToGoUp>[0], boolean]>([
  ['a wheel turn up', { deltaX: 0, deltaY: -40, ctrlKey: false }, true],
  ['a wheel turn down', { deltaX: 0, deltaY: 40, ctrlKey: false }, false],
  ['a sideways swipe', { deltaX: 40, deltaY: -2, ctrlKey: false }, false],
  ['Shift and the wheel', { deltaX: 0, deltaY: -40, ctrlKey: false, shiftKey: true }, false],
  ['Ctrl and the wheel', { deltaX: 0, deltaY: -40, ctrlKey: true }, false],
  ['the up arrow', { key: 'ArrowUp', shiftKey: false }, true],
  ['Page Up', { key: 'PageUp', shiftKey: false }, true],
  ['Home', { key: 'Home', shiftKey: false }, true],
  ['the down arrow', { key: 'ArrowDown', shiftKey: false }, false],
  ['space', { key: ' ', shiftKey: false }, false],
  ['Shift and space', { key: ' ', shiftKey: true }, true],
])('tells whether %s asks to go up', (_case, input, expected) => {
  expect(asksToGoUp(input)).toBe(expected)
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
