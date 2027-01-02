import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { type ReactNode, useEffect, useState } from 'react'
import { api, formatDateTime, type Freshness, type H1BHistory, type JobDetail as JobDetailType, type MatchDetail, money, type PayLevels, LEVEL_NAMES, postedText, payVsH1b, SOURCE_LABELS, SOURCE_LINKS, statedPay, timeAgo, WINDOW_HINT } from '../api'
import { ApplyByBadge, Badge, CapExemptBadge, CompanyAvatar, EmployerKindBadge, EmployerNoSponsorBadge, ListingFlagBadge, MatchRing, MomentumBadge, RemoveJobButton, RepeatBadge, SponsorBadge, SponsorLikelyBadge, OpenLongBadge, StaleBadge, UnseenBadge, TrackControl, VisaSignalBadges, WageLevelBadge, PayLevelBadge } from './ui'
import { CompanyReport } from './CompanyReport'
import { noteApplyClick } from '../applyWatch'
import { OutreachPanel } from './Outreach'
import { TailorPanel } from './ResumeAts'
import { toast } from '../toast'

/** Apply a Hunter.io pattern like "{first}.{last}" to a name. */
function guessEmail(pattern: string, domain: string, name: string): string | null {
  const parts = name.toLowerCase().match(/[a-z]+/g) ?? []
  const first = parts[0]
  if (!first) return null
  const last = parts.length > 1 ? parts[parts.length - 1] : ''
  const local = pattern
    .split('{first}').join(first)
    .split('{last}').join(last)
    .split('{f}').join(first.slice(0, 1))
    .split('{l}').join(last.slice(0, 1))
  return local.includes('{') ? null : `${local}@${domain}`
}

