import type { LaneRow } from '../../lib/tree';
import { roleColor, roleKey, statusColor, theme } from '../../theme';
const roleLabel = { root: 'root', runner: 'runner', scw: 'scw', review: 'review', peer: 'peer', agy: 'agy', 'agy-sub': 'agy-sub', custom: 'agent' } as const;
export function LaneHeaders({ rows, collapsed, onToggle, onSelect, selectedIds, onFocus, onHover }: {
  rows: LaneRow[]; collapsed: Set<string>; onToggle: (id: string) => void; onSelect: (id: string) => void; selectedIds: Set<string>;
  onFocus: (id: string) => void; onHover: (id: string | null) => void;
}) {
  return <><div className="axis-spacer" /><div className="lane-rows">{rows.map(({ node, depth, hasChildren }) => { const key = roleKey(node); const accent = roleColor(node); return <div key={node.id} className={`lane-header ${selectedIds.has(node.id) ? 'selected' : ''}`} style={{ paddingLeft: 9 + depth * 14 }} onMouseEnter={() => onHover(node.id)} onMouseLeave={() => onHover(null)} title={`${node.label} · ${node.agent_name ?? node.kind} · ${node.id}`}>
    {hasChildren ? <span className="collapse-toggle" onClick={(event) => { event.stopPropagation(); onToggle(node.id); }}>{collapsed.has(node.id) ? '▸' : '▾'}</span> : <span className="collapse-toggle spacer">·</span>}
    <button className="lane-main" onClick={() => onSelect(node.id)}><i style={{ backgroundColor: node.status === 'not_spawned' ? theme.status.idle : statusColor(node.status) }} className={node.status === 'working' ? 'pulse' : ''}/><b>{node.label}</b><small className="role-pill" style={{ color: accent, borderColor: `${accent}66`, backgroundColor: `${accent}14` }}>{roleLabel[key]}</small></button>
    <button className="lane-focus" aria-label={`Focus ${node.label}`} title="Focus node and neighbors" onClick={() => onFocus(node.id)}>⌖</button>
  </div>; })}</div></>;
}
