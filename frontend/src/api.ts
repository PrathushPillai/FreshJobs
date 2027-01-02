import type { QueryClient } from '@tanstack/react-query'

export type ExpLevel = 'entry' | 'mid' | 'senior' | 'unknown'

export interface Place {
  city: string | null
  state: string | null
  country: string | null
}

export type SponsorLikely = 'likely' | 'possible' | 'unlikely' | 'ruled_out'

export interface Job {
  id: number
  company: string
  company_id: number
  source: string
  title: string
  location: string
  places: Place[]
  remote: boolean
  url: string
  department: string
  posted_at: string | null
  first_seen_at: string
  listed_at: string | null
  listed_until: string | null
  /** The posting's own apply-by date (validThrough or the ATS's close date); a calendar day is noon UTC. */
  valid_through?: string | null
  checked_at: string | null
  closed_at: string | null
  is_repost: boolean
  repost_of_id: number | null
  repost_kind: RepeatKind | null
  no_sponsor: boolean
  /** What the description says about F-1 students on OPT/CPT/STEM OPT. */
  student_visa: 'welcome' | 'excluded' | null
  /** The description says the employer uses E-Verify (needed to hire on STEM OPT). */
  everify_text: boolean
  /** The posting says it sponsors visas ("We do sponsor visas!"). */
  sponsors_text: boolean
  /** The employer in USCIS's E-Verify list: enrolled, every account ended, or not found. */
  everify: 'yes' | 'ended' | null
  /** The employer's website, for its logo; null means show initials. */
  logo_domain: string | null
  /** How well the uploaded resume fits this job; null without a resume. */
  match: MatchBrief | null
  seniority: string
  min_years: number | null
  exp_level: ExpLevel
  baseline: boolean
  h1b_filings: number | null
  /** A consultancy or staffing firm (backend h1b.job_employer_kind): a badge, and the opt-in hide filter. */
  employer_kind: 'consultancy' | 'staffing' | '' | null
  /** "scam" or "mlm" (backend pipeline/listing_quality): a red badge, and the opt-in hide filter. */
  listing_flag?: 'scam' | 'mlm' | 'blast' | null
  /** Is it an IT job (backend pipeline/tech_roles): 'other' is hidden by default; 'kept' = a person said it's IT. */
  it_role?: 'tech' | 'edge' | 'other' | 'kept' | null
  /** How likely the employer is to sponsor (backend sponsorship.sponsor_likelihood). */
  sponsor_likely: SponsorLikely
  /** Employer signals (backend app/employer_signals.py): a university or nonprofit research body that can file
   * H-1Bs outside the lottery; this week's new IT jobs against the usual week; the job looks stale from our history;
   * the usual H-1B wage level (I-IV) of the employer's filings for this kind of role. */
  cap_exempt?: boolean
  momentum?: Momentum | null
  stale?: boolean
  wage_level?: WageLevelName | null
  /** The OFLC prevailing-wage level the stated pay reaches in the job's county (backend app/oflc.py). */
  pay_level?: PayLevel | null
  /** Days since its own board last listed it, when 14 or more (backend main.unseen_days): it may have closed. */
  unseen_days?: number | null
  /** No description here, but this many of the employer's postings we could read rule sponsorship out (backend employer_sponsorship). */
  employer_no_sponsor?: { rules_out: number; described: number; share: number } | null
  /** Pay the posting states (backend: the ATS's own pay field, else a figure read from the description). */
  pay_min?: number | null
  pay_max?: number | null
  pay_period?: 'year' | 'month' | 'week' | 'day' | 'hour' | null
  pay_currency?: string | null
  pay_source?: 'ats' | 'text' | null
  application: { id: number; status: AppStatus } | null
}

export type WageLevelName = 'I' | 'II' | 'III' | 'IV'

export const LEVEL_NAMES = ['below Level I', 'Level I', 'Level II', 'Level III', 'Level IV']

/** The level (0 = below Level I, 1-4) the low end of a job's stated pay reaches in OFLC's prevailing-wage table for
 * its occupation and county, and the H-1B lottery entries that gives (FY2027 wage-weighted lottery). */
export interface PayLevel {
  year: string
  soc: string
  soc_by: 'employer' | 'filings' | 'title'
  level: number
  level_top: number | null
  entries: number
  place: string
  pay_low: number
  pay_high: number | null
  /** 'employer': a remote job, judged at the employer's own H-1B worksite for the role */
  place_by?: 'posting' | 'employer'
}

export interface PlaceLevel {
  place: string
  area: string
  area_name: string
  level: number
  level_top: number | null
  entries: number
  thresholds: number[]
  next: { level: WageLevelName; raise: number; at: number } | null
}

export interface PayLevels extends PayLevel {
  soc_title: string
  places: PlaceLevel[]
  next: PlaceLevel['next']
  thresholds: number[]
  area_name: string
  last_year?: { year: string; level: number } | null
}

export interface WageCalc {
  year: string | null
  soc: string
  soc_title: string
  places: ((PlaceLevel & { found: true; last_year: number | null }) | { place: string; found: false })[]
}

/** New IT jobs found at the employer in the last 7 days, and its usual week (the 4 weeks before). */
export interface Momentum {
  week: number
  usual: number
  surge: boolean
}

/** The usual prevailing-wage level of an employer's H-1B filings for an occupation: the FY2027 lottery gives a
 * registration 1 entry at level I up to 4 at level IV. */
export interface WageLevel {
  usual: WageLevelName
  entries: number
  filings: number
  mix: Record<WageLevelName, number>
}

/** Does the job still look real (backend employer_signals.freshness)? From our own history of the employer. */
export interface Freshness {
  verdict: 'active' | 'stale' | 'unknown' | 'closed'
  reasons: string[]
  open_days: number | null
  usual_close_days: number | null
  closed_sample: number
  times_listed: number
}

/** One occupation (SOC code) an employer filed H-1B LCAs for, with the offered yearly wages. */
export interface H1BRole {
  soc_code: string
  soc_title: string
  filings: number
  median_wage: number | null
  low_wage: number | null
  high_wage: number | null
  top_titles: string[]
  top_cities: string[]
  wage_level?: WageLevel | null
}

export interface H1BHistory {
  total: number
  /** The occupation that fits this job: by similar LCA titles ("title") or the title's usual occupation. */
  match: (H1BRole & { matched_by: 'title' | 'occupation' }) | null
  roles: H1BRole[]
}

/** "$148k" */
export function money(n: number | null): string {
  if (n === null) return '-'
  return n >= 1_000_000 ? `$${(n / 1_000_000).toFixed(1)}M` : `$${Math.round(n / 1000)}k`
}

