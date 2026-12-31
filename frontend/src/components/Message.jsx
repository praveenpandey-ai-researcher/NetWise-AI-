import { memo } from 'react'
import { BookIcon } from './icons.jsx'

function Sources({ sources }) {
  return (
    <ul className="msg-sources" aria-label="Related manual pages">
      {sources.map(({ manual, pages }) => (
        <li key={manual}>
          <BookIcon size={13} />
          {manual}
          {pages.length > 0 && `, p. ${pages.join(', ')}`}
        </li>
      ))}
    </ul>
  )
}

function Message({ message }) {
  const { role, text, sources, isStreaming, isInterrupted } = message
  if (role === 'notice') return <p className="msg-notice" role="alert">{text}</p>
  if (role === 'user') return <div className="msg msg-user">{text}</div>
  return (
    <div className="msg msg-assistant">
      <p className={isStreaming ? 'is-streaming' : undefined}>{text}</p>
      {isInterrupted && <span className="msg-tag">Interrupted</span>}
      {sources?.length > 0 && <Sources sources={sources} />}
    </div>
  )
}

export default memo(Message)
