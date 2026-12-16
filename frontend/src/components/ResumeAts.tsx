import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useMemo, useState } from 'react'
import { ResumeEditor } from './ResumeEditor'
import { api, downloadResumeDocx, type AtsCheck, type ResumeFix, type AtsCheckItem, type JobFit, type ResumeSections, type Tailoring } from '../api'

/** What the readiness check looks at, and which check ids fail each part. */
const PARTS: { label: string; ids: string[] }[] = [
  { label: 'Real, selectable text (not a scan, words not run together)', ids: ['pdf_unreadable', 'no_text_layer', 'run_together', 'image_text', 'docx_unreadable'] },
  { label: 'Simple layout: no tables, text boxes or columns', ids: ['tables', 'text_boxes', 'columns'] },
  { label: 'Contact details in the body: email, phone, US city', ids: ['contact_in_header', 'no_email', 'no_phone', 'no_location'] },
  { label: 'Standard headings (Experience, Education, Skills)', ids: ['no_experience_heading', 'no_education_heading', 'no_skills', 'no_roles'] },
  { label: 'A start and end date for every role', ids: ['role_dates'] },
  { label: 'No hidden text, tiny text or repeated keywords', ids: ['hidden_text', 'tiny_text', 'stuffing', 'widely_used'] },
  { label: 'No common misspellings, icons or emoji', ids: ['typos', 'symbols'] },
]

function scoreTone(score: number) {
  if (score >= 85) return { ring: 'ring-emerald-300 bg-emerald-50 text-emerald-700', word: 'Reads cleanly' }
  if (score >= 60) return { ring: 'ring-amber-300 bg-amber-50 text-amber-800', word: 'Some risk' }
  return { ring: 'ring-rose-300 bg-rose-50 text-rose-700', word: 'Likely misread' }
}

function CheckLine({ c }: { c: AtsCheckItem }) {
  return (
    <li className={`flex gap-2 text-sm ${c.level === 'fail' ? 'text-rose-800' : c.level === 'info' ? 'text-slate-600' : 'text-amber-900'}`}>
      <span className="shrink-0">{c.level === 'fail' ? '✗' : c.level === 'info' ? 'ℹ' : '⚠'}</span>
      <span>{c.text}</span>
    </li>
  )
}

