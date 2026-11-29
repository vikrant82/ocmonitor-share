import { useRef, useState } from 'react';
export function SplitPane({ top, bottom }: { top: React.ReactNode; bottom: React.ReactNode }) {
  const [ratio, setRatio] = useState(0.45); const root = useRef<HTMLDivElement>(null); const drag = useRef(false);
  const move = (event: React.PointerEvent) => { if (!drag.current || !root.current) return; const box = root.current.getBoundingClientRect(); setRatio(Math.min(0.8, Math.max(0.2, (event.clientY - box.top) / box.height))); };
  const stop = () => { drag.current = false; };
  const key = (event: React.KeyboardEvent) => { if (event.key === 'ArrowUp' || event.key === 'ArrowDown') { event.preventDefault(); setRatio((r) => Math.min(0.8, Math.max(0.2, r + (event.key === 'ArrowDown' ? 0.03 : -0.03)))); } };
  return <main className="split" ref={root} onPointerMove={move} onPointerUp={stop} onPointerCancel={stop}>
    <section className="pane topology-pane" style={{ height: `calc(${ratio * 100}% - 5px)` }}>{top}</section>
    <div className="splitter" role="separator" aria-label="Resize topology and timeline panes" aria-orientation="horizontal" aria-valuemin={20} aria-valuemax={80} aria-valuenow={Math.round(ratio * 100)} tabIndex={0} onPointerDown={(e) => { drag.current = true; e.currentTarget.setPointerCapture(e.pointerId); }} onKeyDown={key}><span /></div>
    <section className="pane timeline-pane" style={{ height: `calc(${(1 - ratio) * 100}% - 5px)` }}>{bottom}</section>
  </main>;
}
