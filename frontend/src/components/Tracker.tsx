import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import { APP_STATUSES, type Application, type AppStatus, STATUS_STYLES, api, formatDateTime } from '../api'
import { PageHeader } from './ui'
import { toast } from '../toast'

const SKIPPED_KEY = 'freshjobs.followSkipped'

/** "Follow this employer?" for employers the user applied to twice or more and doesn't follow yet. "Not now" is
 * remembered in this browser. */
function FollowSuggestions() {
  const queryClient = useQueryClient()
  const list = useQuery({ queryKey: ['watch-suggestions'], queryFn: api.followSuggestions, staleTime: 60_000 })
  const [skipped, setSkipped] = useState<string[]>(() => {
    try { return JSON.parse(localStorage.getItem(SKIPPED_KEY) || '[]') } catch { return [] }
  })
  const follow = useMutation({
    mutationFn: (jobId: number) => api.followEmployer(jobId),
    onSuccess: (w) => {
      queryClient.invalidateQueries({ queryKey: ['watch-suggestions'] })
      queryClient.invalidateQueries({ queryKey: ['watches'] })
      queryClient.invalidateQueries({ queryKey: ['follow'] })
      toast(`Following ${w.name}: you'll hear about its new IT jobs by email and phone.`)
    },
  })
  const skip = (key: string) => {
    const next = [...skipped, key].slice(-200)
    setSkipped(next)
    localStorage.setItem(SKIPPED_KEY, JSON.stringify(next))
  }
  const shown = (list.data ?? []).filter((e) => !skipped.includes(e.company_key)).slice(0, 3)
  if (!shown.length) return null
  return (
    <section className="rounded-2xl bg-amber-50/70 p-4 ring-1 ring-amber-200">
      <h3 className="font-display text-sm font-bold text-slate-900">Follow employers you keep applying to?</h3>
      <p className="mt-0.5 text-xs text-slate-600">You'll hear about their next IT jobs, any title, the moment we find them.</p>
      <ul className="mt-2 space-y-1.5">
        {shown.map((e) => (
          <li key={e.company_key} className="flex flex-wrap items-center gap-2 text-sm">
            <span className="font-medium text-slate-800">{e.name}</span>
            <span className="text-xs text-slate-500">applied to {e.applied}</span>
            <span className="ml-auto flex gap-2">
              <button type="button" disabled={follow.isPending} onClick={() => follow.mutate(e.job_id)}
                className="rounded-full bg-amber-500 px-3 py-1 text-xs font-semibold text-white hover:bg-amber-600 disabled:opacity-60">
                ☆ Follow
              </button>
              <button type="button" onClick={() => skip(e.company_key)} className="rounded-full px-2 py-1 text-xs text-slate-500 hover:text-slate-800">
                Not now
              </button>
            </span>
          </li>
        ))}
      </ul>
    </section>
  )
}

function NotesCell({ app }: { app: Application }) {
  const queryClient = useQueryClient()
  const [value, setValue] = useState(app.notes)
  const save = useMutation({
    mutationFn: (notes: string) => api.updateApplication(app.id, { notes }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['applications'] }),
  })
  return (
    <textarea
      value={value}
      onChange={(e) => setValue(e.target.value)}
      onBlur={() => value !== app.notes && save.mutate(value)}
      placeholder="Notes: referral, interview dates…"
      rows={1}
      className="w-full min-w-40 resize-y rounded border border-transparent bg-transparent px-1 py-0.5 text-sm hover:border-slate-200 focus:border-slate-300 focus:bg-white"
    />
  )
}

function ContactCell({ app }: { app: Application }) {
  const queryClient = useQueryClient()
  const [value, setValue] = useState(app.contact)
  const save = useMutation({
    mutationFn: (contact: string) => api.updateApplication(app.id, { contact }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['applications'] }),
  })
  return (
    <input
      value={value}
      onChange={(e) => setValue(e.target.value)}
      onBlur={() => value !== app.contact && save.mutate(value)}
      placeholder="Recruiter / referral"
      className="w-full min-w-32 rounded border border-transparent bg-transparent px-1 py-0.5 text-sm hover:border-slate-200 focus:border-slate-300 focus:bg-white"
    />
  )
}

const ACTIVE: AppStatus[] = ['applied', 'assessment', 'interviewing']

/** Today in the browser's own time zone, as YYYY-MM-DD (the follow-up dates are plain days). */
function todayIso(): string {
  const d = new Date()
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
}

