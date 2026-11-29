import { theme } from '../../theme';
import type { TimelineMarker } from '../../types';
import type { TimeScale } from '../../lib/timeScale';
export function Markers({ markers, rowById, scale, width, rowHeight, dimmed, onSelect }: {
  markers: TimelineMarker[]; rowById: Map<string, number>; scale: TimeScale; width: number; rowHeight: number; dimmed: (id: string) => boolean; onSelect: (id: string) => void;
}) {
  return <g>{markers.map((marker) => {
    const row = rowById.get(marker.node_id); if (row == null) return null; const x = scale.msToX(marker.timestamp_ms);
    if (x < -8 || x > width + 8) return null;
    const y = 100 + row * rowHeight + 5; const dcp = marker.kind.startsWith('dcp_'); const danger = marker.kind === 'error' || marker.kind === 'overtime'; const color = dcp ? theme.marker.dcp : danger ? theme.marker.error : theme.marker.warn;
    return <g key={marker.id} className={`timeline-item marker ${dimmed(marker.id) && dimmed(marker.node_id) ? 'dimmed' : ''}`} onClick={() => onSelect(marker.id)}>
      {dcp ? <path d={`M ${x} ${y} l 7 7 -7 7 -7 -7 z`} fill={color}/> : danger ? <path d={`M ${x} ${y} v 18 m 0 -18 h 13 l -5 5 5 5 h -13`} fill="none" stroke={color} strokeWidth="2"/> : <path d={`M ${x} ${y + 13} l 7 -13 h -14 z`} fill={color}/>}
      <title>{marker.label} · {marker.severity} · {new Date(marker.timestamp_ms).toLocaleTimeString()}</title>
    </g>;
  })}</g>;
}
