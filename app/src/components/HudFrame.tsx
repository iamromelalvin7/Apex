import { useEffect, useState } from 'react'

function pad(n: number) {
  return n.toString().padStart(2, '0')
}

export default function HudFrame({
  connected,
  startedAt,
  deep = false,
  persona,
}: {
  connected: boolean
  startedAt: number
  /** Deep mode: the Claude brain is answering. */
  deep?: boolean
  /** The personality preset's display name. */
  persona?: string
}) {
  const [now, setNow] = useState(() => new Date())
  useEffect(() => {
    const id = setInterval(() => setNow(new Date()), 1000)
    return () => clearInterval(id)
  }, [])

  const up = Math.floor((now.getTime() - startedAt) / 1000)
  const uptime = `${pad(Math.floor(up / 3600))}:${pad(Math.floor((up % 3600) / 60))}:${pad(up % 60)}`

  return (
    <div className="frame">
      <span className="corner tl" />
      <span className="corner tr" />
      <span className="corner bl" />
      <span className="corner br" />

      <div className="top-left">
        <div className="brand">APEX</div>
        <div className="brand-sub">PERSONAL INTELLIGENCE</div>
        <div className="sub">
          <i className={`pip ${connected ? 'acc' : 'off'}`} />
          {connected ? 'All systems operational' : 'Brain link down'}
        </div>
        {connected && (
          <div className="sub">
            <i className={`pip ${deep ? 'acc' : 'off'}`} />
            {deep ? 'DEEP BRAIN' : 'QUICK BRAIN'}
            {persona ? ` · ${persona.toUpperCase()}` : ''}
          </div>
        )}
      </div>

      <div className="top-right">
        <div className="clock">
          {pad(now.getHours())}:{pad(now.getMinutes())}
          <span className="sec">:{pad(now.getSeconds())}</span>
        </div>
        <div className="sub">
          {now.toDateString().toUpperCase()} · UP {uptime}
        </div>
      </div>
    </div>
  )
}
