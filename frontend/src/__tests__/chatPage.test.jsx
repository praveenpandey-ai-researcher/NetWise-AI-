import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import ChatPage from '../pages/ChatPage.jsx'

let socket

class FakeWebSocket {
  constructor() { this.readyState = 0; this.sent = []; socket = this }
  send(data) { this.sent.push(JSON.parse(data)) }
  close() { this.readyState = 3 }
  receive(message) { act(() => this.onmessage({ data: JSON.stringify(message) })) }
  accept() { this.readyState = 1; this.receive({ type: 'ready' }) }
}

beforeEach(() => {
  vi.stubGlobal('WebSocket', FakeWebSocket)
  vi.stubGlobal('fetch', vi.fn(() => Promise.reject(new Error('offline'))))
  vi.spyOn(console, 'warn').mockImplementation(() => {})
  sessionStorage.clear()
  localStorage.setItem('netwise-speak-replies', 'false')
  render(<MemoryRouter initialEntries={['/chat?mode=text']}><ChatPage /></MemoryRouter>)
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

const ask = (text) => {
  fireEvent.change(screen.getByLabelText('Your question'), { target: { value: text } })
  fireEvent.click(screen.getByLabelText('Send'))
}

describe('ChatPage', () => {
  it('shows a typed question and the reply as it arrives', () => {
    socket.accept()
    ask('What is NAT?')
    expect(socket.sent.at(-1)).toMatchObject({ type: 'query', query: 'What is NAT?', tts: false })
    expect(screen.getByText('What is NAT?')).toBeTruthy()
    socket.receive({ type: 'response_delta', turn: 1, text: 'It rewrites' })
    socket.receive({ type: 'response_delta', turn: 1, text: ' addresses.' })
    expect(screen.getByText('It rewrites addresses.')).toBeTruthy()
    socket.receive({
      type: 'response_generated', turn: 1, response: 'It rewrites addresses.',
      sources: [{ manual: 'NETGEAR RAX10 manual', pages: [7, 9] }],
    })
    expect(screen.getByText(/NETGEAR RAX10 manual/).textContent).toContain('p. 7, 9')
  })

  it('says so when a page cannot use the microphone', async () => {
    socket.accept()
    vi.stubGlobal('AudioContext', class {
      createGain() { return { connect: (n) => n } }
      createAnalyser() { return { connect: (n) => n, fftSize: 0 } }
      resume() { return Promise.resolve() }
      close() { return Promise.resolve() }
    })
    await act(async () => fireEvent.click(screen.getByLabelText('Start voice chat')))
    expect(screen.getByRole('alert').textContent).toMatch(/can't share the microphone/)
    expect(screen.getByLabelText('Your question')).toBeTruthy()
  })
})
