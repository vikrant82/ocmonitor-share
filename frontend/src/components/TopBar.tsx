import { formatCost, formatPct, formatTokens } from '../lib/format';
import type { ProjectedSnapshot } from '../lib/replay';
import type { StreamStatus } from '../hooks/useSessionStream';
import { SessionPicker } from './SessionPicker';
import { ReplayControls } from './ReplayControls';
import { AlertsMenu } from './AlertsMenu';
export function TopBar({ sessionId, onSelect, snapshot, status, retryMs, paused, onTogglePause }: {
  sessionId: string | null; onSelect: (id: string) => void; snapshot: ProjectedSnapshot | null; status: StreamStatus;
  retryMs: number; paused: boolean; onTogglePause: () => void;
}) {
  const live = status === 'connected' && snapshot?.is_live;
  const badge = snapshot && !snapshot.is_live ? 'ENDED' : live ? 'LIVE' : status === 'error' ? 'ERROR' : 'PAUSED';
  return <header className="topbar"><SessionPicker selected={sessionId} onSelect={onSelect} />
    <button className={`stream-pill ${live ? 'is-live' : badge === 'ENDED' ? 'is-ended' : 'is-paused'}`} onClick={onTogglePause} title={paused ? 'Resume live updates' : 'Pause live updates'}>
      <i />{badge}{!live && badge !== 'ENDED' && status !== 'error' && <small>{retryMs ? `retry ${Math.ceil(retryMs / 1000)}s` : paused ? 'manual' : status === 'loading' ? 'connecting' : 'reconnecting'}</small>}
    </button>
    <div className="kpis">
      <Kpi label="ACTIVE AGENTS" value={snapshot ? String(snapshot.active_agent_count) : '—'} />
      <Kpi label="TOTAL COST" value={snapshot ? formatCost(snapshot.total_cost_usd) : '—'} />
      <Kpi label="CACHE HIT" value={formatPct(snapshot?.cache_hit_pct)} />
      <Kpi label="TOKENS" value={snapshot ? formatTokens(snapshot.total_tokens) : '—'} />
    </div>
    <AlertsMenu alerts={snapshot?.alerts ?? []}/><ReplayControls snapshot={snapshot}/>
  </header>;
}
function Kpi({ label, value }: { label: string; value: string }) { return <div className="kpi"><small>{label}</small><b>{value}</b></div>; }
