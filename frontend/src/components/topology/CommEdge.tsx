import { BaseEdge, EdgeLabelRenderer, getSmoothStepPath, type Edge, type EdgeProps } from '@xyflow/react';
import type { CommEdge as CommEdgeModel } from '../../types';
export interface CommEdgeData extends Record<string, unknown> { color: string; kind: CommEdgeModel['kind']; messageCount: number; inFlight: boolean; fallback: boolean }
export function CommEdge({ id, sourceX, sourceY, targetX, targetY, sourcePosition, targetPosition, markerEnd, data, selected }: EdgeProps<Edge<CommEdgeData, 'communication'>>) {
  const [path, labelX, labelY] = getSmoothStepPath({ sourceX, sourceY, targetX, targetY, sourcePosition, targetPosition, borderRadius: 8 });
  const style = { stroke: data?.color ?? '#64748b', strokeWidth: selected || data?.inFlight ? 2.5 : 1.5,
    strokeDasharray: data?.fallback ? '3 5' : data?.kind === 'peer_pair' ? '6 4' : data?.inFlight ? '7 5' : undefined,
    animation: data?.inFlight ? 'edge-dash 1s linear infinite' : undefined };
  return <>
    <BaseEdge id={id} path={path} markerEnd={markerEnd} style={style}/>
    {data?.messageCount ? <EdgeLabelRenderer><div style={{ position: 'absolute', pointerEvents: 'all', transform: `translate(-50%, -50%) translate(${labelX}px,${labelY}px)`, color: '#dbe5f1', background: '#111827', border: '1px solid #334155', borderRadius: 8, padding: '2px 5px', fontSize: 9 }}>{data.messageCount}</div></EdgeLabelRenderer> : null}
  </>;
}
