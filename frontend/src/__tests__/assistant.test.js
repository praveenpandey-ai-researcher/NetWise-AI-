import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { Assistant } from '../voice/assistant.js'

let connection, microphone, player

class FakeConnection {
  constructor(url, on) { this.on = on; this.sent = []; this.isOnline = false; connection = this }
  open() {}
  close() {}
  ping() {}
  send(data) { if (this.isOnline) this.sent.push(data) }
  goOnline() { this.isOnline = true; this.on.status('online'); this.receive('ready') }
  goOffline() { this.isOnline = false; this.sent = []; this.on.status('connecting') }
  receive(type, fields) { this.on.message({ type, ...fields }) }
  get messages() { return this.sent.filter((m) => !(m instanceof ArrayBuffer)) }
  last(type) { return this.messages.findLast((m) => m.type === type) }
}

class FakeMicrophone {
  constructor(on) { this.on = on; this.level = 0; microphone = this }
  async start() { if (this.error) throw this.error; return true }
  stop() {}
  wake() {}
  setMuted() {}
  hear(count, probability) {
    for (let i = 0; i < count; i++) this.on.frame(new Float32Array(512).fill(0.1), probability)
  }
  say() { this.hear(20, 0.95); this.hear(25, 0.01) }
}

class FakePlayer {
  constructor(onChange) { this.onChange = onChange; this.active = false; this.heard = 0; this.held = false; player = this }
  unlock() {}
  addSentence() { this.active = true; this.onChange() }
  addAudio(index, samples) { this.lastAudio = [index, samples.length] }
  finish() { this.isFinished = true }
  hold() { this.held = true }
  release() { this.held = false }
  flush() { this.active = false; this.heard = 0 }
  dispose() {}
  hearUpTo(count) { this.heard = count; this.onChange() }
  complete() { this.active = false; this.onChange() }
}

function setup(options) {
  const assistant = new Assistant('ws://x', options, {
    Connection: FakeConnection, Microphone: FakeMicrophone, Player: FakePlayer,
  })
  return assistant
}

const reply = (turn, sentences = ['One thing.', 'Another thing.']) => {
  connection.receive('response_delta', { turn, text: sentences.join(' ') })
  connection.receive('response_generated', { turn, response: sentences.join(' '), sources: [] })
  sentences.forEach((text, index) => connection.receive('sentence', { turn, index, text, has_audio: true }))
  connection.receive('reply_done', { turn })
}
const texts = (assistant) => assistant.getState().messages.map((m) => [m.role, m.text])

beforeEach(() => vi.useFakeTimers())
afterEach(() => vi.useRealTimers())

async function talking() {
  const assistant = setup()
  connection.goOnline()
  await assistant.startVoice()
  return assistant
}

/** Ask by voice and get as far as the reply being played. */
async function speaking() {
  const assistant = await talking()
  microphone.say()
  connection.receive('transcript', { turn: 1, text: 'How do I reset it?' })
  reply(1)
  player.hearUpTo(1)
  return assistant
}

