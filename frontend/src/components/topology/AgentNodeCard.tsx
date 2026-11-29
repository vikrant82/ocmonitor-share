import { Handle, Position, type NodeProps } from '@xyflow/react';
import { formatCost, formatPct, formatTokens } from '../../lib/format';
import { roleColor, roleKey, statusColor, theme } from '../../theme';
import type { AgentNode } from '../../types';
import type { ProjectedStatus } from '../../lib/replay';
export interface AgentNodeData extends Omit<AgentNode, 'status'> { status: ProjectedStatus; dimmed?: boolean; highlighted?: boolean }
export function AgentNodeCard({ data, selected }: NodeProps & { data: AgentNodeData }) {
  const node = data; const accent = roleColor(node); const role = roleKey(node); const fill = node.context_tokens != null && node.context_limit ? Math.min(100, node.context_tokens / node.context_limit * 100) : 0;
  const color = node.status === 'not_spawned' ? theme.status.idle : statusColor(node.status);
  const tool = node.active_tools[0]; const icon = ({ root: '◉', subagent: '◇', oc_peer: '↔', agy_peer: '✦', agy_subagent: '⌘' } as const)[node.kind];
  return <div className={`agent-card ${selected || data.highlighted ? 'selected' : ''} ${data.dimmed ? 'dimmed' : ''} ${node.status === 'not_spawned' ? 'not-spawned' : ''}`} style={{ borderColor: `${accent}55`, borderTopColor: accent, borderLeftColor: accent, borderTopWidth: 2, borderLeftWidth: 3 }}>
    <Handle type="target" position={Position.Left} />
    <div className="agent-heading"><span className="kind-icon" style={{ color: accent }}>{icon}</span><b title={node.label}>{node.label}</b><span className="backend-tag" style={{ color: accent, borderColor: `${accent}88`, background: `${accent}18` }}>{role}</span><i className={`status-dot ${node.status === 'working' ? 'pulse' : ''}`} style={{ backgroundColor: color }} title={node.status} /></div>
    <div className="agent-role">{node.agent_name ?? node.kind.replace('_', ' ').toUpperCase()}</div>
    <div className="agent-model">{node.model ?? 'model unknown'}</div>
    {node.context_limit != null && <div className="context-row"><span>CTX</span><div className="context-track"><i style={{ width: `${fill}%`, background: fill > 90 ? '#f43f5e' : fill > 75 ? '#f59e0b' : accent }} /></div><small>{formatTokens(node.context_tokens ?? 0)} / {formatTokens(node.context_limit)}</small></div>}
    <div className="agent-foot"><span>cache {formatPct(node.cache_hit_pct)}</span><b>{formatCost(node.cost_usd)}</b></div>
    <div className="agent-flags">{node.compactions > 0 && <span>{node.compactions}× compact</span>}{node.dcp_checkpoint && node.dcp_checkpoint !== 'ok' && <span className="warn-chip">DCP {node.dcp_checkpoint}</span>}{tool && <span className="tool-chip">{tool.name}{node.active_tools.length > 1 ? ` +${node.active_tools.length - 1}` : ''}</span>}{node.waiting_permissions > 0 && <span className="warn-chip">⚠ approval</span>}</div>
    <Handle type="source" position={Position.Right} />
  </div>;
}
