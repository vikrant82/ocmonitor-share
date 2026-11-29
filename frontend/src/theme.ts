import type { AgentNode, AgentStatus } from './types';
export const theme = {
  canvas: '#0b0f17', panel: '#111827', elevated: '#161e2e', hairline: '#1f2937',
  backend: { opencode: '#3b82f6', antigravity: '#a855f7' },
  status: {
    working: '#10b981', waiting_approval: '#f59e0b', queued: '#f59e0b', waiting_coordinator: '#06b6d4',
    finishing: '#eab308', idle: '#64748b', stopped: '#64748b', error: '#f43f5e',
  } satisfies Record<AgentStatus, string>,
  marker: { dcp: '#14b8a6', warn: '#f59e0b', error: '#f43f5e' },
};
export function statusColor(status: AgentStatus): string { return theme.status[status]; }
export type RoleKey = 'root' | 'runner' | 'scw' | 'review' | 'peer' | 'agy' | 'agy-sub' | 'custom';
const roleColors: Record<Exclude<RoleKey, 'custom'>, string> = {
  root: '#3b82f6', runner: '#10b981', scw: '#38bdf8', review: '#f59e0b', peer: '#6366f1', agy: '#a855f7', 'agy-sub': '#a855f7',
};
/** Resolve the visual role from stable node metadata; unknown agents retain their backend identity color. */
export function roleKey(node: Pick<AgentNode, 'kind' | 'backend' | 'agent_name'>): RoleKey {
  const name = (node.agent_name ?? '').trim().toLowerCase().replace(/[ _]+/g, '-');
  if (node.kind === 'root' || name === 'build' || name === 'build-oc-v2') return 'root';
  if (node.kind === 'agy_peer') return 'agy';
  if (node.kind === 'agy_subagent') return 'agy-sub';
  if (node.kind === 'oc_peer') return 'peer';
  if (name === 'runner') return 'runner';
  if (name === 'small-context-worker' || name === 'scw') return 'scw';
  if (name === 'reviewer' || name === 'review') return 'review';
  return 'custom';
}
/** Color used for role accents, normal timeline bars, and compact role labels. */
export function roleColor(node: Pick<AgentNode, 'kind' | 'backend' | 'agent_name'>): string {
  const role = roleKey(node); return role === 'custom' ? theme.backend[node.backend] : roleColors[role];
}
