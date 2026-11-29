import { useVisualizerStore, type ReplaySpeed } from '../store';
import type { ProjectedSnapshot } from '../lib/replay';
function readout(start: number, at: number): string {
  const seconds = Math.max(0, Math.floor((at - start) / 1000)); const elapsed = `+${String(Math.floor(seconds / 60)).padStart(2, '0')}:${String(seconds % 60).padStart(2, '0')}`;
  return `${elapsed} · ${new Date(at).toLocaleTimeString([], { hour12: false })}`;
}
export function ReplayControls({ snapshot }: { snapshot: ProjectedSnapshot | null }) {
  const playheadMs = useVisualizerStore((s) => s.playheadMs); const playing = useVisualizerStore((s) => s.playing); const speed = useVisualizerStore((s) => s.speed);
  const setPlayhead = useVisualizerStore((s) => s.setPlayheadMs); const setPlaying = useVisualizerStore((s) => s.setPlaying); const setSpeed = useVisualizerStore((s) => s.setSpeed);
  const at = snapshot ? playheadMs ?? snapshot.end_ms : 0;
  return <div data-slot="replay-controls" className="replay-controls">
    <button className="replay-button" disabled={!snapshot} onClick={() => { if (playing) setPlaying(false); else { if (playheadMs === null) setPlayhead(snapshot?.start_ms ?? null); setPlaying(true); } }}>{playing ? 'Ⅱ' : '▶'} {playing ? 'Pause' : 'Play'}</button>
    <select aria-label="Playback speed" value={speed} onChange={(event) => setSpeed(Number(event.target.value) as ReplaySpeed)}><option value={1}>1×</option><option value={5}>5×</option><option value={20}>20×</option><option value={60}>60×</option></select>
    <span className="playhead-readout">{snapshot ? readout(snapshot.start_ms, at) : '—'}</span>
    <button className="replay-button jump-live" disabled={!snapshot} onClick={() => { setPlaying(false); setPlayhead(snapshot?.is_live ? null : snapshot?.end_ms ?? null); }}>{snapshot?.is_live ? 'Jump to Live' : 'End'}</button>
  </div>;
}
