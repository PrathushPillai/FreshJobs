import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { type ReactNode, useState } from 'react'
import { api, type LivePosts, type OutreachDrafts, type OutreachLink } from '../api'

// In the order the outreach research ranks them (2026-12-15): referrals turn into interviews ~13x as often as plain
// applications (Ashby, 38M applications); a shared school or past employer raises replies ~27-45% (LinkedIn data);
// 2nd-degree ties gave the most job moves in LinkedIn's 20M-user experiment.
const GROUPS: { kind: OutreachLink['kind']; title: string; hint: string }[] = [
  { kind: 'alumni', title: 'People from your school', hint: 'The likeliest to answer and to refer you: open with the school.' },
  { kind: 'past', title: 'People from your past employers', hint: 'A shared employer raises replies too.' },
  { kind: 'network', title: 'Friends of friends', hint: '2nd-degree connections: ask your shared contact for an intro, or mention them.' },
  { kind: 'manager', title: 'The hiring manager', hint: 'Write about the team\'s work, not "a job".' },
  { kind: 'posts', title: 'Hiring posts', hint: 'They invited messages: reply to the post.' },
  { kind: 'recruiter', title: 'Recruiters', hint: 'Best for process and timing questions.' },
]

const PLAYBOOK = [
  'Ask for a referral before you apply: once you\'ve applied, Greenhouse and Workday often won\'t credit a referral.',
  'Write to one or two people per company. No reply in 3 business days? Try the next person.',
  'Follow up once or twice, about a week apart, then stop. Most LinkedIn replies come within a week.',
  'Send on a weekday morning, their time zone. Keep it short and end with an easy question.',
  'A free LinkedIn account allows about 5 notes a month of up to 200 characters: save them for the best people.',
  'Don\'t raise visa sponsorship in a first message; build the contact first (career-centre advice).',
]

function CopyBox({ label, text, limit }: { label: string; text: string; limit?: number }) {
  const [copied, setCopied] = useState(false)
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text)
      setCopied(true)
      setTimeout(() => setCopied(false), 2000)
    } catch {
      /* the text is selectable anyway */
    }
  }
  return (
    <div className="rounded-2xl bg-white ring-1 ring-slate-200">
      <div className="flex items-center justify-between gap-2 border-b border-slate-100 px-4 py-2">
        <p className="text-sm font-semibold text-slate-800">{label}</p>
        <span className="flex items-center gap-2">
          {limit && <span className={`text-xs ${text.length > limit ? 'text-rose-600' : 'text-slate-400'}`}>{text.length}/{limit}</span>}
          <button onClick={copy} className="rounded-full bg-brand-50 px-3 py-1 text-xs font-bold text-brand-700 ring-1 ring-brand-200 hover:bg-brand-100">
            {copied ? '✓ Copied' : 'Copy'}
          </button>
        </span>
      </div>
      <p className="select-all whitespace-pre-wrap px-4 py-3 text-sm leading-relaxed text-slate-700">{text}</p>
    </div>
  )
}

function Drafts({ d }: { d: OutreachDrafts }) {
  return (
    <div className="space-y-3">
      {d.email && <CopyBox label={`✉️ Cold email · subject: ${d.email.subject}`} text={`${d.email.body}`} />}
      {d.linkedin_note && <CopyBox label="💬 LinkedIn connection note" text={d.linkedin_note} limit={200} />}
      {d.referral && <CopyBox label="🙋 Asking for a referral (send with your resume)" text={d.referral} />}
      {d.follow_up && <CopyBox label="⏰ Follow-up, a week later" text={d.follow_up} />}
      {d.rejected.length > 0 && (
        <p className="rounded-xl bg-amber-50 px-3 py-2 text-xs text-amber-800 ring-1 ring-amber-200">
          {d.rejected.length === 1 ? 'One draft was' : `${d.rejected.length} drafts were`} thrown out because the AI claimed things your
          resume doesn't say ({d.rejected.flatMap((r) => r.problems).slice(0, 3).join('; ')}). Try again for a new set.
        </p>
      )}
      {d.steering_lines > 0 && (
        <p className="text-xs text-slate-500">This posting had {d.steering_lines} line{d.steering_lines === 1 ? '' : 's'} addressed to an AI; they were left out.</p>
      )}
      <p className="text-xs text-slate-500">
        Replace <b>[Name]</b>, read it once, and make it sound like you. FreshJobs never sends anything for you. Every draft was checked
        against your resume: no skill, number or title it doesn't state.
      </p>
    </div>
  )
}

