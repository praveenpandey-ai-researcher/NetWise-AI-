import { loadSileroVad, VAD_SAMPLE_RATE } from './sileroVad.js'
import { loudness } from './turnDetector.js'

const MODEL_URL = '/voice/silero-vad-v6-16k.f16.bin'
const WORKLET_URL = '/voice/capture-worklet.js'

/** Why the microphone could not be opened, in words that help. */
export function describeMicrophoneError(error) {
  switch (error?.name) {
    case 'NotAllowedError':
    case 'SecurityError':
      return 'Microphone access is blocked. Allow it from the icon next to the address bar, then start voice chat again.'
    case 'NotFoundError':
    case 'OverconstrainedError':
      return "I can't find a microphone. Plug one in or switch it on, then start voice chat again."
    case 'NotReadableError':
    case 'AbortError':
      return 'Another app is using the microphone. Close it, then start voice chat again.'
    case 'UnsupportedError':
      return "This browser can't share the microphone with this page. Open it over HTTPS in an up-to-date browser."
    default:
      return "The microphone couldn't be started. Try again, or type your question."
  }
}

/** Stands in for the voice model if it cannot be downloaded: louder than the room means speech. */
export class LoudnessDetector {
  floor = 0.005

  process(frame) {
    const level = loudness(frame)
    // Follows the room down quickly and up slowly, so speech does not become the floor.
    this.floor += (level - this.floor) * (level < this.floor ? 0.2 : 0.004)
    return level > Math.max(0.012, this.floor * 3) ? 0.9 : 0.05
  }

  reset() {}
}

let detector = null

/** Fetch the voice model ahead of time. Kept for the life of the page. */
export function preloadVoiceModel() {
  detector ??= loadSileroVad(MODEL_URL).catch((error) => {
    console.warn('Using the simple voice detector:', error)
    detector = null // so the next conversation tries again
    return new LoudnessDetector()
  })
  return detector
}

/** Delivers the microphone as 16 kHz frames, each with the chance that it is speech. */
export class Microphone {
  /**
   * @param {object} on
   * @param {(frame: Float32Array, probability: number) => void} on.frame
   * @param {() => void} on.lost the device went away
   */
  constructor(on) {
    this.on = on
    this.level = 0
    this.muted = false
    this.stream = null
    this.context = null
    this.attempt = 0
  }

  /** @returns {Promise<boolean>} false if stop() was called in the meantime */
  async start() {
    const attempt = ++this.attempt
    if (!navigator.mediaDevices?.getUserMedia || typeof AudioWorkletNode === 'undefined') {
      throw Object.assign(new Error('No microphone API'), { name: 'UnsupportedError' })
    }

    // Created before the first await, while the click that got us here still counts.
    const context = new AudioContext()
    let stream
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
      })
      const [model] = await Promise.all([
        preloadVoiceModel(),
        context.audioWorklet.addModule(WORKLET_URL),
        context.resume(),
      ])
      if (attempt !== this.attempt) throw new DOMException('Superseded', 'AbortError')

      model.reset()
      this.stream = stream
      this.context = context
      this.#connect(context, stream, model)
      this.setMuted(this.muted)
      return true
    } catch (error) {
      stream?.getTracks().forEach((track) => track.stop())
      context.close().catch(() => {})
      if (attempt !== this.attempt) return false
      throw error
    }
  }

  #connect(context, stream, model) {
    const source = context.createMediaStreamSource(stream)
    const worklet = new AudioWorkletNode(context, 'netwise-capture', { numberOfOutputs: 1 })

    // Two passes remove what a 16 kHz signal cannot hold, which would otherwise
    // fold back into the voice as a metallic hiss.
    let node = source
    for (let i = 0; i < 2; i++) {
      const filter = new BiquadFilterNode(context, { type: 'lowpass', frequency: VAD_SAMPLE_RATE * 0.45 })
      node = node.connect(filter)
    }
    node.connect(worklet)
    // Silent, but browsers only run nodes that lead to an output.
    worklet.connect(context.destination)

    worklet.port.onmessage = ({ data: frame }) => {
      if (this.context !== context || this.muted) return
      this.level = loudness(frame)
      this.on.frame(frame, model.process(frame))
    }
    stream.getAudioTracks()[0].onended = () => {
      if (this.context === context) this.on.lost()
    }
  }

  setMuted(muted) {
    this.muted = muted
    if (muted) this.level = 0
    this.stream?.getAudioTracks().forEach((track) => { track.enabled = !muted })
  }

  /** Browsers pause audio when a phone locks or takes a call. */
  wake() {
    if (this.context && this.context.state !== 'running') this.context.resume().catch(() => {})
  }

  stop() {
    this.attempt++
    this.level = 0
    this.stream?.getTracks().forEach((track) => track.stop())
    this.context?.close().catch(() => {})
    this.stream = this.context = null
  }
}
