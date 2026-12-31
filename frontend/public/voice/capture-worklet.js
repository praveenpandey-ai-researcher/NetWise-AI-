/**
 * Runs on the audio thread: turns whatever rate the microphone delivers into
 * 512-sample frames at 16 kHz, the size the voice detector works on. The page
 * has already filtered out everything above 8 kHz, so interpolating is enough.
 */
const TARGET_RATE = 16000
const FRAME_SAMPLES = 512

class CaptureProcessor extends AudioWorkletProcessor {
  constructor() {
    super()
    this.step = sampleRate / TARGET_RATE
    this.position = 0 // of the next output sample, relative to the current block
    this.previous = 0 // last input sample of the previous block
    this.frame = new Float32Array(FRAME_SAMPLES)
    this.filled = 0
  }

  process(inputs) {
    const input = inputs[0][0]
    if (!input) return true

    while (this.position <= input.length - 1) {
      const index = Math.floor(this.position)
      const before = index < 0 ? this.previous : input[index]
      const after = input[Math.min(index + 1, input.length - 1)]
      this.frame[this.filled++] = before + (after - before) * (this.position - index)
      this.position += this.step

      if (this.filled === FRAME_SAMPLES) {
        this.port.postMessage(this.frame, [this.frame.buffer])
        this.frame = new Float32Array(FRAME_SAMPLES)
        this.filled = 0
      }
    }
    this.position -= input.length
    this.previous = input[input.length - 1]
    return true
  }
}

registerProcessor('netwise-capture', CaptureProcessor)
