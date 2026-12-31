export const PLAYBACK_RATE = 24000

// Headroom before the first sample, to ride out uneven delivery.
const LEAD_SECONDS = 0.08
const FADE_SECONDS = 0.04
const TICK_MS = 50

/**
 * Plays one spoken reply at a time, sentence by sentence, as it arrives.
 *
 * Keeps count of the sentences the user has heard, so an interrupted assistant
 * knows where it was cut off. Sentences the server could not synthesise are read
 * out by the browser's own voice.
 */
export class Player {
  /** @param {() => void} onChange playback started, moved on to a new sentence, or finished */
  constructor(onChange) {
    this.onChange = onChange
    this.context = null
    this.held = false
    this.sources = new Set()
    this.#clear()
  }

  #clear() {
    this.queue = []       // sentences not completely handed to the browser yet
    this.starts = []      // when each sentence with audio begins, in context time
    this.heard = 0        // sentences that have begun playing
    this.endTime = 0
    this.active = false
    this.finished = false // the server has nothing more to send
    this.usesBrowserVoice = false
  }

  /** Must first be called from a click or key press, or browsers keep it silent. */
  unlock() {
    if (!this.context) {
      try {
        this.context = new AudioContext({ sampleRate: PLAYBACK_RATE })
      } catch {
        this.context = new AudioContext()
      }
      this.gain = this.context.createGain()
      this.analyser = this.context.createAnalyser()
      this.analyser.fftSize = 512
      this.samples = new Float32Array(this.analyser.fftSize)
      this.gain.connect(this.analyser).connect(this.context.destination)
    }
    if (!this.held) this.context.resume().catch(() => {})
  }

  addSentence(index, text, hasAudio) {
    const previous = this.queue.at(-1)
    if (previous) previous.complete = true
    this.queue.push({ index, text, hasAudio, chunks: [], complete: false, begun: false })
    this.#begin()
  }

  /** @param {Int16Array} samples */
  addAudio(index, samples) {
    const sentence = this.queue.find((s) => s.index === index)
    if (!sentence || !samples.length) return
    sentence.chunks.push(samples)
    this.#begin()
  }

  /** Nothing more is coming for this reply. */
  finish() {
    const last = this.queue.at(-1)
    if (last) last.complete = true
    this.finished = true
    this.#pump()
  }

  /** Go quiet without losing the place, while we find out whether that was an interruption. */
  hold() {
    if (this.held) return
    this.held = true
    clearTimeout(this.suspendTimer)
    if (this.usesBrowserVoice) speechSynthesis.pause()
    if (!this.context) return
    this.#fadeTo(0)
    this.suspendTimer = setTimeout(() => this.context.suspend().catch(() => {}), FADE_SECONDS * 1000)
  }

  release() {
    if (!this.held) return
    this.held = false
    clearTimeout(this.suspendTimer)
    if (this.usesBrowserVoice) speechSynthesis.resume()
    if (this.context) {
      this.context.resume().catch(() => {})
      this.#fadeTo(1)
    }
    this.#pump()
  }

  /** Drop the reply. */
  flush() {
    clearInterval(this.timer)
    this.timer = null
    for (const source of this.sources) {
      source.onended = null
      source.stop()
      source.disconnect()
    }
    this.sources.clear()
    if (this.usesBrowserVoice) speechSynthesis.cancel()
    clearTimeout(this.voiceTimer)
    this.#clear()
  }

  /** Loudness right now, for the animation. */
  get level() {
    if (!this.active || this.held || !this.analyser) return 0
    if (this.usesBrowserVoice) return 0.08 + 0.05 * Math.sin(performance.now() / 90)
    this.analyser.getFloatTimeDomainData(this.samples)
    let sum = 0
    for (const s of this.samples) sum += s * s
    return Math.sqrt(sum / this.samples.length)
  }

  dispose() {
    this.flush()
    clearTimeout(this.suspendTimer)
    this.context?.close().catch(() => {})
    this.context = null
    this.held = false
  }

  #fadeTo(value) {
    const { gain } = this.gain
    const now = this.context.currentTime
    gain.cancelScheduledValues(now)
    gain.setValueAtTime(gain.value, now)
    gain.linearRampToValueAtTime(value, now + FADE_SECONDS)
  }

  #begin() {
    this.unlock()
    if (!this.active) {
      this.active = true
      this.onChange()
    }
    this.timer ??= setInterval(() => this.#pump(), TICK_MS)
    this.#pump()
  }

  /** Move as much of the queue along as possible. */
  #pump() {
    while (this.queue.length) {
      const sentence = this.queue[0]
      if (sentence.hasAudio) {
        while (sentence.chunks.length) this.#schedule(sentence, sentence.chunks.shift())
        if (!sentence.complete) break
        this.queue.shift()
      } else {
        if (!sentence.begun && !this.held && this.#audioIsOver()) this.#readAloud(sentence)
        break
      }
    }

    const heard = this.starts.filter((s) => s.time <= this.context?.currentTime).at(-1)
    if (heard && heard.index + 1 > this.heard) {
      this.heard = heard.index + 1
      this.onChange()
    }
    if (this.active && this.finished && !this.queue.length && !this.held && this.#audioIsOver()) {
      clearInterval(this.timer)
      this.timer = null
      this.active = false
      this.onChange()
    }
  }

  #audioIsOver() {
    return !this.context || this.context.currentTime >= this.endTime
  }

  #schedule(sentence, samples) {
    const buffer = this.context.createBuffer(1, samples.length, PLAYBACK_RATE)
    const channel = buffer.getChannelData(0)
    for (let i = 0; i < samples.length; i++) channel[i] = samples[i] / 32768

    const source = this.context.createBufferSource()
    source.buffer = buffer
    source.connect(this.gain)
    source.onended = () => this.sources.delete(source)
    this.sources.add(source)

    if (this.endTime <= this.context.currentTime) this.endTime = this.context.currentTime + LEAD_SECONDS
    source.start(this.endTime)
    if (!sentence.begun) {
      sentence.begun = true
      this.starts.push({ index: sentence.index, time: this.endTime })
    }
    this.endTime += buffer.duration
  }

  #readAloud(sentence) {
    sentence.begun = true
    this.heard = sentence.index + 1
    this.onChange()

    const next = () => {
      clearTimeout(this.voiceTimer)
      if (this.queue[0] !== sentence) return // flushed meanwhile
      this.queue.shift()
      this.#pump()
    }
    if (!('speechSynthesis' in globalThis)) {
      next()
      return
    }
    this.usesBrowserVoice = true
    const utterance = new SpeechSynthesisUtterance(sentence.text)
    utterance.lang = 'en-US'
    utterance.onend = utterance.onerror = next
    // Some browsers occasionally never report the end.
    this.voiceTimer = setTimeout(next, 4000 + sentence.text.length * 120)
    speechSynthesis.speak(utterance)
  }
}
