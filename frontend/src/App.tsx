import { useEffect, useRef, useState } from 'react';
import { fetchHealth, fetchWorkflows } from './api';
import { InspectorDrawer } from './components/InspectorDrawer';
import { SplitPane } from './components/SplitPane';
import { TopBar } from './components/TopBar';
import { TopologyCanvas } from './components/topology/TopologyCanvas';
import { SwimlaneTimeline } from './components/timeline/SwimlaneTimeline';
import { useSessionStream } from './hooks/useSessionStream';
import { useVisualizerStore } from './store';
import { clearDetailCache } from './lib/detail';
import { useProjectedSnapshot } from './hooks/useProjectedSnapshot';
import { useReplayPlayback } from './hooks/useReplayPlayback';
import type { HealthResponse } from './types';
export default function App() {
  const [health, setHealth] = useState<HealthResponse | null>(null); const [healthError, setHealthError] = useState<string | null>(null);
  const [sessionId, setSessionId] = useState<string | null>(() => new URLSearchParams(location.search).get('session'));
  const [paused, setPaused] = useState(false); const clearSelection = useVisualizerStore((s) => s.setSelection);
  const stream = useSessionStream(sessionId, { paused });
  const projected = useProjectedSnapshot(stream.snapshot); useReplayPlayback(stream.snapshot);
  const previousSession = useRef(sessionId);
  useEffect(() => { if (previousSession.current && previousSession.current !== sessionId) clearDetailCache(previousSession.current); previousSession.current = sessionId; }, [sessionId]);
  useEffect(() => { const escape = (event: KeyboardEvent) => { if (event.key === 'Escape') { useVisualizerStore.getState().setDrawerOpen(false); useVisualizerStore.getState().setAlertsOpen(false); } }; window.addEventListener('keydown', escape); return () => window.removeEventListener('keydown', escape); }, []);
  useEffect(() => { let alive = true; fetchHealth().then((data) => { if (!alive) return; setHealth(data); setHealthError(null); if (!sessionId) {
      const querySession = new URLSearchParams(location.search).get('session');
      if (querySession) setSessionId(querySession);
      else if (data.initial_session) setSessionId(data.initial_session);
      else fetchWorkflows().then((items) => { if (alive && items[0]) setSessionId(items[0].root_session_id); }).catch(() => undefined);
    } }).catch((error: unknown) => { if (alive) setHealthError(error instanceof Error ? error.message : 'Backend unavailable'); });
    return () => { alive = false; }; // health selection is resolved once per mount
  // Deliberately keep sessionId out: a user selection must not trigger auto-selection again.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  const select = (id: string) => { if (sessionId) clearDetailCache(sessionId); setSessionId(id); setPaused(false); clearSelection(null); const state = useVisualizerStore.getState(); state.setPlayheadMs(null); state.setPlaying(false); state.setDrawerOpen(false); state.setDrawerTab('overview'); state.setAlertsOpen(false); state.clearFocusRequest(); const url = new URL(location.href); url.searchParams.set('session', id); history.replaceState(null, '', url); };
  if (healthError && !sessionId) return <div className="center-state"><div className="state-card"><b>BACKEND UNAVAILABLE</b><p>{healthError}</p><small>Start the visualizer with <code>ocmonitor web</code>.</small></div></div>;
  const noSessions = health && !sessionId;
  if (noSessions) return <div className="app-shell"><TopBar sessionId={null} onSelect={select} snapshot={null} status="loading" retryMs={0} paused={paused} onTogglePause={() => setPaused(!paused)}/><div className="center-state"><div className="state-card"><b>{health.db_found ? 'NO SESSIONS FOUND' : 'OPENCODE DATABASE NOT FOUND'}</b><p>{health.db_found ? 'There are no workflows to display yet.' : 'The configured opencode.db could not be found.'}</p><small>Check the database path and reload after a session is available.</small></div></div></div>;
  if (stream.error) return <div className="app-shell"><TopBar sessionId={sessionId} onSelect={select} snapshot={null} status={stream.status} retryMs={stream.retryMs} paused={paused} onTogglePause={() => setPaused(!paused)}/><div className="center-state"><div className="state-card error-card"><b>SESSION UNAVAILABLE</b><p>{stream.error}</p><button onClick={() => { const id = sessionId; setSessionId(null); requestAnimationFrame(() => { if (id) setSessionId(id); }); }}>Retry</button></div></div></div>;
  return <div className="app-shell"><TopBar sessionId={sessionId} onSelect={select} snapshot={projected} status={stream.status} retryMs={stream.retryMs} paused={paused} onTogglePause={() => setPaused((p) => !p)}/>
    {projected && sessionId ? <div className="workspace"><SplitPane top={<TopologyCanvas snapshot={projected}/>} bottom={<SwimlaneTimeline snapshot={projected}/>} /><InspectorDrawer rootId={sessionId} snapshot={projected}/></div> : <div className="center-state"><div className="loading-orbit"/><span>Loading session snapshot…</span></div>}
  </div>;
}
