import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { QrCode } from './QrCode'
import { type ReactNode, useEffect, useState } from 'react'
import { type AlertFrequency, type AlertSettings, api, type PushStatus, showLoginScreen, type User, type Watch } from '../api'
import { Toggle } from './ui'

const FREQUENCIES: { value: AlertFrequency; label: string; hint: string }[] = [
  { value: 'instant', label: 'As they come in', hint: 'At most one email an hour' },
  { value: 'hourly', label: 'Hourly digest', hint: 'Once an hour, if there’s anything new' },
  { value: 'daily', label: 'Daily digest', hint: 'Each morning at 8 am Eastern' },
]

function Card({ icon, title, hint, children }: { icon: string; title: string; hint?: string; children: ReactNode }) {
  return (
    <section className="rounded-3xl bg-white p-5 shadow-sm ring-1 ring-slate-200/70 sm:p-6">
      <div className="mb-4 flex items-start gap-3">
        <span className="flex h-10 w-10 shrink-0 items-center justify-center rounded-2xl bg-gradient-to-br from-brand-50 to-violet-100 text-xl" aria-hidden>{icon}</span>
        <div>
          <h2 className="font-display text-lg font-bold text-slate-900">{title}</h2>
          {hint && <p className="text-sm text-slate-500">{hint}</p>}
        </div>
      </div>
      {children}
    </section>
  )
}

/** The banner shown until the user confirms their email (alerts need it). */
export function VerifyEmailBanner({ user }: { user: User }) {
  const resend = useMutation({ mutationFn: api.resendVerification })
  if (user.email_verified) return null
  return (
    <div className="mb-4 flex flex-wrap items-center gap-3 rounded-2xl bg-amber-50 px-4 py-3 text-sm text-amber-900 ring-1 ring-amber-200">
      <span aria-hidden>✉️</span>
      <span className="flex-1">
        Confirm <b>{user.email}</b> to switch on job alerts: we sent you a link.
      </span>
      <button
        onClick={() => resend.mutate()}
        disabled={resend.isPending || resend.isSuccess}
        className="rounded-full bg-white px-3.5 py-1.5 font-semibold text-amber-900 ring-1 ring-amber-300 hover:bg-amber-100 disabled:opacity-60"
      >
        {resend.isSuccess ? (resend.data?.sent ? 'Sent ✓' : 'Couldn’t send (email isn’t set up)') : resend.isPending ? 'Sending…' : 'Resend link'}
      </button>
    </div>
  )
}

