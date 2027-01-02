import { useEffect, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { api } from '../api'
import { due, markAsked, nextDueIn, noteAnswered, noteDismissed, type Opened } from '../applyWatch'
import { toast, type ToastAction } from '../toast'

const NOT_FIT_REASONS: [string, string][] = [
  ['not_a_fit', 'Not a fit for me'],
  ['location', 'Wrong location'],
  ['seniority', 'Wrong level'],
  ['not_interested', 'Not interested'],
]

/** Tracker status for one job: applied (or saved), unless it's already further along. */
async function trackAs(id: number, status: 'applied' | 'saved') {
  const job = await api.job(id)
  if (!job.application) return api.track({ job_id: id, status })
  if (status === 'applied' && job.application.status === 'saved') return api.updateApplication(job.application.id, { status })
}

/** "Did you apply?" when someone comes back to FreshJobs after opening a job's Apply page (applyWatch.ts). Asks
 * about the newest job opened, offers the others opened since as a tick list, and asks about each job once. */
export function ApplyPrompt({ readOnly }: { readOnly: boolean }) {
  const queryClient = useQueryClient()
  const [items, setItems] = useState<Opened[]>([])
  const [also, setAlso] = useState<number[]>([])
  const [reasons, setReasons] = useState(false)
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    if (readOnly) return
    let checking = false
    let later: number | undefined
    const check = async () => {
      if (document.visibilityState !== 'visible' || checking) return
      checking = true
      try {
        let list = due()
        // A job already marked applied (the extension saw the employer's confirmation, or the tracker): skip it.
        while (list.length) {
          const job = await api.job(list[0].id).catch(() => null)
          if (job && (!job.application || job.application.status === 'saved')) break
          markAsked([list[0].id])
          list = due()
        }
        setItems((shown) => (shown.length ? shown : list))
        // Back before the job was due (seconds after clicking): ask once it is, if they're still here.
        const wait = list.length ? null : nextDueIn()
        window.clearTimeout(later)
        if (wait !== null) later = window.setTimeout(() => void check(), wait)
      } finally {
        checking = false
      }
    }
    const onVisible = () => void check()
    document.addEventListener('visibilitychange', onVisible)
    window.addEventListener('focus', onVisible)
    const first = window.setTimeout(onVisible, 1500) // a visit after hours away: jobs opened earlier
    return () => {
      document.removeEventListener('visibilitychange', onVisible)
      window.removeEventListener('focus', onVisible)
      window.clearTimeout(first)
      window.clearTimeout(later)
    }
  }, [readOnly])

  if (readOnly || !items.length) return null
  const [job, ...others] = items
  const refresh = () => {
    for (const key of ['jobs', 'applications', 'status', 'apply-today', 'hidden']) void queryClient.invalidateQueries({ queryKey: [key] })
    for (const o of items) void queryClient.invalidateQueries({ queryKey: ['job', o.id] })
  }
  const finish = () => {
    markAsked(items.map((o) => o.id))
    setItems([])
    setAlso([])
    setReasons(false)
    refresh()
  }
  const act = async (event: 'applied' | 'not_yet' | 'not_fit' | 'dismissed', run: () => Promise<unknown>, done: string,
    offer?: () => ToastAction | undefined) => {
    setBusy(true)
    try {
      await run()
      void api.applyEvent(job.id, event).catch(() => {})
      if (event === 'dismissed') noteDismissed()
      else noteAnswered()
      if (done) toast(done, undefined, offer?.())
      finish()
    } catch (e) {
      toast(`Couldn't save that: ${(e as Error).message}`)
    } finally {
      setBusy(false)
    }
  }
  let followOffer: ToastAction | undefined
  const applied = () =>
    act('applied', async () => {
      for (const id of [job.id, ...also]) {
        await trackAs(id, 'applied')
        if (id !== job.id) void api.applyEvent(id, 'applied').catch(() => {})
      }
      // A second application at this employer: offer to follow it (its next IT jobs, any title).
      const f = await api.jobFollow(job.id).catch(() => null)
      if (f && !f.watch_id && (f.applied_here ?? 0) >= 2) {
        followOffer = { label: `☆ Follow ${f.name.length > 20 ? 'employer' : f.name}`, run: () => {
          void api.followEmployer(job.id).then((w) => {
            void queryClient.invalidateQueries({ queryKey: ['watches'] })
            void queryClient.invalidateQueries({ queryKey: ['follow'] })
            toast(`Following ${w.name}: you'll hear about its new IT jobs by email and phone.`)
          })
        } }
      }
    }, also.length ? `Added ${also.length + 1} jobs to your tracker as applied, with follow-up reminders.` : 'Added to your tracker as applied. We\u2019ll remind you to follow up in a week.', () => followOffer)
  const btn = 'rounded-full px-3.5 py-1.5 text-xs font-bold transition disabled:opacity-50'

  return (
    <div className="fixed inset-x-0 bottom-20 z-50 flex justify-center px-3 sm:inset-x-auto sm:bottom-6 sm:left-6 sm:justify-start" role="dialog" aria-label="Did you apply?">
      <div className="w-full max-w-sm animate-rise rounded-2xl bg-white p-4 shadow-2xl ring-1 ring-slate-200">
        <div className="flex items-start gap-2">
          <p className="flex-1 text-sm text-slate-700">
            <span className="font-display font-bold text-slate-900">Did you apply?</span>
            <br />
            <span className="font-semibold">{job.title}</span> at {job.company}
          </p>
          <button
            onClick={() => act('dismissed', async () => {}, '')}
            disabled={busy}
            aria-label="Don't ask about this job"
            title="Don't ask about this job"
            className="rounded-full px-2 py-0.5 text-slate-400 hover:bg-slate-100 hover:text-slate-600"
          >
            ✕
          </button>
        </div>
        {!reasons ? (
          <>
            {others.length > 0 && (
              <div className="mt-2 rounded-xl bg-slate-50 p-2 text-xs text-slate-600">
                <p className="mb-1 font-semibold">You also opened. Tick any you applied to:</p>
                {others.map((o) => (
                  <label key={o.id} className="flex items-center gap-2 py-0.5">
                    <input
                      type="checkbox"
                      checked={also.includes(o.id)}
                      onChange={(e) => setAlso(e.target.checked ? [...also, o.id] : also.filter((i) => i !== o.id))}
                    />
                    <span className="truncate">{o.title} at {o.company}</span>
                  </label>
                ))}
              </div>
            )}
            <div className="mt-3 flex flex-wrap gap-2">
              <button onClick={applied} disabled={busy} className={`${btn} bg-gradient-to-r from-brand-600 to-violet-600 text-white shadow-md`}>
                ✓ Yes, I applied
              </button>
              <button
                onClick={() => act('not_yet', () => trackAs(job.id, 'saved'), 'Saved in your tracker for later.')}
                disabled={busy}
                className={`${btn} text-slate-700 ring-1 ring-slate-200 hover:bg-slate-50`}
              >
                Not yet
              </button>
              <button onClick={() => setReasons(true)} disabled={busy} className={`${btn} text-slate-700 ring-1 ring-slate-200 hover:bg-rose-50 hover:text-rose-700`}>
                Not a fit
              </button>
            </div>
          </>
        ) : (
          <div className="mt-2">
            <p className="text-xs font-semibold text-slate-500">Remove it from your feed because…</p>
            <div className="mt-1.5 flex flex-wrap gap-1.5">
              {NOT_FIT_REASONS.map(([k, label]) => (
                <button
                  key={k}
                  disabled={busy}
                  onClick={() => act('not_fit', () => api.hideJob(job.id, k), 'Removed from your feed. Undo it in My profile \u2192 Removed jobs.')}
                  className={`${btn} text-slate-700 ring-1 ring-slate-200 hover:bg-slate-100`}
                >
                  {label}
                </button>
              ))}
              <button onClick={() => setReasons(false)} disabled={busy} className={`${btn} text-slate-500 hover:underline`}>
                Back
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  )
}
