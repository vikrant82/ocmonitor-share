"""Mutable accumulator used while assembling one snapshot."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set

from ._util import PeerFiles, Secrets, one_line
from .models import (
    AgentNode,
    CommEdge,
    TimelineMarker,
    TimelineMessage,
    TimelineSpan,
)


@dataclass
class BuildCtx:
    """Per-snapshot state (never shared across builds)."""

    now: int
    peers: PeerFiles
    nodes: Dict[str, AgentNode] = field(default_factory=dict)
    spans: List[TimelineSpan] = field(default_factory=list)
    messages: List[TimelineMessage] = field(default_factory=list)
    markers: List[TimelineMarker] = field(default_factory=list)
    edges: Dict[str, CommEdge] = field(default_factory=dict)
    peer_events: List[Dict[str, Any]] = field(default_factory=list)
    task_events: List[Dict[str, Any]] = field(default_factory=list)
    child_returns: List[Dict[str, Any]] = field(default_factory=list)
    last_activity: Dict[str, int] = field(default_factory=dict)
    pair_to_peer: Dict[str, str] = field(default_factory=dict)
    peer_stopped_at: Dict[str, int] = field(default_factory=dict)
    peer_started_at: Dict[str, int] = field(default_factory=dict)
    parsed_convs: Set[str] = field(default_factory=set)
    conv_to_node: Dict[str, str] = field(default_factory=dict)
    seq: int = 0

    @property
    def secrets(self) -> Secrets:
        return self.peers.secrets

    def text(self, value: Any, limit: int = 120) -> str:
        """Clip to one line and redact bridge secrets."""
        return self.secrets.redact(one_line(value, limit))

    def next_id(self, prefix: str) -> str:
        self.seq += 1
        return f"{prefix}#{self.seq}"

    def touch(self, node_id: str, ts: Optional[int]) -> None:
        if ts:
            self.last_activity[node_id] = max(self.last_activity.get(node_id, 0), ts)

    def add_span(self, span: TimelineSpan) -> None:
        self.spans.append(span)
        self.touch(span.node_id, span.end_ms)

    def add_message(self, msg: TimelineMessage) -> None:
        self.messages.append(msg)
        self.touch(msg.from_node_id, msg.timestamp_ms)
        self.touch(msg.to_node_id, msg.timestamp_ms)

    def add_marker(self, marker: TimelineMarker) -> None:
        self.markers.append(marker)
        self.touch(marker.node_id, marker.timestamp_ms)

    def ensure_edge(self, kind: str, source: str, target: str) -> CommEdge:
        eid = f"{kind}:{source}->{target}"
        edge = self.edges.get(eid)
        if edge is None:
            edge = CommEdge(id=eid, source_id=source, target_id=target, kind=kind)  # type: ignore[arg-type]
            self.edges[eid] = edge
        return edge