function ago(iso: string) {
  const h = Math.max(0, (Date.now() - new Date(iso).getTime()) / 3.6e6)
  return h < 1 ? 'just now' : h < 24 ? `${Math.round(h)} h ago` : `${Math.round(h / 24)} d ago`
}

/** People posting about this job where FreshJobs may read them: the Hacker News poster and Bluesky posts. */
function LiveNow({ d }: { d: LivePosts | undefined }) {
  if (!d) return <div className="skeleton h-16" />
  if (!d.hn && !d.team && !d.bluesky.length) {
    return (
      <p className="text-xs text-slate-500">
        No one is posting about it on Bluesky right now. Use the LinkedIn "Hiring posts" links above: they open LinkedIn's own live search.
      </p>
    )
  }
  return (
    <div className="space-y-2">
      {d.team && (
        <div className="rounded-2xl bg-amber-50 p-3 ring-1 ring-amber-200">
          <p className="text-sm font-semibold text-slate-800">
            🚀 A Y Combinator startup: write to the people who hire
            {d.team.company_url && (
              <a href={d.team.company_url} target="_blank" rel="noreferrer" className="ml-2 text-xs font-normal text-sky-700 hover:underline">YC page ↗</a>
            )}
          </p>
          <ul className="mt-1 space-y-1 text-sm text-slate-700">
            {d.team.hiring_manager && (
              <li>
                <b>{d.team.hiring_manager.name}</b> · hiring manager for this job{' '}
                <a href={d.team.hiring_manager.search} target="_blank" rel="noreferrer" className="text-xs text-sky-700 hover:underline">find on LinkedIn ↗</a>
              </li>
            )}
            {d.team.founders.map((f) => (
              <li key={f.name}>
                <b>{f.name}</b> · {f.role}
                {f.linkedin && <a href={f.linkedin} target="_blank" rel="noreferrer" className="ml-2 text-xs text-sky-700 hover:underline">LinkedIn ↗</a>}
                {f.twitter && <a href={f.twitter} target="_blank" rel="noreferrer" className="ml-2 text-xs text-sky-700 hover:underline">X ↗</a>}
              </li>
            ))}
          </ul>
          <p className="mt-1 text-xs text-slate-600">At a small startup the founders usually read every message. Be brief and specific about their product.</p>
        </div>
      )}
      {d.hn && (
        <div className="rounded-2xl bg-orange-50 p-3 ring-1 ring-orange-200">
          <p className="text-sm font-semibold text-slate-800">
            🧡 Posted on Hacker News by{' '}
            {d.hn.handle && d.hn.profile_url ? (
              <a href={d.hn.profile_url} target="_blank" rel="noreferrer" className="text-sky-700 hover:underline">{d.hn.handle} ↗</a>
            ) : (
              'the person hiring'
            )}
          </p>
          <p className="mt-1 text-xs text-slate-600">
            The person who wrote this post is usually the founder or engineer hiring.{' '}
            {d.hn.emails.length > 0 ? (
              <>Write to them directly: {d.hn.emails.map((e, i) => (
                <span key={e}>{i > 0 && ', '}<a href={`mailto:${e}`} className="font-semibold text-sky-700 hover:underline">{e}</a></span>
              ))}.</>
            ) : (
              <>Reply on the thread or use the contact in their post.</>
            )}{' '}
            <a href={d.hn.comment_url} target="_blank" rel="noreferrer" className="text-sky-700 hover:underline">Open the post ↗</a>
          </p>
        </div>
      )}
      {d.bluesky.map((p) => (
        <div key={p.url} className="rounded-2xl bg-sky-50 p-3 ring-1 ring-sky-200">
          <p className="text-sm text-slate-800">
            🦋 <a href={p.profile_url} target="_blank" rel="noreferrer" className="font-semibold text-sky-700 hover:underline">{p.author}</a>
            <span className="text-xs text-slate-500"> · {ago(p.at)}{p.role_match ? ' · names this role' : ''}</span>
          </p>
          <p className="mt-1 line-clamp-3 whitespace-pre-wrap text-xs text-slate-700">{p.text}</p>
          <a href={p.url} target="_blank" rel="noreferrer" className="mt-1 inline-block text-xs font-semibold text-sky-700 hover:underline">Reply on Bluesky ↗</a>
        </div>
      ))}
    </div>
  )
}