function Recruiters({ jobId, emailOnly = false }: { jobId: number; emailOnly?: boolean }) {
  const queryClient = useQueryClient()
  const [lookup, setLookup] = useState(false)
  const [name, setName] = useState('')
  const info = useQuery({ queryKey: ['recruiters', jobId, lookup], queryFn: () => api.recruiters(jobId, lookup) })
  const d = info.data
  const h = d?.hunter
  // The server-setup note (an API key in .env) is for the admin only (browser walkthrough, 2026-12-13).
  const isAdmin = (queryClient.getQueryData(['me']) as { is_admin?: boolean } | null | undefined)?.is_admin === true
  const guessed = h?.pattern && h.domain && name ? guessEmail(h.pattern, h.domain, name) : null

  return (
    <section className="space-y-3 rounded-2xl p-5 ring-1 ring-slate-200">
      <h3 className="font-display font-bold text-slate-900">{emailOnly ? '📧 Their email address' : '🤝 Find the recruiter'}</h3>
      {emailOnly && <p className="text-xs text-slate-500">Found someone? Hunter.io knows many companies' email format, so you can write to them directly.</p>}
      {!emailOnly && <p className="text-xs text-slate-500">These links open LinkedIn or Google searches in a new tab. Sign in to LinkedIn to see full profiles.</p>}
      {!emailOnly && <ul className="space-y-1 text-sm">
        {d?.links.map((l) => (
          <li key={l.url}>
            <a href={l.url} target="_blank" rel="noreferrer" className="text-sky-700 hover:underline">
              {l.label} ↗
            </a>
          </li>
        ))}
      </ul>}

      <div className={emailOnly ? '' : 'border-t border-slate-100 pt-3'}>
        {!d?.hunter_configured && !h && isAdmin && (
          <p className="text-xs text-slate-500">
            For email lookup, get a free key at hunter.io (25 searches a month), add <code>HUNTER_API_KEY=…</code> to <code>.env</code>, and restart the backend.
          </p>
        )}
        {d?.hunter_configured && !lookup && (
          <button onClick={() => setLookup(true)} className="rounded-md bg-slate-900 px-3 py-1.5 text-xs font-medium text-white">
            Look up {d.company} recruiter emails (Hunter.io)
          </button>
        )}
        {lookup && info.isFetching && <p className="text-sm text-slate-500">Looking up…</p>}
        {h?.error && <p className="text-sm text-red-600">{h.error}</p>}
        {h && !h.error && (
          <div className="space-y-2 text-sm">
            <p className="text-slate-600">
              {h.domain ? (
                <>
                  Domain <b>{h.domain}</b>
                  {h.pattern ? (
                    <>
                      {' '}· email format <code>{h.pattern}@{h.domain}</code>
                    </>
                  ) : (
                    ' · email format unknown'
                  )}
                </>
              ) : (
                'Hunter.io found no domain for this company.'
              )}
              {h.cached && <span className="text-xs text-slate-400"> (cached)</span>}
            </p>
            {h.contacts && h.contacts.length > 0 ? (
              <ul className="divide-y divide-slate-100 rounded-md border border-slate-200">
                {h.contacts.map((c) => (
                  <li key={c.email} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2">
                    <div>
                      <div className="font-medium">{c.name ?? c.email}</div>
                      <div className="text-xs text-slate-500">{c.position ?? c.department ?? '—'}</div>
                    </div>
                    <div className="flex items-center gap-2 text-xs">
                      <a href={`mailto:${c.email}`} className="text-sky-700 hover:underline">
                        {c.email}
                      </a>
                      {c.confidence !== null && <span className="text-slate-400">{c.confidence}%</span>}
                      {c.linkedin && (
                        <a href={c.linkedin} target="_blank" rel="noreferrer" className="text-sky-700 hover:underline">
                          LinkedIn ↗
                        </a>
                      )}
                    </div>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="text-xs text-slate-500">No published contacts. Find the recruiter on LinkedIn above, then use the email format below.</p>
            )}
            {h.pattern && h.domain && (
              <label className="block text-xs text-slate-600">
                Found a recruiter on LinkedIn? Type their name to get their likely email:
                <input value={name} onChange={(e) => setName(e.target.value)} placeholder="Jane Doe" className="mt-1 block w-full rounded-md border border-slate-300 px-2 py-1 text-sm" />
                {guessed && (
                  <span className="mt-1 block">
                    Likely email: <b className="select-all">{guessed}</b> <span className="text-slate-400">(a guess, so verify it before sending)</span>
                  </span>
                )}
              </label>
            )}
            <button
              onClick={() => api.recruiters(jobId, true, true).then((r) => queryClient.setQueryData(['recruiters', jobId, true], r))}
              className="text-xs text-slate-500 hover:underline"
            >
              Refresh lookup
            </button>
          </div>
        )}
      </div>
    </section>
  )
}

/** The job's full details: header, apply/track actions, facts, recruiter finder and description. */
/** On a job hidden as non-IT (shown with "Show non-IT jobs"): say so, and let the user say it's IT. */
function NotItNote({ id }: { id: number }) {
  const queryClient = useQueryClient()
  const mark = useMutation({
    mutationFn: () => api.markIt(id),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['job', id] })
      queryClient.invalidateQueries({ queryKey: ['jobs'] })
    },
  })
  return (
    <div className="mt-3 flex flex-wrap items-center gap-2 rounded-xl bg-amber-50 px-3 py-2 text-sm text-amber-800 ring-1 ring-amber-200">
      <span>This job is hidden from the feed as not an IT job.</span>
      <button
        type="button"
        disabled={mark.isPending || mark.isSuccess}
        onClick={() => mark.mutate()}
        className="rounded-full bg-white px-3 py-1 text-xs font-semibold text-amber-800 ring-1 ring-amber-300 transition hover:bg-amber-100 disabled:opacity-60"
      >
        {mark.isSuccess ? '✓ Thanks, it will show in the feed' : mark.isPending ? 'Saving…' : 'This is an IT job'}
      </button>
      {mark.isError && <span className="text-rose-700">Couldn't save; try again.</span>}
    </div>
  )
}

export function JobDetailContent({ id, inDrawer = false }: { id: number; inDrawer?: boolean }) {
  const job = useQuery({
    queryKey: ['job', id],
    queryFn: () => api.job(id),
    retry: (n, e) => n < 2 && !/not found|404/i.test(e instanceof Error ? e.message : ''),  // a deleted job: say so at once
  })
  const [tab, setTab] = useState<Tab>('job')
  const [tabFor, setTabFor] = useState(id)
  if (tabFor !== id) {
    setTabFor(id)
    setTab('job')
  }
  const j = job.data
  // Before you spend time on it: open its apply page and see if it's still up (once per 6 h per job).
  const recentlyChecked = !!j?.checked_at && Date.now() - new Date(j.checked_at).getTime() < 6 * 3600_000
  const check = useQuery({
    queryKey: ['verify', id],
    queryFn: () => api.verify(id),
    enabled: !!j && !j.closed_at && !recentlyChecked,
    staleTime: Infinity,
  })
  const closedNow = check.data?.open === false
  // Saved without a description (older Workday jobs, list stubs, blank Lever postings): fetch it now.
  const queryClient = useQueryClient()
  // A check that finds the job gone closes it: reload the lists so it leaves the feed now, not on the next refresh.
  useEffect(() => {
    if (closedNow) {
      queryClient.invalidateQueries({ queryKey: ['jobs'] })
      queryClient.invalidateQueries({ queryKey: ['top-matches'] })
    }
  }, [closedNow, queryClient])
  const needsDescription = !!j && (j.description ?? '').trim().length < 100
  const describe = useQuery({
    queryKey: ['describe', id],
    queryFn: async () => {
      const got = await api.describe(id)
      if (got.description) {
        queryClient.setQueryData(['job', id], (old: JobDetailType | undefined) => (old ? { ...old, description: got.description! } : old))
        void queryClient.invalidateQueries({ queryKey: ['outreach', id] })  // its "description hasn't loaded" note
      }
      return got
    },
    enabled: needsDescription,
    staleTime: Infinity,
  })
  // When it went live: the company's own time, or when we caught it if the company only gives a date.
  const listed = j?.listed_at ?? j?.posted_at ?? null
  if (job.isLoading) {
    return (
      <div className="space-y-4">
        <div className="flex gap-4">
          <div className="skeleton h-16 w-16 rounded-2xl" />
          <div className="flex-1 space-y-2">
            <div className="skeleton h-6 w-3/4" />
            <div className="skeleton h-4 w-1/2" />
          </div>
        </div>
        <div className="grid grid-cols-2 gap-3">
          {[0, 1, 2, 3].map((i) => <div key={i} className="skeleton h-24 rounded-2xl" />)}
        </div>
      </div>
    )
  }
  if (!j) {
    // A link to a job since deleted, a 404, or the server busy: say so rather than an empty panel.
    const gone = job.error instanceof Error && /not found|404/i.test(job.error.message)
    return (
      <div className={`rounded-2xl bg-slate-50 p-6 text-center text-sm text-slate-600 ring-1 ring-slate-200 ${inDrawer ? "mt-12" : ""}`}>
        <p className="font-semibold text-slate-800">{gone ? 'This job is no longer here.' : "Couldn't load this job."}</p>
        <p className="mt-1">{gone ? 'It was closed and removed. Pick another job from the list.' : (job.error as Error | null)?.message ?? 'Try again in a moment.'}</p>
        {!gone && (
          <button onClick={() => void job.refetch()} className="mt-3 rounded-full bg-brand-600 px-4 py-1.5 font-semibold text-white hover:bg-brand-700">
            Try again
          </button>
        )}
      </div>
    )
  }
  const closed = !!j.closed_at || closedNow
  const role = j.h1b_roles?.match
  const vsH1b = payVsH1b(j, role)
  const sponsorText = { likely: 'Likely sponsors', possible: 'May sponsor', unlikely: 'No sponsor record', ruled_out: 'Rules it out' }[j.sponsor_likely] ?? '—'
  const sponsorTone = j.sponsor_likely === 'likely' ? 'text-emerald-700' : j.sponsor_likely === 'possible' ? 'text-teal-700' : j.sponsor_likely === 'ruled_out' ? 'text-rose-700' : 'text-slate-500'
  const expText = j.min_years != null ? `${j.min_years}+ years` : j.exp_level && j.exp_level !== 'unknown' ? j.exp_level.replace('_', ' ').replace(/^./, (c) => c.toUpperCase()) : 'Not stated'
  // Things to know before applying: shown together, only when they apply.
  const headsUp = (
    <>
      <ListingFlagBadge flag={j.listing_flag} />
      <EmployerKindBadge kind={j.employer_kind} />
      <EmployerNoSponsorBadge s={j.employer_no_sponsor} company={j.company} />
      <StaleBadge on={j.freshness?.verdict === 'stale'} />
      <OpenLongBadge job={j} stale={j.freshness?.verdict === 'stale'} />
      {/* Not beside "Apply page is up": the page answering beats the board's listing (walkthrough 2026-12-13). */}
      {!(check.data?.open || recentlyChecked) && <UnseenBadge days={j.unseen_days} />}
      <ApplyByBadge date={j.valid_through} closed={!!j.closed_at} />
      <RepeatBadge job={j} />
    </>
  )
  const tabs: { key: Tab; label: string }[] = [
    { key: 'job', label: 'The job' },
    { key: 'visa', label: 'Visa' },
    { key: 'fit', label: j.match ? `Your fit · ${Math.round(j.match.score)}` : 'Your fit' },
    { key: 'reach', label: 'Reach out' },
    { key: 'company', label: 'Company' },
  ]
  return (
    <div className="animate-rise space-y-5">
      <div className="-mx-6 -mt-6 rounded-t-3xl border-b border-slate-100 bg-gradient-to-br from-brand-50 via-white to-emerald-50/60 px-6 pb-5 pt-6">
        {/* In the phone drawer, leave room on the right for its Close button. */}
        <div className={`flex items-start gap-4 ${inDrawer ? 'pr-20' : ''}`}>
          <CompanyAvatar key={j.logo_domain ?? j.company} name={j.company} domain={j.logo_domain} size="lg" />
          <div className="min-w-0">
            <h2 className="font-display text-2xl font-extrabold leading-tight tracking-tight text-slate-900">{j.title}</h2>
            <p className="mt-1 text-sm text-slate-600">
              <span className="font-semibold text-slate-800">{j.company}</span> · {j.location || 'Location not listed'}
              {j.remote && <span className="ml-1.5 rounded-full bg-violet-50 px-2 text-[11px] font-semibold text-violet-700 ring-1 ring-inset ring-violet-200">Remote</span>}
            </p>
            <p className="mt-0.5 text-xs text-slate-500">
              {listed ? <span title={j.listed_until ? WINDOW_HINT : undefined}>Posted {postedText(listed, j.listed_until)}</span> : 'Posting date not given'}
              {!j.baseline && ` · found by us ${timeAgo(j.first_seen_at)}`}
            </p>
          </div>
        </div>
        <div className="mt-4 flex flex-wrap items-center gap-2">
          <a
            href={j.url}
            target="_blank"
            rel="noreferrer"
            onClick={() => noteApplyClick(j)}
            className="rounded-full bg-gradient-to-r from-brand-600 via-violet-600 to-fuchsia-600 px-6 py-2.5 text-sm font-bold text-white shadow-lg shadow-brand-600/30 transition hover:-translate-y-px hover:brightness-110"
          >
            Apply on company site ↗
          </a>
          <TrackControl job={j} />
          <FollowButton jobId={j.id} company={j.company} />
          <RemoveJobButton job={j} />
        </div>
        {j.removed && <RemovedNote job={j} />}
        {closed ? (
          <p className="mt-3 rounded-xl bg-rose-50 px-3 py-2 text-sm text-rose-700 ring-1 ring-rose-200">
            This job has closed{check.data?.detail ? ` (${check.data.detail})` : ''}. It's hidden from the feed now.
          </p>
        ) : (
          <p className="mt-3 flex items-center gap-1.5 text-xs text-slate-500">
            {check.isFetching ? (
              <><span className="h-3 w-3 animate-spin rounded-full border-2 border-slate-200 border-t-brand-600" /> Checking the apply page…</>
            ) : check.data?.open || recentlyChecked ? (
              <><span className="h-2 w-2 rounded-full bg-emerald-500" /> Apply page is up (checked {timeAgo(check.data?.checked_at ?? j.checked_at!)})</>
            ) : (
              'Couldn’t confirm the apply page is up; it may still be open.'
            )}
          </p>
        )}
      </div>

      {/* At a glance: the four things most people decide on. */}
      <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-4">
        <Glance label="Sponsorship" value={<span className={sponsorText === '—' ? '' : sponsorTone}>{sponsorText}</span>}
          sub={j.no_sponsor ? 'the posting rules it out' : j.sponsors_text ? 'the posting says so'
            : j.h1b_filings ? `${j.h1b_filings.toLocaleString()} H-1B filings` : j.everify === 'yes' ? 'E-Verify enrolled, no H-1B record' : 'no H-1B filings found'} />
        <Glance label="Experience" value={expText} sub={j.seniority && j.seniority !== 'unknown' ? `${j.seniority} level` : 'from the posting'} />
        {statedPay(j)
          ? <Glance label="Pay" value={statedPay(j)}
              sub={vsH1b ? <span className={vsH1b.tone === 'low' ? 'text-amber-700' : vsH1b.tone === 'high' ? 'text-emerald-700' : ''}>{vsH1b.text}</span>
                : j.pay_source === 'ats' ? 'from the posting' : 'stated in the description'} />
          : <Glance label="Typical pay" value={role?.median_wage ? money(role.median_wage) : '—'} sub={role?.median_wage ? 'H-1B median, this role' : 'no pay stated, no H-1B wages'} />}
        <Glance label="Your match" value={j.match ? <span className="flex items-center gap-2"><MatchRing score={j.match.score} size={28} /> {Math.round(j.match.score)}</span> : '—'}
          sub={j.match ? 'from your resume' : 'upload a resume'} />
      </div>

      {(j.no_sponsor || j.employer_no_sponsor || j.listing_flag || j.employer_kind || j.repost_kind || j.freshness?.verdict === 'stale' || (j.unseen_days && !(check.data?.open || recentlyChecked)) || j.valid_through || j.it_role === 'other') && (
        <div className="space-y-2">
          <div className="flex flex-wrap items-center gap-1.5">
            {j.no_sponsor && <Badge tone="red" dot>No sponsorship</Badge>}
            {headsUp}
          </div>
          {j.no_sponsor && (
            <p className="text-xs leading-relaxed text-rose-700">
              The description suggests this role doesn't sponsor visas, or needs US citizenship or a clearance. Some employers can still be persuaded, so it's shown anyway.
            </p>
          )}
          <RepeatNote job={j} />
          {j.it_role === 'other' && <NotItNote id={j.id} />}
        </div>
      )}

      <div role="tablist" className="grid grid-cols-3 gap-1 rounded-2xl bg-slate-100/80 p-1 sm:flex">
        {tabs.map((t) => (
          <button
            key={t.key}
            role="tab"
            type="button"
            aria-selected={tab === t.key}
            onClick={() => setTab(t.key)}
            className={`flex-1 whitespace-nowrap rounded-xl px-2 py-2 text-sm font-semibold transition sm:px-3 ${
              tab === t.key ? 'bg-white text-brand-700 shadow-sm ring-1 ring-slate-200' : 'text-slate-500 hover:text-slate-800'
            }`}
          >
            {t.label}
          </button>
        ))}
      </div>

      {tab === 'job' && (
        <div>
          {needsDescription && describe.isFetching ? (
            <div className="space-y-2">
              <p className="flex items-center gap-2 text-sm text-slate-500">
                <span className="h-3 w-3 animate-spin rounded-full border-2 border-slate-200 border-t-brand-600" /> Loading the full description from the company's site…
              </p>
              {[90, 75, 85, 60].map((w) => <div key={w} className="skeleton h-3" style={{ width: `${w}%` }} />)}
            </div>
          ) : needsDescription && !(j.description ?? '').trim() ? (
            <p className="rounded-xl bg-slate-50 px-4 py-3 text-sm text-slate-600 ring-1 ring-slate-100">
              The company's site didn't give a description here.{' '}
              <a href={j.url} target="_blank" rel="noreferrer" className="font-semibold text-brand-700 hover:underline">
                Open the posting ↗
              </a>{' '}
              for the details.
            </p>
          ) : (
            <div className="whitespace-pre-line text-[15px] leading-relaxed text-slate-700">{j.description}</div>
          )}
        </div>
      )}

      {tab === 'visa' && (
        <div className="space-y-5">
          <div className="flex flex-wrap items-center gap-1.5">
            <SponsorLikelyBadge job={j} />
            <SponsorBadge filings={j.h1b_filings} />
            <VisaSignalBadges job={j} />
            <CapExemptBadge on={j.cap_exempt} />
            {j.pay_level ? <PayLevelBadge p={j.pay_level} /> : <WageLevelBadge level={j.wage_level} />}
          </div>
          <VisaSnapshot job={j} />
          {j.pay_levels && <PayLevelInfo p={j.pay_levels} />}
          <dl className="grid grid-cols-[auto_1fr] gap-x-5 gap-y-3 text-sm">
            <dt className="text-slate-500">H-1B sponsor</dt>
            <dd>
              {j.sponsor ? (
                <span className="space-y-0.5">
                  <span className="block">{j.sponsor.filings.toLocaleString()} certified H-1B filings</span>
                  <span className="block text-xs text-slate-500">
                    As {j.sponsor.employers.join(', ')}
                    {j.sponsor.top_titles.length > 0 && <> · often for: {j.sponsor.top_titles.slice(0, 5).join(', ')}</>}
                  </span>
                </span>
              ) : (
                <span className="text-slate-500">No H-1B filings found</span>
              )}
            </dd>
            <dt className="text-slate-500">H-1B approvals</dt>
            <dd><USCISApprovals job={j} /></dd>
            <dt className="text-slate-500">E-Verify</dt>
            <dd><EVerifyInfo job={j} /></dd>
            {j.h1b_roles && (
              <>
                <dt className="text-slate-500">H-1B for this role</dt>
                <dd><RoleHistory history={j.h1b_roles} /></dd>
              </>
            )}
            {j.cap_exempt && (
              <>
                <dt className="text-slate-500">H-1B lottery</dt>
                <dd>
                  <span className="font-medium text-emerald-700">Likely cap-exempt</span>: a university, college or nonprofit research institute can file an H-1B any time of year, with no lottery.
                  <span className="block text-xs text-slate-500">Decided from the employer's name and its Department of Labor industry code. Exemption depends on nonprofit status and university ties, so confirm with the employer.</span>
                </dd>
              </>
            )}
          </dl>
        </div>
      )}

      {tab === 'fit' && (
        <div className="space-y-5">
          {j.match ? <WhyMatch match={j.match} /> : (
            <p className="rounded-xl bg-slate-50 px-4 py-3 text-sm text-slate-600 ring-1 ring-slate-100">
              Upload your resume in My profile to see how well you match this job, skill by skill.
            </p>
          )}
          <TailorPanel jobId={j.id} />
        </div>
      )}

      {tab === 'company' && (
        <div className="space-y-5">
          <CompanyReport jobId={j.id} />
          <h3 className="font-display text-base font-semibold text-slate-900">This posting</h3>
          {(j.momentum?.surge || j.employer_kind) && (
            <div className="flex flex-wrap items-center gap-1.5">
              <MomentumBadge m={j.momentum} />
              <EmployerKindBadge kind={j.employer_kind} />
            </div>
          )}
          <dl className="grid grid-cols-[auto_1fr] gap-x-5 gap-y-3 text-sm">
            {j.momentum && j.momentum.week > 0 && (
              <>
                <dt className="text-slate-500">Hiring now</dt>
                <dd>
                  <span className="font-semibold">{j.momentum.week}</span> new IT {j.momentum.week === 1 ? 'job' : 'jobs'} found at this employer in the last 7 days
                  <span className="text-slate-500"> (usually about {j.momentum.usual} a week)</span>
                  {j.momentum.surge && <span className="font-medium text-blue-700"> · hiring more than usual</span>}
                </dd>
              </>
            )}
            {j.freshness && j.freshness.verdict !== 'closed' && (
              <>
                <dt className="text-slate-500">Still real?</dt>
                <dd><FreshnessInfo f={j.freshness} /></dd>
              </>
            )}
            <dt className="text-slate-500">Posted</dt>
            <dd>
              {listed ? `${formatDateTime(listed)} (${timeAgo(listed)})` : 'Not given by the source'}
              {j.posted_at && listed && j.posted_at !== listed && (
                <span className="block text-xs text-slate-500">The company only gives the date ({new Date(j.posted_at).toLocaleDateString()}); this is when we caught it.</span>
              )}
            </dd>
            <dt className="text-slate-500">Found by us</dt>
            <dd>{j.baseline ? 'Already listed when we started tracking this source' : `${formatDateTime(j.first_seen_at)} (${timeAgo(j.first_seen_at)})`}</dd>
            {j.department && (
              <>
                <dt className="text-slate-500">Team</dt>
                <dd>{j.department}</dd>
              </>
            )}
            <dt className="text-slate-500">Source</dt>
            <dd>
              {SOURCE_LINKS[j.source] ? (
                <a href={SOURCE_LINKS[j.source]} target="_blank" rel="noreferrer" className="text-brand-700 underline">
                  {SOURCE_LABELS[j.source] ?? j.source}
                </a>
              ) : (
                SOURCE_LABELS[j.source] ?? j.source
              )}
            </dd>
            <dt className="text-slate-500">History</dt>
            <dd>{j.events.map((e) => `${e.kind} ${timeAgo(e.at)}`).join(' → ')}</dd>
          </dl>
        </div>
      )}

      {tab === 'reach' && <OutreachPanel jobId={j.id} emailLookup={<Recruiters jobId={j.id} emailOnly />} />}
    </div>
  )
}

type Tab = 'job' | 'visa' | 'fit' | 'reach' | 'company'

function Glance({ label, value, sub }: { label: string; value: ReactNode; sub: ReactNode }) {
  return (
    <div className="rounded-2xl bg-white p-3 ring-1 ring-slate-200/80">
      <p className="text-[10px] font-bold uppercase tracking-wider text-slate-400">{label}</p>
      <div className="mt-1 font-display text-base font-extrabold leading-tight text-slate-900">{value}</div>
      <p className="mt-0.5 truncate text-[11px] text-slate-500">{sub}</p>
    </div>
  )
}

/** JobDetailContent in a slide-over drawer (used on narrow screens and outside the feed). */
export default function JobDetail({ id, onClose }: { id: number; onClose: () => void }) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && onClose()
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])
  // The page behind doesn't scroll while the drawer is open (on a phone it did, under the finger).
  useEffect(() => {
    const before = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    return () => {
      document.body.style.overflow = before
    }
  }, [])

  return (
    <div className="fixed inset-0 z-50 flex justify-end bg-ink/40 backdrop-blur-sm" onClick={onClose}>
      <aside role="dialog" aria-modal="true" aria-label="Job details" className="relative h-full w-full max-w-2xl animate-rise overflow-y-auto overscroll-contain bg-white p-6 shadow-2xl" onClick={(e) => e.stopPropagation()}>
        {/* Sticky, zero height: Close stays at the top right however far the job is scrolled. */}
        <div className="sticky top-2 z-10 flex h-0 items-start justify-end">
          <button
            onClick={onClose}
            autoFocus
            className="-mr-2 -mt-2 rounded-full bg-white/95 px-3 py-1 text-sm font-semibold text-slate-600 shadow ring-1 ring-slate-200 hover:text-slate-900"
          >
            Close ✕
          </button>
        </div>
        <JobDetailContent id={id} inDrawer />
      </aside>
    </div>
  )
}

