# OpenCode Session Visualizer — Lightweight Spec

**Status:** Draft (awaiting review)  
**Target Repo:** `ocmonitor-opencode-v2`  
**Command:** `ocmonitor web`  

---

## 1. Goal & Scope

Add a local, interactive web visualizer to `ocmonitor-opencode-v2` that renders what is happening inside any OpenCode session—both **live** (mission-control monitoring) and **historically** (time-scrubbing replay and post-mortem debugging).

### In Scope (v1)
- **Unified Multi-Agent Topology**: Root session, OpenCode subagents (including nested depth-2 subagents), OpenCode peers (`ses_...`), and Antigravity peers (`agy:N` and their subagents) in one graph.
- **Synchronized Split-Pane UI**: Interactive Topology Canvas + Swimlane Timeline visible together, synchronized on selection, hover, and replay playhead, paired with a collapsible Inspector Drawer.
- **Full Telemetry**: Per-agent and aggregate tokens, prompt-cache hit %, cost, context-window fill, active tool calls, `dcp_prune`/`dcp_compress` markers, compaction counts, permission waits, and bottleneck alerts.
- **Live + Historical from One Pipeline**: Read-only tailing (~750ms default) of `opencode.db` (SQLite WAL), `peers-state.json`, `active-agy-bridge.json`, and Antigravity `transcript.jsonl`, streamed to the browser via Server-Sent Events (SSE).
- **Zero Plugin Changes**: No modifications to OpenCode v2 plugins (`01-subagent-governance`, `02-agent-pair`, etc.) in v1.

### Non-Goals (v1)
- Mutating sessions from the browser (sending messages, aborting agents, approving permissions).
- Replacing the Rich terminal dashboard (`ocmonitor live`).
- Multi-user authentication or non-loopback network exposure (binds `127.0.0.1` by default).
- Sub-100ms in-memory OpenCode daemon hooks (can be added later as an optional enrichment).

---

## 2. Architecture & Stack

```
┌─────────────────────────────────────────────────────────────────────────┐
│ Read-Only Data Sources                                                  │
│  1. ~/.local/share/opencode/opencode.db  (SQLite WAL, mode=ro)          │
│  2. ~/.local/share/opencode/agent-pair/peers-state.json                 │
│  3. ~/.local/share/opencode/agent-pair/active-agy-bridge.json (no auth) │
│  4. ~/.gemini/antigravity/brain/<uuid>/.system_generated/logs/          │
│     transcript.jsonl                                                    │
└───────────────────────────────────┬─────────────────────────────────────┘
                                    ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ Python Backend (`ocmonitor/web/`)                                       │
│  • FastAPI + Uvicorn (optional extra `.[web]`)                          │
│  • Reuses SQLiteProcessor, SessionGrouper, PriceFetcher, TokenUsage     │
│  • SessionGraphBuilder: correlates OC sessions, OC peers, agy:N peers   │
│  • LiveSessionPoller: ~750ms diff/hash check -> SSE push                │
│  • Serves pre-built static UI from `ocmonitor/web/static/`              │
└───────────────────────────────────┬─────────────────────────────────────┘
                                    ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ Frontend (`frontend/` -> built to `ocmonitor/web/static/`)              │
│  • React + TypeScript + Vite + Tailwind CSS                             │
│  • Topology Canvas: @xyflow/react + @dagrejs/dagre                      │
│  • Swimlane Timeline: Custom SVG + sticky HTML lane headers             │
│  • Zero Node/Bun required at runtime when running `ocmonitor web`       │
└─────────────────────────────────────────────────────────────────────────┘
```

---

## 3. Data Sources & Cross-Source Correlation

### 3.1 OpenCode SQLite (`opencode.db`)
Opened read-only (`file:<path>?mode=ro`, `uri=True`) so it never contends with OpenCode writers.
- **`session` table**: `id`, `parent_id`, `title`, `directory`, `time_created`, `time_updated`.
  - Builds the exact recursive parent/child subagent tree (not limited to 1 level).
- **`message` table**: Per-turn role, `agent`, `modelID`, `providerID`, token counts (`input`, `output`, `cache.read`, `cache.write`, `reasoning`), cost, `time.created`, `time.completed`, `finish`.
  - Feeds `TimelineSpan(kind="turn")`, per-node context tokens (latest completed assistant `input + cache.read + cache.write`), cache hit %, and cost via `PriceFetcher`.
