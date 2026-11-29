"""Peer discovery, runtime-state overlay, event resolution and alerts."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from ._ctx import BuildCtx
from ._util import as_int
from .models import (
    ActiveToolChip,
    AgentNode,
    BottleneckAlert,
    TimelineMarker,
    TimelineMessage,
)

LIVE_STATUSES = {"working", "waiting_approval", "waiting_coordinator", "queued", "finishing"}


def peer_info(ev: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Extract peer identity from a completed ``peer_start`` event."""
    out, inp = ev.get("out") or {}, ev.get("input") or {}
    peer_id = out.get("peer") or out.get("sessionID") or inp.get("sessionID")
    if not isinstance(peer_id, str) or not peer_id:
        return None
    backend = out.get("backend") or inp.get("backend")
    if backend not in ("opencode", "antigravity"):
        backend = "antigravity" if peer_id.startswith("agy:") else "opencode"
    return {
        "peer": peer_id,
        "backend": backend,
        "pair": out.get("pairID"),
        "title": out.get("title") or inp.get("title"),
        "task": out.get("task") or inp.get("task"),
        "agent": inp.get("agent"),
        "model": inp.get("model"),
        "conversation": out.get("conversationID") if isinstance(out.get("conversationID"), str) else None,
    }


def make_agy_node(ctx: BuildCtx, info: Dict[str, Any], owner: str, ts: int) -> AgentNode:
    pid = info["peer"]
    node = ctx.nodes.get(pid)
    if node is None:
        node = AgentNode(
            id=pid, kind="agy_peer", parent_id=owner, backend="antigravity",
            label=ctx.text(info.get("title") or info.get("task") or pid, 80),
            agent_name=info.get("agent"), started_at_ms=ts, status="idle",
            conversation_id=info.get("conversation"),
        )
        ctx.nodes[pid] = node
        ctx.ensure_edge("peer_pair", owner, pid)
    return node


def _ctx_tokens(value: Any, peer: str) -> Optional[int]:
    if isinstance(value, dict):
        value = value.get(peer)
    return as_int(value, -1) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def apply_peers_state(ctx: BuildCtx) -> None:
    """Overlay live runtime fields; add peers known only to ``peers-state.json``."""
    best: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for pair in ctx.peers.pairs:
        key = (str(pair.get("owner")), pair["peer"])
        if key not in best or as_int(pair.get("updatedAt")) >= as_int(best[key].get("updatedAt")):
            best[key] = pair
    for (owner, peer), pair in best.items():
        node = ctx.nodes.get(peer)
        if node is None:
            if owner not in ctx.nodes:
                continue
            backend = pair.get("backend")
            kind = "agy_peer" if backend == "antigravity" or peer.startswith("agy:") else "oc_peer"
            node = AgentNode(
                id=peer, kind=kind, parent_id=owner,  # type: ignore[arg-type]
                backend="antigravity" if kind == "agy_peer" else "opencode",
                label=ctx.text(pair.get("title") or pair.get("task") or peer, 80),
                started_at_ms=as_int(pair.get("admittedAt")) or None,
            )
            ctx.nodes[peer] = node
            ctx.ensure_edge("peer_pair", owner, peer)
        elif node.parent_id not in (owner, None) and node.kind in ("agy_peer", "oc_peer"):
            continue  # same peer id owned elsewhere (e.g. recycled agy:N)
        _overlay(ctx, node, pair)