function addDays(iso: string, days: number): string {
  const d = new Date(`${iso}T12:00:00`)
  d.setDate(d.getDate() + days)
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
}

function isDue(a: Application): boolean {
  return !!a.follow_up_on && ACTIVE.includes(a.status) && a.follow_up_on <= todayIso()
}

function FollowUpCell({ app }: { app: Application }) {
  const queryClient = useQueryClient()
  const save = useMutation({
    mutationFn: (follow_up_on: string | null) => api.updateApplication(app.id, { follow_up_on }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['applications'] }),
  })
  if (!ACTIVE.includes(app.status)) return <span className="text-xs text-slate-400">—</span>
  const due = isDue(app)
  const label = app.follow_up_on
    ? new Date(`${app.follow_up_on}T12:00:00`).toLocaleDateString(undefined, { month: 'short', day: 'numeric' })
    : null
  return (
    <div className="flex min-w-36 flex-col gap-1 text-xs">
      {label ? (
        <span className={due ? 'font-semibold text-amber-700' : 'text-slate-600'}>
          {due ? `⏰ Follow up (since ${label})` : `Follow up ${label}`}
        </span>
      ) : (
        <span className="text-slate-400">No reminder</span>
      )}
      <span className="flex gap-2">
        <button
          disabled={save.isPending}
          onClick={() => save.mutate(addDays(due || !app.follow_up_on ? todayIso() : app.follow_up_on, 7))}
          className="font-semibold text-brand-700 hover:underline disabled:opacity-50"
          title={due ? 'Remind me again in a week' : 'Remind me a week later'}
        >
          {app.follow_up_on ? 'Snooze a week' : 'Remind in a week'}
        </button>
        {app.follow_up_on && (
          <button
            disabled={save.isPending}
            onClick={() => save.mutate(null)}
            className="text-slate-500 hover:underline disabled:opacity-50"
            title="Followed up, or no reminder wanted"
          >
            Done
          </button>
        )}
      </span>
    </div>
  )
}

function RemindersSwitch() {
  const queryClient = useQueryClient()
  const settings = useQuery({ queryKey: ['alert-settings'], queryFn: api.alertSettings })
  const save = useMutation({
    mutationFn: (on: boolean) => api.saveAlertSettings({ tracker_reminders: on }),
    onSuccess: (data) => queryClient.setQueryData(['alert-settings'], data),
  })
  if (!settings.data) return null
  const on = settings.data.tracker_reminders
  return (
    <label className="flex items-center gap-2 text-xs text-slate-600" title="A morning email when applications are due a follow-up, about a week after you apply">
      <input type="checkbox" checked={on} disabled={save.isPending} onChange={(e) => save.mutate(e.target.checked)} className="accent-brand-600" />
      Email me when it's time to follow up
      {!settings.data.email_verified && <span className="text-amber-700">(confirm your email first)</span>}
    </label>
  )
}

/** A typed link as an http(s) address ("jobs.example.com/1" gets https://), '' for none, null if it isn't one. */
function webLink(raw: string): string | null {
  const t = raw.trim()
  if (!t) return ''
  const withScheme = /^[a-z][a-z0-9+.-]*:/i.test(t) ? t : `https://${t}`
  try {
    const u = new URL(withScheme)
    return (u.protocol === 'https:' || u.protocol === 'http:') && u.hostname.includes('.') ? u.href : null
  } catch {
    return null
  }
}

