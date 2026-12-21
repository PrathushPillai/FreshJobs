import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useState } from 'react'
import { type ApplyAnswersInfo, type ApplyPick, type ApplyQuestion, type TrialSettings, api } from '../api'
import { PageHeader } from './ui'
import { noteApplyClick } from '../applyWatch'
import manifest from '../../../extension/manifest.json'

const EXTENSION_VERSION: string = manifest.version

const SKIP_REASONS: [string, string][] = [
  ['not_for_me', 'Not for me'],
  ['doesnt_fit', "I don't fit it"],
  ['visa', 'Visa'],
  ['applied_elsewhere', 'Applied already'],
  ['closed', 'Closed'],
  ['other', 'Other'],
]

const SOURCE_LABEL: Record<string, [string, string]> = {
  answers: ['Your answers', 'bg-emerald-50 text-emerald-700 ring-emerald-200'],
  yours: ['Remembered', 'bg-emerald-50 text-emerald-700 ring-emerald-200'],
  rule: ['Rule', 'bg-sky-50 text-sky-700 ring-sky-200'],
  file: ['File', 'bg-slate-50 text-slate-600 ring-slate-200'],
  'ai-draft': ['AI draft', 'bg-violet-50 text-violet-700 ring-violet-200'],
}

function copy(text: string) {
  void navigator.clipboard?.writeText(text)
}

function Chip({ children, tone = 'slate' }: { children: React.ReactNode; tone?: 'slate' | 'green' | 'amber' | 'rose' | 'violet' }) {
  const tones = {
    slate: 'bg-slate-100 text-slate-700',
    green: 'bg-emerald-50 text-emerald-700',
    amber: 'bg-amber-50 text-amber-800',
    rose: 'bg-rose-50 text-rose-700',
    violet: 'bg-violet-50 text-violet-700',
  }
  return <span className={`inline-flex items-center rounded-full px-2 py-0.5 text-xs font-medium ${tones[tone]}`}>{children}</span>
}

function QuestionRow({ q }: { q: ApplyQuestion }) {
  const queryClient = useQueryClient()
  const [value, setValue] = useState('')
  const remember = useMutation({
    mutationFn: () => api.rememberAnswer(q.label, value),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['apply-today'] }),
  })
  const answer = q.value || q.draft || ''
  const src = q.draft && !q.value ? SOURCE_LABEL['ai-draft'] : SOURCE_LABEL[q.source]
  return (
    <li className="border-t border-slate-100 py-2 first:border-t-0">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <p className="text-sm text-slate-800">
          {q.label}
          {q.required && <span className="ml-1 text-rose-500">*</span>}
        </p>
        {src && <span className={`rounded-full px-2 py-0.5 text-[11px] font-medium ring-1 ${src[1]}`}>{src[0]}</span>}
      </div>
      {answer ? (
        <div className="mt-1 flex items-start gap-2">
          <p className="flex-1 whitespace-pre-wrap rounded-lg bg-slate-50 px-2 py-1 text-sm text-slate-700">{answer}</p>
          {answer.length > 40 && (
            <button onClick={() => copy(answer)} className="text-xs font-medium text-brand-700 hover:underline">
              Copy
            </button>
          )}
        </div>
      ) : q.kind === 'file' ? null : (
        <div className="mt-1 flex flex-wrap items-center gap-2">
          {q.options.length ? (
            <select value={value} onChange={(e) => setValue(e.target.value)} className="rounded-lg border border-slate-300 px-2 py-1 text-sm">
              <option value="">Choose…</option>
              {q.options.map((o) => (
                <option key={o}>{o}</option>
              ))}
            </select>
          ) : (
            <input
              value={value}
              onChange={(e) => setValue(e.target.value)}
              placeholder="Your answer"
              className="min-w-48 flex-1 rounded-lg border border-slate-300 px-2 py-1 text-sm"
            />
          )}
          <button
            disabled={!value.trim() || remember.isPending}
            onClick={() => remember.mutate()}
            className="rounded-lg bg-slate-800 px-2.5 py-1 text-xs font-semibold text-white disabled:opacity-40"
            title="Saved for every form that asks this question"
          >
            Remember my answer
          </button>
        </div>
      )}
      {q.heads_up && <p className="mt-1 text-xs text-amber-700">⚠️ {q.heads_up}</p>}
      {!answer && q.note && q.kind !== 'file' && <p className="mt-1 text-xs text-slate-500">{q.note}</p>}
    </li>
  )
}

