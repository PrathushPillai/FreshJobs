// "Did you apply?" (2026-12-18): clicking Apply notes the job here; when the person comes back to FreshJobs, the
// ApplyPrompt asks whether they applied. Kept in localStorage per browser: the job, when it was opened, and which
// jobs were already asked about (each job is asked about once).
import { api } from './api'

export interface Opened {
  id: number
  title: string
  company: string
  at: number // ms since epoch
}

const OPENED = 'freshjobs.applyOpened'
const ASKED = 'freshjobs.applyAsked'
const PAUSE = 'freshjobs.applyPromptPause'
const DISMISSALS = 'freshjobs.applyPromptDismissals'
export const OPENED_EVENT = 'freshjobs:apply-opened'
/** A job opened less than this long ago isn't asked about yet (a misclick). It was 20 s, but people come back
 * within seconds and then stay, so the prompt never showed (2026-12-18); ApplyPrompt rechecks when it's up. */
export const AWAY_MS = 3_000
/** Older than this, an opened job isn't worth asking about any more. */
export const ASK_WITHIN_MS = 3 * 24 * 3600_000
/** Dismissed (✕) this many times in a row: no prompt for a day. */
export const DISMISSALS_TO_PAUSE = 3
const PAUSE_MS = 24 * 3600_000

function read<T>(key: string, fallback: T): T {
  try {
    const v = localStorage.getItem(key)
    return v ? (JSON.parse(v) as T) : fallback
  } catch {
    return fallback
  }
}
function write(key: string, value: unknown) {
  try {
    localStorage.setItem(key, JSON.stringify(value))
  } catch {
    /* storage full or blocked: the prompt just won't show */
  }
}

/** Called by every Apply link: remember the job (once) and log the click. */
export function noteApplyClick(job: { id: number; title: string; company: string }) {
  void api.applyEvent(job.id, 'clicked').catch(() => {})
  if (asked().includes(job.id)) return
  const list = opened().filter((o) => o.id !== job.id)
  list.unshift({ id: job.id, title: job.title, company: job.company, at: Date.now() })
  write(OPENED, list.slice(0, 10))
  window.dispatchEvent(new Event(OPENED_EVENT))
}

export function opened(): Opened[] {
  const now = Date.now()
  return read<Opened[]>(OPENED, []).filter((o) => now - o.at < ASK_WITHIN_MS)
}

export function asked(): number[] {
  return read<number[]>(ASKED, [])
}

/** These jobs were answered (or dismissed): never ask about them again. */
export function markAsked(ids: number[]) {
  write(ASKED, [...ids, ...asked().filter((i) => !ids.includes(i))].slice(0, 500))
  write(OPENED, opened().filter((o) => !ids.includes(o.id)))
}

/** When the next opened job becomes due (ms from now), or null when none is waiting. */
export function nextDueIn(now = Date.now()): number | null {
  const done = asked()
  const waiting = opened().filter((o) => !done.includes(o.id) && now - o.at < AWAY_MS)
  return waiting.length ? Math.max(0, Math.min(...waiting.map((o) => o.at + AWAY_MS - now))) + 50 : null
}

/** Jobs opened at least AWAY_MS ago and not asked about yet, newest first. */
export function due(now = Date.now()): Opened[] {
  if (now < read<number>(PAUSE, 0)) return []
  const done = asked()
  return opened().filter((o) => now - o.at >= AWAY_MS && !done.includes(o.id))
}

/** A ✕ counts toward the pause; any real answer resets the count. */
export function noteDismissed() {
  const n = read<number>(DISMISSALS, 0) + 1
  if (n >= DISMISSALS_TO_PAUSE) {
    write(PAUSE, Date.now() + PAUSE_MS)
    write(DISMISSALS, 0)
  } else write(DISMISSALS, n)
}

export function noteAnswered() {
  write(DISMISSALS, 0)
}
