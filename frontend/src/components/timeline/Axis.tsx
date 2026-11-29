import { niceTicks, type TimeScale } from '../../lib/timeScale';
export function Axis({ start, end, width, scale }: { start: number; end: number; width: number; scale: TimeScale }) {
  const ticks = niceTicks(start, end, Math.max(3, Math.floor(width / 120)));
  return <g className="timeline-axis">{ticks.map((tick) => {
    const x = scale.msToX(tick.timeMs);
    return <g key={tick.timeMs} transform={`translate(${x},0)`}><line y1={24} y2={10000} stroke="#1f2937" strokeDasharray="2 5"/><text y={16} textAnchor="middle">{tick.label}</text><title>{new Date(tick.timeMs).toLocaleTimeString()}</title></g>;
  })}</g>;
}
