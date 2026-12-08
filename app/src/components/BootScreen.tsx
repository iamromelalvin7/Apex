import { useEffect, useRef, useState } from 'react'

const STEPS = [
  'Initializing Rust core',
  'Mounting display matrix',
  'Calibrating optic array',
  'Spawning neural cortex (Python)',
  'Establishing brain link',
]

const MIN_MS = 4200
const MAX_WAIT_MS = 15000

/** The Apex mark: the A with rays and the green swoosh (same artwork as the app icon). */
function ApexMark() {
  return (
    <svg className="boot-mark" viewBox="0 -10 120 132" aria-hidden="true">
      <defs>
        <linearGradient id="apex-l" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0" stopColor="#19d0f7" />
          <stop offset="1" stopColor="#1d78f0" />
        </linearGradient>
        <linearGradient id="apex-r" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0" stopColor="#17a9f5" />
          <stop offset="1" stopColor="#1560e2" />
        </linearGradient>
        <linearGradient id="apex-sw" x1="0" y1="1" x2="1" y2="0">
          <stop offset="0" stopColor="#0fc77a" />
          <stop offset="1" stopColor="#46e8a8" />
        </linearGradient>
      </defs>
      <g stroke="#19c9f6" strokeWidth="7" fill="none" transform="translate(0 8)">
        <path d="M60 2V-7" />
        <path d="M72 9 79 2" />
        <path d="M48 9 41 2" />
        <path d="M78 21 89 19" />
        <path d="M42 21 31 19" />
      </g>
      <g transform="translate(0 8)">
        <path d="M6 110 L52 31 Q60 18 68 31 L60 60 L34 110 Z" fill="url(#apex-l)" />
        <path d="M68 31 L114 110 L86 110 L60 60 Z" fill="url(#apex-r)" />
        <path d="M2 111 C24 86 54 72 92 62 C97 61 99 65 95 67 C70 76 48 90 32 111 Z" fill="url(#apex-sw)" />
      </g>
    </svg>
  )
}

/**
 * "Welcome to Apex". Runs through the boot steps, holds on the last one
 * until the brain is actually connected (or gives up after MAX_WAIT_MS), then
 * calls onDone so the HUD can take over.
 */
export default function BootScreen({ connected, onDone }: { connected: boolean; onDone: () => void }) {
  const [elapsed, setElapsed] = useState(0)
  const [leaving, setLeaving] = useState(false)

  useEffect(() => {
    const start = performance.now()
    const id = setInterval(() => setElapsed(performance.now() - start), 50)
    return () => clearInterval(id)
  }, [])

  const timeProgress = Math.min(1, elapsed / MIN_MS)
  // Hold at 92% until the brain is up.
  const progress = connected ? timeProgress : Math.min(timeProgress, 0.92)
  const ready = progress >= 1 || elapsed > MAX_WAIT_MS
  const stepIndex = Math.min(STEPS.length - 1, Math.floor(progress * STEPS.length))

  const onDoneRef = useRef(onDone)
  onDoneRef.current = onDone

  // Start the fade once, then hand over to the HUD. The timer must not depend on
  // `leaving`, or flipping it would cancel the hand-over.
  useEffect(() => {
    if (!ready) return
    setLeaving(true)
    const id = setTimeout(() => onDoneRef.current(), 900)
    return () => clearTimeout(id)
  }, [ready])

  const pct = Math.round((ready ? 1 : progress) * 100)

  return (
    <div className={`boot ${leaving ? 'leaving' : ''}`}>
      <div className="boot-inner">
        <ApexMark />
        <div className="boot-sub">WELCOME TO</div>
        <h1 className="boot-title" data-text="APEX">
          APEX
        </h1>
        <div className="boot-bar">
          <div className="boot-fill" style={{ width: `${pct}%` }} />
        </div>
        <div className="boot-status">
          <span>{ready ? (connected ? 'ALL SYSTEMS ONLINE' : 'BRAIN OFFLINE — CONTINUING') : STEPS[stepIndex]}</span>
          <span>{pct}%</span>
        </div>
        <ul className="boot-steps">
          {STEPS.map((s, i) => (
            <li key={s} className={i < stepIndex || ready ? 'done' : i === stepIndex ? 'active' : ''}>
              {i < stepIndex || ready ? '■' : i === stepIndex ? '▶' : '□'} {s}
            </li>
          ))}
        </ul>
      </div>
    </div>
  )
}