- **`part` table** (`type == "tool"`):
  - **Subagent links**: `tool == "task"` → extracts `metadata.sessionId` (spawn) or `input.task_id` (resume), `input.subagent_type`, `input.description`, and brief preview → emits `CommEdge(kind="spawn")` and `TimelineMessage(kind="task_spawn" | "task_resume")`.
  - **Peer links & messages (works for historical sessions too)**: `peer_start`, `peer_send`, `peer_wait`, `peer_status`, `peer_stop` tool calls → extracts `peer`/`sessionID`/`conversationID`/`backend`/`model`/`task`/`message`/`report` → correlates separate OpenCode root sessions (`ses_...`) and `agy:N` peers into the coordinator's unified graph, and emits `TimelineMessage(kind="peer_start" | "peer_send" | "peer_report" | "peer_stop")` and `TimelineSpan(kind="wait")` for `peer_wait`.
  - **DCP & anomaly markers**: `dcp_prune` / `dcp_compress` tool calls → `TimelineMarker(kind="dcp_prune" | "dcp_compress")`. Turn-level cache drop (`cache_hit_pct < 50%` when `prompt_tokens >= 20_000` after turn 1) → `TimelineMarker(kind="cache_miss")`.

### 3.2 Live Peer State (`peers-state.json` & `active-agy-bridge.json`)
Located under `~/.local/share/opencode/agent-pair/` (configurable via env/CLI for testing).
- **`peers-state.json`** (`PeersStateFilePayload`): Overlays live runtime fields onto correlated peer nodes:
  - `status` (`working`, `waiting_approval`, `waiting_coordinator`, `queued`, `finishing`, `idle`, `stopped`)
  - `activeTools`, `waitingPermissions`, `queued` / `queuedMessages` (with timestamps)
  - `contextTokens`, `cacheHitRatio`, `costTotal`, `dcpCheckpoint` (`ok | approaching | reached`), `compactions`
  - `finishAt`, `deadlineAt`, `overtime`, `conversationID`
- **`active-agy-bridge.json`**: Fallback source for `conversationID` mapping (`ownerID::peerID` → `conversationID`).
- **Security Invariant**: `token` and `bridgeUrl` fields from `active-agy-bridge.json` MUST NEVER be included in any API response, log, or frontend payload.
- **Graceful Degradation**: Missing, stale, or partially written JSON files are ignored without failing the snapshot.

### 3.3 Antigravity Transcripts (`transcript.jsonl`)
Located at `~/.gemini/antigravity/brain/<conversationID>/.system_generated/logs/transcript.jsonl`.
- Resolved whenever an `agy:N` peer has a known `conversationID` (from `peers-state.json`, `active-agy-bridge.json`, or coordinator `peer_start` tool output in `opencode.db`).
- Parsed incrementally (cached by `(path, mtime, size)` or byte offset) to extract:
  - Turn spans and tool calls (including `opencode-peer` `peer_send` / `peer_wait` calls back to the coordinator).
  - Nested subagent spawns (`invoke_subagent` → creates `agy_subagent` child nodes under `agy:N` + `send_message` arrows).
  - Compaction events (`TimelineMarker(kind="compaction")`).
- **Graceful Degradation**: If the transcript file does not exist or is unreadable, the `agy:N` node still renders using `peers-state.json` and the coordinator's `peer_*` calls.

---

## 4. Unified Data Model (Pydantic v2)

All API payloads live in `ocmonitor/web/models.py` as Pydantic v2 models. The main snapshot stays compact by referencing large payloads (full briefs, tool outputs, message bodies) via `detail_ref` keys fetched on demand.

