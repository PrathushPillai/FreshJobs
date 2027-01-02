import { useMutation, useQueryClient } from '@tanstack/react-query'
import { type MouseEvent as ReactMouseEvent, type ReactNode, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { toast, type ToastAction } from '../toast'
import { APP_STATUSES, type AppStatus, type Job, LEVEL_NAMES, type MatchBrief, matchTone, REPEAT_LABELS, STATUS_STYLES, api } from '../api'

/** A checkbox row drawn as a small switch. */
export function Toggle({ label, checked, onChange }: { label: ReactNode; checked: boolean; onChange: (v: boolean) => void }) {
  return (
    <label className="flex cursor-pointer select-none items-center gap-2.5 rounded-lg px-1 py-1 text-sm text-slate-700 hover:bg-slate-50">
      <span className={`relative inline-flex h-5 w-9 shrink-0 items-center rounded-full transition ${checked ? 'bg-brand-600' : 'bg-slate-300'}`}>
        <span className={`inline-block h-4 w-4 rounded-full bg-white shadow transition ${checked ? 'translate-x-4' : 'translate-x-0.5'}`} />
      </span>
      <input type="checkbox" className="sr-only" checked={checked} onChange={(e) => onChange(e.target.checked)} />
      <span>{label}</span>
    </label>
  )
}

const TONES = {
  green: 'bg-emerald-50 text-emerald-700 ring-emerald-200/80',
  amber: 'bg-amber-50 text-amber-800 ring-amber-200/80',
  red: 'bg-rose-50 text-rose-700 ring-rose-200/80',
  slate: 'bg-slate-100 text-slate-600 ring-slate-200/80',
  blue: 'bg-sky-50 text-sky-700 ring-sky-200/80',
  violet: 'bg-brand-50 text-brand-700 ring-brand-200/80',
  teal: 'bg-teal-50 text-teal-700 ring-teal-200/80',
}
const DOTS = {
  green: 'bg-emerald-500',
  amber: 'bg-amber-500',
  red: 'bg-rose-500',
  slate: 'bg-slate-400',
  teal: 'bg-teal-500',
  blue: 'bg-sky-500',
  violet: 'bg-brand-500',
}

export function Badge({ children, tone, title, dot = false }: { children: ReactNode; tone: keyof typeof TONES; title?: string; dot?: boolean }) {
  return (
    <span title={title} className={`inline-flex items-center gap-1 whitespace-nowrap rounded-full px-2 py-0.5 text-[11px] font-semibold ring-1 ring-inset ${TONES[tone]}`}>
      {dot && <span className={`h-1.5 w-1.5 rounded-full ${DOTS[tone]}`} aria-hidden />}
      {children}
    </span>
  )
}

export function StatusPill({ status }: { status: AppStatus }) {
  return <span className={`rounded-full px-2 py-0.5 text-xs font-medium capitalize ${STATUS_STYLES[status]}`}>{status}</span>
}

export const EXP_LABELS = { entry: 'Entry (0–2 yrs)', mid: 'Mid (3–5 yrs)', senior: 'Senior (6+ yrs)', unknown: 'Not stated' } as const

export function ExperienceBadge({ job }: { job: Pick<Job, 'exp_level' | 'min_years'> }) {
  if (job.exp_level === 'unknown') return null
  const tone = job.exp_level === 'entry' ? 'blue' : job.exp_level === 'mid' ? 'violet' : 'slate'
  const label = { entry: 'Entry', mid: 'Mid', senior: 'Senior' }[job.exp_level]
  return <Badge tone={tone}>{job.min_years !== null ? `${label} · ${job.min_years}+ yrs` : label}</Badge>
}

export function RepeatBadge({ job }: { job: Pick<Job, 'repost_kind' | 'posted_at'> }) {
  if (!job.repost_kind) return null
  const { label, hint } = REPEAT_LABELS[job.repost_kind]
  const since = job.repost_kind === 'resurfaced' && job.posted_at
    ? ` · from ${new Date(job.posted_at).toLocaleDateString(undefined, {
        month: 'short', day: 'numeric',
        year: new Date(job.posted_at).getFullYear() === new Date().getFullYear() ? undefined : 'numeric',
      })}`
    : ''
  return <Badge tone="amber" title={hint}>{label}{since}</Badge>
}

/** What the posting itself says about F-1 students (OPT/CPT/STEM OPT) and E-Verify. */
export function VisaSignalBadges({ job }: { job: Pick<Job, 'student_visa' | 'everify_text' | 'everify' | 'sponsors_text'> }) {
  return (
    <>
      {job.sponsors_text && (
        <Badge tone="green" dot title='The posting says it sponsors visas (for example "We do sponsor visas!")'>Says it sponsors</Badge>
      )}
      {job.student_visa === 'welcome' && (
        <Badge tone="green" dot title="The posting says candidates on F-1 OPT, STEM OPT or CPT are welcome">OPT/CPT welcome</Badge>
      )}
      {job.student_visa === 'excluded' && (
        <Badge tone="red" dot title="The posting rules out candidates on F-1 OPT, STEM OPT or CPT">No OPT/CPT</Badge>
      )}
      {(job.everify === 'yes' || job.everify_text) ? (
        <Badge tone="blue" dot title="The employer uses E-Verify (USCIS's employer list, or the posting says so), which STEM OPT employers must">
          E-Verify
        </Badge>
      ) : job.everify === 'ended' ? (
        <Badge tone="amber" dot title="Every E-Verify account of this employer has ended (USCIS's employer list)">E-Verify ended</Badge>
      ) : null}
    </>
  )
}

/** The sponsorship verdict: "Likely sponsor" or "May sponsor" (nothing for unlikely; ruled out has its own badge). */
export function SponsorLikelyBadge({ job }: { job: Pick<Job, 'sponsor_likely' | 'sponsors_text' | 'h1b_filings' | 'everify'> }) {
  if (job.sponsor_likely === 'likely') {
    const why = job.sponsors_text ? 'the posting says it sponsors visas' : `the employer has ${(job.h1b_filings ?? 0).toLocaleString()} certified H-1B filings in the last two years`
    return <Badge tone="green" dot title={`Likely to sponsor: ${why}.`}>Likely sponsor</Badge>
  }
  if (job.sponsor_likely === 'possible') {
    const why = job.h1b_filings ? `the employer has filed ${job.h1b_filings} H-1B${job.h1b_filings === 1 ? '' : 's'} recently` : 'no H-1B filings found, but the employer uses E-Verify (STEM OPT is possible)'
    return <Badge tone="teal" dot title={`May sponsor: ${why}.`}>May sponsor</Badge>
  }
  return null
}

/** "Consultancy" or "Staffing firm": the employer mostly places people at client companies (from its own H-1B
 * filings, a staffing agency's job system, or its name). Shown, never hidden unasked; More can hide them. */
export function EmployerKindBadge({ kind }: { kind: Job['employer_kind'] }) {
  if (kind === 'consultancy') {
    return <Badge tone="amber" dot title="A consultancy: most of its H-1B workers are placed at client companies (US Department of Labor data), or its name says so. Hidden by default: More → Show consultancies & staffing firms too brings them back.">Consultancy</Badge>
  }
  if (kind === 'staffing') {
    return <Badge tone="amber" dot title="A staffing firm: it recruits for client companies, so the job is with one of its clients. Hidden by default: More → Show consultancies & staffing firms too brings them back.">Staffing firm</Badge>
  }
  return null
}

/** A listing big job sites would refuse: a possible scam (pay to start, deposit our check, interview on Telegram),
 * commission-only sales recruiting (MLM), or one of many word-for-word copies of a posting across cities (location
 * blasting, backend pipeline/blasting). Shown with a warning, never hidden unasked; More can hide them. */
export function ListingFlagBadge({ flag }: { flag?: 'scam' | 'mlm' | 'blast' | null }) {
  if (flag === 'scam') {
    return <Badge tone="red" dot title="This posting has a common scam sign: paying to start, depositing a check and sending money on, reshipping packages, or an interview over Telegram or WhatsApp. Honest employers never ask you for money. More → Hide possible scams leaves these out.">Possible scam</Badge>
  }
  if (flag === 'mlm') {
    return <Badge tone="red" dot title="This reads like commission-only sales recruiting (network marketing, 'be your own boss', unlimited income) rather than a salaried job. More → Hide possible scams leaves these out.">Sales recruiting (MLM)</Badge>
  }
  if (flag === 'blast') {
    return <Badge tone="amber" dot title="This employer lists this same posting, word for word, in 10 or more places (or a remote job under many towns). Usually that is one opening, or a pool of candidates, behind many listings; Indeed bans it as location blasting. More → Hide possible scams, MLM & mass-posted ads leaves these out.">Same ad in many cities</Badge>
  }
  return null
}

/** A university, college or nonprofit research institute: it can file an H-1B any time of year, with no
 * lottery. "Likely": the law looks at nonprofit status and university ties, which no public file records. */
export function CapExemptBadge({ on }: { on?: boolean }) {
  if (!on) return null
  return <Badge tone="green" dot title="Likely cap-exempt: universities, colleges and nonprofit research institutes can file H-1Bs all year, outside the lottery. Decided from the employer's name and its US Department of Labor industry code; confirm with the employer.">No lottery (likely)</Badge>
}

/** The employer found clearly more IT jobs this week than in its usual week: it's hiring now. */
export function MomentumBadge({ m }: { m?: Job['momentum'] }) {
  if (!m?.surge) return null
  return <Badge tone="blue" title={`${m.week} new IT jobs found at this employer in the last 7 days; usually about ${m.usual} a week.`}>↑ Hiring: {m.week} new IT jobs this week</Badge>
}

/** Our history says this job may no longer be filled: open far longer than the employer's jobs usually stay, or the
 * same title listed again and again. Shown, never hidden. */
export function StaleBadge({ on }: { on?: boolean }) {
  if (!on) return null
  return <Badge tone="amber" dot title="Possibly stale: this job has been open much longer than this employer's jobs usually stay open, or the same title keeps being re-listed. Open it to see why.">Possibly stale</Badge>
}

/** Posted 180+ days ago and still listed: often an evergreen ad that collects resumes, a role that is hard
 * to fill, or one that is effectively filled. Best match lists it after recent jobs; shown, never hidden. */
const OPEN_LONG_DAYS = 180
export function OpenLongBadge({ job, stale }: { job: Pick<Job, 'listed_at' | 'first_seen_at'>; stale?: boolean }) {
  const since = job.listed_at ?? job.first_seen_at
  if (stale || !since) return null
  const at = new Date(since)
  if ((Date.now() - at.getTime()) / 86_400_000 < OPEN_LONG_DAYS) return null
  const month = at.toLocaleDateString(undefined, { month: 'short', year: 'numeric' })
  return <Badge tone="amber" dot title="This posting has been up for months. Long-open postings are often evergreen ads that collect resumes, hard-to-fill roles, or jobs that are effectively filled: worth a quick check (or a message to the team) before spending time on it.">Open since {month}</Badge>
}

/** Its board hasn't listed this job for 14+ days: the board refuses our checks (Workday) or no longer lists it in the
 * scans we can do, so it may have closed. Shown, never hidden. */
export function UnseenBadge({ days }: { days?: number | null }) {
  if (!days) return null
  return <Badge tone="amber" dot title={`We haven't seen this job on the employer's own job board for ${days} days: the board isn't answering our checks, or doesn't list it any more. It may have closed; the Apply link will tell you.`}>May be closed · unseen {days} days</Badge>
}

/** This job's description isn't available, but most of the employer's postings we could read rule sponsorship out.
 * A hint from the employer's own wording, shown amber; never hides the job. */
export function EmployerNoSponsorBadge({ s, company }: { s?: { rules_out: number; described: number; share: number } | null; company?: string }) {
  if (!s) return null
  const pct = Math.round(s.share * 100)
  return <Badge tone="amber" dot title={`We can't read this posting's description, but ${s.rules_out} of ${s.described} postings from ${company || 'this employer'} that we could read in the last 6 months rule out visa sponsorship. Check the posting before applying.`}>Employer rules out sponsorship in {pct}% of postings</Badge>
}

/** The posting's own apply-by date. Within a week it's amber; once passed, the job is still listed by its board
 * (jobs whose date passed close unless a working board still lists them), so it says so instead of hiding it. */
export function ApplyByBadge({ date, closed = false }: { date?: string | null; closed?: boolean }) {
  if (!date) return null
  const at = new Date(date)
  const day = at.toLocaleDateString(undefined, { month: 'short', day: 'numeric', ...(at.getFullYear() !== new Date().getFullYear() ? { year: 'numeric' } : {}) })
  const left = (at.getTime() - Date.now()) / 86_400_000
  if (left < -1) {
    if (closed) return <Badge tone="slate" title="The posting's own apply-by date.">Apply by {day}</Badge>
    return <Badge tone="amber" dot title={`The posting says to apply by ${day}, but its board still lists it, so it may still take applications. It leaves the feed when the board takes it down.`}>Apply-by date passed ({day})</Badge>
  }
  return <Badge tone={left < 7 ? 'amber' : 'slate'} title="The posting's own apply-by date: it leaves the feed after that day.">Apply by {day}</Badge>
}

/** The usual H-1B wage level of the employer's filings for this kind of role. The FY2027 lottery gives a
 * registration 1 entry at level I up to 4 at level IV. */
export function WageLevelBadge({ level }: { level?: Job['wage_level'] }) {
  if (!level) return null
  const entries = { I: 1, II: 2, III: 3, IV: 4 }[level]
  return <Badge tone="violet" title={`This employer usually files this kind of role at wage level ${level}: ${entries} lottery ${entries === 1 ? 'entry' : 'entries'} (of 4) in the wage-weighted H-1B lottery. From its past filings (US Department of Labor); your own offer's level decides your entries.`}>Level {level} · {entries}× lottery</Badge>
}

/** The OFLC wage level the posting's own pay reaches in its county (backend app/oflc.py): what decides an H-1B
 * registration's lottery entries. Below Level I is amber: an H-1B can't be filed at that pay there. */
export function PayLevelBadge({ p }: { p?: Job['pay_level'] }) {
  if (!p) return null
  const how = p.soc_by === 'employer' ? "the occupation this employer files this kind of role under" : p.soc_by === 'filings' ? 'the occupation employers most often file this title under' : 'the usual occupation for this title'
  const where = p.place_by === 'employer' ? `at ${p.place}, where this employer files its H-1Bs for the role (the job is remote; ${p.year} wage tables, ${how})` : `in ${p.place} (${p.year} wage tables, ${how})`
  if (p.level === 0) {
    return <Badge tone="amber" dot title={`The low end of the stated pay is below the Level I prevailing wage ${where}. An H-1B needs at least Level I, so ask whether the offer can go higher. An estimate: the employer chooses the occupation and worksite it files.`}>Pay below H-1B Level I</Badge>
  }
  const top = p.level_top && p.level_top > p.level ? `–${['', 'I', 'II', 'III', 'IV'][p.level_top]}` : ''
  return <Badge tone="violet" title={`At the low end of the stated pay, this job reaches ${LEVEL_NAMES[p.level]}${top ? ` (the top of the range ${LEVEL_NAMES[p.level_top!]})` : ''} ${where}: ${p.entries} of 4 entries in the wage-weighted H-1B lottery. An estimate from the Department of Labor's OFLC tables.`}>Pay ≈ Level {['', 'I', 'II', 'III', 'IV'][p.level]}{top} · {p.entries}× lottery</Badge>
}

export function SponsorBadge({ filings }: { filings: number | null }) {
  if (!filings) return null
  const label = filings >= 1000 ? `${(filings / 1000).toFixed(filings >= 10_000 ? 0 : 1)}k` : String(filings)
  return (
    <Badge tone="violet" dot title={`${filings.toLocaleString()} certified H-1B filings (US Department of Labor data)`}>
      H-1B · {label}
    </Badge>
  )
}

/** Shows the latest toast for a few seconds. Mounted once, in App. */
export function Toaster() {
  const [msg, setMsg] = useState<{ text: string; undo?: () => void; action?: ToastAction; id: number } | null>(null)
  useEffect(() => {
    const on = (e: Event) => {
      const d = (e as CustomEvent).detail as { text: string; undo?: () => void; action?: ToastAction }
      setMsg({ ...d, id: Date.now() })
    }
    window.addEventListener('freshjobs:toast', on)
    return () => window.removeEventListener('freshjobs:toast', on)
  }, [])
  useEffect(() => {
    if (!msg) return
    // a learned rule to accept gets longer to read
    const t = window.setTimeout(() => setMsg(null), msg.action ? 14000 : 7000)
    return () => window.clearTimeout(t)
  }, [msg])
  if (!msg) return null
  return (
    <div className="fixed inset-x-0 bottom-20 z-50 flex justify-center px-4 sm:bottom-6" role="status">
      <div className="flex max-w-xl flex-wrap items-center gap-x-4 gap-y-2 rounded-2xl bg-slate-900 px-4 py-3 text-sm text-white shadow-2xl">
        <span>{msg.text}</span>
        {msg.action && (
          <button
            onClick={() => {
              msg.action?.run()
              setMsg(null)
            }}
            className="rounded-full bg-brand-500 px-3 py-1 text-xs font-semibold text-white hover:bg-brand-400"
          >
            {msg.action.label}
          </button>
        )}
        {msg.undo && (
          <button
            onClick={() => {
              msg.undo?.()
              setMsg(null)
            }}
            className="font-semibold text-brand-300 hover:text-white"
          >
            Undo
          </button>
        )}
        <button onClick={() => setMsg(null)} className="text-slate-400 hover:text-white" aria-label="Close">
          ✕
        </button>
      </div>
    </div>
  )
}

const REMOVE_REASONS: [string, string][] = [
  ['not_interested', 'Not interested'],
  ['not_a_fit', "Not a fit for me"],
  ['not_it', 'Not an IT job'],
  ['location', 'Wrong location'],
  ['seniority', 'Wrong level'],
  ['applied', 'Already applied elsewhere'],
  ['spam', 'Looks like spam or fake'],
]

/** "Remove from my feed", like LinkedIn's "Not interested": a reason, or every job of this employer. Undo in a toast. */
/** `siblings`: the same posting in other places on one card; removing it removes them too, only for not interested, not a fit, wrong level or spam
 *  (a card's Stubhub role stayed in the feed under its New York copy, 2026-12-20 checkup). */
export function RemoveJobButton({ job, compact = false, siblings = [] }: { job: Pick<Job, 'id' | 'company'>; compact?: boolean; siblings?: number[] }) {
  const queryClient = useQueryClient()
  const [open, setOpen] = useState(false)
  // Where the menu floats: fixed to the screen, so a card's rounded clipping can't cut it off.
  const [at, setAt] = useState<{ bottom?: number; top?: number; left: number } | null>(null)
  const ref = useRef<HTMLDivElement>(null)
  const menu = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (!open) return
    const close = (e: MouseEvent) => {
      const t = e.target as Node
      if (!ref.current?.contains(t) && !menu.current?.contains(t)) setOpen(false)
    }
    const away = () => setOpen(false)
    const esc = (e: KeyboardEvent) => e.key === 'Escape' && setOpen(false)
    document.addEventListener('keydown', esc)
    document.addEventListener('mousedown', close)
    window.addEventListener('scroll', away, true)
    return () => {
      document.removeEventListener('keydown', esc)
      document.removeEventListener('mousedown', close)
      window.removeEventListener('scroll', away, true)
    }
  }, [open])
  const toggle = (e: ReactMouseEvent<HTMLButtonElement>) => {
    const r = e.currentTarget.getBoundingClientRect()
    // right-aligned to the button, kept inside the screen (the menu is 256 px wide)
    const left = Math.min(Math.max(8, r.right - 256), window.innerWidth - 264)
    // above the button when there's room for the ~330 px menu, else below it (the job panel's header sits high)
    setAt(r.top > 340 ? { bottom: window.innerHeight - r.top + 8, left } : { top: r.bottom + 8, left })
    setOpen(!open)
  }
  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ['jobs'] })
    void queryClient.invalidateQueries({ queryKey: ['job', job.id] })
    void queryClient.invalidateQueries({ queryKey: ['hidden'] })
    void queryClient.invalidateQueries({ queryKey: ['apply-today'] })
    void queryClient.invalidateQueries({ queryKey: ['applications'] })
  }
  const hide = useMutation({
    mutationFn: async ({ reason, employer }: { reason: string; employer: boolean }) => {
      const r = await api.hideJob(job.id, reason, employer)
      if (!employer && ['not_interested', 'not_a_fit', 'seniority', 'spam'].includes(reason))
        await Promise.all(siblings.map((id) => api.hideJob(id, reason).catch(() => null)))
      return r
    },
    onSuccess: (r) => {
      setOpen(false)
      refresh()
      const s = r.suggest
      const text = r.employer
        ? `Removed every ${r.company} job from your feed.`
        : r.reason === 'not_it'
          ? r.hidden_same_title
            ? `Thanks. Hidden for everyone: ${r.hidden_same_title} open job${r.hidden_same_title === 1 ? '' : 's'} with this title, and later ones.`
            : "Thanks, reported. It's gone from your feed, and we'll fix jobs like it."
          : r.tracked
          ? 'Removed, and added to your tracker as applied.'
          : s
            ? `Removed. ${s.text}`
            : 'Removed from your feed.'
      toast(
        text,
        () => Promise.all([job.id, ...siblings].map((id) => api.unhideJob(id).catch(() => null))).then(refresh),
        s
          ? {
              label: s.label,
              run: () =>
                api.addFeedRule(s.kind, s.value).then(() => {
                  refresh()
                  void queryClient.invalidateQueries({ queryKey: ['prefs'] })
                  toast(s.kind === 'title' ? `Done. Change it any time in Settings (excluded words).` : 'Done. Undo it in My profile → Removed jobs.')
                }),
            }
          : undefined,
      )
      if (r.tracked) void queryClient.invalidateQueries({ queryKey: ['applications'] })
    },
  })
  return (
    <div ref={ref} className="relative" onClick={(e) => e.stopPropagation()}>
      <button
        onClick={toggle}
        aria-expanded={open}
        title="Remove from my feed"
        aria-label="Remove from my feed"
        className={
          compact
            ? 'rounded-full px-2 py-1.5 text-xs font-semibold text-slate-400 ring-1 ring-slate-200 transition hover:bg-rose-50 hover:text-rose-600 hover:ring-rose-200'
            : 'rounded-full px-3 py-1.5 text-xs font-semibold text-slate-600 ring-1 ring-slate-200 transition hover:bg-rose-50 hover:text-rose-600 hover:ring-rose-200'
        }
      >
        {compact ? '✕' : '✕ Remove from my feed'}
      </button>
      {open && at && createPortal(
        // On the page itself: a card's animation (a transform) would make "fixed" relative to the card.
        <div ref={menu} role="menu" aria-label="Remove from my feed" onClick={(e) => e.stopPropagation()} style={{ bottom: at.bottom, top: at.top, left: at.left }} className="fixed z-50 max-h-[80vh] w-64 overflow-y-auto rounded-2xl bg-white p-1.5 text-sm shadow-2xl ring-1 ring-slate-200">
          <p className="px-2.5 py-1.5 text-xs font-semibold text-slate-500">Remove from my feed because…</p>
          {REMOVE_REASONS.map(([k, label]) => (
            <button
              key={k}
              disabled={hide.isPending}
              onClick={() => hide.mutate({ reason: k, employer: false })}
              className="block w-full rounded-lg px-2.5 py-1.5 text-left text-slate-700 hover:bg-slate-100"
            >
              {label}
            </button>
          ))}
          <div className="my-1 border-t border-slate-100" />
          <button
            disabled={hide.isPending}
            onClick={() => hide.mutate({ reason: 'employer', employer: true })}
            className="block w-full rounded-lg px-2.5 py-1.5 text-left font-medium text-rose-700 hover:bg-rose-50"
          >
            🚫 Hide every job from {job.company || 'this employer'}
          </button>
          {hide.isError && <p className="px-2.5 py-1 text-xs text-rose-600">{(hide.error as Error).message}</p>}
        </div>,
        document.body,
      )}
    </div>
  )
}

