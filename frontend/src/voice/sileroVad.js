/**
 * Silero VAD v6 (16 kHz) in plain JavaScript.
 *
 * Answers one question about each 32 ms of microphone audio: is somebody
 * talking? A loudness threshold cannot tell a voice from a keyboard, a fan or a
 * slammed door, and in a hands-free conversation every one of those would cut
 * the assistant off mid-sentence.
 *
 * The network is tiny (about 244k parameters), so it is evaluated directly here.
 * Running the original ONNX file would mean shipping a ~12 MB WebAssembly
 * runtime to do the same half a millisecond of arithmetic. The output matches
 * onnxruntime to within float16 rounding; see __tests__/sileroVad.test.js.
 *
 * Layers: STFT magnitude -> 4 x (conv1d + ReLU) -> LSTM cell -> 1x1 conv -> sigmoid
 *
 * Model weights: https://github.com/snakers4/silero-vad, MIT License,
 * Copyright (c) 2020-present Silero Team. See public/voice/SILERO-LICENSE.txt.
 */

export const VAD_SAMPLE_RATE = 16000
export const VAD_FRAME_SAMPLES = 512 // 32 ms

const CONTEXT = 64 // tail of the previous frame, prepended to the current one
const WINDOW = 256
const HOP = 128
const HALF = WINDOW / 2
const BINS = HALF + 1
const STEPS = 4 // STFT columns per frame
const HIDDEN = 128

// [inputChannels, outputChannels, stride] for each conv block; kernel is 3.
const CONVS = [
  [BINS, 128, 1],
  [128, 64, 2],
  [64, 64, 2],
  [64, HIDDEN, 1],
]

const EXPECTED_PARAMS =
  CONVS.reduce((sum, [inputs, outputs]) => sum + outputs * inputs * 3 + outputs, 0) +
  4 * HIDDEN * HIDDEN * 2 + // LSTM input and recurrent weights
  4 * HIDDEN * 2 + //          LSTM biases
  HIDDEN + 1 //                output layer

const sigmoid = (x) => 1 / (1 + Math.exp(-x))

/** Decode little-endian IEEE half floats. Float16Array is still too new to rely on. */
export function decodeFloat16(buffer) {
  const view = new DataView(buffer)
  const out = new Float32Array(view.byteLength / 2)
  for (let i = 0; i < out.length; i++) {
    const half = view.getUint16(i * 2, true)
    const sign = half & 0x8000 ? -1 : 1
    const exponent = (half >> 10) & 0x1f
    const fraction = half & 0x3ff
    out[i] = exponent === 0
      ? sign * fraction * 2 ** -24
      : sign * (1 + fraction / 1024) * 2 ** (exponent - 15)
  }
  return out
}

export class SileroVad {
  /** @param {Float32Array} weights all parameters, in the order they are read below */
  constructor(weights) {
    if (weights.length !== EXPECTED_PARAMS) {
      throw new Error(`Voice model is corrupt: ${weights.length} parameters, expected ${EXPECTED_PARAMS}`)
    }

    let offset = 0
    const take = (count) => weights.subarray(offset, (offset += count))

    this.convs = CONVS.map(([inputs, outputs, stride]) => {
      // Stored as [output][input][kernel]. Reorder to [output][kernel][input] so
      // the innermost loop walks memory in order, which is what makes this fast
      // enough for phones.
      const stored = take(outputs * inputs * 3)
      const weight = new Float32Array(stored.length)
      for (let o = 0; o < outputs; o++) {
        for (let i = 0; i < inputs; i++) {
          for (let k = 0; k < 3; k++) {
            weight[(o * 3 + k) * inputs + i] = stored[(o * inputs + i) * 3 + k]
          }
        }
      }
      return { inputs, outputs, stride, weight, bias: take(outputs) }
    })
    this.inputWeight = take(4 * HIDDEN * HIDDEN)
    this.recurrentWeight = take(4 * HIDDEN * HIDDEN)
    this.inputBias = take(4 * HIDDEN)
    this.recurrentBias = take(4 * HIDDEN)
    this.outputWeight = take(HIDDEN)
    this.outputBias = take(1)[0]

    // Hann-windowed Fourier basis. Around the middle of the window the cosine is
    // symmetric and the sine antisymmetric, so half of each is enough: samples n
    // and WINDOW - n are combined first (see #spectrum).
    this.cos = new Float32Array(BINS * HALF)
    this.sin = new Float32Array(BINS * HALF)
    for (let bin = 0; bin < BINS; bin++) {
      for (let n = 0; n < HALF; n++) {
        const hann = 0.5 - 0.5 * Math.cos((2 * Math.PI * n) / WINDOW)
        const angle = (2 * Math.PI * bin * n) / WINDOW
        this.cos[bin * HALF + n] = Math.cos(angle) * hann
        this.sin[bin * HALF + n] = Math.sin(angle) * hann
      }
    }

    this.signal = new Float32Array(CONTEXT + VAD_FRAME_SAMPLES + CONTEXT)
    this.even = new Float32Array(HALF)
    this.odd = new Float32Array(HALF)
    this.gates = new Float32Array(4 * HIDDEN)
    this.reset()
  }