```python
AgentKind = Literal["root", "subagent", "oc_peer", "agy_peer", "agy_subagent"]
AgentStatus = Literal[
    "working", "waiting_approval", "waiting_coordinator",
    "queued", "finishing", "idle", "stopped", "error"
]

class WorkflowListItem(BaseModel):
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
    id: str
    node_id: str
    severity: Literal["info", "warn", "critical"]
    kind: Literal["waiting_approval", "overtime", "high_context", "compaction_risk", "cache_miss", "error"]
    message: str
    timestamp_ms: int

class ActiveToolChip(BaseModel):
    call_id: str
    name: str
    started_at_ms: int

class AgentNode(BaseModel):
    id: str                         # ses_... or agy:N or agy_sub:<conv_id>
    kind: AgentKind
    parent_id: Optional[str] = None
    label: str                      # display title / short role
    agent_name: Optional[str] = None  # build, runner, reviewer, etc.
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
    active_tools: list[ActiveToolChip] = []
    conversation_id: Optional[str] = None  # for agy peers

class CommEdge(BaseModel):
    id: str
    source_id: str
    target_id: str
    kind: Literal["spawn", "peer_pair", "subagent_spawn"]
    message_count: int = 0
    last_activity_ms: Optional[int] = None
    active_in_flight: bool = False

class TimelineSpan(BaseModel):
    id: str
    node_id: str
    kind: Literal["turn", "tool", "wait", "permission_wait"]
    label: str
    start_ms: int
    end_ms: int                     # equals snapshot generated_at_ms if still running
    is_running: bool = False
    status: Literal["ok", "running", "error", "blocked"] = "ok"
    tokens_prompt: Optional[int] = None
    tokens_output: Optional[int] = None
    cache_hit_pct: Optional[float] = None
    cost_usd: Optional[float] = None
    detail_ref: Optional[str] = None

class TimelineMessage(BaseModel):
    id: str
    from_node_id: str
    to_node_id: str
    kind: Literal[
        "task_spawn", "task_resume", "task_return",
        "peer_start", "peer_send", "peer_report", "peer_stop",
        "subagent_message"
    ]
    timestamp_ms: int
    summary: str                    # <= 120 chars for hover/label
    detail_ref: Optional[str] = None

class TimelineMarker(BaseModel):
    id: str
    node_id: str
    kind: Literal["dcp_prune", "dcp_compress", "compaction", "cache_miss", "overtime", "error"]
    timestamp_ms: int
    label: str
    severity: Literal["info", "warn", "critical"] = "info"
    detail_ref: Optional[str] = None

class SessionGraphSnapshot(BaseModel):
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
    alerts: list[BottleneckAlert] = []
    nodes: list[AgentNode]
    edges: list[CommEdge]
    spans: list[TimelineSpan]
    messages: list[TimelineMessage]
    markers: list[TimelineMarker]
```

---

## 5. Look & Feel and Interaction Design

### Visual Direction
- **Dark-first Mission Control**: Deep slate background (`#0b0f17`), elevated panels (`#111827`), subtle 1px hairlines (`#1f2937`), high-contrast monospace numerals (`tabular-nums`) for tokens, costs, and timestamps.
- **Semantic Color System**:
  - **Backend identity**: Blue accent (`#3b82f6`) for OpenCode nodes; Violet accent (`#a855f7`) for Antigravity (`agy:N`) nodes.
  - **Runtime status**: Emerald (`#10b981`, pulsing dot) `working`; Amber (`#f59e0b`) `waiting_approval` / `queued`; Cyan (`#06b6d4`) `waiting_coordinator`; Slate (`#64748b`) `idle` / `stopped`; Rose (`#f43f5e`) `error` / `overtime`.
  - **Markers**: Teal diamond (`dcp_prune` / `dcp_compress`), Amber triangle (`compaction` / `cache_miss`), Rose flag (`error` / `overtime`).

### Layout (Split-Pane + Collapsible Inspector)

```
┌─────────────────────────────────────────────────────────────────────────┐
│ Top Bar (48px): [Session Picker ▼] [● LIVE]  Active: 3 | $4.12 | 96.2% │
│                 [⚠ 1 Alert]   [◀ ▶ 1x 5x | Jump to Live]               │
├───────────────────────────────────────────────────┬─────────────────────┤
│                                                   │                     │
│  Upper Pane (~45% height, draggable splitter)     │  Collapsible        │
│  TOPOLOGY CANVAS (@xyflow/react + Dagre)          │  INSPECTOR DRAWER   │
│  • Root -> Subagents / OC Peers / AGY Peers       │  (380px, resizable) │
│  • Rich Node Cards: status dot, model, context    │                     │
│    bar, cache %, cost, active tool chip           │  Tabs:              │
│  • Animated directional edges for active flows    │  • Overview         │
│                                                   │  • Brief / Messages │
├───────────────────────────────────────────────────┤  • Tools            │
│                                                   │  • Telemetry        │
│  Lower Pane (~55% height)                         │                     │
│  SWIMLANE TIMELINE (Custom SVG + Sticky Lanes)    │  (Loads full text   │
│  • Tree-ordered collapsible lanes                 │   lazily via        │
│  • Zoomable time axis + Gantt turn/tool/wait bars │   /detail/{ref})    │
│  • Cross-lane curved message arrows               │                     │
│  • DCP / compaction / cache-miss markers          │                     │
│  • Draggable vertical Playhead Scrubber           │                     │
└───────────────────────────────────────────────────┴─────────────────────┘
```

### Core Synchronized Interactions
1. **Cross-Pane Selection**: Clicking a node in the Topology Canvas highlights its lane in the Timeline and opens its Overview in the Inspector; clicking a lane, span, arrow, or marker highlights the corresponding node(s)/edge in the Topology Canvas and opens the Inspector.
2. **Time-Scrubber Replay (Client-Side Deterministic Projection)**:
   - In **Live** mode, the playhead pins to `end_ms` (auto-follows new SSE snapshots).
   - Dragging the playhead to any timestamp `t` switches to **Replay** mode:
     - Topology node statuses, active tool chips, and glowing edges dynamically reflect the state at time `t` (derived from `spans` and `messages` overlapping `t`).
     - Nodes not yet spawned at `t` appear dimmed/hidden (toggleable).
     - Play/Pause button replays at `1x`, `5x`, `20x`, or `60x` speed; **"Jump to Live"** snaps back to live auto-follow.
