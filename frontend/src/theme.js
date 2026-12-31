import { useState } from 'react'

const KEY = 'netwise-theme'

function preferredTheme() {
  try {
    const saved = localStorage.getItem(KEY)
    if (saved === 'dark' || saved === 'light') return saved
  } catch {
    // Storage is blocked. Go by the system setting.
  }
  return window.matchMedia?.('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
}

function apply(theme) {
  document.documentElement.setAttribute('data-theme', theme)
}

/** Run before the first render, so the page never flashes the wrong colours. */
export function initTheme() {
  apply(preferredTheme())
}

export function useTheme() {
  const [theme, setTheme] = useState(preferredTheme)
  const toggle = () => {
    const next = theme === 'dark' ? 'light' : 'dark'
    apply(next)
    setTheme(next)
    try {
      localStorage.setItem(KEY, next)
    } catch {
      // Applies to this visit only.
    }
  }
  return [theme, toggle]
}
