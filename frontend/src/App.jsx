import { useState } from 'react'
import SnapshotLab from './pages/SnapshotLab.jsx'
import LiveMonitor from './pages/LiveMonitor.jsx'

const PAGES = [
  ['lab', 'Snapshot & Attack Lab'],
  ['live', 'Live DAG Monitor'],
]

function Logo() {
  return (
    <svg width="26" height="26" viewBox="0 0 26 26" aria-hidden="true">
      <path d="M6 13 L13 6 M6 13 L13 20 M13 6 L20 13 M13 20 L20 13" stroke="#49EACB" strokeWidth="1.6" fill="none" />
      <rect x="2.5" y="9.5" width="7" height="7" rx="1.6" fill="#4A7096" />
      <rect x="9.5" y="2.5" width="7" height="7" rx="1.6" fill="#F59E0B" />
      <rect x="9.5" y="16.5" width="7" height="7" rx="1.6" fill="#EF4444" />
      <rect x="16.5" y="9.5" width="7" height="7" rx="1.6" fill="#A855F7" />
    </svg>
  )
}

export default function App() {
  const [page, setPage] = useState('lab')
  return (
    <div className="flex h-full flex-col">
      <header className="flex h-14 shrink-0 items-center justify-between border-b border-line px-5">
        <div className="flex items-center gap-3">
          <Logo />
          <span className="text-[17px] font-semibold tracking-tight">Silent<span className="text-kaspa">DAG</span></span>
          <span className="hidden text-xs text-muted md:inline">Cellules dormantes sur le BlockDAG Kaspa</span>
        </div>
        <nav className="flex h-full items-stretch gap-1">
          {PAGES.map(([key, label]) => (
            <button key={key} onClick={() => setPage(key)} className={`border-b-2 px-4 text-sm transition-colors ${page === key ? 'border-kaspa text-white' : 'border-transparent text-muted hover:text-white'}`}>
              {label}
            </button>
          ))}
        </nav>
      </header>
      {/* Le laboratoire reste monté : sa capture survit à un aller-retour sur le moniteur. */}
      <div className={`min-h-0 flex-1 ${page === 'lab' ? '' : 'hidden'}`}><SnapshotLab /></div>
      {page === 'live' && <div className="min-h-0 flex-1"><LiveMonitor /></div>}
    </div>
  )
}