/** Job alerts: off until switched on; frequency, minimum match, daily cap, sponsorship and seniority, preview. */
export function AlertsCard() {
  const queryClient = useQueryClient()
  const settings = useQuery({ queryKey: ['alert-settings'], queryFn: api.alertSettings })
  const [preview, setPreview] = useState(false)
  const [dragScore, setDragScore] = useState<number | null>(null) // the slider while it moves (saved on release)
  const save = useMutation({
    mutationFn: api.saveAlertSettings,
    onSuccess: (data) => queryClient.setQueryData(['alert-settings'], data),
  })
  const test = useMutation({ mutationFn: api.testEmail })
  const s = settings.data
  if (!s) return <Card icon="🔔" title="Job alerts"><div className="skeleton h-24" /></Card>
  const set = (patch: Partial<AlertSettings>) => save.mutate(patch)
  const off = !s.email_alerts

  return (
    <Card icon="🔔" title="Job alerts" hint="New jobs for your roles, by email, the moment you want them. Off until you switch it on.">
      <div className={`flex flex-col gap-3 rounded-2xl p-4 ring-1 sm:flex-row sm:items-center sm:gap-4 transition ${s.email_alerts ? 'bg-gradient-to-r from-emerald-50 to-teal-50 ring-emerald-200' : 'bg-slate-50 ring-slate-200'}`}>
        <div className="min-w-0 flex-1">
          <p className="font-display font-bold text-slate-900">{s.email_alerts ? 'Alerts are on' : 'Alerts are off'}</p>
          <p className="text-sm text-slate-600">
            {s.email_alerts ? <>Sending to <b>{s.email}</b>{s.last_alert_at ? ` · last one ${new Date(s.last_alert_at).toLocaleString()}` : ''}</> : 'Switch on to get new matching jobs by email.'}
          </p>
        </div>
        <button
          onClick={() => set({ email_alerts: !s.email_alerts })}
          disabled={save.isPending || (!s.email_verified && off)}
          title={!s.email_verified && off ? 'Confirm your email first' : undefined}
          className={`rounded-full px-5 py-2.5 text-sm font-bold shadow-sm transition disabled:opacity-50 ${
            s.email_alerts ? 'bg-white text-slate-700 ring-1 ring-slate-300 hover:bg-slate-50' : 'bg-gradient-to-r from-brand-600 to-violet-600 text-white hover:brightness-110'
          }`}
        >
          {s.email_alerts ? 'Turn off' : 'Turn on alerts'}
        </button>
      </div>
      {!s.email_verified && <p className="mt-2 text-sm text-amber-700">Confirm your email address to switch alerts on.</p>}
      {save.data?.confirmation_sent && <p className="mt-2 text-sm text-emerald-700">✓ We emailed you a confirmation.</p>}
      {save.isError && <p className="mt-2 text-sm text-rose-700">{(save.error as Error).message}</p>}
      {s.email_mode !== 'on' && (
        <p className="mt-2 rounded-xl bg-slate-50 px-3 py-2 text-xs text-slate-500 ring-1 ring-slate-200">
          {s.email_mode === 'test' ? 'Test mode: emails go to a local test mail server, not to real inboxes.' : 'Email sending isn’t set up on this server yet.'}
        </p>
      )}

      <label className="mt-3 flex items-start gap-2 rounded-xl bg-white px-3.5 py-2.5 text-sm ring-1 ring-slate-200">
        <input type="checkbox" checked={s.weekly_digest} disabled={save.isPending} onChange={(e) => set({ weekly_digest: e.target.checked })} className="mt-0.5 accent-brand-600" />
        <span>
          <span className="font-semibold text-slate-900">Weekly digest on Sundays</span>
          <span className="block text-xs text-slate-500">One email with the week's best new matches for your roles, what the employers you follow posted, and where your applications stand. Separate from the alerts above.</span>
        </span>
      </label>

      <div className="mt-5 grid gap-5 sm:grid-cols-2">
        <div>
          <p className="mb-2 text-sm font-semibold text-slate-700">How often</p>
          <div className="space-y-2">
            {FREQUENCIES.map((f) => (
              <button
                key={f.value}
                onClick={() => set({ alert_frequency: f.value })}
                className={`flex w-full items-center gap-3 rounded-xl px-3.5 py-2.5 text-left ring-1 transition ${
                  s.alert_frequency === f.value ? 'bg-brand-50 ring-2 ring-brand-500' : 'bg-white ring-slate-200 hover:ring-slate-300'
                }`}
              >
                <span className={`h-4 w-4 shrink-0 rounded-full border-2 ${s.alert_frequency === f.value ? 'border-[5px] border-brand-600' : 'border-slate-300'}`} />
                <span>
                  <span className="block text-sm font-semibold text-slate-900">{f.label}</span>
                  <span className="block text-xs text-slate-500">{f.hint}</span>
                </span>
              </button>
            ))}
          </div>
        </div>
        <div className="space-y-4">
          <div>
            <p className="mb-1 flex items-baseline justify-between text-sm font-semibold text-slate-700">
              Only strong resume matches
              <span className="font-display text-brand-700">{(dragScore ?? s.alert_min_score) ? `${dragScore ?? s.alert_min_score}%+` : 'Any'}</span>
            </p>
            <input
              type="range"
              min={0}
              max={90}
              step={5}
              value={dragScore ?? s.alert_min_score ?? 0}
              onChange={(e) => setDragScore(Number(e.target.value))}
              onMouseUp={(e) => { set({ alert_min_score: Number((e.target as HTMLInputElement).value) || null }); setDragScore(null) }}
              onKeyUp={(e) => { if (e.key.startsWith('Arrow') || ['Home', 'End', 'PageUp', 'PageDown'].includes(e.key)) { set({ alert_min_score: Number((e.target as HTMLInputElement).value) || null }); setDragScore(null) } }}
              onTouchEnd={(e) => { set({ alert_min_score: Number((e.target as HTMLInputElement).value) || null }); setDragScore(null) }}
              className="w-full accent-brand-600"
              aria-label="Minimum resume match"
            />
            <p className="text-xs text-slate-500">Uses your resume in My profile. Leave at “Any” to get every new job for your roles.</p>
          </div>
          <label className="block">
            <span className="mb-1 block text-sm font-semibold text-slate-700">Pay at least</span>
            <select
              value={s.alert_min_pay ?? 0}
              onChange={(e) => set({ alert_min_pay: Number(e.target.value) || null })}
              className="w-full rounded-xl border-0 bg-slate-50 px-3 py-2.5 text-sm ring-1 ring-slate-200 focus:ring-2 focus:ring-brand-500"
              aria-label="Minimum pay a year"
            >
              {[0, 60000, 80000, 100000, 120000, 150000, 180000, 200000].map((v) => (
                <option key={v} value={v}>{v ? `$${v / 1000}K a year` : 'Any pay'}</option>
              ))}
            </select>
            <span className="mt-1 block text-xs text-slate-500">Leaves out jobs that state pay below this. Jobs that don't say are still sent.</span>
          </label>
          <label className="block">
            <span className="mb-1 block text-sm font-semibold text-slate-700">At most</span>
            <select
              value={s.alert_daily_cap}
              onChange={(e) => set({ alert_daily_cap: Number(e.target.value) })}
              className="w-full rounded-xl border-0 bg-slate-50 px-3 py-2.5 text-sm ring-1 ring-slate-200 focus:ring-2 focus:ring-brand-500"
            >
              {[1, 3, 5, 10, 20].map((n) => (
                <option key={n} value={n}>{n} email{n > 1 ? 's' : ''} a day</option>
              ))}
            </select>
          </label>
          <div className="space-y-1">
            <Toggle label="Leave out jobs that rule out sponsorship" checked={s.hide_no_sponsor} onChange={(v) => set({ hide_no_sponsor: v })} />
            <Toggle label="Leave out senior roles" checked={s.exclude_senior} onChange={(v) => set({ exclude_senior: v })} />
          </div>
        </div>
      </div>

      <p className="mt-4 text-sm text-slate-500">
        For your roles: <b className="text-slate-700">{s.roles.join(', ') || 'none yet'}</b> (change them in the “Your roles” bar on the Feed).
      </p>
      <div className="mt-4 flex flex-wrap items-center gap-2 border-t border-slate-100 pt-4">
        <button onClick={() => setPreview(!preview)} className="rounded-full bg-white px-4 py-2 text-sm font-semibold text-brand-700 ring-1 ring-brand-200 hover:bg-brand-50">
          {preview ? 'Hide preview' : '👀 Preview an alert'}
        </button>
        <button
          onClick={() => test.mutate()}
          disabled={test.isPending || s.email_mode === 'off'}
          className="rounded-full bg-white px-4 py-2 text-sm font-semibold text-slate-700 ring-1 ring-slate-200 hover:bg-slate-50 disabled:opacity-40"
        >
          {test.isPending ? 'Sending…' : 'Send me a test email'}
        </button>
        {test.data && <span className={`text-sm ${test.data.sent ? 'text-emerald-700' : 'text-rose-700'}`}>{test.data.sent ? 'Sent ✓' : test.data.detail}</span>}
      </div>
      {preview && (
        <iframe
          title="Alert email preview"
          src="/api/alerts/preview"
          className="mt-4 h-[640px] w-full rounded-2xl bg-[#f5f3ff] ring-1 ring-slate-200"
        />
      )}
    </Card>
  )
}