/** Puts a job in today's "Apply today" queue, where it gets a tailored resume, cover letter and answers. */
function AddToApplyToday({ jobId, className }: { jobId: number; className: string }) {
  const queryClient = useQueryClient()
  const add = useMutation({
    mutationFn: () => api.applyAdd(jobId),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['apply-today'] }),
  })
  return (
    <button onClick={() => add.mutate()} disabled={add.isPending || add.isSuccess} className={className} title="Prepare a tailored application in the Apply today tab">
      {add.isSuccess ? '✓ In Apply today' : '🎯 Add to Apply today'}
    </button>
  )
}

/** "Track" button for a job; once tracked, a status dropdown. */
export function TrackControl({ job, compact = false }: { job: Pick<Job, 'id' | 'application'>; compact?: boolean }) {
  const queryClient = useQueryClient()
  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ['jobs'] })
    queryClient.invalidateQueries({ queryKey: ['job', job.id] })
    queryClient.invalidateQueries({ queryKey: ['applications'] })
    queryClient.invalidateQueries({ queryKey: ['status'] })
  }
  const track = useMutation({ mutationFn: (status: AppStatus) => api.track({ job_id: job.id, status }), onSuccess: refresh })
  const update = useMutation({
    mutationFn: (status: AppStatus) => api.updateApplication(job.application!.id, { status }),
    onSuccess: refresh,
  })

  if (job.application) {
    return (
      <select
        value={job.application.status}
        onChange={(e) => update.mutate(e.target.value as AppStatus)}
        onClick={(e) => e.stopPropagation()}
        className={`rounded-full border-0 py-1 pl-3 pr-7 text-xs font-semibold capitalize ${STATUS_STYLES[job.application.status]}`}
        title="Application status"
      >
        {APP_STATUSES.map((s) => (
          <option key={s} value={s}>
            {s}
          </option>
        ))}
      </select>
    )
  }
  const secondary = 'rounded-full px-3 py-1.5 text-xs font-semibold text-slate-700 ring-1 ring-slate-200 transition hover:bg-slate-50 hover:ring-slate-300 disabled:opacity-50'
  return (
    <div className="flex gap-1.5">
      <button onClick={() => track.mutate('applied')} disabled={track.isPending} className={secondary} title="Add to your tracker as applied">
        {compact ? '+ Applied' : '✓ Mark applied'}
      </button>
      {!compact && (
        <button onClick={() => track.mutate('saved')} disabled={track.isPending} className={secondary}>
          ☆ Save for later
        </button>
      )}
      {!compact && <AddToApplyToday jobId={job.id} className={secondary} />}
    </div>
  )
}

