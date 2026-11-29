import { useMemo } from 'react';
import { useVisualizerStore } from '../store';
import type { SessionGraphSnapshot } from '../types';
import { projectSnapshotAt, type ProjectedSnapshot } from '../lib/replay';
/** Shared replay projection used by every pane and the top-bar KPIs/alerts. */
export function useProjectedSnapshot(snapshot: SessionGraphSnapshot | null): ProjectedSnapshot | null {
  const playheadMs = useVisualizerStore((state) => state.playheadMs);
  return useMemo(() => snapshot ? projectSnapshotAt(snapshot, playheadMs) : null, [snapshot, playheadMs]);
}
