const $ = (id) => document.getElementById(id)
$('opts').onclick = (e) => {
  e.preventDefault()
  chrome.runtime.openOptionsPage()
}

async function load() {
  const [r, trial] = await Promise.all([
    chrome.runtime.sendMessage({ type: 'api', path: '/api/ext/queue' }),
    chrome.runtime.sendMessage({ type: 'trialState' }),
  ])
  const box = $('trial')
  box.innerHTML = ''
  if (!r || !r.ok) {
    $('msg').textContent = (r && r.data && r.data.detail) || 'Not connected.'
    return
  }
  const q = r.data
  $('msg').textContent = q.picks.length
    ? `${q.picks.length} prepared job(s) on Greenhouse, Lever, Ashby, Workday or iCIMS. Open one and press "Fill this application".`
    : 'Nothing prepared to fill. Prepare your picks in FreshJobs → Apply today.'
  $('list').innerHTML = ''
  for (const p of q.picks) {
    const li = document.createElement('li')
    const a = document.createElement('a')
    a.href = p.apply_url
    a.target = '_blank'
    a.textContent = `${p.title} · ${p.company}`
    li.appendChild(a)
    if (!p.complete) li.append(' (questions left for you)')
    $('list').appendChild(li)
  }
  if (trial && trial.running) {
    const b = document.createElement('button')
    b.className = 'stop'
    b.textContent = `Stop the trial (${trial.index} of ${trial.picks.length} done)`
    b.onclick = async () => {
      await chrome.runtime.sendMessage({ type: 'stopTrial', reason: 'Stopped by you.' })
      load()
    }
    box.appendChild(b)
  } else if (q.trial.auto_submit) {
    const left = Math.max(0, q.trial.per_day - q.auto_submitted_today)
    const ready = q.picks.filter((p) => p.complete).length
    const b = document.createElement('button')
    b.className = 'go'
    b.textContent = `Start hands-off trial (${Math.min(left, ready)})`
    b.disabled = !Math.min(left, ready)
    b.onclick = async () => {
      const res = await chrome.runtime.sendMessage({ type: 'startTrial' })
      $('msg').textContent = res.message
      setTimeout(load, 800)
    }
    box.appendChild(b)
    const p = document.createElement('p')
    p.className = 'm'
    p.textContent = `Sends only complete forms with no CAPTCHA showing, ${q.trial.gap_seconds}s apart, at most ${q.trial.per_day} a day (${q.auto_submitted_today} today). Anything unexpected stops it.`
    box.appendChild(p)
  }
  if (trial && trial.stopped && !trial.running) {
    const p = document.createElement('p')
    p.className = 'm'
    p.textContent = `Last trial: ${trial.stopped}`
    box.appendChild(p)
  }
  if (trial && trial.log && trial.log.length) {
    const p = document.createElement('p')
    p.className = 'm'
    p.textContent = `Last trial sent ${trial.log.filter((x) => x.submitted).length} of ${trial.log.length}.`
    box.appendChild(p)
  }
}
load()
