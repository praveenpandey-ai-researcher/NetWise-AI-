import { Connection } from './connection.js'
import { Microphone, describeMicrophoneError } from './microphone.js'
import { Player } from './player.js'
import { TurnDetector } from './turnDetector.js'

// The rest of the assistant's voice leaves the speakers a moment after playback ends.
const ECHO_TAIL_MS = 300
const REPLY_TIMEOUT_MS = 30000
const HISTORY_LIMIT = 20

export function toPcm16(frame) {
  const pcm = new Int16Array(frame.length)
  for (let i = 0; i < frame.length; i++) {
    pcm[i] = Math.max(-1, Math.min(1, frame[i])) * 32767
  }
  return pcm.buffer
}

/**
 * The conversation: what has been said, who is talking now, and what happens when
 * somebody interrupts.
 *
 * Every question gets a turn number and the server labels its replies with it, so
 * anything still arriving for an abandoned turn is recognised and ignored.
 *
 * Knows nothing about React. `subscribe` and `getState` fit useSyncExternalStore.
 */
export class Assistant {
  constructor(url, { messages = [], speakReplies = true } = {}, parts = {}) {
    this.listeners = new Set()
    this.connection = new (parts.Connection ?? Connection)(url, {
      status: (status) => this.#onStatus(status),
      message: (message) => this.#onMessage(message),
      audio: (buffer) => this.#onAudio(buffer),
    })
    this.microphone = new (parts.Microphone ?? Microphone)({
      frame: (frame, probability) => this.#onFrame(frame, probability),
      lost: () => this.#onMicrophoneLost(),
    })
    this.player = new (parts.Player ?? Player)(() => this.#onPlayback())
    this.detector = new TurnDetector({
      start: (frames) => this.#onSpeechStart(frames),
      audio: (frame) => this.#onSpeech(frame),
      end: () => this.#onSpeechEnd(),
      discard: () => this.#onSpeechDiscarded(),
    })

    this.turn = messages.reduce((highest, m) => Math.max(highest, m.turn ?? 0), 0)
    this.nextId = messages.length
    this.reply = null     // { turn, question, speak, isWritten, isDone, sentences }
    this.utterances = []  // speech the server has not made sense of yet, oldest first
    this.lastPlayed = 0

    this.state = {
      connection: 'connecting', // connecting | waking | online
      voice: 'off',             // off | starting | on
      muted: false,
      speakReplies,
      phase: 'idle',            // idle | listening | hearing | thinking | speaking
      loadingManuals: false,
      messages: messages.map((m, id) => ({ ...m, id, isStreaming: false })),
    }
  }

  // --- For the UI ---

  subscribe = (listener) => {
    this.listeners.add(listener)
    return () => this.listeners.delete(listener)
  }

  getState = () => this.state

  /** Loudness of whoever is talking. Read once per animation frame, so not part of the state. */
  get level() {
    return this.state.phase === 'speaking' ? this.player.level : this.microphone.level
  }

  open() {
    this.connection.open()
  }

  close() {
    this.stopVoice()
    clearTimeout(this.replyTimer)
    this.connection.close()
    this.player.dispose()
  }

  /** Call from a click or key press, or the browser may refuse to play sound. */
  async startVoice() {
    if (this.state.voice !== 'off') return
    this.player.unlock()
    this.#update({ voice: 'starting', muted: false })
    this.microphone.setMuted(false)
    try {
      if (await this.microphone.start()) this.#update({ voice: 'on' })
    } catch (error) {
      console.warn('Microphone failed:', error)
      this.#update({ voice: 'off' })
      this.#notice(describeMicrophoneError(error))
    }
  }

  stopVoice() {
    if (this.state.voice === 'off') return
    this.microphone.stop()
    if (this.detector.talking) this.#onSpeechDiscarded()
    this.detector.reset()
    this.interrupt()
    this.#update({ voice: 'off', muted: false })
  }

  toggleMute() {
    const muted = !this.state.muted
    // Muting right after a question means "that was all", not "forget it".
    if (muted) this.detector.finish()
    this.detector.reset()
    this.microphone.setMuted(muted)
    this.#update({ muted })
  }

  setSpeakReplies(speakReplies) {
    this.#update({ speakReplies })
    if (!speakReplies && this.state.voice === 'off') {
      this.#stopPlayback()
      this.#settleReply()
      this.#update()
    }
  }

  sendText(text) {
    const question = text.trim()
    if (!question) return
    const speak = this.state.voice !== 'off' || this.state.speakReplies
    if (speak) this.player.unlock()

    const turn = ++this.turn
    const heard = this.#abandonReply()
    this.#addMessage({ role: 'user', text: question, turn })
    this.#expectReply(turn, question, speak)
    this.connection.send({ type: 'query', turn, query: question, tts: speak, heard })
  }

  /** Stop talking, or stop thinking. */
  interrupt() {
    if (!this.reply && !this.utterances.length) return
    // Whatever is being said right now is a new question. Leave that alone.
    this.utterances = this.utterances.filter((u) => !u.isOver)
    const heard = this.#abandonReply()
    this.connection.send({ type: 'cancel', turn: this.turn, heard })
    this.#syncPlayback()
    this.#update()
  }

  newChat() {
    this.#abandonReply()
    this.utterances = []
    if (this.detector.talking) this.detector.reset()
    this.connection.send({ type: 'reset' })
    this.#syncPlayback()
    this.#update({ messages: [] })
  }

  /** The page became visible again. */
  wake() {
    this.connection.ping()
    this.microphone.wake()
    if (this.state.voice !== 'off') this.player.unlock()
  }

  // --- State ---

  #update(changes = {}) {
    const next = { ...this.state, ...changes }
    next.phase = this.#phase(next)
    this.state = next
    this.listeners.forEach((listener) => listener())
  }