function keyBytes(base64url: string): Uint8Array<ArrayBuffer> {
  const pad = '='.repeat((4 - (base64url.length % 4)) % 4)
  const raw = atob((base64url + pad).replace(/-/g, '+').replace(/_/g, '/'))
  const out = new Uint8Array(new ArrayBuffer(raw.length))
  for (let i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i)
  return out
}

function deviceLabel(): string {
  const ua = navigator.userAgent
  const os = /iPhone/.test(ua) ? 'iPhone' : /iPad/.test(ua) ? 'iPad' : /Android/.test(ua) ? 'Android phone' : /Mac/.test(ua) ? 'Mac' : /Windows/.test(ua) ? 'Windows PC' : 'Computer'
  const browser = /Edg\//.test(ua) ? 'Edge' : /Firefox\//.test(ua) ? 'Firefox' : /Chrome\//.test(ua) ? 'Chrome' : /Safari\//.test(ua) ? 'Safari' : 'browser'
  return `${os} · ${browser}`
}

const isIos = () => /iPhone|iPad|iPod/.test(navigator.userAgent)
const isInstalled = () => window.matchMedia?.('(display-mode: standalone)').matches || (navigator as Navigator & { standalone?: boolean }).standalone === true
const pushSupported = () => 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window && window.isSecureContext