describe('Assistant', () => {
  it('goes from listening to thinking to speaking and back by itself', async () => {
    const assistant = await talking()
    const phase = () => assistant.getState().phase
    expect(phase()).toBe('listening')
    microphone.hear(10, 0.95)
    expect(phase()).toBe('hearing')
    microphone.hear(25, 0.01)
    expect(phase()).toBe('thinking')
    expect(connection.messages.map((m) => m.type)).toEqual(['hello', 'audio_start', 'audio_end'])

    connection.receive('transcript', { turn: 1, text: 'What is DHCP?' })
    expect(phase()).toBe('thinking')
    reply(1)
    expect(phase()).toBe('speaking')
    player.complete()
    expect(phase()).toBe('listening')
    expect(texts(assistant)).toEqual([['user', 'What is DHCP?'], ['assistant', 'One thing. Another thing.']])
  })

  it('stops for an interruption and answers that instead', async () => {
    const assistant = await speaking()
    microphone.hear(10, 0.95)
    expect(player.held).toBe(true)
    expect(connection.last('audio_start')).toMatchObject({ turn: 2, interrupts: 1, heard: 1 })
    microphone.hear(25, 0.01)
    connection.receive('transcript', { turn: 2, text: 'Never mind that.' })
    expect(player).toMatchObject({ active: false, held: false })
    expect(assistant.getState().messages[1]).toMatchObject({ isInterrupted: true, heard: 'One thing.' })

    connection.receive('response_delta', { turn: 1, text: 'late words' })
    expect(texts(assistant).at(-1)).toEqual(['user', 'Never mind that.'])
  })

  it('carries on after a noise', async () => {
    const assistant = await speaking()
    microphone.say()
    expect(player.held).toBe(true)
    connection.receive('no_speech', { turn: 2 })
    expect(player).toMatchObject({ active: true, held: false })
    expect(assistant.getState().phase).toBe('speaking')
    expect(assistant.getState().messages[1].isInterrupted).toBeUndefined()
  })

  it('joins a question asked in two halves', async () => {
    const assistant = await talking()
    microphone.say()
    connection.receive('transcript', { turn: 1, text: 'How do I reset' })
    connection.receive('response_delta', { turn: 1, text: 'Reset wh' })
    microphone.say()
    expect(connection.last('audio_start')).toMatchObject({ interrupts: 1, heard: 0 })
    connection.receive('transcript', { turn: 2, text: 'How do I reset my router', continues: 1 })
    expect(texts(assistant)).toEqual([['user', 'How do I reset my router']])
  })

  it('stays quiet while a second utterance is still being recognised', async () => {
    await talking()
    microphone.say()
    microphone.say()
    connection.receive('transcript', { turn: 1, text: 'First' })
    expect(player.held).toBe(true)
    connection.receive('no_speech', { turn: 2 })
    expect(player.held).toBe(false)
  })

  it('asks again after losing the connection', () => {
    const assistant = setup({ messages: [{ role: 'user', text: 'Hi', turn: 4 }, { role: 'assistant', text: 'Hello.', turn: 4 }] })
    assistant.sendText('What is NAT?')
    connection.goOnline()
    const [hello, query] = connection.messages
    expect(hello.history).toEqual([{ role: 'user', content: 'Hi' }, { role: 'assistant', content: 'Hello.' }])
    expect(query).toMatchObject({ type: 'query', turn: 5, query: 'What is NAT?' })

    connection.receive('response_delta', { turn: 5, text: 'NAT is' })
    connection.goOffline()
    connection.goOnline()
    expect(connection.last('query')).toMatchObject({ turn: 5 })
    reply(5)
    expect(texts(assistant).at(-1)).toEqual(['assistant', 'One thing. Another thing.'])
    expect(assistant.getState().messages).toHaveLength(4)
  })

  it('sends speech again if the connection dropped before it was understood', async () => {
    await talking()
    microphone.say()
    connection.goOffline()
    connection.goOnline()
    expect(connection.messages.map((m) => m.type)).toEqual(['hello', 'audio_start', 'audio_end'])
    expect(connection.sent.length).toBeGreaterThan(20)
  })

  it('only remembers what was heard of an interrupted reply', async () => {
    const assistant = await speaking()
    assistant.interrupt()
    expect(connection.last('cancel')).toMatchObject({ heard: 1 })
    connection.goOffline()
    connection.goOnline()
    expect(connection.last('hello').history.at(-1).content).toBe('One thing.')
  })

  it('gives up on an answer that never comes, but not on a long one', async () => {
    const assistant = await talking()
    microphone.say()
    connection.receive('transcript', { turn: 1, text: 'Hello?' })
    vi.advanceTimersByTime(31000)
    expect(assistant.getState()).toMatchObject({ phase: 'listening' })
    expect(texts(assistant).at(-1)[0]).toBe('notice')

    microphone.say()
    connection.receive('transcript', { turn: 2, text: 'Hello again?' })
    reply(2)
    vi.advanceTimersByTime(120000)
    expect(assistant.getState().phase).toBe('speaking')
  })

  it('explains a blocked microphone', async () => {
    const assistant = setup()
    microphone.error = Object.assign(new Error(), { name: 'NotAllowedError' })
    vi.spyOn(console, 'warn').mockImplementation(() => {})
    await assistant.startVoice()
    expect(assistant.getState().voice).toBe('off')
    expect(texts(assistant)[0][1]).toMatch(/Microphone access is blocked/)
  })

  it('shows errors and is ready for the next question', async () => {
    const assistant = await talking()
    microphone.say()
    connection.receive('transcript', { turn: 1, text: 'Hello' })
    connection.receive('error', { turn: 1, message: 'Too many questions.' })
    expect(texts(assistant).at(-1)).toEqual(['notice', 'Too many questions.'])
    expect(assistant.getState().phase).toBe('listening')
  })

  it('hands audio to the player and ignores audio for an old turn', async () => {
    await speaking()
    const packet = (turn) => {
      const buffer = new ArrayBuffer(12)
      new DataView(buffer).setUint32(0, turn, true)
      return buffer
    }
    connection.on.audio(packet(0))
    expect(player.lastAudio).toBeUndefined()
    connection.on.audio(packet(1))
    expect(player.lastAudio).toEqual([0, 2])
  })

  it('treats muting as the end of a question', async () => {
    const assistant = await talking()
    microphone.hear(20, 0.95)
    assistant.toggleMute()
    expect(connection.last('audio_end')).toMatchObject({ turn: 1 })
    expect(assistant.getState().muted).toBe(true)
  })

  it('starts over on request', async () => {
    const assistant = await speaking()
    assistant.newChat()
    expect(connection.last('reset')).toBeTruthy()
    expect(assistant.getState()).toMatchObject({ messages: [], phase: 'listening' })
  })
})
