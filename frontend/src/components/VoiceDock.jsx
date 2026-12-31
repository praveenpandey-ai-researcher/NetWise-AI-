import { useEffect, useRef } from 'react'
import { CloseIcon, MicIcon, MicOffIcon } from './icons.jsx'

const CAPTIONS = {
  hearing: 'Listening…',
  thinking: 'Thinking…',
  speaking: 'Talk or tap to interrupt',
  listening: "I'm listening",
}

function caption({ connection, voice, muted, phase, loadingManuals }) {
  if (voice === 'starting') return 'Allow the microphone to start talking'
  if (connection === 'waking') return 'Waking up the server. This can take a minute.'
  if (connection !== 'online') return 'Connecting…'
  if (loadingManuals) return 'Loading the manuals…'
  if (muted && phase === 'idle') return "You're muted"
  return CAPTIONS[phase] ?? CAPTIONS.listening
}

/** The controls shown during a voice conversation. The orb moves with whoever is talking. */
export default function VoiceDock({ assistant, state }) {
  const orb = useRef(null)

  useEffect(() => {
    let request
    let shown = 0
    const draw = () => {
      // Voices are rarely louder than 0.25. The square root makes quiet ones visible.
      const target = Math.min(1, Math.sqrt(assistant.level * 4))
      shown += (target - shown) * (target > shown ? 0.5 : 0.12)
      orb.current?.style.setProperty('--level', shown.toFixed(3))
      request = requestAnimationFrame(draw)
    }
    draw()
    return () => cancelAnimationFrame(request)
  }, [assistant])

  const canInterrupt = state.phase === 'speaking' || state.phase === 'thinking'
  return (
    <section className="voice-dock" aria-label="Voice conversation">
      <button
        type="button"
        className={`dock-btn ${state.muted ? 'is-on' : ''}`}
        onClick={() => assistant.toggleMute()}
        disabled={state.voice !== 'on'}
        aria-pressed={state.muted}
        aria-label={state.muted ? 'Unmute microphone' : 'Mute microphone'}
        title={state.muted ? 'Unmute' : 'Mute'}
      >
        {state.muted ? <MicOffIcon /> : <MicIcon />}
      </button>

      <div className="dock-center">
        <button
          ref={orb}
          type="button"
          className="orb"
          data-phase={state.connection === 'online' ? state.phase : 'thinking'}
          onClick={() => assistant.interrupt()}
          disabled={!canInterrupt}
          aria-label="Interrupt"
        />
        <p className="dock-caption" role="status">{caption(state)}</p>
      </div>

      <button
        type="button"
        className="dock-btn dock-end"
        onClick={() => assistant.stopVoice()}
        aria-label="End voice chat"
        title="End voice chat"
      >
        <CloseIcon />
      </button>
    </section>
  )
}