/** The posting's stated pay: "$266K–$385K / yr", "$45–$60 / hr"; null when it states none. */
export function statedPay(j: { pay_min?: number | null; pay_max?: number | null; pay_period?: string | null; pay_currency?: string | null }): string | null {
  if (j.pay_min == null) return null
  const sym = !j.pay_currency || j.pay_currency === 'USD' ? '$' : `${j.pay_currency} `
  const one = (n: number) => n >= 1_000_000 ? `${(n / 1_000_000).toFixed(1)}M` : n >= 10_000 ? `${Math.round(n / 1000)}K`
    : n >= 1000 ? `${(n / 1000).toFixed(1).replace(/\.0$/, '')}K` : `${Math.round(n * 100) / 100}`
  const unit = { year: 'yr', month: 'mo', week: 'wk', day: 'day', hour: 'hr' }[j.pay_period ?? 'year'] ?? 'yr'
  const range = j.pay_max != null && j.pay_max > j.pay_min ? `${sym}${one(j.pay_min)}–${sym}${one(j.pay_max)}` : `${sym}${one(j.pay_min)}`
  return `${range} / ${unit}`
}

const PER_YEAR: Record<string, number> = { hour: 2080, day: 260, week: 52, month: 12, year: 1 }

/** The posting's pay against this employer's own H-1B offers for the role (the DOL wages it filed): an offer well
 * under what it usually files at is worth asking about, since an H-1B must pay at least the filed wage. */
export function payVsH1b(
  j: { pay_min?: number | null; pay_max?: number | null; pay_period?: string | null },
  role: { median_wage: number | null; low_wage: number | null; high_wage: number | null } | null | undefined,
): { text: string; tone: 'low' | 'high' | 'even' } | null {
  if (j.pay_min == null || !role?.median_wage) return null
  const f = PER_YEAR[j.pay_period ?? 'year'] ?? 1
  const lo = j.pay_min * f
  const hi = (j.pay_max ?? j.pay_min) * f
  const floor = role.low_wage ?? role.median_wage * 0.85
  const ceiling = role.high_wage ?? role.median_wage * 1.15
  if (hi < floor) return { text: `below its usual H-1B offers (most from ${money(floor)})`, tone: 'low' }
  if (lo > ceiling) return { text: `above its usual H-1B offers (median ${money(role.median_wage)})`, tone: 'high' }
  return { text: `in line with its H-1B median ${money(role.median_wage)}`, tone: 'even' }
}

/** Why a job is hidden as a repeat: same job re-posted, the same job on another site, or an old job re-listed. */
export type RepeatKind = 'repost' | 'duplicate' | 'resurfaced'
export const REPEAT_KINDS: RepeatKind[] = ['repost', 'duplicate', 'resurfaced']
export const REPEAT_LABELS: Record<RepeatKind, { label: string; plural: string; hint: string }> = {
  repost: { label: 'Repost', plural: 'Reposts', hint: 'The same job was posted before by this company' },
  duplicate: { label: 'Duplicate', plural: 'Duplicates', hint: 'The same job is also listed, still open, on another site we track' },
  resurfaced: { label: 'Resurfaced', plural: 'Resurfaced jobs', hint: 'Newly listed, but the company dates it more than a week ago: an old job re-listed' },
}

export interface JobDetail extends Job {
  description: string
  pay_levels?: PayLevels | null
  repost_of: { id: number; title: string; company: string; url: string; first_seen_at: string; closed_at: string | null } | null
  h1b_roles: H1BHistory | null
  match: MatchDetail | null
  /** LinkedIn post search: "hiring" + this role + this company, past month (a link only). */
  hiring_posts_url: string
  /** The AI visa reader's verdict (backend pipeline/visa_reader.py), with the sentence it relied on. */
  /** Set when the user removed this job (or its employer) from their feed. */
  removed?: { reason: string; employer: boolean } | null
  visa_ai?: {
    sponsorship: 'yes' | 'no' | 'unclear' | 'not_mentioned'
    opt_cpt: 'welcome' | 'excluded' | 'not_mentioned'
    us_persons_only: boolean
    clearance_required: boolean
    evidence: string
    model: string
  } | null
  uscis: {
    years: { fiscal_year: number; new_approvals: number; new_denials: number; approvals: number; denials: number }[]
    names: string[]
  } | null
  everify_info: { status: 'yes' | 'ended'; since: string | null; ended: string | null; name: string; workforce: string; accounts: number } | null
  events: { kind: string; at: string; detail: string }[]
  freshness?: Freshness | null
  sponsor: { filings: number; employers: string[]; top_titles: string[]; source: string } | null
}

export interface Company {
  id: number
  name: string
  ats: string
  slug: string
  enabled: boolean
  last_polled_at: string | null
  last_status: string | null
  open_jobs: number
}

/** A job's resume match as cards show it (app/matching.py). */
export interface MatchBrief {
  score: number
  matched: string[]
  missing: string[]
  skills_asked: number
  notes: string[]
}

/** The full match, for the job panel: every part out of 100 and every matched and missing skill. */
export interface MatchDetail extends MatchBrief {
  parts: { skills: number; fit: number; role: number; experience: number; education: number }
}

export interface Profile {
  has_resume: boolean
  filename?: string
  uploaded_at?: string
  skills?: string[]
  years?: number | null
  degree?: '' | 'bachelors' | 'masters' | 'phd'
  target_roles?: string[]
  suggested_roles?: string[]
  needs_sponsorship?: boolean
  visa_status?: string
  opt_end?: string | null
  locations?: string[]
  resume_preview?: string
  your_roles: string[]
  scoring: { running: boolean; scored: number; total: number }
  scored?: number
  version?: number
  /** Set when the file's words came out run together (some PDFs): what to upload instead. */
  text_warning?: string | null
  /** Every skill the matcher knows, for the skill picker. */
  vocabulary: string[]
}

export type ProfileEdit = Partial<Pick<Profile, 'skills' | 'years' | 'degree' | 'target_roles' | 'needs_sponsorship' | 'visa_status' | 'opt_end' | 'locations'>>

/** Match colour by score: strong, good, fair, weak. */
export function matchTone(score: number): 'strong' | 'good' | 'fair' | 'weak' {
  return score >= 75 ? 'strong' : score >= 60 ? 'good' : score >= 45 ? 'fair' : 'weak'
}

export interface User {
  id: number
  email: string
  name: string
  is_admin: boolean
  email_verified: boolean
  /** The account asks for an authenticator code after the password. */
  two_factor?: boolean
  /** The email isn't confirmed yet: the portal shows only the confirm screen until it is. */
  confirm_required?: boolean
  /** Set while the admin views the portal as this user (read-only). */
  viewing_as?: { admin_email: string; until?: string | null }
}