/** Turn on phone (or desktop) notifications for new jobs: a web push subscription for this browser. */
export function PhoneNotificationsCard() {
  const queryClient = useQueryClient()
  const status = useQuery({ queryKey: ['push-status'], queryFn: api.pushStatus })
  const [endpoint, setEndpoint] = useState<string | null>(null)
  const [endpointKey, setEndpointKey] = useState<string | null>(null)
  useEffect(() => {
    // the same short hash the server lists per device, so "On for this device" means this browser
    if (!endpoint || !crypto?.subtle) return setEndpointKey(null)
    crypto.subtle.digest('SHA-256', new TextEncoder().encode(endpoint)).then((b) =>
      setEndpointKey([...new Uint8Array(b)].map((x) => x.toString(16).padStart(2, '0')).join('').slice(0, 16)))
  }, [endpoint])
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [note, setNote] = useState('')
  const setStatus = (data: PushStatus) => queryClient.setQueryData(['push-status'], data)

  useEffect(() => {
    if (!pushSupported()) return
    navigator.serviceWorker.getRegistration().then((reg) => reg?.pushManager.getSubscription()).then((sub) => setEndpoint(sub?.endpoint ?? null)).catch(() => {})
  }, [])

  const s = status.data
  const supported = pushSupported()
  const needsInstall = isIos() && !isInstalled()

  async function enable() {
    setBusy(true); setError(''); setNote('')
    try {
      const permission = await Notification.requestPermission()
      if (permission !== 'granted') throw new Error('Notifications are blocked for this site. Allow them in your browser or phone settings, then try again.')
      const reg = (await navigator.serviceWorker.getRegistration()) ?? (await navigator.serviceWorker.register('/sw.js'))
      await navigator.serviceWorker.ready
      const { public_key } = await api.pushKey()
      let sub = await reg.pushManager.getSubscription()
      if (!sub) sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: keyBytes(public_key) })
      setStatus(await api.pushSubscribe(sub.toJSON(), deviceLabel()))
      setEndpoint(sub.endpoint)
      setNote('✓ Notifications are on for this device.')
    } catch (e) {
      setError((e as Error).message || 'Could not switch notifications on.')
    } finally {
      setBusy(false)
    }
  }

  async function disableHere() {
    setBusy(true); setError(''); setNote('')
    try {
      const reg = await navigator.serviceWorker.getRegistration()
      const sub = await reg?.pushManager.getSubscription()
      if (sub) {
        setStatus(await api.pushUnsubscribe(sub.endpoint))
        await sub.unsubscribe()
      }
      setEndpoint(null)
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setBusy(false)
    }
  }

  async function test() {
    setBusy(true); setError(''); setNote('')
    try {
      const r = await api.pushTest()
      setNote(`✓ Sent to ${r.sent} device${r.sent === 1 ? '' : 's'}. It should pop up in a few seconds.`)
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setBusy(false)
    }
  }

  async function save(patch: { push_alerts?: boolean; quiet_nights?: boolean }) {
    setError('')
    try { setStatus(await api.pushSettings(patch)) } catch (e) { setError((e as Error).message) }
  }

  if (!s) return <Card icon="📱" title="Phone notifications"><div className="skeleton h-20" /></Card>
  const here = !!endpointKey && s.devices.some((d) => d.endpoint_key === endpointKey)
  const on = s.push_alerts && s.devices.length > 0

  return (
    <Card icon="📱" title="Phone notifications" hint="A ping on your phone the moment a new job for your roles shows up, so you can apply while you're out.">
      {needsInstall ? (
        <div className="rounded-2xl bg-amber-50 p-4 text-sm text-amber-900 ring-1 ring-amber-200">
          <p className="font-semibold">On iPhone, add FreshJobs to your Home Screen first</p>
          <p className="mt-1">Tap the Share button <span aria-hidden>⬆️</span> in Safari, then <b>Add to Home Screen</b>. Open FreshJobs from the new icon and come back here to switch notifications on (Apple allows them only for Home Screen apps, iOS 16.4 or later).</p>
        </div>
      ) : !supported ? (
        <p className="rounded-2xl bg-slate-50 p-4 text-sm text-slate-600 ring-1 ring-slate-200">This browser can't show notifications. On Android use Chrome; on iPhone add FreshJobs to your Home Screen from Safari.</p>
      ) : (
        <div className={`flex flex-col gap-3 rounded-2xl p-4 ring-1 sm:flex-row sm:items-center sm:gap-4 ${here && on ? 'bg-gradient-to-r from-emerald-50 to-teal-50 ring-emerald-200' : 'bg-slate-50 ring-slate-200'}`}>
          <div className="min-w-0 flex-1">
            <p className="font-display font-bold text-slate-900">{here ? (on ? 'On for this device' : 'Paused') : 'Off on this device'}</p>
            <p className="text-sm text-slate-600">{here ? 'New jobs for your roles, at most 30 a day.' : 'Switch on, then allow notifications when your browser asks.'}</p>
          </div>
          {here ? (
            <div className="flex flex-wrap gap-2">
              <button onClick={test} disabled={busy || !on} className="rounded-full bg-white px-4 py-2 text-sm font-semibold text-slate-700 ring-1 ring-slate-300 hover:bg-slate-50 disabled:opacity-50">Send a test</button>
              <button onClick={disableHere} disabled={busy} className="rounded-full bg-white px-4 py-2 text-sm font-semibold text-slate-700 ring-1 ring-slate-300 hover:bg-slate-50 disabled:opacity-50">Turn off here</button>
            </div>
          ) : (
            <button onClick={enable} disabled={busy} className="rounded-full bg-gradient-to-r from-brand-600 to-violet-600 px-5 py-2.5 text-sm font-bold text-white shadow-sm hover:brightness-110 disabled:opacity-50">
              {busy ? 'Switching on…' : 'Turn on notifications'}
            </button>
          )}
        </div>
      )}
      {note && <p className="mt-2 text-sm text-emerald-700">{note}</p>}
      {error && <p className="mt-2 text-sm text-rose-700">{error}</p>}

      {s.devices.length > 0 && (
        <div className="mt-5 space-y-4">
          <Toggle checked={s.push_alerts} onChange={(v) => save({ push_alerts: v })} label={<span><span className="block font-semibold text-slate-800">Send new-job notifications</span><span className="block text-xs text-slate-500">Pause them on every device without removing it.</span></span>} />
          <Toggle checked={s.quiet_nights} onChange={(v) => save({ quiet_nights: v })} label={<span><span className="block font-semibold text-slate-800">Quiet at night</span><span className="block text-xs text-slate-500">Nothing between 11 PM and 7 AM Eastern; the morning brings one summary.</span></span>} />
          <div>
            <p className="mb-2 text-sm font-semibold text-slate-700">Devices</p>
            <ul className="divide-y divide-slate-100 rounded-2xl ring-1 ring-slate-200">
              {s.devices.map((d) => (
                <li key={d.id} className="flex items-center gap-3 px-4 py-2.5 text-sm">
                  <span className="min-w-0 flex-1">
                    <span className="block font-medium text-slate-900">{d.device}</span>
                    <span className="block text-xs text-slate-500">Added {new Date(d.created_at).toLocaleDateString()}{d.last_ok_at ? ` · last ping ${new Date(d.last_ok_at).toLocaleString()}` : ''}</span>
                  </span>
                  <button onClick={async () => { try { setStatus(await api.pushForget(d.id)) } catch (e) { setError((e as Error).message) } }} className="text-xs font-semibold text-rose-600 hover:underline">Remove</button>
                </li>
              ))}
            </ul>
          </div>
        </div>
      )}
    </Card>
  )
}


