"""Apply a parsed Antigravity transcript onto the unified graph."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from ._ctx import BuildCtx
from .agy_transcript import AgyTranscript, TranscriptCache, transcript_path
from .models import AgentNode, TimelineMarker, TimelineMessage, TimelineSpan

MAX_AGY_DEPTH = 3


def _pct(read: int, prompt: int) -> Optional[float]:
    return round(100.0 * read / prompt, 1) if prompt > 0 else None


def apply_transcript(
    ctx: BuildCtx,
    node: AgentNode,
    conv: str,
    brain_dir: Path,
    cache: TranscriptCache,
    live_window_ms: int,
    depth: int = 0,
) -> None:
    """Parse ``conv``'s transcript (if any) and add spans/markers/messages/subagents."""
    tr = cache.get(transcript_path(brain_dir, conv))
    if tr is None:
        return
    ctx.parsed_convs.add(conv)
    ctx.conv_to_node[conv] = node.id
    nid = node.id

    if node.started_at_ms is None and tr.first_ms:
        node.started_at_ms = tr.first_ms
    for turn in tr.turns:
        node.tokens_input += turn.input_tokens
        node.tokens_cache_read += turn.cache_read_tokens
        node.tokens_output += turn.output_tokens
        prompt = turn.input_tokens + turn.cache_read_tokens
        ctx.add_span(
            TimelineSpan(
                id=f"agyturn:{conv}:{turn.step_index}",
                node_id=nid,
                kind="turn",
                label=f"turn · {turn.model}" if turn.model else "turn",
                start_ms=turn.start_ms,
                end_ms=turn.end_ms,
                tokens_prompt=prompt,
                tokens_output=turn.output_tokens,
                cache_hit_pct=_pct(turn.cache_read_tokens, prompt),
                detail_ref=f"agyturn~{conv}~{turn.step_index}",
            )
        )
        if node.model is None and turn.model:
            node.model = turn.model
    if tr.turns:
        last = tr.turns[-1]
        if node.context_tokens is None:
            node.context_tokens = last.input_tokens + last.cache_read_tokens
        total_prompt = node.tokens_input + node.tokens_cache_read
        if node.cache_hit_pct is None:
            node.cache_hit_pct = _pct(node.tokens_cache_read, total_prompt)

    for tool in tr.tools:
        low = tool.name.lower()
        kind = "wait" if low.endswith("peer_wait") else "tool"
        ref = f"agytool~{conv}~{tool.step_index}.{tool.ordinal}"
        ctx.add_span(
            TimelineSpan(
                id=f"agytool:{conv}:{tool.step_index}.{tool.ordinal}",
                node_id=nid,
                kind=kind,  # type: ignore[arg-type]
                label=tool.name,
                start_ms=tool.start_ms,
                end_ms=tool.end_ms,
                status="error" if tool.status == "error" else "ok",
                detail_ref=ref,
            )
        )
        if low.endswith("peer_send") and node.kind == "agy_peer" and node.parent_id:
            body = tool.args.get("message") or tool.args.get("Message") or ""
            ctx.add_message(
                TimelineMessage(
                    id=f"agymsg:{conv}:{tool.step_index}.{tool.ordinal}",
                    from_node_id=nid,
                    to_node_id=node.parent_id,
                    kind="peer_report",
                    timestamp_ms=tool.start_ms,
                    summary=ctx.text(body),
                    detail_ref=ref,
                )
            )

    for i, ts in enumerate(tr.compaction_ms):
        node.compactions += 1
        ctx.add_marker(
            TimelineMarker(
                id=f"agycompact:{conv}:{i}", node_id=nid, kind="compaction",
                timestamp_ms=ts, label="Compaction", severity="warn",
            )
        )
    for i, (ts, msg) in enumerate(tr.errors):
        ctx.add_marker(
            TimelineMarker(
                id=f"agyerr:{conv}:{i}", node_id=nid, kind="error",
                timestamp_ms=ts, label=ctx.text(msg, 80), severity="warn",
            )
        )

    # nested subagents (before messages so conv->node mapping exists)
    for sub in tr.subagents:
        sub_id = f"agy_sub:{sub.conversation_id}" if sub.conversation_id else f"agy_sub:{conv}:{sub.step_index}"
        if sub_id in ctx.nodes:
            continue
        sub_node = AgentNode(
            id=sub_id, kind="agy_subagent", parent_id=nid,
            label=sub.role or sub.type_name or "subagent", agent_name=sub.type_name,
            backend="antigravity", started_at_ms=sub.started_ms, status="idle",
            conversation_id=sub.conversation_id,
        )
        ctx.nodes[sub_id] = sub_node
        ctx.ensure_edge("subagent_spawn", nid, sub_id)
        ctx.add_message(
            TimelineMessage(
                id=f"agysub:{conv}:{sub.step_index}",
                from_node_id=nid, to_node_id=sub_id, kind="task_spawn",
                timestamp_ms=sub.started_ms, summary=ctx.text(sub.role or sub.prompt),
                detail_ref=f"agymsg~{conv}~{sub.step_index}",
            )
        )
        if sub.conversation_id:
            ctx.conv_to_node[sub.conversation_id] = sub_id
            if depth + 1 < MAX_AGY_DEPTH:
                apply_transcript(ctx, sub_node, sub.conversation_id, brain_dir, cache, live_window_ms, depth + 1)
        if sub_node.status == "idle" and ctx.now - ctx.last_activity.get(sub_id, 0) <= live_window_ms and sub_id in ctx.last_activity:
            sub_node.status = "working"

    for m in tr.messages:
        other = ctx.conv_to_node.get(m.other_conversation_id or "")
        if other is None or other == nid:
            continue
        if m.direction == "out":
            src, dst = nid, other
        else:
            if m.other_conversation_id in ctx.parsed_convs:
                continue  # sender's own transcript already supplies this arrow
            src, dst = other, nid
        ctx.add_message(
            TimelineMessage(
                id=f"agysm:{conv}:{m.step_index}:{m.direction}",
                from_node_id=src, to_node_id=dst, kind="subagent_message",
                timestamp_ms=m.timestamp_ms, summary=ctx.text(m.body),
                detail_ref=f"agymsg~{conv}~{m.step_index}",
            )
        )

    if depth == 0 and node.status == "idle" and tr.last_ms and ctx.now - tr.last_ms <= live_window_ms:
        node.status = "working"
