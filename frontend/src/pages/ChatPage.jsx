import { useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import Logo from '../components/Logo.jsx'
import Message from '../components/Message.jsx'
import ThemeToggle from '../components/ThemeToggle.jsx'
import VoiceDock from '../components/VoiceDock.jsx'
import { MicIcon, NewChatIcon, SendIcon, SpeakerIcon, SpeakerOffIcon, StopIcon } from '../components/icons.jsx'
import { WS_URL } from '../config.js'
import { readStored, store } from '../storage.js'
import { Assistant } from '../voice/assistant.js'
import { preloadVoiceModel } from '../voice/microphone.js'
import './chat.css'

const MESSAGES_KEY = 'netwise-messages'
const SPEAK_KEY = 'netwise-speak-replies'
const MESSAGES_KEPT = 40

const SUGGESTIONS = [
  'How do I factory reset my NETGEAR R7000?',
  'What is a VLAN, in simple terms?',
  'How do I set up a guest network on an Archer C1200?',
]

const CONNECTION_LABELS = { online: 'Connected', connecting: 'Connecting', waking: 'Waking up' }

function createAssistant() {
  const saved = readStored('sessionStorage', MESSAGES_KEY)
  return new Assistant(WS_URL, {
    messages: Array.isArray(saved) ? saved : [],
    speakReplies: readStored('localStorage', SPEAK_KEY) !== false,
  })
}

/** Phones dim and lock after half a minute without touches, which ends the conversation. */
function useWakeLock(isNeeded) {
  useEffect(() => {
    if (!isNeeded || !navigator.wakeLock) return
    let lock = null
    let isOver = false
    const request = async () => {
      try {
        const acquired = await navigator.wakeLock.request('screen')
        if (isOver) acquired.release()
        else lock = acquired
      } catch {
        // Low battery, or the page is hidden. Nothing depends on it.
      }
    }
    const onVisible = () => document.visibilityState === 'visible' && request()
    request()
    document.addEventListener('visibilitychange', onVisible)
    return () => {
      isOver = true
      document.removeEventListener('visibilitychange', onVisible)
      lock?.release()
    }
  }, [isNeeded])
}

/** Follow the conversation, unless the reader has scrolled up to look at something. */
function useStickToBottom(content) {
  const list = useRef(null)
  const isPinned = useRef(true)
  const onScroll = () => {
    const { scrollHeight, scrollTop, clientHeight } = list.current
    isPinned.current = scrollHeight - scrollTop - clientHeight < 80
  }
  useEffect(() => {
    if (isPinned.current) list.current.scrollTop = list.current.scrollHeight
  }, [content])
  return { ref: list, onScroll }
}

export default function ChatPage() {
  const [searchParams] = useSearchParams()
  const wantsVoice = searchParams.get('mode') !== 'text'

  const [assistant] = useState(createAssistant)
  const state = useSyncExternalStore(assistant.subscribe, assistant.getState)
  const { messages, phase, voice, connection, speakReplies } = state
  const [draft, setDraft] = useState('')
  const scroll = useStickToBottom(messages)
  const isVoiceOn = voice !== 'off'
  useWakeLock(voice === 'on')

  useEffect(() => {
    assistant.open()
    preloadVoiceModel()
    // Browsers only allow sound after a click or key press. Coming from the landing
    // page there was one; after a refresh there was not, and the user has to tap.
    if (wantsVoice && navigator.userActivation?.hasBeenActive) assistant.startVoice()

    const onVisible = () => document.visibilityState === 'visible' && assistant.wake()
    document.addEventListener('visibilitychange', onVisible)
    return () => {
      document.removeEventListener('visibilitychange', onVisible)
      assistant.close()
    }
  }, [assistant, wantsVoice])

  useEffect(() => {
    if (messages.some((m) => m.isStreaming)) return
    store('sessionStorage', MESSAGES_KEY, messages.filter((m) => m.role !== 'notice').slice(-MESSAGES_KEPT))
  }, [messages])

  useEffect(() => store('localStorage', SPEAK_KEY, speakReplies), [speakReplies])

  const submit = (event) => {
    event.preventDefault()
    assistant.sendText(draft)
    setDraft('')
  }

  const isWaiting = phase === 'thinking' && !messages.at(-1)?.isStreaming
  const canStop = !isVoiceOn && (phase === 'speaking' || phase === 'thinking')

  return (
    <div className="chat">
      <header className="topbar">
        <Link to="/" aria-label="NetWise AI home"><Logo /></Link>
        <div className="topbar-actions">
          <span className="connection" data-status={connection}>{CONNECTION_LABELS[connection]}</span>
          <button
            type="button" className="icon-btn" onClick={() => assistant.newChat()}
            disabled={!messages.length} title="New chat" aria-label="New chat"
          >
            <NewChatIcon size={18} />
          </button>
          <ThemeToggle />
        </div>
      </header>

      <main className="messages" {...scroll}>
        <div className="messages-inner">
          {messages.length === 0 && (
            <div className="welcome">
              <h1>What can I help you with?</h1>
              <p>Ask about routers, Wi-Fi, VLANs, DNS or Cisco IOS. Talk, or type if you prefer.</p>
              {!isVoiceOn && (
                <button type="button" className="btn-primary" onClick={() => assistant.startVoice()}>
                  <MicIcon /> Start talking
                </button>
              )}
              <ul className="suggestions">
                {SUGGESTIONS.map((text) => (
                  <li key={text}>
                    <button type="button" onClick={() => assistant.sendText(text)}>{text}</button>
                  </li>
                ))}
              </ul>
            </div>
          )}
          {messages.map((message) => <Message key={message.id} message={message} />)}
          {isWaiting && (
            <div className="msg msg-assistant thinking" role="status">
              <span className="dots" aria-hidden="true"><i /><i /><i /></span>
              {connection === 'waking' && 'Waking up the server. This can take a minute.'}
              {connection !== 'waking' && state.loadingManuals && 'Loading the manuals…'}
              <span className="visually-hidden">Thinking</span>
            </div>
          )}
        </div>
      </main>

      <footer className="controls">
        {isVoiceOn && <VoiceDock assistant={assistant} state={state} />}
        <form className="composer" onSubmit={submit}>
          {!isVoiceOn && (
            <button
              type="button" className="icon-btn is-plain" aria-pressed={speakReplies}
              onClick={() => assistant.setSpeakReplies(!speakReplies)}
              title={speakReplies ? 'Replies are read aloud' : 'Replies are silent'}
              aria-label="Read replies aloud"
            >
              {speakReplies ? <SpeakerIcon /> : <SpeakerOffIcon />}
            </button>
          )}
          <input
            type="text" value={draft} onChange={(e) => setDraft(e.target.value)} maxLength={2000}
            placeholder={isVoiceOn ? 'Or type here' : 'Ask a networking question'}
            aria-label="Your question" autoComplete="off" enterKeyHint="send"
          />
          {canStop && (
            <button
              type="button" className="round-btn is-quiet" onClick={() => assistant.interrupt()}
              title="Stop" aria-label="Stop"
            >
              <StopIcon size={18} />
            </button>
          )}
          {draft.trim() || isVoiceOn ? (
            <button type="submit" className="round-btn" disabled={!draft.trim()} title="Send" aria-label="Send">
              <SendIcon size={18} />
            </button>
          ) : (
            <button
              type="button" className="round-btn" onClick={() => assistant.startVoice()}
              title="Start voice chat" aria-label="Start voice chat"
            >
              <MicIcon size={18} />
            </button>
          )}
        </form>
      </footer>
    </div>
  )
}