/** The job panel's "Reach out" tab: who to contact, AI drafts from the resume, and "I reached out" for the tracker. */
export function OutreachPanel({ jobId, emailLookup }: { jobId: number; emailLookup: ReactNode }) {
  const queryClient = useQueryClient()
  const info = useQuery({ queryKey: ['outreach', jobId], queryFn: () => api.outreach(jobId) })
  const live = useQuery({ queryKey: ['outreach-live', jobId], queryFn: () => api.livePosts(jobId), staleTime: 10 * 60 * 1000 })
  const drafts = useMutation({
    mutationFn: () => api.outreachDrafts(jobId),
    onSuccess: (r) => queryClient.setQueryData(['outreach', jobId], (old: typeof info.data) => (old ? { ...old, drafts: r.drafts, drafts_left: r.drafts_left } : old)),
  })
  const [how, setHow] = useState('LinkedIn')
  const [who, setWho] = useState('')
  const reached = useMutation({
    mutationFn: () => api.reachedOut(jobId, how, who),
    onSuccess: (r) => {
      queryClient.setQueryData(['outreach', jobId], (old: typeof info.data) => (old ? { ...old, reached_out_on: r.reached_out_on, follow_up_on: r.follow_up_on } : old))
      queryClient.invalidateQueries({ queryKey: ['applications'] })
      queryClient.invalidateQueries({ queryKey: ['job', jobId] })
    },
  })
  const d = info.data
  if (info.isError) {
    return (
      <div className="rounded-2xl bg-rose-50 p-4 text-sm text-rose-800 ring-1 ring-rose-200">
        Couldn't load this tab: {(info.error as Error).message}{' '}
        <button onClick={() => void info.refetch()} className="font-semibold underline">Try again</button>
      </div>
    )
  }
  if (!d) return <div className="skeleton h-40" />
  const day = (iso: string) => new Date(`${iso}T12:00:00`).toLocaleDateString(undefined, { month: 'short', day: 'numeric' })

  return (
    <div className="space-y-6">
      <section className="space-y-3">
        <div>
          <h3 className="font-display font-bold text-slate-900">1 · Who to contact</h3>
          <p className="text-xs text-slate-500">These open LinkedIn or Google searches in a new tab (sign in to LinkedIn to see profiles). FreshJobs never reads LinkedIn.</p>
        </div>
        <div className="grid gap-3 sm:grid-cols-2">
          {GROUPS.map((g) => {
            const links = d.links.filter((l) => l.kind === g.kind)
            if (!links.length) return null
            return (
              <div key={g.kind} className="rounded-2xl bg-slate-50 p-3 ring-1 ring-slate-200/70">
                <p className="text-sm font-semibold text-slate-800">{g.title}</p>
                <p className="mb-2 text-[11px] text-slate-500">{g.hint}</p>
                <ul className="space-y-1 text-sm">
                  {links.map((l) => (
                    <li key={l.url}>
                      <a href={l.url} target="_blank" rel="noreferrer" className="text-sky-700 hover:underline">{l.label} ↗</a>
                    </li>
                  ))}
                </ul>
              </div>
            )
          })}
        </div>
        <div className="space-y-2">
          <p className="text-sm font-semibold text-slate-800">People posting about it now</p>
          {live.isError ? <p className="text-xs text-slate-500">Couldn't look for posts right now. Try again later.</p> : <LiveNow d={live.data} />}
        </div>
        <details className="rounded-2xl bg-brand-50/60 p-3 ring-1 ring-brand-100">
          <summary className="cursor-pointer text-sm font-semibold text-brand-800">How to get the most out of it</summary>
          <ul className="mt-2 list-disc space-y-1 pl-5 text-xs text-slate-700">
            {PLAYBOOK.map((t) => <li key={t}>{t}</li>)}
          </ul>
        </details>
        {!d.school && d.has_resume && (
          <p className="text-xs text-slate-500">Add your school to your resume's education section and alumni searches show up here too.</p>
        )}
        {emailLookup}
      </section>

      <section className="space-y-3">
        <div>
          <h3 className="font-display font-bold text-slate-900">2 · What to write</h3>
          <p className="text-xs text-slate-500">A cold email, a LinkedIn note, a referral ask and a follow-up, written by AI from your resume and this posting.</p>
        </div>
        {!d.has_resume ? (
          <p className="rounded-xl bg-slate-50 px-4 py-3 text-sm text-slate-600 ring-1 ring-slate-100">Upload your resume in My profile to get drafts written from it.</p>
        ) : !d.described ? (
          <p className="rounded-xl bg-slate-50 px-4 py-3 text-sm text-slate-600 ring-1 ring-slate-100">This job's description hasn't loaded yet. Open The job tab first.</p>
        ) : (
          <>
            {d.drafts && <Drafts d={d.drafts} />}
            <button
              onClick={() => drafts.mutate()}
              disabled={drafts.isPending || d.drafts_left === 0}
              className="rounded-full bg-gradient-to-r from-brand-600 to-violet-600 px-5 py-2.5 text-sm font-bold text-white shadow-sm hover:brightness-110 disabled:opacity-50"
            >
              {drafts.isPending ? 'Writing… (up to a minute)' : d.drafts ? '↻ Write a new set' : '✨ Write my messages'}
            </button>
            {d.drafts_left !== null && <span className="ml-3 text-xs text-slate-500">{d.drafts_left} left today</span>}
            {drafts.isError && <p className="text-sm text-rose-700">{(drafts.error as Error).message}</p>}
          </>
        )}
      </section>

      <section className="space-y-3">
        <div>
          <h3 className="font-display font-bold text-slate-900">3 · Keep track</h3>
          <p className="text-xs text-slate-500">Most replies come after a polite nudge. Mark it and we'll email you a reminder in a week.</p>
        </div>
        {d.reached_out_on && (
          <p className="rounded-xl bg-emerald-50 px-3 py-2 text-sm text-emerald-800 ring-1 ring-emerald-200">
            ✓ You reached out on {day(d.reached_out_on)}{d.follow_up_on ? ` · follow up on ${day(d.follow_up_on)}` : ''}. It's in your Tracker.
          </p>
        )}
        <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
          <select value={how} onChange={(e) => setHow(e.target.value)} className="rounded-xl border border-slate-300 px-3 py-2 text-sm">
            <option>LinkedIn</option>
            <option>email</option>
            <option>referral ask</option>
          </select>
          <input value={who} onChange={(e) => setWho(e.target.value)} placeholder="Who (optional)" maxLength={200}
            className="min-w-0 flex-1 rounded-xl border border-slate-300 px-3 py-2 text-sm" />
          <button onClick={() => reached.mutate()} disabled={reached.isPending}
            className="rounded-full bg-slate-900 px-5 py-2 text-sm font-bold text-white hover:bg-slate-800 disabled:opacity-50">
            {d.reached_out_on ? 'I reached out again' : 'I reached out'}
          </button>
        </div>
        {reached.isError && <p className="text-sm text-rose-700">{(reached.error as Error).message}</p>}
      </section>
    </div>
  )
}