def _overlay(ctx: BuildCtx, node: AgentNode, pair: Dict[str, Any]) -> None:
    status = pair.get("status")
    if pair.get("state") == "stopped" or pair.get("_disposed"):
        status = "stopped"
    if status in (
        "working", "waiting_approval", "waiting_coordinator", "queued", "finishing", "idle", "stopped",
    ):
        node.status = status
    node.waiting_permissions = as_int(pair.get("waitingPermissions"))
    queued = pair.get("queued")
    if isinstance(queued, dict):
        node.queued_messages = as_int(queued.get("peer"))
    ctx_tokens = _ctx_tokens(pair.get("contextTokens"), node.id)
    if ctx_tokens is not None and ctx_tokens >= 0:
        node.context_tokens = ctx_tokens
    ratio = pair.get("cacheHitRatio")
    if isinstance(ratio, (int, float)) and not isinstance(ratio, bool) and ratio > 0:
        node.cache_hit_pct = round(ratio * 100 if ratio <= 1 else ratio, 1)
    cost = pair.get("costTotal")
    if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost > 0 and node.cost_usd == 0:
        node.cost_usd = float(cost)
    if pair.get("dcpCheckpoint") in ("ok", "approaching", "reached"):
        node.dcp_checkpoint = pair["dcpCheckpoint"]
    node.compactions = max(node.compactions, as_int(pair.get("compactions")))
    node.overtime = bool(pair.get("overtime"))
    if isinstance(pair.get("model"), str) and not node.model:
        node.model = pair["model"]
    if isinstance(pair.get("agent"), str) and not node.agent_name:
        node.agent_name = pair["agent"]
    if node.started_at_ms is None and pair.get("admittedAt"):
        node.started_at_ms = as_int(pair["admittedAt"]) or None
    if status == "stopped":
        node.ended_at_ms = as_int(pair.get("updatedAt")) or node.ended_at_ms
    tools = pair.get("tools")
    active = tools.get("activeTools") if isinstance(tools, dict) else None
    if isinstance(active, list) and node.kind == "agy_peer":
        node.active_tools = [
            ActiveToolChip(call_id=str(t.get("callID")), name=str(t.get("toolName")), started_at_ms=as_int(t.get("startedAt")))
            for t in active if isinstance(t, dict)
        ]
    conv = pair.get("conversationID")
    if isinstance(conv, str) and conv:
        node.conversation_id = conv
    if pair.get("overtime"):
        ctx.add_marker(
            TimelineMarker(
                id=f"overtime:{node.id}", node_id=node.id, kind="overtime",
                timestamp_ms=as_int(pair.get("deadlineAt")) or as_int(pair.get("updatedAt")) or ctx.now,
                label="Overtime", severity="warn",
            )
        )
    if node.waiting_permissions > 0:
        from .models import TimelineSpan

        since = as_int(pair.get("updatedAt")) or ctx.now
        ctx.add_span(
            TimelineSpan(
                id=f"permwait:{node.id}", node_id=node.id, kind="permission_wait",
                label=f"{node.waiting_permissions} permission(s) pending",
                start_ms=min(since, ctx.now), end_ms=ctx.now, is_running=True, status="blocked",
            )
        )


def resolve_peer_events(ctx: BuildCtx) -> None:
    """Turn raw ``peer_*`` tool events into messages, waits and stop state."""
    owner_peers: Dict[str, List[str]] = {}
    for n in ctx.nodes.values():
        if n.kind in ("oc_peer", "agy_peer") and n.parent_id:
            owner_peers.setdefault(n.parent_id, []).append(n.id)

    def target_of(ev: Dict[str, Any]) -> Optional[str]:
        sender = ev["sid"]
        raw = ev["input"].get("peer") or ev["out"].get("peer") or ev["input"].get("sessionID")
        if isinstance(raw, str):
            raw = ctx.pair_to_peer.get(raw, raw)
            if raw in ctx.nodes:
                return raw
        node = ctx.nodes.get(sender)
        if node and node.kind in ("oc_peer", "agy_peer") and node.parent_id in ctx.nodes:
            return node.parent_id
        peers = owner_peers.get(sender, [])
        return peers[0] if len(peers) == 1 else None

    for ev in ctx.peer_events:
        kind, sender, ts = ev["kind"], ev["sid"], ev["ts"]
        sender_node = ctx.nodes.get(sender)
        if sender_node is None:
            continue
        if kind == "start":
            info = peer_info(ev)
            if info and info["peer"] in ctx.nodes and ev["status"] == "completed":
                _add(ctx, ev, sender, info["peer"], "peer_start", info.get("task") or info.get("title") or "peer started")
                ctx.peer_started_at[info["peer"]] = max(ctx.peer_started_at.get(info["peer"], 0), ev["ts"])
                if info.get("pair"):
                    ctx.pair_to_peer[info["pair"]] = info["peer"]
        elif kind == "send":
            tgt = target_of(ev)
            if tgt and ev["status"] != "error":
                from_peer = sender_node.kind in ("oc_peer", "agy_peer")
                mkind = "peer_report" if from_peer or ev["input"].get("report") else "peer_send"
                _add(ctx, ev, sender, tgt, mkind, ev["input"].get("message") or "")
        elif kind == "stop":
            raw = ev["input"].get("peer")
            targets = owner_peers.get(sender, []) if raw in (None, "all") else [t for t in [ctx.pair_to_peer.get(raw, raw)] if t in ctx.nodes]
            for tgt in targets:
                _add(ctx, ev, sender, tgt, "peer_stop", ev["input"].get("reason") or "peer stopped", suffix=tgt)
                ctx.peer_stopped_at[tgt] = max(ctx.peer_stopped_at.get(tgt, 0), ts)


def _add(ctx: BuildCtx, ev: Dict[str, Any], src: str, dst: str, kind: str, summary: Any, suffix: str = "") -> None:
    ctx.add_message(
        TimelineMessage(
            id=f"{kind}:{ev['sid']}:{ev['call_id']}{':' + suffix if suffix else ''}",
            from_node_id=src, to_node_id=dst, kind=kind,  # type: ignore[arg-type]
            timestamp_ms=ev["ts"], summary=ctx.text(summary), detail_ref=ev["ref"],
        )
    )


