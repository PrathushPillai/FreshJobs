/** A short message at the bottom of the screen, optionally with Undo (shown by <Toaster /> in components/ui). */
export function toast(text: string, undo?: () => void) {
  window.dispatchEvent(new CustomEvent('freshjobs:toast', { detail: { text, undo } }))
}
