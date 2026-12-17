// FreshJobs Apply: runs on Greenhouse, Lever, Ashby, Workday and iCIMS application pages, in your own browser.
// Workday and iCIMS forms are several steps behind a sign-in: you sign in, and the panel fills each step when you
// press it (never the sign-in page itself); the hands-off trial runs only on the one-page forms.
// It reads the form's questions, asks FreshJobs for your answers (your saved answers, rules, and the drafts
// prepared for this job), fills what it can, attaches the resume tailored to the job and marks what's left.
// You press Submit. In the opt-in hands-off trial it presses Submit itself, but only when every required question
// is answered and no CAPTCHA or bot check is showing; it never interacts with one.
;(() => {
  if (window.__freshjobsApply) return
  window.__freshjobsApply = true

  const host = location.host
  // __freshjobsPlatform: only the extension's own tests on a local copy of a form set it (a page can't: content
  // scripts run in their own world)
  const PLATFORM = window.__freshjobsPlatform || (host.includes('lever.co') ? 'lever' : host.includes('ashbyhq.com') ? 'ashby'
    : /myworkday(jobs|site)\.com$/.test(host) ? 'workday' : host.endsWith('icims.com') ? 'icims' : 'greenhouse')
  const STEPPED = PLATFORM === 'workday' || PLATFORM === 'icims' // multi-step forms behind a sign-in
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
  const send = (msg) => new Promise((r) => chrome.runtime.sendMessage(msg, r))
  const clean = (t) => (t || '').replace(/[\s ]+/g, ' ').replace(/[*✱]/g, '').trim()
  const visible = (el) => !!el && el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden'

  /** A sign-in or create-account page: never filled (FreshJobs has no passwords and doesn't make accounts). */
  function signInPage() {
    return [...document.querySelectorAll('input[type="password"]')].some(visible)
  }

  function isApplicationPage() {
    if (PLATFORM === 'workday') return /\/apply(\/|$)/.test(location.pathname) && !!document.querySelector('[data-automation-id]')
    if (PLATFORM === 'icims') {
      // the form sits in an iframe of the same host (in_iframe=1); the page around it shows nothing to fill
      if (window.top === window && document.querySelector('iframe#icims_content_iframe')) return false
      return /\/jobs\/\d+\/[^/]*\/(candidate|questions|apply|login)|mode=apply/i.test(location.pathname + location.search) ||
        !!document.querySelector('form.iCIMS_Form, [class*="iCIMS_Forms"], form[id*="Profile"]')
    }
    if (PLATFORM === 'lever') return /\/apply\/?$/.test(location.pathname) || !!document.querySelector('form#application-form, .application-form')
    if (PLATFORM === 'ashby') return /\/application\/?$/.test(location.pathname)
    return !!document.querySelector('form#application-form, form#application_form, #application, input[type=file]')
  }

  // --- reading the form --------------------------------------------------------------------------------------

  const CONTAINER =
    '.application-question, li.application-field, .field, .select__container, .text-input-wrapper, fieldset, ' +
    '[class*="fieldEntry"], [class*="field-entry"], [class*="_field_"], [class*="question"], [data-automation-id^="formField"]'

  /** An element's visible text only: Lever's location label also holds hidden "No location found / Loading". */
  function seen(el) {
    if (!el) return ''
    const w = document.createTreeWalker(el, NodeFilter.SHOW_TEXT)
    let t = ''
    for (let n = w.nextNode(); n; n = w.nextNode()) if (visible(n.parentElement)) t += ' ' + n.textContent
    return clean(t) || clean(el.textContent)
  }

  function labelText(el) {
    const by = el.getAttribute('aria-labelledby')
    if (by) {
      const t = by.split(/\s+/).map((id) => document.getElementById(id)?.textContent || '').join(' ')
      if (clean(t)) return clean(t)
    }
    if (el.id) {
      const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`)
      if (l && clean(l.textContent)) return seen(l)
    }
    const own = el.closest('label')
    if (own && clean(own.textContent) && !['radio', 'checkbox'].includes(el.type)) return seen(own)
    const box = el.closest(CONTAINER)
    if (box) {
      const l = box.querySelector('legend, label, .application-label, .text, [class*="label"], [class*="Label"]')
      if (l && clean(l.textContent)) return seen(l)
    }
    return clean(el.getAttribute('aria-label') || el.placeholder || el.name || '')
  }

  function optionLabel(input) {
    if (input.id) {
      const l = document.querySelector(`label[for="${CSS.escape(input.id)}"]`)
      if (l) return clean(l.textContent)
    }
    const l = input.closest('label')
    return clean(l ? l.textContent : input.value)
  }

  function groupLabel(input) {
    const box = input.closest('fieldset, .application-question, [role="radiogroup"], [role="group"], ' + CONTAINER)
    if (!box) return labelText(input)
    const l = box.querySelector('legend, .application-label, [class*="label"]:not(label[for]), .text')
    return clean(l ? l.textContent : box.getAttribute('aria-label') || labelText(input))
  }

  function isRequired(el, label, rawLabelEl) {
    if (el.required || el.getAttribute('aria-required') === 'true') return true
    const box = el.closest(CONTAINER)
    const raw = (rawLabelEl?.textContent || box?.querySelector('label, legend, .application-label')?.textContent || '')
    return /[*✱]/.test(raw)
  }

  // --- Workday: dropdowns are buttons with a listbox, multi-selects are a search box with prompt options --------

  function wdField(el) {
    return el.closest('[data-automation-id^="formField-"], [data-automation-id*="formField"], fieldset') || el.parentElement
  }

  function wdLabel(el) {
    const box = wdField(el)
    const l = box?.querySelector('label, legend, [data-automation-id="richText"]')
    return l ? seen(l) : clean(el.getAttribute('aria-label') || '').replace(/\s*select one\s*/i, ' ').replace(/\s*required\s*$/i, '').trim()
  }

  function wdRequired(el) {
    const box = wdField(el)
    return el.getAttribute('aria-required') === 'true' || /[*✱]/.test(box?.querySelector('label, legend')?.textContent || '') ||
      /required/i.test(el.getAttribute('aria-label') || '')
  }

  function wdListOptions() {
    return [...document.querySelectorAll('[role="listbox"] [role="option"], [data-automation-id="promptOption"]')].filter(visible)
  }

  async function wdPick(button, value) {
    button.focus()
    press(button)
    let hit
    for (let i = 0; i < 12 && !hit; i++) {
      await sleep(200)
      hit = matchOption(wdListOptions(), value)
    }
    if (hit) {
      press(hit)
      await sleep(200)
      return true
    }
    button.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', keyCode: 27, bubbles: true }))
    return false
  }

  async function wdReadOptions(q) {
    press(q.el)
    await sleep(350)
    q.options = wdListOptions().map((o) => clean(o.textContent)).slice(0, 300)
    q.el.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', keyCode: 27, bubbles: true }))
    await sleep(150)
  }

  async function wdPrompt(input, value) {
    setNative(input, value)
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', keyCode: 13, bubbles: true }))
    let hit
    for (let i = 0; i < 12 && !hit; i++) {
      await sleep(250)
      hit = matchOption(wdListOptions(), value)
    }
    if (hit) {
      press(hit)
      await sleep(200)
      return true
    }
    setNative(input, '')
    return false
  }

  function readWorkday(out, root) {
    for (const b of root.querySelectorAll('button[aria-haspopup="listbox"]')) {
      if (!visible(b)) continue
      const label = wdLabel(b)
      if (!label || out.some((q) => q.el === b)) continue
      out.push({
        label, kind: 'choice', options: [], required: wdRequired(b), el: b, wd: 'list',
        filled: () => !!clean(b.textContent) && !/^select one$/i.test(clean(b.textContent)),
        fill: (v) => wdPick(b, v),
      })
    }
  }

  /** Every question on the form: {label, kind, options, required, fill(value) -> bool, filled() -> bool}. */
  function readForm() {
    const root = PLATFORM === 'workday'
      ? document.querySelector('[data-automation-id="applyFlowPage"], main') || document.body
      : document.querySelector('form') || document.body
    const out = []
    const seenGroups = new Set()
    const controls = root.querySelectorAll('input, select, textarea')
    for (const el of controls) {
      const type = (el.type || '').toLowerCase()
      if (['hidden', 'submit', 'button', 'image', 'reset', 'search'].includes(type)) continue
      if (el.closest('[aria-hidden="true"]') && !el.matches('[role="combobox"]')) continue
      if (type === 'file') continue // attached separately
      if (type === 'radio' || type === 'checkbox') {
        const name = el.name || el.closest('fieldset, [role="group"], [role="radiogroup"]')?.id || labelText(el)
        if (seenGroups.has(name)) continue
        seenGroups.add(name)
        const inputs = [...root.querySelectorAll(`input[type="${type}"]`)].filter((i) => (i.name || '') === (el.name || '') && i.name)
        const group = inputs.length ? inputs : [el]
        const label = group.length > 1 || type === 'radio' ? groupLabel(el) : labelText(el)
        out.push({
          label,
          kind: 'choice',
          options: group.map(optionLabel),
          required: group.some((i) => isRequired(i, label)),
          el,
          filled: () => group.some((i) => i.checked),
          fill: (v) => {
            const want = v.toLowerCase()
            const hit = group.find((i) => optionLabel(i).toLowerCase() === want) || group.find((i) => optionLabel(i).toLowerCase().startsWith(want))
            if (!hit) return false
            if (!hit.checked) hit.click()
            return true
          },
        })
        continue
      }
      if (!visible(el) && !el.matches('[role="combobox"]')) continue
      const label = labelText(el)
      if (!label) continue
      if (el.tagName === 'SELECT') {
        const opts = [...el.options].filter((o) => o.value && clean(o.textContent) && !/^(select|choose|please select)/i.test(clean(o.textContent)))
        out.push({
          label, kind: 'choice', options: opts.map((o) => clean(o.textContent)), required: isRequired(el, label), el,
          filled: () => !!el.value,
          fill: (v) => {
            const o = opts.find((x) => clean(x.textContent).toLowerCase() === v.toLowerCase()) || opts.find((x) => clean(x.textContent).toLowerCase().startsWith(v.toLowerCase()))
            if (!o) return false
            el.value = o.value
            el.dispatchEvent(new Event('input', { bubbles: true }))
            el.dispatchEvent(new Event('change', { bubbles: true }))
            return true
          },
        })
        continue
      }
      if (PLATFORM === 'workday' && (el.getAttribute('data-uxi-widget-type') === 'selectinput' || el.getAttribute('data-automation-id') === 'searchBox')) {
        const lab = wdLabel(el) || label
        out.push({
          label: lab, kind: 'choice', options: [], required: wdRequired(el), el,
          filled: () => !!wdField(el)?.querySelector('[data-automation-id="selectedItem"], [data-automation-id*="selectedItem"]'),
          fill: (v) => wdPrompt(el, v),
        })
        continue
      }
      if (el.getAttribute('role') === 'combobox') {
        out.push({
          label, kind: 'choice', options: [], required: isRequired(el, label), el,
          filled: () => {
            return !!comboBox(el)?.querySelector('[class*="single-value"], [class*="singleValue"], [class*="multi-value"], [class*="multiValue"]')
          },
          fill: (v) => pickFromCombobox(el, v),
        })
        continue
      }
      out.push({
        label, kind: el.tagName === 'TEXTAREA' ? 'textarea' : 'text', options: [], required: isRequired(el, label), el,
        filled: () => !!el.value.trim(),
        fill: (v) => {
          setNative(el, v)
          return true
        },
      })
    }
    if (PLATFORM === 'workday') readWorkday(out, root)
    // Ashby's yes/no questions are two buttons, not inputs.
    for (const box of root.querySelectorAll('fieldset, [class*="yesno"], [class*="YesNo"], [class*="fieldEntry"]')) {
      const buttons = [...box.querySelectorAll('button[type="button"]')].filter((b) => /^(yes|no)$/i.test(clean(b.textContent)))
      if (buttons.length < 2 || box.querySelector('input:not([type=hidden]), select, textarea')) continue
      const lab = clean(box.querySelector('label, legend, [class*="label"]')?.textContent || '')
      if (!lab || out.some((q) => q.label === lab)) continue
      out.push({
        label: lab, kind: 'choice', options: buttons.map((b) => clean(b.textContent)),
        required: /[*✱]/.test(box.querySelector('label, legend, [class*="label"]')?.textContent || ''), el: box,
        filled: () => buttons.some((b) => b.getAttribute('aria-pressed') === 'true' || /active|selected/i.test(b.className)),
        fill: (v) => {
          const b = buttons.find((x) => clean(x.textContent).toLowerCase() === v.toLowerCase())
          if (!b) return false
          b.click()
          return true
        },
      })
    }
    return out
  }

  function setNative(el, value) {
    const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, value)
    el.dispatchEvent(new Event('input', { bubbles: true }))
    el.dispatchEvent(new Event('change', { bubbles: true }))
    el.dispatchEvent(new Event('blur', { bubbles: true }))
  }

  /** A combobox's whole box (its value sits beside the input, not in the input's own wrapper). */
  function comboBox(el) {
    return el.closest('[class*="__control"], [class*="-control"], .select__container, [class*="select-shell"], .select') || el.parentElement
  }

  /** The whole sequence a real click makes: some dropdowns (Greenhouse's) open only on it, not on a mousedown. */
  function press(el) {
    for (const t of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
      const Ev = t.startsWith('pointer') && window.PointerEvent ? PointerEvent : MouseEvent
      el.dispatchEvent(new Ev(t, { bubbles: true, cancelable: true, button: 0, view: window }))
    }
  }

  /** The options of this combobox's own menu: inside its container, or the listbox it points to. Never another
   * field's list (a phone field's country picker has 244 options on the same page). */
  function comboOptions(el) {
    const id = el.getAttribute('aria-controls') || el.getAttribute('aria-owns')
    const list = id && document.getElementById(id)
    const scope = list || el.closest('.select__container, .select, [class*="select-shell"], [class*="container"]')
    const opts = scope ? [...scope.querySelectorAll('[role="option"]')] : []
    return opts.filter(visible)
  }

  function matchOption(opts, value) {
    const want = clean(value).toLowerCase()
    return (
      opts.find((o) => clean(o.textContent).toLowerCase() === want) ||
      opts.find((o) => clean(o.textContent).toLowerCase().startsWith(want)) ||
      (want.length > 3 ? opts.find((o) => clean(o.textContent).toLowerCase().includes(want)) : undefined)
    )
  }

  const isOpen = (el) => el.getAttribute('aria-expanded') === 'true'

  /** Open a combobox's menu (a press toggles it, so only when it's shut). */
  async function openCombo(el) {
    el.focus()
    if (!isOpen(el)) press(el)
    await sleep(120)
    if (!isOpen(el)) el.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', keyCode: 40, bubbles: true, cancelable: true }))
  }

  /** Shut it again: Escape, and if the menu is still open, the same toggle press. */
  async function closeCombo(el) {
    el.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', keyCode: 27, bubbles: true, cancelable: true }))
    await sleep(80)
    if (isOpen(el)) press(el)
    el.blur()
  }

  // "Boston, MA" against a place search's "Boston, Massachusetts, United States": the same city, and the state named
// by its code or its name. "Cambridge, England" is not "Cambridge, MA".
const STATE_NAMES = { AL: 'alabama', AK: 'alaska', AZ: 'arizona', AR: 'arkansas', CA: 'california', CO: 'colorado', CT: 'connecticut', DE: 'delaware', DC: 'district of columbia', FL: 'florida', GA: 'georgia', HI: 'hawaii', ID: 'idaho', IL: 'illinois', IN: 'indiana', IA: 'iowa', KS: 'kansas', KY: 'kentucky', LA: 'louisiana', ME: 'maine', MD: 'maryland', MA: 'massachusetts', MI: 'michigan', MN: 'minnesota', MS: 'mississippi', MO: 'missouri', MT: 'montana', NE: 'nebraska', NV: 'nevada', NH: 'new hampshire', NJ: 'new jersey', NM: 'new mexico', NY: 'new york', NC: 'north carolina', ND: 'north dakota', OH: 'ohio', OK: 'oklahoma', OR: 'oregon', PA: 'pennsylvania', RI: 'rhode island', SC: 'south carolina', SD: 'south dakota', TN: 'tennessee', TX: 'texas', UT: 'utah', VT: 'vermont', VA: 'virginia', WA: 'washington', WV: 'west virginia', WI: 'wisconsin', WY: 'wyoming', PR: 'puerto rico' }
function samePlace(option, value) {
  const [city, state = ''] = value.split(',').map((x) => x.trim().toLowerCase())
  const parts = option.toLowerCase().split(',').map((x) => x.trim())
  if (parts[0] !== city || !state) return false
  const name = STATE_NAMES[state.toUpperCase()] || state
  return parts.slice(1).some((x) => x === state || x === name)
}

async function pickFromCombobox(el, value) {
    await openCombo(el)
    await sleep(100)
    // a short list is picked from as it is; a long or searched one (countries, cities) gets the value typed first
    let hit = matchOption(comboOptions(el), value)
    if (!hit) setNative(el, value)
    for (let i = 0; i < 12 && !hit; i++) {
      await sleep(250)
      hit = matchOption(comboOptions(el), value)
    }
    if (!hit && value.includes(',')) {
      // a place search may know "Boston" but not "Boston, MA": try the city alone
      const city = value.split(',')[0]
      setNative(el, city)
      for (let i = 0; i < 12 && !hit; i++) {
        await sleep(250)
        hit = matchOption(comboOptions(el), value) || comboOptions(el).find((o) => samePlace(clean(o.textContent), value))
      }
    }
    if (hit) {
      press(hit)
      await sleep(100)
      return true
    }
    setNative(el, '')
    await closeCombo(el)
    return false
  }

  /** The options of a combobox are only in the page once it's open: open, read, close. */
  async function readComboOptions(q) {
    await openCombo(q.el)
    await sleep(200)
    q.options = comboOptions(q.el).map((o) => clean(o.textContent)).slice(0, 300)
    await closeCombo(q.el)
    await sleep(100)
  }

  // --- CAPTCHAs and bot checks: detected, never touched ------------------------------------------------------

  function challengeShowing() {
    for (const f of document.querySelectorAll('iframe')) {
      const src = f.src || ''
      const r = f.getBoundingClientRect()
      const big = r.width > 100 && r.height > 100 && visible(f)
      if (/recaptcha\/(api2|enterprise)\/bframe/.test(src) && big) return 'a reCAPTCHA challenge'
      if (/hcaptcha\.com/.test(src) && big) return 'an hCaptcha challenge'
      if (/challenges\.cloudflare\.com/.test(src) && visible(f)) return 'a Cloudflare check'
    }
    if (/verify (that )?you('| a)re (a )?human|are you a robot|press and hold/i.test(document.body.innerText.slice(0, 20000))) return 'a bot check'
    return ''
  }

  const CONFIRMED = /thank you for (applying|your (application|interest))|application (has been |was )?(submitted|received)|we('ve| have) received your application|your application is (in|submitted)/i

  // --- files ------------------------------------------------------------------------------------------------

  function fileInputs() {
    return [...document.querySelectorAll('input[type="file"]')]
  }

  function fileInputFor(kind) {
    const words = kind === 'resume' ? /resume|cv\b|curriculum/i : /cover/i
    return fileInputs().find((i) => words.test(`${i.id} ${i.name} ${i.getAttribute('aria-label') || ''} ${labelText(i)} ${i.closest(CONTAINER)?.textContent?.slice(0, 120) || ''}`))
      || (kind === 'resume' && fileInputs().length === 1 ? fileInputs()[0] : null)
  }

  function attach(input, bytes, filename, mime) {
    const dt = new DataTransfer()
    dt.items.add(new File([bytes], filename, { type: mime }))
    input.files = dt.files
    input.dispatchEvent(new Event('input', { bubbles: true }))
    input.dispatchEvent(new Event('change', { bubbles: true }))
  }

  // --- the panel --------------------------------------------------------------------------------------------

  let panel, statusEl, listEl, fillBtn, rememberBox
  function makePanel() {
    const hostEl = document.createElement('div')
    hostEl.style.cssText = 'position:fixed;right:16px;bottom:16px;z-index:2147483647'
    const shadow = hostEl.attachShadow({ mode: 'open' })
    shadow.innerHTML = `
      <style>
        .p{font:13px/1.4 system-ui,sans-serif;background:#fff;color:#1e1b4b;border-radius:14px;box-shadow:0 8px 30px rgba(30,27,75,.25);
           width:300px;padding:12px 14px;border:1px solid #e0e7ff}
        h3{margin:0 0 6px;font-size:14px} button{font:inherit;border:0;border-radius:10px;padding:7px 12px;cursor:pointer}
        .go{background:linear-gradient(90deg,#4f46e5,#7c3aed);color:#fff;font-weight:600} .x{background:none;color:#64748b;float:right;padding:0}
        ul{margin:6px 0 0;padding-left:18px;max-height:160px;overflow:auto} .s{color:#475569;margin:6px 0} label{display:block;margin-top:6px;color:#475569}
      </style>
      <div class="p"><button class="x" title="Hide">✕</button><h3>⚡ FreshJobs</h3>
        <div class="s">Fill this application from your FreshJobs answers. You review it and press Submit.</div>
        <button class="go">Fill this application</button>
        <label><input type="checkbox" class="rem"> Remember answers I type in the fields left blank</label>
        <ul></ul></div>`
    document.documentElement.appendChild(hostEl)
    panel = hostEl
    statusEl = shadow.querySelector('.s')
    listEl = shadow.querySelector('ul')
    fillBtn = shadow.querySelector('.go')
    rememberBox = shadow.querySelector('.rem')
    shadow.querySelector('.x').onclick = () => (panel.style.display = 'none')
    fillBtn.onclick = () => run(false)
  }
  const say = (t) => statusEl && (statusEl.textContent = t)

  // --- filling ----------------------------------------------------------------------------------------------

  let questions = []
  let leftBlank = []
  let jobId = null
  let reported = false

  async function run(auto, pick = null) {
    fillBtn && (fillBtn.disabled = true)
    say('Reading the form…')
    jobId = pick?.job_id || null
    const blocked = challengeShowing()
    if (blocked) return finish(auto, { stopped: `${blocked} is showing; FreshJobs never touches one. Over to you.` })
    if (STEPPED && auto) return finish(auto, { stopped: 'Workday and iCIMS forms are several steps behind a sign-in: they are yours to send.' })
    if (signInPage()) {
      fillBtn && (fillBtn.disabled = false)
      return say('Sign in or create your account on this page first (FreshJobs never fills passwords). Then press Fill on each step.')
    }

    // The resume first: Lever and Ashby read it and fill fields from it, which would overwrite ours.
    let attached = false
    const resumeInput = fileInputFor('resume')
    const alreadyUploaded = STEPPED && (resumeInput?.files?.length ||
      document.querySelector('[data-automation-id="file-upload-item"], [data-automation-id*="file-upload-successful"], [data-automation-id="fileUploadItem"]'))
    if (alreadyUploaded) attached = true
    else if (resumeInput) {
      const r = await send({ type: 'api', path: `/api/ext/resume${jobId ? `?job_id=${jobId}` : ''}` })
      if (r?.ok) {
        const bin = Uint8Array.from(atob(r.data.data_base64), (c) => c.charCodeAt(0))
        attach(resumeInput, bin, r.data.filename, r.data.mime)
        attached = true
        say('Resume attached. Waiting for the form to read it…')
        await sleep(PLATFORM === 'greenhouse' ? 800 : 3500) // Workday reads it into the next step's fields
      }
    }

    questions = readForm()
    for (const q of questions) {
      if (q.wd === 'list') await wdReadOptions(q)
      else if (q.el.getAttribute?.('role') === 'combobox') await readComboOptions(q)
    }
    const payload = questions.map((q) => ({ label: q.label.slice(0, 1000), kind: q.kind, options: q.options.slice(0, 300), required: q.required }))
    const got = await send({ type: 'api', path: '/api/ext/answers', method: 'POST', body: { url: location.href, job_id: jobId, questions: payload } })
    if (!got?.ok) return finish(auto, { stopped: got?.data?.detail || "FreshJobs didn't answer." })
    jobId = jobId || got.data.job_id
    if (auto && !got.data.confirmed) return finish(auto, { stopped: 'your application answers are not saved in FreshJobs yet' })

    let filled = 0
    const headsUp = []
    for (let i = 0; i < questions.length; i++) {
      const q = questions[i]
      const a = got.data.answers[i]
      if (a?.heads_up) headsUp.push(`${q.label}: ${a.heads_up}`)
      if (!a || !a.value || q.filled()) continue
      try {
        if (await q.fill(a.value)) filled++
      } catch {
        /* a field that refuses: left for you */
      }
      await sleep(60)
    }
    // A cover letter: the text box when there is one, else the file field as a text file.
    const cover = got.data.cover_letter
    if (cover) {
      const coverBox = questions.find((q) => q.kind === 'textarea' && /cover letter/i.test(q.label) && !q.filled())
      if (coverBox) coverBox.fill(cover)
      else {
        const f = fileInputFor('cover')
        if (f && !f.files?.length) attach(f, new TextEncoder().encode(cover), 'Cover_Letter.txt', 'text/plain')
      }
    }
    await sleep(300)
    leftBlank = questions.filter((q) => !q.filled())
    const requiredLeft = leftBlank.filter((q) => q.required)
    for (const q of questions) q.el.style && (q.el.style.outline = '')
    for (const q of requiredLeft) q.el.style && (q.el.style.outline = '3px solid #f59e0b')
    if (requiredLeft[0]?.el?.scrollIntoView) requiredLeft[0].el.scrollIntoView({ block: 'center' })

    if (listEl) {
      listEl.innerHTML = ''
      const items = [
        ...(attached ? [] : ['No resume attached: attach it yourself.']),
        ...requiredLeft.map((q) => `Required, left for you: ${q.label}`),
        ...headsUp.map((h) => `⚠️ ${h}`),
      ]
      for (const t of items.slice(0, 30)) {
        const li = document.createElement('li')
        li.textContent = t
        listEl.appendChild(li)
      }
    }
    const next = STEPPED ? 'Check it over, then go to the next step and press Fill again.' : 'Check it over, then press Submit.'
    say(`Filled ${filled} of ${questions.length} fields${attached ? ' and attached your resume' : ''}. ${requiredLeft.length ? `${requiredLeft.length} required left (outlined).` : next}`)
    if (STEPPED) stepSeen = stepSignature()
    fillBtn && (fillBtn.disabled = false)

    if (!auto) return
    if (requiredLeft.length || !attached) {
      return finish(auto, { filled, missing: requiredLeft.map((q) => q.label), stopped: requiredLeft.length ? 'required questions left blank' : 'no resume field found' })
    }
    const blockedNow = challengeShowing()
    if (blockedNow) return finish(auto, { filled, stopped: `${blockedNow} is showing` })
    const submit = submitButton()
    if (!submit) return finish(auto, { filled, stopped: 'no Submit button found' })
    say('Everything is answered. Sending in 10 seconds… (close this tab to stop)')
    await sleep(10000)
    reported = true // the submit listener must not report this one as yours
    await send({ type: 'pendingSubmit', result: { url: location.href, job_id: jobId, filled, missing: [], auto: true, stopped: '' } })
    submit.click()
    for (let i = 0; i < 40; i++) {
      await sleep(500)
      const c = challengeShowing()
      if (c) return finish(auto, { filled, submitted: false, stopped: `${c} appeared after Submit; it's yours to finish` })
      if (confirmedHere()) {
        return finish(auto, { filled, submitted: true, confirmed: true })
      }
    }
    return finish(auto, { filled, submitted: false, stopped: 'no confirmation from the employer after Submit; check the tab' })
  }

  function submitButton() {
    const buttons = [...document.querySelectorAll('button, input[type="submit"]')].filter(visible)
    return (
      buttons.find((b) => /submit (application|your application)|^submit$|send application|apply now/i.test(clean(b.textContent || b.value))) ||
      buttons.find((b) => b.type === 'submit')
    )
  }

  function confirmedHere() {
    return CONFIRMED.test(document.body.innerText.slice(0, 20000)) || /confirmation|thank|success/i.test(location.pathname)
  }

  async function finish(auto, result) {
    const body = { url: location.href, job_id: jobId, filled: 0, missing: [], submitted: false, confirmed: false, auto, stopped: '', ...result }
    await send({ type: 'clearPending' })
    if (auto) {
      reported = true
      await send({ type: 'api', path: '/api/ext/result', method: 'POST', body })
      await send({ type: 'trialDone', result: body })
    } else if (result.stopped) {
      say(result.stopped)
    }
    fillBtn && (fillBtn.disabled = false)
  }

  // When you press Submit yourself: tell FreshJobs (the job goes in your tracker as applied) and, if you ticked
  // "remember", send the answers you typed where FreshJobs had none. Visa answers are never learned.
  let watching = false
  async function onUserSubmit() {
    if (reported || watching || !questions.length) return
    watching = true // the click and the form's submit event both arrive: watch once
    const learned = rememberBox?.checked
      ? leftBlank
          .filter((q) => q.filled())
          .map((q) => ({ label: q.label, value: currentValue(q) }))
          .filter((x) => x.value && !/sponsor|visa|authori[sz]ed|citizen/i.test(x.label))
      : []
    const body = { url: location.href, job_id: jobId, filled: questions.length - leftBlank.length, missing: [], submitted: true, confirmed: true, auto: false, stopped: '', learned }
    // If the confirmation is a new page (Lever's /thanks), the next page reports it from the background's note.
    await send({ type: 'pendingSubmit', result: body })
    for (let i = 0; i < 40 && !reported; i++) {
      await sleep(500)
      if (reported) break
      if (confirmedHere()) {
        reported = true
        await send({ type: 'clearPending' })
        await send({ type: 'api', path: '/api/ext/result', method: 'POST', body })
        return
      }
    }
    watching = false // not confirmed here (a field error?): a second Submit is watched again
  }

  // A page that loaded after a Submit (a confirmation page, or the form again with an error).
  async function afterSubmit() {
    const p = await send({ type: 'takePending' })
    if (!p) return false
    for (let i = 0; i < 10 && !confirmedHere(); i++) await sleep(500)
    if (confirmedHere()) {
      const body = { ...p, url: location.href, submitted: true, confirmed: true }
      await send({ type: 'api', path: '/api/ext/result', method: 'POST', body })
      if (p.auto) await send({ type: 'trialDone', result: body })
      return true
    }
    if (p.auto) {
      const body = { ...p, url: location.href, submitted: false, stopped: 'no confirmation from the employer after Submit; check the tab' }
      await send({ type: 'api', path: '/api/ext/result', method: 'POST', body })
      await send({ type: 'trialDone', result: body })
      return true
    }
    return false
  }

  function currentValue(q) {
    const el = q.el
    if (el.tagName === 'SELECT') return clean(el.selectedOptions[0]?.textContent || '')
    if (el.type === 'radio' || el.type === 'checkbox') {
      const checked = [...document.querySelectorAll(`input[name="${CSS.escape(el.name)}"]:checked`)]
      return checked.map(optionLabel).join(', ')
    }
    if (el.getAttribute?.('role') === 'combobox') {
      return clean(comboBox(el)?.querySelector('[class*="single-value"], [class*="singleValue"]')?.textContent || '')
    }
    return (el.value || '').trim().slice(0, 3000)
  }

  document.addEventListener('submit', () => onUserSubmit(), true)
  document.addEventListener(
    'click',
    (e) => {
      const b = e.target.closest?.('button, input[type="submit"]')
      if (b && e.isTrusted && b === submitButton()) onUserSubmit()
    },
    true,
  )

  // --- start --------------------------------------------------------------------------------------------------

  // Workday and iCIMS change step without loading a page: when the questions change, offer to fill again.
  let stepSeen = ''
  function stepSignature() {
    const active = document.querySelector('[data-automation-id="progressBarActiveStep"]')
    return clean(active?.textContent || '') + '|' + readForm().slice(0, 6).map((q) => q.label).join('|')
  }
  function watchSteps() {
    setInterval(() => {
      if (!panel || !fillBtn || fillBtn.disabled) return
      const sig = stepSignature()
      if (stepSeen && sig !== stepSeen) {
        stepSeen = sig
        fillBtn.textContent = 'Fill this step'
        say(signInPage() ? 'Sign in first, then press Fill on each step.' : 'New step: press "Fill this step".')
      }
    }, 1500)
  }

  async function start() {
    if (await afterSubmit()) return
    // single-page apps draw the form late, and Ashby opens it from a tab without loading a page: keep watching
    for (let i = 0; i < 1800 && !isApplicationPage(); i++) await sleep(i < 30 ? 500 : 2000)
    if (!isApplicationPage()) return
    const drawn = () => document.querySelector('form input, form textarea') ||
      (PLATFORM === 'workday' && document.querySelector('[data-automation-id^="formField"]'))
    for (let i = 0; i < 20 && !drawn(); i++) await sleep(500)
    const me = await send({ type: 'whoami' })
    if (window.top === window || document.querySelector('form')) makePanel()
    if (STEPPED && panel) {
      fillBtn.textContent = 'Fill this step'
      stepSeen = stepSignature()
      if (signInPage()) say('Sign in or create your account first (FreshJobs never fills passwords). Then press "Fill this step" on each step.')
      watchSteps()
    }
    if (me?.auto) {
      say('Hands-off trial: filling this one…')
      await sleep(1500)
      await run(true, me.pick)
    }
  }

  // Exposed for the extension's own tests on a saved copy of a form (never on a live one).
  window.__freshjobsTest = { readForm, challengeShowing, setNative, CONFIRMED, pickFromCombobox, readComboOptions, signInPage, isApplicationPage, PLATFORM }
  start()
})()
