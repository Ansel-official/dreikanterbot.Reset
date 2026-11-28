import assert from 'node:assert/strict'
import test from 'node:test'

import { applyMessageDeltas, mergeServerMessages } from '../src/utils.js'

test('applyMessageDeltas batches updates without mutating historical messages', () => {
  const historical = { id: 1, role: 'user', content: 'question', status: 'complete' }
  const assistant = {
    id: 2,
    role: 'assistant',
    content: 'before',
    reasoning: '',
    status: 'streaming',
  }
  const messages = [historical, assistant]
  const deltas = new Map([
    [2, { content: ' after', reasoning: 'think', mode: 'reasoner', sessionId: 9 }],
  ])

  const next = applyMessageDeltas(messages, deltas)

  assert.equal(next[0], historical)
  assert.equal(next[1].content, 'before after')
  assert.equal(next[1].reasoning, 'think')
  assert.equal(next[1].reasoningLive, false)
  assert.equal(assistant.content, 'before')
  assert.equal(applyMessageDeltas(messages, new Map()), messages)
})

test('applyMessageDeltas recreates a missed assistant_start with the current mode', () => {
  const next = applyMessageDeltas([], new Map([
    [42, { content: 'answer', reasoning: '', mode: 'reasoner', sessionId: 7 }],
  ]))

  assert.equal(next.length, 1)
  assert.equal(next[0].id, 42)
  assert.equal(next[0].session_id, 7)
  assert.equal(next[0].mode, 'reasoner')
  assert.equal(next[0].status, 'streaming')
})

test('mergeServerMessages never shrinks streamed content or reasoning', () => {
  const current = [
    { id: 1, role: 'user', content: 'question', status: 'complete' },
    {
      id: 2,
      role: 'assistant',
      content: 'newer answer',
      reasoning: 'newer reasoning',
      status: 'streaming',
      reasoningStartedAt: 123,
    },
  ]
  const incoming = [
    { id: 1, role: 'user', content: 'question', status: 'complete' },
    {
      id: 2,
      role: 'assistant',
      content: 'older answer',
      reasoning: 'older reasoning',
      status: 'streaming',
    },
  ]

  const merged = mergeServerMessages(current, incoming)

  assert.equal(merged[1].content, 'newer answer')
  assert.equal(merged[1].reasoning, 'newer reasoning')
  assert.equal(merged[1].reasoningStartedAt, 123)
  assert.equal(merged[1].reasoningLive, false)
})

test('mergeServerMessages keeps terminal status and removes delivered optimistic messages', () => {
  const current = [
    { id: 'temp-1', temp: true, role: 'user', content: 'hello', status: 'sending' },
    { id: 2, role: 'assistant', content: 'done', reasoning: '', status: 'complete' },
  ]
  const incoming = [
    { id: 1, role: 'user', content: 'hello', status: 'complete' },
    { id: 2, role: 'assistant', content: 'done', reasoning: '', status: 'streaming' },
  ]

  const merged = mergeServerMessages(current, incoming)

  assert.deepEqual(merged.map((item) => item.id), [1, 2])
  assert.equal(merged[1].status, 'complete')
})