function RepeatNote({ job }: { job: JobDetailType }) {
  if (!job.repost_kind) return null
  const o = job.repost_of
  let text: ReactNode
  if (job.repost_kind === 'resurfaced') {
    text = job.posted_at
      ? <>Re-listed as new, but the company first posted it on {new Date(job.posted_at).toLocaleDateString()} ({timeAgo(job.posted_at)}). Others have likely applied already.</>
      : <>Re-listed as new, but the company dates it more than a week ago.</>
  } else if (o) {
    const original = <a href={o.url} target="_blank" rel="noreferrer" className="font-medium underline">{o.title} at {o.company}</a>
    text = job.repost_kind === 'duplicate'
      ? <>The same job is also listed elsewhere: {original}, which we found {timeAgo(o.first_seen_at)} and is still open.</>
      : <>A repost of {original}, which we first found {timeAgo(o.first_seen_at)}{o.closed_at ? ` and saw close ${timeAgo(o.closed_at)}` : ''}.</>
  } else {
    text = <>A repost of a job this company listed before.</>
  }
  return <p className="rounded-md bg-amber-50 px-3 py-2 text-sm text-amber-800">{text}</p>
}

/** The employer's H-1B filings for the occupation that fits this job, then its other occupations. */
function RoleHistory({ history }: { history: H1BHistory }) {
  const m = history.match
  const others = history.roles.filter((r) => r.soc_code !== m?.soc_code).slice(0, 4)
  return (
    <div className="space-y-1.5">
      {m ? (
        <div>
          <p>
            <span className="font-semibold">{m.filings.toLocaleString()}</span> {m.filings === 1 ? 'filing' : 'filings'} as <span className="font-medium">{m.soc_title}</span>
            {m.median_wage !== null && (
              <>
                {' '}· median <span className="font-semibold">{money(m.median_wage)}</span>
                {m.low_wage !== null && m.high_wage !== null && m.low_wage !== m.high_wage && (
                  <span className="text-slate-500"> (middle half {money(m.low_wage)} to {money(m.high_wage)})</span>
                )}
              </>
            )}
          </p>
          {m.wage_level && <WageLevelLine w={m.wage_level} />}
          <p className="text-xs text-slate-500">
            {m.top_cities.length > 0 && <>Mostly in {m.top_cities.slice(0, 3).join(' · ')}. </>}
            {m.matched_by === 'title'
              ? <>Matched by similar titles they filed: {m.top_titles.slice(0, 3).join(', ')}.</>
              : <>The occupation this title usually files under; their own titles: {m.top_titles.slice(0, 3).join(', ')}.</>}
          </p>
        </div>
      ) : (
        <p className="text-amber-800">No H-1B filings for this kind of role, though they filed {history.total.toLocaleString()} for others.</p>
      )}
      {others.length > 0 && (
        <p className="text-xs text-slate-500">
          Also: {others.map((r) => `${r.soc_title} ${r.filings.toLocaleString()}${r.median_wage !== null ? ` (${money(r.median_wage)})` : ''}`).join(' · ')}
        </p>
      )}
    </div>
  )
}