  #phase({ voice, muted }) {
    if (this.detector.talking) return 'hearing'
    if (this.utterances.length) return 'thinking'
    if (this.player.active) return 'speaking'
    if (this.reply) return this.reply.isWritten && !this.reply.speak ? 'idle' : 'thinking'
    return voice === 'on' && !muted ? 'listening' : 'idle'
  }

  #setMessages(change) {
    this.#update({ messages: change(this.state.messages) })
  }

  #addMessage(message) {
    this.#setMessages((messages) => [...messages, { id: this.nextId++, ...message }])
  }

  #notice(text) {
    const last = this.state.messages.at(-1)
    if (last?.role === 'notice' && last.text === text) return
    this.#addMessage({ role: 'notice', text })
  }

  #editReply(turn, change) {
    this.#setMessages((messages) => {
      const exists = messages.some((m) => m.role === 'assistant' && m.turn === turn)
      const all = exists
        ? messages
        : [...messages, { id: this.nextId++, role: 'assistant', turn, text: '', isStreaming: true }]
      return all.map((m) => (m.role === 'assistant' && m.turn === turn ? { ...m, ...change(m) } : m))
    })
  }

  // --- Replies ---

  #expectReply(turn, question, speak) {
    this.reply = { turn, question, speak, isWritten: false, isDone: false, sentences: [] }
    this.#syncPlayback()
    this.#watchForSilence()
    this.#update({ loadingManuals: false })
  }

  /** @returns {number | undefined} how many sentences were heard, if any of it was spoken */
  #abandonReply() {
    const reply = this.reply
    this.reply = null
    clearTimeout(this.replyTimer)
    const heard = reply?.speak ? this.player.heard : undefined
    this.#stopPlayback()
    if (reply && (!reply.isDone || heard < reply.sentences.length)) {
      const spoken = reply.sentences.slice(0, heard).join(' ')
      this.#setMessages((messages) => messages.map((m) => (
        m.role === 'assistant' && m.turn === reply.turn
          ? { ...m, isStreaming: false, isInterrupted: true, ...(reply.speak && { heard: spoken }) }
          : m
      )))
    }
    return heard
  }

  #stopPlayback() {
    this.player.flush()
    if (this.lastPlayed === Infinity) this.lastPlayed = Date.now()
  }

  #settleReply() {
    clearTimeout(this.replyTimer)
    if (!this.reply?.isDone || this.player.active) return
    this.reply = null
    this.#update({ loadingManuals: false })
  }

  /** Never leave somebody waiting for an answer that is not coming. */
  #watchForSilence() {
    clearTimeout(this.replyTimer)
    this.replyTimer = setTimeout(() => {
      const isWaiting = (this.reply && !this.reply.isWritten) || this.utterances.some((u) => u.isOver)
      if (!isWaiting) return
      if (!this.connection.isOnline) {
        this.#watchForSilence() // It will be asked again once we are back.
        return
      }
      this.utterances = []
      this.#abandonReply()
      this.connection.send({ type: 'cancel', turn: this.turn })
      this.#notice('No answer came back. Please try that again.')
      this.#syncPlayback()
      this.#update({ loadingManuals: false })
    }, REPLY_TIMEOUT_MS)
  }

  /** Stay quiet while the user is, or may be, saying something. */
  #syncPlayback() {
    if (this.detector.talking || this.utterances.length) this.player.hold()
    else this.player.release()
  }

  #onPlayback() {
    if (this.player.active) this.lastPlayed = Infinity
    else if (this.lastPlayed === Infinity) this.lastPlayed = Date.now()
    this.#settleReply()
    this.#update()
  }

  // --- Listening ---

  #onFrame(frame, probability) {
    // The browser removes our own playback from the microphone signal, but not the
    // voice it uses for reading aloud. While that talks we cannot listen.
    if (this.player.active && this.player.usesBrowserVoice) {
      if (!this.detector.talking) this.detector.reset()
      return
    }
    const isPlaying = this.player.active || Date.now() - this.lastPlayed < ECHO_TAIL_MS
    this.detector.push(frame, probability, isPlaying)
  }

  #onSpeechStart(frames) {
    const unresolved = this.utterances.at(-1)
    const utterance = {
      turn: ++this.turn,
      interrupts: unresolved?.turn ?? this.reply?.turn,
      heard: unresolved || !this.reply ? 0 : this.player.heard,
      frames: frames.map(toPcm16),
      isOver: false,
    }
    this.utterances.push(utterance)
    this.#sendUtterance(utterance)
    this.#syncPlayback()
    this.#update()
  }

  #sendUtterance({ turn, interrupts, heard, frames, isOver }) {
    this.connection.send({ type: 'audio_start', turn, tts: true, interrupts, heard })
    frames.forEach((frame) => this.connection.send(frame))
    if (isOver) this.connection.send({ type: 'audio_end', turn })
  }

  #onSpeech(frame) {
    const pcm = toPcm16(frame)
    this.utterances.at(-1)?.frames.push(pcm)
    this.connection.send(pcm)
  }

  #onSpeechEnd() {
    const utterance = this.utterances.at(-1)
    if (!utterance) return
    utterance.isOver = true
    this.connection.send({ type: 'audio_end', turn: utterance.turn })
    this.#watchForSilence()
    this.#update()
  }

  #onSpeechDiscarded() {
    const utterance = this.utterances.pop()
    if (utterance) this.connection.send({ type: 'audio_abort', turn: utterance.turn })
    this.#syncPlayback()
    this.#update()
  }

  #onMicrophoneLost() {
    this.stopVoice()
    this.#notice('The microphone was disconnected. Start voice chat again when it is back.')
  }

  // --- From the server ---

  #onStatus(connection) {
    this.#update({ connection })
  }

  /** The server may have restarted, so remind it of everything and ask again. */
  #onReady() {
    const { reply } = this
    const isUnanswered = reply && !reply.isWritten
    this.connection.send({ type: 'hello', history: this.#history(isUnanswered ? reply.turn : undefined) })

    if (isUnanswered) {
      this.#stopPlayback()
      reply.sentences = []
      this.#setMessages((messages) => messages.filter((m) => !(m.role === 'assistant' && m.turn === reply.turn)))
      this.connection.send({ type: 'query', turn: reply.turn, query: reply.question, tts: reply.speak })
      this.#watchForSilence()
    } else if (reply && !reply.isDone) {
      // We have the text but lost the end of the speech.
      reply.isDone = true
      this.player.finish()
      this.#settleReply()
    }
    this.utterances.forEach((utterance) => this.#sendUtterance(utterance))
  }

  #history(exceptTurn) {
    return this.state.messages
      .filter((m) => m.role !== 'notice' && m.turn !== exceptTurn)
      .map((m) => ({ role: m.role, content: m.heard ?? m.text }))
      .filter((m) => m.content)
      .slice(-HISTORY_LIMIT)
  }

  #resolveUtterance(turn) {
    this.utterances = this.utterances.filter((u) => u.turn > turn)
  }

  #onMessage(message) {
    switch (message.type) {
      case 'ready':
        this.#onReady()
        return
      case 'transcript':
        this.#onTranscript(message)
        return
      case 'no_speech':
      case 'stt_unavailable':
        this.#resolveUtterance(message.turn)
        this.#syncPlayback()
        if (message.type === 'stt_unavailable') {
          this.#notice("Speech recognition isn't responding right now. Try again in a minute, or type your question.")
        }
        this.#update()
        return
      default:
        if (this.reply && message.turn === this.reply.turn) this.#onReplyMessage(message)
    }
  }

  #onTranscript({ turn, text, continues }) {
    if (!this.utterances.some((u) => u.turn === turn)) {
      // Abandoned while it was being recognised, for example by starting a new chat.
      if (!this.reply) this.connection.send({ type: 'cancel', turn, heard: 0 })
      return
    }
    this.#resolveUtterance(turn)
    this.#abandonReply()
    if (this.state.messages.some((m) => m.role === 'user' && m.turn === continues)) {
      // They had only paused. Extend the question and forget the premature answer.
      this.#setMessages((messages) => messages
        .filter((m) => !(m.role === 'assistant' && m.turn === continues))
        .map((m) => (m.turn === continues ? { ...m, text, turn } : m)))
    } else {
      this.#addMessage({ role: 'user', text, turn })
    }
    this.#expectReply(turn, text, true)
  }

  #onReplyMessage(message) {
    const { reply } = this
    if (!reply.isWritten) this.#watchForSilence()

    switch (message.type) {
      case 'loading_manuals':
        this.#update({ loadingManuals: true })
        break
      case 'generating_response':
        this.#update({ loadingManuals: false })
        break
      case 'response_delta':
        this.#editReply(reply.turn, (m) => ({ text: m.text + message.text }))
        break
      case 'response_generated':
        reply.isWritten = true
        this.#editReply(reply.turn, () => ({ text: message.response, sources: message.sources, isStreaming: false }))
        break
      case 'sentence':
        reply.sentences.push(message.text)
        // Speech may have been switched off since the question was asked.
        if (this.state.voice !== 'off' || this.state.speakReplies) {
          this.player.addSentence(message.index, message.text, message.has_audio)
        }
        break
      case 'reply_done':
        reply.isDone = true
        this.player.finish()
        this.#settleReply()
        break
      case 'error':
        reply.isDone = reply.isWritten = true
        this.#setMessages((messages) => messages.map((m) => ({ ...m, isStreaming: false })))
        this.player.finish()
        this.#notice(message.message)
        this.#settleReply()
        break
    }
  }

  #onAudio(buffer) {
    const header = new DataView(buffer)
    const turn = header.getUint32(0, true)
    const sentence = header.getUint32(4, true)
    if (turn !== this.reply?.turn) return
    this.player.addAudio(sentence, new Int16Array(buffer, 8, (buffer.byteLength - 8) >> 1))
  }
}
