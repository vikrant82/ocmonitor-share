"""Lazy detail payloads for ``/detail/{detail_ref}``."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from ._db import _Conn
from ._util import SAFE_ID_RE, PeerFiles, cap_text, strip_secret_keys
from .agy_transcript import TranscriptCache, transcript_path
from .models import DetailPayload, DetailSection


def _section(label: str, value: Any, peers: PeerFiles) -> DetailSection:
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(strip_secret_keys(value), indent=2, ensure_ascii=False, default=str)
    text = peers.secrets.redact(text)
    body, truncated, size = cap_text(text)
    return DetailSection(label=label, text=body, truncated=truncated, original_bytes=size if truncated else None)


def build_detail(
    conn: _Conn, ref: str, peers: PeerFiles, brain_dir: Path, cache: TranscriptCache
) -> Optional[DetailPayload]:
    """Resolve ``ref`` (``kind~owner~ident``) into full text sections."""
    parts = ref.split("~", 2)
    if len(parts) != 3:
        return None
    kind, owner, ident = parts
    if kind == "tool":
        return _tool(conn, ref, owner, ident, peers)
    if kind == "turn":
        return _turn(conn, ref, owner, ident, peers)
    if kind in ("agytool", "agyturn", "agymsg"):
        return _agy(ref, kind, owner, ident, peers, brain_dir, cache)
    return None


def _tool(conn: _Conn, ref: str, sid: str, call_id: str, peers: PeerFiles) -> Optional[DetailPayload]:
    data = conn.part_data(sid, call_id)
    if not isinstance(data, dict):
        return None
    state = data.get("state") if isinstance(data.get("state"), dict) else {}
    name = data.get("name") or data.get("tool") or "tool"
    sections: List[DetailSection] = []
    if state.get("input") is not None:
        sections.append(_section("Input", state["input"], peers))
    content = state.get("content")
    if isinstance(content, list):
        out = "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and isinstance(b.get("text"), str))
    else:
        out = state.get("output") if isinstance(state.get("output"), str) else ""
    if out:
        sections.append(_section("Output", out, peers))
    if state.get("error"):
        sections.append(_section("Error", state["error"], peers))
    meta = {"status": state.get("status"), "time": state.get("time"), "metadata": state.get("metadata")}
    sections.append(_section("Metadata", meta, peers))
    return DetailPayload(detail_ref=ref, kind="tool", title=str(name), sections=sections)


def _turn(conn: _Conn, ref: str, sid: str, message_id: str, peers: PeerFiles) -> Optional[DetailPayload]:
    data = conn.message_data(sid, message_id)
    if not isinstance(data, dict):
        return None
    tokens = data.get("tokens") if isinstance(data.get("tokens"), dict) else None
    cost = data.get("cost") if isinstance(data.get("cost"), (int, float)) else None
    summary = {k: data.get(k) for k in ("agent", "model", "modelID", "providerID", "finish", "time", "tokens", "cost", "error") if k in data}
    return DetailPayload(
        detail_ref=ref, kind="turn", title=f"Turn {message_id}",
        sections=[_section("Turn breakdown", summary, peers)], tokens=tokens,
        cost_usd=float(cost) if cost is not None else None,
    )


def _agy(ref, kind, conv, ident, peers, brain_dir, cache) -> Optional[DetailPayload]:
    if not SAFE_ID_RE.match(conv):  # block path traversal via crafted refs
        return None
    tr = cache.get(transcript_path(brain_dir, conv))
    if tr is None:
        return None
    step_s, _, ord_s = ident.partition(".")
    try:
        step = int(step_s)
    except ValueError:
        return None
    if kind == "agytool":
        for t in tr.tools:
            if t.step_index == step and str(t.ordinal) == (ord_s or "0"):
                return DetailPayload(
                    detail_ref=ref, kind="agytool", title=t.name,
                    sections=[_section("Args", t.args, peers), _section("Timing", {"start_ms": t.start_ms, "end_ms": t.end_ms, "status": t.status}, peers)],
                )
    elif kind == "agyturn":
        for t in tr.turns:
            if t.step_index == step:
                tokens = {"input": t.input_tokens, "cache_read": t.cache_read_tokens, "output": t.output_tokens}
                return DetailPayload(
                    detail_ref=ref, kind="agyturn", title=f"Turn step {step}",
                    sections=[_section("Turn breakdown", {"model": t.model, **tokens, "start_ms": t.start_ms, "end_ms": t.end_ms}, peers)],
                    tokens=tokens,
                )
    else:
        sections: List[DetailSection] = []
        for m in tr.messages:
            if m.step_index == step:
                sections.append(_section(f"Message ({m.direction})", m.body, peers))
        for s in tr.subagents:
            if s.step_index == step:
                sections.append(_section(f"Subagent prompt ({s.role or s.type_name or 'subagent'})", s.prompt, peers))
        if sections:
            return DetailPayload(detail_ref=ref, kind="agymsg", title=f"Step {step}", sections=sections)
    return None