export type AlertFrequency = 'instant' | 'hourly' | 'daily'

export interface AlertSettings {
  email: string
  email_verified: boolean
  email_mode: 'off' | 'test' | 'on'
  email_alerts: boolean
  alert_frequency: AlertFrequency
  alert_min_score: number | null
  alert_min_pay: number | null
  alert_daily_cap: number
  hide_no_sponsor: boolean
  exclude_senior: boolean
  tracker_reminders: boolean
  weekly_digest: boolean
  roles: string[]
  last_alert_at: string | null
  confirmation_sent?: boolean
}

export interface AdminEvent {
  id: number
  at: string
  kind: string
  detail: string
  ip: string
  user_id: number | null
  user_email: string | null
  actor_email: string | null
}

export interface HealthCheck {
  name: string
  level: 'ok' | 'warn' | 'fail'
  detail: string
}

/** The server's health monitor (backend app/health.py), run every 15 minutes. */
export interface HealthReport {
  checked_at: string | null
  level: 'ok' | 'warn' | 'fail' | 'unknown'
  stale: boolean
  checks: HealthCheck[]
}

export interface AdminOverview {
  users: number
  confirmed: number
  disabled: number
  alerts_on: number
  with_resume: number
  signups_7d: number
  active_24h: number
  emails_24h: number
  emails_failed_24h: number
  email_daily_limit: number
  email_mode: 'off' | 'test' | 'on'
  email_sender: string
  alerts_24h: number
  failed_logins_24h: number
  recruiter_lookups_24h: number
  last_poll: { finished_at: string | null; sources: number | null; errors: number | null; new_jobs: number | null } | null
  problems: AdminEvent[]
  reports?: AdminEvent[]
}

export interface AdminUser {
  id: number
  email: string
  name: string
  is_admin: boolean
  disabled: boolean
  email_verified: boolean
  created_at: string
  last_login_at: string | null
  last_activity_at: string | null
  events_7d: number
  alerts_on: boolean
  alert_frequency: AlertFrequency | null
  roles: string[]
  has_resume: boolean
  tracked: number
}

export interface AdminUserView {
  account: { id: number; email: string; name: string; is_admin: boolean; disabled: boolean; email_verified: boolean; created_at: string; last_login_at: string | null; sessions: number }
  roles: string[]
  excluded: string[]
  alerts: {
    on: boolean; frequency: AlertFrequency; min_score: number | null; daily_cap: number; sent_today: number
    last_alert_at: string | null; due_now: boolean; hide_no_sponsor: boolean; exclude_senior: boolean
    next_alert: { title: string; company: string; first_seen_at: string }[]; next_alert_count: number
  }
  resume: {
    uploaded: boolean; filename: string; uploaded_at: string | null; skills: string[]; years: number | null; degree: string
    target_roles: string[]; visa_status: string; needs_sponsorship: boolean | null; scored: number
    top_matches: { job_id: number; title: string; score: number }[]
  }
  tracker: { company: string; title: string; status: string; applied_at: string | null; created_at: string }[]
  activity: AdminEvent[]
}

export interface SupportItem {
  id: number
  at: string
  user_id: number | null
  email: string
  name: string
  topic: string
  topic_label: string
  message: string
  page: string
  emailed: boolean
  status: 'open' | 'done'
}

export type SupportTopic = 'question' | 'bug' | 'idea' | 'account' | 'other'

export interface Prefs {
  include_keywords: string[]
  exclude_keywords: string[]
  email_alerts: boolean
  hide_no_sponsor: boolean
  exclude_senior: boolean
}

export interface Status {
  polling: boolean
  slow_polling: boolean
  poll_minutes: number
  last_poll: { started_at: string; finished_at: string; new_jobs: number; matches: number; errors: number; discovered?: string[] } | null
  email_configured: boolean
  /** "test" means a local test mail server: alerts don't reach a real inbox. */
  email_mode?: 'off' | 'test' | 'on'
  hunter_configured: boolean
  adzuna_configured: boolean
  companies: number
  open_jobs: number
  new_last_24h: number
  tracked: number
  h1b_sponsors: number
  jsearch_configured: boolean
}

export const APP_STATUSES = ['saved', 'applied', 'assessment', 'interviewing', 'offer', 'rejected', 'withdrawn', 'ghosted'] as const
export type AppStatus = (typeof APP_STATUSES)[number]

export interface Application {
  id: number
  job_id: number | null
  company: string
  title: string
  url: string
  location: string
  status: AppStatus
  applied_at: string | null
  notes: string
  contact: string
  created_at: string
  updated_at: string
  job_closed: boolean | null
  job_closed_at: string | null
  follow_up_on: string | null
}

export interface Facet {
  name: string
  count: number
}

export interface RecruiterInfo {
  company: string
  links: { label: string; url: string }[]
  hunter_configured: boolean
  hunter: {
    error?: string
    domain?: string | null
    pattern?: string | null
    organization?: string | null
    cached?: boolean
    contacts?: { name: string | null; email: string; position: string | null; department: string | null; linkedin: string | null; confidence: number | null }[]
  } | null
}

/** Ask FreshJobs: a sentence turned into the Feed's filters (POST /api/ask). */
export interface AskResult {
  q: string
  filters: Partial<JobQuery> & { countries: string[] }
  summary: string
  asks_left: number | null
}

export interface JobQuery {
  q?: string
  related?: boolean
  also?: string[]
  skip?: string[]
  sort?: 'newest' | 'posted' | 'company' | 'sponsor' | 'match' | 'pay'
  countries?: string[]
  states?: string[]
  cities?: string[]
  exp_levels?: ExpLevel[]
  max_years?: number
  remote_only?: boolean
  sponsors_only?: boolean
  /** 'likely': likely sponsors only; 'possible': likely or possible; 'any': no filter. */
  sponsor_likely?: 'any' | 'likely' | 'possible'
  everify_only?: boolean
  /** Leave out consultancies and staffing firms (off by default: they get a badge instead). */
  hide_consultancies?: boolean
  hide_flagged?: boolean
  /** Leave out jobs I've applied to (tracker status past "saved"); the Feed sends true by default. */
  hide_applied?: boolean
  /** Only jobs whose posting states pay; and a minimum the top of that range reaches, a year (0 = any). */
  pay_stated?: boolean
  min_pay?: number
  /** Only likely cap-exempt employers (universities, nonprofit research): H-1B all year, no lottery. */
  cap_exempt_only?: boolean
  /** FreshJobs is an IT job feed: leave out clearly non-IT jobs (on by default; More can show them). */
  it_only?: boolean
  /** Instead of a page: how many matches were posted in the last 1, 6 and 24 hours (JobPage.fresh). */
  fresh_counts?: boolean
  hide_no_sponsor?: boolean
  show_reposts?: boolean
  repeat_kinds?: RepeatKind[]
  alert_roles_only?: boolean
  tracked?: 'any' | 'tracked' | 'untracked'
  since_hours?: number
  posted_within_hours?: number
  status?: 'open' | 'closed' | 'all'
  limit?: number
  offset?: number
}

