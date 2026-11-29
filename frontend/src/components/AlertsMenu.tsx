import { useEffect, useRef } from 'react';
import { alertJumpTarget, groupAlertsBySeverity } from '../lib/alerts';
import { useVisualizerStore } from '../store';
import type { BottleneckAlert } from '../types';
const severityLabel = { critical: 'CRITICAL', warn: 'WARN', info: 'INFO' } as const;
export function AlertsMenu({ alerts }: { alerts: BottleneckAlert[] }) {
  const open = useVisualizerStore((s) => s.alertsOpen); const setOpen = useVisualizerStore((s) => s.setAlertsOpen);
  const selection = useVisualizerStore((s) => s.setSelection); const setPlayhead = useVisualizerStore((s) => s.setPlayheadMs);
  const setDrawerTab = useVisualizerStore((s) => s.setDrawerTab);
  const getPlayhead = useVisualizerStore((s) => s.playheadMs); const setPlaying = useVisualizerStore((s) => s.setPlaying); const requestFocus = useVisualizerStore((s) => s.requestFocus);
  const groups = groupAlertsBySeverity(alerts); const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const outside = (event: MouseEvent) => { if (!ref.current?.contains(event.target as Node)) setOpen(false); };
    const escape = (event: KeyboardEvent) => { if (event.key === 'Escape') setOpen(false); };
    window.addEventListener('mousedown', outside); window.addEventListener('keydown', escape);
    return () => { window.removeEventListener('mousedown', outside); window.removeEventListener('keydown', escape); };
  }, [setOpen]);
  const critical = alerts.some((alert) => alert.severity === 'critical'); const warning = alerts.some((alert) => alert.severity === 'warn' || alert.severity === 'info');
  return <div ref={ref} className="alerts-menu-wrap"><button className={`alert-count ${critical ? 'critical' : warning ? 'warning' : 'muted'}`} aria-expanded={open} onClick={() => setOpen(!open)} title="Open alerts">
    <span>⚠</span> {alerts.length} ALERT{alerts.length === 1 ? '' : 'S'}
  </button>{open && <div className="alerts-popover">{groups.length ? groups.map((group) => <section key={group.severity}><div className={`alert-group-title ${group.severity}`}>{severityLabel[group.severity]}</div>{group.alerts.map((alert) => <button key={alert.id} className="alert-row" onClick={() => {
    const target = alertJumpTarget(alert); selection({ type: 'node', id: target.nodeId });
    setDrawerTab('overview');
    if (getPlayhead !== null) setPlayhead(target.timestampMs);
    setPlaying(false); requestFocus(target); setOpen(false);
  }}><b>{alert.message}</b><small>{new Date(alert.timestamp_ms).toLocaleTimeString()} · {alert.kind.replace('_', ' ')}</small></button>)}</section>) : <div className="alerts-empty">No active alerts in this view.</div>}</div>}</div>;
}
