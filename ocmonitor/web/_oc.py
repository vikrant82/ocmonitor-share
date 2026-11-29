"""Ingest one OpenCode session (messages + tool parts) into the build context."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from ._ctx import BuildCtx
from ._db import DCP_TOOLS, TASK_TOOLS, _Conn, peer_tool_kind
from ._util import as_int, loads
from .models import (
    ActiveToolChip,
    AgentNode,
    TimelineMarker,
    TimelineSpan,
)

CACHE_MISS_MIN_PROMPT = 20_000
CACHE_MISS_PCT = 50.0


@dataclass
class OCConfig:
    """Tunables shared by ingestion."""

    stale_ms: int = 15 * 60_000
    max_spans_per_node: int = 1500
    context_limit: Callable[[Optional[str], Optional[str]], Optional[int]] = lambda p, m: None


def _pct(read: int, prompt: int) -> Optional[float]:
    return round(100.0 * read / prompt, 1) if prompt > 0 else None


def ingest_session(
    ctx: BuildCtx, conn: _Conn, row: Dict[str, Any], node: AgentNode, cfg: OCConfig
) -> None:
    """Fill ``node`` and append spans/markers/events for session ``row``."""
    sid = row["id"]
    updated = as_int(row.get("time_updated"))
    recent = ctx.now - updated <= cfg.stale_ms
    nid = node.id

    last_err = _ingest_messages(ctx, conn, sid, node, recent, cfg, row)
    running_tools = _ingest_parts(ctx, conn, sid, node, recent, cfg)

    for ret in conn.subagent_returns(sid):
        ctx.child_returns.append({"parent": nid, "child": ret["child"], "ts": ret["ts"], "state": ret["state"]})

    busy_at, idle_at = row.get("time_busy"), row.get("time_idle")
    busy = bool(busy_at) and (not idle_at or busy_at > idle_at) and recent
    running_turn = any(s.is_running and s.node_id == nid and s.kind == "turn" for s in ctx.spans)
    if busy or running_turn or running_tools:
        node.status = "working"
    elif last_err:
        node.status = "error"
    else:
        node.status = "idle"


def _ingest_messages(ctx, conn, sid, node, recent, cfg, row) -> bool:
    nid = node.id
    turn_no = 0
    last_err = False
    prompt_total = 0
    for m in conn.assistant_messages(sid):
        if m["is_summary"]:
            node.compactions += 1
            ctx.add_marker(
                TimelineMarker(
                    id=f"compaction:{sid}:{m['id']}", node_id=nid, kind="compaction",
                    timestamp_ms=m["created"], label="Compaction", severity="warn",
                )
            )
            continue
        turn_no += 1
        prompt = m["input"] + m["cache_read"] + m["cache_write"]
        hit = _pct(m["cache_read"], prompt)
        node.tokens_input += m["input"]
        node.tokens_output += m["output"]
        node.tokens_cache_read += m["cache_read"]
        node.tokens_cache_write += m["cache_write"]
        node.cost_usd += m["cost"]
        prompt_total += prompt
        if m["model"]:
            node.model, node.provider = m["model"], m["provider"]
        if m["agent"]:
            node.agent_name = m["agent"]
        if m["completed"] and prompt > 0:
            node.context_tokens = prompt
        last_err = m["has_error"] or m["finish"] == "error"

        running = m["completed"] is None and recent
        start = m["created"]
        end = m["completed"] or (ctx.now if running else max(start, as_int(row.get("time_updated"))))
        ctx.add_span(
            TimelineSpan(
                id=f"turn:{sid}:{m['id']}", node_id=nid, kind="turn",
                label=f"turn {turn_no}" + (f" · {m['model']}" if m["model"] else ""),
                start_ms=start, end_ms=max(start, end), is_running=running,
                status="running" if running else ("error" if m["has_error"] else "ok"),
                tokens_prompt=prompt, tokens_output=m["output"], cache_hit_pct=hit,
                cost_usd=m["cost"], detail_ref=f"turn~{sid}~{m['id']}",
            )
        )
        if turn_no > 1 and prompt >= CACHE_MISS_MIN_PROMPT and hit is not None and hit < CACHE_MISS_PCT:
            ctx.add_marker(
                TimelineMarker(
                    id=f"cache_miss:{sid}:{m['id']}", node_id=nid, kind="cache_miss",
                    timestamp_ms=start, label=f"Cache miss on turn {turn_no} ({hit:.0f}% hit)",
                    severity="warn", detail_ref=f"turn~{sid}~{m['id']}",
                )
            )
        if m["has_error"]:
            ctx.add_marker(
                TimelineMarker(
                    id=f"error:{sid}:{m['id']}", node_id=nid, kind="error",
                    timestamp_ms=end or start, label="Turn error", severity="critical",
                    detail_ref=f"turn~{sid}~{m['id']}",
                )
            )
    node.cache_hit_pct = _pct(node.tokens_cache_read, prompt_total)
    node.context_limit = cfg.context_limit(node.provider, node.model)
    return last_err


def _ingest_parts(ctx, conn, sid, node, recent, cfg) -> bool:
    nid = node.id
    parts = conn.tool_parts(sid)
    any_running = False
    tool_spans: List[TimelineSpan] = []
    for p in parts:
        name, status = p["name"], p["status"]
        running = status in ("pending", "running") and recent
        any_running = any_running or running
        start = p["start"]
        end = p["end"] or (ctx.now if running else start)
        ref = f"tool~{sid}~{p['call_id']}"
        kind = peer_tool_kind(name)
        tool_spans.append(
            TimelineSpan(
                id=f"tool:{sid}:{p['call_id']}", node_id=nid,
                kind="wait" if kind == "wait" else "tool",
                label=name, start_ms=start, end_ms=max(start, end), is_running=running,
                status="running" if running else ("error" if status == "error" else "ok"),
                detail_ref=ref,
            )
        )
        if running:
            node.active_tools.append(ActiveToolChip(call_id=str(p["call_id"]), name=name, started_at_ms=start))
        inp = p["input"] if isinstance(p["input"], dict) else {}
        if name in TASK_TOOLS:
            meta = p["meta"] if isinstance(p["meta"], dict) else {}
            child = (
                meta.get("sessionId") or meta.get("sessionID")
                or inp.get("task_id") or inp.get("sessionID") or inp.get("sessionId")
            )
            resumed = any(inp.get(k) for k in ("task_id", "sessionID", "sessionId"))
            ctx.task_events.append(
                {"parent": nid, "child": child, "ts": start, "resume": resumed, "ref": ref,
                 "call_id": p["call_id"], "summary": inp.get("description") or inp.get("subagent_type") or inp.get("agent") or "subagent"}
            )
        elif name in DCP_TOOLS:
            ctx.add_marker(
                TimelineMarker(
                    id=f"{name}:{sid}:{p['call_id']}", node_id=nid, kind=name,  # type: ignore[arg-type]
                    timestamp_ms=start, label=ctx.text(f"{name} {inp.get('args', '')}".strip(), 80),
                    detail_ref=ref,
                )
            )
        elif kind:
            ctx.peer_events.append(
                {"sid": nid, "kind": kind, "ts": start, "end": p["end"], "call_id": p["call_id"],
                 "status": status, "input": inp, "out": _first_json(p["output_text"]), "ref": ref}
            )
    for span in tool_spans[-cfg.max_spans_per_node:]:
        ctx.add_span(span)
    return any_running


def _first_json(text: str) -> Dict[str, Any]:
    parsed = loads(text) if text else None
    return parsed if isinstance(parsed, dict) else {}
