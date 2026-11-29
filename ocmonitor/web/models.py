"""Pydantic payload models for the OpenCode session visualizer API.

All models are plain data containers. They intentionally contain no field for
``token`` or ``bridgeUrl`` (Antigravity bridge secrets) so those values can
never be serialized into an API response.
"""

from typing import List, Literal, Optional

from pydantic import BaseModel, Field

AgentKind = Literal["root", "subagent", "oc_peer", "agy_peer", "agy_subagent"]
AgentStatus = Literal[
    "working",
    "waiting_approval",
    "waiting_coordinator",
    "queued",
    "finishing",
    "idle",
    "stopped",
    "error",
]


class WorkflowListItem(BaseModel):
    """Summary row for a root workflow shown in the session picker."""

    root_session_id: str
    title: str
    project_name: str
    directory: Optional[str] = None
    started_at_ms: int
    updated_at_ms: int
    is_live: bool
    subagent_count: int = 0
    oc_peer_count: int = 0
    agy_peer_count: int = 0
    total_cost_usd: float = 0.0
    total_tokens: int = 0
    cache_hit_pct: Optional[float] = None


class BottleneckAlert(BaseModel):
    """A condition that likely slows or blocks a node."""

    id: str
    node_id: str
    severity: Literal["info", "warn", "critical"]
    kind: Literal[
        "waiting_approval",
        "overtime",
        "high_context",
        "compaction_risk",
        "cache_miss",
        "error",
    ]
    message: str
    timestamp_ms: int


class ActiveToolChip(BaseModel):
    """A tool call currently running on a node."""

    call_id: str
    name: str
    started_at_ms: int


class AgentNode(BaseModel):
    """One agent in the unified topology graph."""

    id: str
    kind: AgentKind
    parent_id: Optional[str] = None
    label: str
    agent_name: Optional[str] = None
    backend: Literal["opencode", "antigravity"] = "opencode"
    model: Optional[str] = None
    provider: Optional[str] = None
    status: AgentStatus = "idle"
    started_at_ms: Optional[int] = None
    ended_at_ms: Optional[int] = None
    context_tokens: Optional[int] = None
    context_limit: Optional[int] = None
    cache_hit_pct: Optional[float] = None
    cost_usd: float = 0.0
    tokens_input: int = 0
    tokens_output: int = 0
    tokens_cache_read: int = 0
    tokens_cache_write: int = 0
    compactions: int = 0
    dcp_checkpoint: Optional[Literal["ok", "approaching", "reached"]] = None
    waiting_permissions: int = 0
    queued_messages: int = 0
    overtime: bool = False
    active_tools: List[ActiveToolChip] = Field(default_factory=list)
    conversation_id: Optional[str] = None


class CommEdge(BaseModel):
    """A directed communication/ownership link between two nodes."""

    id: str
    source_id: str
    target_id: str
    kind: Literal["spawn", "peer_pair", "subagent_spawn"]
    message_count: int = 0
    last_activity_ms: Optional[int] = None
    active_in_flight: bool = False


class TimelineSpan(BaseModel):
    """A Gantt bar on a node's swimlane."""

    id: str
    node_id: str
    kind: Literal["turn", "tool", "wait", "permission_wait"]
    label: str
    start_ms: int
    end_ms: int
    is_running: bool = False
    status: Literal["ok", "running", "error", "blocked"] = "ok"
    tokens_prompt: Optional[int] = None
    tokens_output: Optional[int] = None
    cache_hit_pct: Optional[float] = None
    cost_usd: Optional[float] = None
    detail_ref: Optional[str] = None


class TimelineMessage(BaseModel):
    """A cross-lane message arrow."""

    id: str
    from_node_id: str
    to_node_id: str
    kind: Literal[
        "task_spawn",
        "task_resume",
        "task_return",
        "peer_start",
        "peer_send",
        "peer_report",
        "peer_stop",
        "subagent_message",
    ]
    timestamp_ms: int
    summary: str
    detail_ref: Optional[str] = None


class TimelineMarker(BaseModel):
    """A point event on a node's swimlane."""

    id: str
    node_id: str
    kind: Literal[
        "dcp_prune", "dcp_compress", "compaction", "cache_miss", "overtime", "error"
    ]
    timestamp_ms: int
    label: str
    severity: Literal["info", "warn", "critical"] = "info"
    detail_ref: Optional[str] = None


class SessionGraphSnapshot(BaseModel):
    """Full unified graph for one root workflow."""

    schema_version: int = 1
    revision: int
    generated_at_ms: int
    is_live: bool
    root_session_id: str
    title: str
    project_name: str
    start_ms: int
    end_ms: int
    total_cost_usd: float
    total_tokens: int
    cache_hit_pct: Optional[float] = None
    active_agent_count: int
    alerts: List[BottleneckAlert] = Field(default_factory=list)
    nodes: List[AgentNode]
    edges: List[CommEdge]
    spans: List[TimelineSpan]
    messages: List[TimelineMessage]
    markers: List[TimelineMarker]


class DetailPayload(BaseModel):
    """Lazy detail returned by ``/detail/{detail_ref}`` (bodies capped at 64KB)."""

    detail_ref: str
    kind: str
    title: str
    sections: List["DetailSection"] = Field(default_factory=list)
    tokens: Optional[dict] = None
    cost_usd: Optional[float] = None


class DetailSection(BaseModel):
    """A labelled text block inside a detail payload."""

    label: str
    text: str
    truncated: bool = False
    original_bytes: Optional[int] = None


DetailPayload.model_rebuild()
