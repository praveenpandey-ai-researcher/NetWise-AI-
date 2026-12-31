/**
 * Decides when the user starts and finishes talking.
 *
 * Works on one 32 ms microphone frame at a time, given the probability that it
 * contains speech. Holds no timers and touches no browser APIs.
 */

// 0.7 s of quiet ends a turn. Shorter cuts people off when they stop to think;
// longer feels sluggish. If we do get it wrong, the server joins the two halves.
const END_SILENCE_FRAMES = 22
const MAX_FRAMES = 1700 // 54 s; the server stops listening at 60

// Anything shorter than this is a click or a cough, not a word.
const MIN_VOICED_FRAMES = 5

// Once talking, a softer syllable still counts.
const KEEP_GOING = 0.35

// Talking over the assistant takes clearer evidence, because what is left of its
// own voice after echo cancellation can sound a little like speech. It still has to be
// quick enough to catch a lone "wait" or "stop".
const NORMAL = { window: 5, voiced: 3, probability: 0.5, lead: 16 }
const OVER_ASSISTANT = { window: 8, voiced: 5, probability: 0.7, lead: 24 }
const ECHO_LEVEL = 0.2 // of the user's usual loudness

export function loudness(frame) {
  let sum = 0
  for (let i = 0; i < frame.length; i++) sum += frame[i] * frame[i]
  return Math.sqrt(sum / frame.length)
}

export class TurnDetector {
  /**
   * @param {object} on
   * @param {(frames: Float32Array[]) => void} on.start speech began; includes the moment before it
   * @param {(frame: Float32Array) => void} on.audio more of the same speech
   * @param {() => void} on.end they have finished
   * @param {() => void} on.discard it was too short to have been speech
   */
  constructor(on) {
    this.on = on
    this.usualLevel = 0
    this.reset()
  }

  reset() {
    this.recent = []
    this.talking = false
    this.voiced = 0
    this.silence = 0
    this.frames = 0
    this.level = 0
    this.overAssistant = false
  }

  push(frame, probability, assistantIsSpeaking = false) {
    const level = loudness(frame)
    if (this.talking) {
      this.#continue(frame, probability, level)
      return
    }

    this.recent.push({ frame, probability, level })
    if (this.recent.length > OVER_ASSISTANT.lead) this.recent.shift()

    const rule = assistantIsSpeaking ? OVER_ASSISTANT : NORMAL
    const minimumLevel = assistantIsSpeaking ? this.usualLevel * ECHO_LEVEL : 0
    const voiced = this.recent
      .slice(-rule.window)
      .filter((f) => f.probability >= rule.probability && f.level >= minimumLevel)
    if (voiced.length < rule.voiced) return

    const lead = this.recent.slice(-rule.lead).map((f) => f.frame)
    this.reset()
    this.talking = true
    this.overAssistant = assistantIsSpeaking
    this.voiced = voiced.length
    this.level = voiced.reduce((sum, f) => sum + f.level, 0)
    this.frames = lead.length
    this.on.start(lead)
  }

  /** Stop waiting for silence: the user says they are done. */
  finish() {
    if (!this.talking) return
    const { voiced, level, overAssistant } = this
    this.reset()
    if (voiced < MIN_VOICED_FRAMES) {
      this.on.discard()
      return
    }
    if (!overAssistant) {
      const average = level / voiced
      this.usualLevel = this.usualLevel ? this.usualLevel * 0.7 + average * 0.3 : average
    }
    this.on.end()
  }

  #continue(frame, probability, level) {
    this.on.audio(frame)
    this.frames++
    if (probability >= KEEP_GOING) {
      this.voiced++
      this.level += level
      this.silence = 0
    } else {
      this.silence++
    }
    if (this.silence >= END_SILENCE_FRAMES || this.frames >= MAX_FRAMES) this.finish()
  }
}