def resolve_task_events(ctx: BuildCtx) -> None:
    """Emit task_spawn/resume/return messages and spawn edges."""
    for ev in ctx.task_events:
        child = ev["child"]
        if not isinstance(child, str) or child not in ctx.nodes or ev["parent"] not in ctx.nodes:
            continue
        ctx.add_message(
            TimelineMessage(
                id=f"task:{ev['parent']}:{ev['call_id']}", from_node_id=ev["parent"], to_node_id=child,
                kind="task_resume" if ev["resume"] else "task_spawn", timestamp_ms=ev["ts"],
                summary=ctx.text(ev["summary"]), detail_ref=ev["ref"],
            )
        )
    returned = set()
    for r in ctx.child_returns:
        child = r["child"]
        if child in ctx.nodes and r["parent"] in ctx.nodes:
            returned.add(child)
            ctx.add_message(
                TimelineMessage(
                    id=f"return:{child}:{r['ts']}", from_node_id=child, to_node_id=r["parent"],
                    kind="task_return", timestamp_ms=r["ts"], summary=ctx.text(f"{r['state'] or 'returned'}"),
                )
            )
    for n in list(ctx.nodes.values()):
        if n.kind == "subagent" and n.id not in returned and n.parent_id in ctx.nodes and n.status in ("idle", "error"):
            ts = ctx.last_activity.get(n.id)
            if ts:
                ctx.add_message(
                    TimelineMessage(
                        id=f"return:{n.id}:{ts}", from_node_id=n.id, to_node_id=n.parent_id,  # type: ignore[arg-type]
                        kind="task_return", timestamp_ms=ts, summary=ctx.text(n.status),
                    )
                )


def finish_edges(ctx: BuildCtx) -> None:
    for e in ctx.edges.values():
        pair = {e.source_id, e.target_id}
        count, last = 0, None
        for m in ctx.messages:
            if {m.from_node_id, m.to_node_id} == pair:
                count += 1
                last = max(last or 0, m.timestamp_ms)
        e.message_count, e.last_activity_ms = count, last
        tgt = ctx.nodes.get(e.target_id)
        e.active_in_flight = bool(tgt and tgt.status in LIVE_STATUSES)


def compute_alerts(ctx: BuildCtx) -> List[BottleneckAlert]:
    out: List[BottleneckAlert] = []
    for n in ctx.nodes.values():
        label = n.agent_name or n.label or n.id
        if n.status == "waiting_approval" or n.waiting_permissions > 0:
            out.append(BottleneckAlert(id=f"waiting_approval:{n.id}", node_id=n.id, severity="warn",
                       kind="waiting_approval", message=f"{n.id} waiting for approval", timestamp_ms=ctx.now))
        if n.overtime:
            out.append(BottleneckAlert(id=f"overtime:{n.id}", node_id=n.id, severity="warn",
                       kind="overtime", message=f"{n.id} past its deadline", timestamp_ms=ctx.now))
        if n.context_tokens and n.context_limit:
            ratio = n.context_tokens / n.context_limit
            if ratio >= 0.8:
                out.append(BottleneckAlert(id=f"high_context:{n.id}", node_id=n.id,
                           severity="critical" if ratio >= 0.9 else "warn", kind="high_context",
                           message=f"{label} context {ratio * 100:.0f}%", timestamp_ms=ctx.now))
        if n.dcp_checkpoint in ("approaching", "reached"):
            out.append(BottleneckAlert(id=f"compaction_risk:{n.id}", node_id=n.id,
                       severity="warn" if n.dcp_checkpoint == "reached" else "info", kind="compaction_risk",
                       message=f"{n.id} DCP checkpoint {n.dcp_checkpoint}", timestamp_ms=ctx.now))
        if n.status == "error":
            out.append(BottleneckAlert(id=f"error:{n.id}", node_id=n.id, severity="critical",
                       kind="error", message=f"{label} errored", timestamp_ms=ctx.now))
    misses: Dict[str, TimelineMarker] = {}
    for mk in ctx.markers:
        if mk.kind == "cache_miss" and ctx.nodes.get(mk.node_id) and ctx.now - mk.timestamp_ms <= 15 * 60_000:
            if mk.node_id not in misses or mk.timestamp_ms > misses[mk.node_id].timestamp_ms:
                misses[mk.node_id] = mk
    for nid, mk in misses.items():
        out.append(BottleneckAlert(id=f"cache_miss:{nid}", node_id=nid, severity="warn",
                   kind="cache_miss", message=mk.label, timestamp_ms=mk.timestamp_ms))
    return out