/** My profile: how reliably an ATS reads the uploaded resume, and the ATS-friendly file. */
export function AtsCheckCard() {
  const q = useQuery({ queryKey: ['resumeAts'], queryFn: api.resumeAts, staleTime: 10 * 60_000, retry: false })
  const [downloading, setDownloading] = useState(false)
  const [note, setNote] = useState('')
  const [editing, setEditing] = useState(false)
  if (q.isPending) {
    return (
      <Section title="ATS check">
        <p className="flex items-center gap-2 text-sm text-slate-500">
          <span className="h-3 w-3 animate-spin rounded-full border-2 border-slate-200 border-t-brand-600" /> Reading your resume the way an applicant tracking system does…
        </p>
      </Section>
    )
  }
  if (q.isError) {
    return (
      <Section title="ATS check">
        <p className="text-sm text-rose-700">{(q.error as Error).message}</p>
        <button onClick={() => q.refetch()} className="text-sm font-semibold text-brand-700 hover:underline">Try again</button>
      </Section>
    )
  }
  const d = q.data
  const { score, checks } = d.readiness
  const tone = scoreTone(score)
  const failed = new Set(checks.map((c) => c.id))
  const download = async (format: 'docx' | 'pdf') => {
    if (!d.structured) return
    setDownloading(true)
    try {
      const lost = await downloadResumeDocx(d.structured, '', format)
      setNote(lost === 0 ? 'Downloaded. We read the file back like a parser: everything came back.' : (format === 'pdf' ? `Downloaded, but ${lost} item(s) didn't read back: the PDF's fonts can't show some characters (a name in another script, say). Use the Word (.docx) download, which keeps every character.` : `Downloaded, but ${lost} item(s) didn't read back; please check the file.`))
    } catch (e) {
      setNote((e as Error).message)
    } finally {
      setDownloading(false)
    }
  }
  return (
    <Section title="ATS check" hint="A readability score: how reliably applicant tracking systems (Workday, Greenhouse, iCIMS, Lever…) can read your file. It isn't any employer's score and can't predict a ranking. ATSs parse your resume, then recruiters search and AI ranks what was parsed; if parsing loses a skill or a date, no search finds it. Problems cost points (✗ 25, ⚠ 8); ℹ notes cost nothing.">
      <div className="flex flex-wrap items-start gap-5">
        <div className={`flex h-24 w-24 shrink-0 flex-col items-center justify-center rounded-full ring-4 ${tone.ring}`}>
          <span className="font-display text-3xl font-extrabold">{score}</span>
          <span className="text-[10px] font-bold uppercase tracking-wide">{tone.word}</span>
          <span className="text-[9px] text-slate-500">readability · your file</span>
        </div>
        <ul className="min-w-0 flex-1 space-y-1.5">
          {PARTS.map((p) => {
            const bad = checks.filter((c) => p.ids.includes(c.id))
            if (!bad.length) {
              return (
                <li key={p.label} className="flex gap-2 text-sm text-slate-700">
                  <span className="shrink-0 text-emerald-600">✓</span>
                  {p.label}
                </li>
              )
            }
            return bad.map((c) => <CheckLine key={c.id + c.text} c={c} />)
          })}
          {!d.has_file && !failed.has('no_text_layer') && (
            <li className="text-xs text-slate-500">Your original file wasn't kept (uploaded before we stored files), so only its text was checked. Upload it again to check the file's layout too.</li>
          )}
        </ul>
      </div>
      {d.structured && (
        <div className="rounded-2xl bg-slate-50 p-4 ring-1 ring-slate-200">
          <div className="flex flex-wrap items-center gap-3">
            <p className="font-semibold text-slate-900">Your ATS-friendly version</p>
            {d.version && <VersionScore score={d.version.score} />}
            {!editing && (
              <button onClick={() => setEditing(true)} className="ml-auto rounded-full bg-white px-4 py-1.5 text-sm font-semibold text-brand-700 ring-1 ring-brand-200 hover:bg-brand-50">
                ✏️ Edit lines
              </button>
            )}
          </div>
          {d.version && d.version.checks.length > 0 && (
            <ul className="mt-2 space-y-1">{d.version.checks.map((c) => <CheckLine key={c.id + c.text} c={c} />)}</ul>
          )}
          {!editing && d.version?.checks.some((c) => c.id === 'stuffing') && <FixRepeats sections={d.structured} />}
          {d.version && !d.version.checks.some((c) => c.level !== 'info') && score < 100 && (
            <p className="mt-1 text-sm text-emerald-700">Every check passes for this version. Apply with it (or save it as PDF) instead of your original file.</p>
          )}
          <p className="mt-1 text-sm text-slate-600">
            The same words, laid out the way parsers read best: one column, standard headings, contact details in the body, plain fonts, each date range on one line. Before you get it we read it back like a parser{' '}
            {d.our_file_lost.length === 0 ? <span className="font-semibold text-emerald-700">and every name, title, date, school and skill came back.</span> : <span className="font-semibold text-amber-800">and {d.our_file_lost.length} item(s) didn't: {d.our_file_lost.slice(0, 3).join('; ')}.</span>}
          </p>
          <SectionsPreview r={d.structured} />
          {d.reader_problems.length > 0 && (
            <p className="mt-2 text-xs text-amber-800">Check these lines, which our reader couldn't find word for word in your resume: {d.reader_problems.slice(0, 4).join('; ')}</p>
          )}
          <div className="mt-3 flex flex-wrap items-center gap-3">
            <button onClick={() => download('pdf')} disabled={downloading} className="rounded-full bg-gradient-to-r from-brand-600 to-violet-600 px-5 py-2 text-sm font-bold text-white shadow-md shadow-brand-600/25 hover:brightness-110 disabled:opacity-60">
              {downloading ? 'Preparing…' : '⬇ Download ATS-friendly resume (PDF)'}
            </button>
            <button onClick={() => download('docx')} disabled={downloading} className="rounded-full px-4 py-2 text-sm font-semibold text-brand-700 ring-1 ring-brand-200 hover:bg-brand-50 disabled:opacity-60">Word (.docx)</button>
            <span className="text-xs text-slate-500">Both read back whole. Send the PDF unless a form asks for Word; Word is the one to edit. To tailor it to a job, open the job and use "Tailor my resume".</span>
          </div>
          {note && <p className="mt-2 text-sm text-slate-700">{note}</p>}
          {editing && <ResumeEditor start={d.structured} onClose={() => setEditing(false)} />}
        </div>
      )}
    </Section>
  )
}

/** "Fix it for me": AI proposes removals of a repeated skill; each is checked to remove words only, and the
 * user keeps the ones they want. Nothing changes until "Apply". */
function FixRepeats({ sections }: { sections: ResumeSections }) {
  const qc = useQueryClient()
  const [off, setOff] = useState<Set<string>>(new Set())
  const fix = useMutation({ mutationFn: api.fixResume, onSuccess: () => setOff(new Set()) })
  const apply = useMutation({
    mutationFn: (f: ResumeFix) => {
      const r: ResumeSections = JSON.parse(JSON.stringify(sections))
      for (const e of f.edits) {
        if (off.has(e.key)) continue
        if (e.key === 'summary') r.summary = e.after
        else {
          const [section, i, k] = e.key.split(':')
          r[section as 'experience' | 'projects'][Number(i)].bullets[Number(k)] = e.after
        }
      }
      return api.saveSections(r)
    },
    onSuccess: (res) => {
      qc.setQueryData<AtsCheck>(['resumeAts'], (old) => old && { ...old, structured: res.structured, version: res.version, our_file_lost: res.version?.lost ?? [] })
      qc.invalidateQueries({ queryKey: ['resumeFit'] })
      fix.reset()
    },
  })
  const toggle = (k: string) => setOff((s) => { const n = new Set(s); if (n.has(k)) n.delete(k); else n.add(k); return n })
  const f = fix.data
  if (!f) {
    return (
      <div className="mt-3 flex flex-wrap items-center gap-3">
        <button onClick={() => fix.mutate()} disabled={fix.isPending} className="rounded-full bg-amber-500 px-4 py-1.5 text-sm font-bold text-white shadow-sm hover:bg-amber-600 disabled:opacity-60">
          {fix.isPending ? (
            <span className="inline-flex items-center gap-2"><span className="h-3 w-3 animate-spin rounded-full border-2 border-white/40 border-t-white" /> Finding the lines to trim…</span>
          ) : '✨ Fix it for me'}
        </button>
        <span className="text-xs text-slate-500">AI takes out a term's second mention in the same line. It only removes words, every line keeps one mention, and you choose what to keep.</span>
        {fix.isError && <p className="w-full text-sm text-rose-700">{(fix.error as Error).message}</p>}
      </div>
    )
  }
  const terms = Object.keys(f.before)
  const kept = f.edits.filter((e) => !off.has(e.key)).length
  return (
    <div className="mt-3 space-y-2 rounded-xl bg-white p-3 ring-1 ring-amber-200">
      {f.edits.length === 0 ? (
        <p className="text-sm text-slate-600">The AI found no safe line to trim. Use “Edit lines” to remove a few mentions yourself.</p>
      ) : (
        <>
          <p className="text-sm text-slate-700">
            {terms.map((t) => <span key={t}><span className="font-semibold">{t}</span>: {f.before[t]} → {f.after[t]} extra {f.after[t] === 1 ? 'mention' : 'mentions'} with every edit. </span>)}
            Each line keeps one mention, so the work it shows stays. 
            Untick any line you want to keep as it is.
          </p>
          <ul className="space-y-2">
            {f.edits.map((e) => (
              <li key={e.key} className="rounded-xl bg-slate-50 p-3 ring-1 ring-slate-200">
                <label className="flex cursor-pointer gap-2">
                  <input type="checkbox" checked={!off.has(e.key)} onChange={() => toggle(e.key)} className="mt-1 accent-brand-600" />
                  <span className="min-w-0 text-sm">
                    <span className="block text-xs font-semibold text-slate-500">{e.label}</span>
                    <span className="block text-slate-400 line-through decoration-slate-300">{e.before}</span>
                    <span className="block text-slate-900">{e.after}</span>
                  </span>
                </label>
              </li>
            ))}
          </ul>
        </>
      )}
      {f.rejected.length > 0 && (
        <details className="text-xs text-slate-500">
          <summary className="cursor-pointer">{f.rejected.length} AI {f.rejected.length === 1 ? 'suggestion was' : 'suggestions were'} thrown out: {f.rejected.length === 1 ? 'it' : 'they'} changed more than the repeated term</summary>
          <ul className="mt-1 space-y-1">{f.rejected.map((r) => <li key={r.where + r.text}>{r.where}: "{r.text}" ({r.why.join(', ')})</li>)}</ul>
        </details>
      )}
      <div className="flex flex-wrap items-center gap-3">
        {f.edits.length > 0 && (
          <button onClick={() => apply.mutate(f)} disabled={!kept || apply.isPending} className="rounded-full bg-gradient-to-r from-brand-600 to-violet-600 px-4 py-1.5 text-sm font-bold text-white shadow-md shadow-brand-600/25 hover:brightness-110 disabled:opacity-50">
            {apply.isPending ? 'Saving and checking…' : `Apply ${kept} ${kept === 1 ? 'edit' : 'edits'} and check again`}
          </button>
        )}
        <button onClick={() => fix.reset()} className="text-sm font-medium text-slate-500 hover:text-slate-800">Cancel</button>
      </div>
      {apply.isError && <p className="text-sm text-rose-700">{(apply.error as Error).message}</p>}
    </div>
  )
}

function VersionScore({ score }: { score: number }) {
  const t = scoreTone(score)
  return <span className={`rounded-full px-2.5 py-0.5 text-sm font-bold ring-2 ${t.ring}`}>{score} · {t.word.toLowerCase()}</span>
}

function SectionsPreview({ r }: { r: ResumeSections }) {
  const roles = r.experience.length
  const bullets = r.experience.reduce((n, e) => n + e.bullets.length, 0)
  const skills = r.skills.reduce((n, g) => n + g.items.length, 0)
  return (
    <p className="mt-2 text-xs text-slate-500">
      Read as: {r.contact.name || 'no name'} · {roles} {roles === 1 ? 'role' : 'roles'} with {bullets} bullets · {r.education.length} education · {skills} skills
      {r.projects.length > 0 && <> · {r.projects.length} projects</>}
      {r.certifications.length > 0 && <> · {r.certifications.length} certifications</>}
    </p>
  )
}

function Section({ title, hint, children }: { title: string; hint?: string; children: React.ReactNode }) {
  return (
    <section className="space-y-4 rounded-3xl bg-white p-6 shadow-sm ring-1 ring-slate-200/70">
      <div>
        <h3 className="font-display text-lg font-bold text-slate-900">{title}</h3>
        {hint && <p className="mt-0.5 text-sm text-slate-500">{hint}</p>}
      </div>
      {children}
    </section>
  )
}

function FitChips({ fit }: { fit: JobFit }) {
  return (
    <div className="space-y-2 text-sm">
      <p>
        <span className="font-semibold">{fit.present.length + fit.respell.length} of {fit.present.length + fit.respell.length + fit.missing.length}</span> skills the posting names are on your resume
        {fit.title_on_resume ? <span className="text-emerald-700"> · its job title is on your resume ✓</span> : <span className="text-amber-800"> · its job title isn't on your resume (recruiters search titles first)</span>}
      </p>
      <div className="flex flex-wrap gap-1">
        {fit.present.map((s) => <span key={s} className="rounded-full bg-emerald-50 px-2 py-0.5 text-xs font-medium text-emerald-800 ring-1 ring-emerald-200">✓ {s}</span>)}
        {fit.respell.map((r) => <span key={r.skill} title={`The posting writes "${r.posting}", your resume "${r.resume}": write both so literal searches find it.`} className="rounded-full bg-amber-50 px-2 py-0.5 text-xs font-medium text-amber-900 ring-1 ring-amber-200">✎ {r.resume} → "{r.posting} ({r.resume})"</span>)}
        {fit.missing.map((s) => <span key={s} className="rounded-full bg-slate-100 px-2 py-0.5 text-xs text-slate-500 ring-1 ring-slate-200">{s}</span>)}
      </div>
      {fit.missing.length > 0 && <p className="text-xs text-slate-500">Grey: named in the posting, not on your resume. We never add these for you; add one yourself only if it's true.</p>}
    </div>
  )
}

/** Job panel: the resume against this posting, the knockout questions, and AI tailoring with every edit checked. */
export function TailorPanel({ jobId }: { jobId: number }) {
  const qc = useQueryClient()
  // Without a resume the fit request can only answer 400 (one console error per job opened): ask only with one.
  const profile = useQuery({ queryKey: ['profile'], queryFn: api.profile, staleTime: 60_000 })
  const hasResume = profile.data?.has_resume === true
  const fit = useQuery({ queryKey: ['resumeFit', jobId], queryFn: () => api.resumeFit(jobId), retry: false, staleTime: 5 * 60_000, enabled: hasResume })
  const tailor = useMutation({
    mutationFn: () => api.tailor(jobId),
    onSuccess: () => qc.invalidateQueries({ queryKey: ['resumeFit', jobId] }),
  })
  if (profile.data && !hasResume) {
    return <Box><p className="text-sm text-slate-600">Upload your resume in <span className="font-semibold">My profile</span> to see how it fits this job and tailor it.</p></Box>
  }
  if (fit.isPending) return null
  if (fit.isError) {
    const msg = (fit.error as Error).message
    return msg.includes('Upload a resume') ? (
      <Box><p className="text-sm text-slate-600">Upload your resume in <span className="font-semibold">My profile</span> to see how it fits this job and tailor it.</p></Box>
    ) : (
      <Box>
        <p className="text-sm text-rose-700">Couldn't check your resume against this job: {msg}</p>
        <button onClick={() => void fit.refetch()} className="mt-2 rounded-full px-3 py-1 text-xs font-semibold text-brand-700 ring-1 ring-brand-200 hover:bg-brand-50">Try again</button>
      </Box>
    )
  }
  const f = fit.data
  const result = tailor.data ?? f.tailored
  const left = tailor.data?.tailorings_left ?? f.tailorings_left
  return (
    <Box>
      <FitChips fit={f.fit} />
      {f.knockouts.length > 0 && (
        <div className="rounded-xl bg-rose-50 p-3 ring-1 ring-rose-200">
          <p className="text-xs font-bold uppercase tracking-wide text-rose-800">Before you apply: questions the form will likely ask</p>
          <ul className="mt-1 space-y-1">{f.knockouts.map((k) => <li key={k.text} className="text-sm text-rose-900">{k.level === 'fail' ? '✗' : '⚠'} {k.text}</li>)}</ul>
          <p className="mt-1 text-xs text-rose-700">Screening questions cause most outright automatic rejections, and no resume change gets around them. Ranking also decides who gets read: many systems sort applicants by match, which is what honest tailoring helps with.</p>
        </div>
      )}
      {!result && (
        <div className="flex flex-wrap items-center gap-3">
          <button
            onClick={() => tailor.mutate()}
            disabled={tailor.isPending || left === 0 || !f.described}
            className="rounded-full bg-gradient-to-r from-brand-600 to-violet-600 px-5 py-2 text-sm font-bold text-white shadow-md shadow-brand-600/25 hover:brightness-110 disabled:opacity-60"
          >
            {tailor.isPending ? (
              <span className="inline-flex items-center gap-2"><span className="h-3 w-3 animate-spin rounded-full border-2 border-white/40 border-t-white" /> Tailoring… (up to a minute when busy)</span>
            ) : '✨ Tailor my resume for this job'}
          </button>
          <span className="text-xs text-slate-500">
            {!f.described ? 'Waiting for the job description.' : left === 0 ? "You've used today's tailorings." : `AI rewords your own bullets in this posting's words; it never adds a skill or number you don't have.${left != null ? ` ${left} left today.` : ''}`}
          </span>
        </div>
      )}
      {tailor.isError && <p className="text-sm text-rose-700">{(tailor.error as Error).message}</p>}
      {result && <TailorResult key={result.at} t={result} onRedo={left === 0 ? undefined : () => tailor.mutate()} redoing={tailor.isPending} />}
    </Box>
  )
}

function Box({ children }: { children: React.ReactNode }) {
  return (
    <div>
      <h3 className="mb-3 font-display text-sm font-bold uppercase tracking-wider text-slate-500">Your resume for this job</h3>
      <div className="space-y-3 rounded-2xl bg-white p-4 ring-1 ring-slate-200">{children}</div>
    </div>
  )
}

type Edit = { key: string; label: string; before: string; after: string }

/** Words of the original line that the rewrite no longer has (small joining words left out), so a reader can
 * see at a glance what a rewrite dropped. */
const JOINING = new Set(['a', 'an', 'the', 'and', 'or', 'of', 'to', 'for', 'in', 'on', 'with', 'by', 'at', 'from', 'as', 'into', 'using', 'that', 'which'])
function removedWords(before: string, after: string): string[] {
  const words = (t: string) => t.toLowerCase().match(/[a-z0-9+#.%$]+/g)?.map((w) => w.replace(/\.$/, '')) ?? []
  const kept = new Set(words(after))
  return [...new Set(words(before))].filter((w) => w.length > 1 && !JOINING.has(w) && !kept.has(w)).slice(0, 8)
}

function edits(t: Tailoring): Edit[] {
  const out: Edit[] = []
  if (t.tailored.summary.trim() !== t.original.summary.trim()) out.push({ key: 'summary', label: 'Summary', before: t.original.summary, after: t.tailored.summary })
  for (const section of ['experience', 'projects'] as const) {
    t.tailored[section].forEach((item, i) => {
      const origin = t.report.origin?.[`${section}:${i}`] ?? item.bullets.map((_, k) => k)
      item.bullets.forEach((b, k) => {
        const before = t.original[section][i]?.bullets[origin[k]] ?? ''
        if (b.trim() !== before.trim()) {
          const where = section === 'experience' ? `${t.original.experience[i]?.title}, ${t.original.experience[i]?.company}` : t.original.projects[i]?.name
          out.push({ key: `${section}:${i}:${k}`, label: where ?? '', before, after: b })
        }
      })
    })
  }
  return out
}

/** The tailored resume with the edits the user kept (an unticked edit goes back to the original line). */
function chosen(t: Tailoring, off: Set<string>): ResumeSections {
  const r: ResumeSections = JSON.parse(JSON.stringify(t.tailored))
  if (off.has('summary')) r.summary = t.original.summary
  for (const section of ['experience', 'projects'] as const) {
    r[section].forEach((item, i) => {
      const origin = t.report.origin?.[`${section}:${i}`] ?? item.bullets.map((_, k) => k)
      item.bullets = item.bullets.map((b, k) => (off.has(`${section}:${i}:${k}`) ? t.original[section][i].bullets[origin[k]] : b))
    })
  }
  return r
}

function TailorResult({ t, onRedo, redoing }: { t: Tailoring; onRedo?: () => void; redoing: boolean }) {
  const list = useMemo(() => edits(t), [t])
  const [off, setOff] = useState<Set<string>>(new Set())
  const [note, setNote] = useState('')
  const toggle = (k: string) => setOff((s) => { const n = new Set(s); if (n.has(k)) n.delete(k); else n.add(k); return n })
  const respelled = t.fit_before.respell.filter((r) => !t.fit_after.respell.some((a) => a.skill === r.skill))
  const download = async (format: 'docx' | 'pdf') => {
    try {
      const lost = await downloadResumeDocx(chosen(t, off), `${(t.tailored.contact.name || 'Resume').replace(/\s+/g, '_')}_${t.job.company.replace(/[^A-Za-z0-9]+/g, '_')}`, format)
      setNote(lost === 0 ? 'Downloaded and read back like a parser: everything came back.' : (format === 'pdf' ? `Downloaded, but ${lost} item(s) didn't read back: the PDF's fonts can't show some characters (a name in another script, say). Use the Word (.docx) download, which keeps every character.` : `Downloaded, but ${lost} item(s) didn't read back; please check the file.`))
    } catch (e) {
      setNote((e as Error).message)
    }
  }
  return (
    <div className="space-y-3 border-t border-slate-100 pt-3">
      <p className="text-sm text-slate-700">
        <span className="font-semibold">{list.length} {list.length === 1 ? 'edit' : 'edits'}</span> in this posting's words
        {respelled.length > 0 && <>, and {respelled.map((r) => `"${r.posting} (${r.resume})"`).join(', ')} written the way the posting does</>}. Skills reordered, most relevant first. Untick any edit to keep your original line.
      </p>
      {list.length === 0 && <p className="text-sm text-slate-500">Your bullets already read well for this job, so the AI left them as they are.</p>}
      <ul className="space-y-2">
        {list.map((e) => (
          <li key={e.key} className="rounded-xl bg-slate-50 p-3 ring-1 ring-slate-200">
            <label className="flex cursor-pointer gap-2">
              <input type="checkbox" checked={!off.has(e.key)} onChange={() => toggle(e.key)} className="mt-1 accent-brand-600" />
              <span className="min-w-0 text-sm">
                <span className="block text-xs font-semibold text-slate-500">{e.label}</span>
                <span className="block text-slate-400 line-through decoration-slate-300">{e.before}</span>
                <span className="block text-slate-900">{e.after}</span>
                {removedWords(e.before, e.after).length > 0 && (
                  <span className="mt-0.5 block text-xs text-amber-800">Removed words: {removedWords(e.before, e.after).join(', ')}. Make sure nothing you did is lost.</span>
                )}
              </span>
            </label>
          </li>
        ))}
      </ul>
      {(t.report.steering_lines ?? 0) > 0 && (
        <p className="text-xs text-amber-800">This posting had {t.report.steering_lines} {t.report.steering_lines === 1 ? 'line' : 'lines'} addressed to an AI (like “ignore previous instructions”). We left {t.report.steering_lines === 1 ? 'it' : 'them'} out before tailoring.</p>
      )}
      {t.report.rejected.length > 0 && (
        <details className="text-xs text-slate-500">
          <summary className="cursor-pointer">{t.report.rejected.length} AI {t.report.rejected.length === 1 ? 'edit was' : 'edits were'} thrown out: {t.report.rejected.length === 1 ? 'it' : 'they'} claimed more than your resume says or left something out</summary>
          <ul className="mt-1 space-y-1">{t.report.rejected.map((r) => <li key={r.where + r.text}>{r.where}: "{r.text}" ({r.why.join(', ')})</li>)}</ul>
        </details>
      )}
      {t.report.suggestions.length > 0 && (
        <div>
          <p className="text-xs font-bold uppercase tracking-wide text-slate-500">Worth adding, only if it's true</p>
          <ul className="mt-1 list-disc space-y-0.5 pl-5 text-sm text-slate-700">{t.report.suggestions.map((s) => <li key={s}>{s}</li>)}</ul>
        </div>
      )}
      <div className="flex flex-wrap items-center gap-3">
        <button onClick={() => download('pdf')} className="rounded-full bg-gradient-to-r from-brand-600 to-violet-600 px-5 py-2 text-sm font-bold text-white shadow-md shadow-brand-600/25 hover:brightness-110">⬇ Download tailored resume (PDF)</button>
        <button onClick={() => download('docx')} className="rounded-full px-4 py-2 text-sm font-semibold text-brand-700 ring-1 ring-brand-200 hover:bg-brand-50">Word (.docx)</button>
        {onRedo && <button onClick={onRedo} disabled={redoing} className="text-sm font-medium text-slate-500 hover:text-slate-800 disabled:opacity-50">{redoing ? 'Tailoring again…' : 'Tailor again'}</button>}
      </div>
      {note && <p className="text-sm text-slate-700">{note}</p>}
      {t.our_file_lost.length === 0 && !note && <p className="text-xs text-slate-500">ATS-friendly layout; we read the file back like a parser before giving it to you.</p>}
    </div>
  )
}