3. **Bottleneck Alert Strip**: Clicking an alert pill (e.g., `agy:1 waiting_approval`, `runner context 88%`, `cache miss on turn 14`) immediately focuses that node/timestamp in both panes.
4. **Filter Toggles**: Quick chips to toggle tool-level sub-bars, message arrows, or sidecar/idle lanes when inspecting dense sessions.

---

## 6. CLI & Backend HTTP / SSE Contract

### CLI (`ocmonitor/cli.py`)
```bash
ocmonitor web [OPTIONS]
  --port INTEGER        Port to bind (default: 8765)
  --host TEXT           Host to bind (default: 127.0.0.1)
  --session TEXT        Initial root session ID to open (optional)
  --poll-ms INTEGER     Live polling interval in ms (default: 750, min: 250)
  --no-open             Do not auto-open browser tab
  --db PATH             Override opencode.db path
  --peers-dir PATH      Override ~/.local/share/opencode/agent-pair dir
  --agy-brain-dir PATH  Override ~/.gemini/antigravity/brain dir
```

### REST & SSE Endpoints
| Endpoint | Purpose |
|---|---|
| `GET /api/health` | Returns `{ status: "ok", db_found: bool, peers_state_found: bool, version: str }` |
| `GET /api/workflows?limit=30&q=...` | Lists recent + live root workflows (`list[WorkflowListItem]`), sorted live-first then `updated_at_ms desc` |
| `GET /api/sessions/{root_id}/snapshot` | Returns full `SessionGraphSnapshot` for a root session (live or historical) |
| `GET /api/sessions/{root_id}/stream` | `text/event-stream` SSE endpoint: emits `event: snapshot` immediately, then `event: update` whenever snapshot content hash changes, plus `event: heartbeat` every 15s |
| `GET /api/sessions/{root_id}/detail/{detail_ref}` | Lazy detail lookup returning full prompt/brief, message body, tool input/output (truncated safely at 64KB), and per-turn token/cost breakdown |
| `GET /*` | Serves `ocmonitor/web/static/index.html` and static assets |

---

## 7. Phased Implementation Plan

Each phase ends with focused automated tests and a runnable milestone:

### Phase 1 — Backend Graph Engine, API & CLI
- Add optional `[web]` dependency group (`fastapi`, `uvicorn`) to `pyproject.toml`.
- Implement `ocmonitor/web/models.py`, `ocmonitor/web/graph_builder.py` (SQLite tree + `peer_*` correlation + `peers-state.json` + `agy` `transcript.jsonl` parser), `ocmonitor/web/poller.py`, `ocmonitor/web/app.py`, and `ocmonitor web` CLI command.
- Unit + integration tests using synthetic fixture SQLite DB, `peers-state.json`, and `transcript.jsonl` covering: nested subagents, OC peers, `agy:N` peers + `agy` subagents, DCP/cache-miss markers, secret redaction, and SSE streaming.

### Phase 2 — Frontend Shell, Topology Canvas & Swimlane Timeline
- Scaffold `frontend/` (React + TS + Vite + Tailwind + `@xyflow/react` + `@dagrejs/dagre`) building into `ocmonitor/web/static/`.
- Implement Top Bar (Session Picker, KPIs, Live badge), resizable Split Pane, Topology Canvas (custom node cards + Dagre layout + animated edges), and Swimlane Timeline (sticky tree lanes, zoomable axis, Gantt bars, cross-lane arrows, event markers).
- Wire live SSE client with automatic reconnect and clean state updates.

### Phase 3 — Time-Scrubber Replay, Inspector Drawer & Bottleneck Alerts
- Implement deterministic client-side replay projection at playhead `t` (Play/Pause, speed selector, Jump to Live).
- Implement collapsible Inspector Drawer with lazy `/detail/{ref}` fetching (Overview, Brief/Messages, Tools, Telemetry tabs).
- Implement Bottleneck Alert strip + jump-to-node/timestamp, lane filtering, and visual polish.

### Phase 4 — Real-Session Verification & Packaging
- Verify against real historical and live sessions (root + subagents + OC peers + `agy:N` peers) in Chrome.
- Performance test on large sessions (500+ timeline spans) to ensure smooth 60fps pan/zoom/scrub.
- Update `README.md` / `ocmonitor web --help` and confirm `ocmonitor web` runs cleanly from the Python venv without Node/Bun.
