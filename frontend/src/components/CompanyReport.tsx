import { useQuery } from '@tanstack/react-query'
import { type ReactNode, useState } from 'react'
import { api, type CompanyReport as Report, money, type SourceLink } from '../api'

// The job panel's company report (backend app/company_report.py): layoffs, H-1B history, E-Verify, review links,
// red flags and questions to ask the recruiter. Every fact carries its source link; missing data says "not found".

function Src({ s }: { s: SourceLink | null | undefined }) {
  if (!s) return null
  return (
    <a href={s.url} target="_blank" rel="noreferrer" className="whitespace-nowrap text-xs font-medium text-brand-700 hover:underline">
      {s.label} ↗
    </a>
  )
}

function Section({ title, icon, children }: { title: string; icon: string; children: ReactNode }) {
  return (
    <section className="rounded-xl bg-white p-4 ring-1 ring-slate-200">
      <h4 className="mb-2 flex items-center gap-2 font-display text-sm font-semibold text-slate-900">
        <span aria-hidden>{icon}</span>
        {title}
      </h4>
      <div className="space-y-2 text-sm text-slate-700">{children}</div>
    </section>
  )
}

const NotFound = ({ children }: { children: ReactNode }) => <p className="text-slate-500">{children}</p>

const day = (d: string | null) => (d ? new Date(`${d}T12:00:00`).toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' }) : '?')

const FLAG_STYLE = {
  warn: 'bg-amber-50 text-amber-900 ring-amber-200',
  info: 'bg-slate-50 text-slate-700 ring-slate-200',
  ok: 'bg-emerald-50 text-emerald-900 ring-emerald-200',
}
const FLAG_ICON = { warn: '⚠️', info: 'ℹ️', ok: '✅' }

function report(r: Report, copied: number | null, copy: (i: number, q: string) => void, allNotices: boolean, showAll: () => void) {
  const { layoffs, h1b, everify } = r
  return (
    <>
      <Section title="Red flags & good signs" icon="🚩">
        {r.flags.length === 0 ? (
          <NotFound>Nothing stands out in our data.</NotFound>
        ) : (
          <ul className="space-y-1.5">
            {r.flags.map((f, i) => (
              <li key={i} className={`flex flex-wrap items-baseline gap-x-2 rounded-lg px-3 py-1.5 ring-1 ${FLAG_STYLE[f.level]}`}>
                <span aria-hidden>{FLAG_ICON[f.level]}</span>
                <span className="flex-1">{f.text}</span>
                <Src s={f.source} />
              </li>
            ))}
          </ul>
        )}
      </Section>

      <Section title="Questions to ask the recruiter" icon="💬">
        <ol className="list-decimal space-y-1.5 pl-5">
          {r.questions.map((q, i) => (
            <li key={i}>
              {q}{' '}
              <button type="button" onClick={() => copy(i, q)} className="text-xs font-medium text-brand-700 hover:underline">
                {copied === i ? 'Copied ✓' : 'Copy'}
              </button>
            </li>
          ))}
        </ol>
        <p className="text-xs text-slate-500">Built from the facts on this page. Ask about sponsorship after a first conversation, not in a first message.</p>
      </Section>

      <Section title="Layoffs (WARN notices, last 2 years)" icon="📉">
        {layoffs.notices.length === 0 ? (
          <NotFound>
            No WARN notices found
            {layoffs.states.length > 0 && <> in the {layoffs.states.length} states we read ({layoffs.states.map((s) => s.name).join(', ')})</>}.
          </NotFound>
        ) : (
          <ul className="space-y-2">
            {layoffs.notices.slice(0, allNotices ? undefined : 5).map((n, i) => (
              <li key={i} className="rounded-lg bg-slate-50 px-3 py-2 ring-1 ring-slate-100">
                <div className="flex flex-wrap items-baseline justify-between gap-x-3">
                  <span>
                    <span className="font-semibold">{day(n.notice_date)}</span> · {n.state_name} ·{' '}
                    {n.employees ? `${n.employees.toLocaleString()} employees` : 'headcount not given'}
                    {n.kind && <span className="text-slate-500"> · {n.kind}</span>}
                  </span>
                  <Src s={{ label: `${n.state_name} WARN list`, url: n.source_url }} />
                </div>
                <p className="text-xs text-slate-500">
                  {n.employer}
                  {n.effective_date && <> · effective {day(n.effective_date)}</>}
                  {n.sites.length > 0 && <> · {n.sites.slice(0, 3).join('; ')}{n.sites.length > 3 && ` and ${n.sites.length - 3} more sites`}</>}
                </p>
              </li>
            ))}
          </ul>
        )}
        {!allNotices && layoffs.notices.length > 5 && (
          <button type="button" onClick={showAll} className="text-xs font-medium text-brand-700 hover:underline">
            Show all {layoffs.notices.length} notices
          </button>
        )}
        <p className="text-xs text-slate-500">
          {layoffs.note}{' '}
          {layoffs.states.map((s, i) => (
            <span key={s.state}>
              {i > 0 && ' · '}
              <a href={s.url} target="_blank" rel="noreferrer" className="text-brand-700 hover:underline">{s.name} list ↗</a>
            </span>
          ))}
        </p>
      </Section>

      <Section title="H-1B history" icon="🛂">
        {h1b.filings === 0 ? (
          <NotFound>No certified H-1B filings found under this name.</NotFound>
        ) : (
          <p>
            <span className="font-semibold">{h1b.filings.toLocaleString()}</span> certified H-1B filing{h1b.filings === 1 ? '' : 's'} (LCAs)
            {h1b.employers.length > 0 && <span className="text-slate-500"> as {h1b.employers.slice(0, 3).join('; ')}</span>}
          </p>
        )}
        {h1b.role ? (
          <p>
            For roles like this ({h1b.role.title}): <span className="font-semibold">{h1b.role.filings.toLocaleString()}</span> filing{h1b.role.filings === 1 ? '' : 's'},
            {h1b.role.low_wage === h1b.role.high_wage
              ? <>pay {money(h1b.role.median_wage)}</>
              : <>pay {money(h1b.role.low_wage)}–{money(h1b.role.high_wage)} (median {money(h1b.role.median_wage)})</>}
          </p>
        ) : (
          h1b.filings > 0 && <NotFound>No filings found for roles like this one.</NotFound>
        )}
        {h1b.uscis_years.length > 0 ? (
          <p>
            USCIS decisions:{' '}
            {h1b.uscis_years.map((y) => `FY${y.fiscal_year} ${y.approvals} approved / ${y.denials} denied (${y.new_approvals} new hires)`).join(' · ')}
          </p>
        ) : (
          <NotFound>No USCIS petition decisions found under this name.</NotFound>
        )}
        <div className="flex flex-wrap gap-x-4">{h1b.sources.map((s) => <Src key={s.url} s={s} />)}</div>
      </Section>

      <Section title="E-Verify (needed for STEM OPT)" icon="✔️">
        <div className="flex flex-wrap items-baseline justify-between gap-x-3">
          {everify.status === 'yes' && <p>Enrolled{everify.since && ` since ${day(everify.since)}`}{everify.name && <span className="text-slate-500"> as {everify.name}</span>}</p>}
          {everify.status === 'ended' && <p className="text-amber-800">Enrollment ended{everify.ended && ` ${day(everify.ended)}`}{everify.name && <span className="text-slate-500"> ({everify.name})</span>}</p>}
          {everify.status === 'not_found' && <NotFound>Not found. It may be enrolled under another legal name: ask before relying on STEM OPT.</NotFound>}
          <Src s={everify.source} />
        </div>
      </Section>

      <Section title="Employee reviews" icon="🗣️">
        <p className="text-slate-500">We don't copy reviews (these sites don't allow it). Open them yourself:</p>
        <div className="flex flex-wrap gap-2">
          {r.reviews.map((l) => (
            <a key={l.url} href={l.url} target="_blank" rel="noreferrer"
              className="rounded-full bg-slate-100 px-3 py-1 text-xs font-medium text-slate-700 ring-1 ring-slate-200 hover:bg-slate-200">
              {l.label} ↗
            </a>
          ))}
        </div>
      </Section>
    </>
  )
}

export function CompanyReport({ jobId }: { jobId: number }) {
  const q = useQuery({ queryKey: ['company-report', jobId], queryFn: () => api.companyReport(jobId), staleTime: 10 * 60_000 })
  const [copied, setCopied] = useState<number | null>(null)
  const [all, setAll] = useState(false)
  const copy = (i: number, text: string) => {
    navigator.clipboard?.writeText(text).then(() => {
      setCopied(i)
      setTimeout(() => setCopied(null), 2000)
    }, () => {})
  }
  return (
    <div className="space-y-3">
      <h3 className="font-display text-base font-semibold text-slate-900">
        Company report{q.data && <span className="font-normal text-slate-500">: {q.data.employer}</span>}
      </h3>
      {q.isPending && <div className="h-40 animate-pulse rounded-xl bg-slate-100" />}
      {q.isError && (
        <p className="rounded-xl bg-rose-50 px-4 py-3 text-sm text-rose-800 ring-1 ring-rose-200">
          Couldn't load the company report.{' '}
          <button type="button" onClick={() => q.refetch()} className="font-medium underline">Try again</button>
        </p>
      )}
      {q.data && report(q.data, copied, copy, all, () => setAll(true))}
    </div>
  )
}
