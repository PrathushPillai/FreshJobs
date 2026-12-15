const $ = (id) => document.getElementById(id)
chrome.storage.local.get(['server', 'key']).then(({ server = '', key = '' }) => {
  $('server').value = server
  $('key').value = key
})
$('save').onclick = async () => {
  const msg = $('msg')
  let origin
  try {
    origin = new URL($('server').value.trim()).origin
  } catch {
    msg.textContent = 'That address is not a web address.'
    return
  }
  // Chrome asks you once to let the extension talk to your FreshJobs site (and nothing else beyond the job sites).
  const granted = await chrome.permissions.request({ origins: [origin + '/*'] })
  if (!granted) {
    msg.textContent = 'Without that permission the extension cannot reach FreshJobs.'
    return
  }
  await chrome.storage.local.set({ server: origin, key: $('key').value.trim() })
  msg.textContent = 'Testing…'
  const r = await chrome.runtime.sendMessage({ type: 'api', path: '/api/ext/queue' })
  msg.textContent = r && r.ok
    ? `✓ Connected as ${r.data.user}. ${r.data.picks.length} prepared job(s) ready to fill.`
    : `✗ ${(r && r.data && r.data.detail) || 'No answer'}`
}
