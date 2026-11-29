"""Incremental parser for Antigravity ``transcript.jsonl`` files.

The parser is intentionally forgiving: unreadable files, truncated final lines,
and unknown step shapes are skipped rather than raised, so a half-written
transcript never breaks a graph snapshot.
"""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_CONV_ID_RE = re.compile(r'"conversationId"\s*:\s*"([^"]+)"')
_SENDER_RE = re.compile(r"sender=([0-9A-Za-z\-_:]+)")
_CONTENT_RE = re.compile(r"content=(.*)", re.DOTALL)

TRANSCRIPT_RELATIVE = Path(".system_generated") / "logs" / "transcript.jsonl"


def transcript_path(brain_dir: Path, conversation_id: str) -> Path:
    """Return the expected transcript path for ``conversation_id``."""
    return Path(brain_dir) / conversation_id / TRANSCRIPT_RELATIVE


def parse_iso_ms(value: Any) -> Optional[int]:
    """Parse an ISO-8601 timestamp (``...Z`` accepted) into epoch milliseconds."""
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def decode_arg(value: Any) -> Any:
    """Antigravity stores tool args as JSON-encoded strings; decode when possible."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return value
    return value


@dataclass
class AgyTurn:
    """One model response step."""

    step_index: int
    start_ms: int
    end_ms: int
    model: Optional[str] = None
    input_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0


@dataclass
class AgyTool:
    """One tool call issued by the model."""

    step_index: int
    ordinal: int
    name: str
    args: Dict[str, Any]
    start_ms: int
    end_ms: int
    status: str = "ok"


@dataclass
class AgySubagent:
    """A subagent created through ``invoke_subagent``."""

    conversation_id: Optional[str]
    role: Optional[str]
    type_name: Optional[str]
    prompt: str
    started_ms: int
    step_index: int


@dataclass
class AgyMessage:
    """A message sent (``out``) or received (``in``) between conversations."""

    step_index: int
    direction: str
    other_conversation_id: Optional[str]
    timestamp_ms: int
    body: str


@dataclass
class AgyTranscript:
    """Parsed view of one transcript."""

    path: str
    step_count: int = 0
    turns: List[AgyTurn] = field(default_factory=list)
    tools: List[AgyTool] = field(default_factory=list)
    subagents: List[AgySubagent] = field(default_factory=list)
    messages: List[AgyMessage] = field(default_factory=list)
    compaction_ms: List[int] = field(default_factory=list)
    errors: List[Tuple[int, str]] = field(default_factory=list)
    first_ms: Optional[int] = None
    last_ms: Optional[int] = None


def _load_steps(path: Path) -> List[Dict[str, Any]]:
    steps: List[Dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    steps.append(obj)
    except OSError:
        return []
    return steps


def parse_transcript(path: Path) -> Optional[AgyTranscript]:
    """Parse ``path``; return ``None`` when the file is missing or unreadable."""
    path = Path(path)
    try:
        if not path.is_file():
            return None
    except OSError:
        return None
    steps = _load_steps(path)
    result = AgyTranscript(path=str(path), step_count=len(steps))
    if not steps:
        return result

    stamps: List[int] = []
    for step in steps:
        ts = parse_iso_ms(step.get("created_at"))
        stamps.append(ts if ts is not None else (stamps[-1] if stamps else 0))
    result.first_ms = stamps[0] or None
    result.last_ms = stamps[-1] or None

    # Index of the next PLANNER_RESPONSE after each step bounds its tool results.
    n = len(steps)
    next_planner = [n] * n
    upcoming = n
    for i in range(n - 1, -1, -1):
        next_planner[i] = upcoming
        if steps[i].get("type") == "PLANNER_RESPONSE":
            upcoming = i

    for i, step in enumerate(steps):
        stype = step.get("type")
        start = stamps[i]
        step_index = step.get("step_index", i)
        if not isinstance(step_index, int):
            step_index = i

        if stype == "CHECKPOINT":
            result.compaction_ms.append(start)
            continue
        if stype == "ERROR_MESSAGE":
            result.errors.append((start, str(step.get("error") or "error")[:200]))
            continue
        if stype == "SYSTEM_MESSAGE":
            content = str(step.get("content") or "")
            sender = _SENDER_RE.search(content)
            if sender:
                body_match = _CONTENT_RE.search(content)
                body = body_match.group(1) if body_match else content
                result.messages.append(
                    AgyMessage(
                        step_index=step_index,
                        direction="in",
                        other_conversation_id=sender.group(1),
                        timestamp_ms=start,
                        body=body.split("</SYSTEM_MESSAGE>")[0].strip(),
                    )
                )
            continue
        if stype != "PLANNER_RESPONSE":
            continue

        window = range(i + 1, next_planner[i])
        end = start
        errored = False
        created_generic: List[str] = []
        for j in window:
            end = max(end, stamps[j])
            other = steps[j]
            if other.get("status") == "ERROR":
                errored = True
            content = other.get("content")
            if (
                other.get("type") == "GENERIC"
                and isinstance(content, str)
                and "Created the following subagent" in content
            ):
                created_generic.append(content)

        result.turns.append(
            AgyTurn(
                step_index=step_index,
                start_ms=start,
                end_ms=max(start, end),
                model=step.get("model"),
                input_tokens=_nonneg(step.get("input_tokens")),
                cache_read_tokens=_nonneg(step.get("cache_read_tokens")),
                output_tokens=_nonneg(step.get("output_tokens")),
            )
        )

        invoke_ordinal = 0
        for ordinal, call in enumerate(step.get("tool_calls") or []):
            if not isinstance(call, dict):
                continue
            name = str(call.get("name") or "")
            raw_args = call.get("args")
            args: Dict[str, Any] = (
                {k: decode_arg(v) for k, v in raw_args.items()}
                if isinstance(raw_args, dict)
                else {}
            )
            result.tools.append(
                AgyTool(
                    step_index=step_index,
                    ordinal=ordinal,
                    name=name,
                    args=args,
                    start_ms=start,
                    end_ms=max(start, end),
                    status="error" if errored else "ok",
                )
            )
            if name == "invoke_subagent":
                conv = None
                if invoke_ordinal < len(created_generic):
                    match = _CONV_ID_RE.search(created_generic[invoke_ordinal])
                    conv = match.group(1) if match else None
                invoke_ordinal += 1
                result.subagents.append(
                    AgySubagent(
                        conversation_id=conv,
                        role=_str_or_none(args.get("Role")),
                        type_name=_str_or_none(args.get("TypeName")),
                        prompt=str(args.get("Prompt") or ""),
                        started_ms=start,
                        step_index=step_index,
                    )
                )
            elif name == "send_message":
                result.messages.append(
                    AgyMessage(
                        step_index=step_index,
                        direction="out",
                        other_conversation_id=_str_or_none(args.get("Recipient")),
                        timestamp_ms=start,
                        body=str(args.get("Message") or ""),
                    )
                )
    return result


def _nonneg(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return max(0, int(value))


def _str_or_none(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and value else None


class TranscriptCache:
    """Cache parsed transcripts keyed by ``(path, mtime_ns, size)``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: Dict[str, Tuple[Tuple[int, int], Optional[AgyTranscript]]] = {}

    def get(self, path: Path) -> Optional[AgyTranscript]:
        """Return the parsed transcript for ``path`` (``None`` when unavailable)."""
        key = str(path)
        try:
            st = os.stat(path)
        except OSError:
            with self._lock:
                self._entries.pop(key, None)
            return None
        signature = (st.st_mtime_ns, st.st_size)
        with self._lock:
            cached = self._entries.get(key)
            if cached and cached[0] == signature:
                return cached[1]
        parsed = parse_transcript(Path(path))
        with self._lock:
            self._entries[key] = (signature, parsed)
        return parsed