/** Email status and changing the password. */
export function AccountCard({ user }: { user: User }) {
  const [current, setCurrent] = useState('')
  const [next, setNext] = useState('')
  const change = useMutation({
    mutationFn: () => api.changePassword(current, next),
    onSuccess: () => {
      setCurrent('')
      setNext('')
    },
  })
  const input = 'w-full rounded-xl border-0 bg-slate-50 px-3.5 py-2.5 text-sm ring-1 ring-slate-200 focus:bg-white focus:outline-none focus:ring-2 focus:ring-brand-500'
  return (
    <Card icon="🔐" title="Account" hint="Your login. Only you can see your resume, roles, tracker and alerts.">
      <div className="flex flex-wrap items-center gap-3 rounded-2xl bg-slate-50 p-4 ring-1 ring-slate-200">
        <span className="flex h-11 w-11 items-center justify-center rounded-full bg-gradient-to-br from-brand-500 to-fuchsia-500 font-display text-lg font-bold text-white">
          {(user.name || user.email)[0].toUpperCase()}
        </span>
        <div className="min-w-0 flex-1">
          <p className="truncate font-semibold text-slate-900">{user.name || user.email}</p>
          <p className="truncate text-sm text-slate-500">{user.email}</p>
        </div>
        <span className={`rounded-full px-2.5 py-1 text-xs font-bold ${user.email_verified ? 'bg-emerald-100 text-emerald-800' : 'bg-amber-100 text-amber-800'}`}>
          {user.email_verified ? '✓ Email confirmed' : 'Email not confirmed'}
        </span>
        {user.is_admin && <span className="rounded-full bg-brand-100 px-2.5 py-1 text-xs font-bold text-brand-800">Admin</span>}
      </div>
      <form
        onSubmit={(e) => {
          e.preventDefault()
          change.mutate()
        }}
        className="mt-4 grid gap-3 sm:grid-cols-[1fr_1fr_auto] sm:items-end"
      >
        <label className="block text-sm">
          <span className="mb-1 block font-semibold text-slate-700">Current password</span>
          <input type="password" required value={current} onChange={(e) => setCurrent(e.target.value)} autoComplete="current-password" className={input} />
        </label>
        <label className="block text-sm">
          <span className="mb-1 block font-semibold text-slate-700">New password</span>
          <input type="password" required minLength={8} value={next} onChange={(e) => setNext(e.target.value)} autoComplete="new-password" className={input} />
        </label>
        <button disabled={change.isPending} className="rounded-xl bg-slate-900 px-4 py-2.5 text-sm font-semibold text-white hover:bg-slate-800 disabled:opacity-60">
          {change.isPending ? 'Saving…' : 'Change password'}
        </button>
      </form>
      {change.isSuccess && <p className="mt-2 text-sm text-emerald-700">✓ Password changed. Other devices were logged out.</p>}
      {change.isError && <p className="mt-2 text-sm text-rose-700">{(change.error as Error).message}</p>}
      <TwoFactorSection />
      {!user.is_admin && <DeleteAccount />}
    </Card>
  )
}


/** Second login step: an authenticator-app code after the password. Setup: password -> key to add to the app ->
 * a code from the app -> recovery codes shown once. */
