import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useEffect, useState } from 'react'
import { api, showLoginScreen, type User } from '../api'

/** Shown instead of the portal until a new account confirms its email: a made-up or mistyped address can never
 * receive the link, so it never gets in (a "sid@gmail.com" sign-up bounced on 2026-12-20). The person can send
 * the link again, fix the address, or log out. Confirming on another device opens the portal here by itself. */
export default function ConfirmEmailScreen({ user }: { user: User }) {
  const queryClient = useQueryClient()
  const [fixing, setFixing] = useState(false)
  const [email, setEmail] = useState('')
  const [note, setNote] = useState<string | null>(null)

  // The link is usually opened on a phone: look again every 15 s, so this page opens the portal by itself.
  useEffect(() => {
    const t = setInterval(() => queryClient.invalidateQueries({ queryKey: ['me'] }), 15_000)
    return () => clearInterval(t)
  }, [queryClient])

  const resend = useMutation({
    mutationFn: api.resendVerification,
    onSuccess: (r) => setNote(r.sent ? `Sent again to ${user.email}. Check your inbox and spam folder.` : 'Couldn’t send the email right now. Try again in a few minutes.'),
    onError: (e: Error) => setNote(e.message),
  })
  const change = useMutation({
    mutationFn: () => api.changeEmail(email.trim()),
    onSuccess: (r) => {
      setFixing(false)
      setEmail('')
      setNote(r.sent ? `Done. We sent a new link to ${r.email}.` : `Saved ${r.email}, but the email couldn’t be sent right now. Press Resend in a few minutes.`)
      queryClient.setQueryData(['me'], r)
    },
    onError: (e: Error) => setNote(e.message),
  })
  const check = useMutation({
    mutationFn: api.me,
    onSuccess: (me) => {
      if (me.confirm_required) setNote('Not confirmed yet. Open the link in the email we sent you, then press this again.')
      queryClient.setQueryData(['me'], me)
    },
  })
  const logout = async () => {
    await api.logout().catch(() => undefined)
    showLoginScreen(queryClient)
  }

  return (
    <div className="hero relative flex min-h-screen items-center justify-center overflow-hidden px-4 py-10">
      <div className="hero-grid pointer-events-none absolute inset-0" aria-hidden />
      <div className="relative w-full max-w-lg rounded-3xl bg-white/95 p-8 shadow-2xl ring-1 ring-white/20">
        <span className="mx-auto flex h-14 w-14 items-center justify-center rounded-2xl bg-gradient-to-br from-brand-400 via-brand-600 to-fuchsia-600 text-2xl shadow-lg shadow-brand-600/40" aria-hidden>
          ✉️
        </span>
        <h1 className="mt-5 text-center font-display text-2xl font-extrabold text-slate-900">Confirm your email to start</h1>
        <p className="mt-3 text-center text-slate-600">
          We sent a link to <b className="break-all text-slate-900">{user.email}</b>. Open it to start using FreshJobs.
          It works for 48 hours.
        </p>

        <div className="mt-5 rounded-2xl bg-amber-50 p-4 text-sm text-amber-900 ring-1 ring-amber-200">
          <p className="font-semibold">Didn’t get it?</p>
          <p className="mt-1">
            Look in your spam folder. If <b className="break-all">{user.email}</b> has a typo or doesn’t exist, the email can never
            arrive: FreshJobs is only for real email addresses. Fix it below and we’ll send the link there.
          </p>
          {fixing ? (
            <form
              className="mt-3 flex flex-col gap-2 sm:flex-row"
              onSubmit={(e) => {
                e.preventDefault()
                if (email.trim()) change.mutate()
              }}
            >
              <input
                type="email"
                required
                autoFocus
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                placeholder="you@university.edu"
                className="min-w-0 flex-1 rounded-xl border border-amber-300 bg-white px-3 py-2 text-slate-900 outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-200"
              />
              <button type="submit" disabled={change.isPending} className="rounded-xl bg-brand-600 px-4 py-2 font-semibold text-white hover:bg-brand-700 disabled:opacity-60">
                {change.isPending ? 'Sending…' : 'Send link here'}
              </button>
            </form>
          ) : (
            <div className="mt-3 flex flex-wrap gap-2">
              <button onClick={() => setFixing(true)} className="rounded-full bg-white px-3.5 py-1.5 font-semibold text-brand-700 ring-1 ring-amber-300 hover:bg-amber-100">
                Change my email
              </button>
              <button onClick={() => resend.mutate()} disabled={resend.isPending} className="rounded-full bg-white px-3.5 py-1.5 font-semibold text-brand-700 ring-1 ring-amber-300 hover:bg-amber-100 disabled:opacity-60">
                {resend.isPending ? 'Sending…' : 'Resend the link'}
              </button>
            </div>
          )}
        </div>

        {note && <p className="mt-4 rounded-xl bg-slate-50 px-3 py-2 text-center text-sm text-slate-700 ring-1 ring-slate-200" role="status">{note}</p>}

        <div className="mt-6 flex flex-col items-center gap-3">
          <button
            onClick={() => check.mutate()}
            disabled={check.isPending}
            className="w-full rounded-xl bg-gradient-to-r from-brand-600 to-fuchsia-600 px-4 py-3 font-semibold text-white shadow-lg shadow-brand-600/30 hover:opacity-95 disabled:opacity-60"
          >
            {check.isPending ? 'Checking…' : 'I’ve confirmed it'}
          </button>
          <button onClick={logout} className="text-sm font-semibold text-slate-500 hover:text-slate-700">
            Log out
          </button>
        </div>
      </div>
    </div>
  )
}
