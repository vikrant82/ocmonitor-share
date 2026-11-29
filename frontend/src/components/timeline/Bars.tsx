import { roleColor, statusColor } from '../../theme';
import type { AgentNode, TimelineSpan } from '../../types';
import type { TimeScale, TimeView } from '../../lib/timeScale';
export function Bars({ spans, node, view, scale, width, y, showTools, dimmed, onSelect, onHover }: {
  spans: TimelineSpan[]; node: Pick<AgentNode, 'id' | 'backend' | 'kind' | 'agent_name'>; view: TimeView; scale: TimeScale; width: number; y: number; showTools: boolean; dimmed: (id: string) => boolean; onSelect: (id: string) => void; onHover: (nodeId: string | null) => void;
}) {
  const accent = roleColor(node);
  return <g>{spans.filter((span) => span.node_id === node.id && (showTools || span.kind !== 'tool')).map((span) => {
    const x1 = Math.max(0, scale.msToX(span.start_ms)); const x2 = Math.min(width, scale.msToX(span.is_running ? Math.max(span.end_ms, view.endMs) : span.end_ms)); const w = Math.max(3, x2 - x1);
    const wait = span.kind === 'wait' || span.kind === 'permission_wait'; const h = span.kind === 'tool' ? 8 : wait ? 14 : 22; const yy = span.kind === 'turn' ? y + 8 : y + (26 - h) / 2;
    const fill = span.status === 'error' ? statusColor('error') : wait ? 'url(#wait-pattern)' : accent;
    return <g key={span.id} className={`timeline-item ${dimmed(span.id) && dimmed(node.id) ? 'dimmed' : ''}`} onClick={() => onSelect(span.id)} onMouseEnter={() => onHover(node.id)} onMouseLeave={() => onHover(null)}>
      <rect x={x1} y={yy} width={w} height={h} rx={4} fill={fill} opacity={span.kind === 'turn' ? 0.55 : span.kind === 'tool' ? 1 : 0.82} stroke={span.kind === 'turn' ? accent : span.is_running ? '#e2e8f0' : 'none'} strokeWidth={span.kind === 'turn' ? 1 : span.is_running ? 1 : 0} className={span.is_running ? 'running-bar' : ''}/>
      <title>{span.label} · {new Date(span.start_ms).toLocaleTimeString()} – {span.is_running ? 'now' : new Date(span.end_ms).toLocaleTimeString()}</title>
    </g>;
  })}</g>;
}
