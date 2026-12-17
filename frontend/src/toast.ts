export interface ToastAction {
  label: string
  run: () => void
}

/** A short message at the bottom of the screen, optionally with Undo and one more action, such as a rule learned
 * from what the user just did (shown by <Toaster /> in components/ui). */
export function toast(text: string, undo?: () => unknown, action?: ToastAction) {
  // An Undo or action that fails says so, instead of an unhandled rejection.
  const safe = (f: () => unknown) => () => {
    Promise.resolve()
      .then(f)
      .catch((e: unknown) => toast(`That didn't work: ${e instanceof Error ? e.message : String(e)}`))
  }
  const detail = { text, undo: undo && safe(undo), action: action && { ...action, run: safe(action.run) } }
  window.dispatchEvent(new CustomEvent('freshjobs:toast', { detail }))
}
