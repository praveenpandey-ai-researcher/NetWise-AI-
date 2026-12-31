/** Browser storage that shrugs when it is blocked or full, as in private windows. */
export function readStored(storage, key) {
  try {
    return JSON.parse(window[storage].getItem(key))
  } catch {
    return null
  }
}

export function store(storage, key, value) {
  try {
    window[storage].setItem(key, JSON.stringify(value))
  } catch {
    // Not being remembered is fine.
  }
}