/** The usual wage level of the employer's filings for this occupation, and what it means in the weighted lottery. */
function WageLevelLine({ w }: { w: NonNullable<H1BHistory['roles'][number]['wage_level']> }) {
  const total = Object.values(w.mix).reduce((a, b) => a + b, 0)
  const mix = (['I', 'II', 'III', 'IV'] as const)
    .filter((l) => w.mix[l])
    .map((l) => `${l} ${Math.round((100 * w.mix[l]) / total)}%`)
    .join(' · ')
  return (
    <p>
      Usually filed at <span className="font-semibold">wage level {w.usual}</span>: {w.entries} of 4 lottery {w.entries === 1 ? 'entry' : 'entries'}
      <span className="block text-xs text-slate-500">
        Levels across {w.filings.toLocaleString()} filings: {mix}. Since FY2027 the H-1B lottery weights each registration by its offered wage level (I = 1 entry … IV = 4); your own offer's level decides yours.
      </span>
    </p>
  )
}

/** Where the posting's own pay lands in OFLC's prevailing-wage table: the four levels in its area, the raise to
 * the next level and last wage year's level (backend app/oflc.py). */
function PayLevelInfo({ p }: { p: PayLevels }) {
  const roman = ['', 'I', 'II', 'III', 'IV']
  const reached = (i: number) => p.pay_low >= p.thresholds[i]
  return (
    <section className="rounded-2xl bg-violet-50/60 p-4 ring-1 ring-violet-100">
      <h4 className="font-display text-sm font-bold text-slate-900">Your H-1B wage level at this pay</h4>
      {p.place_by === 'employer' && <p className="mt-1 text-xs text-slate-500">This job is remote, so it's judged at {p.places.length > 1 ? 'the places' : 'the place'} where this employer files its H-1Bs for the role ({p.places.map(x => x.place).join('; ')}). The registration names the worksite you'd actually work from.</p>}
      <p className="mt-1 text-sm text-slate-700">
        {p.level === 0 ? (
          <>The low end of the stated pay ({money(p.pay_low)}) is <span className="font-semibold text-amber-800">below Level I</span> in {p.place}: an H-1B needs at least Level I.</>
        ) : (
          <>At {money(p.pay_low)} this job reaches <span className="font-semibold">{LEVEL_NAMES[p.level]}</span> in {p.place}: {p.entries} of 4 entries in the wage-weighted H-1B lottery.</>
        )}
        {p.next && <> {money(p.next.raise)} more ({money(p.next.at)}) would reach Level {p.next.level}{p.next.level !== 'I' ? ` (${roman.indexOf(p.next.level)} entries)` : ''}.</>}
      </p>
      <div className="mt-3 grid grid-cols-4 gap-1.5 text-center text-xs">
        {p.thresholds.map((t, i) => (
          <div key={i} className={`rounded-xl px-1 py-1.5 ring-1 ${reached(i) ? 'bg-violet-600 text-white ring-violet-600' : 'bg-white text-slate-600 ring-slate-200'}`}>
            <div className="font-bold">Level {roman[i + 1]}</div>
            <div>{money(t)}</div>
          </div>
        ))}
      </div>
      <p className="mt-2 text-xs text-slate-500">
        {p.soc_title} ({p.soc}{p.soc_by === 'employer' ? ', the occupation this employer files this kind of role under' : p.soc_by === 'filings' ? ', the occupation employers most often file this title under' : ', the usual occupation for this title'}), {p.area_name}, wage year {p.year}
        {p.last_year && p.last_year.level !== p.level && <> · last year's tables ({p.last_year.year}) gave {LEVEL_NAMES[p.last_year.level]}</>}
        {p.places.length > 1 && <> · best of {p.places.length} places</>}. An estimate: the employer picks the occupation and worksite when it files.
      </p>
    </section>
  )
}

/** Does the job still look real, from our history of this employer's jobs? */
function FreshnessInfo({ f }: { f: Freshness }) {
  const tone = f.verdict === 'stale' ? 'text-amber-800' : f.verdict === 'active' ? 'text-emerald-700' : 'text-slate-600'
  const label = f.verdict === 'stale' ? 'Possibly stale' : f.verdict === 'active' ? 'Looks active' : 'Not enough history to tell'
  return (
    <span>
      <span className={`font-medium ${tone}`}>{label}</span>
      {f.open_days !== null && <> · open {f.open_days} {f.open_days === 1 ? 'day' : 'days'}</>}
      {f.usual_close_days !== null && <span className="text-slate-500"> (this employer's jobs usually close in about {Math.round(f.usual_close_days)} days)</span>}
      {f.times_listed >= 2 && <span className="block text-xs text-slate-500">The same title was listed {f.times_listed} times here in 6 months.</span>}
      <span className="block text-xs text-slate-500">From our own record of when this employer's jobs open and close; shown, never hidden.</span>
    </span>
  )
}

/** Whether the employer can hire on STEM OPT: USCIS's E-Verify list, then what the posting says. */
function EVerifyInfo({ job }: { job: JobDetailType }) {
  const e = job.everify_info
  const year = (d: string | null) => (d ? new Date(d).getFullYear() : null)
  const day = (d: string | null) => (d ? new Date(d).toLocaleDateString() : '')
  if (e?.status === 'yes') {
    return (
      <span>
        <span className="font-medium text-emerald-700">Enrolled</span>
        {e.since && <> since {year(e.since)}</>}, so it can hire on STEM OPT
        <span className="block text-xs text-slate-500">As {e.name}{e.workforce && <> · {e.workforce} employees</>} (USCIS E-Verify list)</span>
      </span>
    )
  }
  if (e?.status === 'ended') {
    return (
      <span>
        <span className="font-medium text-amber-800">Ended</span> on {day(e.ended)}
        {job.everify_text ? ', though the posting says they use it' : ''}
        <span className="block text-xs text-slate-500">As {e.name}; ask before relying on STEM OPT (USCIS E-Verify list)</span>
      </span>
    )
  }
  return (
    <span className="text-slate-600">
      {job.everify_text ? 'The posting says they use it' : 'Not found in USCIS\'s list'}
      <span className="block text-xs text-slate-500">Employers enroll under their legal name, so they may still be enrolled under another one.</span>
    </span>
  )
}

/** Petitions USCIS actually decided for the employer, newest fiscal year first. */
function USCISApprovals({ job }: { job: JobDetailType }) {
  const u = job.uscis
  if (!u || u.years.length === 0) {
    return <span className="text-slate-500">None found in USCIS's data for FY2024 to FY2026</span>
  }
  const rate = (approved: number, denied: number) =>
    approved + denied > 0 ? `${Math.round((100 * denied) / (approved + denied))}% denied` : ''
  return (
    <div className="space-y-0.5">
      {u.years.map((y) => (
        <p key={y.fiscal_year}>
          <span className="text-slate-500">FY{y.fiscal_year}:</span>{' '}
          <span className="font-semibold">{y.new_approvals.toLocaleString()}</span> new H-1B workers approved
          {y.new_denials > 0 && <span className="text-slate-500"> ({rate(y.new_approvals, y.new_denials)})</span>}
          <span className="text-slate-500"> · {y.approvals.toLocaleString()} approvals of every kind</span>
        </p>
      ))}
      <p className="text-xs text-slate-500">
        "New" means workers new to H-1B, as a new grad would be. USCIS data, as {u.names.slice(0, 2).join(', ')}.
      </p>
    </div>
  )
}

/** Four tiles that answer "can I get hired here on a visa?" at a glance. */
function VisaSnapshot({ job }: { job: JobDetailType }) {
  const latest = job.uscis?.years[0]
  const ev = job.everify_info
  const everifyOn = ev?.status === 'yes' || (!ev && job.everify_text)
  const role = job.h1b_roles?.match
  const tiles: { label: string; value: ReactNode; sub: ReactNode; tone: string }[] = [
    {
      label: 'H-1B approvals',
      value: latest ? latest.new_approvals.toLocaleString() : job.h1b_filings ? job.h1b_filings.toLocaleString() : '—',
      sub: latest
        ? `new workers approved in FY${latest.fiscal_year}${latest.new_denials ? ` · ${Math.round((100 * latest.new_denials) / (latest.new_approvals + latest.new_denials))}% denied` : ''}`
        : job.h1b_filings ? 'H-1B filings (DOL)' : 'no H-1B record found',
      // 0 new workers approved is no good news: neutral, not the brand colour.
      tone: (latest ? latest.new_approvals > 0 : job.h1b_filings) ? 'from-brand-500/15 to-fuchsia-500/10 text-brand-800 ring-brand-200' : 'from-slate-100 to-slate-50 text-slate-500 ring-slate-200',
    },
    {
      label: 'E-Verify (STEM OPT)',
      value: everifyOn ? 'Enrolled' : ev?.status === 'ended' ? 'Ended' : 'Not found',
      sub: everifyOn
        ? ev?.since ? `since ${new Date(ev.since).getFullYear()}` : 'the posting says so'
        : ev?.status === 'ended' ? `ended ${ev.ended ? new Date(ev.ended).getFullYear() : ''}` : 'may use another legal name',
      tone: everifyOn
        ? 'from-sky-500/15 to-emerald-500/10 text-sky-800 ring-sky-200'
        : ev?.status === 'ended' ? 'from-amber-400/20 to-amber-50 text-amber-800 ring-amber-200' : 'from-slate-100 to-slate-50 text-slate-500 ring-slate-200',
    },
    {
      label: 'Salary for this role',
      value: role?.median_wage ? money(role.median_wage) : '—',
      sub: role?.median_wage ? `H-1B median · ${role.soc_title}` : 'no H-1B wages for this role',
      tone: role?.median_wage ? 'from-emerald-500/15 to-teal-500/10 text-emerald-800 ring-emerald-200' : 'from-slate-100 to-slate-50 text-slate-500 ring-slate-200',
    },
    {
      label: 'OPT / CPT',
      value: job.student_visa === 'welcome' ? 'Welcome' : job.student_visa === 'excluded' ? 'Ruled out' : job.sponsors_text ? 'Sponsors visas' : 'Not mentioned',
      sub: job.student_visa === 'welcome' ? 'the posting invites F-1 students' : job.student_visa === 'excluded' ? 'the posting excludes F-1 students'
        : job.sponsors_text ? 'the posting says it sponsors; OPT/CPT not named' : 'the posting doesn\'t say',
      tone: job.student_visa === 'welcome' || (!job.student_visa && job.sponsors_text)
        ? 'from-emerald-500/15 to-lime-400/10 text-emerald-800 ring-emerald-200'
        : job.student_visa === 'excluded' ? 'from-rose-500/15 to-rose-50 text-rose-800 ring-rose-200' : 'from-slate-100 to-slate-50 text-slate-500 ring-slate-200',
    },
  ]
  return (
    <section>
      <h3 className="mb-3 font-display text-sm font-bold uppercase tracking-wider text-slate-500">Visa snapshot</h3>
      <div className="grid grid-cols-2 gap-3">
        {tiles.map((t) => (
          <div key={t.label} className={`rounded-2xl bg-gradient-to-br p-4 ring-1 ring-inset ${t.tone}`}>
            <p className="text-[11px] font-bold uppercase tracking-wider opacity-70">{t.label}</p>
            <p className="mt-1 font-display text-2xl font-extrabold tracking-tight">{t.value}</p>
            <p className="mt-0.5 text-xs opacity-80">{t.sub}</p>
          </div>
        ))}
      </div>
      <AiVisaRead job={job} />
    </section>
  )
}

const AI_SPONSORSHIP = {
  yes: { text: 'Says it sponsors visas', tone: 'text-emerald-800 bg-emerald-50 ring-emerald-200' },
  no: { text: 'Rules out sponsorship', tone: 'text-rose-800 bg-rose-50 ring-rose-200' },
  unclear: { text: 'Leaves sponsorship unclear', tone: 'text-amber-800 bg-amber-50 ring-amber-200' },
  not_mentioned: { text: 'Says nothing about sponsorship', tone: 'text-slate-700 bg-slate-50 ring-slate-200' },
} as const

/** What the AI visa reader concluded from the posting's own words, with the sentence it relied on. */
function AiVisaRead({ job }: { job: JobDetailType }) {
  const ai = job.visa_ai
  if (!ai) return null
  const s = AI_SPONSORSHIP[ai.sponsorship]
  const extras = [
    ai.us_persons_only && 'US citizens / green card holders only',
    ai.clearance_required && 'security clearance required',
    ai.opt_cpt === 'welcome' && 'OPT/CPT welcome',
    ai.opt_cpt === 'excluded' && 'OPT/CPT ruled out',
  ].filter(Boolean)
  return (
    <div className={`mt-3 rounded-2xl p-4 ring-1 ring-inset ${s.tone}`}>
      <p className="text-[11px] font-bold uppercase tracking-wider opacity-70">✦ AI read of the posting</p>
      <p className="mt-1 font-display text-base font-bold">{s.text}{extras.length ? ` · ${extras.join(' · ')}` : ''}</p>
      {ai.evidence && <blockquote className="mt-2 border-l-2 border-current/30 pl-3 text-sm italic opacity-90">“{ai.evidence}”</blockquote>}
      <p className="mt-2 text-[11px] opacity-60">Read by AI from the posting&apos;s own words. Check the posting before you rely on it.</p>
    </div>
  )
}

const MATCH_PARTS: { key: keyof MatchDetail['parts']; label: string; weight: string }[] = [
  { key: 'skills', label: 'Skills asked for', weight: '35%' },
  { key: 'fit', label: 'Overall fit with your resume', weight: '30%' },
  { key: 'role', label: 'Role you want', weight: '15%' },
  { key: 'experience', label: 'Experience asked', weight: '15%' },
  { key: 'education', label: 'Education', weight: '5%' },
]

/** "Why it matches you": the score, each weighted part, the skills you have and lack, and the adjustments. */
function WhyMatch({ match }: { match: MatchDetail }) {
  return (
    <section className="rounded-2xl bg-gradient-to-br from-brand-50 via-white to-emerald-50 p-5 ring-1 ring-brand-100">
      <div className="flex items-center gap-4">
        <MatchRing score={match.score} size={64} />
        <div>
          <h3 className="font-display text-sm font-bold uppercase tracking-wider text-brand-800">Why it matches you</h3>
          <p className="text-sm text-slate-600">Scored from your resume: skills, overall fit, role, experience and education, then adjusted for your visa and places.</p>
        </div>
      </div>
      <div className="mt-4 space-y-2">
        {MATCH_PARTS.map((p) => {
          const v = Math.round(match.parts[p.key])
          return (
            <div key={p.key} className="grid grid-cols-[1fr_auto] items-center gap-x-3 text-sm">
              <span className="text-slate-700">{p.label} <span className="text-xs text-slate-400">({p.weight})</span></span>
              <span className="font-display font-bold text-slate-800">{v}</span>
              <span className="col-span-2 h-1.5 overflow-hidden rounded-full bg-slate-200/70">
                <span className="block h-full rounded-full bg-gradient-to-r from-brand-500 to-violet-500" style={{ width: `${Math.max(2, Math.min(100, v))}%` }} />
              </span>
            </div>
          )
        })}
      </div>
      {(match.matched.length > 0 || match.missing.length > 0) && (
        <div className="mt-4 flex flex-wrap gap-1.5 text-xs">
          {match.matched.map((s) => (
            <span key={s} className="rounded-full bg-emerald-100 px-2 py-0.5 font-medium text-emerald-800">✓ {s}</span>
          ))}
          {match.missing.map((s) => (
            <span key={s} className="rounded-full bg-rose-50 px-2 py-0.5 font-medium text-rose-700 ring-1 ring-rose-200">✗ {s}</span>
          ))}
        </div>
      )}
      {match.notes.length > 0 && (
        <ul className="mt-3 list-disc space-y-0.5 pl-5 text-xs text-slate-600">
          {match.notes.map((n) => <li key={n}>{n}</li>)}
        </ul>
      )}
    </section>
  )
}

/** Follow this job's employer: its new IT jobs, any title, by email and phone (My profile lists what you follow). */
function FollowButton({ jobId, company }: { jobId: number; company: string }) {
  const queryClient = useQueryClient()
  const state = useQuery({ queryKey: ['follow', jobId], queryFn: () => api.jobFollow(jobId), staleTime: 60_000 })
  const following = state.data?.watch_id ?? null
  const applied = state.data?.applied_here ?? 0
  const done = () => {
    queryClient.invalidateQueries({ queryKey: ['follow'] })
    queryClient.invalidateQueries({ queryKey: ['watches'] })
  }
  const follow = useMutation({
    mutationFn: () => api.followEmployer(jobId),
    onSuccess: () => { done(); toast(`Following ${company}: you'll hear about its new IT jobs by email and phone.`) },
  })
  const unfollow = useMutation({
    mutationFn: () => api.deleteWatch(following as number),
    onSuccess: () => { done(); toast(`Stopped following ${company}.`) },
  })
  if (state.isLoading || state.isError) return null
  const busy = follow.isPending || unfollow.isPending
  return following ? (
    <button type="button" disabled={busy} onClick={() => unfollow.mutate()}
      title="You get its new IT jobs by email and phone. Click to stop."
      className="rounded-full bg-amber-50 px-4 py-2 text-sm font-semibold text-amber-800 ring-1 ring-inset ring-amber-200 transition hover:bg-amber-100 disabled:opacity-60">
      ★ Following
    </button>
  ) : (
    <button type="button" disabled={busy} onClick={() => follow.mutate()}
      title={applied >= 2 ? `You've applied to ${applied} jobs at ${company}. Follow to get its next IT jobs, any title, by email and phone` : `Get ${company}'s new IT jobs, any title, by email and phone`}
      className={`rounded-full px-4 py-2 text-sm font-semibold ring-1 ring-inset transition disabled:opacity-60 ${applied >= 2 ? 'bg-amber-50 text-amber-800 ring-amber-300 hover:bg-amber-100' : 'bg-white text-slate-700 ring-slate-200 hover:bg-slate-50'}`}>
      ☆ Follow {company.length > 24 ? 'employer' : company}{applied >= 2 && <span className="ml-1 text-xs font-normal">· applied {applied}×</span>}
    </button>
  )
}

/** On a job the user removed (opened from a link, a notification or the restore list): say so, with Restore. */
function RemovedNote({ job }: { job: JobDetailType }) {
  const queryClient = useQueryClient()
  const restore = useMutation({
    mutationFn: () => api.unhideJob(job.id),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['job', job.id] })
      void queryClient.invalidateQueries({ queryKey: ['jobs'] })
      void queryClient.invalidateQueries({ queryKey: ['hidden'] })
    },
  })
  return (
    <p className="mt-3 flex flex-wrap items-center gap-2 rounded-xl bg-slate-100 px-3 py-2 text-sm text-slate-700">
      {job.removed?.employer ? `You removed every ${job.company} job from your feed.` : 'You removed this job from your feed.'}
      <button onClick={() => restore.mutate()} disabled={restore.isPending} className="font-semibold text-brand-700 hover:underline">
        Restore
      </button>
    </p>
  )
}