/** The backend isn't answering yet (still starting, or stopped): the dev server's proxy replies 500 with
 * an empty body, or the request fails outright. The page shows "starting up" and retries. */
/** A note the server leaves while it's down on purpose: /maintenance.json, a static file the proxy serves even
 * with the backend stopped (written and removed by maintenance scripts). */
export interface Maintenance {
  message: string
  until?: string // ISO time it should be back
}

export async function maintenanceNote(): Promise<Maintenance | null> {
  try {
    const res = await fetch(`/maintenance.json?t=${Date.now()}`, { cache: 'no-store' })
    if (!res.ok) return null
    const body = await res.json()
    return typeof body?.message === 'string' ? body : null
  } catch {
    return null
  }
}

export class BackendDown extends Error {
  constructor() {
    super('FreshJobs is starting up. This can take a few minutes after a restart; the page loads by itself.')
  }
}


/** A resume in sections (backend app/resume_ats.py RESUME_SCHEMA). */
export interface ResumeSections {
  contact: { name: string; email: string; phone: string; location: string; links: string[] }
  summary: string
  experience: { title: string; company: string; location: string; start: string; end: string; bullets: string[] }[]
  projects: { name: string; detail: string; bullets: string[] }[]
  education: { degree: string; school: string; location: string; start: string; end: string; detail: string }[]
  skills: { group: string; items: string[] }[]
  certifications: string[]
}

export interface AtsCheckItem {
  id: string
  level: 'fail' | 'warn' | 'info'
  text: string
}

export interface AtsCheck {
  readiness: { score: number; checks: AtsCheckItem[] }
  structured: ResumeSections | null
  reader_problems: string[]
  filename: string
  has_file: boolean
  our_file_lost: string[]
  /** The check of our own .docx of these sections, read back like a parser reads it. */
  version: VersionCheck | null
}

export interface ResumeFix {
  edits: { key: string; label: string; before: string; after: string }[]
  rejected: { where: string; text: string; why: string[] }[]
  before: Record<string, number>
  after: Record<string, number>
}

export interface VersionCheck {
  score: number
  checks: AtsCheckItem[]
  lost: string[]
}

export interface JobFit {
  present: string[]
  respell: { skill: string; posting: string; resume: string }[]
  missing: string[]
  core_total: number
  core_covered: number
  title_on_resume: boolean
}

export interface Tailoring {
  original: ResumeSections
  tailored: ResumeSections
  report: { rejected: { where: string; text: string; why: string[] }[]; suggestions: string[]; changed: number; origin: Record<string, number[]>; steering_lines?: number }
  fit_before: JobFit
  fit_after: JobFit
  our_file_lost: string[]
  job: { id: number; title: string; company: string }
  at: string
  tailorings_left?: number | null
}

export interface ResumeFit {
  fit: JobFit
  knockouts: { level: 'fail' | 'warn'; text: string }[]
  described: boolean
  tailored: Tailoring | null
  tailorings_left: number | null
}

/** Download an ATS-friendly Word or PDF file of the given sections; returns how many facts a parser would lose (0 = none). */
export async function downloadResumeDocx(resume: ResumeSections, filename = '', format: 'docx' | 'pdf' = 'docx'): Promise<number> {
  const res = await fetch('/api/resume/docx', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ resume, filename, format }) })
  if (!res.ok) throw new Error('The file could not be made. Try again.')
  const blob = await res.blob()
  const name = /filename="([^"]+)"/.exec(res.headers.get('content-disposition') ?? '')?.[1] ?? `Resume.${format}`
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = name
  document.body.appendChild(a)
  a.click()
  a.remove()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
  return Number(res.headers.get('x-roundtrip-lost') ?? '0')
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let res: Response
  try {
    res = await fetch(path, { headers: { 'Content-Type': 'application/json' }, ...init })
  } catch {
    throw new BackendDown()
  }
  if (res.status === 403 && !path.startsWith('/api/auth/')) {
    // The account must confirm its email first: App shows the confirm screen.
    const peek = await res.clone().json().catch(() => null)
    if (peek?.detail === 'email_not_confirmed') window.dispatchEvent(new Event('freshjobs:confirm-email'))
  }
  if (res.status === 401 && !path.startsWith('/api/auth/')) {
    // The session ended (logged out elsewhere, expired): App shows the login screen.
    window.dispatchEvent(new Event('freshjobs:logged-out'))
  }
  if (!res.ok) {
    const text = await res.text().catch(() => '')
    let body: { detail?: unknown } = {}
    try {
      body = JSON.parse(text)
    } catch {
      /* not JSON */
    }
    // The proxy answers 502/503/504 while the backend is stopped (maintenance) or starting: never "logged out".
    // The backend's own 502/503 ("the free AI service is busy") carries a message: show that instead.
    const ownMessage = typeof body.detail === 'string'
    if ((res.status >= 500 && !text.trim()) || ([502, 503, 504].includes(res.status) && !ownMessage)) throw new BackendDown()
    throw new Error(typeof body.detail === 'string' ? body.detail : `${res.status} ${res.statusText}`)
  }
  return res.status === 204 ? (undefined as T) : res.json()
}

function toParams(query: object): URLSearchParams {
  const params = new URLSearchParams()
  for (const [k, v] of Object.entries(query)) {
    if (v === undefined || v === '' || v === null) continue
    if (Array.isArray(v)) v.forEach((item) => params.append(k, String(item)))
    else params.set(k, String(v))
  }
  return params
}

export type SourceLink = { label: string; url: string }
export type WarnNoticeOut = {
  state: string; state_name: string; employer: string; notice_date: string | null; effective_date: string | null
  employees: number; sites: string[]; kind: string; source_url: string
}
export type CompanyReport = {
  employer: string
  layoffs: { notices: WarnNoticeOut[]; states: { state: string; name: string; url: string; notices: number }[]; note: string }
  h1b: {
    filings: number; employers: string[]; sources: SourceLink[]
    role: { title: string; filings: number; median_wage: number | null; low_wage: number | null; high_wage: number | null } | null
    uscis_years: { fiscal_year: number; new_approvals: number; new_denials: number; approvals: number; denials: number }[]
  }
  everify: { status: 'yes' | 'ended' | 'not_found'; since: string | null; ended: string | null; name: string | null; source: SourceLink }
  reviews: SourceLink[]
  flags: { level: 'warn' | 'info' | 'ok'; text: string; source: SourceLink | null }[]
  questions: string[]
}