function PickCard({ pick }: { pick: ApplyPick }) {
  const queryClient = useQueryClient()
  const [open, setOpen] = useState(false)
  const [skipping, setSkipping] = useState(false)
  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ['apply-today'] })
    void queryClient.invalidateQueries({ queryKey: ['applications'] })
    void queryClient.invalidateQueries({ queryKey: ['jobs'] })  // an applied job leaves the Feed
    void queryClient.invalidateQueries({ queryKey: ['status'] })
  }
  const done = useMutation({ mutationFn: () => api.applyDone(pick.id), onSuccess: refresh })
  const skip = useMutation({ mutationFn: (r: string) => api.applySkip(pick.id, r), onSuccess: refresh })
  const job = pick.job
  if (!job) return null
  const prep = pick.prepared
  const ready = prep?.readiness
  const finished = pick.status === 'applied' || pick.status === 'skipped'
  const coverage = (f?: { core_covered: number; core_total: number } | null) => (f && f.core_total ? `${f.core_covered}/${f.core_total}` : null)
  const before = coverage(prep?.fit_before)
  const after = coverage(prep?.fit_after)
  return (
    <article className={`rounded-2xl bg-white p-4 shadow-sm ring-1 ring-slate-200 ${finished ? 'opacity-60' : ''}`}>
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1">
          <h3 className="font-display text-base font-bold text-slate-900">{job.title}</h3>
          <p className="text-sm text-slate-600">
            {job.company} · {job.location || 'Location not stated'}
          </p>
          <div className="mt-2 flex flex-wrap gap-1.5">
            {pick.why.map((w) => (
              <Chip key={w} tone={w.startsWith('Says it sponsors') ? 'green' : 'slate'}>
                {w}
              </Chip>
            ))}
            {pick.autofill ? <Chip tone="violet">Extension fills this form</Chip> : <Chip>Apply on their site</Chip>}
            {job.closed_at && <Chip tone="rose">Closed</Chip>}
          </div>
        </div>
        <div className="flex flex-col items-end gap-1 text-right">
          {pick.status === 'applied' && <Chip tone="green">✓ Applied{pick.applied_via.startsWith('extension') ? ' (extension)' : ''}</Chip>}
          {pick.status === 'skipped' && <Chip>Skipped</Chip>}
          {pick.status === 'new' && <Chip>Not prepared yet</Chip>}
          {pick.status === 'preparing' && <Chip tone="violet">Preparing…</Chip>}
          {pick.status === 'failed' && <Chip tone="rose">{prep?.error || 'Preparing failed'}</Chip>}
          {pick.status === 'ready' && ready && (
            <Chip tone={ready.level === 'ok' ? 'green' : ready.level === 'fail' ? 'rose' : 'amber'}>
              {ready.level === 'ok' ? 'Ready to send' : ready.level === 'fail' ? 'Likely screened out' : 'Ready, check the notes'}
            </Chip>
          )}
        </div>
      </div>

      {!finished && (
        <div className="mt-3 flex flex-wrap items-center gap-2">
          <a
            href={pick.apply_url}
            target="_blank"
            rel="noreferrer"
            onClick={() => noteApplyClick({ id: pick.job_id, title: pick.job?.title ?? '', company: pick.job?.company ?? '' })}
            className="rounded-xl bg-gradient-to-r from-brand-600 to-violet-600 px-3.5 py-1.5 text-sm font-semibold text-white shadow-sm"
          >
            Open the application ↗
          </a>
          {pick.status === 'ready' && (
            <span className="inline-flex overflow-hidden rounded-xl text-sm font-medium text-brand-700 ring-1 ring-brand-200">
              <a href={`/api/apply/picks/${pick.id}/resume?format=pdf`} download className="px-3 py-1.5 hover:bg-brand-50">⬇ Resume for this job (PDF)</a>
              <a href={`/api/apply/picks/${pick.id}/resume`} download className="border-l border-brand-200 px-2.5 py-1.5 hover:bg-brand-50" title="Word file">.docx</a>
            </span>
          )}
          <button onClick={() => done.mutate()} disabled={done.isPending} className="rounded-xl px-3 py-1.5 text-sm font-medium text-emerald-700 ring-1 ring-emerald-200 hover:bg-emerald-50">
            ✓ I applied
          </button>
          {skipping ? (
            <span className="flex flex-wrap items-center gap-1">
              {SKIP_REASONS.map(([k, l]) => (
                <button key={k} onClick={() => skip.mutate(k)} className="rounded-full bg-slate-100 px-2 py-0.5 text-xs text-slate-700 hover:bg-slate-200">
                  {l}
                </button>
              ))}
              <button onClick={() => setSkipping(false)} className="text-xs text-slate-400">
                Cancel
              </button>
            </span>
          ) : (
            <button onClick={() => setSkipping(true)} className="rounded-xl px-3 py-1.5 text-sm text-slate-500 hover:bg-slate-100">
              Skip
            </button>
          )}
          {prep && !prep.error && (
            <button onClick={() => setOpen(!open)} className="ml-auto text-sm font-medium text-brand-700 hover:underline">
              {open ? 'Hide what was prepared' : 'See what was prepared'}
            </button>
          )}
        </div>
      )}

      {open && prep && ready && (
        <div className="mt-4 space-y-4 border-t border-slate-100 pt-4">
          {(ready.knockouts.length > 0 || ready.heads_up.length > 0 || ready.todo.length > 0) && (
            <div className="space-y-1 rounded-xl bg-amber-50 p-3 text-sm text-amber-900">
              {ready.knockouts.map((k) => (
                <p key={k.text}>{k.level === 'fail' ? '⛔' : '⚠️'} {k.text}</p>
              ))}
              {ready.heads_up.map((h) => (
                <p key={h}>⚠️ {h}</p>
              ))}
              {ready.todo.map((t) => (
                <p key={t}>📝 {t}</p>
              ))}
            </div>
          )}
          <div>
            <h4 className="text-sm font-semibold text-slate-800">Resume</h4>
            <p className="text-sm text-slate-600">
              {prep.tailored
                ? `Tailored to this posting: ${prep.edits ?? 0} lines reworded, each checked against your resume.`
                : 'Your ATS-friendly resume (the tailoring gave no usable edits).'}
              {before && after && ` The posting's key skills on your resume: ${before} before, ${after} after.`} The job panel's
              “Your fit” tab shows every edit.
            </p>
          </div>
          <div>
            <div className="flex items-center justify-between">
              <h4 className="text-sm font-semibold text-slate-800">Cover letter</h4>
              {prep.cover_letter && (
                <button onClick={() => copy(prep.cover_letter || '')} className="text-xs font-medium text-brand-700 hover:underline">
                  Copy
                </button>
              )}
            </div>
            {prep.cover_letter ? (
              <p className="mt-1 whitespace-pre-wrap rounded-xl bg-slate-50 p-3 text-sm text-slate-700">{prep.cover_letter}</p>
            ) : (
              <p className="text-sm text-slate-500">None: the AI's letter claimed things your resume doesn't say, so it was thrown out.</p>
            )}
            <p className="mt-1 text-xs text-slate-400">Written by AI from your resume and checked: no skill, figure or title your resume doesn't have. Read it before sending.</p>
          </div>
          <div>
            <h4 className="text-sm font-semibold text-slate-800">The form's questions</h4>
            {prep.questions ? (
              <ul className="mt-1">
                {prep.questions.map((q) => (
                  <QuestionRow key={q.label} q={q} />
                ))}
              </ul>
            ) : (
              <p className="text-sm text-slate-500">{prep.questions_note}</p>
            )}
          </div>
        </div>
      )}
    </article>
  )
}

