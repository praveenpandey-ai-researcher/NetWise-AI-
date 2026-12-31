const RETRY_MS = [500, 1000, 2000, 4000, 8000]
// A sleeping server takes up to a minute to answer. Say so, rather than look broken.
const WAKING_AFTER_MS = 4000
const PING_EVERY_MS = 25000
const PONG_WITHIN_MS = 12000

/** A WebSocket to the assistant that keeps itself open. */
export class Connection {
  /**
   * @param {string} url
   * @param {object} on
   * @param {(status: 'connecting' | 'waking' | 'online') => void} on.status
   * @param {(message: object) => void} on.message
   * @param {(buffer: ArrayBuffer) => void} on.audio
   */
  constructor(url, on) {
    this.url = url
    this.on = on
    this.socket = null
    this.status = 'connecting'
    this.failures = 0
  }

  get isOnline() {
    return this.status === 'online'
  }

  open() {
    this.closed = false
    this.wakingTimer ??= setTimeout(() => this.#setStatus('waking'), WAKING_AFTER_MS)
    this.#connect()
    this.pingTimer = setInterval(() => this.ping(), PING_EVERY_MS)
  }

  close() {
    this.closed = true
    for (const timer of [this.wakingTimer, this.retryTimer, this.pongTimer]) clearTimeout(timer)
    clearInterval(this.pingTimer)
    this.wakingTimer = this.pongTimer = null
    this.#drop()
    this.status = 'connecting'
  }

  /** @param {object | ArrayBuffer} data */
  send(data) {
    if (!this.isOnline || this.socket?.readyState !== 1) return
    this.socket.send(data instanceof ArrayBuffer ? data : JSON.stringify(data))
  }

  /** Networks can drop a connection without telling anyone. Asking is the only way to know. */
  ping() {
    if (!this.isOnline || this.pongTimer || globalThis.document?.hidden) return
    this.send({ type: 'ping' })
    this.pongTimer = setTimeout(() => {
      this.pongTimer = null
      this.#lost()
    }, PONG_WITHIN_MS)
  }

  #setStatus(status) {
    if (this.closed || this.status === status) return
    this.status = status
    this.on.status(status)
  }

  #drop() {
    const socket = this.socket
    this.socket = null
    if (!socket) return
    socket.onopen = socket.onmessage = socket.onclose = null
    socket.close()
  }

  #connect() {
    const socket = new WebSocket(this.url)
    socket.binaryType = 'arraybuffer'
    this.socket = socket
    socket.onmessage = ({ data }) => {
      // Anything at all proves the line is alive.
      clearTimeout(this.pongTimer)
      this.pongTimer = null
      if (typeof data !== 'string') {
        this.on.audio(data)
        return
      }
      const message = JSON.parse(data)
      if (message.type === 'ready') {
        this.failures = 0
        clearTimeout(this.wakingTimer)
        this.wakingTimer = null
        this.#setStatus('online')
      }
      this.on.message(message)
    }
    socket.onclose = () => this.#lost()
  }

  #lost() {
    if (this.closed) return
    this.#drop()
    clearTimeout(this.pongTimer)
    this.pongTimer = null
    this.wakingTimer ??= setTimeout(() => this.#setStatus('waking'), WAKING_AFTER_MS)
    if (this.status === 'online') this.#setStatus('connecting')

    const delay = RETRY_MS[Math.min(this.failures++, RETRY_MS.length - 1)]
    clearTimeout(this.retryTimer)
    this.retryTimer = setTimeout(() => this.#connect(), delay * (0.8 + Math.random() * 0.4))
  }
}