  /** Forget everything heard so far. */
  reset() {
    this.context = new Float32Array(CONTEXT)
    this.hidden = new Float32Array(HIDDEN)
    this.cell = new Float32Array(HIDDEN)
  }

  /**
   * @param {Float32Array} frame 512 mono samples at 16 kHz, in the range -1..1
   * @returns {number} probability from 0 to 1 that the frame contains speech
   */
  process(frame) {
    const features = this.#encode(this.#spectrum(frame))
    this.#lstm(features)

    let logit = this.outputBias
    for (let i = 0; i < HIDDEN; i++) {
      if (this.hidden[i] > 0) logit += this.outputWeight[i] * this.hidden[i]
    }
    return sigmoid(logit)
  }

  /** Magnitude spectrum, laid out as [step][bin]. */
  #spectrum(frame) {
    const { signal, cos, sin, even, odd } = this
    signal.set(this.context, 0)
    signal.set(frame, CONTEXT)
    this.context.set(frame.subarray(VAD_FRAME_SAMPLES - CONTEXT))

    // Reflect-pad the right edge, as the model was trained.
    const end = CONTEXT + VAD_FRAME_SAMPLES
    for (let i = 0; i < CONTEXT; i++) signal[end + i] = signal[end - 2 - i]

    const magnitude = new Float32Array(STEPS * BINS)
    for (let step = 0; step < STEPS; step++) {
      const start = step * HOP
      for (let n = 1; n < HALF; n++) {
        const left = signal[start + n]
        const right = signal[start + WINDOW - n]
        even[n] = left + right
        odd[n] = left - right
      }
      // The window is 0 at n = 0 and 1 at the midpoint, where the cosine is +-1.
      const middle = signal[start + HALF]
      for (let bin = 0; bin < BINS; bin++) {
        const row = bin * HALF
        let real = bin % 2 ? -middle : middle
        let imaginary = 0
        for (let n = 1; n < HALF; n++) {
          real += cos[row + n] * even[n]
          imaginary += sin[row + n] * odd[n]
        }
        magnitude[step * BINS + bin] = Math.sqrt(real * real + imaginary * imaginary)
      }
    }
    return magnitude
  }

  /** The conv stack. Data is laid out as [step][channel] throughout. */
  #encode(input) {
    let data = input
    let steps = STEPS
    for (const { inputs, outputs, stride, weight, bias } of this.convs) {
      const outSteps = Math.floor((steps - 1) / stride) + 1
      const out = new Float32Array(outSteps * outputs)
      for (let t = 0; t < outSteps; t++) {
        for (let o = 0; o < outputs; o++) {
          let sum = bias[o]
          for (let k = 0; k < 3; k++) {
            const step = t * stride + k - 1
            if (step < 0 || step >= steps) continue // zero padding
            const w = (o * 3 + k) * inputs
            const d = step * inputs
            for (let c = 0; c < inputs; c++) sum += weight[w + c] * data[d + c]
          }
          out[t * outputs + o] = sum > 0 ? sum : 0
        }
      }
      data = out
      steps = outSteps
    }
    return data // steps is 1 by now, so this is one 128-wide vector
  }

  #lstm(input) {
    const { gates, hidden, cell } = this
    for (let g = 0; g < 4 * HIDDEN; g++) {
      let sum = this.inputBias[g] + this.recurrentBias[g]
      const row = g * HIDDEN
      for (let i = 0; i < HIDDEN; i++) {
        sum += this.inputWeight[row + i] * input[i] + this.recurrentWeight[row + i] * hidden[i]
      }
      gates[g] = sum
    }
    for (let i = 0; i < HIDDEN; i++) {
      const keepInput = sigmoid(gates[i])
      const keepCell = sigmoid(gates[HIDDEN + i])
      const candidate = Math.tanh(gates[2 * HIDDEN + i])
      const expose = sigmoid(gates[3 * HIDDEN + i])
      cell[i] = keepCell * cell[i] + keepInput * candidate
      hidden[i] = expose * Math.tanh(cell[i])
    }
  }
}

/** Download the weights and build the detector. */
export async function loadSileroVad(url) {
  const response = await fetch(url)
  if (!response.ok) throw new Error(`Voice model request failed: HTTP ${response.status}`)
  return new SileroVad(decodeFloat16(await response.arrayBuffer()))
}
