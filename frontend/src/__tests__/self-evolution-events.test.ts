import { describe, it, expect, vi } from 'vitest'

import { parseSSELines } from '@/hooks/use-chat'
import type { SSEEventType } from '@/lib/types'

describe('self-evolution SSE events', () => {
  function createState(): { value: SSEEventType } {
    return { value: 'content' }
  }

  it('parses review_complete event', () => {
    const cb = vi.fn()
    parseSSELines(
      [
        'event: review_complete',
        'data: {"memories_added":2,"skills_proposed":0,"passes_run":["memory"]}',
      ],
      createState(),
      cb,
    )
    expect(cb).toHaveBeenCalledOnce()
    expect(cb).toHaveBeenCalledWith('review_complete', {
      memories_added: 2,
      skills_proposed: 0,
      passes_run: ['memory'],
    })
  })

  it('parses skill_pending event', () => {
    const cb = vi.fn()
    parseSSELines(
      ['event: skill_pending', 'data: {"count":1}'],
      createState(),
      cb,
    )
    expect(cb).toHaveBeenCalledOnce()
    expect(cb).toHaveBeenCalledWith('skill_pending', { count: 1 })
  })

  it('handles a sequence of self-evolution events', () => {
    const cb = vi.fn()
    parseSSELines(
      [
        'event: skill_pending',
        'data: {"count":2}',
        'event: review_complete',
        'data: {"memories_added":1,"skills_proposed":2}',
      ],
      createState(),
      cb,
    )
    expect(cb).toHaveBeenCalledTimes(2)
    expect(cb.mock.calls[0]).toEqual([
      'skill_pending',
      { count: 2 },
    ])
    expect(cb.mock.calls[1]).toEqual([
      'review_complete',
      { memories_added: 1, skills_proposed: 2 },
    ])
  })
})
