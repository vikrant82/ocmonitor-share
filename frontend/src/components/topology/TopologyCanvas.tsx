import { useEffect, useMemo, useRef, useState } from 'react';
import { Background, Controls, ReactFlow, useEdgesState, useNodesState, useReactFlow, type Edge, type Node } from '@xyflow/react';
import '@xyflow/react/dist/style.css';
import { chooseDirection, layoutGraph, type Direction } from '../../lib/layout';
import { relatedIds } from '../../lib/selection';
import { useVisualizerStore } from '../../store';
import { theme } from '../../theme';
import { AgentNodeCard, type AgentNodeData } from './AgentNodeCard';
import { CommEdge as CommEdgeComponent, type CommEdgeData } from './CommEdge';
import type { ProjectedSnapshot } from '../../lib/replay';
const nodeTypes = { agent: AgentNodeCard };
const edgeTypes = { communication: CommEdgeComponent };
export function TopologyCanvas({ snapshot }: { snapshot: ProjectedSnapshot }) {
  const [direction, setDirection] = useState<Direction>(() => chooseDirection(snapshot.nodes, snapshot.edges)); const selection = useVisualizerStore((s) => s.selection); const setSelection = useVisualizerStore((s) => s.setSelection);
  const hideFuture = useVisualizerStore((s) => s.hideFuture); const setHideFuture = useVisualizerStore((s) => s.setHideFuture); const focusRequest = useVisualizerStore((s) => s.focusRequest); const requestFocus = useVisualizerStore((s) => s.requestFocus); const setHover = useVisualizerStore((s) => s.setHover);
  const related = useMemo(() => relatedIds(snapshot, selection), [snapshot, selection]);
  const graphEdges = useMemo(() => {
    const explicit = new Set(snapshot.edges.map((edge) => `${edge.source_id}->${edge.target_id}`));
    const fallback = snapshot.nodes.filter((node) => node.parent_id && !explicit.has(`${node.parent_id}->${node.id}`)).map((node) => ({ id: `fallback:${node.parent_id}->${node.id}`, source_id: node.parent_id!, target_id: node.id, kind: 'spawn' as const, message_count: 0, last_activity_ms: null, active_in_flight: false, fallback: true }));
    return [...snapshot.edges.map((edge) => ({ ...edge, fallback: false })), ...fallback];
  }, [snapshot.nodes, snapshot.edges]);
  const idsKey = `${direction}:${snapshot.nodes.map((n) => n.id).sort().join(',')}:${graphEdges.map((e) => e.id).sort().join(',')}`;
  const positions = useMemo(() => layoutGraph(snapshot.nodes, graphEdges, direction, { width: 270, height: 190 }), [idsKey]);
  const initialNodes = useMemo<Node[]>(() => snapshot.nodes.map((item) => ({ id: item.id, type: 'agent', position: positions.get(item.id) ?? { x: 0, y: 0 }, hidden: hideFuture && item.status === 'not_spawned', data: { ...item, dimmed: !!selection && !related.nodeIds.has(item.id), highlighted: related.nodeIds.has(item.id) } satisfies AgentNodeData })), [snapshot.nodes, positions, selection, related, hideFuture]);
  const initialEdges = useMemo<Edge<CommEdgeData, 'communication'>[]>(() => graphEdges.map((item) => {
    const source = snapshot.nodes.find((n) => n.id === item.source_id); const color = source ? theme.backend[source.backend] : '#64748b';
    const data: CommEdgeData = { color, kind: item.kind, messageCount: item.message_count, inFlight: item.active_in_flight, fallback: item.fallback };
    return { id: item.id, source: item.source_id, target: item.target_id, type: 'communication', data,
      style: { opacity: item.fallback ? 0.35 : selection && !related.edgeIds.has(item.id) ? 0.2 : 0.8 } };
  }), [graphEdges, snapshot.nodes, selection, related]);
  const [nodes, setNodes, onNodesChange] = useNodesState(initialNodes); const [edges, setEdges, onEdgesChange] = useEdgesState(initialEdges);
  const previousLayoutKey = useRef(idsKey);
  useEffect(() => { const relayout = previousLayoutKey.current !== idsKey; previousLayoutKey.current = idsKey;
    setNodes((current) => initialNodes.map((next) => { const old = current.find((n) => n.id === next.id); return old ? { ...old, data: next.data, hidden: next.hidden, position: relayout ? next.position : old.position } : next; }));
  }, [initialNodes, idsKey, setNodes]);
  useEffect(() => { setEdges(initialEdges); }, [initialEdges, setEdges]);
  return <div className="topology-shell"><div className="pane-title"><div><b>TOPOLOGY</b><span>{snapshot.nodes.length} agents · {snapshot.edges.length} links</span></div><div className="pane-actions"><button className={hideFuture ? 'chip-on' : ''} onClick={() => setHideFuture(!hideFuture)}>Hide future nodes</button><button onClick={() => setDirection((d) => d === 'LR' ? 'TB' : 'LR')}>{direction === 'LR' ? 'LR layout' : 'TB layout'}</button><button onClick={() => window.dispatchEvent(new CustomEvent('topology-fit'))}>Fit view</button></div></div>
    <ReactFlow nodes={nodes} edges={edges} nodeTypes={nodeTypes} edgeTypes={edgeTypes} onNodesChange={onNodesChange} onEdgesChange={onEdgesChange} onNodeClick={(_, node) => setSelection({ type: 'node', id: node.id })} onNodeDoubleClick={(_, node) => { setSelection({ type: 'node', id: node.id }); requestFocus({ nodeId: node.id, timestampMs: Date.now() }); }} onNodeMouseEnter={(_, node) => setHover({ type: 'node', id: node.id })} onNodeMouseLeave={() => setHover(null)} onEdgeClick={(_, edge) => setSelection({ type: 'edge', id: edge.id })} onPaneClick={() => setSelection(null)} fitView fitViewOptions={{ padding: 0.10, minZoom: 0.15, maxZoom: 1.15 }} proOptions={{ hideAttribution: true }} minZoom={0.15}>
      <Background color="#263244" gap={24} size={1} /><Controls showInteractive={false} />
      <FitListener focusRequest={focusRequest} graphEdges={graphEdges} />
    </ReactFlow>
  </div>;
}
function FitListener({ focusRequest, graphEdges }: { focusRequest: ReturnType<typeof useVisualizerStore.getState>['focusRequest']; graphEdges: Array<{ source_id: string; target_id: string }> }) {
  const { fitView, getNodes } = useReactFlow();
  useEffect(() => { const handler = () => { void fitView({ padding: 0.10, minZoom: 0.15, maxZoom: 1.15 }); }; window.addEventListener('topology-fit', handler); return () => window.removeEventListener('topology-fit', handler); }, [fitView]);
  useEffect(() => {
    if (!focusRequest?.nodeId) return;
    const ids = new Set([focusRequest.nodeId]); for (const edge of graphEdges) if (edge.source_id === focusRequest.nodeId || edge.target_id === focusRequest.nodeId) { ids.add(edge.source_id); ids.add(edge.target_id); }
    const neighbors = getNodes().filter((node) => ids.has(node.id)); if (neighbors.length) void fitView({ nodes: neighbors, padding: 0.2, duration: 300, maxZoom: 1.15, minZoom: 0.15 });
  }, [focusRequest?.nonce, focusRequest?.nodeId, graphEdges, getNodes, fitView]);
  return null;
}
