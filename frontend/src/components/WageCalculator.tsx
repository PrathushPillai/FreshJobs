import { useQuery } from '@tanstack/react-query'
import { useEffect, useState } from 'react'
import { api, LEVEL_NAMES, money } from '../api'

const DEFAULT_PLACES = ['San Jose, CA', 'Seattle, WA', 'Austin, TX', 'New York, NY']

/** Which H-1B prevailing-wage level a salary reaches for an occupation in a few cities side by side (OFLC's
 * tables, backend app/oflc.py), and so the entries it gets in the wage-weighted lottery. */
export default function WageCalculator() {
  const [salary, setSalary] = useState(120000)
  const [soc, setSoc] = useState({ soc: '15-1252', title: 'Software Developers' })
  const [query, setQuery] = useState('')
  const [debounced, setDebounced] = useState('')
  const [places, setPlaces] = useState<string[]>(DEFAULT_PLACES)
  const [place, setPlace] = useState('')
  const [education, setEducation] = useState(false)

  useEffect(() => {
    const t = setTimeout(() => setDebounced(query.trim()), 300)
    return () => clearTimeout(t)
  }, [query])

  const occupations = useQuery({
    queryKey: ['occupations', debounced],
    queryFn: () => api.occupations(debounced),
    enabled: debounced.length >= 2,
  })
  const calc = useQuery({
    queryKey: ['wage-levels', salary, soc.soc, places, education],
    queryFn: () => api.wageLevels(salary, soc.soc, places, education),
    enabled: salary > 0 && places.length > 0,
  })

  const addPlace = () => {
    const p = place.trim()
    if (!/^.+,\s*[A-Za-z]{2}$/.test(p) || places.length >= 6) return
    if (!places.some((x) => x.toLowerCase() === p.toLowerCase())) setPlaces([...places, p])
    setPlace('')
  }

  return (
    <section className="space-y-4 rounded-3xl bg-white p-6 shadow-sm ring-1 ring-slate-200/70">
      <div>
        <h3 className="font-display text-lg font-bold text-slate-900">H-1B wage level calculator</h3>
        <p className="mt-0.5 text-sm text-slate-500">
          Since FY2027 the H-1B lottery gives a registration 1 entry at wage Level I up to 4 at Level IV, by the offered salary against the Department of Labor's prevailing wages for the occupation and county.
        </p>
      </div>

      <div className="grid gap-3 sm:grid-cols-[10rem_1fr]">
        <label className="text-sm font-semibold text-slate-700">
          Salary a year
          <input
            type="number"
            min={0}
            step={1000}
            value={salary || ''}
            onChange={(e) => setSalary(Math.max(0, Math.min(10_000_000, Number(e.target.value) || 0)))}
            className="mt-1 w-full rounded-xl border border-slate-300 px-3 py-1.5 text-sm font-normal"
          />
        </label>
        <div className="relative text-sm font-semibold text-slate-700">
          Occupation: <span className="font-normal text-slate-600">{soc.title} ({soc.soc})</span>
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Change: type a job title, e.g. data engineer"
            className="mt-1 w-full rounded-xl border border-slate-300 px-3 py-1.5 text-sm font-normal"
          />
          {debounced.length >= 2 && (occupations.data?.length ?? 0) > 0 && query && (
            <ul className="absolute z-10 mt-1 max-h-60 w-full overflow-auto rounded-xl bg-white py-1 text-sm font-normal shadow-lg ring-1 ring-slate-200">
              {occupations.data!.map((o) => (
                <li key={o.soc}>
                  <button
                    onClick={() => { setSoc(o); setQuery('') }}
                    className="w-full px-3 py-1.5 text-left hover:bg-brand-50"
                  >
                    {o.title} <span className="text-xs text-slate-400">{o.soc}</span>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-1.5 text-sm">
        {places.map((p) => (
          <span key={p} className="inline-flex items-center gap-1 rounded-full bg-slate-100 px-2.5 py-0.5 text-slate-700">
            {p}
            <button aria-label={`Remove ${p}`} onClick={() => setPlaces(places.filter((x) => x !== p))} className="text-slate-400 hover:text-rose-600">✕</button>
          </span>
        ))}
        {places.length < 6 && (
          <input
            value={place}
            onChange={(e) => setPlace(e.target.value)}
            onKeyDown={(e) => { if (e.key === 'Enter') addPlace() }}
            onBlur={addPlace}
            placeholder="+ City, ST"
            className="w-32 rounded-full border border-slate-300 px-2.5 py-0.5 text-sm"
          />
        )}
        <label className="ml-auto inline-flex items-center gap-1.5 text-xs text-slate-600">
          <input type="checkbox" checked={education} onChange={(e) => setEducation(e.target.checked)} />
          University or research employer (ACWIA wages)
        </label>
      </div>

      {calc.isError && <p className="text-sm text-rose-700">{(calc.error as Error).message}</p>}
      {calc.data && (
        <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
          {calc.data.places.map((p) =>
            p.found ? (
              <div key={p.place} className="rounded-2xl p-3 ring-1 ring-slate-200">
                <div className="flex items-baseline justify-between gap-2">
                  <span className="font-semibold text-slate-900">{p.place}</span>
                  <span className={`text-sm font-bold ${p.level === 0 ? 'text-amber-700' : 'text-violet-700'}`}>
                    {p.level === 0 ? 'Below Level I' : `${LEVEL_NAMES[p.level]} · ${p.entries}×`}
                  </span>
                </div>
                <div className="mt-2 grid grid-cols-4 gap-1 text-center text-[11px]">
                  {p.thresholds.map((t, i) => (
                    <div key={i} className={`rounded-lg py-1 ${salary >= t ? 'bg-violet-600 text-white' : 'bg-slate-50 text-slate-500'}`}>{money(t)}</div>
                  ))}
                </div>
                <p className="mt-1.5 text-xs text-slate-500">
                  {p.next ? `${money(p.next.raise)} more reaches Level ${p.next.level}` : 'Top level'}
                  {p.last_year != null && p.last_year !== p.level && ` · last year: ${LEVEL_NAMES[p.last_year]}`}
                </p>
                <p className="text-[11px] text-slate-400">{p.area_name}</p>
              </div>
            ) : (
              <div key={p.place} className="rounded-2xl p-3 text-sm text-slate-500 ring-1 ring-slate-200">
                <span className="font-semibold text-slate-700">{p.place}</span>: no wage data found for this place and occupation (try the nearest bigger city, as "City, ST").
              </div>
            ),
          )}
        </div>
      )}
      <p className="text-xs text-slate-400">
        Wage year {calc.data?.year ?? '…'} tables from the Department of Labor (OFLC). An estimate: the employer chooses the occupation and worksite it files, and the level a registration carries.
      </p>
    </section>
  )
}
