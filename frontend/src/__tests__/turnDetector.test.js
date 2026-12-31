import { beforeEach, describe, expect, it } from 'vitest'
import { TurnDetector } from '../voice/turnDetector.js'

let events, detector
const frame = (level) => new Float32Array(512).fill(level)
const feed = (count, probability, { level = 0.1, over = false } = {}) => {
  for (let i = 0; i < count; i++) detector.push(frame(level), probability, over)
}

beforeEach(() => {
  events = []
  detector = new TurnDetector({
    start: (lead) => events.push(['start', lead.length]),
    audio() {},
    end: () => events.push(['end']),
    discard: () => events.push(['discard']),
  })
})
const kinds = () => events.map(([kind]) => kind)

describe('TurnDetector', () => {
  it('hears a sentence, including the moment before it was noticed', () => {
    feed(40, 0.01)
    feed(30, 0.9)
    feed(25, 0.01)
    expect(kinds()).toEqual(['start', 'end'])
    expect(events[0][1]).toBe(16)
  })

  it('waits through a pause for thought', () => {
    feed(20, 0.9)
    feed(15, 0.01)
    feed(20, 0.9)
    expect(kinds()).toEqual(['start'])
  })

  it('ignores a click and takes back a cough', () => {
    feed(1, 0.9)
    feed(20, 0.01)
    expect(kinds()).toEqual([])
    feed(4, 0.9)
    feed(30, 0.01)
    expect(kinds()).toEqual(['start', 'discard'])
  })

  it('wants more evidence before cutting the assistant off', () => {
    feed(4, 0.9, { over: true })
    feed(10, 0.01, { over: true })
    feed(20, 0.6, { over: true })
    expect(kinds()).toEqual([])
    feed(5, 0.9, { over: true })
    expect(kinds()).toEqual(['start'])
  })

  it('ignores echo much quieter than the user', () => {
    feed(20, 0.9, { level: 0.2 })
    feed(30, 0.01)
    feed(30, 0.9, { level: 0.02, over: true })
    expect(kinds()).toEqual(['start', 'end'])
  })

  it('does not listen forever', () => {
    feed(1750, 0.9)
    expect(kinds().slice(0, 2)).toEqual(['start', 'end'])
  })

  it('can be told that the user is done', () => {
    feed(20, 0.9)
    detector.finish()
    expect(kinds()).toEqual(['start', 'end'])
  })
})
