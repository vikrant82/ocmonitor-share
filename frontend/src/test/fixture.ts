import type { AgentNode, SessionGraphSnapshot } from '../types';
const node = (id: string, kind: AgentNode['kind'], parent_id: string | null, backend: AgentNode['backend']): AgentNode => ({
  id, kind, parent_id, label: id, agent_name: kind === 'subagent' ? 'build' : null, backend, model: 'test-model', provider: backend,
  status: kind === 'root' ? 'working' : 'idle', started_at_ms: 1000, ended_at_ms: null, context_tokens: 800, context_limit: 2000,
  cache_hit_pct: 82, cost_usd: 0.1, tokens_input: 100, tokens_output: 40, tokens_cache_read: 80, tokens_cache_write: 10,
  compactions: 1, dcp_checkpoint: 'approaching', waiting_permissions: 0, queued_messages: 0, overtime: false, active_tools: [], conversation_id: null,
});
export const syntheticSnapshot: SessionGraphSnapshot = {
  schema_version: 1, revision: 1, generated_at_ms: 6000, is_live: true, root_session_id: 'ses_root', title: 'Synthetic workflow',
  project_name: 'fixture', start_ms: 1000, end_ms: 6000, total_cost_usd: 0.6, total_tokens: 800, cache_hit_pct: 80, active_agent_count: 1, alerts: [],
  nodes: [node('ses_root', 'root', null, 'opencode'), node('sub_a', 'subagent', 'ses_root', 'opencode'), node('sub_b', 'subagent', 'ses_root', 'opencode'), node('ses_peer', 'oc_peer', 'ses_root', 'opencode'), node('agy:1', 'agy_peer', 'ses_root', 'antigravity'), node('agy_sub:1', 'agy_subagent', 'agy:1', 'antigravity')],
  edges: [{ id: 'edge_sub', source_id: 'ses_root', target_id: 'sub_a', kind: 'spawn', message_count: 1, last_activity_ms: 4000, active_in_flight: true }],
  spans: [{ id: 'span_turn', node_id: 'ses_root', kind: 'turn', label: 'assistant turn', start_ms: 1000, end_ms: 6000, is_running: true, status: 'running', tokens_prompt: 100, tokens_output: 40, cache_hit_pct: 80, cost_usd: 0.1, detail_ref: null },
    { id: 'span_tool', node_id: 'sub_a', kind: 'tool', label: 'Read', start_ms: 2000, end_ms: 3000, is_running: false, status: 'ok', tokens_prompt: null, tokens_output: null, cache_hit_pct: null, cost_usd: null, detail_ref: 'tool:read' }],
  messages: [{ id: 'msg_1', from_node_id: 'ses_root', to_node_id: 'sub_a', kind: 'task_spawn', timestamp_ms: 2100, summary: 'Build requested', detail_ref: null }],
  markers: [{ id: 'marker_1', node_id: 'ses_root', kind: 'dcp_prune', timestamp_ms: 5000, label: 'Context pruned', severity: 'info', detail_ref: null }],
};