/** A filter "pill" that opens a small panel, like LinkedIn's and Jobright's filter bars.
 * With onClear, an active pill shows a ✕ (and the panel a "Clear" link) that resets just this filter. */
/** A filter in the bar: a pill that opens a panel. With `onApply`, changes made in the panel are only staged
 * (the Feed keeps them as a draft) until Apply; closing the panel any other way (outside click, Esc, Cancel)
 * calls `onCancel` and drops them. The pill's own ✕ and the panel's Reset apply at once: they're explicit. */
export function FilterPill({ label, active, onClear, onApply, onCancel, dirty, children }: {
  label: ReactNode
  active?: boolean
  onClear?: () => void
  onApply?: () => void
  onCancel?: () => void
  dirty?: boolean
  children: ReactNode
}) {
  const [open, setOpenState] = useState(false)
  const onCancelRef = useRef(onCancel)
  onCancelRef.current = onCancel
  const setOpen = (next: boolean) => {
    if (!next) onCancelRef.current?.()  // closed without Apply: drop what was staged
    setOpenState(next)
  }
  const ref = useRef<HTMLDivElement>(null)
  const panelRef = useRef<HTMLDivElement>(null)
  const toggle = () => setOpen(!open)
  // Keep the panel inside the screen: it opens under the pill and is moved left (or right) by what would
  // otherwise run off an edge. Choosing a side by the pill's half of the screen still ran off on a phone.
  useLayoutEffect(() => {
    const panel = panelRef.current
    if (!open || !panel) return
    const place = () => {
      panel.style.left = '0px'
      const box = panel.getBoundingClientRect()
      // clientWidth, not innerWidth: on a phone a panel sticking out widens innerWidth (the page zooms out).
      const width = document.documentElement.clientWidth
      const margin = 8
      let dx = 0
      if (box.right > width - margin) dx = width - margin - box.right
      if (box.left + dx < margin) dx = margin - box.left
      panel.style.left = `${dx}px`
      // And inside its height: the choices scroll, the Apply row stays in view (a phone's Visa panel ran to
      // y=1188 of 812; walkthrough 2026-12-13).
      // A pill low on a short window left too little room under it (Apply at y=792-820 of 768, 2026-12-20): scroll
      // the page up first, so the panel and its Apply row fit.
      const need = Math.min(panel.scrollHeight, 360)
      let room = window.innerHeight - box.top - margin
      if (room < need) {
        window.scrollBy(0, need - room)
        room = window.innerHeight - panel.getBoundingClientRect().top - margin
      }
      panel.style.maxHeight = `${Math.max(200, room)}px`
    }
    place()
    window.addEventListener('resize', place)
    return () => window.removeEventListener('resize', place)
  }, [open])
  useEffect(() => {
    if (!open) return
    const shut = () => {
      onCancelRef.current?.()
      setOpenState(false)
    }
    const close = (e: MouseEvent) => ref.current && !ref.current.contains(e.target as Node) && shut()
    const esc = (e: KeyboardEvent) => e.key === 'Escape' && shut()
    document.addEventListener('mousedown', close)
    document.addEventListener('keydown', esc)
    return () => {
      document.removeEventListener('mousedown', close)
      document.removeEventListener('keydown', esc)
    }
  }, [open])
  const clearable = active && onClear
  return (
    <div ref={ref} className="relative">
      <div
        className={`flex items-center overflow-hidden whitespace-nowrap rounded-full text-sm font-medium shadow-sm transition ${
          active
            ? 'bg-gradient-to-r from-brand-600 to-violet-600 text-white shadow-brand-600/25'
            : open
              ? 'bg-white text-slate-900 ring-2 ring-brand-300'
              : 'bg-white text-slate-700 ring-1 ring-slate-200 hover:ring-slate-300'
        }`}
      >
        <button onClick={toggle} aria-expanded={open} className={`flex items-center gap-1.5 py-1.5 pl-3.5 ${clearable ? 'pr-1.5' : 'pr-3'} ${active ? 'hover:bg-white/10' : 'hover:bg-slate-50'}`}>
          {label}
          {!clearable && (
            <svg viewBox="0 0 20 20" className={`h-3.5 w-3.5 opacity-60 transition ${open ? 'rotate-180' : ''}`} fill="currentColor" aria-hidden>
              <path fillRule="evenodd" d="M5.23 7.21a.75.75 0 0 1 1.06.02L10 11.06l3.71-3.83a.75.75 0 1 1 1.08 1.04l-4.25 4.39a.75.75 0 0 1-1.08 0L5.21 8.27a.75.75 0 0 1 .02-1.06Z" clipRule="evenodd" />
            </svg>
          )}
        </button>
        {clearable && (
          <button
            onClick={() => {
              onClear()
              setOpen(false)
            }}
            className="py-1.5 pl-1 pr-3 hover:bg-white/10"
            aria-label="Clear this filter"
            title="Clear this filter"
          >
            ✕
          </button>
        )}
      </div>
      {open && (
        <div
          ref={panelRef}
          className="absolute left-0 z-30 mt-2 flex w-max min-w-[min(15rem,calc(100vw-1rem))] max-w-[min(24rem,calc(100vw-1rem))] animate-rise flex-col rounded-2xl bg-white p-3 shadow-2xl shadow-slate-900/15 ring-1 ring-slate-200"
        >
          <div className="min-h-0 overflow-y-auto">{children}</div>
          {(onClear || onApply) && (
            <div className="mt-2 flex items-center gap-2 border-t border-slate-100 pt-2">
              {onClear && (
                // Always there, so every filter can be put back to its default from its own menu.
                <button
                  disabled={!active}
                  onClick={() => {
                    onCancelRef.current?.()  // drop the staged draft too, or a later Apply elsewhere re-applies it
                    onClear()
                    setOpenState(false)
                  }}
                  className="rounded-full px-3 py-1 text-sm font-medium text-brand-700 hover:bg-brand-50 disabled:cursor-default disabled:text-slate-400 disabled:hover:bg-transparent"
                >
                  Reset
                </button>
              )}
              {onApply && (
                <>
                  <button onClick={() => setOpen(false)} className="ml-auto rounded-full px-3 py-1 text-sm font-medium text-slate-600 hover:bg-slate-100">
                    Cancel
                  </button>
                  <button
                    onClick={() => {
                      onApply()
                      setOpenState(false)
                    }}
                    disabled={!dirty}
                    className="rounded-full bg-gradient-to-r from-brand-600 to-violet-600 px-4 py-1 text-sm font-bold text-white shadow-sm shadow-brand-600/25 transition hover:brightness-110 disabled:from-slate-200 disabled:to-slate-200 disabled:text-slate-400 disabled:shadow-none"
                  >
                    Apply
                  </button>
                </>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  )
}

/** One choice in a FilterPill panel. */
export function Choice({ selected, onClick, children }: { selected: boolean; onClick: () => void; children: ReactNode }) {
  return (
    <button
      onClick={onClick}
      className={`flex w-full items-center gap-2.5 rounded-lg px-2.5 py-1.5 text-left text-sm transition ${selected ? 'bg-brand-50 font-semibold text-brand-800' : 'text-slate-700 hover:bg-slate-50'}`}
    >
      <span className={`h-4 w-4 shrink-0 rounded-full border-2 transition ${selected ? 'border-[5px] border-brand-600' : 'border-slate-300'}`} />
      {children}
    </button>
  )
}

// Two-tone gradients for company initials, picked from the name so a company keeps its colour.
const AVATAR_GRADIENTS = [
  'from-sky-500 to-indigo-600',
  'from-violet-500 to-fuchsia-600',
  'from-emerald-500 to-teal-600',
  'from-amber-400 to-orange-600',
  'from-rose-500 to-pink-600',
  'from-indigo-500 to-brand-700',
  'from-teal-400 to-cyan-600',
  'from-fuchsia-500 to-purple-700',
  'from-lime-500 to-emerald-600',
  'from-orange-400 to-rose-600',
]

/** The company's logo (its website's icon, via Google's favicon service) when it has a real one, otherwise
 * its initials on a colour picked from the name. Google answers unknown sites with a 16 px globe, so an icon
 * that small counts as "no logo". */
export function CompanyAvatar({ name, domain, size = 'md' }: { name: string; domain?: string | null; size?: 'md' | 'lg' }) {
  const [logo, setLogo] = useState<'loading' | 'ok' | 'none'>(domain ? 'loading' : 'none')
  const box = size === 'lg' ? 'h-16 w-16 rounded-2xl' : 'h-12 w-12 rounded-xl'
  return (
    <div className={`relative shrink-0 ${box}`}>
      {logo !== 'ok' && <Initials name={name} size={size} />}
      {domain && logo !== 'none' && (
        <img
          src={`https://www.google.com/s2/favicons?domain=${encodeURIComponent(domain)}&sz=128`}
          alt=""
          loading="lazy"
          referrerPolicy="no-referrer"
          onLoad={(e) => setLogo(e.currentTarget.naturalWidth > 16 ? 'ok' : 'none')}
          onError={() => setLogo('none')}
          className={`absolute inset-0 h-full w-full bg-white object-contain p-1.5 shadow-md shadow-slate-900/10 ring-1 ring-slate-200 ${box} ${
            logo === 'ok' ? 'opacity-100' : 'opacity-0'
          } transition-opacity duration-300`}
        />
      )}
    </div>
  )
}

function Initials({ name, size }: { name: string; size: 'md' | 'lg' }) {
  const words = name.replace(/[^A-Za-z0-9 ]/g, ' ').split(/\s+/).filter(Boolean)
  const initials = (words.length > 1 ? words[0][0] + words[1][0] : (words[0] ?? '?').slice(0, 2)).toUpperCase()
  let hash = 0
  for (const ch of name) hash = (hash * 31 + ch.charCodeAt(0)) | 0
  const gradient = AVATAR_GRADIENTS[Math.abs(hash) % AVATAR_GRADIENTS.length]
  const box = size === 'lg' ? 'h-16 w-16 text-xl rounded-2xl' : 'h-12 w-12 text-sm rounded-xl'
  return (
    <div className={`flex shrink-0 items-center justify-center bg-gradient-to-br font-display font-bold text-white shadow-md shadow-slate-900/10 ring-1 ring-white/40 ${gradient} ${box}`}>
      {initials}
    </div>
  )
}

/** The violet band at the top of each tab other than the Feed. */
export function PageHeader({ icon, title, children }: { icon: string; title: string; children?: ReactNode }) {
  return (
    <section className="hero relative overflow-hidden rounded-3xl px-6 py-6 text-white shadow-xl shadow-brand-950/20 sm:px-8">
      <div className="hero-grid pointer-events-none absolute inset-0" aria-hidden />
      <div className="relative flex items-start gap-4">
        <span className="flex h-12 w-12 shrink-0 items-center justify-center rounded-2xl bg-white/10 text-2xl ring-1 ring-white/20" aria-hidden>
          {icon}
        </span>
        <div>
          <h2 className="font-display text-2xl font-extrabold tracking-tight sm:text-3xl">{title}</h2>
          {children && <p className="mt-1 max-w-3xl text-sm text-brand-100/80">{children}</p>}
        </div>
      </div>
    </section>
  )
}

const MATCH_STYLES = {
  strong: { ring: 'stroke-emerald-500', text: 'text-emerald-700', bg: 'bg-emerald-50 ring-emerald-200', label: 'Strong match' },
  good: { ring: 'stroke-teal-500', text: 'text-teal-700', bg: 'bg-teal-50 ring-teal-200', label: 'Good match' },
  fair: { ring: 'stroke-amber-500', text: 'text-amber-700', bg: 'bg-amber-50 ring-amber-200', label: 'Fair match' },
  weak: { ring: 'stroke-slate-400', text: 'text-slate-500', bg: 'bg-slate-50 ring-slate-200', label: 'Weak match' },
}

/** A circular gauge with the match score in the middle. */
export function MatchRing({ score, size = 44 }: { score: number; size?: number }) {
  const style = MATCH_STYLES[matchTone(score)]
  const r = size / 2 - 4
  const c = 2 * Math.PI * r
  return (
    <span className="relative inline-flex shrink-0 items-center justify-center" style={{ width: size, height: size }} title={`${style.label}: ${score}/100`}>
      <svg width={size} height={size} className="-rotate-90">
        <circle cx={size / 2} cy={size / 2} r={r} className="fill-none stroke-slate-100" strokeWidth={4} />
        <circle cx={size / 2} cy={size / 2} r={r} className={`fill-none ${style.ring} transition-all`} strokeWidth={4} strokeLinecap="round"
          strokeDasharray={c} strokeDashoffset={c * (1 - score / 100)} />
      </svg>
      <span className={`absolute font-display font-extrabold ${style.text} ${size >= 60 ? 'text-xl' : 'text-xs'}`}>{score}</span>
    </span>
  )
}

/** A job card's match line: the score and a few skills you have (✓) and lack (✗). */
export function MatchLine({ match }: { match: MatchBrief }) {
  const style = MATCH_STYLES[matchTone(match.score)]
  return (
    <div className={`mt-2.5 flex flex-wrap items-center gap-1.5 rounded-xl px-2 py-1.5 ring-1 ring-inset ${style.bg}`}>
      <MatchRing score={match.score} size={32} />
      <span className={`text-xs font-bold ${style.text}`}>{style.label}</span>
      {match.matched.slice(0, 3).map((s) => (
        <span key={s} className="rounded-full bg-white/80 px-1.5 text-[11px] font-semibold text-emerald-700">✓ {s}</span>
      ))}
      {match.missing.slice(0, 2).map((s) => (
        <span key={s} className="rounded-full bg-white/80 px-1.5 text-[11px] font-semibold text-rose-600">✗ {s}</span>
      ))}
      {match.notes[0] && <span className="text-[11px] text-slate-500">· {match.notes[0]}</span>}
    </div>
  )
}
