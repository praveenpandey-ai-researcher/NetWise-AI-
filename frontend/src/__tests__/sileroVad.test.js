// @vitest-environment node
import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'
import { decodeFloat16, SileroVad, VAD_FRAME_SAMPLES } from '../voice/sileroVad.js'
import { TurnDetector } from '../voice/turnDetector.js'

const read = (path) => {
  const file = readFileSync(new URL(path, import.meta.url))
  return file.buffer.slice(file.byteOffset, file.byteOffset + file.byteLength)
}
const weights = decodeFloat16(read('../../public/voice/silero-vad-v6-16k.f16.bin'))
const samples = Float32Array.from(new Int16Array(read('./fixtures/speech.pcm')), (s) => s / 32768)
const frames = Array.from({ length: samples.length / VAD_FRAME_SAMPLES }, (_, i) =>
  samples.subarray(i * VAD_FRAME_SAMPLES, (i + 1) * VAD_FRAME_SAMPLES))

describe('SileroVad', () => {
  it('agrees with onnxruntime on a recording', () => {
    const expected = JSON.parse(readFileSync(new URL('./fixtures/speech.probabilities.json', import.meta.url)))
    const vad = new SileroVad(weights)
    frames.forEach((frame, i) => expect(Math.abs(vad.process(frame) - expected[i])).toBeLessThan(0.01))
  })

  it('gives the same answers after a reset', () => {
    const vad = new SileroVad(weights)
    const run = () => frames.slice(0, 20).map((frame) => vad.process(frame))
    const first = run()
    vad.reset()
    expect(run()).toEqual(first)
  })

  it('refuses a truncated model', () => {
    expect(() => new SileroVad(weights.subarray(1))).toThrow(/corrupt/)
  })

  it('finds the turns in a recording together with the detector', () => {
    const events = []
    const vad = new SileroVad(weights)
    const detector = new TurnDetector({
      start: () => events.push('start'), audio() {}, end: () => events.push('end'), discard: () => events.push('discard'),
    })
    frames.forEach((frame) => detector.push(frame, vad.process(frame)))
    const silence = new Float32Array(VAD_FRAME_SAMPLES)
    for (let i = 0; i < 30; i++) detector.push(silence, vad.process(silence))
    expect(events[0]).toBe('start')
    expect(events.at(-1)).toBe('end')
    expect(events).not.toContain('discard')
  })
})