export default function Tracker() {
  const queryClient = useQueryClient()
  const apps = useQuery({ queryKey: ['applications'], queryFn: api.applications })
  const [statusFilter, setStatusFilter] = useState<AppStatus | 'all' | 'due'>('all')
  const [form, setForm] = useState({ company: '', title: '', url: '' })
  const [adding, setAdding] = useState(false)

  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ['applications'] })
    queryClient.invalidateQueries({ queryKey: ['jobs'] })
    queryClient.invalidateQueries({ queryKey: ['status'] })
  }
  const update = useMutation({ mutationFn: ({ id, status }: { id: number; status: AppStatus }) => api.updateApplication(id, { status }), onSuccess: refresh })
  const remove = useMutation({ mutationFn: api.deleteApplication, onSuccess: refresh })
  const [urlError, setUrlError] = useState<string | null>(null)
  const add = useMutation({
    mutationFn: (url: string) => api.track({ ...form, url, status: 'applied' }),
    onSuccess: () => {
      setForm({ company: '', title: '', url: '' })
      setAdding(false)
      refresh()
    },
  })

  const all = apps.data ?? []
  const counts = Object.fromEntries(APP_STATUSES.map((s) => [s, all.filter((a) => a.status === s).length]))
  const dueCount = all.filter(isDue).length
  const shown = statusFilter === 'all' ? all : statusFilter === 'due' ? all.filter(isDue) : all.filter((a) => a.status === statusFilter)
  const active = all.filter((a) => ['applied', 'assessment', 'interviewing', 'offer'].includes(a.status)).length

  const jobCell = (a: Application) => (
    <>
      <div className="font-medium">
        {a.url ? (
          <a href={a.url} target="_blank" rel="noreferrer" className="hover:underline">
            {a.title}
          </a>
        ) : (
          a.title
        )}
      </div>
      <div className="text-xs text-slate-500">
        {a.company}
        {a.location && ` · ${a.location}`}
        {a.job_closed && (
          <span className="ml-1 text-amber-700">
            · posting closed
            {a.job_closed_at && ` ${new Date(a.job_closed_at).toLocaleDateString(undefined, { month: 'short', day: 'numeric' })}`}
            {a.job_closed_at && a.applied_at && a.job_closed_at > a.applied_at && ', after you applied'}
          </span>
        )}
      </div>
    </>
  )
  const statusSelect = (a: Application) => (
    <select
      value={a.status}
      onChange={(e) => update.mutate({ id: a.id, status: e.target.value as AppStatus })}
      aria-label="Status"
      className={`rounded-md border-0 py-1 pl-2 pr-6 text-xs font-medium capitalize ${STATUS_STYLES[a.status]}`}
    >
      {APP_STATUSES.map((s) => (
        <option key={s} value={s}>
          {s}
        </option>
      ))}
    </select>
  )
  const removeButton = (a: Application) => (
    <button
      onClick={() => confirm(`Remove "${a.title}" at ${a.company} from your tracker?`) && remove.mutate(a.id)}
      className="text-xs text-slate-400 hover:text-red-600"
      title="Remove from tracker"
      aria-label="Remove from tracker"
    >
      ✕
    </button>
  )

  return (
    <div className="space-y-4">
      <PageHeader icon="📋" title="Your applications">
        Every job you've saved or applied to, with its stage, notes and contact. It stays here even after the posting closes.
        A week after you apply, it reminds you to follow up.
      </PageHeader>
      <RemindersSwitch />
      <FollowSuggestions />
      <div className="flex flex-wrap items-center gap-2">
        <button
          onClick={() => setStatusFilter('all')}
          className={`rounded-full px-3 py-1 text-xs font-medium ${statusFilter === 'all' ? 'bg-slate-900 text-white' : 'bg-white text-slate-600 ring-1 ring-slate-200'}`}
        >
          All {all.length}
        </button>
        {dueCount > 0 && (
          <button
            onClick={() => setStatusFilter('due')}
            className={`rounded-full bg-amber-100 px-3 py-1 text-xs font-semibold text-amber-800 ${statusFilter === 'due' ? 'ring-2 ring-slate-900' : ''}`}
          >
            ⏰ Follow up {dueCount}
          </button>
        )}
        {APP_STATUSES.map((s) => (
          <button
            key={s}
            onClick={() => setStatusFilter(s)}
            className={`rounded-full px-3 py-1 text-xs font-medium capitalize ${statusFilter === s ? 'ring-2 ring-slate-900' : ''} ${STATUS_STYLES[s]}`}
          >
            {s} {counts[s]}
          </button>
        ))}
        <span className="ml-auto text-sm text-slate-500">{active} active</span>
        <button onClick={() => setAdding(!adding)} className="rounded-md bg-slate-900 px-3 py-1.5 text-xs font-medium text-white">
          + Add a job from elsewhere
        </button>
      </div>

      {adding && (
        <form
          onSubmit={(e) => {
            e.preventDefault()
            const url = webLink(form.url)
            if (url === null) {
              setUrlError('That link doesn’t look like a web address (e.g. https://jobs.example.com/123).')
              return
            }
            setUrlError(null)
            add.mutate(url)
          }}
          className="flex flex-wrap items-end gap-2 rounded-3xl bg-white shadow-sm ring-1 ring-slate-200/70 p-3"
        >
          {(['company', 'title', 'url'] as const).map((field) => (
            <label key={field} className="text-sm">
              <span className="mb-1 block capitalize text-slate-600">{field === 'url' ? 'Link (optional)' : field}</span>
              <input
                required={field !== 'url'}
                value={form[field]}
                onChange={(e) => {
                  setForm({ ...form, [field]: e.target.value })
                  if (field === 'url') setUrlError(null)
                }}
                placeholder={field === 'url' ? 'https://…' : undefined}
                aria-invalid={field === 'url' && !!urlError}
                className="rounded-md border border-slate-300 px-2 py-1.5"
              />
            </label>
          ))}
          <button disabled={add.isPending} className="rounded-md bg-brand-600 px-3 py-1.5 text-sm font-medium text-white disabled:opacity-50">
            Add as applied
          </button>
          {urlError && <span className="text-sm text-red-600">{urlError}</span>}
          {add.isError && <span className="text-sm text-red-600">{(add.error as Error).message}</span>}
        </form>
      )}

      {apps.isLoading && <p className="text-sm text-slate-500">Loading…</p>}
      {apps.data && all.length === 0 && (
        <p className="rounded-lg border border-dashed border-slate-300 bg-white px-4 py-10 text-center text-sm text-slate-500">
          Nothing tracked yet. On the Feed, click <b>Applied</b> on a job to add it here.
        </p>
      )}

      {all.length > 0 && shown.length === 0 && (
        <p className="rounded-lg border border-dashed border-slate-300 bg-white px-4 py-10 text-center text-sm text-slate-500">
          No jobs with this status.{' '}
          <button onClick={() => setStatusFilter('all')} className="font-semibold text-brand-700 hover:underline">Show all</button>
        </p>
      )}

      {shown.length > 0 && (
        // Phones: one card per application (the 7-column table was 1,057 px wide in a 343 px screen, 2026-12-20).
        <ul className="space-y-3 sm:hidden">
          {shown.map((a) => (
            <li key={a.id} className="rounded-2xl bg-white p-4 text-sm shadow-sm ring-1 ring-slate-200/70">
              <div className="flex items-start justify-between gap-3">
                <div className="min-w-0 break-words">{jobCell(a)}</div>
                {removeButton(a)}
              </div>
              <div className="mt-3 flex flex-wrap items-center gap-x-3 gap-y-2">
                {statusSelect(a)}
                <span className="text-xs text-slate-600">Applied {a.applied_at ? formatDateTime(a.applied_at) : '—'}</span>
              </div>
              <dl className="mt-3 space-y-2">
                <div>
                  <dt className="text-[11px] font-semibold uppercase tracking-wide text-slate-400">Follow up</dt>
                  <dd><FollowUpCell app={a} /></dd>
                </div>
                <div>
                  <dt className="text-[11px] font-semibold uppercase tracking-wide text-slate-400">Contact</dt>
                  <dd><ContactCell app={a} /></dd>
                </div>
                <div>
                  <dt className="text-[11px] font-semibold uppercase tracking-wide text-slate-400">Notes</dt>
                  <dd><NotesCell app={a} /></dd>
                </div>
              </dl>
            </li>
          ))}
        </ul>
      )}

      {shown.length > 0 && (
        <div className="hidden overflow-x-auto rounded-3xl bg-white shadow-sm ring-1 ring-slate-200/70 sm:block">
          <table className="w-full text-sm">
            <thead className="bg-slate-50 text-left text-xs uppercase tracking-wide text-slate-500">
              <tr>
                <th className="min-w-64 px-3 py-2">Job</th>
                <th className="px-3 py-2">Status</th>
                <th className="px-3 py-2">Applied</th>
                <th className="px-3 py-2">Follow up</th>
                <th className="px-3 py-2">Contact</th>
                <th className="px-3 py-2">Notes</th>
                <th className="px-3 py-2"></th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100 align-top">
              {shown.map((a) => (
                <tr key={a.id}>
                  <td className="px-3 py-2">{jobCell(a)}</td>
                  <td className="px-3 py-2">{statusSelect(a)}</td>
                  <td className="whitespace-nowrap px-3 py-2 text-xs text-slate-600">{a.applied_at ? formatDateTime(a.applied_at) : '—'}</td>
                  <td className="px-3 py-2">
                    <FollowUpCell app={a} />
                  </td>
                  <td className="px-3 py-2">
                    <ContactCell app={a} />
                  </td>
                  <td className="w-full px-3 py-2">
                    <NotesCell app={a} />
                  </td>
                  <td className="px-3 py-2">{removeButton(a)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}
