import { theme } from '../../theme';
import type { AgentNode, TimelineMessage } from '../../types';
import type { TimeScale } from '../../lib/timeScale';
import { arrowEmphasis, type MessageMode } from '../../lib/messageMode';
export function Arrows({ messages, rowById, scale, rowHeight, dimmed, onSelect, mode, relatedNodeIds, relatedMessageIds, playheadMs, onHover }: {
  messages: TimelineMessage[]; rowById: Map<string, number>; scale: TimeScale; rowHeight: number; dimmed: (id: string) => boolean; onSelect: (id: string) => void;
  mode: MessageMode; relatedNodeIds: Set<string>; relatedMessageIds: Set<string>; playheadMs: number | null; onHover: (id: string | null) => void;
}) {
  return <g>{messages.map((message) => {
    const from = rowById.get(message.from_node_id); const to = rowById.get(message.to_node_id); if (from == null || to == null) return null;
    const emphasis = arrowEmphasis(message, mode, relatedNodeIds, relatedMessageIds, playheadMs); const sx = scale.msToX(message.timestamp_ms); const sy = 100 + from * rowHeight + rowHeight / 2; const ey = 100 + to * rowHeight + rowHeight / 2; const color = message.kind.startsWith('peer') ? theme.backend.antigravity : theme.backend.opencode;
    return <g key={message.id} className={`timeline-item ${dimmed(message.id) && !emphasis.connected ? 'dimmed' : ''}`} style={{ opacity: emphasis.opacity, pointerEvents: emphasis.interactive ? 'auto' : 'none', cursor: emphasis.interactive ? 'pointer' : 'default' }} onClick={emphasis.interactive ? () => onSelect(message.id) : undefined} onMouseEnter={emphasis.interactive ? () => onHover(message.id) : undefined} onMouseLeave={emphasis.interactive ? () => onHover(null) : undefined}>
      <path d={`M ${sx} ${sy} C ${sx + 30} ${sy}, ${sx + 30} ${ey}, ${sx} ${ey}`} fill="none" stroke={color} strokeWidth={emphasis.strokeWidth} strokeDasharray={message.kind === 'peer_send' ? '4 3' : undefined} markerEnd={emphasis.showArrowhead ? 'url(#arrowhead)' : undefined} pointerEvents={emphasis.interactive ? 'stroke' : 'none'} />
      <circle cx={sx} cy={sy} r="3" fill={color} pointerEvents={emphasis.interactive ? 'all' : 'none'}/><title>{message.kind}: {message.summary} · {new Date(message.timestamp_ms).toLocaleTimeString()}</title>
    </g>;
  })}</g>;
}
export function agentById(nodes: AgentNode[]): Map<string, AgentNode> { return new Map(nodes.map((n) => [n.id, n])); }
