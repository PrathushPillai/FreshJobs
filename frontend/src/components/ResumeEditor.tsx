import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useMemo, useState } from 'react'
import { api, type AtsCheck, type ResumeSections } from '../api'

const input = 'w-full rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-sm text-slate-900 focus:border-brand-400 focus:outline-none focus:ring-2 focus:ring-brand-100'
const label = 'block text-[11px] font-semibold uppercase tracking-wide text-slate-500'
const small = 'text-xs font-semibold text-brand-700 hover:underline'
const remove = 'shrink-0 rounded-full px-1.5 text-slate-400 hover:bg-rose-50 hover:text-rose-600'

const copy = (r: ResumeSections): ResumeSections => JSON.parse(JSON.stringify(r))
const rows = (s: string) => Math.max(1, Math.ceil((s || '').length / 95))

function Field({ name, value, onChange, wide }: { name: string; value: string; onChange: (v: string) => void; wide?: boolean }) {
  return (
    <label className={wide ? 'sm:col-span-2' : ''}>
      <span className={label}>{name}</span>
      <input className={input} value={value} onChange={(e) => onChange(e.target.value)} />
    </label>
  )
}

function Bullets({ items, onChange }: { items: string[]; onChange: (v: string[]) => void }) {
  return (
    <div className="space-y-1.5">
      {items.map((b, k) => (
        <div key={k} className="flex items-start gap-1.5">
          <span className="mt-1.5 text-slate-400">•</span>
          <textarea className={input} rows={rows(b)} value={b} onChange={(e) => onChange(items.map((x, j) => (j === k ? e.target.value : x)))} />
          <button type="button" className={remove} onClick={() => onChange(items.filter((_, j) => j !== k))} aria-label="Remove this bullet">✕</button>
        </div>
      ))}
      <button type="button" className={small} onClick={() => onChange([...items, ''])}>+ Add bullet</button>
    </div>
  )
}

function Group({ title, onAdd, addLabel, children }: { title: string; onAdd?: () => void; addLabel?: string; children: React.ReactNode }) {
  return (
    <fieldset className="space-y-3">
      <legend className="font-display text-sm font-bold text-slate-900">{title}</legend>
      {children}
      {onAdd && <button type="button" className={small} onClick={onAdd}>{addLabel}</button>}
    </fieldset>
  )
}

function Card({ onRemove, children }: { onRemove: () => void; children: React.ReactNode }) {
  return (
    <div className="relative space-y-2 rounded-xl bg-white p-3 ring-1 ring-slate-200">
      <button type="button" className={`${remove} absolute right-2 top-2`} onClick={onRemove} aria-label="Remove">✕</button>
      {children}
    </div>
  )
}

/** The lines where skills show in use: the summary, bullets and project details (not the skills list). */
function usedLines(r: ResumeSections): string[] {
  return [r.summary, ...r.experience.flatMap((e) => e.bullets), ...r.projects.flatMap((p) => [p.detail, ...p.bullets])]
}

function mentions(text: string, term: string): number {
  const esc = term.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
  return (text.match(new RegExp(`(?<![A-Za-z0-9])${esc}(?![A-Za-z0-9])`, 'gi')) ?? []).length
}

