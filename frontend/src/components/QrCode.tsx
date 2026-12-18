import qrcode from 'qrcode-generator'
import { useMemo } from 'react'

// A QR code drawn in the browser as SVG (the text never leaves the page). Used for the
// authenticator setup link, so phone apps can scan it instead of typing the key.
export function QrCode({ text, size = 176, label }: { text: string; size?: number; label: string }) {
  const { path, count } = useMemo(() => {
    const qr = qrcode(0, 'M')
    qr.addData(text)
    qr.make()
    const n = qr.getModuleCount()
    let d = ''
    for (let r = 0; r < n; r++)
      for (let c = 0; c < n; c++) if (qr.isDark(r, c)) d += `M${c + 4} ${r + 4}h1v1h-1z`
    return { path: d, count: n + 8 } // a quiet zone of 4 modules on each side
  }, [text])
  return (
    <svg role="img" aria-label={label} width={size} height={size} viewBox={`0 0 ${count} ${count}`}
      shapeRendering="crispEdges" className="rounded-lg bg-white ring-1 ring-slate-200">
      <rect width={count} height={count} fill="#fff" />
      <path d={path} fill="#000" />
    </svg>
  )
}