const GROUPS: [string, string[]][] = [
  ['Contact', ['first_name', 'last_name', 'preferred_name', 'email', 'phone', 'city', 'state', 'zip', 'address', 'linkedin', 'github', 'portfolio']],
  ['Work authorization', ['authorized_us', 'sponsorship_now', 'sponsorship_future', 'visa_status', 'opt_end']],
  ['Experience and education', ['current_title', 'current_company', 'years', 'degree', 'major', 'school', 'grad_date', 'gpa']],
  ['Preferences', ['relocate', 'onsite', 'start', 'notice_days', 'salary', 'how_heard', 'over_18', 'no_ties', 'no_covenants']],
  ['Voluntary self-identification', ['gender', 'race', 'veteran', 'disability']],
]

function AnswersCard({ startOpen }: { startOpen: boolean }) {
  const queryClient = useQueryClient()
  const [open, setOpen] = useState(startOpen)
  const { data } = useQuery({ queryKey: ['apply-answers'], queryFn: api.applyAnswers, enabled: open })
  const [draft, setDraft] = useState<Record<string, string> | null>(null)
  const save = useMutation({
    mutationFn: (a: Record<string, string>) => api.saveApplyAnswers(a),
    onSuccess: () => {
      setDraft(null)
      void queryClient.invalidateQueries({ queryKey: ['apply-answers'] })
      void queryClient.invalidateQueries({ queryKey: ['apply-today'] })
    },
  })
  const values = draft ?? data?.answers ?? {}
  const set = (k: string, v: string) => setDraft({ ...values, [k]: v })
  const fields = new Map((data?.fields ?? []).map((f) => [f.key, f]))
  const input = (f: ApplyAnswersInfo['fields'][number]) => {
    const v = values[f.key] ?? ''
    const cls = 'w-full rounded-lg border border-slate-300 px-2 py-1.5 text-sm'
    if (f.kind === 'yesno')
      return (
        <select value={v} onChange={(e) => set(f.key, e.target.value)} className={cls}>
          <option value="">—</option>
          <option value="yes">Yes</option>
          <option value="no">No</option>
        </select>
      )
    if (f.kind === 'eeo')
      return (
        <input value={v === 'decline' ? '' : v} placeholder="Prefer not to say" onChange={(e) => set(f.key, e.target.value || 'decline')} className={cls} />
      )
    if (f.kind.startsWith('choice:'))
      return (
        <select value={v} onChange={(e) => set(f.key, e.target.value)} className={cls}>
          <option value="">—</option>
          {f.kind
            .slice(7)
            .split('|')
            .map((o) => (
              <option key={o}>{o}</option>
            ))}
        </select>
      )
    return <input value={v} onChange={(e) => set(f.key, e.target.value)} className={cls} />
  }
  return (
    <section className="rounded-2xl bg-white p-4 shadow-sm ring-1 ring-slate-200">
      <button onClick={() => setOpen(!open)} className="flex w-full items-center justify-between text-left">
        <span>
          <span className="font-display text-base font-bold text-slate-900">Your application answers</span>
          <span className="ml-2 text-sm text-slate-500">Filled into every form. Visa questions are answered only from these, never by AI.</span>
        </span>
        <span className="text-sm text-brand-700">{open ? 'Close' : 'Edit'}</span>
      </button>
      {open && data && (
        <div className="mt-4 space-y-5">
          {!data.confirmed && (
            <p className="rounded-xl bg-amber-50 p-3 text-sm text-amber-900">
              These are drafted from your resume and profile. Check every one, especially work authorization, then save. Nothing is used until you do.
            </p>
          )}
          {GROUPS.map(([title, keys]) => (
            <fieldset key={title}>
              <legend className="mb-2 text-sm font-semibold text-slate-800">{title}</legend>
              <div className="grid gap-3 sm:grid-cols-2">
                {keys
                  .map((k) => fields.get(k))
                  .filter((f) => !!f)
                  .map((f) => (
                    <label key={f!.key} className={`block text-sm ${f!.kind === 'yesno' && f!.label.length > 50 ? 'sm:col-span-2' : ''}`}>
                      <span className="mb-1 block text-slate-700">{f!.label}</span>
                      {input(f!)}
                      {f!.help && <span className="mt-0.5 block text-xs text-slate-400">{f!.help}</span>}
                    </label>
                  ))}
              </div>
            </fieldset>
          ))}
          {Object.keys(data.custom).length > 0 && (
            <div>
              <p className="text-sm font-semibold text-slate-800">Answers you asked FreshJobs to remember</p>
              <ul className="mt-1 space-y-1 text-sm text-slate-600">
                {Object.entries(data.custom).map(([q, a]) => (
                  <li key={q} className="flex justify-between gap-2">
                    <span className="truncate">{q}</span>
                    <span className="flex items-center gap-2">
                      <b className="font-medium text-slate-800">{a.length > 40 ? a.slice(0, 40) + '…' : a}</b>
                      <button
                        onClick={() => api.rememberAnswer(q, '').then(() => queryClient.invalidateQueries({ queryKey: ['apply-answers'] }))}
                        className="text-xs text-rose-600"
                      >
                        Forget
                      </button>
                    </span>
                  </li>
                ))}
              </ul>
            </div>
          )}
          <div className="flex items-center gap-3">
            <button
              onClick={() => save.mutate(values)}
              disabled={save.isPending}
              className="rounded-xl bg-gradient-to-r from-brand-600 to-violet-600 px-4 py-2 text-sm font-semibold text-white"
            >
              {save.isPending ? 'Saving…' : 'Save my answers'}
            </button>
            {save.isError && <span className="text-sm text-rose-600">{(save.error as Error).message}</span>}
            {data.confirmed && !draft && <span className="text-sm text-emerald-700">✓ Saved</span>}
          </div>
        </div>
      )}
    </section>
  )
}

