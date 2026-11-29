import { useEffect, useMemo, useRef, useState } from 'react';
import type { PointerEvent as ReactPointerEvent, UIEvent, WheelEvent } from 'react';
import { formatDuration } from '../../lib/format';
import { orderLanes } from '../../lib/tree';
import { buildTimeScale, fitAll, shouldCollapseGapsByDefault, zoomAt, type TimeView } from '../../lib/timeScale';
import { defaultMessageMode, filterMessagesByMode, type MessageMode } from '../../lib/messageMode';
import { useVisualizerStore } from '../../store';
import type { ProjectedSnapshot } from '../../lib/replay';
import { relatedIds } from '../../lib/selection';
import { filterIdleLanes } from '../../lib/visibleLanes';
import { Arrows } from './Arrows';
import { Axis } from './Axis';
import { Bars } from './Bars';
import { LaneHeaders } from './LaneHeaders';
import { Markers } from './Markers';
const ROW = 38;
const WIDTH = 1400;
export function SwimlaneTimeline({ snapshot }: { snapshot: ProjectedSnapshot }) {
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set()); const [showTools, setShowTools] = useState(true); const [showMarkers, setShowMarkers] = useState(true);
  const bounds = useMemo(() => ({ startMs: snapshot.start_ms, endMs: Math.max(snapshot.start_ms + 1000, snapshot.end_ms) }), [snapshot.start_ms, snapshot.end_ms]);
  const [view, setView] = useState<TimeView>(() => fitAll(bounds, WIDTH)); const treeRows = useMemo(() => orderLanes(snapshot.nodes, collapsed), [snapshot.nodes, collapsed]);
  const selection = useVisualizerStore((s) => s.selection); const setSelection = useVisualizerStore((s) => s.setSelection); const hover = useVisualizerStore((s) => s.hover); const setHover = useVisualizerStore((s) => s.setHover); const playheadMs = useVisualizerStore((s) => s.playheadMs);
  const playing = useVisualizerStore((s) => s.playing); const setPlayheadMs = useVisualizerStore((s) => s.setPlayheadMs); const hideIdle = useVisualizerStore((s) => s.hideIdle);
  const focusRequest = useVisualizerStore((s) => s.focusRequest); const requestFocus = useVisualizerStore((s) => s.requestFocus); const related = useMemo(() => {
    const selected = relatedIds(snapshot, selection); const hovered = relatedIds(snapshot, hover);
    return { nodeIds: new Set([...selected.nodeIds, ...hovered.nodeIds]), edgeIds: new Set([...selected.edgeIds, ...hovered.edgeIds]), messageIds: new Set([...selected.messageIds, ...hovered.messageIds]) };
  }, [snapshot, selection, hover]);
  const rows = useMemo(() => filterIdleLanes(treeRows, snapshot, hideIdle, related.nodeIds, playheadMs), [treeRows, snapshot, hideIdle, related.nodeIds, playheadMs]);
  const rowById = useMemo(() => new Map(rows.map((row, i) => [row.node.id, i])), [rows]);
  const intervals = useMemo(() => snapshot.spans.filter((span) => rowById.has(span.node_id)).map((span) => ({ startMs: span.start_ms, endMs: span.end_ms })), [snapshot.spans, rowById]);
  const collapseGapsChoice = useVisualizerStore((s) => s.collapseGaps); const setCollapseGaps = useVisualizerStore((s) => s.setCollapseGaps);
  const collapseGaps = collapseGapsChoice ?? shouldCollapseGapsByDefault(bounds, intervals);
  const scale = useMemo(() => buildTimeScale(view, WIDTH, intervals, { collapse: collapseGaps }), [view.startMs, view.endMs, intervals, collapseGaps]); const width = scale.totalWidth;
  const messageMode = useVisualizerStore((s) => s.messageMode); const setMessageMode = useVisualizerStore((s) => s.setMessageMode); const setDefaultMessageMode = useVisualizerStore((s) => s.setDefaultMessageMode);
  useEffect(() => { setDefaultMessageMode(defaultMessageMode(snapshot.messages.length)); }, [snapshot.messages.length, setDefaultMessageMode]);
  const visibleMessages = useMemo(() => filterMessagesByMode(snapshot.messages, messageMode), [snapshot.messages, messageMode]);
  const headerRef = useRef<HTMLDivElement>(null); const bodyRef = useRef<HTMLDivElement>(null); const svgRef = useRef<SVGSVGElement>(null); const dragging = useRef(false);
  const height = 100 + rows.length * ROW + 20; const activeTime = playheadMs ?? snapshot.end_ms; const playX = scale.msToX(activeTime);
  useEffect(() => { setView(fitAll(bounds, WIDTH)); }, [snapshot.root_session_id]);
  const syncVertical = (event: UIEvent<HTMLDivElement>) => { const lanes = headerRef.current?.querySelector('.lane-rows') as HTMLDivElement | null; if (lanes) lanes.scrollTop = event.currentTarget.scrollTop; };
  const toggle = (id: string) => setCollapsed((prev) => { const next = new Set(prev); next.has(id) ? next.delete(id) : next.add(id); return next; });
  const zoom = (factor: number, anchor = (view.startMs + view.endMs) / 2) => setView((prev) => zoomAt(prev, factor, anchor, bounds));
  const wheel = (event: WheelEvent<HTMLDivElement>) => { if (!(event.ctrlKey || event.metaKey)) return; event.preventDefault(); const rect = event.currentTarget.getBoundingClientRect(); const px = event.clientX - rect.left + event.currentTarget.scrollLeft; zoom(event.deltaY < 0 ? 1.2 : 1 / 1.2, scale.xToMs(px)); };
  const seek = (event: ReactPointerEvent<SVGSVGElement>) => {
    const rect = bodyRef.current?.getBoundingClientRect(); if (!rect) return;
    const x = event.clientX - rect.left + (bodyRef.current?.scrollLeft ?? 0); const time = scale.xToMs(x);
    setPlayheadMs(Math.min(snapshot.end_ms, Math.max(snapshot.start_ms, Math.round(time))));
  };
  useEffect(() => { if (!focusRequest) return; const body = bodyRef.current; if (!body) return;
    const x = scale.msToX(focusRequest.timestampMs);
    body.scrollLeft = Math.max(0, Math.min(width - body.clientWidth, x - body.clientWidth / 2));
    const row = focusRequest.nodeId ? rowById.get(focusRequest.nodeId) : undefined;
    if (row !== undefined) body.scrollTop = Math.max(0, 100 + row * ROW - body.clientHeight / 2);
  }, [focusRequest?.nonce, rowById, scale, width]);
  useEffect(() => { const body = bodyRef.current; if (!playing || !body) return;
    if (playX < body.scrollLeft + 40 || playX > body.scrollLeft + body.clientWidth - 60) body.scrollLeft = Math.max(0, Math.min(width - body.clientWidth, playX - body.clientWidth * 0.7));
  }, [playing, playX, width]);
  const dimmed = (id: string) => Boolean(selection || hover) && !related.nodeIds.has(id) && !related.edgeIds.has(id) && !related.messageIds.has(id);
  const focusLane = (id: string) => requestFocus({ nodeId: id, timestampMs: snapshot.nodes.find((node) => node.id === id)?.started_at_ms ?? snapshot.start_ms });
  const onPointerDown = (event: ReactPointerEvent<SVGSVGElement>) => {
    const localY = event.clientY - event.currentTarget.getBoundingClientRect().top;
    if ((event.target as Element).closest?.('[data-playhead-handle]')) { dragging.current = true; event.currentTarget.setPointerCapture(event.pointerId); useVisualizerStore.getState().setPlaying(false); seek(event); }
    else if (localY <= 100) { useVisualizerStore.getState().setPlaying(false); seek(event); }
  };
  const messageModes: MessageMode[] = ['focused', 'all', 'off'];
  return <div className="timeline-shell"><div className="pane-title"><div><b>SWIMLANE TIMELINE</b><span>{rows.length} lanes · {formatDuration(bounds.endMs - bounds.startMs)}</span></div><div className="pane-actions timeline-controls">
    <button onClick={() => zoom(1.25)} aria-label="Zoom in">＋</button><button onClick={() => zoom(1 / 1.25)} aria-label="Zoom out">−</button><button onClick={() => setView(fitAll(bounds, WIDTH))}>Fit all</button>
    <button className={hideIdle ? 'chip-on' : ''} onClick={() => useVisualizerStore.getState().setHideIdle(!hideIdle)}>Hide idle/empty</button><button className={collapseGaps ? 'chip-on' : ''} onClick={() => setCollapseGaps(!collapseGaps)}>Collapse gaps</button><button className={showTools ? 'chip-on' : ''} onClick={() => setShowTools(!showTools)}>Tools</button>
    <span className="message-mode" aria-label="Message arrows">{messageModes.map((mode) => <button key={mode} className={messageMode === mode ? 'active' : ''} aria-pressed={messageMode === mode} onClick={() => setMessageMode(mode)}>{mode[0].toUpperCase() + mode.slice(1)}</button>)}</span><button className={showMarkers ? 'chip-on' : ''} onClick={() => setShowMarkers(!showMarkers)}>Markers</button>
  </div></div>
  <div className="timeline-content"><div ref={headerRef} className="headers-clip"><LaneHeaders rows={rows} collapsed={collapsed} onToggle={toggle} onSelect={(id) => setSelection({ type: 'node', id })} selectedIds={related.nodeIds} onFocus={focusLane} onHover={(id) => setHover(id ? { type: 'node', id } : null)}/></div>
    <div className="svg-scroll" ref={bodyRef} onScroll={syncVertical} onWheel={wheel}><svg ref={svgRef} width={width} height={height} viewBox={`0 0 ${width} ${height}`} role="img" aria-label="Session swimlane timeline" onPointerDown={onPointerDown} onPointerMove={(event) => dragging.current && seek(event)} onPointerUp={() => { dragging.current = false; }} onPointerCancel={() => { dragging.current = false; }}>
      <defs><pattern id="wait-pattern" width="6" height="6" patternTransform="rotate(45)" patternUnits="userSpaceOnUse"><rect width="6" height="6" fill="#3b2b13"/><line x1="0" y1="0" x2="0" y2="6" stroke="#f59e0b" strokeWidth="2"/></pattern><pattern id="gap-pattern" width="8" height="8" patternTransform="rotate(45)" patternUnits="userSpaceOnUse"><rect width="8" height="8" fill="#121a27"/><line x1="0" y1="0" x2="0" y2="8" stroke="#64748b" strokeWidth="1" opacity=".24"/></pattern><marker id="arrowhead" markerWidth="7" markerHeight="7" refX="6" refY="3.5" orient="auto"><path d="M0,0 L7,3.5 L0,7 z" fill="#94a3b8"/></marker></defs>
      <Axis start={view.startMs} end={view.endMs} width={width} scale={scale}/>
      {rows.map(({ node }, i) => <g key={node.id}><rect x="0" y={100 + i * ROW} width={width} height={ROW} fill={i % 2 ? '#0e1520' : '#0b111b'}/><line x1="0" x2={width} y1={100 + (i + 1) * ROW} y2={100 + (i + 1) * ROW} stroke="#1f2937"/></g>)}
      {rows.map(({ node }, i) => <Bars key={node.id} node={node} spans={snapshot.spans} view={view} scale={scale} width={width} y={100 + i * ROW} showTools={showTools} dimmed={dimmed} onSelect={(id) => setSelection({ type: 'span', id })} onHover={(id) => setHover(id ? { type: 'node', id } : null)}/>)}
      {messageMode !== 'off' && <Arrows messages={visibleMessages} rowById={rowById} scale={scale} rowHeight={ROW} dimmed={dimmed} onSelect={(id) => setSelection({ type: 'message', id })} mode={messageMode} relatedNodeIds={related.nodeIds} relatedMessageIds={related.messageIds} playheadMs={playheadMs} onHover={(id) => setHover(id ? { type: 'message', id } : null)}/>}
      {showMarkers && <Markers markers={snapshot.markers} rowById={rowById} scale={scale} width={width} rowHeight={ROW} dimmed={dimmed} onSelect={(id) => setSelection({ type: 'marker', id })}/>}
      {scale.gaps.map((gap) => <g key={`${gap.startMs}:${gap.endMs}`} className="time-gap" pointerEvents="none"><rect x={gap.x} y={0} width={gap.width} height={height} fill="url(#gap-pattern)"/><text x={gap.x + gap.width / 2} y={49} textAnchor="middle">// {formatDuration(gap.endMs - gap.startMs)} //</text></g>)}
      <line className={snapshot.is_live && playheadMs === null ? 'playhead-line live-edge' : 'playhead-line'} x1={playX} x2={playX} y1={18} y2={height} pointerEvents="none"/>
      <g data-playhead-handle="true" className={`playhead-handle ${snapshot.is_live && playheadMs === null ? 'live-edge' : ''}`}><rect x={playX - 7} y={7} width={14} height={22} rx={4}/><text x={playX} y={22} textAnchor="middle">{snapshot.is_live && playheadMs === null ? 'L' : '◆'}</text></g>
      {snapshot.is_live && playheadMs === null && <text className="live-edge-label" x={playX + 12} y={22}>LIVE</text>}
    </svg></div>
  </div></div>;
}
