import '@fontsource-variable/inter'
import '@fontsource-variable/plus-jakarta-sans'
import { MutationCache, QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { toast } from './toast'
import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import App from './App.tsx'
import './index.css'

// A reload starts at the top. The browser's own scroll restoration put the page halfway down the job list,
// because the list loads a moment after the page does.
if ('scrollRestoration' in history) history.scrollRestoration = 'manual'
window.scrollTo(0, 0)

// An action that fails and has no error handling of its own says so (a toast), instead of failing silently:
// read-only "view as" (403), the network, a busy server. Logged out (401) and "starting up" have their own screens.
const mutationCache = new MutationCache({
  onError: (error, _vars, _ctx, mutation) => {
    if (mutation.options.onError) return
    const msg = error instanceof Error ? error.message : String(error)
    if (/^401\b|log in|starting up/i.test(msg)) return
    toast(`That didn't work: ${msg}`)
  },
})
const queryClient = new QueryClient({ mutationCache, defaultOptions: { queries: { refetchOnWindowFocus: true, staleTime: 30_000 } } })

// The service worker shows phone notifications (public/sw.js); it caches nothing, so the app stays live data.
if ('serviceWorker' in navigator && window.isSecureContext) {
  window.addEventListener('load', () => { navigator.serviceWorker.register('/sw.js').catch(() => {}) })
}

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <App />
    </QueryClientProvider>
  </StrictMode>,
)