function ExtensionCard() {
  const queryClient = useQueryClient()
  const [open, setOpen] = useState(false)
  const [key, setKey] = useState('')
  const { data } = useQuery({ queryKey: ['apply-extension'], queryFn: api.extensionInfo })
  const used = !!data?.keys.some((k) => k.last_used_at)
  const [trial, setTrial] = useState<TrialSettings | null>(null)
  const t = trial ?? data?.trial
  const make = useMutation({
    mutationFn: () => api.newExtensionKey('Chrome'),
    onSuccess: (r) => {
      setKey(r.key)
      void queryClient.invalidateQueries({ queryKey: ['apply-extension'] })
    },
  })
  const saveTrial = useMutation({
    mutationFn: (x: TrialSettings) => api.saveTrial(x),
    onSuccess: () => {
      setTrial(null)
      void queryClient.invalidateQueries({ queryKey: ['apply-extension'] })
    },
  })
  return (
    <section className={`rounded-2xl p-4 shadow-sm ring-1 ${used ? 'bg-white ring-slate-200' : 'bg-gradient-to-r from-brand-50 to-violet-50 ring-brand-200'}`}>
      <div className="flex flex-wrap items-center gap-3">
        <span className="text-2xl" aria-hidden>🧩</span>
        <span className="min-w-[14rem] flex-1">
          <span className="block font-display text-base font-bold text-slate-900">
            FreshJobs browser extension <span className="ml-1 rounded-full bg-white px-2 py-0.5 text-xs font-semibold text-brand-700 ring-1 ring-brand-200">v{EXTENSION_VERSION}</span>
          </span>
          <span className="block text-sm text-slate-600">
            {used
              ? `Fills Greenhouse, Lever, Ashby, Workday and iCIMS forms in your own Chrome. If yours shows an older version in chrome://extensions, download it again, unzip it over the old folder and press reload.`
              : 'Fills Greenhouse, Lever, Ashby, Workday and iCIMS application forms for you, in Chrome or Edge on a computer, and attaches the resume tailored to the job. On Workday and iCIMS you sign in yourself and press Fill on each step. You check it and press Submit.'}
          </span>
        </span>
        <a href="/freshjobs-extension.zip" download className="rounded-xl bg-gradient-to-r from-brand-600 to-violet-600 px-4 py-2 text-sm font-semibold text-white shadow-sm hover:brightness-110">
          ⬇ Download
        </a>
        <button onClick={() => setOpen(!open)} className="rounded-xl px-3 py-2 text-sm font-medium text-brand-700 ring-1 ring-brand-200 hover:bg-white">
          {open ? 'Close' : 'How to set it up'}
        </button>
      </div>
      {open && (
        <div className="mt-4 space-y-4 text-sm text-slate-700">
          <ol className="list-decimal space-y-1 pl-5">
            <li>
              Download <a className="font-medium text-brand-700 underline" href="/freshjobs-extension.zip">the FreshJobs extension</a> and unzip it.
            </li>
            <li>
              In Chrome open <code className="rounded bg-slate-100 px-1">chrome://extensions</code>, switch on <b>Developer mode</b>, click <b>Load unpacked</b> and pick
              the unzipped folder.
            </li>
            <li>Make a key below and paste it into the extension's settings, with this site's address.</li>
            <li>
              Open a job from Apply today. The extension fills what it can, attaches the resume for that job and highlights what's left. <b>You press Submit.</b>
            </li>
          </ol>
          <div className="flex flex-wrap items-center gap-2">
            <button onClick={() => make.mutate()} disabled={make.isPending} className="rounded-xl bg-slate-800 px-3 py-1.5 font-semibold text-white">
              Make a key
            </button>
            {key && (
              <span className="flex items-center gap-2">
                <code className="max-w-xs truncate rounded bg-slate-100 px-2 py-1 text-xs">{key}</code>
                <button onClick={() => copy(key)} className="text-xs font-medium text-brand-700">
                  Copy
                </button>
                <span className="text-xs text-amber-700">Shown once. Keep it private.</span>
              </span>
            )}
          </div>
          {data && data.keys.length > 0 && (
            <ul className="space-y-1">
              {data.keys.map((k) => (
                <li key={k.id} className="flex items-center justify-between rounded-lg bg-slate-50 px-2 py-1">
                  <span>
                    {k.label} · made {new Date(k.created_at).toLocaleDateString()} · {k.last_used_at ? `last used ${new Date(k.last_used_at).toLocaleString()}` : 'not used yet'}
                  </span>
                  <button
                    onClick={() => api.deleteExtensionKey(k.id).then(() => queryClient.invalidateQueries({ queryKey: ['apply-extension'] }))}
                    className="text-xs text-rose-600"
                  >
                    Remove
                  </button>
                </li>
              ))}
            </ul>
          )}
          {t && data && (
            <div className="rounded-xl bg-violet-50 p-3">
              <p className="font-semibold text-violet-900">Hands-off trial</p>
              <p className="mt-1 text-violet-900/80">
                The extension opens your ready picks one at a time, fills them and presses Submit itself, but only when every required question is answered and no CAPTCHA
                or bot check shows. If one appears it stops and leaves the form to you; it never tries to get past one. Each result is logged, so after a week you can
                compare these with the applications you sent yourself. Some employers' sites may treat automated submissions as spam: keep the numbers small.
              </p>
              <div className="mt-2 flex flex-wrap items-center gap-4">
                <label className="flex items-center gap-2">
                  <input type="checkbox" checked={t.auto_submit} onChange={(e) => setTrial({ ...t, auto_submit: e.target.checked })} />
                  Let it press Submit
                </label>
                <label className="flex items-center gap-2">
                  At most
                  <input
                    type="number"
                    min={1}
                    max={data.trial_max_per_day}
                    value={t.per_day}
                    onChange={(e) => setTrial({ ...t, per_day: Math.max(1, Math.min(data.trial_max_per_day, Number(e.target.value) || 1)) })}
                    className="w-16 rounded border border-slate-300 px-1"
                  />
                  a day
                </label>
                <label className="flex items-center gap-2">
                  Wait
                  <input
                    type="number"
                    min={30}
                    max={1800}
                    value={t.gap_seconds}
                    onChange={(e) => setTrial({ ...t, gap_seconds: Math.max(30, Math.min(1800, Number(e.target.value) || 90)) })}
                    className="w-20 rounded border border-slate-300 px-1"
                  />
                  seconds between
                </label>
                <button onClick={() => saveTrial.mutate(t)} disabled={!trial || saveTrial.isPending} className="rounded-lg bg-violet-700 px-3 py-1 font-semibold text-white disabled:opacity-40">
                  Save
                </button>
              </div>
              <p className="mt-1 text-xs text-violet-900/70">Sent by the trial today: {data.auto_submitted_today}</p>
            </div>
          )}
        </div>
      )}
    </section>
  )
}

