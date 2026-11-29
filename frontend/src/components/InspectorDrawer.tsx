import { useEffect, useMemo, useState } from 'react';
import { formatCost, formatDuration, formatPct, formatTokens } from '../lib/format';
import { fetchDetail } from '../lib/detail';
import type { ProjectedAgentNode, ProjectedSnapshot } from '../lib/replay';
import { useVisualizerStore, type DrawerTab } from '../store';
import { statusColor, theme } from '../theme';
import type { DetailPayload, Selection, TimelineSpan } from '../types';
const tabs: DrawerTab[] = ['overview', 'brief', 'tools', 'telemetry'];
const tabLabels: Record<DrawerTab, string> = { overview: 'Overview', brief: 'Brief / Messages', tools: 'Tools', telemetry: 'Telemetry' };
export function InspectorDrawer({ rootId, snapshot }: { rootId: string; snapshot: ProjectedSnapshot }) {
  const selection = useVisualizerStore((s) => s.selection); const open = useVisualizerStore((s) => s.drawerOpen); const width = useVisualizerStore((s) => s.drawerWidth);
  const setOpen = useVisualizerStore((s) => s.setDrawerOpen); const setWidth = useVisualizerStore((s) => s.setDrawerWidth); const tab = useVisualizerStore((s) => s.drawerTab); const setTab = useVisualizerStore((s) => s.setDrawerTab);
  const [detail, setDetail] = useState<DetailPayload | null>(null); const [detailError, setDetailError] = useState<string | null>(null); const [detailLoading, setDetailLoading] = useState(false);
  const [expandedTools, setExpandedTools] = useState<Set<string>>(new Set());
  const selectedNode = snapshot.nodes.find((node) => selection?.type === 'node' ? node.id === selection.id : false);
  const selectedEdge = useMemo(() => {
    if (selection?.type !== 'edge') return undefined;
    const explicit = snapshot.edges.find((edge) => edge.id === selection.id); if (explicit) return explicit;
    const child = snapshot.nodes.find((item) => item.parent_id && selection.id === `fallback:${item.parent_id}->${item.id}`);
    return child?.parent_id ? { id: selection.id, source_id: child.parent_id, target_id: child.id, kind: 'spawn' as const, message_count: 0, last_activity_ms: null, active_in_flight: false } : undefined;
  }, [selection, snapshot.edges, snapshot.nodes]);
  const selectedSpan = snapshot.spans.find((span) => selection?.type === 'span' && span.id === selection.id);
  const selectedMessage = snapshot.messages.find((message) => selection?.type === 'message' && message.id === selection.id);
  const selectedMarker = snapshot.markers.find((marker) => selection?.type === 'marker' && marker.id === selection.id);
  const nodeId = selectedNode?.id ?? selectedSpan?.node_id ?? selectedMarker?.node_id ?? selectedMessage?.from_node_id ?? selectedEdge?.source_id ?? null;
  const node = snapshot.nodes.find((item) => item.id === nodeId) ?? null;
  const detailRef = useMemo(() => selectedSpan?.detail_ref ?? selectedMessage?.detail_ref ?? selectedMarker?.detail_ref ??
    (selectedNode ? snapshot.spans.find((span) => span.node_id === selectedNode.id && span.kind === 'turn' && span.detail_ref)?.detail_ref ?? snapshot.messages.find((m) => (m.from_node_id === selectedNode.id || m.to_node_id === selectedNode.id) && (m.kind === 'task_spawn' || m.kind === 'peer_start') && m.detail_ref)?.detail_ref : null),
  [selectedSpan, selectedMessage, selectedMarker, selectedNode, snapshot.spans, snapshot.messages]);
  const messages = useMemo(() => snapshot.messages.filter((m) => selectedEdge ? !selectedEdge.id.startsWith('fallback:') && (
    (m.from_node_id === selectedEdge.source_id && m.to_node_id === selectedEdge.target_id) || (m.to_node_id === selectedEdge.source_id && m.from_node_id === selectedEdge.target_id)) :
    nodeId ? m.from_node_id === nodeId || m.to_node_id === nodeId : false).sort((a, b) => a.timestamp_ms - b.timestamp_ms), [snapshot.messages, selectedEdge, nodeId]);
  useEffect(() => { setDetail(null); setDetailError(null); setExpandedTools(new Set()); }, [selection?.type, selection?.id, rootId]);
  useEffect(() => {
    let active = true;
    if (tab !== 'brief' || !detailRef) { setDetail(null); setDetailLoading(false); return; }
    setDetailLoading(true); setDetailError(null);
    fetchDetail(rootId, detailRef).then((value) => { if (active) setDetail(value); }).catch((error: unknown) => { if (active) setDetailError(error instanceof Error ? error.message : 'Unable to load detail'); }).finally(() => { if (active) setDetailLoading(false); });
    return () => { active = false; };
  }, [rootId, detailRef, tab]);
  const resize = (event: React.PointerEvent) => { if (event.buttons) setWidth(window.innerWidth - event.clientX); };
  return <aside className={`inspector-drawer ${open ? 'open' : 'closed'}`} style={{ width: open ? width : 0 }}>
    <button className="drawer-toggle" aria-label={open ? 'Collapse inspector' : 'Open inspector'} onClick={() => setOpen(!open)}>{open ? '›' : '‹'}</button>
    {open && <><div className="drawer-resizer" role="separator" aria-label="Resize inspector drawer" aria-orientation="vertical" onPointerDown={(e) => { e.currentTarget.setPointerCapture(e.pointerId); resize(e); }} onPointerMove={resize}/>
      <header className="drawer-heading"><div><b>INSPECTOR</b><small>{node?.label ?? (selectedEdge ? 'Communication link' : selection?.type ?? 'No selection')}</small></div><button aria-label="Close inspector" onClick={() => setOpen(false)}>×</button></header>
      <nav className="drawer-tabs">{tabs.map((item) => <button key={item} className={tab === item ? 'active' : ''} onClick={() => setTab(item)}>{tabLabels[item]}</button>)}</nav>
      <div className="drawer-body">{tab === 'overview' && <Overview snapshot={snapshot} selection={selection} node={node} selectedEdge={selectedEdge} selectedSpan={selectedSpan} selectedMessage={selectedMessage} selectedMarker={selectedMarker}/>}
        {tab === 'brief' && <><DetailPanel loading={detailLoading} error={detailError} detail={detail} hasRef={!!detailRef}/><MessageList messages={messages} selection={selection}/></>}
        {tab === 'tools' && <ToolsPanel rootId={rootId} node={node} spans={snapshot.spans} expanded={expandedTools} onToggle={(id) => setExpandedTools((old) => { const next = new Set(old); next.has(id) ? next.delete(id) : next.add(id); return next; })}/>}
        {tab === 'telemetry' && <Telemetry spans={snapshot.spans.filter((span) => span.node_id === nodeId && span.kind === 'turn')}/>}</div>
    </>}
  </aside>;
}
function Overview({ snapshot, selection, node, selectedEdge, selectedSpan, selectedMessage, selectedMarker }: { snapshot: ProjectedSnapshot; selection: Selection | null; node: ProjectedAgentNode | null; selectedEdge: ProjectedSnapshot['edges'][number] | undefined; selectedSpan: TimelineSpan | undefined; selectedMessage: ProjectedSnapshot['messages'][number] | undefined; selectedMarker: ProjectedSnapshot['markers'][number] | undefined }) {
  if (!selection) return <div className="drawer-empty">Select a node, edge, span, message, or marker to inspect its telemetry.</div>;
  if (selectedEdge) { const source = snapshot.nodes.find((n) => n.id === selectedEdge.source_id); const target = snapshot.nodes.find((n) => n.id === selectedEdge.target_id);
    return <><Fact label="EDGE KIND" value={selectedEdge.kind}/><Fact label="SOURCE" value={source?.label ?? selectedEdge.source_id}/><Fact label="TARGET" value={target?.label ?? selectedEdge.target_id}/><Fact label="MESSAGES" value={String(selectedEdge.message_count)}/><Fact label="LAST ACTIVITY" value={selectedEdge.last_activity_ms == null ? '—' : new Date(selectedEdge.last_activity_ms).toLocaleString()}/>{node && <NodeOverview node={node} alerts={snapshot.alerts}/>}</>;
  }
  if (selectedSpan) return <><Fact label="SPAN" value={selectedSpan.label}/><Fact label="KIND / STATUS" value={`${selectedSpan.kind} · ${selectedSpan.status}`}/><Fact label="DURATION" value={formatDuration(selectedSpan.end_ms - selectedSpan.start_ms)}/><Fact label="TOKENS" value={selectedSpan.tokens_prompt == null ? '—' : formatTokens(selectedSpan.tokens_prompt)}/>{node && <NodeOverview node={node} alerts={snapshot.alerts}/>}</>;
  if (selectedMessage) return <><Fact label="MESSAGE KIND" value={selectedMessage.kind}/><Fact label="SUMMARY" value={selectedMessage.summary}/><Fact label="TIME" value={new Date(selectedMessage.timestamp_ms).toLocaleString()}/>{node && <NodeOverview node={node} alerts={snapshot.alerts}/>}</>;
  if (selectedMarker) return <><Fact label="MARKER" value={selectedMarker.label}/><Fact label="KIND / SEVERITY" value={`${selectedMarker.kind} · ${selectedMarker.severity}`}/><Fact label="TIME" value={new Date(selectedMarker.timestamp_ms).toLocaleString()}/>{node && <NodeOverview node={node} alerts={snapshot.alerts}/>}</>;
  return node ? <NodeOverview node={node} alerts={snapshot.alerts}/> : <div className="drawer-empty">Selected item is not in this snapshot.</div>;
}
function NodeOverview({ node, alerts }: { node: ProjectedAgentNode; alerts: ProjectedSnapshot['alerts'] }) {
  const accent = theme.backend[node.backend]; const fill = node.context_limit ? Math.min(100, (node.context_tokens ?? 0) / node.context_limit * 100) : 0;
  const copy = async (value: string) => { try { await navigator.clipboard.writeText(value); } catch { const input = document.createElement('textarea'); input.value = value; document.body.append(input); input.select(); document.execCommand('copy'); input.remove(); } };
  return <section className="overview-section"><div className="node-id-row"><div><b>{node.label}</b><small>{node.id}</small></div><button onClick={() => void copy(node.id)}>Copy ID</button></div>
    <div className="status-badge" style={{ color: node.status === 'not_spawned' ? theme.status.idle : statusColor(node.status) }}>{node.status.toUpperCase().replace('_', ' ')}</div>
    <Fact label="BACKEND / KIND" value={`${node.backend} · ${node.kind}`}/><Fact label="MODEL / PROVIDER" value={`${node.model ?? '—'} · ${node.provider ?? '—'}`}/>
    {node.conversation_id && <div className="conversation-row"><Fact label="CONVERSATION" value={node.conversation_id}/><button onClick={() => void copy(node.conversation_id!)}>Copy</button></div>}
    <div className="context-fact"><div><span>CONTEXT FILL</span><b>{node.context_tokens == null || !node.context_limit ? '—' : `${fill.toFixed(1)}%`}</b></div><div className="context-track"><i style={{ width: `${fill}%`, background: fill > 90 ? '#f43f5e' : fill > 75 ? '#f59e0b' : accent }}/></div><small>{formatTokens(node.context_tokens ?? 0)} / {formatTokens(node.context_limit ?? 0)}</small></div>
    <div className="fact-grid"><Fact label="COST" value={formatCost(node.cost_usd)}/><Fact label="CACHE HIT" value={formatPct(node.cache_hit_pct)}/><Fact label="INPUT" value={formatTokens(node.tokens_input)}/><Fact label="OUTPUT" value={formatTokens(node.tokens_output)}/><Fact label="CACHE READ" value={formatTokens(node.tokens_cache_read)}/><Fact label="CACHE WRITE" value={formatTokens(node.tokens_cache_write)}/><Fact label="COMPACTIONS" value={String(node.compactions)}/><Fact label="WAITING PERMISSIONS" value={String(node.waiting_permissions)}/><Fact label="DCP CHECKPOINT" value={node.dcp_checkpoint ?? '—'}/></div>
    <div className="active-alerts"><b>ACTIVE ALERTS</b>{alerts.filter((alert) => alert.node_id === node.id).length ? alerts.filter((alert) => alert.node_id === node.id).map((alert) => <div key={alert.id} className={`drawer-alert ${alert.severity}`}>{alert.message}</div>) : <small>No alerts for this node.</small>}</div>
  </section>;
}
function Fact({ label, value }: { label: string; value: string }) { return <div className="fact"><small>{label}</small><span>{value}</span></div>; }
function DetailPanel({ loading, error, detail, hasRef }: { loading: boolean; error: string | null; detail: DetailPayload | null; hasRef: boolean }) {
  if (!hasRef) return <div className="drawer-empty">No lazy detail is available for this item.</div>; if (loading) return <div className="drawer-empty">Loading detail…</div>; if (error) return <div className="drawer-error">{error}</div>; if (!detail?.sections.length) return <div className="drawer-empty">No detail sections were returned.</div>;
  return <div className="detail-sections">{detail.sections.map((section, index) => <section key={`${section.label}-${index}`}><h4>{section.label}{section.truncated && <small className="truncated-badge">TRUNCATED · {formatTokens(section.original_bytes ?? 0)} bytes</small>}</h4><pre>{section.text}</pre></section>)}</div>;
}
function MessageList({ messages, selection }: { messages: ProjectedSnapshot['messages']; selection: Selection | null }) {
  const setSelection = useVisualizerStore((s) => s.setSelection); return <section className="message-list"><h3>Messages ({messages.length})</h3>{messages.map((message) => <button key={message.id} className={`message-entry ${selection?.type === 'message' && selection.id === message.id ? 'selected' : ''}`} onClick={() => setSelection({ type: 'message', id: message.id })}><b>{message.kind}</b><span>{message.summary}</span><small>{new Date(message.timestamp_ms).toLocaleString()} · {message.from_node_id} → {message.to_node_id}</small></button>)}</section>;
}
function ToolsPanel({ rootId, node, spans, expanded, onToggle }: { rootId: string; node: ProjectedAgentNode | null; spans: TimelineSpan[]; expanded: Set<string>; onToggle: (id: string) => void }) {
  const tools = spans.filter((span) => span.node_id === node?.id && span.kind === 'tool').sort((a, b) => a.start_ms - b.start_ms);
  if (!node) return <div className="drawer-empty">Select a node or one of its items to inspect tools.</div>;
  return <div className="tool-list">{tools.length ? tools.map((span) => <ToolItem key={span.id} rootId={rootId} span={span} expanded={expanded.has(span.id)} onToggle={() => onToggle(span.id)}/>) : <div className="drawer-empty">No tool spans for this node.</div>}</div>;
}
function ToolItem({ rootId, span, expanded, onToggle }: { rootId: string; span: TimelineSpan; expanded: boolean; onToggle: () => void }) {
  const [detail, setDetail] = useState<DetailPayload | null>(null); const [error, setError] = useState<string | null>(null);
  useEffect(() => { let active = true; if (!expanded || !span.detail_ref) return;
    setError(null); setDetail(null);
    fetchDetail(rootId, span.detail_ref).then((value) => { if (active) setDetail(value); }).catch((cause: unknown) => { if (active) setError(cause instanceof Error ? cause.message : 'Unable to load tool detail'); });
    return () => { active = false; };
  }, [expanded, rootId, span.detail_ref]);
  return <article className="tool-item"><button className="tool-summary" onClick={onToggle}><span>{expanded ? '▾' : '▸'} {span.label}</span><small>{formatDuration(span.end_ms - span.start_ms)} · <i className={`tool-status ${span.status}`}>{span.status}</i> · in {span.tokens_prompt == null ? '—' : formatTokens(span.tokens_prompt)} · out {span.tokens_output == null ? '—' : formatTokens(span.tokens_output)} · {span.cost_usd == null ? '—' : formatCost(span.cost_usd)}</small></button>
    {expanded && <div className="tool-expanded">{error ? <div className="drawer-error">{error}</div> : !span.detail_ref ? <div className="drawer-empty">No input/output detail for this tool.</div> : detail ? <DetailPanel loading={false} error={null} detail={detail} hasRef /> : <span>Loading tool detail…</span>}</div>}
  </article>;
}
function Telemetry({ spans }: { spans: TimelineSpan[] }) {
  const turns = [...spans].sort((a, b) => a.start_ms - b.start_ms);
  return <><div className="sparkline-row"><Sparkline label="Prompt / context tokens" values={turns.map((turn) => turn.tokens_prompt)}/><Sparkline label="Cache hit %" values={turns.map((turn) => turn.cache_hit_pct)}/></div>
    {turns.length ? <div className="telemetry-table-wrap"><table className="telemetry-table"><thead><tr><th>TURN</th><th>DURATION</th><th>PROMPT</th><th>OUTPUT</th><th>CACHE</th><th>COST</th></tr></thead><tbody>{turns.map((turn, index) => <tr key={turn.id}><td>{index + 1}</td><td>{formatDuration(turn.end_ms - turn.start_ms)}</td><td>{turn.tokens_prompt == null ? '—' : formatTokens(turn.tokens_prompt)}</td><td>{turn.tokens_output == null ? '—' : formatTokens(turn.tokens_output)}</td><td>{formatPct(turn.cache_hit_pct)}</td><td>{turn.cost_usd == null ? '—' : formatCost(turn.cost_usd)}</td></tr>)}</tbody></table></div> : <div className="drawer-empty">No turn telemetry available.</div>}</>;
}
function Sparkline({ label, values }: { label: string; values: Array<number | null | undefined> }) {
  const valid = values.filter((value): value is number => value != null); const min = Math.min(...valid, 0); const max = Math.max(...valid, 1);
  const points = values.flatMap((value, index) => value == null ? [] : [`${values.length <= 1 ? 50 : index / (values.length - 1) * 100},${30 - (value - min) / Math.max(1, max - min) * 24}`]).join(' ');
  return <div className="sparkline"><small>{label}</small>{points ? <svg viewBox="0 0 100 34" preserveAspectRatio="none"><polyline points={points} fill="none" stroke="#38bdf8" strokeWidth="1.7"/></svg> : <span>—</span>}</div>;
}
