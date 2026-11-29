import { useEffect } from 'react';
import type { SessionGraphSnapshot } from '../types';
import { useVisualizerStore } from '../store';
/** Advances deterministic replay time from animation-frame deltas and stops at the session end. */
export function useReplayPlayback(snapshot: SessionGraphSnapshot | null): void {
  const playing = useVisualizerStore((state) => state.playing); const speed = useVisualizerStore((state) => state.speed);
  useEffect(() => {
    if (!playing || !snapshot) return;
    let time = useVisualizerStore.getState().playheadMs ?? snapshot.start_ms; let previous: number | null = null; let frame = 0;
    const tick = (now: number) => {
      if (previous !== null) time += (now - previous) * speed; previous = now;
      if (time >= snapshot.end_ms) {
        if (snapshot.is_live) useVisualizerStore.getState().setPlayheadMs(null);
        else useVisualizerStore.getState().setPlayheadMs(snapshot.end_ms);
        useVisualizerStore.getState().setPlaying(false); return;
      }
      useVisualizerStore.getState().setPlayheadMs(Math.max(snapshot.start_ms, Math.round(time)));
      frame = requestAnimationFrame(tick);
    };
    frame = requestAnimationFrame(tick); return () => cancelAnimationFrame(frame);
  }, [playing, speed, snapshot?.root_session_id, snapshot?.start_ms, snapshot?.end_ms, snapshot?.is_live]);
}