export type Watch = {
  id: number; kind: 'employer' | 'search'; name: string; query: string; email: boolean; push: boolean
  created_at: string; last_sent_at: string | null; sent_count: number
}

/** The Feed's query as a query string, for a saved search (paging left out). */
export function queryString(query: object): string {
  const params = toParams(query)
  for (const k of ['limit', 'offset', 'fresh_counts']) params.delete(k)
  return params.toString()
}

export const api = {
  /** Scores for jobs a list showed without one (scored on the server now). */
  matches: (ids: number[]) => request<Record<string, MatchBrief>>(`/api/matches?${toParams({ ids })}`),
  jobs: (query: JobQuery) => request<{ total: number; total_capped: boolean; related_terms: string[]; items: Job[]; fresh?: { '1': number; '6': number; '24': number } | null }>(`/api/jobs?${toParams(query)}`),
  job: (id: number) => request<JobDetail>(`/api/jobs/${id}`),
  wageLevels: (salary: number, soc: string, places: string[], education = false) =>
    request<WageCalc>(`/api/wage-levels?${toParams({ salary, soc, places, education })}`),
  occupations: (q: string) => request<{ soc: string; title: string }[]>(`/api/wage-levels/occupations?${toParams({ q })}`),
  verify: (id: number) =>
    request<{ open: boolean | null; detail: string; checked_at: string; closed_at: string | null }>(`/api/jobs/${id}/verify`, { method: 'POST' }),
  /** Fetch a job's description from its source when it was saved without one. */
  describe: (id: number) => request<{ description: string | null; fetched: boolean }>(`/api/jobs/${id}/describe`, { method: 'POST' }),
  /** "This is an IT job": show a job hidden as non-IT again, and tell the rules they were wrong. */
  markIt: (id: number) => request<{ id: number; it_role: string }>(`/api/jobs/${id}/it-role`, { method: 'POST' }),
  recruiters: (id: number, lookup = false, refresh = false) =>
    lookup
      ? request<RecruiterInfo>(`/api/jobs/${id}/recruiters?${toParams({ refresh })}`, { method: 'POST' })
      : request<RecruiterInfo>(`/api/jobs/${id}/recruiters`),
  locationFacets: (country?: string, state?: string) =>
    request<{ countries: Facet[]; states: Facet[]; cities: Facet[] }>(`/api/facets/locations?${toParams({ country, state })}`),
  applications: () => request<Application[]>('/api/applications'),
  track: (body: Partial<Application> & { job_id?: number }) =>
    request<Application>('/api/applications', { method: 'POST', body: JSON.stringify(body) }),
  updateApplication: (id: number, body: Partial<Pick<Application, 'status' | 'notes' | 'contact' | 'applied_at' | 'follow_up_on'>>) =>
    request<Application>(`/api/applications/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  deleteApplication: (id: number) => request<void>(`/api/applications/${id}`, { method: 'DELETE' }),
  companies: (q = '', limit = 200) => request<Company[]>(`/api/companies?${toParams({ q, limit })}`),
  addCompany: (body: { name: string; ats: string; slug: string }) =>
    request<Company>('/api/companies', { method: 'POST', body: JSON.stringify(body) }),
  addCompanyFromUrl: (url: string) =>
    request<{ added: boolean; company: Company }>('/api/companies/from-url', { method: 'POST', body: JSON.stringify({ url }) }),
  setCompanyEnabled: (id: number, enabled: boolean) =>
    request<Company>(`/api/companies/${id}`, { method: 'PATCH', body: JSON.stringify({ enabled }) }),
  prefs: () => request<Prefs>('/api/prefs'),
  roleSuggestions: (roles: string[]) => request<{ role: string; open_jobs: number }[]>(`/api/roles/suggestions?${toParams({ roles })}`),
  profile: () => request<Profile>('/api/profile'),
  uploadResume: (filename: string, data_base64: string) =>
    request<Profile>('/api/profile/resume', { method: 'POST', body: JSON.stringify({ filename, data_base64 }) }),
  updateProfile: (edit: ProfileEdit) => request<Profile>('/api/profile', { method: 'PUT', body: JSON.stringify(edit) }),
  deleteResume: () => request<Profile>('/api/profile/resume', { method: 'DELETE' }),
  resumeAts: () => request<AtsCheck>('/api/resume/ats'),
  saveSections: (resume: ResumeSections) => request<{ structured: ResumeSections; version: VersionCheck | null }>('/api/resume/structured', { method: 'PUT', body: JSON.stringify({ resume }) }),
  resetSections: () => request<{ ok: boolean }>('/api/resume/structured', { method: 'DELETE' }),
  fixResume: () => request<ResumeFix>('/api/resume/fix', { method: 'POST' }),
  resumeFit: (jobId: number) => request<ResumeFit>(`/api/jobs/${jobId}/resume-fit`),
  tailor: (jobId: number) => request<Tailoring>(`/api/jobs/${jobId}/tailor`, { method: 'POST' }),
  savePrefs: (prefs: Prefs) => request<Prefs>('/api/prefs', { method: 'PUT', body: JSON.stringify(prefs) }),
  status: () => request<Status>('/api/status'),
  poll: () => request<{ started: boolean }>('/api/poll', { method: 'POST' }),
  me: () => request<User>('/api/auth/me'),
  signup: (name: string, email: string, password: string) =>
    request<User>('/api/auth/signup', { method: 'POST', body: JSON.stringify({ name, email, password }) }),
  login: (email: string, password: string, code = '') =>
    request<User>('/api/auth/login', { method: 'POST', body: JSON.stringify({ email, password, code }) }),
  logout: () => request<{ ok: boolean }>('/api/auth/logout', { method: 'POST' }),
  verifyEmail: (token: string) => request<User>('/api/auth/verify', { method: 'POST', body: JSON.stringify({ token }) }),
  changeEmail: (email: string) =>
    request<User & { sent: boolean }>('/api/auth/change-email', { method: 'POST', body: JSON.stringify({ email }) }),
  resendVerification: () => request<{ sent: boolean; already_verified?: boolean }>('/api/auth/resend-verification', { method: 'POST' }),
  forgotPassword: (email: string) => request<{ ok: boolean }>('/api/auth/forgot', { method: 'POST', body: JSON.stringify({ email }) }),
  resetPassword: (token: string, password: string, code = '') =>
    request<User>('/api/auth/reset', { method: 'POST', body: JSON.stringify({ token, password, code }) }),
  twoFactor: () => request<{ enabled: boolean; recovery_left: number }>('/api/auth/2fa'),
  twoFactorSetup: (password: string) =>
    request<{ secret: string; uri: string }>('/api/auth/2fa/setup', { method: 'POST', body: JSON.stringify({ password }) }),
  twoFactorEnable: (code: string) =>
    request<{ ok: boolean; recovery_codes: string[] }>('/api/auth/2fa/enable', { method: 'POST', body: JSON.stringify({ code }) }),
  twoFactorDisable: (password: string, code: string) =>
    request<{ ok: boolean }>('/api/auth/2fa/disable', { method: 'POST', body: JSON.stringify({ password, code }) }),
  twoFactorNewCodes: (password: string, code: string) =>
    request<{ ok: boolean; recovery_codes: string[] }>('/api/auth/2fa/recovery-codes', { method: 'POST', body: JSON.stringify({ password, code }) }),
  changePassword: (current: string, next: string) =>
    request<{ ok: boolean }>('/api/auth/password', { method: 'POST', body: JSON.stringify({ current, new: next }) }),
  deleteAccount: (password: string) => request<{ ok: boolean }>('/api/auth/account', { method: 'DELETE', body: JSON.stringify({ password }) }),
  sendSupport: (body: { topic: SupportTopic; message: string; email?: string; name?: string; page?: string }) =>
    request<{ ok: boolean; id: number }>('/api/support', { method: 'POST', body: JSON.stringify(body) }),
  adminOverview: () => request<AdminOverview>('/api/admin/overview'),
  adminHealth: () => request<HealthReport>('/api/admin/health'),
  adminUsers: (q: string) => request<AdminUser[]>(`/api/admin/users?${toParams({ q })}`),
  adminActivity: (p: { user_id?: number; kind?: string; problems?: boolean; limit?: number }) =>
    request<AdminEvent[]>(`/api/admin/activity?${toParams(p)}`),
  adminUser: (id: number) => request<AdminUserView>(`/api/admin/users/${id}`),
  adminDisable: (id: number, disabled: boolean) =>
    request<{ ok: boolean }>(`/api/admin/users/${id}/disable`, { method: 'POST', body: JSON.stringify({ disabled }) }),
  adminAlertsOff: (id: number) => request<{ ok: boolean }>(`/api/admin/users/${id}/alerts-off`, { method: 'POST' }),
  adminResend: (id: number) => request<{ sent: boolean; already_verified?: boolean }>(`/api/admin/users/${id}/resend-verification`, { method: 'POST' }),
  startViewAs: (id: number) => request<User>(`/api/admin/users/${id}/view-as`, { method: 'POST' }),
  stopViewAs: () => request<User>('/api/admin/view-as/stop', { method: 'POST' }),
  adminDelete: (id: number) => request<{ ok: boolean }>(`/api/admin/users/${id}`, { method: 'DELETE' }),
  adminSupport: () => request<SupportItem[]>('/api/admin/support'),
  adminSupportStatus: (id: number, status: 'open' | 'done') =>
    request<{ ok: boolean }>(`/api/admin/support/${id}`, { method: 'POST', body: JSON.stringify({ status }) }),
  alertSettings: () => request<AlertSettings>('/api/alerts/settings'),
  saveAlertSettings: (patch: Partial<Pick<AlertSettings, 'email_alerts' | 'alert_frequency' | 'alert_min_score' | 'alert_min_pay' | 'alert_daily_cap' | 'hide_no_sponsor' | 'exclude_senior' | 'tracker_reminders' | 'weekly_digest'>>) =>
    request<AlertSettings>('/api/alerts/settings', { method: 'PUT', body: JSON.stringify(patch) }),
  ask: (text: string) => request<AskResult>('/api/ask', { method: 'POST', body: JSON.stringify({ text }) }),
  testEmail: () => request<{ sent: boolean; detail: string; mode: string }>('/api/alerts/test', { method: 'POST' }),
  outreach: (id: number) => request<OutreachInfo>(`/api/jobs/${id}/outreach`),
  livePosts: (id: number) => request<LivePosts>(`/api/jobs/${id}/outreach/live`),
  companyReport: (id: number) => request<CompanyReport>(`/api/jobs/${id}/company-report`),
  outreachDrafts: (id: number) => request<{ drafts: OutreachDrafts; drafts_left: number | null }>(`/api/jobs/${id}/outreach/drafts`, { method: 'POST' }),
  reachedOut: (id: number, how: string, contact: string) =>
    request<{ reached_out_on: string; follow_up_on: string; application_id: number }>(`/api/jobs/${id}/outreach/reached`, {
      method: 'POST',
      body: JSON.stringify({ how, contact }),
    }),
  hideJob: (id: number, reason: string, employer = false) =>
    request<{ job_id: number; reason: string; employer: boolean; company: string; tracked: boolean; hidden_same_title?: number; suggest: FeedRuleSuggestion | null }>(`/api/jobs/${id}/hide`, {
      method: 'POST',
      body: JSON.stringify({ reason, employer }),
    }),
  unhideJob: (id: number) => request<{ restored: boolean }>(`/api/jobs/${id}/hide`, { method: 'DELETE' }),
  /** Following employers and saved searches: their new jobs by email and phone (pipeline/watches.py). */
  watches: () => request<Watch[]>('/api/watches'),
  followEmployer: (jobId: number) => request<Watch>('/api/watches', { method: 'POST', body: JSON.stringify({ kind: 'employer', job_id: jobId }) }),
  saveSearch: (query: string, name: string) => request<Watch>('/api/watches', { method: 'POST', body: JSON.stringify({ kind: 'search', query, name }) }),
  editWatch: (id: number, body: { email?: boolean; push?: boolean; name?: string }) =>
    request<Watch>(`/api/watches/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  deleteWatch: (id: number) => request<{ ok: boolean }>(`/api/watches/${id}`, { method: 'DELETE' }),
  jobFollow: (id: number) => request<{ watch_id: number | null; name: string; applied_here?: number }>(`/api/jobs/${id}/follow`),
  followSuggestions: () => request<{ company_key: string; name: string; applied: number; job_id: number }[]>('/api/watches/suggestions'),
  applyEvent: (id: number, event: 'clicked' | 'applied' | 'not_yet' | 'not_fit' | 'dismissed') =>
    request<{ recorded: string }>(`/api/jobs/${id}/apply-event`, { method: 'POST', body: JSON.stringify({ event }) }),
  hidden: () => request<HiddenList>('/api/hidden'),
  addFeedRule: (kind: string, value: string) =>
    request<{ kind: string; value: string; learned: LearnedRules }>('/api/feed-rules', { method: 'POST', body: JSON.stringify({ kind, value }) }),
  dropFeedRule: (kind: string, value: string) =>
    request<{ learned: LearnedRules }>(`/api/feed-rules/${kind}/${encodeURIComponent(value)}`, { method: 'DELETE' }),
  unhideEmployer: (key: string) => request<{ restored: boolean }>(`/api/hidden/employers/${encodeURIComponent(key)}`, { method: 'DELETE' }),
  applyToday: () => request<ApplyToday>('/api/apply/today'),
  applyPrepare: () => request<{ started: boolean; progress: ApplyProgress | null }>('/api/apply/prepare', { method: 'POST' }),
  applyAdd: (jobId: number) => request<ApplyPick>('/api/apply/picks', { method: 'POST', body: JSON.stringify({ job_id: jobId }) }),
  applySkip: (id: number, reason: string) =>
    request<ApplyPick>(`/api/apply/picks/${id}/skip`, { method: 'POST', body: JSON.stringify({ reason }) }),
  applyDone: (id: number) => request<ApplyPick>(`/api/apply/picks/${id}/applied`, { method: 'POST' }),
  applyAnswers: () => request<ApplyAnswersInfo>('/api/apply/answers'),
  saveApplyAnswers: (answers: Record<string, string>) =>
    request<{ answers: Record<string, string>; confirmed: boolean; missing: string[] }>('/api/apply/answers', {
      method: 'PUT',
      body: JSON.stringify({ answers }),
    }),
  rememberAnswer: (label: string, value: string) =>
    request<{ custom: Record<string, string> }>('/api/apply/custom', { method: 'PUT', body: JSON.stringify({ label, value }) }),
  extensionInfo: () => request<ExtensionInfo>('/api/apply/extension'),
  newExtensionKey: (label: string) => request<{ key: string }>('/api/apply/extension', { method: 'POST', body: JSON.stringify({ label }) }),
  deleteExtensionKey: (id: number) => request<{ ok: boolean }>(`/api/apply/extension/${id}`, { method: 'DELETE' }),
  saveTrial: (t: TrialSettings) => request<TrialSettings>('/api/apply/trial', { method: 'PUT', body: JSON.stringify(t) }),
  pushKey: () => request<{ public_key: string }>('/api/push/key'),
  pushStatus: () => request<PushStatus>('/api/push/status'),
  pushSubscribe: (sub: PushSubscriptionJSON, device: string) =>
    request<PushStatus>('/api/push/subscribe', { method: 'POST', body: JSON.stringify({ endpoint: sub.endpoint, keys: sub.keys ?? {}, device }) }),
  pushUnsubscribe: (endpoint: string) => request<PushStatus>('/api/push/unsubscribe', { method: 'POST', body: JSON.stringify({ endpoint }) }),
  pushForget: (id: number) => request<PushStatus>(`/api/push/devices/${id}`, { method: 'DELETE' }),
  pushSettings: (patch: { push_alerts?: boolean; quiet_nights?: boolean }) =>
    request<PushStatus>('/api/push/settings', { method: 'PUT', body: JSON.stringify(patch) }),
  pushTest: () => request<{ sent: number }>('/api/push/test', { method: 'POST' }),
}

export interface OutreachLink {
  kind: 'alumni' | 'past' | 'network' | 'manager' | 'posts' | 'recruiter'
  label: string
  url: string
}

export interface OutreachDrafts {
  email: { subject: string; body: string } | null
  linkedin_note: string | null
  referral: string | null
  follow_up?: string | null
  rejected: { kind: string; problems: string[] }[]
  steering_lines: number
  at?: string
}

export interface LivePost {
  source: 'bluesky'
  author: string
  handle: string
  profile_url: string
  url: string
  text: string
  at: string
  role_match: boolean
}

export interface LivePosts {
  hn: { handle: string | null; profile_url: string | null; comment_url: string; emails: string[] } | null
  team: {
    company_url: string | null
    hiring_manager: { name: string; search: string } | null
    founders: { name: string; role: string; linkedin: string | null; twitter: string | null }[]
  } | null
  bluesky: LivePost[]
}

export interface HiddenList {
  jobs: { job_id: number; reason: string; at: string; title: string; company: string; closed: boolean }[]
  employers: { key: string; name: string; at: string; open_jobs: number }[]
  total_jobs: number
  learned: LearnedRules
}

/** A rule offered after a repeated removal reason: leave a state out, hide senior roles, or a role out of For you. */
export interface FeedRuleSuggestion {
  kind: 'state' | 'level' | 'title'
  value: string
  label: string
  text: string
  count: number
}

export interface LearnedRules {
  states: { code: string; name: string }[]
  hide_senior: boolean
}

export interface ApplyQuestion {
  label: string
  required: boolean
  kind: string
  options: string[]
  value: string
  source: string // "answers" | "rule" | "yours" | "file" | "" (left to you)
  note: string
  heads_up: string
  open?: boolean
  draft?: string
}

export interface Readiness {
  level: 'ok' | 'warn' | 'fail'
  knockouts: { level: string; text: string }[]
  heads_up: string[]
  unanswered: string[]
  todo: string[]
  complete: boolean
}

export interface ApplyPick {
  id: number
  job_id: number
  day: string
  rank: number
  added_by: 'rules' | 'user'
  why: string[]
  status: 'new' | 'preparing' | 'ready' | 'failed' | 'applied' | 'skipped'
  skip_reason: string
  applied_via: string
  outcome: Record<string, unknown> | null
  prepared: {
    cover_letter?: string | null
    rejected?: { kind: string; problems: string[] }[]
    questions?: ApplyQuestion[] | null
    questions_note?: string | null
    tailored?: boolean
    edits?: number
    fit_before?: { core_covered: number; core_total: number } | null
    fit_after?: { core_covered: number; core_total: number } | null
    readiness?: Readiness
    error?: string
  } | null
  job: {
    id: number
    title: string
    company: string
    location: string
    listed_at: string | null
    closed_at: string | null
    no_sponsor: boolean
    sponsors_text: boolean
    h1b_filings: number | null
    min_years: number | null
    pay_min: number | null
    pay_max: number | null
    pay_period: string | null
    pay_currency: string | null
    source: string
  } | null
  apply_url: string
  autofill: boolean
}

export interface ApplyProgress {
  running: boolean
  done: number
  error: string
}

export interface ApplyToday {
  day: string
  has_resume: boolean
  picks: ApplyPick[]
  answers_confirmed: boolean
  answers_missing: string[]
  preps_left: number
  progress: ApplyProgress | null
  applied_this_week: number
  has_extension: boolean
}

export interface ApplyAnswersInfo {
  answers: Record<string, string>
  custom: Record<string, string>
  confirmed: boolean
  missing: string[]
  fields: { key: string; label: string; kind: string; help: string; visa: boolean }[]
}

export interface TrialSettings {
  auto_submit: boolean
  per_day: number
  gap_seconds: number
}

export interface ExtensionInfo {
  keys: { id: number; label: string; created_at: string; last_used_at: string | null }[]
  trial: TrialSettings
  auto_submitted_today: number
  trial_max_per_day: number
}

export interface OutreachInfo {
  links: OutreachLink[]
  school: string
  manager_titles: string[]
  has_resume: boolean
  described: boolean
  drafts: OutreachDrafts | null
  drafts_left: number | null
  hunter: boolean
  reached_out_on: string | null
  follow_up_on: string | null
}

export interface PushDevice {
  id: number
  device: string
  created_at: string
  last_ok_at: string | null
  endpoint_host: string | null
  endpoint_key?: string
}

export interface PushStatus {
  push_alerts: boolean
  quiet_nights: boolean
  devices: PushDevice[]
}

export function timeAgo(iso: string): string {
  const minutes = Math.max(0, Math.round((Date.now() - new Date(iso).getTime()) / 60_000))
  if (minutes < 1) return 'just now'
  if (minutes < 60) return `${minutes} min ago`
  const hours = Math.round(minutes / 60)
  if (hours < 48) return `${hours} h ago`
  return `${Math.round(hours / 24)} d ago`
}

/** When a job went live. A window ("in the last 6 h", "20 min–6 h ago") when we found it after a gap in
 * checking (the server was off) and the company gives no exact time, else a single time. */
export function postedText(listed: string, until: string | null): string {
  if (!until) return timeAgo(listed)
  const span = (iso: string) => timeAgo(iso).replace(/ ago$/, '')
  const untilMinutes = (Date.now() - new Date(until).getTime()) / 60_000
  if (untilMinutes < 5) return `in the last ${span(listed)}`
  // Both ends can round to the same text ("40 d–40 d ago"): then one figure says it.
  return span(until) === span(listed) ? timeAgo(listed) : `${span(until)}–${span(listed)} ago`
}

export const WINDOW_HINT = 'The company gives no exact time and we found this after a gap in checking, so it went live somewhere in this window.'

export function formatDateTime(iso: string): string {
  return new Date(iso).toLocaleString(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
}

export const STATUS_STYLES: Record<AppStatus, string> = {
  saved: 'bg-slate-100 text-slate-700',
  applied: 'bg-sky-100 text-sky-800',
  assessment: 'bg-violet-100 text-violet-800',
  interviewing: 'bg-amber-100 text-amber-800',
  offer: 'bg-emerald-100 text-emerald-800',
  rejected: 'bg-red-100 text-red-700',
  withdrawn: 'bg-slate-100 text-slate-500',
  ghosted: 'bg-slate-200 text-slate-600',
}

// Job boards whose terms ask for a link back to them (2026-12-21): the job panel links the source name.
export const SOURCE_LINKS: Record<string, string> = {
  himalayas: 'https://himalayas.app',
  jobicy: 'https://jobicy.com',
  remotive: 'https://remotive.com',
}

export const SOURCE_LABELS: Record<string, string> = {
  greenhouse: 'Greenhouse',
  lever: 'Lever',
  ashby: 'Ashby',
  workday: 'Workday',
  smartrecruiters: 'SmartRecruiters',
  workable: 'Workable',
  amazon: 'Amazon',
  microsoft: 'Microsoft',
  google: 'Google',
  apple: 'Apple',
  oracle_hcm: 'Oracle HCM',
  icims: 'iCIMS',
  eightfold: 'Eightfold',
  successfactors: 'SuccessFactors',
  rippling: 'Rippling',
  gem: 'Gem',
  polymer: 'Polymer',
  jazzhr: 'JazzHR',
  bamboohr: 'BambooHR',
  recruitee: 'Recruitee',
  breezy: 'Breezy HR',
  pinpoint: 'Pinpoint',
  simplify: 'SimplifyJobs',
  themuse: 'The Muse',
  workable_search: 'Workable job search',
  remotive: 'Remotive',
  remoteok: 'RemoteOK',
  himalayas: 'Himalayas',
  jobicy: 'Jobicy',
  nystatejobs: 'NY State Jobs',
  ukg: 'UKG Pro Recruiting',
  brassring: 'BrassRing',
  peopleadmin: 'PeopleAdmin (university jobs)',
  adzuna: 'Adzuna',
  jsearch: 'Google Jobs',
  adp: 'ADP',
  avature: 'Avature',
  bullhorn: 'Bullhorn',
  comeet: 'Comeet',
  hackernews: 'Hacker News',
  jibe: 'iCIMS (Jibe)',
  jobdiva: 'JobDiva',
  jobvite: 'Jobvite',
  manatal: 'Manatal',
  paylocity: 'Paylocity',
  phenom: 'Phenom',
  radancy: 'Radancy',
  taleo: 'Taleo',
  website: 'company website',
  yc: 'Y Combinator',
  zoho: 'Zoho Recruit',
}

/** After logging out or deleting the account: show the login screen at once.
 * `clear()` removed the watched ['me'] query, so the null set afterwards went into a new query nobody watched,
 * and the login screen appeared only 15-25 s later. Set ['me'] first, then drop every other query. */
/** Saved searches, filters and prompts in this browser belong to one account: when another one signs in here, they're
 *  cleared first, so it never inherits the last person's search (2026-12-20 checkup). Called while rendering, before
 *  the Feed reads them. */
export function claimBrowserFor(userId: number) {
  try {
    const owner = localStorage.getItem('freshjobs.owner')
    if (owner === String(userId)) return
    if (owner !== null) {
      for (const k of Object.keys(localStorage)) if (k.startsWith('freshjobs.')) localStorage.removeItem(k)
    }
    localStorage.setItem('freshjobs.owner', String(userId))
  } catch {
    // storage blocked: nothing kept, nothing to clear
  }
}

export function showLoginScreen(queryClient: QueryClient) {
  // Not ['me']: cancelling a refetch in flight would restore the logged-in user after the null below.
  queryClient.cancelQueries({ predicate: (q) => q.queryKey[0] !== 'me' })
  queryClient.setQueryData(['me'], null)
  queryClient.removeQueries({ predicate: (q) => q.queryKey[0] !== 'me' })
}
