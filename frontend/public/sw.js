// FreshJobs service worker: phone notifications only (no offline caching, so the app is always live data).
// The server sends an empty push (no payload to decrypt); this asks /api/push/latest, with the user's login,
// what to show, and opens the job when the notification is tapped.

self.addEventListener('install', () => self.skipWaiting())
self.addEventListener('activate', (event) => event.waitUntil(self.clients.claim()))

self.addEventListener('push', (event) => {
  event.waitUntil((async () => {
    let note = { title: 'New jobs on FreshJobs', body: 'Open FreshJobs to see them.', url: '/', tag: 'freshjobs' }
    try {
      const r = await fetch('/api/push/latest', { credentials: 'include', cache: 'no-store' })
      if (r.ok) note = { ...note, ...(await r.json()) }
    } catch (e) {
      // offline or logged out: the generic note still tells the user to look
    }
    await self.registration.showNotification(note.title, {
      body: note.body,
      tag: note.tag,
      icon: '/icons/icon-192.png',
      badge: '/icons/badge-96.png',
      data: { url: note.url || '/', posts: note.posts_url || null },
      // A one-job note: a button that opens LinkedIn's own live search for people posting about this job.
      actions: note.posts_url ? [{ action: 'posts', title: 'Who posted it?' }] : [],
    })
  })())
})

self.addEventListener('notificationclick', (event) => {
  event.notification.close()
  const data = event.notification.data || {}
  if (event.action === 'posts' && data.posts) {
    event.waitUntil(self.clients.openWindow(data.posts))
    return
  }
  const url = new URL(data.url || '/', self.location.origin).href
  event.waitUntil((async () => {
    const open = await self.clients.matchAll({ type: 'window', includeUncontrolled: true })
    for (const c of open) {
      if (new URL(c.url).origin === self.location.origin && 'navigate' in c) {
        await c.focus()
        return c.navigate(url)
      }
    }
    return self.clients.openWindow(url)
  })())
})
