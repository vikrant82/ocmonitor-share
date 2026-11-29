"""Build the unified multi-agent graph for one root OpenCode workflow."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from ._agy import apply_transcript
from ._ctx import BuildCtx
from ._db import OpenCodeDB, _Conn
from ._detail import build_detail
from ._finalize import (
    LIVE_STATUSES,
    apply_peers_state,
    compute_alerts,
    finish_edges,
    make_agy_node,
    peer_info,
    resolve_peer_events,
    resolve_task_events,
)
from ._oc import OCConfig, ingest_session
from ._util import (
    DEFAULT_BRAIN_DIR,
    DEFAULT_PEERS_DIR,
    PeerFiles,
    as_int,
    load_peer_files,
)
from .agy_transcript import TranscriptCache
from .models import (
    AgentNode,
    DetailPayload,
    SessionGraphSnapshot,
    WorkflowListItem,
)

MAX_SESSIONS = 300


def default_context_limit(provider: Optional[str], model: Optional[str]) -> Optional[int]:
    """Look up ``contextWindow`` from local pricing data (never hits the network)."""
    if not model:
        return None
    try:
        from ..config import config_manager

        data = config_manager.load_pricing_data(no_remote=True)
    except Exception:
        return None
    for key in (f"{provider}/{model}" if provider else None, model, model.lower()):
        if key and key in data:
            return as_int(getattr(data[key], "context_window", None)) or None
    suffix = "/" + model.lower()
    for key, val in data.items():
        if key.lower().endswith(suffix):
            return as_int(getattr(val, "context_window", None)) or None
    return None


class SessionGraphBuilder:
    """Reads OpenCode + peer + Antigravity sources and builds snapshots.

    Thread-safety: every public call opens its own read-only SQLite connection;
    only the transcript cache is shared (internally locked).
    """

    def __init__(
        self,
        db_path: Path,
        peers_dir: Optional[Path] = None,
        agy_brain_dir: Optional[Path] = None,
        clock: Callable[[], int] = lambda: int(time.time() * 1000),
        context_limit: Callable[[Optional[str], Optional[str]], Optional[int]] = default_context_limit,
        live_window_ms: int = 20_000,
        max_spans_per_node: int = 1500,
    ):
        self.db = OpenCodeDB(Path(db_path))
        self.peers_dir = Path(peers_dir) if peers_dir else DEFAULT_PEERS_DIR
        self.brain_dir = Path(agy_brain_dir) if agy_brain_dir else DEFAULT_BRAIN_DIR
        self.clock = clock
        self.live_window_ms = live_window_ms
        self.cfg = OCConfig(max_spans_per_node=max_spans_per_node, context_limit=context_limit)
        self.transcripts = TranscriptCache()

    # ------------------------------------------------------------------
    def health(self) -> Dict[str, Any]:
        from ..version import get_version

        return {
            "status": "ok",
            "db_found": self.db.exists(),
            "peers_state_found": (self.peers_dir / "peers-state.json").is_file(),
            "version": get_version(),
        }

    # ------------------------------------------------------------------
    def list_workflows(self, limit: int = 30, q: Optional[str] = None) -> List[WorkflowListItem]:
        """Recent + live root workflows, live first then newest."""
        if not self.db.exists():
            return []
        now = self.clock()
        peers = load_peer_files(self.peers_dir)
        oc_peer_ids = {p["peer"] for p in peers.pairs if p.get("backend") == "opencode"}
        items: List[WorkflowListItem] = []
        with self.db.connect() as conn:
            rows = conn.root_sessions(max(limit * 3, limit + 20), q)
            for row in rows:
                if row["id"] in oc_peer_ids:
                    continue
                items.append(self._list_item(conn, row, peers, now))
                if len(items) >= limit:
                    break
        items.sort(key=lambda i: (not i.is_live, -i.updated_at_ms))
        return items

    def _list_item(self, conn: _Conn, row: Dict[str, Any], peers: PeerFiles, now: int) -> WorkflowListItem:
        tree = conn.session_tree(row["id"])
        ids = {r["id"] for r in tree}
        updated = max([as_int(r.get("time_updated")) for r in tree] or [0])
        busy = any(
            r.get("time_busy") and (not r.get("time_idle") or r["time_busy"] > r["time_idle"])
            and now - as_int(r.get("time_updated")) <= self.cfg.stale_ms
            for r in tree
        )
        peer_ids: Dict[str, str] = {}
        for sid in ids:
            for ps in conn.peer_start_parts(sid):
                info = peer_info(ps)
                if info:
                    peer_ids[info["peer"]] = info["backend"]
        live_pair = False
        for pair in peers.pairs:
            if pair.get("owner") in ids:
                peer_ids.setdefault(pair["peer"], pair.get("backend") or "opencode")
                if pair.get("state") != "stopped" and pair.get("status") in LIVE_STATUSES:
                    live_pair = True
        cost, tin, tout, cr, cw = 0.0, 0, 0, 0, 0
        if {"cost", "tokens_input"} <= set(conn.session_cols):
            for r in tree:
                cost += float(r.get("cost") or 0)
                tin += as_int(r.get("tokens_input"))
                tout += as_int(r.get("tokens_output"))
                cr += as_int(r.get("tokens_cache_read"))
                cw += as_int(r.get("tokens_cache_write"))
        else:
            for sid in ids:
                for m in conn.assistant_messages(sid):
                    cost += m["cost"]
                    tin, tout, cr, cw = tin + m["input"], tout + m["output"], cr + m["cache_read"], cw + m["cache_write"]
        prompt = tin + cr + cw
        directory = row.get("directory")
        return WorkflowListItem(
            root_session_id=row["id"],
            title=row.get("title") or row["id"],
            project_name=os.path.basename((directory or "").rstrip("/")) or "unknown",
            directory=directory,
            started_at_ms=as_int(row.get("time_created")),
            updated_at_ms=updated,
            is_live=bool(busy or live_pair or now - updated <= self.live_window_ms),
            subagent_count=max(0, len(tree) - 1),
            oc_peer_count=sum(1 for b in peer_ids.values() if b == "opencode"),
            agy_peer_count=sum(1 for b in peer_ids.values() if b == "antigravity"),
            total_cost_usd=round(cost, 6),
            total_tokens=tin + tout + cr + cw,
            cache_hit_pct=round(100.0 * cr / prompt, 1) if prompt else None,
        )

    # ------------------------------------------------------------------
    def build_snapshot(self, root_id: str, revision: int = 0) -> Optional[SessionGraphSnapshot]:
        """Full unified graph for ``root_id``; ``None`` if the session is unknown."""
        if not self.db.exists():
            return None
        ctx = BuildCtx(now=self.clock(), peers=load_peer_files(self.peers_dir))
        with self.db.connect() as conn:
            root_row = conn.session_row(root_id)
            if root_row is None:
                return None
            self._walk(ctx, conn, root_row)
        self._finalize(ctx)
        return self._assemble(ctx, root_row, revision)

    def _walk(self, ctx: BuildCtx, conn: _Conn, root_row: Dict[str, Any]) -> None:
        queue: List[Tuple[str, str, Optional[str]]] = [(root_row["id"], "root", None)]
        scanned, loaded = 0, set()
        while queue and len(loaded) < MAX_SESSIONS:
            sid, kind, owner = queue.pop(0)
            if sid in loaded or sid in ctx.nodes:
                continue
            rows = conn.session_tree(sid)
            if not rows:
                # peer session not in this DB: placeholder, runtime overlay fills it in
                ctx.nodes[sid] = AgentNode(id=sid, kind=kind, parent_id=owner, label=sid, status="idle")  # type: ignore[arg-type]
                ctx.ensure_edge("peer_pair", owner, sid) if owner else None
                loaded.add(sid)
                continue
            by_id = {r["id"]: r for r in rows}
            for r in rows:
                loaded.add(r["id"])
                is_top = r["id"] == sid
                node = AgentNode(
                    id=r["id"], kind=kind if is_top else "subagent",  # type: ignore[arg-type]
                    parent_id=owner if is_top else r.get("parent_id"),
                    label=ctx.text(r.get("title") or r["id"], 100),
                    agent_name=r.get("agent"),
                    started_at_ms=as_int(r.get("time_created")) or None,
                )
                ctx.nodes[r["id"]] = node
                if is_top and owner:
                    ctx.ensure_edge("peer_pair", owner, r["id"])
                elif not is_top and r.get("parent_id") in by_id:
                    ctx.ensure_edge("spawn", r["parent_id"], r["id"])
            for r in rows:
                ingest_session(ctx, conn, r, ctx.nodes[r["id"]], self.cfg)
            for ev in ctx.peer_events[scanned:]:
                if ev["kind"] != "start" or ev["status"] != "completed":
                    continue
                info = peer_info(ev)
                if not info:
                    continue
                if info.get("pair"):
                    ctx.pair_to_peer[info["pair"]] = info["peer"]
                if info["backend"] == "antigravity":
                    make_agy_node(ctx, info, ev["sid"], ev["ts"])
                elif info["peer"] not in loaded and info["peer"] not in ctx.nodes:
                    queue.append((info["peer"], "oc_peer", ev["sid"]))
            scanned = len(ctx.peer_events)

    def _finalize(self, ctx: BuildCtx) -> None:
        apply_peers_state(ctx)
        # peer_stop observed in the owner's transcript marks peers stopped when no live state exists
        resolve_peer_events(ctx)
        known = {(p["peer"]) for p in ctx.peers.pairs}
        for peer, ts in ctx.peer_stopped_at.items():
            node = ctx.nodes.get(peer)
            if node and peer not in known and ts > ctx.peer_started_at.get(peer, 0):
                node.status, node.ended_at_ms = "stopped", ts
        # Antigravity conversation ids: peers-state > bridge file > peer_start output
        for node in list(ctx.nodes.values()):
            if node.kind != "agy_peer":
                continue
            if not node.conversation_id and node.parent_id:
                node.conversation_id = ctx.peers.conversation_by_key.get(f"{node.parent_id}::{node.id}")
            if node.conversation_id:
                apply_transcript(
                    ctx, node, node.conversation_id, self.brain_dir, self.transcripts, self.live_window_ms
                )
        resolve_task_events(ctx)
        finish_edges(ctx)

    def _assemble(self, ctx: BuildCtx, root_row: Dict[str, Any], revision: int) -> SessionGraphSnapshot:
        nodes = list(ctx.nodes.values())
        # parent first, stable order for deterministic hashing
        order = {"root": 0, "subagent": 1, "oc_peer": 2, "agy_peer": 3, "agy_subagent": 4}
        nodes.sort(key=lambda n: (order[n.kind], n.started_at_ms or 0, n.id))
        spans = sorted(ctx.spans, key=lambda s: (s.start_ms, s.id))
        messages = sorted(ctx.messages, key=lambda m: (m.timestamp_ms, m.id))
        markers = sorted(ctx.markers, key=lambda m: (m.timestamp_ms, m.id))
        prompt = sum(n.tokens_input + n.tokens_cache_read + n.tokens_cache_write for n in nodes)
        cache_read = sum(n.tokens_cache_read for n in nodes)
        active = sum(1 for n in nodes if n.status in LIVE_STATUSES)
        recent = max([as_int(root_row.get("time_updated"))] + list(ctx.last_activity.values()))
        is_live = active > 0 or ctx.now - recent <= self.live_window_ms
        starts = [n.started_at_ms for n in nodes if n.started_at_ms] + [s.start_ms for s in spans[:1]]
        start_ms = min(starts) if starts else as_int(root_row.get("time_created"))
        ends = [s.end_ms for s in spans] + [m.timestamp_ms for m in messages] + [mk.timestamp_ms for mk in markers]
        end_ms = max(ends + [start_ms])
        if is_live:
            end_ms = max(end_ms, ctx.now)
        directory = root_row.get("directory")
        return SessionGraphSnapshot(
            revision=revision,
            generated_at_ms=ctx.now,
            is_live=is_live,
            root_session_id=root_row["id"],
            title=root_row.get("title") or root_row["id"],
            project_name=os.path.basename((directory or "").rstrip("/")) or "unknown",
            start_ms=start_ms,
            end_ms=end_ms,
            total_cost_usd=round(sum(n.cost_usd for n in nodes), 6),
            total_tokens=sum(
                n.tokens_input + n.tokens_output + n.tokens_cache_read + n.tokens_cache_write for n in nodes
            ),
            cache_hit_pct=round(100.0 * cache_read / prompt, 1) if prompt else None,
            active_agent_count=active,
            alerts=compute_alerts(ctx),
            nodes=nodes,
            edges=sorted(ctx.edges.values(), key=lambda e: e.id),
            spans=spans,
            messages=messages,
            markers=markers,
        )

    # ------------------------------------------------------------------
    def get_detail(self, root_id: str, detail_ref: str) -> Optional[DetailPayload]:
        """Lazy full-body lookup (64KB-capped, secrets redacted)."""
        if not self.db.exists():
            return None
        peers = load_peer_files(self.peers_dir)
        with self.db.connect() as conn:
            if conn.session_row(root_id) is None:
                return None
            return build_detail(conn, detail_ref, peers, self.brain_dir, self.transcripts)