function TwoFactorSection() {
  const queryClient = useQueryClient()
  const { data: status } = useQuery({ queryKey: ['two-factor'], queryFn: api.twoFactor })
  const [password, setPassword] = useState('')
  const [code, setCode] = useState('')
  const [setup, setSetup] = useState<{ secret: string; uri: string } | null>(null)
  const [codes, setCodes] = useState<string[] | null>(null)
  const [turningOff, setTurningOff] = useState(false)
  const done = () => {
    setPassword('')
    setCode('')
    void queryClient.invalidateQueries({ queryKey: ['two-factor'] })
    void queryClient.invalidateQueries({ queryKey: ['me'] })
  }
  const start = useMutation({ mutationFn: () => api.twoFactorSetup(password), onSuccess: (r) => { setSetup(r); setPassword('') } })
  const enable = useMutation({
    mutationFn: () => api.twoFactorEnable(code),
    onSuccess: (r) => { setCodes(r.recovery_codes); setSetup(null); done() },
  })
  const disable = useMutation({
    mutationFn: () => api.twoFactorDisable(password, code),
    onSuccess: () => { setTurningOff(false); setCodes(null); done() },
  })
  const newCodes = useMutation({
    mutationFn: () => api.twoFactorNewCodes(password, code),
    onSuccess: (r) => { setCodes(r.recovery_codes); setTurningOff(false); done() },
  })
  const error = [start, enable, disable, newCodes].find((m) => m.isError)?.error as Error | undefined
  const input = 'min-w-48 flex-1 rounded-xl border-0 bg-slate-50 px-3.5 py-2.5 text-sm ring-1 ring-slate-200 focus:bg-white focus:outline-none focus:ring-2 focus:ring-brand-500'
  const button = 'rounded-xl bg-slate-900 px-4 py-2.5 text-sm font-semibold text-white hover:bg-slate-800 disabled:opacity-60'
  if (!status) return null
  return (
    <div className="mt-6 rounded-2xl p-4 ring-1 ring-slate-200">
      <div className="flex flex-wrap items-center gap-2">
        <p className="font-semibold text-slate-900">Second login step</p>
        <span className={`rounded-full px-2.5 py-0.5 text-xs font-bold ${status.enabled ? 'bg-emerald-100 text-emerald-800' : 'bg-slate-100 text-slate-600'}`}>
          {status.enabled ? `On · ${status.recovery_left} recovery codes left` : 'Off'}
        </span>
      </div>
      <p className="text-sm text-slate-500">
        After your password, FreshJobs asks for a 6-digit code from an authenticator app on your phone (Google Authenticator,
        Microsoft Authenticator, 1Password…), so a stolen password alone can't get in.
      </p>

      {codes && (
        <div className="mt-3 rounded-xl bg-amber-50 p-3 text-sm text-amber-900 ring-1 ring-amber-200">
          <p className="font-semibold">Save these recovery codes now. Each works once if you lose your phone; they won't be shown again.</p>
          <p className="mt-2 grid grid-cols-2 gap-1 font-mono sm:grid-cols-4">{codes.map((c) => <span key={c}>{c}</span>)}</p>
          <button onClick={() => setCodes(null)} className="mt-2 font-semibold underline">I saved them</button>
        </div>
      )}

      {!status.enabled && !setup && (
        <form onSubmit={(e) => { e.preventDefault(); start.mutate() }} className="mt-3 flex flex-wrap gap-2">
          <input type="password" required value={password} onChange={(e) => setPassword(e.target.value)} placeholder="Your password" autoComplete="current-password" className={input} />
          <button disabled={start.isPending} className={button}>{start.isPending ? 'Starting…' : 'Set it up'}</button>
        </form>
      )}

      {!status.enabled && setup && (
        <form onSubmit={(e) => { e.preventDefault(); enable.mutate() }} className="mt-3 space-y-2 text-sm">
          <p>1. In your authenticator app, add an account and <b>scan this code</b> (Microsoft Authenticator: <b>+</b> → <b>Other account</b>; on this phone you can <a href={setup.uri} className="font-semibold text-brand-700 underline">open it in the app</a> instead):</p>
          <QrCode text={setup.uri} label="QR code for your authenticator app" />
          <p className="text-slate-500">Can't scan? Type this setup key instead (letters A–Z and digits 2–7 only):</p>
          <p className="break-all rounded-lg bg-slate-50 px-3 py-2 font-mono text-base tracking-wider ring-1 ring-slate-200">{setup.secret.match(/.{1,4}/g)?.join(' ')}</p>
          <p>2. Type the 6-digit code it shows:</p>
          <div className="flex flex-wrap gap-2">
            <input value={code} onChange={(e) => setCode(e.target.value)} placeholder="123456" inputMode="numeric" autoComplete="one-time-code" required className={input} />
            <button disabled={enable.isPending} className={button}>{enable.isPending ? 'Checking…' : 'Turn on'}</button>
            <button type="button" onClick={() => setSetup(null)} className="px-2 text-sm font-semibold text-slate-500">Cancel</button>
          </div>
        </form>
      )}

      {status.enabled && !turningOff && (
        <button onClick={() => setTurningOff(true)} className="mt-3 rounded-full bg-white px-4 py-2 text-sm font-semibold text-slate-700 ring-1 ring-slate-200 hover:bg-slate-50">
          Turn off or get new recovery codes…
        </button>
      )}
      {status.enabled && turningOff && (
        <form onSubmit={(e) => e.preventDefault()} className="mt-3 flex flex-wrap gap-2">
          <input type="password" required value={password} onChange={(e) => setPassword(e.target.value)} placeholder="Your password" autoComplete="current-password" className={input} />
          <input value={code} onChange={(e) => setCode(e.target.value)} placeholder="Code or recovery code" autoComplete="one-time-code" required className={input} />
          <button type="button" disabled={newCodes.isPending || !password || !code} onClick={() => newCodes.mutate()} className={button}>New recovery codes</button>
          <button type="button" disabled={disable.isPending || !password || !code} onClick={() => disable.mutate()} className="rounded-xl bg-rose-600 px-4 py-2.5 text-sm font-semibold text-white hover:bg-rose-700 disabled:opacity-60">Turn off</button>
          <button type="button" onClick={() => setTurningOff(false)} className="px-2 text-sm font-semibold text-slate-500">Cancel</button>
        </form>
      )}
      {error && <p className="mt-2 text-sm text-rose-700">{error.message}</p>}
    </div>
  )
}


