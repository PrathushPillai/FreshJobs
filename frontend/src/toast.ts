export interface ToastAction {
  label: string
  run: () => void
}

/** A short message at the bottom of the screen, optionally with Undo and one more action, such as a rule learned
 * from what the user just did (shown by <Toaster /> in components/ui). */
export function toast(text: string, undo?: () => void, action?: ToastAction) {
  window.dispatchEvent(new CustomEvent('freshjobs:toast', { detail: { text, undo, action } }))
}
