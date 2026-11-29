import { useEffect, useState } from 'react';
import { fetchSnapshot } from '../api';
import type { SessionGraphSnapshot } from '../types';
export type StreamStatus = 'loading' | 'connected' | 'paused' | 'ended' | 'error';
export function useSessionStream(rootId: string | null, options: { paused: boolean }) {
  const [snapshot, setSnapshot] = useState<SessionGraphSnapshot | null>(null);
  const [status, setStatus] = useState<StreamStatus>('loading'); const [retryMs, setRetryMs] = useState(0); const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    setSnapshot(null); setError(null); setRetryMs(0);
    if (!rootId) { setStatus('loading'); return; }
    let active = true; let source: EventSource | null = null; let timer = 0; let delay = 500; let historical = false;
    const accept = (data: string) => {
      try {
        const next = JSON.parse(data) as SessionGraphSnapshot;
        if (!active) return;
        historical = !next.is_live;
        setSnapshot((current) => !current || next.revision >= current.revision ? next : current);
        if (historical) { setStatus('ended'); source?.close(); source = null; }
      } catch { /* malformed event is ignored; the next full snapshot repairs state */ }
    };
    const connect = () => {
      if (!active || options.paused) { setStatus('paused'); return; }
      setStatus('loading'); source = new EventSource(`/api/sessions/${encodeURIComponent(rootId)}/stream`);
      const onData = (event: Event) => { const message = event as MessageEvent<string>; accept(message.data); if (active) { delay = 500; setRetryMs(0); setStatus(historical ? 'ended' : 'connected'); } };
      source.addEventListener('snapshot', onData); source.addEventListener('update', onData);
      source.addEventListener('heartbeat', () => { if (active && !historical) setStatus('connected'); });
      source.onerror = () => {
        source?.close(); source = null; if (!active || options.paused) return;
        setStatus('paused'); setRetryMs(delay); timer = window.setTimeout(connect, delay); delay = Math.min(10000, delay * 2);
      };
    };
    fetchSnapshot(rootId).then((first) => {
      if (!active) return; setSnapshot(first);
      if (!first.is_live) { setStatus('ended'); return; }
      if (options.paused) setStatus('paused'); else connect();
    }).catch((cause: unknown) => { if (active) { setStatus('error'); setError(cause instanceof Error ? cause.message : 'Unable to load session'); } });
    return () => { active = false; source?.close(); window.clearTimeout(timer); };
  }, [rootId, options.paused]);
  return { snapshot, status, retryMs, error };
}
