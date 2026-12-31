const isLocal = ['localhost', '127.0.0.1'].includes(window.location.hostname)

// Set VITE_WS_URL in .env, or in the host's build settings, to use another backend.
export const WS_URL =
  import.meta.env.VITE_WS_URL ||
  (isLocal ? 'ws://localhost:8000/ws/chat' : 'wss://netwise-ai.onrender.com/ws/chat')

/**
 * The free server sleeps when nobody uses it and needs up to a minute to wake.
 * Nudging it while the visitor is still reading the landing page hides most of that.
 */
export function wakeServer() {
  const { protocol, host } = new URL(WS_URL)
  fetch(`${protocol === 'wss:' ? 'https:' : 'http:'}//${host}/health`, { mode: 'no-cors' }).catch(() => {})
}
