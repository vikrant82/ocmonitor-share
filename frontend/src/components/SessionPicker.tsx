import { useEffect, useMemo, useRef, useState } from 'react';
import { fetchWorkflows } from '../api';
import { formatCost, formatTokens, relativeTime } from '../lib/format';
import type { WorkflowListItem } from '../types';
export function SessionPicker({ selected, onSelect }: { selected: string | null; onSelect: (id: string) => void }) {
  const [rows, setRows] = useState<WorkflowListItem[]>([]); const [open, setOpen] = useState(false); const [query, setQuery] = useState(''); const [loading, setLoading] = useState(true);
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => { let active = true; fetchWorkflows().then((items) => { if (active) setRows(items); }).catch(() => { if (active) setRows([]); }).finally(() => { if (active) setLoading(false); }); return () => { active = false; }; }, []);
  useEffect(() => { const close = (e: MouseEvent) => { if (!ref.current?.contains(e.target as Node)) setOpen(false); }; window.addEventListener('mousedown', close); return () => window.removeEventListener('mousedown', close); }, []);
  const filtered = useMemo(() => { const q = query.trim().toLowerCase(); return q ? rows.filter((item) => `${item.title} ${item.project_name} ${item.root_session_id}`.toLowerCase().includes(q)) : rows; }, [rows, query]);
  const selectedRow = rows.find((item) => item.root_session_id === selected);
  const groups = [{ label: 'LIVE', items: filtered.filter((r) => r.is_live) }, { label: 'RECENT', items: filtered.filter((r) => !r.is_live) }];
  return <div className="picker" ref={ref}>
    <button className="picker-trigger" onClick={() => setOpen(!open)} aria-expanded={open} aria-label="Choose session">
      <span className="picker-kicker">SESSION</span><span className="picker-title">{selectedRow?.title ?? (selected ? selected : 'Select a session')}</span><span className="chevron">⌄</span>
    </button>
    {open && <div className="picker-menu">
      <input autoFocus placeholder="Search sessions…" value={query} onChange={(e) => setQuery(e.target.value)} aria-label="Search sessions" />
      {loading ? <div className="picker-empty">Loading workflows…</div> : groups.map((group) => group.items.length > 0 && <section key={group.label}><div className="group-label">{group.label}</div>{group.items.map((row) => <button className={`workflow-row ${row.root_session_id === selected ? 'current' : ''}`} key={row.root_session_id} onClick={() => { onSelect(row.root_session_id); setOpen(false); setQuery(''); }}>
        <span className={`workflow-dot ${row.is_live ? 'live' : ''}`} /><span className="workflow-main"><b>{row.title || row.root_session_id}</b><small>{row.project_name} · {row.subagent_count} sub · {row.oc_peer_count} OC · {row.agy_peer_count} AGY</small></span><span className="workflow-meta"><b>{formatCost(row.total_cost_usd)}</b><small>{formatTokens(row.total_tokens)} · {relativeTime(row.updated_at_ms)}</small></span>
      </button>)}</section>)}
      {!loading && filtered.length === 0 && <div className="picker-empty">No matching sessions</div>}
    </div>}
  </div>;
}
