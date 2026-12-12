import { useQuery } from '@tanstack/react-query'
import { maintenanceNote } from '../api'

/** Shown instead of the login page while the backend can't be reached: planned maintenance (the server left a
 * /maintenance.json note) or a restart. The app keeps asking in the background and opens by itself when it's back. */
export default function DownScreen() {
  const note = useQuery({ queryKey: ['maintenance'], queryFn: maintenanceNote, refetchInterval: 30_000 })
  const m = note.data
  const until = m?.until ? new Date(m.until) : null
  const untilText = until && !Number.isNaN(until.getTime())
    ? until.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit', timeZoneName: 'short' })
    : null
  return (
    <div className="hero relative flex min-h-screen items-center justify-center overflow-hidden px-4">
      <div className="hero-grid pointer-events-none absolute inset-0" aria-hidden />
      <div className="relative w-full max-w-lg rounded-3xl bg-white/95 p-8 text-center shadow-2xl ring-1 ring-white/20">
        <span className="mx-auto flex h-14 w-14 items-center justify-center rounded-2xl bg-gradient-to-br from-brand-400 via-brand-600 to-fuchsia-600 text-2xl shadow-lg shadow-brand-600/40" aria-hidden>
          {m ? '🛠️' : '⚡'}
        </span>
        <h1 className="mt-5 font-display text-2xl font-extrabold text-slate-900">
          {m ? 'FreshJobs is down for maintenance' : 'FreshJobs is starting up'}
        </h1>
        <p className="mt-3 text-slate-600">
          {m ? m.message : 'This takes a few minutes after a restart.'}
        </p>
        {untilText && <p className="mt-2 font-semibold text-brand-700">Expected back by about {untilText}.</p>}
        <p className="mt-6 flex items-center justify-center gap-2 text-sm text-slate-500">
          <span className="h-4 w-4 animate-spin rounded-full border-2 border-brand-200 border-t-brand-600" aria-hidden />
          Nothing you saved is affected. This page opens FreshJobs by itself when it's back.
        </p>
      </div>
    </div>
  )
}