/** Delete my account: everything goes (resume, roles, tracker, scores, alerts). Needs the password. */
function DeleteAccount() {
  const queryClient = useQueryClient()
  const [open, setOpen] = useState(false)
  const [password, setPassword] = useState('')
  const del = useMutation({
    mutationFn: () => api.deleteAccount(password),
    onSuccess: () => showLoginScreen(queryClient),
  })
  return (
    <div className="mt-6 rounded-2xl p-4 ring-1 ring-rose-200">
      <p className="font-semibold text-rose-800">Delete my account</p>
      <p className="text-sm text-slate-500">Removes your resume, roles, tracker, scores and alerts for good.</p>
      {open ? (
        <form
          onSubmit={(e) => {
            e.preventDefault()
            del.mutate()
          }}
          className="mt-3 flex flex-wrap items-center gap-2"
        >
          <input type="password" required value={password} onChange={(e) => setPassword(e.target.value)} placeholder="Your password, to confirm" autoComplete="current-password"
            className="min-w-56 flex-1 rounded-xl border-0 bg-slate-50 px-3.5 py-2.5 text-sm ring-1 ring-slate-200 focus:outline-none focus:ring-2 focus:ring-rose-400" />
          <button disabled={del.isPending} className="rounded-xl bg-rose-600 px-4 py-2.5 text-sm font-bold text-white hover:bg-rose-700 disabled:opacity-60">{del.isPending ? 'Deleting…' : 'Delete everything'}</button>
          <button type="button" onClick={() => setOpen(false)} className="px-2 text-sm font-semibold text-slate-500">Cancel</button>
          {del.isError && <p className="w-full text-sm text-rose-700">{(del.error as Error).message}</p>}
        </form>
      ) : (
        <button onClick={() => setOpen(true)} className="mt-3 rounded-full bg-white px-4 py-2 text-sm font-semibold text-rose-700 ring-1 ring-rose-200 hover:bg-rose-50">Delete my account…</button>
      )}
    </div>
  )
}

const REASON_LABELS: Record<string, string> = {
  not_interested: 'Not interested',
  not_a_fit: 'Not a fit',
  not_it: 'Not an IT job',
  location: 'Wrong location',
  seniority: 'Wrong level',
  applied: 'Applied elsewhere',
  spam: 'Spam or fake',
  closed: 'Closed',
}

/** Jobs and employers the user removed from their feed, with Restore. */
/** Employers and saved searches the user follows (Follow in a job panel, "Alert me" on the Feed). */
export function FollowingCard() {
  const queryClient = useQueryClient()
  const { data } = useQuery({ queryKey: ['watches'], queryFn: api.watches })
  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ['watches'] })
    queryClient.invalidateQueries({ queryKey: ['follow'] })
  }
  const edit = useMutation({
    mutationFn: ({ id, body }: { id: number; body: { email?: boolean; push?: boolean } }) => api.editWatch(id, body),
    onSuccess: refresh,
  })
  const drop = useMutation({ mutationFn: (id: number) => api.deleteWatch(id), onSuccess: refresh })
  const rows = data ?? []
  const employers = rows.filter((w) => w.kind === 'employer')
  const searches = rows.filter((w) => w.kind === 'search')
  const row = (w: Watch) => (
    <li key={w.id} className="flex flex-wrap items-center gap-x-4 gap-y-1 border-b border-slate-100 py-2 last:border-0">
      <span className="min-w-0 flex-1 truncate font-semibold text-slate-800" title={w.name}>{w.name}</span>
      <Toggle label="Email" checked={w.email} onChange={(v) => edit.mutate({ id: w.id, body: { email: v } })} />
      <Toggle label="Phone" checked={w.push} onChange={(v) => edit.mutate({ id: w.id, body: { push: v } })} />
      <button type="button" onClick={() => drop.mutate(w.id)} className="text-xs font-semibold text-rose-600 hover:underline">
        Remove
      </button>
    </li>
  )
  return (
    <Card icon="★" title="Following & saved searches"
      hint="New jobs from employers you follow (any IT title) and from your saved searches, by email and phone, at most every 30 minutes.">
      {rows.length === 0 ? (
        <p className="text-sm text-slate-500">
          Nothing yet. Open a job and press <b>☆ Follow</b> to hear about every new IT job at that employer, or search
          the Feed and press <b>🔔 Alert me</b> to save the search and its filters.
        </p>
      ) : (
        <div className="space-y-4 text-sm">
          {employers.length > 0 && (
            <div>
              <p className="mb-1 text-xs font-bold uppercase tracking-wide text-slate-400">Employers</p>
              <ul>{employers.map(row)}</ul>
            </div>
          )}
          {searches.length > 0 && (
            <div>
              <p className="mb-1 text-xs font-bold uppercase tracking-wide text-slate-400">Saved searches</p>
              <ul>{searches.map(row)}</ul>
            </div>
          )}
          <p className="text-xs text-slate-500">Email needs a confirmed address; phone needs notifications on for a phone (above).</p>
        </div>
      )}
    </Card>
  )
}