export default function ApplyToday() {
  const queryClient = useQueryClient()
  const { data, isLoading, error } = useQuery({
    queryKey: ['apply-today'],
    queryFn: api.applyToday,
    refetchInterval: (q) => (q.state.data?.progress?.running ? 3000 : false),
  })
  const prepare = useMutation({
    mutationFn: api.applyPrepare,
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['apply-today'] }),
  })
  const running = !!data?.progress?.running
  useEffect(() => {
    if (!running) void queryClient.invalidateQueries({ queryKey: ['applications'] })
  }, [running, queryClient])
  const picks = data?.picks ?? []
  const open = picks.filter((p) => p.status !== 'applied' && p.status !== 'skipped')
  const unprepared = picks.filter((p) => p.status === 'new' || p.status === 'failed').length
  return (
    <div className="space-y-5">
      <PageHeader icon="🎯" title="Apply today">
        A few of your best fresh matches, each with a tailored resume, a cover letter and the form's questions answered. Quality over volume: one strong application
        per employer.
      </PageHeader>
      <ExtensionCard />
      {isLoading && <p className="py-10 text-center text-sm text-slate-400">Picking today's jobs…</p>}
      {error && <p className="text-sm text-rose-600">{(error as Error).message}</p>}
      {data && !data.has_resume && (
        <p className="rounded-2xl bg-white p-6 text-center text-slate-600 shadow-sm ring-1 ring-slate-200">
          Upload your resume in My profile first: the picks are your best matches, and the preparation tailors it.
        </p>
      )}
      {data && data.has_resume && (
        <>
          <div className="flex flex-wrap items-center gap-3 rounded-2xl bg-white p-4 shadow-sm ring-1 ring-slate-200">
            <p className="text-sm text-slate-700">
              <b className="font-display text-lg text-slate-900">{open.length}</b> to go today · {picks.filter((p) => p.status === 'ready').length} prepared ·{' '}
              {data.applied_this_week} applied this week
            </p>
            <button
              onClick={() => prepare.mutate()}
              disabled={running || prepare.isPending || unprepared === 0 || data.preps_left === 0}
              className="ml-auto rounded-xl bg-gradient-to-r from-brand-600 to-violet-600 px-4 py-2 text-sm font-semibold text-white disabled:opacity-40"
            >
              {running ? `Preparing… (${data.progress?.done ?? 0} done)` : unprepared ? `✨ Prepare ${unprepared}` : open.length ? 'All prepared' : 'Nothing to prepare'}
            </button>
            <p className="w-full text-xs text-slate-500">
              Preparing takes about half a minute a job on the free AI service ({data.preps_left} left today). You can leave this page meanwhile.
              {data.progress?.error && <span className="ml-1 text-amber-700">{data.progress.error}</span>}
              {prepare.isError && <span className="ml-1 text-rose-600">{(prepare.error as Error).message}</span>}
            </p>
          </div>
          {(!data.answers_confirmed || data.answers_missing.length > 0) && (
            <p className="rounded-xl bg-amber-50 p-3 text-sm text-amber-900">
              📝 Check and save your application answers once (below){data.answers_missing.length > 0 && `: still missing ${data.answers_missing.join(', ')}`}.
            </p>
          )}
          <AnswersCard startOpen={!data.answers_confirmed} />
          {picks.length === 0 ? (
            <p className="rounded-2xl bg-white p-6 text-center text-slate-600 shadow-sm ring-1 ring-slate-200">
              No new matches pass today's checks (fresh, your level, sponsors or doesn't rule it out, not a staffing firm). Add jobs yourself from the job panel's
              “Add to Apply today”.
            </p>
          ) : (
            <div className="space-y-3">
              {[...open, ...picks.filter((p) => !open.includes(p))].map((p) => (
                <PickCard key={p.id} pick={p} />
              ))}
            </div>
          )}
          <p className="text-xs text-slate-400">
            How picks are chosen: your For-you roles, posted in the last 2 days (a week if there are too few), a match of 60+, at most 2 years over your experience, no
            senior roles under 5 years, no jobs ruling out sponsorship when you need it, no staffing firms or mass-posted ads, and one job per employer a week.
          </p>
        </>
      )}
    </div>
  )
}
