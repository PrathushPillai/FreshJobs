// FreshJobs Apply: the service worker. It holds the FreshJobs address and your personal key, makes every call to
// FreshJobs (content scripts never see the key), and runs the opt-in hands-off trial: ready picks opened one at a
// time, each filled and submitted by the content script only when complete and with no CAPTCHA, with a pause
// between them and a daily cap. Anything unexpected stops the whole run and leaves the tab to you.

async function config() {
  const { server = '', key = '' } = await chrome.storage.local.get(['server', 'key'])
  return { server: server.replace(/\/+$/, ''), key }
}

async function api(path, method = 'GET', body = undefined) {
  const { server, key } = await config()
  if (!server || !key) return { ok: false, status: 0, data: { detail: 'Open the extension options and add your FreshJobs address and key.' } }
  try {
    const res = await fetch(server + path, {
      method,
      headers: { Authorization: `Bearer ${key}`, 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    })
    let data = null
    try {
      data = await res.json()
    } catch {
      data = null
    }
    return { ok: res.ok, status: res.status, data }
  } catch (e) {
    return { ok: false, status: 0, data: { detail: `FreshJobs didn't answer (${e.message}).` } }
  }
}

// --- the hands-off trial ------------------------------------------------------------------------------------

async function trialState() {
  const { trial = null } = await chrome.storage.local.get('trial')
  return trial
}

async function saveTrial(trial) {
  await chrome.storage.local.set({ trial })
}

async function startTrial() {
  const got = await api('/api/ext/queue')
  if (!got.ok) return { ok: false, message: got.data?.detail || `FreshJobs answered ${got.status}.` }
  const q = got.data
  if (!q.trial.auto_submit) return { ok: false, message: 'Switch on "Let it press Submit" in FreshJobs (Apply today → Browser extension) first.' }
  if (!q.answers_confirmed) return { ok: false, message: 'Save your application answers in FreshJobs first.' }
  const left = Math.max(0, q.trial.per_day - q.auto_submitted_today)
  const picks = q.picks.filter((p) => p.complete).slice(0, left)
  if (!picks.length) {
    return { ok: false, message: left ? 'No prepared pick is complete enough to send without you. Open them yourself.' : "Today's limit is reached." }
  }
  const trial = { running: true, picks, index: 0, tabId: null, gap: q.trial.gap_seconds, log: [], startedAt: Date.now() }
  await saveTrial(trial)
  await openNext()
  return { ok: true, message: `Started: ${picks.length} to go.` }
}

async function openNext() {
  const trial = await trialState()
  if (!trial || !trial.running) return
  if (trial.index >= trial.picks.length) {
    trial.running = false
    await saveTrial(trial)
    return
  }
  const pick = trial.picks[trial.index]
  const tab = await chrome.tabs.create({ url: pick.apply_url, active: true })
  trial.tabId = tab.id
  await saveTrial(trial)
}

async function stopTrial(reason) {
  const trial = await trialState()
  if (!trial) return
  trial.running = false
  trial.stopped = reason || 'Stopped by you.'
  await saveTrial(trial)
  await chrome.alarms.clear('fj-next')
}

async function trialDone(tabId, result) {
  const trial = await trialState()
  if (!trial || !trial.running || trial.tabId !== tabId) return
  const pick = trial.picks[trial.index]
  trial.log.push({ job_id: pick.job_id, title: pick.title, company: pick.company, ...result })
  trial.index += 1
  trial.tabId = null
  if (!result.submitted) {
    // A CAPTCHA, a question left blank, an error: stop everything and leave the tab open for you.
    trial.running = false
    trial.stopped = `Stopped at ${pick.company}: ${result.stopped || 'not sent'}. The tab is left open for you.`
    await saveTrial(trial)
    return
  }
  await saveTrial(trial)
  setTimeout(() => chrome.tabs.remove(tabId).catch(() => {}), 8000)
  if (trial.index < trial.picks.length) {
    await chrome.alarms.create('fj-next', { delayInMinutes: Math.max(0.5, trial.gap / 60) })
  } else {
    trial.running = false
    await saveTrial(trial)
  }
}

chrome.alarms.onAlarm.addListener((a) => {
  if (a.name === 'fj-next') openNext()
})

chrome.tabs.onRemoved.addListener(async (tabId) => {
  const trial = await trialState()
  if (trial && trial.running && trial.tabId === tabId) await stopTrial('You closed the tab.')
})

// --- messages from the content script and the popup -------------------------------------------------------

chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  ;(async () => {
    // Only FreshJobs' extension routes: the key is accepted nowhere else, and nothing else needs it.
    if (msg.type === 'api') {
      if (typeof msg.path !== 'string' || !msg.path.startsWith('/api/ext/')) return reply({ ok: false, status: 0, data: { detail: 'Not an extension route.' } })
      return reply(await api(msg.path, msg.method, msg.body))
    }
    if (msg.type === 'whoami') {
      const trial = await trialState()
      const mine = trial && trial.running && sender.tab && trial.tabId === sender.tab.id
      return reply({ auto: !!mine, pick: mine ? trial.picks[trial.index] : null })
    }
    if (msg.type === 'trialDone') return reply(await trialDone(sender.tab?.id, msg.result))
    // A Submit waiting for the employer's confirmation, per tab, for 3 minutes: the confirmation may be a new page.
    if (msg.type === 'pendingSubmit' && sender.tab) {
      const { pending = {} } = await chrome.storage.local.get('pending')
      pending[sender.tab.id] = { ...msg.result, at: Date.now() }
      await chrome.storage.local.set({ pending })
      return reply(true)
    }
    if ((msg.type === 'takePending' || msg.type === 'clearPending') && sender.tab) {
      const { pending = {} } = await chrome.storage.local.get('pending')
      const p = pending[sender.tab.id]
      delete pending[sender.tab.id]
      await chrome.storage.local.set({ pending })
      return reply(msg.type === 'takePending' && p && Date.now() - p.at < 180_000 ? p : null)
    }
    if (msg.type === 'startTrial') return reply(await startTrial())
    if (msg.type === 'stopTrial') return reply(await stopTrial(msg.reason))
    if (msg.type === 'trialState') return reply(await trialState())
    reply(null)
  })()
  return true // answers asynchronously
})