export function RemovedJobsCard() {
  const queryClient = useQueryClient()
  const [open, setOpen] = useState(false)
  const { data } = useQuery({ queryKey: ['hidden'], queryFn: api.hidden, enabled: open })
  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ['hidden'] })
    void queryClient.invalidateQueries({ queryKey: ['jobs'] })
  }
  const restoreJob = useMutation({ mutationFn: (id: number) => api.unhideJob(id), onSuccess: refresh })
  const restoreEmployer = useMutation({ mutationFn: (key: string) => api.unhideEmployer(key), onSuccess: refresh })
  const dropRule = useMutation({ mutationFn: ({ kind, value }: { kind: string; value: string }) => api.dropFeedRule(kind, value), onSuccess: refresh })
  const learned = data?.learned
  return (
    <section className="rounded-2xl bg-white p-5 shadow-sm ring-1 ring-slate-200">
      <button onClick={() => setOpen(!open)} className="flex w-full items-center justify-between text-left">
        <span>
          <span className="font-display text-lg font-bold text-slate-900">Removed jobs</span>
          <span className="ml-2 text-sm text-slate-500">Jobs and employers you took out of your feed. Bring any back here.</span>
        </span>
        <span className="text-sm text-brand-700">{open ? 'Close' : 'Show'}</span>
      </button>
      {open && data && (
        <div className="mt-4 space-y-4 text-sm">
          {learned && (learned.states.length > 0 || learned.hide_senior) && (
            <div>
              <p className="font-semibold text-slate-800">Learned from your removals</p>
              <p className="text-xs text-slate-500">Rules you accepted after removing similar jobs. Remote jobs still show.</p>
              <div className="mt-1.5 flex flex-wrap gap-2">
                {learned.states.map((st) => (
                  <span key={st.code} className="inline-flex items-center gap-1.5 rounded-full bg-slate-100 px-3 py-1 text-xs text-slate-700">
                    No jobs in {st.name}
                    <button onClick={() => dropRule.mutate({ kind: 'state', value: st.code })} className="text-slate-400 hover:text-rose-600" aria-label={`Show jobs in ${st.name} again`}>
                      ✕
                    </button>
                  </span>
                ))}
                {learned.hide_senior && (
                  <span className="inline-flex items-center gap-1.5 rounded-full bg-slate-100 px-3 py-1 text-xs text-slate-700">
                    No senior roles
                    <button onClick={() => dropRule.mutate({ kind: 'level', value: 'senior' })} className="text-slate-400 hover:text-rose-600" aria-label="Show senior roles again">
                      ✕
                    </button>
                  </span>
                )}
              </div>
            </div>
          )}
          <div>
            <p className="font-semibold text-slate-800">Employers ({data.employers.length})</p>
            {data.employers.length === 0 ? (
              <p className="text-slate-500">None.</p>
            ) : (
              <ul className="mt-1 divide-y divide-slate-100">
                {data.employers.map((e) => (
                  <li key={e.key} className="flex items-center justify-between gap-2 py-1.5">
                    <span>
                      {e.name || e.key} <span className="text-slate-400">· {e.open_jobs} open jobs hidden</span>
                    </span>
                    <button onClick={() => restoreEmployer.mutate(e.key)} className="text-xs font-semibold text-brand-700 hover:underline">
                      Restore
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </div>
          <div>
            <p className="font-semibold text-slate-800">Jobs ({data.jobs.length})</p>
            {data.jobs.length === 0 ? (
              <p className="text-slate-500">None.</p>
            ) : (
              <ul className="mt-1 max-h-96 divide-y divide-slate-100 overflow-y-auto">
                {data.jobs.map((j) => (
                  <li key={j.job_id} className="flex items-center justify-between gap-2 py-1.5">
                    <span className="min-w-0">
                      <span className="block truncate text-slate-800">{j.title}</span>
                      <span className="text-xs text-slate-400">
                        {j.company} · {REASON_LABELS[j.reason] ?? j.reason}
                        {j.closed && ' · closed'}
                      </span>
                    </span>
                    <button onClick={() => restoreJob.mutate(j.job_id)} className="shrink-0 text-xs font-semibold text-brand-700 hover:underline">
                      Restore
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </div>
      )}
    </section>
  )
}
