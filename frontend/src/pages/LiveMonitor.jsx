import { useEffect, useRef, useState } from 'react'
import { DagStream, STREAM_DELAY_MS } from '../components/DagVisualizer.jsx'
import { api } from '../api.js'
import { COLORS, STATUS_LABELS, statusColor, shortAddress, formatClock, formatDuration, formatKas } from '../theme.js'

/* Page 2 : flux continu des blocs Kaspa, détection à la volée, fil d'alertes. */

const POLL_MS = 2500
const KEEP_MS = 45_000 // blocs gardés en mémoire côté navigateur

function Telemetry({ label, value, accent }) {
  return (
    <div className="min-w-[150px] border-l border-line pl-3">
      <div className="text-[11px] uppercase tracking-wide text-muted">{label}</div>
      <div className="font-mono text-2xl font-semibold" style={{ color: accent || '#fff' }}>{value}</div>
    </div>
  )
}

export default function LiveMonitor() {
  const [network, setNetwork] = useState('testnet-10')
  const [running, setRunning] = useState(true)
  const [telemetry, setTelemetry] = useState(null)
  const [alerts, setAlerts] = useState([])
  const [watched, setWatched] = useState([])
  const [error, setError] = useState(null)
  const [notice, setNotice] = useState(null)
  const [selected, setSelected] = useState(null)
  const [flash, setFlash] = useState(false)
  const bufferRef = useRef([])
  const clockOffsetRef = useRef(0)
  const pendingAlertsRef = useRef([])

  useEffect(() => {
    bufferRef.current = []
    pendingAlertsRef.current = []
    setAlerts([])
    setWatched([])
    setTelemetry(null)
    if (!running) return
    let cancelled = false
    const poll = async () => {
      try {
        const data = await api.livePoll(network)
        if (cancelled) return
        clockOffsetRef.current = data.server_time_ms - Date.now()
        const known = new Map(bufferRef.current.map((block) => [block.hash, block]))
        for (const block of data.blocks) {
          if (known.has(block.hash)) known.get(block.hash).txs.push(...block.txs)
          else known.set(block.hash, block)
        }
        const horizon = data.server_time_ms - STREAM_DELAY_MS - KEEP_MS
        bufferRef.current = [...known.values()].filter((block) => block.time_ms >= horizon).sort((a, b) => a.time_ms - b.time_ms)
        pendingAlertsRef.current.push(...data.alerts)
        setTelemetry({ ...data.telemetry, tip: data.tip })
        setWatched(data.watched)
        setError(data.error)
      } catch (problem) {
        if (!cancelled) setError(problem.message)
      }
    }
    poll()
    const pollTimer = setInterval(poll, POLL_MS)
    // Une alerte s'affiche quand les blocs qui l'ont déclenchée arrivent à l'écran, pas avant.
    const alertTimer = setInterval(() => {
      const viewNow = Date.now() + clockOffsetRef.current - STREAM_DELAY_MS
      const due = pendingAlertsRef.current.filter((alert) => alert.at_ms - 3000 <= viewNow)
      if (!due.length) return
      pendingAlertsRef.current = pendingAlertsRef.current.filter((alert) => !due.includes(alert))
      setAlerts((current) => [...due.reverse(), ...current.filter((a) => !due.some((d) => d.id === a.id))].slice(0, 60))
      if (due.some((alert) => alert.level === 'CRITICAL')) {
        setFlash(true)
        setTimeout(() => setFlash(false), 1600)
      }
    }, 250)
    return () => {
      cancelled = true
      clearInterval(pollTimer)
      clearInterval(alertTimer)
    }
  }, [network, running])

  const simulate = async () => {
    try {
      const result = await api.liveSimulate(network)
      setNotice(`Simulation : cellule de ${result.ghost_count} fantômes capturée il y a 45 min ; réveil dans ~${Math.round(8 + STREAM_DELAY_MS / 1000)} s à l'écran.`)
      setTimeout(() => setNotice(null), 28000)
    } catch (problem) {
      setError(problem.message)
    }
  }

  return (
    <div className="flex h-full flex-col">
      {/* Bandeau de télémétrie */}
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2 border-b border-line px-5 py-3">
        <div className="flex items-center gap-2 pr-2">
          <span className={`h-2.5 w-2.5 rounded-full ${running && !error ? 'animate-pulse bg-kaspa' : 'bg-[#ef4444]'}`} />
          <span className="text-sm font-semibold">{running ? 'EN DIRECT' : 'EN PAUSE'}</span>
          <span className="font-mono text-xs text-muted">{network}</span>
        </div>
        <Telemetry label="Blocs / s" value={telemetry ? telemetry.blocks_per_s.toFixed(1) : '—'} accent={COLORS.flow} />
        <Telemetry label="Transactions analysées / min" value={telemetry ? telemetry.tx_per_min.toLocaleString('fr-FR') : '—'} />
        <Telemetry label="Latence d'analyse" value={telemetry ? `${telemetry.latency_ms.toFixed(0)} ms` : '—'} />
        <Telemetry label="Portefeuilles en veille" value={telemetry ? telemetry.dormant_wallets : '—'} accent={telemetry?.dormant_wallets ? COLORS.DORMANT : undefined} />
        <Telemetry label="Total analysé" value={telemetry ? telemetry.analyzed_total.toLocaleString('fr-FR') : '—'} />
        <div className="ml-auto flex items-center gap-2">
          <div className="grid grid-cols-2 gap-1 rounded-md bg-panel p-1 text-xs">
            {[['testnet-10', 'Testnet-10'], ['mainnet', 'Mainnet']].map(([value, label]) => (
              <button key={value} onClick={() => setNetwork(value)} className={`rounded px-2 py-1.5 ${network === value ? 'bg-white/10 text-white' : 'text-muted hover:text-white'}`}>{label}</button>
            ))}
          </div>
          <button onClick={() => setRunning(!running)} className="rounded-md border border-line px-3 py-1.5 text-sm hover:bg-white/5">{running ? '⏸ Pause' : '▶ Reprendre'}</button>
          <button onClick={simulate} disabled={!running} className="rounded-md border border-[#ef4444]/60 px-3 py-1.5 text-sm font-semibold text-[#ef4444] hover:bg-[#ef4444]/10 disabled:opacity-40">Simuler une attaque</button>
        </div>
      </div>
      {(error || notice) && (
        <div className={`border-b px-5 py-1.5 text-xs ${error ? 'border-[#ef4444]/40 bg-[#ef4444]/10 text-[#fca5a5]' : 'border-[#f59e0b]/40 bg-[#f59e0b]/10 text-[#fcd34d]'}`}>
          {error ? `Lecture du réseau en échec (${error}) : nouvel essai dans quelques secondes.` : notice}
        </div>
      )}

      <div className="flex min-h-0 flex-1">
        {/* Flux */}
        <div className={`relative min-w-0 flex-1 transition-shadow duration-300 ${flash ? 'shadow-[inset_0_0_0_2px_#ef4444,inset_0_0_60px_rgba(239,68,68,0.25)]' : ''}`}>
          <DagStream bufferRef={bufferRef} clockOffsetRef={clockOffsetRef} onSelect={setSelected} />
          <div className="pointer-events-none absolute bottom-3 left-5 right-5 flex justify-between text-[11px] text-muted">
            <span>← passé (fondu)</span>
            <span>
              Grands carrés : blocs de la chaîne virtuelle GHOSTDAG · petits carrés : leurs transactions · affichage décalé de {STREAM_DELAY_MS / 1000} s
              {telemetry ? ` (indexation de l'API : ${telemetry.lag_s} s)` : ''}
            </span>
            <span>maintenant →</span>
          </div>
          {selected && (
            <div className="absolute left-5 top-4 w-[360px] rounded-md border border-line bg-panel/95 p-3 text-xs shadow-xl">
              <div className="mb-1 flex items-center justify-between">
                <span className="font-semibold">{selected.kind === 'block' ? 'Bloc de chaîne' : 'Transaction'}</span>
                <button onClick={() => setSelected(null)} className="text-muted hover:text-white">✕</button>
              </div>
              <div className="break-all font-mono text-[11px] text-white">{selected.kind === 'block' ? selected.item.hash : selected.item.id}</div>
              <div className="mt-2 space-y-0.5 text-muted">
                <div>Bloc accepté à {formatClock(selected.block.time_ms)} · score DAA {selected.block.daa_score}</div>
                {selected.kind === 'block' ? (
                  <div>{selected.item.txs.length} transactions acceptées</div>
                ) : (
                  <div>{selected.item.outputs} sorties · {formatKas(selected.item.kas)}</div>
                )}
                {selected.item.flag && <div style={{ color: statusColor(selected.item.flag) }}>{STATUS_LABELS[selected.item.flag]}</div>}
                {selected.block.simulated && <div className="text-[#fcd34d]">Transaction de la simulation de démonstration</div>}
              </div>
            </div>
          )}
        </div>

        {/* Fil d'alertes et cellules surveillées */}
        <aside className="flex w-[360px] shrink-0 flex-col border-l border-line bg-panel">
          <div className="border-b border-line px-4 py-3">
            <h2 className="text-xs font-semibold uppercase tracking-wide text-kaspa">Cellules sous surveillance ({watched.length})</h2>
            <div className="mt-2 max-h-[30vh] space-y-2 overflow-y-auto">
              {watched.map((cell) => (
                <div key={cell.source} className="rounded-md border border-line p-2 text-xs">
                  <div className="flex items-center justify-between">
                    <span className="flex items-center gap-2 font-semibold" style={{ color: statusColor(cell.status === 'FANOUT_DETECTED' ? 'SUSPECT' : cell.status) }}>
                      <span className="h-2.5 w-2.5 rounded-[2px]" style={{ background: 'currentColor' }} />
                      {STATUS_LABELS[cell.status]}
                    </span>
                    <span className="font-mono text-white">{cell.risk_score.toFixed(0)}/100</span>
                  </div>
                  <div className="mt-1 text-muted">
                    {cell.ghost_count} fantômes · {formatKas(cell.total_kas)} · depuis {formatDuration(Date.now() + clockOffsetRef.current - cell.since_ms)}
                    {cell.simulated && <span className="ml-1 rounded bg-[#f59e0b]/15 px-1 text-[#fcd34d]">simulation</span>}
                  </div>
                  {cell.exit_taint.length > 0 && (
                    <div className="mt-1 text-[#c084fc]">
                      Sorties : {cell.exit_taint.map((exit) => `${exit.taint_pct.toFixed(0)} %`).join(' · ')}
                    </div>
                  )}
                </div>
              ))}
              {!watched.length && <div className="text-xs text-muted">Aucune dispersion suspecte retenue pour l'instant. Chaque dispersion repérée est gardée ici jusqu'à son réveil.</div>}
            </div>
          </div>
          <div className="flex min-h-0 flex-1 flex-col px-4 py-3">
            <h2 className="text-xs font-semibold uppercase tracking-wide text-kaspa">Fil d'alertes en direct</h2>
            <div className="mt-2 flex-1 space-y-2 overflow-y-auto">
              {alerts.map((alert) => (
                <div key={alert.id} className="rounded-md border-l-[3px] bg-white/[0.03] px-3 py-2 text-xs" style={{ borderColor: statusColor(alert.level) }}>
                  <div className="flex items-center justify-between">
                    <span className="font-semibold" style={{ color: statusColor(alert.level) }}>{alert.title}</span>
                    <span className="font-mono text-muted">{formatClock(alert.at_ms)}</span>
                  </div>
                  <div className="mt-0.5 text-[#c7ccd4]">{alert.detail}</div>
                  <div className="mt-0.5 font-mono text-[11px] text-muted">
                    source {shortAddress(alert.source)}
                    {alert.simulated && <span className="ml-1 rounded bg-[#f59e0b]/15 px-1 text-[#fcd34d]">simulation</span>}
                  </div>
                </div>
              ))}
              {!alerts.length && <div className="text-xs text-muted">Aucune alerte. Le moteur analyse chaque minute de trafic en continu ; une cellule n'est confirmée qu'à son réveil.</div>}
            </div>
          </div>
        </aside>
      </div>
    </div>
  )
}