/** The ATS-friendly version's sections, editable in place; saving rescores our own file of them. */
export function ResumeEditor({ start, onClose }: { start: ResumeSections; onClose: () => void }) {
  const qc = useQueryClient()
  const [draft, setDraft] = useState<ResumeSections>(() => copy(start))
  const [confirmReset, setConfirmReset] = useState(false)
  const set = (f: (r: ResumeSections) => void) => setDraft((d) => { const n = copy(d); f(n); return n })
  const dirty = JSON.stringify(draft) !== JSON.stringify(start)

  const repeated = useMemo(() => {
    const lines = usedLines(draft)
    const terms = [...new Set(draft.skills.flatMap((g) => g.items).map((s) => s.trim()).filter((s) => s.length > 1))]
    // Extra mentions: a term named again in a line that already names it. One per line is the skill in use.
    return terms
      .map((t) => ({ term: t, n: lines.reduce((sum, l) => sum + Math.max(0, mentions(l, t) - 1), 0) }))
      .filter((x) => x.n >= 1)
      .sort((a, b) => b.n - a.n)
  }, [draft])

  const save = useMutation({
    mutationFn: () => api.saveSections(draft),
    onSuccess: (res) => {
      qc.setQueryData<AtsCheck>(['resumeAts'], (old) => old && { ...old, structured: res.structured, version: res.version, our_file_lost: res.version?.lost ?? [] })
      qc.invalidateQueries({ queryKey: ['resumeFit'] })
      setDraft(copy(res.structured))
      onClose()
    },
  })
  const reset = useMutation({
    mutationFn: api.resetSections,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['resumeAts'] })
      qc.invalidateQueries({ queryKey: ['resumeFit'] })
      onClose()
    },
  })

  return (
    <div className="mt-4 space-y-5 rounded-2xl bg-slate-50 p-4 ring-1 ring-brand-200">
      <p className="text-sm text-slate-600">
        Edit any line. Saving rebuilds your ATS-friendly file, reads it back like a parser and scores it again. Tailoring and the downloads use your edits from now on.
        Your uploaded file and your match scores stay as they are.
      </p>

      {repeated.length > 0 && (
        <div className="rounded-xl bg-amber-50 p-3 text-sm text-amber-900 ring-1 ring-amber-200">
          <p className="font-semibold">Named twice in one line, counted as you type</p>
          <p className="mt-0.5 text-xs">Once per line shows the skill in use. A second mention in the same line reads as keyword stuffing (2 or more extra is flagged).</p>
          <p className="mt-1.5 flex flex-wrap gap-1.5">
            {repeated.map((x) => (
              <span key={x.term} className={`rounded-full px-2 py-0.5 text-xs font-semibold ring-1 ${x.n >= 2 ? 'bg-rose-100 text-rose-800 ring-rose-200' : 'bg-white text-amber-900 ring-amber-200'}`}>
                {x.term}: {x.n} extra
              </span>
            ))}
          </p>
        </div>
      )}

      <Group title="Contact">
        <div className="grid gap-2 sm:grid-cols-2">
          <Field name="Name" value={draft.contact.name} onChange={(v) => set((r) => { r.contact.name = v })} />
          <Field name="Email" value={draft.contact.email} onChange={(v) => set((r) => { r.contact.email = v })} />
          <Field name="Phone" value={draft.contact.phone} onChange={(v) => set((r) => { r.contact.phone = v })} />
          <Field name="Location (City, ST)" value={draft.contact.location} onChange={(v) => set((r) => { r.contact.location = v })} />
          <Field name="Links (comma-separated)" wide value={draft.contact.links.join(', ')} onChange={(v) => set((r) => { r.contact.links = v.split(',').map((x) => x.trim()).filter(Boolean) })} />
        </div>
      </Group>

      <Group title="Summary">
        <textarea className={input} rows={Math.max(2, rows(draft.summary))} value={draft.summary} onChange={(e) => set((r) => { r.summary = e.target.value })} />
      </Group>

      <Group title="Experience" addLabel="+ Add a role" onAdd={() => set((r) => { r.experience.push({ title: '', company: '', location: '', start: '', end: '', bullets: [''] }) })}>
        {draft.experience.map((e, i) => (
          <Card key={i} onRemove={() => set((r) => { r.experience.splice(i, 1) })}>
            <div className="grid gap-2 pr-6 sm:grid-cols-2">
              <Field name="Title" value={e.title} onChange={(v) => set((r) => { r.experience[i].title = v })} />
              <Field name="Company" value={e.company} onChange={(v) => set((r) => { r.experience[i].company = v })} />
              <Field name="Location" value={e.location} onChange={(v) => set((r) => { r.experience[i].location = v })} />
              <div className="grid grid-cols-2 gap-2">
                <Field name="Start" value={e.start} onChange={(v) => set((r) => { r.experience[i].start = v })} />
                <Field name="End" value={e.end} onChange={(v) => set((r) => { r.experience[i].end = v })} />
              </div>
            </div>
            <Bullets items={e.bullets} onChange={(v) => set((r) => { r.experience[i].bullets = v })} />
          </Card>
        ))}
      </Group>

      <Group title="Projects" addLabel="+ Add a project" onAdd={() => set((r) => { r.projects.push({ name: '', detail: '', bullets: [''] }) })}>
        {draft.projects.map((p, i) => (
          <Card key={i} onRemove={() => set((r) => { r.projects.splice(i, 1) })}>
            <div className="grid gap-2 pr-6 sm:grid-cols-2">
              <Field name="Name" value={p.name} onChange={(v) => set((r) => { r.projects[i].name = v })} />
              <Field name="Tools or link" value={p.detail} onChange={(v) => set((r) => { r.projects[i].detail = v })} />
            </div>
            <Bullets items={p.bullets} onChange={(v) => set((r) => { r.projects[i].bullets = v })} />
          </Card>
        ))}
      </Group>

      <Group title="Education" addLabel="+ Add education" onAdd={() => set((r) => { r.education.push({ degree: '', school: '', location: '', start: '', end: '', detail: '' }) })}>
        {draft.education.map((e, i) => (
          <Card key={i} onRemove={() => set((r) => { r.education.splice(i, 1) })}>
            <div className="grid gap-2 pr-6 sm:grid-cols-2">
              <Field name="Degree" value={e.degree} onChange={(v) => set((r) => { r.education[i].degree = v })} />
              <Field name="School" value={e.school} onChange={(v) => set((r) => { r.education[i].school = v })} />
              <Field name="Location" value={e.location} onChange={(v) => set((r) => { r.education[i].location = v })} />
              <div className="grid grid-cols-2 gap-2">
                <Field name="Start" value={e.start} onChange={(v) => set((r) => { r.education[i].start = v })} />
                <Field name="End" value={e.end} onChange={(v) => set((r) => { r.education[i].end = v })} />
              </div>
              <Field name="Details (GPA, coursework)" wide value={e.detail} onChange={(v) => set((r) => { r.education[i].detail = v })} />
            </div>
          </Card>
        ))}
      </Group>

      <Group title="Skills" addLabel="+ Add a skill group" onAdd={() => set((r) => { r.skills.push({ group: '', items: [] }) })}>
        {draft.skills.map((g, i) => (
          <div key={i} className="flex items-start gap-2">
            <input className={`${input} w-40 shrink-0`} placeholder="Group" value={g.group} onChange={(e) => set((r) => { r.skills[i].group = e.target.value })} />
            <textarea className={input} rows={rows(g.items.join(', '))} placeholder="Comma-separated" value={g.items.join(', ')}
              onChange={(e) => set((r) => { r.skills[i].items = e.target.value.split(',').map((x) => x.trimStart()) })}
              onBlur={() => set((r) => { r.skills[i].items = r.skills[i].items.map((x) => x.trim()).filter(Boolean) })} />
            <button type="button" className={remove} onClick={() => set((r) => { r.skills.splice(i, 1) })} aria-label="Remove this group">✕</button>
          </div>
        ))}
      </Group>

      <Group title="Certifications">
        <textarea className={input} rows={Math.max(2, draft.certifications.length)} placeholder="One per line" value={draft.certifications.join('\n')}
          onChange={(e) => set((r) => { r.certifications = e.target.value.split('\n') })}
          onBlur={() => set((r) => { r.certifications = r.certifications.map((x) => x.trim()).filter(Boolean) })} />
      </Group>

      <div className="flex flex-wrap items-center gap-3 border-t border-slate-200 pt-4">
        <button onClick={() => save.mutate()} disabled={!dirty || save.isPending}
          className="rounded-full bg-gradient-to-r from-brand-600 to-violet-600 px-5 py-2 text-sm font-bold text-white shadow-md shadow-brand-600/25 hover:brightness-110 disabled:opacity-50">
          {save.isPending ? 'Saving and checking…' : 'Save and check again'}
        </button>
        <button onClick={onClose} className="text-sm font-medium text-slate-500 hover:text-slate-800">Cancel</button>
        <span className="flex-1" />
        <button onClick={() => (confirmReset ? reset.mutate() : setConfirmReset(true))} disabled={reset.isPending}
          className="text-xs font-medium text-rose-600 hover:underline disabled:opacity-50">
          {reset.isPending ? 'Reading your file again…' : confirmReset ? 'Click again: drop all edits and read my file again' : 'Start over from my uploaded file'}
        </button>
      </div>
      {(save.isError || reset.isError) && <p className="text-sm text-rose-700">{((save.error || reset.error) as Error).message}</p>}
    </div>
  )
}
