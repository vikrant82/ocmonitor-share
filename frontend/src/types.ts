export type AgentKind = 'root' | 'subagent' | 'oc_peer' | 'agy_peer' | 'agy_subagent';
export type AgentStatus = 'working' | 'waiting_approval' | 'waiting_coordinator' | 'queued' | 'finishing' | 'idle' | 'stopped' | 'error';
export interface WorkflowListItem {
  root_session_id: string; title: string; project_name: string; directory: string | null;
  started_at_ms: number; updated_at_ms: number; is_live: boolean; subagent_count: number;
  oc_peer_count: number; agy_peer_count: number; total_cost_usd: number; total_tokens: number;
  cache_hit_pct: number | null;
}
export interface BottleneckAlert {
  id: string; node_id: string; severity: 'info' | 'warn' | 'critical';
  kind: 'waiting_approval' | 'overtime' | 'high_context' | 'compaction_risk' | 'cache_miss' | 'error';
  message: string; timestamp_ms: number;
}
export interface ActiveToolChip { call_id: string; name: string; started_at_ms: number }
export interface AgentNode {
  id: string; kind: AgentKind; parent_id: string | null; label: string; agent_name: string | null;
  backend: 'opencode' | 'antigravity'; model: string | null; provider: string | null; status: AgentStatus;
  started_at_ms: number | null; ended_at_ms: number | null; context_tokens: number | null;
  context_limit: number | null; cache_hit_pct: number | null; cost_usd: number; tokens_input: number;
  tokens_output: number; tokens_cache_read: number; tokens_cache_write: number; compactions: number;
  dcp_checkpoint: 'ok' | 'approaching' | 'reached' | null; waiting_permissions: number;
  queued_messages: number; overtime: boolean; active_tools: ActiveToolChip[]; conversation_id: string | null;
}
export interface CommEdge {
  id: string; source_id: string; target_id: string; kind: 'spawn' | 'peer_pair' | 'subagent_spawn';
  message_count: number; last_activity_ms: number | null; active_in_flight: boolean;
}
export interface TimelineSpan {
  id: string; node_id: string; kind: 'turn' | 'tool' | 'wait' | 'permission_wait'; label: string;
  start_ms: number; end_ms: number; is_running: boolean; status: 'ok' | 'running' | 'error' | 'blocked';
  tokens_prompt: number | null; tokens_output: number | null; cache_hit_pct: number | null;
  cost_usd: number | null; detail_ref: string | null;
}
export interface TimelineMessage {
  id: string; from_node_id: string; to_node_id: string;
  kind: 'task_spawn' | 'task_resume' | 'task_return' | 'peer_start' | 'peer_send' | 'peer_report' | 'peer_stop' | 'subagent_message';
  timestamp_ms: number; summary: string; detail_ref: string | null;
}
export interface TimelineMarker {
  id: string; node_id: string; kind: 'dcp_prune' | 'dcp_compress' | 'compaction' | 'cache_miss' | 'overtime' | 'error';
  timestamp_ms: number; label: string; severity: 'info' | 'warn' | 'critical'; detail_ref: string | null;
}
export interface SessionGraphSnapshot {
  schema_version: number; revision: number; generated_at_ms: number; is_live: boolean;
  root_session_id: string; title: string; project_name: string; start_ms: number; end_ms: number;
  total_cost_usd: number; total_tokens: number; cache_hit_pct: number | null; active_agent_count: number;
  alerts: BottleneckAlert[]; nodes: AgentNode[]; edges: CommEdge[]; spans: TimelineSpan[];
  messages: TimelineMessage[]; markers: TimelineMarker[];
}
export interface DetailPayload { detail_ref: string; kind: string; title: string; sections: DetailSection[]; tokens: Record<string, unknown> | null; cost_usd: number | null }
export interface DetailSection { label: string; text: string; truncated: boolean; original_bytes: number | null }
export interface HealthResponse { status: string; db_found: boolean; peers_state_found: boolean; version: string; initial_session?: string | null }
export type Selection = { type: 'node' | 'edge' | 'span' | 'message' | 'marker'; id: string };
