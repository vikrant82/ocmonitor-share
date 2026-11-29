"""Live monitoring service for OpenCode Monitor."""

import os
import json
import re
import select
import sys
import time
from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, Literal, Optional, Sequence, Set, Tuple, cast

from rich.console import Console
from rich.console import Group
from rich.layout import Layout
from rich.live import Live
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from ..config import ModelPricing, PathsConfig
from ..models.session import InteractionFile, SessionData, TokenUsage
from ..models.tool_usage import ModelToolUsage, ToolUsageStats
from ..models.workflow import SessionWorkflow
from ..ui.dashboard import DashboardUI
from ..ui.tables import TableFormatter
from ..ui.theme import get_theme
from ..utils.data_loader import DataLoader
from ..utils.file_utils import FileProcessor, SessionMetadataCache
from ..utils.sqlite_utils import _ORIG_SQLITE_PROCESSOR_METHODS, SQLiteProcessor
from ..utils.time_utils import compute_p50_output_rate
from .session_grouper import SessionGrouper


class NoWorkflowsError(Exception):
    """Raised when no workflows are available for selection."""


_OPENAI_REASONING_RE = re.compile(r"(?:^|[/_.-])o[134](?:$|[/_.-])")


def estimate_cache_ttl_seconds(
    provider_id: Optional[str],
    model_id: Optional[str],
    variant: Optional[str] = None,
) -> int:
    """Return empirical prompt-cache TTL in seconds for a provider/model/variant tuple.

    Invariants, Threading & Error Behavior:
        - Pure deterministic lookup over normalized strings; thread-safe and never raises.
        - Returns ``180`` for ``neon``, ``240``/``180`` for ``carbon`` (high vs non-high),
          ``600``/``300`` for ``hydrogen`` (high vs non-high), ``120`` for ``github-copilot``
          paired with ``gemini``, ``1800`` for OpenAI ``gpt``/``o1``/``o3``/``o4`` families,
          and ``300`` for ``claude``/``anthropic``/``argon`` or unknown models.
    """
    prov = (provider_id or "").strip().lower()
    mod = (model_id or "").strip().lower()
    var = (variant or "").strip().lower()
    combined = f"{prov}/{mod}" if prov else mod
    is_high = var == "high" or "high" in mod

    if "neon" in mod:
        return 180
    if "carbon" in mod:
        return 240 if is_high else 180
    if "hydrogen" in mod:
        return 600 if is_high else 300
    if "github-copilot" in combined and "gemini" in mod:
        return 120
    if "gpt" in mod or _OPENAI_REASONING_RE.search(mod) is not None:
        return 1800
    if "claude" in mod or "anthropic" in combined or "argon" in mod:
        return 300
    return 300


def fmt_short_gap(gap_s: float) -> str:
    """Format a non-negative gap in seconds compactly (``8s``, ``4m39s``, ``1h05m``).

    Invariants, Threading & Error Behavior:
        - Clamps negative inputs to ``0s`` and rounds to nearest whole second.
        - Pure function with no shared state; safe across threads and never raises
          on finite numeric inputs.
    """
    secs = max(0, int(round(gap_s)))
    if secs < 60:
        return f"{secs}s"
    mins, rem = divmod(secs, 60)
    if mins < 60:
        return f"{mins}m{rem:02d}s" if rem else f"{mins}m"
    hours, rem_m = divmod(mins, 60)
    return f"{hours}h{rem_m:02d}m" if rem_m else f"{hours}h"


class WorkflowWrapper:
    """Wrapper for SQLite workflow data that mimics SessionWorkflow interface."""

    def __init__(
        self, workflow_dict: Dict[str, Any], pricing_data: Dict[str, ModelPricing]
    ):
        """Initialize workflow wrapper from SQLite workflow dictionary data."""
        self.main_session: SessionData = workflow_dict["main_session"]
        self.sub_agents: List[SessionData] = workflow_dict["sub_agents"]
        self.all_sessions: List[SessionData] = workflow_dict["all_sessions"]
        self.project_name: str = workflow_dict["project_name"]
        self.display_title: str = workflow_dict["display_title"]
        self.session_count: int = workflow_dict["session_count"]
        self.sub_agent_count: int = workflow_dict["sub_agent_count"]
        self.has_sub_agents: bool = workflow_dict["has_sub_agents"]
        self.workflow_id: str = workflow_dict["workflow_id"]
        self._pricing_data = pricing_data

        # Calculate total tokens across all sessions
        self.total_tokens = TokenUsage()
        for session in self.all_sessions:
            tokens = session.total_tokens
            self.total_tokens.input += tokens.input
            self.total_tokens.output += tokens.output
            self.total_tokens.reasoning += tokens.reasoning
            self.total_tokens.cache_write += tokens.cache_write
            self.total_tokens.cache_read += tokens.cache_read

        # Calculate time properties across all sessions
        start_times = []
        end_times = []
        for session in self.all_sessions:
            if session.start_time:
                start_times.append(session.start_time)
            if session.end_time:
                end_times.append(session.end_time)

        self.start_time: Optional[datetime] = min(start_times) if start_times else None
        self.end_time: Optional[datetime] = max(end_times) if end_times else None

        # Calculate duration
        if self.start_time and self.end_time:
            self.duration_ms: Optional[int] = int(
                (self.end_time - self.start_time).total_seconds() * 1000
            )
            self.duration_hours: float = self.duration_ms / (1000 * 60 * 60)
            self.duration_percentage: float = min(
                100.0, (self.duration_hours / 5.0) * 100
            )
        else:
            self.duration_ms = None
            self.duration_hours = 0.0
            self.duration_percentage = 0.0

    def calculate_total_cost(
        self, pricing_data: Optional[Dict[str, ModelPricing]] = None
    ) -> Decimal:
        """Calculate total cost across all sessions in workflow."""
        pricing = pricing_data or self._pricing_data
        total = Decimal("0.0")
        for session in self.all_sessions:
            total += session.calculate_total_cost(pricing)
        return total


class LiveMonitor:
    """Service for live monitoring of OpenCode sessions."""

    RECENT_TURN_LIMIT = 500
    RECENT_TURN_PAGE_SIZE = 50
    # Single-key Recent Turns agent filters: key -> (filter label, accepted case-insensitive
    # agent-name aliases, footer legend text). Keys must not collide with n/p/q (navigation),
    # R (refresh) or digits; a shifted letter (L, P) is used where the first letter is taken.
    RECENT_TURN_AGENT_FILTERS: Dict[str, Tuple[str, FrozenSet[str], str]] = {
        "b": (
            "build",
            frozenset({"build", "build_oc_peers", "build_oc_v2", "build_peer"}),
            "build/build_oc_peers/build_oc_v2/build_peer",
        ),
        "k": ("keepalive", frozenset({"keepalive"}), "keepalive"),
        "d": ("dcp", frozenset({"dcp", "luna"}), "dcp"),
        "x": ("bash-executor", frozenset({"bash-executor"}), "bash-executor"),
        "l": ("lite-worker", frozenset({"lite-worker", "liteworker"}), "lite-worker"),
        "L": ("lite-reviewer", frozenset({"lite-reviewer", "litereviewer"}), "lite-reviewer"),
        "r": ("reviewer", frozenset({"reviewer"}), "reviewer"),
        "e": ("explore", frozenset({"explore", "explorer"}), "explore"),
        "i": ("implementer", frozenset({"implementer"}), "implementer"),
        "o": ("oracle", frozenset({"oracle"}), "oracle"),
        "P": ("plan", frozenset({"plan"}), "plan"),
    }

    def __init__(
        self,
        pricing_data: Dict[str, ModelPricing],
        console: Optional[Console] = None,
        paths_config: Optional[PathsConfig] = None,
        currency_converter=None,
        init_from_db: bool = True,
    ):
        """Initialize live monitor.

        Args:
            pricing_data: Model pricing information
            console: Rich console for output
            paths_config: Path configuration for resolving default storage paths
            init_from_db: Whether to initialize active workflows from database
        """
        self.pricing_data = pricing_data
        self.console = console or Console()
        self.paths_config = paths_config
        self.currency_converter = currency_converter
        self.dashboard_ui = DashboardUI(console, currency_converter)
        self.session_grouper = SessionGrouper()
        self.data_loader = DataLoader()
        self._active_workflows: Dict[str, Any] = {}
        self._displayed_workflow_id: Optional[str] = None
        self.prev_tracked: set = set()
        self._stdin_fd: Optional[int] = None
        self._stdin_termios_state: Optional[Any] = None
        self._input_buffer: str = ""
        self._live_status_line: Optional[str] = None
        self._turn_part_cache: Dict[str, List[Any]] = {}
        self._turn_user_cache: Dict[str, str] = {}
        self._turn_trigger_cache: Dict[str, Optional[str]] = {}
        self._turn_cache_diagnostics: Dict[Any, Dict[str, Any]] = {}
        self._completed_turn_count_cache: Dict[Any, Optional[Dict[str, int]]] = {}
        self._input_count_cache: Dict[Any, Optional[Dict[str, Any]]] = {}
        self._sqlite_tool_stats_cache: Dict[
            Any, Tuple[List[ToolUsageStats], List[ModelToolUsage]]
        ] = {}
        if init_from_db:
            self._initialize_active_workflows()

    def _initialize_active_workflows(self):
        """Initialize lightweight active-workflow tracking without reading history."""
        db_path = SQLiteProcessor.find_database_path()
        if db_path:
            db_path = Path(db_path)
            for workflow in SQLiteProcessor.list_active_workflow_metadata(db_path):
                workflow_id = workflow["workflow_id"]
                self._active_workflows[workflow_id] = workflow
            if self._active_workflows:
                most_recent = max(
                    self._active_workflows.values(),
                    key=lambda workflow: workflow.get("last_activity_ts") or 0,
                )
                self._displayed_workflow_id = most_recent["workflow_id"]

    def _get_tracked_workflow_ids(self) -> Set[str]:
        """Return set of tracked workflow IDs (for testing)."""
        return set(self._active_workflows.keys())

    def _get_displayed_workflow(self) -> Optional[Dict[str, Any]]:
        """Return the currently displayed workflow (for testing)."""
        if self._displayed_workflow_id:
            return self._active_workflows.get(self._displayed_workflow_id)
        return None

    def _refresh_active_workflows(self, db_path: str):
        """Refresh active workflows from database (for testing)."""
        workflows = SQLiteProcessor.get_all_active_workflows(Path(db_path))
        current_ids = set(self._active_workflows.keys())
        new_ids = {wf["workflow_id"] for wf in workflows}
        ended_ids = current_ids - new_ids
        for ended_id in ended_ids:
            if ended_id in self._active_workflows:
                del self._active_workflows[ended_id]
        for wf in workflows:
            self._active_workflows[wf["workflow_id"]] = wf
        if self._active_workflows:
            most_recent = self._select_most_recent_workflow(
                list(self._active_workflows.values())
            )
            if self._displayed_workflow_id != most_recent["workflow_id"]:
                self._displayed_workflow_id = most_recent["workflow_id"]
                self.prev_tracked = set()
            else:
                self.prev_tracked = set(
                    s.session_id for s in most_recent["all_sessions"]
                )
        else:
            self._displayed_workflow_id = None
        self.data_loader = DataLoader()

    def _lookup_pricing_for_file(
        self, interaction_file: InteractionFile
    ) -> Optional[ModelPricing]:
        """Lookup pricing for an interaction using provider-aware fallback chain."""
        pricing = FileProcessor.lookup_pricing(
            self.pricing_data,
            model_id=interaction_file.model_id,
            provider_id=interaction_file.provider_id,
        )
        return cast(Optional[ModelPricing], pricing)

    def _get_file_active_workflows(
        self,
        base_path: str,
        allow_fallback: bool = True,
        selected_session_id: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> List[SessionWorkflow]:
        """Discover and hydrate only the requested file workflow.

        Args:
            base_path: Path to session directories.
            allow_fallback: Whether to include recent historical workflows.
            selected_session_id: Optional workflow ID to pin.
            limit: Maximum number of workflows to return. Defaults to 5.
        """
        metadata = self._get_file_workflow_metadata(base_path, allow_fallback, limit)
        selected = next(
            (w for w in metadata if selected_session_id and
             (w.workflow_id == selected_session_id or any(
                 s.session_id == selected_session_id for s in w.all_sessions
             ))),
            None,
        ) if selected_session_id else next(
            (w for w in metadata if w.end_time is None),
            metadata[0] if metadata else None,
        )
        if selected is None and selected_session_id:
            expanded = self._get_file_workflow_metadata(base_path, True, None)
            selected = next(
                (w for w in expanded if w.workflow_id == selected_session_id or any(
                    s.session_id == selected_session_id for s in w.all_sessions
                )), None
            )
        if selected is None:
            return []
        workflow = self._hydrate_file_metadata_workflow(base_path, selected)
        return [workflow] if workflow else []

    def _get_file_workflow_metadata(
        self,
        base_path: str,
        allow_fallback: bool = True,
        limit: Optional[int] = None,
        exclude: Sequence[str] = (),
        exclude_eval: bool = False,
    ):
        """Return sorted metadata-only file workflow candidates for pickers."""
        has_filters = bool(exclude_eval or any(t.strip() for t in exclude))
        if has_filters:
            sessions_limit = max((limit or 5) * 50, 1000)
        else:
            sessions_limit = (limit * 10) if limit is not None else 50
        sessions = FileProcessor.discover_session_metadata(
            base_path, limit=sessions_limit
        )
        workflows = self.session_grouper.group_session_metadata(sessions)
        active = [workflow for workflow in workflows if workflow.end_time is None]
        if allow_fallback:
            seen = {workflow.workflow_id for workflow in active}
            active.extend(
                workflow for workflow in workflows
                if workflow.workflow_id not in seen
            )
        if has_filters:
            active = [
                wf
                for wf in active
                if not SQLiteProcessor._matches_workflow_exclusion(
                    getattr(wf, "display_title", None),
                    getattr(wf, "project_name", None),
                    exclude=exclude,
                    exclude_eval=exclude_eval,
                )
            ]
        return sorted(
            active[:limit] if limit is not None and limit > 0 else active[:5],
            key=lambda workflow: workflow.last_activity_ts,
            reverse=True,
        )

    def _hydrate_file_metadata_workflow(self, base_path: str, metadata: Any):
        """Hydrate only the member sessions represented by one metadata workflow."""
        sessions = FileProcessor.load_sessions_by_id(
            base_path, [session.session_id for session in metadata.all_sessions]
        )
        workflows = self.session_grouper.group_sessions(sessions)
        return next(
            (workflow for workflow in workflows if workflow.workflow_id == metadata.workflow_id),
            None,
        )

    def _hydrate_sqlite_metadata_workflow(
        self, metadata: Dict[str, Any], db_path: Optional[Path] = None
    ) -> Optional[Dict[str, Any]]:
        """Hydrate only the selected SQLite workflow metadata and its members."""
        return SQLiteProcessor.load_workflow_from_metadata(metadata, db_path)

    def _refresh_sqlite_workflow_metadata(
        self, metadata: Dict[str, Any], db_path: Path
    ) -> Optional[Dict[str, Any]]:
        """Refresh metadata for only the selected root or orphan group.

        Orphans have synthetic parent IDs, so resolve them through their current
        child main-session ID; this returns only that orphan group's metadata.
        Return None if the fixed selection disappeared; callers must not hydrate
        the prior snapshot and present stale session totals as current.
        """
        lookup_id = (
            metadata.get("main_session_id")
            if metadata.get("is_orphan")
            else metadata.get("workflow_id")
        )
        refreshed = (
            SQLiteProcessor.get_workflow_metadata_by_id(lookup_id, db_path)
            if lookup_id else None
        )
        return refreshed

    @staticmethod
    def _db_file_stat_signature(db_path: Optional[Path]) -> Optional[Tuple[Any, ...]]:
        """Return DB + WAL + SHM stat/header signature for non-empty SQLite files."""
        if db_path is None:
            return None
        db_file = Path(db_path)
        try:
            st = db_file.stat()
        except OSError:
            return None
        if st.st_size <= 0:
            return None
        db_change_bytes = b""
        try:
            with db_file.open("rb") as fh:
                hdr = fh.read(28)
                if len(hdr) >= 28:
                    db_change_bytes = hdr[24:28]
        except OSError:
            pass
        wal_mtime = 0
        wal_size = 0
        try:
            wal_st = Path(f"{db_file}-wal").stat()
            wal_mtime = wal_st.st_mtime_ns
            wal_size = wal_st.st_size
        except OSError:
            pass
        shm_hdr_bytes = b""
        try:
            with Path(f"{db_file}-shm").open("rb") as shm_fh:
                shm_hdr = shm_fh.read(20)
                if len(shm_hdr) >= 20:
                    shm_hdr_bytes = shm_hdr[12:20]
        except OSError:
            pass
        return (
            str(db_file),
            st.st_mtime_ns,
            st.st_size,
            db_change_bytes,
            wal_mtime,
            wal_size,
            shm_hdr_bytes,
        )

    def _get_completed_turn_counts(self, workflow: Any, sqlite_mode: bool) -> Optional[Dict[str, int]]:
        """Resolve completed-turn aggregates, reusing unchanged SQLite snapshots across ticks."""
        if not sqlite_mode:
            return None
        sessions = self._get_workflow_sessions(workflow)
        session_ids = tuple(session.session_id for session in sessions)
        db_path = self._resolve_turn_db_path()
        fn_ref = getattr(
            SQLiteProcessor.get_completed_turn_counts,
            "__func__",
            SQLiteProcessor.get_completed_turn_counts,
        )
        is_unpatched = fn_ref is _ORIG_SQLITE_PROCESSOR_METHODS.get(
            "get_completed_turn_counts"
        )
        db_sig = self._db_file_stat_signature(db_path) if is_unpatched else None
        key = (
            ("db", db_sig, session_ids, fn_ref)
            if db_sig is not None
            else ("obj", id(workflow), session_ids, fn_ref)
        )
        if key not in self._completed_turn_count_cache:
            self._completed_turn_count_cache.clear()
            self._completed_turn_count_cache[key] = SQLiteProcessor.get_completed_turn_counts(
                list(session_ids), Path(db_path) if db_path else None
            )
        return self._completed_turn_count_cache[key]

    def _get_input_counts(
        self, workflow: Any, sqlite_mode: bool
    ) -> Optional[Dict[str, Any]]:
        """Resolve approximate input counts through their independent SQLite path.

        Workflow IDs let SQLite enumerate the root and direct children independently
        of token-bearing hydration. File mode and older processors report unavailable;
        these estimates do not share the completed-turn cache or data.
        """
        if not sqlite_mode:
            return None
        get_input_counts = cast(
            Optional[Callable[[List[str], Optional[Path]], Optional[Dict[str, Any]]]],
            getattr(SQLiteProcessor, "get_input_counts", None),
        )
        if not callable(get_input_counts):
            return None
        sessions = self._get_workflow_sessions(workflow)
        session_ids = tuple(session.session_id for session in sessions)
        workflow_id = (
            workflow.get("workflow_id")
            if isinstance(workflow, dict)
            else getattr(workflow, "workflow_id", None)
        )
        db_path = self._resolve_turn_db_path()
        wf_fn = getattr(SQLiteProcessor, "get_workflow_input_counts", None)
        wf_fn_ref = getattr(wf_fn, "__func__", wf_fn)
        in_fn_ref = getattr(get_input_counts, "__func__", get_input_counts)
        is_unpatched = (
            wf_fn_ref is _ORIG_SQLITE_PROCESSOR_METHODS.get("get_workflow_input_counts")
            and in_fn_ref is _ORIG_SQLITE_PROCESSOR_METHODS.get("get_input_counts")
        )
        db_sig = self._db_file_stat_signature(db_path) if is_unpatched else None
        fn_sig = (wf_fn_ref, in_fn_ref)
        key = (
            ("db", db_sig, workflow_id, session_ids, fn_sig)
            if db_sig is not None
            else ("obj", id(workflow), workflow_id, session_ids, fn_sig)
        )
        if key not in self._input_count_cache:
            self._input_count_cache.clear()
            path = Path(db_path) if db_path else None
            if workflow_id:
                get_workflow_input_counts = cast(
                    Optional[
                        Callable[
                            [str, Optional[Path]], Optional[Dict[str, Any]]
                        ]
                    ],
                    wf_fn,
                )
                self._input_count_cache[key] = (
                    get_workflow_input_counts(workflow_id, path)
                    if callable(get_workflow_input_counts)
                    else None
                )
            else:
                self._input_count_cache[key] = get_input_counts(
                    list(session_ids), path
                )
        return self._input_count_cache[key]

    def _completed_turn_summary(self, counts: Optional[Dict[str, int]]) -> Text:
        """Render the count summary using the dashboard's None/empty semantics."""
        return Text.from_markup(self.dashboard_ui._format_completed_turn_summary(counts))

    def _get_sqlite_active_workflows(
        self,
        allow_fallback: bool = True,
        selected_session_id: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Discover and hydrate only the requested SQLite workflow.

        Args:
            allow_fallback: Whether to include recent historical workflows.
            selected_session_id: Optional workflow ID to pin.
            limit: Maximum number of workflows to return. Defaults to 5.
        """
        db_path = SQLiteProcessor.find_database_path()
        if not db_path:
            return []

        metadata = self._get_sqlite_workflow_metadata(
            db_path, allow_fallback=allow_fallback, limit=limit
        )
        selected = next(
            (item for item in metadata if selected_session_id and
             (item["workflow_id"] == selected_session_id or
              selected_session_id in item.get("member_session_ids", []))),
            None,
        ) if selected_session_id else next(
            (item for item in metadata if item.get("active")),
            metadata[0] if metadata else None,
        )
        if selected is None and selected_session_id:
            selected = SQLiteProcessor.get_workflow_metadata_by_id(
                selected_session_id, db_path
            )
        if not selected:
            return []
        workflow = self._hydrate_sqlite_metadata_workflow(selected, db_path)
        return [workflow] if workflow else []

    def _get_sqlite_workflow_metadata(
        self,
        db_path: Optional[Path] = None,
        allow_fallback: bool = True,
        limit: Optional[int] = None,
        exclude: Sequence[str] = (),
        exclude_eval: bool = False,
    ) -> List[Dict[str, Any]]:
        """Return metadata-only SQLite candidates, ordered by parent activity."""
        db_path = db_path or SQLiteProcessor.find_database_path()
        if not db_path:
            return []
        has_filters = bool(exclude_eval or any(t.strip() for t in exclude))
        workflows = SQLiteProcessor.list_active_workflow_metadata(db_path)
        if has_filters:
            workflows = self._filter_workflow_descriptors(
                workflows, exclude=exclude, exclude_eval=exclude_eval
            )
        if allow_fallback:
            if has_filters:
                recent = SQLiteProcessor.list_recent_workflow_metadata(
                    db_path,
                    limit=limit or 5,
                    exclude=exclude,
                    exclude_eval=exclude_eval,
                )
            else:
                recent = SQLiteProcessor.list_recent_workflow_metadata(
                    db_path, limit=limit or 5
                )
            known = {item["workflow_id"] for item in workflows}
            workflows.extend(item for item in recent if item["workflow_id"] not in known)
        workflows.sort(key=lambda item: item.get("last_activity_ts") or 0, reverse=True)
        return workflows[:limit] if limit is not None and limit > 0 else workflows[:5]

    def _get_latest_sqlite_activity_ts(self, workflow: Dict[str, Any]) -> float:
        """Get latest parent-session activity timestamp for SQLite workflow."""
        latest = 0.0
        main_session = workflow.get("main_session")
        if main_session:
            for f in main_session.files:
                if f.time_data and f.time_data.created:
                    latest = max(latest, f.time_data.created / 1000.0)
        if (
            latest == 0.0
            and main_session
            and isinstance(main_session.start_time, datetime)
        ):
            latest = main_session.start_time.timestamp()
        return latest

    def _get_latest_file_activity_ts(self, workflow: SessionWorkflow) -> float:
        """Get latest parent-session activity timestamp for file workflow."""
        latest = 0.0
        main = workflow.main_session
        if main:
            for f in main.files:
                if f.modification_time:
                    latest = max(latest, f.modification_time.timestamp())
        return latest

    def _workflow_matches_selected_sqlite(
        self, workflow: Dict[str, Any], selected_session_id: str
    ) -> bool:
        """Check whether a SQLite workflow matches selected main/sub-agent ID."""
        if workflow.get("workflow_id") == selected_session_id:
            return True
        main_session = workflow.get("main_session")
        if main_session and main_session.session_id == selected_session_id:
            return True
        return any(
            session.session_id == selected_session_id
            for session in workflow.get("all_sessions", [])
        )

    def _workflow_matches_selected_file(
        self, workflow: SessionWorkflow, selected_session_id: str
    ) -> bool:
        """Check whether a file workflow matches selected main/sub-agent ID."""
        if workflow.workflow_id == selected_session_id:
            return True
        if workflow.main_session.session_id == selected_session_id:
            return True
        return any(
            session.session_id == selected_session_id
            for session in workflow.all_sessions
        )

    def _resolve_selected_sqlite_workflow(
        self, workflows: List[Dict[str, Any]], selected_session_id: str
    ) -> Optional[Dict[str, Any]]:
        """Resolve selected ID to an available SQLite workflow."""
        for workflow in workflows:
            if self._workflow_matches_selected_sqlite(workflow, selected_session_id):
                return workflow
        return None

    def _resolve_selected_file_workflow(
        self, workflows: List[SessionWorkflow], selected_session_id: str
    ) -> Optional[SessionWorkflow]:
        """Resolve selected ID to an available file workflow."""
        for workflow in workflows:
            if self._workflow_matches_selected_file(workflow, selected_session_id):
                return workflow
        return None

    def _format_relative_time(self, timestamp: float) -> str:
        """Format timestamp as compact relative time."""
        if timestamp <= 0:
            return "unknown"
        elapsed = max(0, int(time.time() - timestamp))
        if elapsed < 60:
            return f"{elapsed}s ago"
        if elapsed < 3600:
            return f"{elapsed // 60}m ago"
        if elapsed < 86400:
            return f"{elapsed // 3600}h ago"
        return f"{elapsed // 86400}d ago"

    @staticmethod
    def _format_compact_tokens(count: int) -> str:
        """Format token count compactly (<1k exact, 1k..999k k-suffix, >=1M M-suffix)."""
        n = max(0, int(count))
        if n < 1_000:
            return str(n)
        if n < 1_000_000:
            if n >= 100_000 or n % 1_000 == 0:
                rounded_k = int(round(n / 1_000))
                if rounded_k >= 1_000:
                    return "1M"
                return f"{rounded_k}k"
            tenths_k = round(n / 1_000, 1)
            if tenths_k >= 100.0:
                return f"{int(round(tenths_k))}k"
            return f"{tenths_k:.1f}k"
        if n % 1_000_000 == 0:
            return f"{n // 1_000_000}M"
        return f"{n / 1_000_000:.1f}M"

    def _resolve_picker_context_window(
        self, model_id: Optional[str], provider_id: Optional[str]
    ) -> int:
        """Resolve context window limit for a model/provider pair (default 200,000)."""
        pricing = FileProcessor.lookup_pricing(
            self.pricing_data,
            model_id=model_id or "unknown",
            provider_id=provider_id,
        )
        if pricing is not None and getattr(pricing, "context_window", 0) > 0:
            return int(pricing.context_window)
        return 200_000

    def _format_picker_context(
        self, context_used: Optional[int], context_window: Optional[int]
    ) -> str:
        """Format root context usage cell with <50% / 50-80% / >=80% status colors."""
        if context_used is None:
            return "-"
        limit = (
            int(context_window)
            if (context_window is not None and context_window > 0)
            else 200_000
        )
        used = max(0, int(context_used))
        pct = min(100.0, (used / limit) * 100.0) if limit > 0 else 0.0
        if pct >= 80.0:
            color = "status.error"
        elif pct >= 50.0:
            color = "status.warning"
        else:
            color = "status.success"
        label = (
            f"{self._format_compact_tokens(used)}/"
            f"{self._format_compact_tokens(limit)} ({pct:.0f}%)"
        )
        return f"[{color}]{label}[/{color}]"

    def _format_picker_cost(self, cost: Optional[Decimal]) -> str:
        """Format workflow total cost using configured currency converter."""
        if cost is None:
            return "-"
        if self.currency_converter is not None:
            return self.currency_converter.format(cost)
        return f"${cost:.2f}"

    def _summarize_hydrated_sessions(
        self,
        main_session: Optional[SessionData],
        all_sessions: List[SessionData],
        *,
        is_orphan: bool = False,
    ) -> Dict[str, Any]:
        """Compute picker summary metrics from already-hydrated ``SessionData`` objects."""
        interaction_count = sum(len(s.non_zero_token_files) for s in all_sessions)
        total_tokens = sum(s.total_tokens.total for s in all_sessions)
        total_cost = sum(
            (s.calculate_total_cost(self.pricing_data) for s in all_sessions),
            Decimal("0.0"),
        )

        def _turn_order_key(
            turn: InteractionFile, idx: int
        ) -> Tuple[float, float, float, str, int]:
            created = (
                turn.time_data.created
                if (
                    turn.time_data
                    and turn.time_data.created is not None
                    and turn.time_data.created > 0
                )
                else None
            )
            completed = (
                turn.time_data.completed
                if (
                    turn.time_data
                    and turn.time_data.completed is not None
                    and turn.time_data.completed > 0
                )
                else None
            )
            raw_data = turn.raw_data or {}
            if created is None:
                raw_created = raw_data.get("_message_time_created")
                if (
                    isinstance(raw_created, (int, float))
                    and not isinstance(raw_created, bool)
                    and raw_created > 0
                ):
                    created = int(raw_created)
            if completed is None:
                raw_updated = raw_data.get("_message_time_updated")
                if (
                    isinstance(raw_updated, (int, float))
                    and not isinstance(raw_updated, bool)
                    and raw_updated > 0
                ):
                    completed = int(raw_updated)

            file_mtime = 0.0
            file_name = ""
            file_path = getattr(turn, "file_path", None)
            if file_path is not None:
                path_str = str(file_path)
                is_virtual_sqlite = (
                    file_path.parts[:1] == ("sqlite",)
                    or "#keepalive:" in path_str
                    or "#dcp:" in path_str
                )
                if not is_virtual_sqlite:
                    file_name = file_path.name
                    try:
                        file_mtime = file_path.stat().st_mtime
                    except OSError:
                        file_mtime = 0.0

            primary = (
                float(created)
                if created is not None
                else (
                    float(completed)
                    if completed is not None
                    else float(int(file_mtime * 1000))
                )
            )
            secondary = float(completed) if completed is not None else primary
            return (primary, secondary, file_mtime, file_name, idx)

        root_turns: List[InteractionFile] = []
        if main_session is not None and not is_orphan:
            root_turns = [
                turn
                for _, turn in sorted(
                    enumerate(main_session.non_zero_token_files),
                    key=lambda pair: _turn_order_key(pair[1], pair[0]),
                )
            ]

        primary_root_turns = [
            turn
            for turn in root_turns
            if (turn.agent or "").strip().lower() not in ("keepalive", "dcp")
        ]
        effective_root_turns = primary_root_turns or root_turns

        model_id: Optional[str] = None
        for turn in reversed(effective_root_turns):
            compact_mod = FileProcessor.compact_model_id(turn.model_id, turn.provider_id)
            if compact_mod is not None:
                model_id = compact_mod
                break

        if model_id is None:
            workflow_candidates: List[
                Tuple[Tuple[float, float, float, str, int], str]
            ] = []
            sidecar_candidates: List[
                Tuple[Tuple[float, float, float, str, int], str]
            ] = []
            flat_idx = 0
            for session in all_sessions:
                for turn in session.non_zero_token_files:
                    flat_idx += 1
                    compact_mod = FileProcessor.compact_model_id(
                        turn.model_id, turn.provider_id
                    )
                    if compact_mod is not None:
                        cand_item = (_turn_order_key(turn, flat_idx), compact_mod)
                        if (turn.agent or "").strip().lower() in ("keepalive", "dcp"):
                            sidecar_candidates.append(cand_item)
                        else:
                            workflow_candidates.append(cand_item)
            effective_candidates = workflow_candidates or sidecar_candidates
            if effective_candidates:
                model_id = max(effective_candidates, key=lambda item: item[0])[1]

        context_used: Optional[int] = None
        context_window: Optional[int] = None
        if effective_root_turns:
            latest_root = effective_root_turns[-1]
            context_used = latest_root.tokens.prompt_tokens
            ctx_model_id = latest_root.model_id
            ctx_provider_id = latest_root.provider_id
            if FileProcessor.compact_model_id(ctx_model_id, ctx_provider_id) is None:
                for turn in reversed(effective_root_turns):
                    if (
                        FileProcessor.compact_model_id(
                            turn.model_id, turn.provider_id
                        )
                        is not None
                    ):
                        ctx_model_id = turn.model_id
                        ctx_provider_id = turn.provider_id
                        break
            context_window = self._resolve_picker_context_window(
                ctx_model_id, ctx_provider_id
            )

        return {
            "model_id": model_id,
            "interaction_count": interaction_count,
            "total_tokens": total_tokens,
            "total_cost": total_cost,
            "context_used": context_used,
            "context_window": context_window,
        }

    def _describe_sqlite_workflows(
        self,
        workflows: List[Dict[str, Any]],
        *,
        enrich_metrics: bool = False,
        db_path: Optional[Path] = None,
    ) -> List[Dict[str, Any]]:
        """Build human-readable descriptors for SQLite workflow selection."""
        summaries: Dict[str, Dict[str, Any]] = {}
        if enrich_metrics and workflows:
            metadata_only = [
                wf
                for wf in workflows
                if wf.get("main_session") is None and "interaction_count" not in wf
            ]
            if metadata_only:
                summaries = SQLiteProcessor.summarize_workflow_picker_metrics(
                    metadata_only,
                    db_path=db_path,
                    pricing_data=self.pricing_data,
                )

        descriptors = []
        for workflow in workflows:
            wf_id = workflow["workflow_id"]
            main_session = workflow.get("main_session")
            if isinstance(main_session, SessionData):
                all_sessions = list(workflow.get("all_sessions") or [main_session])
                is_orphan = bool(
                    workflow.get("is_orphan", False)
                    or main_session.is_sub_agent
                    or bool(main_session.parent_id)
                )
                metrics = self._summarize_hydrated_sessions(
                    main_session,
                    all_sessions,
                    is_orphan=is_orphan,
                )
            elif wf_id in summaries:
                metrics = summaries[wf_id]
            else:
                metrics = {
                    "model_id": workflow.get("model_id"),
                    "interaction_count": workflow.get("interaction_count"),
                    "total_tokens": workflow.get("total_tokens"),
                    "total_cost": workflow.get("total_cost"),
                    "context_used": workflow.get("context_used"),
                    "context_window": workflow.get("context_window"),
                }

            descriptors.append(
                {
                    "workflow_id": wf_id,
                    "display_title": workflow.get("display_title")
                    or (main_session.display_title if main_session else ""),
                    "project_name": workflow.get("project_name")
                    or (main_session.project_name if main_session else "Unknown"),
                    "session_count": workflow.get("session_count", 1),
                    "sub_agent_count": workflow.get("sub_agent_count", 0),
                    "last_activity_ts": ((workflow.get("last_activity_ts") or 0) / 1000.0)
                    if not main_session
                    else self._get_latest_sqlite_activity_ts(workflow),
                    **metrics,
                }
            )
        descriptors.sort(key=lambda d: d["last_activity_ts"], reverse=True)
        return descriptors

    def _describe_file_workflows(
        self, workflows: List[Any]
    ) -> List[Dict[str, Any]]:
        """Build human-readable descriptors for file workflow selection."""
        descriptors = []
        for workflow in workflows:
            main_session = getattr(workflow, "main_session", None)
            all_sessions = list(
                getattr(workflow, "all_sessions", None)
                or ([main_session] if main_session is not None else [])
            )
            is_orphan = bool(
                getattr(workflow, "is_orphan", False)
                or (
                    main_session is not None
                    and (
                        bool(getattr(main_session, "is_sub_agent", False))
                        or bool(getattr(main_session, "parent_id", None))
                        or self.session_grouper.agent_registry.is_sub_agent(
                            getattr(main_session, "agent", None)
                        )
                    )
                )
            )
            if isinstance(main_session, SessionData):
                metrics = self._summarize_hydrated_sessions(
                    main_session, all_sessions, is_orphan=is_orphan
                )
            elif (
                main_session is not None
                and getattr(main_session, "interaction_count", None) is not None
            ):
                interaction_count = sum(
                    (getattr(s, "interaction_count", 0) or 0) for s in all_sessions
                )
                total_tokens = sum(
                    (getattr(s, "total_tokens", 0) or 0) for s in all_sessions
                )
                total_cost = sum(
                    (
                        s.calculate_cost(self.pricing_data)
                        for s in all_sessions
                        if hasattr(s, "calculate_cost")
                    ),
                    Decimal("0.0"),
                )
                model_id = (
                    None
                    if is_orphan
                    else getattr(main_session, "latest_model_id", None)
                )
                if model_id is None:
                    known_sessions = [
                        s
                        for s in all_sessions
                        if getattr(s, "latest_model_id", None) is not None
                    ]
                    if known_sessions:
                        latest_session = max(
                            known_sessions,
                            key=lambda s: getattr(s, "latest_model_ts", 0.0),
                        )
                        model_id = getattr(latest_session, "latest_model_id", None)

                context_used: Optional[int] = None
                context_window: Optional[int] = None
                if (
                    not is_orphan
                    and (getattr(main_session, "interaction_count", 0) or 0) > 0
                    and getattr(main_session, "latest_prompt_tokens", None) is not None
                ):
                    context_used = getattr(main_session, "latest_prompt_tokens")
                    context_window = self._resolve_picker_context_window(
                        getattr(main_session, "latest_turn_model_id", None),
                        getattr(main_session, "latest_turn_provider_id", None),
                    )
                metrics = {
                    "model_id": model_id,
                    "interaction_count": interaction_count,
                    "total_tokens": total_tokens,
                    "total_cost": total_cost,
                    "context_used": context_used,
                    "context_window": context_window,
                }
            else:
                metrics = {
                    "model_id": None,
                    "interaction_count": None,
                    "total_tokens": None,
                    "total_cost": None,
                    "context_used": None,
                    "context_window": None,
                }

            descriptors.append(
                {
                    "workflow_id": workflow.workflow_id,
                    "display_title": workflow.display_title,
                    "project_name": workflow.project_name,
                    "session_count": workflow.session_count,
                    "sub_agent_count": workflow.sub_agent_count,
                    "last_activity_ts": getattr(workflow, "last_activity_ts", None)
                    or self._get_latest_file_activity_ts(workflow),
                    **metrics,
                }
            )
        descriptors.sort(key=lambda d: d["last_activity_ts"], reverse=True)
        return descriptors

    def _build_workflow_picker_table(
        self,
        descriptors: List[Dict[str, Any]],
        title: str,
        *,
        cursor_index: Optional[int] = None,
        active_workflow_id: Optional[str] = None,
        footer_hint: Optional[str] = None,
        page_start: int = 0,
        max_rows: Optional[int] = None,
    ) -> Table:
        """Build Rich selection table for workflows with optional cursor highlight and viewport slicing."""
        total_count = len(descriptors)
        win_start = max(0, page_start)
        slice_descriptors = descriptors
        effective_title = title

        if cursor_index is not None and total_count > 0:
            clamped_cursor = max(0, min(cursor_index, total_count - 1))
            if max_rows is not None and max_rows > 0 and total_count > max_rows:
                half = max_rows // 2
                win_start = max(0, min(clamped_cursor - half, total_count - max_rows))
                slice_descriptors = descriptors[win_start : win_start + max_rows]
                win_end = win_start + len(slice_descriptors)
                effective_title = (
                    f"{title} [row {clamped_cursor + 1}/{total_count}, showing {win_start + 1}-{win_end}]"
                )
            else:
                win_start = 0
                slice_descriptors = descriptors

        table = Table(
            title=effective_title,
            show_header=True,
            caption=footer_hint,
            caption_justify="left" if footer_hint else "center",
        )
        table.add_column("#", justify="right", style="metric.value", no_wrap=True)
        table.add_column("Session", style="table.row.main")
        table.add_column("Project", style="dashboard.project")
        table.add_column("Model", style="table.row.model")
        table.add_column("Workflow", style="dashboard.info", no_wrap=True)
        table.add_column("Interactions", justify="right", style="metric.value", no_wrap=True)
        table.add_column("Tokens", justify="right", style="table.row.tokens", no_wrap=True)
        table.add_column("Context", justify="right", no_wrap=True)
        table.add_column("Cost", justify="right", style="table.row.cost", no_wrap=True)
        table.add_column("Last Activity", style="table.row.time", no_wrap=True)
        table.add_column("ID", style="dim", overflow="fold")

        for offset, descriptor in enumerate(slice_descriptors):
            abs_idx = win_start + offset
            idx = abs_idx + 1
            raw_title = str(descriptor.get("display_title") or "")
            if len(raw_title) > 50:
                raw_title = raw_title[:47] + "..."
            raw_project = str(descriptor.get("project_name") or "Unknown")
            raw_model = descriptor.get("model_id")
            compact_model = FileProcessor.compact_model_id(raw_model) if raw_model else None
            if compact_model and len(compact_model) > 30:
                compact_model = compact_model[:27] + "..."

            sub_count = int(descriptor.get("sub_agent_count", 0) or 0)
            workflow_size = f"1+{sub_count} sub" if sub_count > 0 else "1 main"

            interactions_val = descriptor.get("interaction_count")
            interactions_text = (
                f"{int(interactions_val):,}" if interactions_val is not None else "-"
            )

            tokens_val = descriptor.get("total_tokens")
            tokens_text = (
                self._format_compact_tokens(int(tokens_val))
                if tokens_val is not None
                else "-"
            )

            context_text = self._format_picker_context(
                descriptor.get("context_used"),
                descriptor.get("context_window"),
            )
            cost_text = self._format_picker_cost(descriptor.get("total_cost"))
            last_activity_ts = float(descriptor.get("last_activity_ts") or 0.0)
            wf_id_str = str(descriptor.get("workflow_id") or "")

            row_style = ""
            if cursor_index is None:
                index_cell = str(idx)
            else:
                is_selected = abs_idx == cursor_index
                is_active = bool(active_workflow_id and wf_id_str == active_workflow_id)
                if is_selected and is_active:
                    index_cell = f"▸*{idx}"
                elif is_selected:
                    index_cell = f"▸ {idx}"
                elif is_active:
                    index_cell = f"* {idx}"
                else:
                    index_cell = f"  {idx}"
                if is_selected:
                    row_style = "reverse"
                elif is_active:
                    row_style = "bold"

            table.add_row(
                index_cell,
                escape(raw_title),
                escape(raw_project),
                escape(compact_model) if compact_model else "-",
                workflow_size,
                interactions_text,
                tokens_text,
                context_text,
                escape(cost_text),
                self._format_relative_time(last_activity_ts),
                escape(wf_id_str),
                style=row_style,
            )

        return table

    def _print_workflow_picker_table(
        self, descriptors: List[Dict[str, Any]], title: str
    ) -> None:
        """Render selection table for workflows with compact metric summaries."""
        table = self._build_workflow_picker_table(descriptors, title)

        restore_width = False
        prev_width = getattr(self.console, "_width", None)
        console_env = getattr(self.console, "_environ", os.environ)
        columns_env = (
            console_env.get("COLUMNS")
            if hasattr(console_env, "get")
            else os.environ.get("COLUMNS")
        )
        if (
            isinstance(self.console, Console)
            and not self.console.is_terminal
            and prev_width is None
            and not columns_env
            and self.console.width < 200
        ):
            self.console.width = 200
            restore_width = True
        try:
            self.console.print(table)
        finally:
            if restore_width:
                self.console._width = prev_width

    def _should_use_interactive_workflow_picker(
        self, key_reader: Optional[Callable[[], Optional[str]]] = None
    ) -> bool:
        """Return True when interactive arrow-key cursor picker mode should run."""
        if key_reader is not None:
            return True
        if not sys.stdin.isatty():
            return False
        if "input" in self.console.__dict__:
            return False
        if (
            isinstance(self.console, Console)
            and getattr(type(self.console), "input", None) is not Console.input
        ):
            return False
        if "_print_workflow_picker_table" in self.__dict__:
            return False
        if getattr(type(self), "_print_workflow_picker_table", None) is not _ORIG_LIVE_MONITOR_METHODS.get(
            "_print_workflow_picker_table"
        ):
            return False
        return True

    @staticmethod
    def _read_workflow_picker_key(fd: int, timeout: float = 0.1) -> Optional[str]:
        """Read one logical key or escape sequence from cbreak/raw terminal ``fd``."""
        try:
            ready, _, _ = select.select([fd], [], [], timeout)
        except (OSError, ValueError):
            return "ESC"
        if not ready:
            return None
        try:
            raw = os.read(fd, 1)
        except OSError:
            return "ESC"
        if not raw:
            return "ESC"
        if raw == b"\x03":
            raise KeyboardInterrupt
        if raw in (b"\r", b"\n"):
            return "ENTER"
        if raw in (b"\x7f", b"\x08"):
            return "BACKSPACE"
        if raw == b"\x1b":
            try:
                esc_ready, _, _ = select.select([fd], [], [], 0.05)
            except (OSError, ValueError):
                return "ESC"
            if not esc_ready:
                return "ESC"
            try:
                b1 = os.read(fd, 1)
            except OSError:
                return "ESC"
            if not b1:
                return "ESC"
            if b1 in (b"[", b"O"):
                seq_bytes = bytearray(b1)
                for _ in range(8):
                    try:
                        more, _, _ = select.select([fd], [], [], 0.02)
                    except (OSError, ValueError):
                        break
                    if not more:
                        break
                    try:
                        nxt = os.read(fd, 1)
                    except OSError:
                        break
                    if not nxt:
                        break
                    seq_bytes.extend(nxt)
                    if 0x40 <= nxt[0] <= 0x7E:
                        break
                seq = seq_bytes.decode("latin1", errors="ignore")
                if seq.endswith("A"):
                    return "UP"
                if seq.endswith("B"):
                    return "DOWN"
                if seq == "[5~":
                    return "PGUP"
                if seq == "[6~":
                    return "PGDN"
                if seq.endswith("H") or seq in ("[1~", "[7~"):
                    return "HOME"
                if seq.endswith("F") or seq in ("[4~", "[8~"):
                    return "END"
                return None
            return "ESC"
        ch = raw.decode("utf-8", errors="ignore")
        return ch if ch else None

    @staticmethod
    def _is_eval_harness_descriptor(descriptor: Dict[str, Any]) -> bool:
        """Return True if descriptor looks like an eval-harness or numeric-project session."""
        title = str(descriptor.get("display_title") or "").lower()
        project = str(descriptor.get("project_name") or "").strip()
        project_lower = project.lower()
        return (
            "eval-harness" in title
            or "eval-harness" in project_lower
            or project.isdigit()
        )

    @classmethod
    def _filter_workflow_descriptors(
        cls,
        descriptors: List[Dict[str, Any]],
        exclude: Sequence[str] = (),
        exclude_eval: bool = False,
    ) -> List[Dict[str, Any]]:
        """Filter workflow descriptors by eval-harness status and exclusion substrings."""
        terms = [term.strip().lower() for term in exclude if term and term.strip()]
        if not exclude_eval and not terms:
            return descriptors

        filtered: List[Dict[str, Any]] = []
        for descriptor in descriptors:
            if exclude_eval and cls._is_eval_harness_descriptor(descriptor):
                continue
            title = str(descriptor.get("display_title") or "").lower()
            project = str(descriptor.get("project_name") or "").lower()
            if any(term in title or term in project for term in terms):
                continue
            filtered.append(descriptor)
        return filtered

    @staticmethod
    def _format_picker_filter_summary(
        exclude: Sequence[str], exclude_eval: bool
    ) -> str:
        """Format active picker filter tags for display."""
        tags: List[str] = []
        if exclude_eval:
            tags.append("eval-harness/numeric")
        tags.extend(f"-{term}" for term in exclude if term and term.strip())
        return ", ".join(tags)

    @staticmethod
    def _use_alternate_screen(console: Any) -> bool:
        """Return True when Rich alternate-screen buffer should be used to prevent refresh blanking."""
        return bool(isinstance(console, Console) and console.is_terminal)

    def _run_interactive_workflow_picker(
        self,
        descriptors: List[Dict[str, Any]],
        title: str,
        exclude_terms: List[str],
        seen_terms: Set[str],
        hide_eval: bool,
        *,
        refresh_descriptors: Optional[Callable[[], List[Dict[str, Any]]]] = None,
        active_workflow_id: Optional[str] = None,
        live: Optional[Live] = None,
        key_reader: Optional[Callable[[], Optional[str]]] = None,
    ) -> Optional[str]:
        """Run interactive ↑/↓ cursor + refresh workflow picker loop."""
        visible = self._filter_workflow_descriptors(
            descriptors, exclude=exclude_terms, exclude_eval=hide_eval
        )
        cursor_index = 0
        if active_workflow_id and visible:
            matched = next(
                (
                    i
                    for i, d in enumerate(visible)
                    if str(d.get("workflow_id") or "") == active_workflow_id
                ),
                None,
            )
            if matched is not None:
                cursor_index = matched

        filter_input_mode: Optional[str] = None
        numeric_buffer = ""
        status_msg = ""

        def _max_viewport_rows(target_live: Optional[Live]) -> int:
            t_console = (
                self._resolve_target_console(target_live)
                if target_live is not None
                else self.console
            )
            height = t_console.size.height if isinstance(t_console, Console) else 30
            return max(5, height - 9)

        def _build_renderable(max_rows: int) -> Any:
            filter_summary = self._format_picker_filter_summary(
                exclude_terms, hide_eval
            )
            picker_title = (
                f"{title} (showing {len(visible)}/{len(descriptors)}; hidden: {escape(filter_summary)})"
                if filter_summary
                else title
            )
            controls_line = (
                "↑/↓ or j/k move, PgUp/PgDn page, Enter select, # + Enter jump, "
                "r refresh, e toggle eval, -text exclude, c clear, q/Esc cancel"
            )
            if filter_input_mode is not None:
                state_line = (
                    f"Exclude filter: -{filter_input_mode}█  (Enter apply, Esc cancel)"
                )
            else:
                parts: List[str] = []
                if numeric_buffer:
                    parts.append(f"[Jump #: {numeric_buffer}]")
                if status_msg:
                    parts.append(status_msg)
                state_line = "  ".join(parts)
            footer = f"{controls_line}\n{state_line}" if state_line else controls_line

            if visible:
                return self._build_workflow_picker_table(
                    visible,
                    picker_title,
                    cursor_index=cursor_index,
                    active_workflow_id=active_workflow_id,
                    footer_hint=footer,
                    max_rows=max_rows,
                )
            return Panel(
                Text.from_markup(
                    f"[status.warning]All {len(descriptors)} workflows hidden by active filters "
                    f"({escape(filter_summary or 'none')}).[/status.warning]\n"
                    f"[dim]{escape(footer)}[/dim]"
                ),
                title=picker_title,
                border_style="dashboard.border",
            )

        owned_fd: Optional[int] = None
        saved_termios: Any = None
        read_fn: Callable[[], Optional[str]]
        if key_reader is not None:
            read_fn = key_reader
        elif self._stdin_fd is not None:
            active_fd = self._stdin_fd
            read_fn = lambda: self._read_workflow_picker_key(active_fd)
        else:
            try:
                import termios

                owned_fd = sys.stdin.fileno()
                saved_termios = termios.tcgetattr(owned_fd)
                cbreak_state = termios.tcgetattr(owned_fd)
                cbreak_state[3] = cbreak_state[3] & ~(termios.ECHO | termios.ICANON)
                termios.tcsetattr(owned_fd, termios.TCSANOW, cbreak_state)
                fd_local = owned_fd
                read_fn = lambda: self._read_workflow_picker_key(fd_local)
            except Exception:
                return None

        def _drive_loop(active_live: Live) -> Optional[str]:
            nonlocal descriptors, visible, cursor_index, hide_eval
            nonlocal filter_input_mode, numeric_buffer, status_msg

            t_console = self._resolve_target_console(active_live)
            last_size = t_console.size if isinstance(t_console, Console) else None
            max_rows = _max_viewport_rows(active_live)
            active_live.update(_build_renderable(max_rows), refresh=True)

            while True:
                key = read_fn()
                cur_size = t_console.size if isinstance(t_console, Console) else None
                resized = (
                    cur_size is not None
                    and last_size is not None
                    and cur_size != last_size
                )
                if resized:
                    last_size = cur_size
                    max_rows = _max_viewport_rows(active_live)
                    if isinstance(t_console, Console) and t_console.is_terminal:
                        t_console.clear()

                if key is None:
                    if resized:
                        active_live.update(_build_renderable(max_rows), refresh=True)
                    continue

                if filter_input_mode is not None:
                    if key == "ESC":
                        filter_input_mode = None
                        status_msg = "Cancelled exclude filter."
                    elif key == "ENTER":
                        term = filter_input_mode.strip()
                        filter_input_mode = None
                        if term:
                            anchored_id = (
                                str(visible[cursor_index].get("workflow_id") or "")
                                if visible and 0 <= cursor_index < len(visible)
                                else active_workflow_id
                            )
                            if term.lower() not in seen_terms:
                                seen_terms.add(term.lower())
                                exclude_terms.append(term)
                            visible = self._filter_workflow_descriptors(
                                descriptors,
                                exclude=exclude_terms,
                                exclude_eval=hide_eval,
                            )
                            cursor_index = next(
                                (
                                    i
                                    for i, d in enumerate(visible)
                                    if str(d.get("workflow_id") or "") == anchored_id
                                ),
                                max(0, min(cursor_index, len(visible) - 1)),
                            )
                            status_msg = f"Excluded '-{term}'."
                        else:
                            status_msg = "Empty exclude filter ignored."
                    elif key == "BACKSPACE":
                        filter_input_mode = filter_input_mode[:-1]
                    elif len(key) == 1 and key.isprintable():
                        filter_input_mode += key
                    active_live.update(_build_renderable(max_rows), refresh=True)
                    continue

                if key == "UP" or key in {"k", "K"}:
                    numeric_buffer = ""
                    status_msg = ""
                    if visible:
                        cursor_index = max(0, cursor_index - 1)
                elif key == "DOWN" or key in {"j", "J"}:
                    numeric_buffer = ""
                    status_msg = ""
                    if visible:
                        cursor_index = min(len(visible) - 1, cursor_index + 1)
                elif key == "PGUP" or key in {"p", "P"}:
                    numeric_buffer = ""
                    status_msg = ""
                    if visible:
                        cursor_index = max(0, cursor_index - max_rows)
                elif key == "PGDN" or key in {"n", "N"}:
                    numeric_buffer = ""
                    status_msg = ""
                    if visible:
                        cursor_index = min(len(visible) - 1, cursor_index + max_rows)
                elif key == "HOME":
                    numeric_buffer = ""
                    status_msg = ""
                    cursor_index = 0
                elif key == "END":
                    numeric_buffer = ""
                    status_msg = ""
                    cursor_index = max(0, len(visible) - 1)
                elif len(key) == 1 and key.isdigit():
                    numeric_buffer += key
                    status_msg = ""
                elif key == "BACKSPACE":
                    if numeric_buffer:
                        numeric_buffer = numeric_buffer[:-1]
                elif key == "ENTER":
                    if numeric_buffer:
                        selected_num = int(numeric_buffer)
                        numeric_buffer = ""
                        if 1 <= selected_num <= len(visible):
                            return str(visible[selected_num - 1]["workflow_id"])
                        status_msg = (
                            f"Selection #{selected_num} out of range (1..{len(visible)})."
                            if visible
                            else "No visible workflows to select."
                        )
                    elif visible:
                        return str(visible[cursor_index]["workflow_id"])
                elif key in {"r", "R"}:
                    numeric_buffer = ""
                    if refresh_descriptors is not None:
                        anchored_id = (
                            str(visible[cursor_index].get("workflow_id") or "")
                            if visible and 0 <= cursor_index < len(visible)
                            else active_workflow_id
                        )
                        descriptors = list(refresh_descriptors() or [])
                        visible = self._filter_workflow_descriptors(
                            descriptors,
                            exclude=exclude_terms,
                            exclude_eval=hide_eval,
                        )
                        cursor_index = next(
                            (
                                i
                                for i, d in enumerate(visible)
                                if str(d.get("workflow_id") or "") == anchored_id
                            ),
                            max(0, min(cursor_index, len(visible) - 1)),
                        )
                        status_msg = f"Refreshed {len(descriptors)} workflows."
                    else:
                        status_msg = "Refresh unavailable."
                elif key in {"e", "E"}:
                    numeric_buffer = ""
                    anchored_id = (
                        str(visible[cursor_index].get("workflow_id") or "")
                        if visible and 0 <= cursor_index < len(visible)
                        else active_workflow_id
                    )
                    hide_eval = not hide_eval
                    visible = self._filter_workflow_descriptors(
                        descriptors, exclude=exclude_terms, exclude_eval=hide_eval
                    )
                    cursor_index = next(
                        (
                            i
                            for i, d in enumerate(visible)
                            if str(d.get("workflow_id") or "") == anchored_id
                        ),
                        max(0, min(cursor_index, len(visible) - 1)),
                    )
                    status_msg = (
                        "Hid eval-harness sessions."
                        if hide_eval
                        else "Showing eval-harness sessions."
                    )
                elif key in {"c", "C"}:
                    numeric_buffer = ""
                    anchored_id = (
                        str(visible[cursor_index].get("workflow_id") or "")
                        if visible and 0 <= cursor_index < len(visible)
                        else active_workflow_id
                    )
                    hide_eval = False
                    exclude_terms.clear()
                    seen_terms.clear()
                    visible = self._filter_workflow_descriptors(
                        descriptors, exclude=exclude_terms, exclude_eval=hide_eval
                    )
                    cursor_index = next(
                        (
                            i
                            for i, d in enumerate(visible)
                            if str(d.get("workflow_id") or "") == anchored_id
                        ),
                        max(0, min(cursor_index, len(visible) - 1)),
                    )
                    status_msg = "Cleared all filters."
                elif key in {"-", "!"}:
                    numeric_buffer = ""
                    status_msg = ""
                    filter_input_mode = ""
                elif key == "ESC":
                    if numeric_buffer:
                        numeric_buffer = ""
                        status_msg = "Cleared jump number."
                    else:
                        return None
                elif key in {"q", "Q"}:
                    return None
                else:
                    continue

                active_live.update(_build_renderable(max_rows), refresh=True)

        try:
            if live is not None:
                return _drive_loop(live)
            init_rows = _max_viewport_rows(None)
            with Live(
                _build_renderable(init_rows),
                auto_refresh=False,
                console=self.console,
                screen=self._use_alternate_screen(self.console),
                vertical_overflow="crop",
            ) as temp_live:
                return _drive_loop(temp_live)
        finally:
            self._input_buffer = ""
            if owned_fd is not None and saved_termios is not None:
                try:
                    import termios

                    termios.tcsetattr(owned_fd, termios.TCSANOW, saved_termios)
                except Exception:
                    pass

    def _prompt_for_workflow_selection(
        self,
        descriptors: List[Dict[str, Any]],
        title: str,
        exclude: Sequence[str] = (),
        exclude_eval: bool = False,
        *,
        refresh_descriptors: Optional[Callable[[], List[Dict[str, Any]]]] = None,
        active_workflow_id: Optional[str] = None,
        live: Optional[Live] = None,
        key_reader: Optional[Callable[[], Optional[str]]] = None,
    ) -> Optional[str]:
        """Prompt user to choose workflow number or arrow-key cursor selection with refresh & filtering."""
        if not descriptors:
            self.console.print(
                "[status.error]No workflows available for selection.[/status.error]"
            )
            return None

        exclude_terms: List[str] = []
        seen_terms: Set[str] = set()
        for term in exclude:
            cleaned = term.strip()
            if cleaned and cleaned.lower() not in seen_terms:
                seen_terms.add(cleaned.lower())
                exclude_terms.append(cleaned)
        hide_eval = bool(exclude_eval)

        if self._should_use_interactive_workflow_picker(key_reader):
            return self._run_interactive_workflow_picker(
                descriptors,
                title,
                exclude_terms,
                seen_terms,
                hide_eval,
                refresh_descriptors=refresh_descriptors,
                active_workflow_id=active_workflow_id,
                live=live,
                key_reader=key_reader,
            )

        while True:
            visible = self._filter_workflow_descriptors(
                descriptors, exclude=exclude_terms, exclude_eval=hide_eval
            )
            filter_summary = self._format_picker_filter_summary(
                exclude_terms, hide_eval
            )
            picker_title = (
                f"{title} (showing {len(visible)}/{len(descriptors)}; hidden: {escape(filter_summary)})"
                if filter_summary
                else title
            )

            if visible:
                self._print_workflow_picker_table(visible, picker_title)
            elif descriptors:
                self.console.print(
                    f"[status.warning]All {len(descriptors)} workflows hidden by active filters ({escape(filter_summary)}).[/status.warning]"
                )
            else:
                self.console.print(
                    "[status.warning]No workflows available after refresh.[/status.warning]"
                )

            choice = self.console.input(
                "[metric.label]Select workflow number (r=refresh, e=toggle eval-harness, -text=exclude, c=clear, blank=cancel): [/metric.label]"
            ).strip()

            if not choice:
                return None
            if choice.lower() in {"r", "refresh"}:
                if refresh_descriptors is not None:
                    descriptors = list(refresh_descriptors() or [])
                    self.console.print(
                        f"[status.info]Refreshed ({len(descriptors)} workflows).[/status.info]"
                    )
                else:
                    self.console.print(
                        "[status.warning]Refresh is not available in this context.[/status.warning]"
                    )
                continue
            if choice.lower() == "e":
                hide_eval = not hide_eval
                continue
            if choice.lower() == "c":
                hide_eval = False
                exclude_terms.clear()
                seen_terms.clear()
                continue
            if choice.startswith(("-", "!")):
                term = choice[1:].strip()
                if not term:
                    self.console.print(
                        "[status.warning]Please enter text to exclude after '-' or '!'.[/status.warning]"
                    )
                    continue
                if term.lower() not in seen_terms:
                    seen_terms.add(term.lower())
                    exclude_terms.append(term)
                continue
            if not choice.isdigit():
                self.console.print(
                    "[status.warning]Please enter a valid number, 'r', 'e', '-text', or 'c'.[/status.warning]"
                )
                continue

            selected_idx = int(choice)
            if selected_idx < 1 or selected_idx > len(visible):
                self.console.print(
                    "[status.warning]Selection out of range.[/status.warning]"
                )
                continue
            return str(visible[selected_idx - 1]["workflow_id"])

    def pick_sqlite_workflow(
        self,
        last: Optional[int] = None,
        exclude: Sequence[str] = (),
        exclude_eval: bool = False,
    ) -> Optional[str]:
        """Interactive SQLite workflow picker.

        Args:
            last: Limit number of workflows shown (most recent N only).
            exclude: Substrings to exclude by title or project.
            exclude_eval: Exclude eval-harness and numeric-project workflows.
        """
        workflows = self._get_sqlite_workflow_metadata(
            limit=last, exclude=exclude, exclude_eval=exclude_eval
        )
        descriptors = self._describe_sqlite_workflows(workflows, enrich_metrics=True)

        def _refresh_sqlite_picker() -> List[Dict[str, Any]]:
            refreshed_workflows = self._get_sqlite_workflow_metadata(
                limit=last, exclude=exclude, exclude_eval=exclude_eval
            )
            return self._describe_sqlite_workflows(
                refreshed_workflows, enrich_metrics=True
            )

        return self._prompt_for_workflow_selection(
            descriptors,
            "Select Workflow (SQLite Live Monitor)",
            exclude=exclude,
            exclude_eval=exclude_eval,
            refresh_descriptors=_refresh_sqlite_picker,
        )

    def pick_file_workflow(
        self,
        base_path: str,
        last: Optional[int] = None,
        exclude: Sequence[str] = (),
        exclude_eval: bool = False,
    ) -> Optional[str]:
        """Interactive file workflow picker.

        Args:
            base_path: Path to session directories.
            last: Limit number of workflows shown (most recent N only).
            exclude: Substrings to exclude by title or project.
            exclude_eval: Exclude eval-harness and numeric-project workflows.
        """
        workflows = self._get_file_workflow_metadata(
            base_path, limit=last, exclude=exclude, exclude_eval=exclude_eval
        )
        descriptors = self._describe_file_workflows(workflows)

        def _refresh_file_picker() -> List[Dict[str, Any]]:
            refreshed_workflows = self._get_file_workflow_metadata(
                base_path, limit=last, exclude=exclude, exclude_eval=exclude_eval
            )
            return self._describe_file_workflows(refreshed_workflows)

        return self._prompt_for_workflow_selection(
            descriptors,
            "Select Workflow (File Live Monitor)",
            exclude=exclude,
            exclude_eval=exclude_eval,
            refresh_descriptors=_refresh_file_picker,
        )

    def _controls_hint(self, interactive_switch: bool) -> Optional[str]:
        """Return optional controls hint shown in dashboard header."""
        if not interactive_switch:
            return None
        base_hint = "Workflow keys: n=next, p=prev, l=list, t=turns, 1..9=jump, q=quit."
        if self._live_status_line:
            return f"{base_hint}  Status: {self._live_status_line}"
        return base_hint

    def _get_turn_activity_ts(self, turn: InteractionFile) -> float:
        """Return a comparable activity timestamp for an interaction turn."""
        if turn.time_data:
            if turn.time_data.completed is not None:
                return turn.time_data.completed / 1000
            if turn.time_data.created is not None:
                return turn.time_data.created / 1000

        for raw_key in ("_message_time_updated", "_message_time_created"):
            raw_timestamp = (turn.raw_data or {}).get(raw_key)
            if raw_timestamp is None:
                continue
            try:
                return float(raw_timestamp) / 1000
            except (TypeError, ValueError):
                continue

        try:
            return turn.modification_time.timestamp()
        except (FileNotFoundError, OSError, ValueError):
            return 0.0

    def _get_workflow_sessions(self, workflow: Any) -> List[SessionData]:
        """Return all sessions for either file or SQLite workflow shapes."""
        if isinstance(workflow, dict):
            return list(workflow.get("all_sessions", []))
        return list(getattr(workflow, "all_sessions", []) or [])

    @staticmethod
    def _extract_turn_variant(turn: InteractionFile) -> str:
        """Extract normalized lowercase variant from turn ``raw_data``, or ``""``."""
        raw = turn.raw_data or {}
        raw_variant = raw.get("variant")
        if not raw_variant and isinstance(raw.get("model"), dict):
            raw_variant = raw["model"].get("variant")
        if isinstance(raw_variant, str) and raw_variant.strip():
            return raw_variant.strip().lower()
        return ""

    def _get_turn_start_end_ts(
        self, turn: InteractionFile
    ) -> Tuple[Optional[float], Optional[float]]:
        """Return ``(start_seconds, end_seconds)`` for a turn when available."""
        raw = turn.raw_data or {}
        start_s: Optional[float] = None
        end_s: Optional[float] = None

        if turn.time_data is not None:
            if turn.time_data.created is not None:
                start_s = turn.time_data.created / 1000.0
            if turn.time_data.completed is not None:
                end_s = turn.time_data.completed / 1000.0

        if start_s is None:
            raw_created = raw.get("_message_time_created")
            if raw_created is not None and not isinstance(raw_created, bool):
                try:
                    start_s = float(raw_created) / 1000.0
                except (TypeError, ValueError):
                    start_s = None

        if end_s is None:
            raw_updated = raw.get("_message_time_updated")
            if raw_updated is not None and not isinstance(raw_updated, bool):
                try:
                    end_s = float(raw_updated) / 1000.0
                except (TypeError, ValueError):
                    end_s = None

        if start_s is None and end_s is not None:
            start_s = end_s
        if end_s is None and start_s is not None:
            end_s = start_s

        if start_s is None and end_s is None:
            fallback_ts = self._get_turn_activity_ts(turn)
            if fallback_ts > 0:
                start_s = fallback_ts
                end_s = fallback_ts

        return start_s, end_s

    @staticmethod
    def _is_keepalive_turn(turn: InteractionFile) -> bool:
        """Return True when ``turn`` represents a synthetic keepalive replay."""
        path_str = str(getattr(turn, "file_path", "") or "")
        return (
            "#keepalive:" in path_str
            or str(turn.agent or "").strip().lower() == "keepalive"
        )

    @staticmethod
    def _is_dcp_sidecar_turn(turn: InteractionFile) -> bool:
        """Return True when ``turn`` represents a synthetic DCP side-call."""
        path_str = str(getattr(turn, "file_path", "") or "")
        return (
            "#dcp:" in path_str
            or str(turn.agent or "").strip().lower() == "dcp"
        )

    def _turn_uses_dcp_tool_inline(self, turn: InteractionFile) -> bool:
        """Check inline ``raw_data`` or warm ``_turn_part_cache`` for ``dcp_*`` tool calls."""
        raw = turn.raw_data or {}
        inline_tools = self._extract_tool_parts_from_value(raw)
        if not inline_tools:
            message_id = self._turn_message_id(turn)
            if message_id:
                part_key = (
                    f"{turn.session_id}:{message_id}:"
                    f"{raw.get('_message_time_updated')}:{turn.tokens.total}:{turn.finish_reason}"
                )
                cached_parts = self._turn_part_cache.get(part_key)
                if cached_parts:
                    for part in cached_parts:
                        inline_tools.extend(self._extract_tool_parts_from_value(part))

        for tool in inline_tools:
            name = str(tool.get("tool") or "").strip().lower()
            if (
                name.startswith("dcp_")
                or name.endswith(("_dcp_prune", "_dcp_compress"))
                or name in {"dcp_prune", "dcp_compress"}
            ):
                return True
        return False

    @staticmethod
    def _turn_has_inline_compaction_marker(
        turn: InteractionFile, user_cache: Dict[str, str]
    ) -> bool:
        """Detect explicit compaction markers in ``turn.raw_data`` or cached user trigger."""
        raw = turn.raw_data or {}
        if raw.get("compaction") or raw.get("type") in ("compaction", "compaction_continue"):
            return True
        for key in ("user", "prompt", "request"):
            val = raw.get(key)
            if isinstance(val, str) and val.lstrip().lower().startswith("[compaction]"):
                return True
        msg_id = raw.get("_message_id")
        if msg_id:
            cached_u = user_cache.get(f"{turn.session_id}:{msg_id}", "")
            if cached_u.lstrip().lower().startswith("[compaction]"):
                return True
        return False

    def _query_sqlite_dcp_and_compaction_signals(
        self,
        dcp_check_pairs: Set[Tuple[str, str]],
        compaction_sessions: Set[str],
    ) -> Tuple[Set[Tuple[str, str]], Dict[str, List[float]], Set[Tuple[str, str]]]:
        """Batch-fetch ``dcp_*`` tool message pairs and ``compaction`` markers in 1 connection."""
        if not dcp_check_pairs and not compaction_sessions:
            return set(), {}, set()
        db_path = self._resolve_turn_db_path()
        if self._db_file_stat_signature(db_path) is None or db_path is None:
            return set(), {}, set()

        dcp_hits: Set[Tuple[str, str]] = set()
        comp_times: Dict[str, List[float]] = {}
        comp_parent_pairs: Set[Tuple[str, str]] = set()
        conn = SQLiteProcessor._get_connection(db_path)
        try:
            schema = SQLiteProcessor._detect_schema_version(conn)
            if schema == "v2":
                if compaction_sessions:
                    c_sids_all = list(compaction_sessions)
                    for start in range(0, len(c_sids_all), 500):
                        c_sids = c_sids_all[start : start + 500]
                        c_ph = ",".join("?" for _ in c_sids)
                        for row in conn.execute(
                            f"""
                            SELECT session_id, time_created
                            FROM session_message
                            WHERE session_id IN ({c_ph}) AND type = 'compaction'
                            ORDER BY session_id, seq ASC
                            """,
                            c_sids,
                        ):
                            if row["time_created"] is not None:
                                comp_times.setdefault(str(row["session_id"]), []).append(
                                    float(row["time_created"]) / 1000.0
                                )
                if dcp_check_pairs and SQLiteProcessor._has_session_part_table(conn):
                    pair_list = list(dcp_check_pairs)
                    for start in range(0, len(pair_list), 450):
                        pair_chunk = pair_list[start : start + 450]
                        chunk_set = set(pair_chunk)
                        p_sids = list({sid for sid, _ in pair_chunk})
                        p_mids = list({mid for _, mid in pair_chunk})
                        s_ph = ",".join("?" for _ in p_sids)
                        m_ph = ",".join("?" for _ in p_mids)
                        for row in conn.execute(
                            f"""
                            SELECT DISTINCT session_id, message_id,
                                   COALESCE(json_extract(data, '$.name'), json_extract(data, '$.tool'), '') AS tname
                            FROM session_part
                            WHERE session_id IN ({s_ph})
                              AND message_id IN ({m_ph})
                              AND type = 'tool'
                              AND instr(LOWER(data), 'dcp_') > 0
                              AND json_valid(data) = 1
                            """,
                            p_sids + p_mids,
                        ):
                            pair = (str(row["session_id"]), str(row["message_id"]))
                            tname = str(row["tname"] or "").strip().lower()
                            if pair in chunk_set and (
                                tname.startswith("dcp_")
                                or tname.endswith(("_dcp_prune", "_dcp_compress"))
                            ):
                                dcp_hits.add(pair)
            else:
                if compaction_sessions:
                    c_sids_all = list(compaction_sessions)
                    for start in range(0, len(c_sids_all), 500):
                        c_sids = c_sids_all[start : start + 500]
                        c_ph = ",".join("?" for _ in c_sids)
                        for row in conn.execute(
                            f"""
                            SELECT session_id, message_id, time_created
                            FROM part
                            WHERE session_id IN ({c_ph})
                              AND instr(LOWER(data), 'compaction') > 0
                              AND json_valid(data) = 1
                              AND COALESCE(json_extract(data, '$.type'), json_extract(data, '$.kind'), '') IN ('compaction', 'compaction_continue')
                            ORDER BY session_id, time_created ASC
                            """,
                            c_sids,
                        ):
                            sid_str = str(row["session_id"])
                            if row["message_id"]:
                                comp_parent_pairs.add((sid_str, str(row["message_id"])))
                            if row["time_created"] is not None:
                                comp_times.setdefault(sid_str, []).append(
                                    float(row["time_created"]) / 1000.0
                                )
                        try:
                            for row in conn.execute(
                                f"""
                                SELECT session_id, id, time_created
                                FROM message
                                WHERE session_id IN ({c_ph})
                                  AND (
                                      (instr(LOWER(data), 'compaction') > 0
                                       AND json_valid(data) = 1
                                       AND COALESCE(json_extract(data, '$.type'), json_extract(data, '$.role'), json_extract(data, '$.mode'), '') IN ('compaction', 'compaction_continue'))
                                      OR (instr(data, '"summary"') > 0
                                          AND json_valid(data) = 1
                                          AND json_extract(data, '$.summary') = 1)
                                  )
                                ORDER BY session_id, time_created ASC
                                """,
                                c_sids,
                            ):
                                sid_str = str(row["session_id"])
                                if row["id"]:
                                    comp_parent_pairs.add((sid_str, str(row["id"])))
                                if row["time_created"] is not None:
                                    comp_times.setdefault(sid_str, []).append(
                                        float(row["time_created"]) / 1000.0
                                    )
                        except Exception:
                            pass
                if dcp_check_pairs:
                    pair_list = list(dcp_check_pairs)
                    for start in range(0, len(pair_list), 450):
                        pair_chunk = pair_list[start : start + 450]
                        chunk_set = set(pair_chunk)
                        p_sids = list({sid for sid, _ in pair_chunk})
                        p_mids = list({mid for _, mid in pair_chunk})
                        s_ph = ",".join("?" for _ in p_sids)
                        m_ph = ",".join("?" for _ in p_mids)
                        for row in conn.execute(
                            f"""
                            SELECT DISTINCT session_id, message_id,
                                   COALESCE(json_extract(data, '$.tool'), json_extract(data, '$.name'), '') AS tname
                            FROM part
                            WHERE session_id IN ({s_ph})
                              AND message_id IN ({m_ph})
                              AND instr(LOWER(data), 'dcp_') > 0
                              AND json_valid(data) = 1
                            """,
                            p_sids + p_mids,
                        ):
                            pair = (str(row["session_id"]), str(row["message_id"]))
                            tname = str(row["tname"] or "").strip().lower()
                            if pair in chunk_set and (
                                tname.startswith("dcp_")
                                or tname.endswith(("_dcp_prune", "_dcp_compress"))
                            ):
                                dcp_hits.add(pair)
        except Exception:
            return dcp_hits, comp_times, comp_parent_pairs
        finally:
            conn.close()
        return dcp_hits, comp_times, comp_parent_pairs

    def _compute_miss_excess_cost(
        self, turn: InteractionFile, evicted_tokens: int, prompt_tokens: int
    ) -> Decimal:
        """Compute excess USD cost incurred by re-sending ``evicted_tokens`` uncached."""
        if evicted_tokens <= 0:
            return Decimal("0")
        pricing = self._lookup_pricing_for_file(turn)
        if pricing is None:
            return Decimal("0")
        input_rate, _, cache_write_rate, cache_read_rate = (
            InteractionFile._resolve_pricing_rates(pricing, prompt_tokens)
        )
        cw_evicted = min(evicted_tokens, max(0, turn.tokens.cache_write))
        in_evicted = evicted_tokens - cw_evicted
        eff_cw_rate = cache_write_rate if cache_write_rate > Decimal("0") else input_rate
        cw_delta = max(Decimal("0"), eff_cw_rate - cache_read_rate)
        in_delta = max(Decimal("0"), input_rate - cache_read_rate)
        return (
            Decimal(cw_evicted) * cw_delta + Decimal(in_evicted) * in_delta
        ) / Decimal("1000000")

    def _turn_diag_cache_key(self, turn: InteractionFile) -> Tuple[str, str, float]:
        """Build a stable lookup key for a turn's session-aware cache diagnostics."""
        msg_id = self._turn_message_id(turn)
        if msg_id:
            return (str(turn.session_id), msg_id, -1.0)
        return (
            str(turn.session_id),
            str(getattr(turn, "file_path", "")),
            self._get_turn_activity_ts(turn),
        )

    def _compute_single_turn_cache_diagnostics(
        self, turn: InteractionFile
    ) -> Dict[str, Any]:
        """Compute fallback cache diagnostics for a standalone turn without session history."""
        in_tok = turn.tokens.input
        cw_tok = turn.tokens.cache_write
        cr_tok = turn.tokens.cache_read
        prompt_tokens = in_tok + cr_tok + cw_tok
        cache_hit_pct = (cr_tok / prompt_tokens * 100.0) if prompt_tokens > 0 else 0.0
        is_cache_miss = (in_tok > 0 or cw_tok > 0) and cr_tok == 0
        if self._is_keepalive_turn(turn):
            miss_reason = "lapsed" if is_cache_miss else ""
        elif self._is_dcp_sidecar_turn(turn):
            miss_reason = "dcp-side" if is_cache_miss else ""
        else:
            miss_reason = "cold" if is_cache_miss else ""
        return {
            "prompt_tokens": prompt_tokens,
            "cache_hit_pct": cache_hit_pct,
            "is_cache_miss": is_cache_miss,
            "is_partial_miss": False,
            "miss_reason": miss_reason,
            "idle_gap_s": None,
            "elapsed_gap_s": None,
            "evicted_tokens": 0,
            "miss_excess_cost": Decimal("0"),
            "is_first_turn": True,
        }

    def _resolve_turn_cache_diagnostics(
        self, turn: InteractionFile
    ) -> Dict[str, Any]:
        """Return session-aware cache diagnostics for ``turn``, falling back cleanly."""
        by_obj = self._turn_cache_diagnostics.get(id(turn))
        if by_obj is not None:
            return by_obj
        by_key = self._turn_cache_diagnostics.get(self._turn_diag_cache_key(turn))
        if by_key is not None:
            return by_key
        return self._compute_single_turn_cache_diagnostics(turn)

    def _describe_recent_turns(
        self, workflow: Any, limit: int = RECENT_TURN_LIMIT
    ) -> List[Dict[str, Any]]:
        """Build descriptors for recent non-zero-token turns with cache-miss diagnostics."""
        turns: List[InteractionFile] = []
        turns_by_session: Dict[str, List[Tuple[int, InteractionFile]]] = {}
        seq_counter = 0
        for session in self._get_workflow_sessions(workflow):
            for turn in getattr(session, "non_zero_token_files", []) or []:
                turns.append(turn)
                turns_by_session.setdefault(str(turn.session_id), []).append(
                    (seq_counter, turn)
                )
                seq_counter += 1

        ordered_by_session: Dict[str, List[Tuple[InteractionFile, Optional[float], Optional[float]]]] = {}
        dcp_check_pairs: Set[Tuple[str, str]] = set()
        compaction_sessions: Set[str] = set()

        for sid, indexed_turns in turns_by_session.items():
            with_times: List[
                Tuple[float, float, int, InteractionFile, Optional[float], Optional[float]]
            ] = []
            for idx, turn in indexed_turns:
                start_s, end_s = self._get_turn_start_end_ts(turn)
                act_s = self._get_turn_activity_ts(turn)
                sort_start = start_s if start_s is not None else act_s
                sort_end = end_s if end_s is not None else sort_start
                with_times.append((sort_start, sort_end, idx, turn, start_s, end_s))
            with_times.sort(key=lambda item: (item[0], item[1], item[2]))
            chron = [(item[3], item[4], item[5]) for item in with_times]
            ordered_by_session[sid] = chron

            # Identify only miss/shrink candidate pairs needing SQLite dcp_*/compaction checks
            sim_prev_main: Optional[InteractionFile] = None
            sim_prev_prompt = 0
            for turn, _, _ in chron:
                if self._is_keepalive_turn(turn) or self._is_dcp_sidecar_turn(turn):
                    continue
                p_tok = (
                    turn.tokens.input + turn.tokens.cache_read + turn.tokens.cache_write
                )
                is_miss = (
                    turn.tokens.input > 0 or turn.tokens.cache_write > 0
                ) and turn.tokens.cache_read == 0
                if sim_prev_main is not None and (
                    is_miss
                    or (sim_prev_prompt >= 40_000 and turn.tokens.cache_read < sim_prev_prompt * 0.50)
                    or (sim_prev_prompt > 0 and p_tok - sim_prev_prompt < -2000)
                ):
                    prev_mid = self._turn_message_id(sim_prev_main)
                    cur_mid = self._turn_message_id(turn)
                    if prev_mid:
                        raw_prev = sim_prev_main.raw_data or {}
                        if not (
                            isinstance(raw_prev.get("content"), list)
                            and len(raw_prev["content"]) > 0
                        ):
                            dcp_check_pairs.add((sid, prev_mid))
                    if cur_mid or prev_mid:
                        compaction_sessions.add(sid)
                if p_tok > 0:
                    sim_prev_main = turn
                    sim_prev_prompt = p_tok

        (
            sql_dcp_pairs,
            sql_compactions,
            sql_comp_parents,
        ) = self._query_sqlite_dcp_and_compaction_signals(
            dcp_check_pairs, compaction_sessions
        )

        diag_by_obj: Dict[int, Dict[str, Any]] = {}
        self._turn_cache_diagnostics.clear()

        for sid, chron in ordered_by_session.items():
            prev_main: Optional[InteractionFile] = None
            prev_prompt_tokens = 0
            prev_base_model = ""
            prev_variant = ""
            prev_agent = ""
            prev_start_s: Optional[float] = None
            prev_end_s: Optional[float] = None
            saw_dcp_sidecar = False
            session_comp_ts = sql_compactions.get(sid, [])

            for turn, cur_start_s, cur_end_s in chron:
                in_tok = turn.tokens.input
                cw_tok = turn.tokens.cache_write
                cr_tok = turn.tokens.cache_read
                prompt_tokens = in_tok + cr_tok + cw_tok
                cache_hit_pct = (
                    (cr_tok / prompt_tokens * 100.0) if prompt_tokens > 0 else 0.0
                )

                if self._is_keepalive_turn(turn):
                    is_cache_miss = (in_tok > 0 or cw_tok > 0) and cr_tok == 0
                    ka_idle = (
                        max(0.0, cur_start_s - prev_end_s)
                        if (prev_main is not None and cur_start_s is not None and prev_end_s is not None)
                        else None
                    )
                    ka_elapsed = (
                        max(0.0, cur_start_s - prev_start_s)
                        if (prev_main is not None and cur_start_s is not None and prev_start_s is not None)
                        else None
                    )
                    diag = {
                        "prompt_tokens": prompt_tokens,
                        "cache_hit_pct": cache_hit_pct,
                        "is_cache_miss": is_cache_miss,
                        "is_partial_miss": False,
                        "miss_reason": "lapsed" if is_cache_miss else "",
                        "idle_gap_s": ka_idle,
                        "elapsed_gap_s": ka_elapsed,
                        "evicted_tokens": 0,
                        "miss_excess_cost": Decimal("0"),
                        "is_first_turn": prev_main is None,
                    }
                    diag_by_obj[id(turn)] = diag
                    self._turn_cache_diagnostics[id(turn)] = diag
                    self._turn_cache_diagnostics[self._turn_diag_cache_key(turn)] = diag
                    continue

                if self._is_dcp_sidecar_turn(turn):
                    saw_dcp_sidecar = True
                    is_cache_miss = (in_tok > 0 or cw_tok > 0) and cr_tok == 0
                    dcp_idle = (
                        max(0.0, cur_start_s - prev_end_s)
                        if (prev_main is not None and cur_start_s is not None and prev_end_s is not None)
                        else None
                    )
                    dcp_elapsed = (
                        max(0.0, cur_start_s - prev_start_s)
                        if (prev_main is not None and cur_start_s is not None and prev_start_s is not None)
                        else None
                    )
                    diag = {
                        "prompt_tokens": prompt_tokens,
                        "cache_hit_pct": cache_hit_pct,
                        "is_cache_miss": is_cache_miss,
                        "is_partial_miss": False,
                        "miss_reason": "dcp-side" if is_cache_miss else "",
                        "idle_gap_s": dcp_idle,
                        "elapsed_gap_s": dcp_elapsed,
                        "evicted_tokens": 0,
                        "miss_excess_cost": Decimal("0"),
                        "is_first_turn": prev_main is None,
                    }
                    diag_by_obj[id(turn)] = diag
                    self._turn_cache_diagnostics[id(turn)] = diag
                    self._turn_cache_diagnostics[self._turn_diag_cache_key(turn)] = diag
                    continue

                cur_base_model = (turn.display_model or turn.model_id or "unknown").strip().lower()
                cur_variant = self._extract_turn_variant(turn)
                cur_agent = (turn.agent or "main").strip().lower()

                idle_gap_s: Optional[float] = None
                elapsed_gap_s: Optional[float] = None
                if prev_main is not None:
                    if cur_start_s is not None and prev_end_s is not None:
                        idle_gap_s = max(0.0, cur_start_s - prev_end_s)
                    if cur_start_s is not None and prev_start_s is not None:
                        elapsed_gap_s = max(0.0, cur_start_s - prev_start_s)

                prev_mid = self._turn_message_id(prev_main) if prev_main is not None else None
                saw_dcp = False
                if prev_main is not None:
                    saw_dcp = (
                        saw_dcp_sidecar
                        or self._turn_uses_dcp_tool_inline(prev_main)
                        or (prev_mid is not None and (sid, prev_mid) in sql_dcp_pairs)
                    )

                saw_sql_comp = False
                if prev_main is not None:
                    raw_parent = (turn.raw_data or {}).get("parentID")
                    if (
                        isinstance(raw_parent, str)
                        and raw_parent.strip()
                        and (sid, raw_parent.strip()) in sql_comp_parents
                    ):
                        saw_sql_comp = True
                    elif (
                        session_comp_ts
                        and prev_start_s is not None
                        and cur_start_s is not None
                    ):
                        saw_sql_comp = any(
                            prev_start_s <= comp_s <= cur_start_s
                            for comp_s in session_comp_ts
                        )

                saw_compact = False
                if prev_main is not None:
                    saw_compact = (
                        self._turn_has_inline_compaction_marker(turn, self._turn_user_cache)
                        or saw_sql_comp
                        or (
                            not saw_dcp
                            and prev_prompt_tokens > 0
                            and prompt_tokens > 0
                            and (prompt_tokens - prev_prompt_tokens) < -2000
                        )
                    )

                is_cache_miss = (in_tok > 0 or cw_tok > 0) and cr_tok == 0
                same_model_full = (
                    prev_base_model == cur_base_model and prev_variant == cur_variant
                )
                is_partial_miss = (
                    prev_main is not None
                    and (not is_cache_miss)
                    and (not saw_dcp)
                    and (not saw_compact)
                    and cr_tok > 0
                    and (in_tok > 0 or cw_tok > 0)
                    and prev_prompt_tokens >= 40_000
                    and cr_tok < prev_prompt_tokens * 0.50
                    and same_model_full
                )

                if is_cache_miss:
                    if prev_main is None:
                        miss_reason = "cold"
                    elif prev_base_model != cur_base_model:
                        miss_reason = "model"
                    elif prev_variant != cur_variant:
                        miss_reason = "variant"
                    elif saw_dcp:
                        miss_reason = "dcp"
                    elif saw_compact:
                        miss_reason = "compact"
                    elif prev_agent != cur_agent:
                        miss_reason = "agent"
                    else:
                        gap = idle_gap_s if idle_gap_s is not None else elapsed_gap_s
                        if gap is not None:
                            ttl_s = estimate_cache_ttl_seconds(
                                turn.provider_id, turn.model_id, cur_variant
                            )
                            if gap >= max(105.0, ttl_s * 0.75):
                                miss_reason = f"ttl {fmt_short_gap(gap)}"
                            else:
                                miss_reason = f"hop {fmt_short_gap(gap)}"
                        else:
                            miss_reason = ""
                elif is_partial_miss:
                    miss_reason = "prefix"
                else:
                    miss_reason = ""

                if prev_main is not None and (is_cache_miss or is_partial_miss):
                    evicted_tokens = max(
                        0, min(prev_prompt_tokens, prompt_tokens) - cr_tok
                    )
                    miss_excess_cost = self._compute_miss_excess_cost(
                        turn, evicted_tokens, prompt_tokens
                    )
                else:
                    evicted_tokens = 0
                    miss_excess_cost = Decimal("0")

                diag = {
                    "prompt_tokens": prompt_tokens,
                    "cache_hit_pct": cache_hit_pct,
                    "is_cache_miss": is_cache_miss,
                    "is_partial_miss": is_partial_miss,
                    "miss_reason": miss_reason,
                    "idle_gap_s": idle_gap_s,
                    "elapsed_gap_s": elapsed_gap_s,
                    "evicted_tokens": evicted_tokens,
                    "miss_excess_cost": miss_excess_cost,
                    "is_first_turn": prev_main is None,
                }
                diag_by_obj[id(turn)] = diag
                self._turn_cache_diagnostics[id(turn)] = diag
                self._turn_cache_diagnostics[self._turn_diag_cache_key(turn)] = diag

                if prompt_tokens > 0:
                    prev_main = turn
                    prev_prompt_tokens = prompt_tokens
                    prev_base_model = cur_base_model
                    prev_variant = cur_variant
                    prev_agent = cur_agent
                    prev_start_s = cur_start_s
                    prev_end_s = cur_end_s
                    saw_dcp_sidecar = False

        sorted_turns = sorted(turns, key=self._get_turn_activity_ts, reverse=True)[
            :limit
        ]

        descriptors: List[Dict[str, Any]] = []
        for turn in sorted_turns:
            duration_ms = turn.time_data.duration_ms if turn.time_data else None
            try:
                cost = turn.calculate_cost(self.pricing_data)
            except (TypeError, ValueError, AttributeError):
                cost = Decimal("0.0")

            diag = diag_by_obj.get(id(turn)) or self._compute_single_turn_cache_diagnostics(turn)
            descriptors.append(
                {
                    "turn": turn,
                    "session_id": turn.session_id,
                    "agent": turn.agent or "main",
                    "model": turn.display_model,
                    "tokens_input": turn.tokens.input,
                    "tokens_output": turn.tokens.output,
                    "tokens_cache_read": turn.tokens.cache_read,
                    "tokens_cache_write": turn.tokens.cache_write,
                    "tokens_total": turn.tokens.total,
                    "prompt_tokens": diag["prompt_tokens"],
                    "cache_hit_pct": diag["cache_hit_pct"],
                    "is_cache_miss": diag["is_cache_miss"],
                    "is_partial_miss": diag["is_partial_miss"],
                    "miss_reason": diag["miss_reason"],
                    "idle_gap_s": diag["idle_gap_s"],
                    "elapsed_gap_s": diag["elapsed_gap_s"],
                    "evicted_tokens": diag["evicted_tokens"],
                    "miss_excess_cost": diag["miss_excess_cost"],
                    "duration_ms": duration_ms,
                    "cost": cost,
                    "finish_reason": turn.finish_reason or "unknown",
                    "activity_ts": self._get_turn_activity_ts(turn),
                }
            )
        return descriptors

    def _truncate_turn_text(self, value: Any, max_length: int = 120) -> str:
        """Return compact single-line text for message/tool previews."""
        if value is None:
            return ""
        if not isinstance(value, str):
            try:
                value = json.dumps(value, ensure_ascii=False)
            except TypeError:
                value = str(value)
        text = " ".join(value.split())
        if len(text) <= max_length:
            return text
        return text[: max_length - 3] + "..."

    def _extract_text_from_value(
        self, value: Any, include_reasoning: bool = False
    ) -> List[str]:
        """Extract human-readable text snippets from OpenCode message shapes."""
        snippets: List[str] = []
        if isinstance(value, str):
            if value.strip():
                snippets.append(value)
            return snippets
        if isinstance(value, list):
            for item in value:
                snippets.extend(
                    self._extract_text_from_value(
                        item, include_reasoning=include_reasoning
                    )
                )
            return snippets
        if not isinstance(value, dict):
            return snippets

        part_type = value.get("type") or value.get("kind")
        if part_type == "reasoning":
            if not include_reasoning:
                return snippets
            for key in ("text", "content", "message", "reasoning", "input", "output"):
                if isinstance(value.get(key), str) and value[key].strip():
                    snippets.append(value[key])
            for key in ("content", "parts", "messages"):
                child = value.get(key)
                if child is not value and not isinstance(child, str):
                    snippets.extend(
                        self._extract_text_from_value(
                            child, include_reasoning=include_reasoning
                        )
                    )
            return snippets

        if part_type in {"tool", "tool_call", "tool-result", "tool_result"}:
            return snippets

        if part_type in {"text", "user", "assistant"}:
            for key in ("text", "content", "message", "input", "output"):
                if isinstance(value.get(key), str) and value[key].strip():
                    snippets.append(value[key])
        elif isinstance(value.get("text"), str) and value["text"].strip():
            snippets.append(value["text"])

        for key in ("content", "parts", "messages"):
            child = value.get(key)
            if child is not value:
                if isinstance(child, str) and part_type in {"text", "user", "assistant"}:
                    continue
                snippets.extend(
                    self._extract_text_from_value(
                        child, include_reasoning=include_reasoning
                    )
                )
        return snippets

    def _extract_reasoning_from_value(self, value: Any) -> List[str]:
        """Extract reasoning/thinking snippets from OpenCode message or part shapes."""
        snippets: List[str] = []
        if isinstance(value, list):
            for item in value:
                snippets.extend(self._extract_reasoning_from_value(item))
            return snippets
        if not isinstance(value, dict):
            return snippets

        part_type = value.get("type") or value.get("kind")
        if part_type == "reasoning":
            for key in ("text", "content", "message", "reasoning"):
                if isinstance(value.get(key), str) and value[key].strip():
                    snippets.append(value[key])
            for key in ("content", "parts", "messages"):
                child = value.get(key)
                if child is not value and not isinstance(child, str):
                    snippets.extend(
                        self._extract_text_from_value(child, include_reasoning=True)
                    )
            return snippets

        for key in ("reasoning", "reasoning_content"):
            if isinstance(value.get(key), str) and value[key].strip():
                snippets.append(value[key])
        for key in ("content", "parts", "messages"):
            child = value.get(key)
            if child is not value and not isinstance(child, str):
                snippets.extend(self._extract_reasoning_from_value(child))
        return snippets

    def _extract_turn_reasoning_summary(self, turn: InteractionFile) -> str:
        """Extract compact reasoning text for a turn from raw_data and SQLite parts."""
        path_str = str(getattr(turn, "file_path", "") or "")
        if "#keepalive:" in path_str or "#dcp:" in path_str:
            return ""

        raw = turn.raw_data or {}
        snippets = self._extract_reasoning_from_value(raw)
        for payload in self._load_sqlite_part_payloads_for_turn(turn):
            snippets.extend(self._extract_reasoning_from_value(payload))

        deduped: List[str] = []
        seen: Set[str] = set()
        for item in snippets:
            normalized = " ".join(item.split())
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            deduped.append(normalized)
        return self._truncate_turn_text("\n".join(deduped), 220)

    def _extract_turn_message_summary(self, turn: InteractionFile) -> Dict[str, str]:
        """Extract compact user/assistant text previews from turn raw data."""
        raw = turn.raw_data or {}
        role = str(raw.get("role") or "assistant")
        path_str = str(getattr(turn, "file_path", "") or "")
        if "#keepalive:" in path_str or "#dcp:" in path_str:
            assistant_preview = (
                self._truncate_turn_text(raw["assistant"], 220)
                if isinstance(raw.get("assistant"), str)
                else ""
            )
            return {
                "role": role,
                "user": "not available in this turn record",
                "assistant": assistant_preview or "not available in this turn record",
            }
        text_sources: List[Any] = []
        for key in ("text", "content", "parts", "message", "messages"):
            if key in raw:
                text_sources.append(raw[key])

        snippets: List[str] = []
        for source in text_sources:
            snippets.extend(self._extract_text_from_value(source))

        assistant_text = ""
        user_text = ""
        if role == "user":
            user_text = self._truncate_turn_text("\n".join(snippets), 220)
        else:
            assistant_text = self._truncate_turn_text("\n".join(snippets), 220)

        for key in ("user", "prompt", "request"):
            if isinstance(raw.get(key), str):
                user_text = self._truncate_turn_text(raw[key], 220)
                break
        for key in ("assistant", "response", "completion"):
            if isinstance(raw.get(key), str):
                assistant_text = self._truncate_turn_text(raw[key], 220)
                break

        sqlite_texts = self._load_sqlite_text_parts_for_turn(turn)
        if sqlite_texts:
            assistant_text = assistant_text or self._truncate_turn_text(
                "\n".join(sqlite_texts), 220
            )

        sqlite_user_text = self._load_sqlite_user_text_for_turn(turn)
        if sqlite_user_text:
            user_text = user_text or self._truncate_turn_text(sqlite_user_text, 220)

        return {
            "role": role,
            "user": user_text or "not available in this turn record",
            "assistant": assistant_text or "not available in this turn record",
        }

    def _turn_message_id(self, turn: InteractionFile) -> Optional[str]:
        """Return preserved SQLite message ID for a turn, if available."""
        message_id = turn.raw_data.get("_message_id") if turn.raw_data else None
        return str(message_id) if message_id else None

    def _resolve_turn_db_path(self) -> Optional[Path]:
        """Return configured or auto-discovered SQLite database path for turn lookups."""
        explicit_db = getattr(self, "_db_path", None)
        if explicit_db:
            return Path(explicit_db)
        return SQLiteProcessor.find_database_path()

    def _load_sqlite_part_payloads_for_turn(self, turn: InteractionFile) -> List[Any]:
        """Load raw SQLite part payloads related to a selected message turn."""
        raw = turn.raw_data or {}
        if isinstance(raw.get("content"), list) and len(raw["content"]) > 0:
            return []
        message_id = self._turn_message_id(turn)
        if not message_id:
            return []
        cache_key = (
            f"{turn.session_id}:{message_id}:"
            f"{raw.get('_message_time_updated')}:{turn.tokens.total}:{turn.finish_reason}"
        )
        if cache_key in self._turn_part_cache:
            return self._turn_part_cache[cache_key]

        db_path = self._resolve_turn_db_path()
        if not db_path or not db_path.exists():
            self._turn_part_cache[cache_key] = []
            return []

        conn = SQLiteProcessor._get_connection(db_path)
        try:
            schema = SQLiteProcessor._detect_schema_version(conn)
            payloads: List[Any] = []
            if schema == "v2":
                if SQLiteProcessor._has_session_part_table(conn):
                    part_cursor = conn.execute(
                        """
                        SELECT CASE WHEN json_valid(data) = 1
                                    THEN json_remove(data, '$.native', '$.snapshot')
                                    ELSE data END AS data
                        FROM session_part
                        WHERE session_id = ? AND message_id = ?
                        ORDER BY ordinal ASC
                        """,
                        (turn.session_id, message_id),
                    )
                    for row in part_cursor:
                        try:
                            payloads.append(json.loads(row["data"]))
                        except (json.JSONDecodeError, TypeError):
                            continue
                if not payloads:
                    cursor = conn.execute(
                        """
                        SELECT CASE WHEN json_valid(data) = 1
                                    THEN json_remove(data, '$.native', '$.snapshot')
                                    ELSE data END AS data
                        FROM session_message
                        WHERE session_id = ? AND id = ?
                        """,
                        (turn.session_id, message_id),
                    )
                    for row in cursor:
                        try:
                            msg_data = json.loads(row["data"])
                        except (json.JSONDecodeError, TypeError):
                            continue
                        if isinstance(msg_data, dict) and isinstance(
                            msg_data.get("content"), list
                        ):
                            payloads.extend(msg_data["content"])
            else:
                cursor = conn.execute(
                    """
                    SELECT data
                    FROM part
                    WHERE session_id = ? AND message_id = ?
                    ORDER BY time_created
                    """,
                    (turn.session_id, message_id),
                )
                for row in cursor:
                    try:
                        payloads.append(json.loads(row["data"]))
                    except (json.JSONDecodeError, TypeError):
                        continue
            self._turn_part_cache[cache_key] = payloads
            return payloads
        except Exception:
            self._turn_part_cache[cache_key] = []
            return []
        finally:
            conn.close()

    def _load_sqlite_text_parts_for_turn(self, turn: InteractionFile) -> List[str]:
        """Load text-like SQLite part snippets for a selected turn."""
        snippets: List[str] = []
        for payload in self._load_sqlite_part_payloads_for_turn(turn):
            snippets.extend(self._extract_text_from_value(payload))
        return snippets

    def _load_sqlite_user_text_for_turn(self, turn: InteractionFile) -> str:
        """Best-effort lookup of the preceding user or trigger text for a SQLite turn."""
        message_id = self._turn_message_id(turn)
        if not message_id:
            return ""
        cache_key = f"{turn.session_id}:{message_id}"
        if cache_key in self._turn_user_cache:
            return self._turn_user_cache[cache_key]

        db_path = self._resolve_turn_db_path()
        if not db_path or not db_path.exists():
            self._turn_user_cache[cache_key] = ""
            return ""

        raw_time = (turn.raw_data or {}).get("_message_time_created")
        if raw_time is None:
            message_time = None
        else:
            try:
                message_time = int(raw_time)
            except (TypeError, ValueError):
                message_time = None

        conn = SQLiteProcessor._get_connection(db_path)
        try:
            schema = SQLiteProcessor._detect_schema_version(conn)
            if schema == "v2":
                seq_row = conn.execute(
                    """
                    SELECT seq
                    FROM session_message
                    WHERE session_id = ? AND id = ?
                    LIMIT 1
                    """,
                    (turn.session_id, message_id),
                ).fetchone()
                if seq_row is not None:
                    row = conn.execute(
                        """
                        SELECT type, data
                        FROM session_message
                        WHERE session_id = ?
                          AND seq < ?
                          AND type IN ('user', 'synthetic', 'compaction', 'shell')
                          AND json_valid(data) = 1
                        ORDER BY seq DESC
                        LIMIT 1
                        """,
                        (turn.session_id, int(seq_row["seq"])),
                    ).fetchone()
                elif message_time is not None:
                    row = conn.execute(
                        """
                        SELECT type, data
                        FROM session_message
                        WHERE session_id = ?
                          AND time_created <= ?
                          AND id != ?
                          AND type IN ('user', 'synthetic', 'compaction', 'shell')
                          AND json_valid(data) = 1
                        ORDER BY seq DESC, time_created DESC
                        LIMIT 1
                        """,
                        (turn.session_id, message_time, message_id),
                    ).fetchone()
                else:
                    row = None

                if not row:
                    self._turn_user_cache[cache_key] = ""
                    return ""
                try:
                    payload = json.loads(row["data"])
                except (json.JSONDecodeError, TypeError):
                    self._turn_user_cache[cache_key] = ""
                    return ""

                msg_type = str(row["type"] or "user")
                snippets = self._extract_text_from_value(payload)
                if msg_type == "user":
                    text = self._truncate_turn_text("\n".join(snippets), 220)
                    if (
                        not text
                        and isinstance(payload, dict)
                        and isinstance(payload.get("files"), list)
                        and len(payload["files"]) > 0
                    ):
                        text = "[files attached]"
                else:
                    if not snippets and isinstance(payload, dict):
                        for extra_key in ("command", "summary", "reason", "prompt"):
                            extra_val = payload.get(extra_key)
                            if isinstance(extra_val, str) and extra_val.strip():
                                snippets.append(extra_val)
                                break
                    body = self._truncate_turn_text("\n".join(snippets), 200)
                    prefix = f"[{msg_type}]"
                    if body:
                        text = self._truncate_turn_text(
                            body if body.lower().startswith(prefix) else f"{prefix} {body}",
                            220,
                        )
                    else:
                        text = prefix
                self._turn_user_cache[cache_key] = text
                return text

            raw_parent = (turn.raw_data or {}).get("parentID")
            parent_id = (
                raw_parent.strip()
                if isinstance(raw_parent, str) and raw_parent.strip()
                else None
            )
            row = None
            if parent_id:
                row = conn.execute(
                    """
                    SELECT id, data
                    FROM message
                    WHERE session_id = ?
                      AND id = ?
                      AND json_valid(data) = 1
                    LIMIT 1
                    """,
                    (turn.session_id, parent_id),
                ).fetchone()
            if row is None and message_time is not None:
                row = conn.execute(
                    """
                    SELECT id, data
                    FROM message
                    WHERE session_id = ?
                      AND time_created <= ?
                      AND json_valid(data) = 1
                      AND json_extract(data, '$.role') = 'user'
                    ORDER BY time_created DESC
                    LIMIT 1
                    """,
                    (turn.session_id, message_time),
                ).fetchone()
            if not row:
                self._turn_user_cache[cache_key] = ""
                return ""
            parent_msg_id = str(row["id"])
            try:
                payload = json.loads(row["data"])
            except (json.JSONDecodeError, TypeError):
                self._turn_user_cache[cache_key] = ""
                return ""
            text = self._truncate_turn_text(
                "\n".join(self._extract_text_from_value(payload)), 220
            )
            if not text and parent_msg_id:
                part_cursor = conn.execute(
                    """
                    SELECT data
                    FROM part
                    WHERE session_id = ? AND message_id = ?
                    ORDER BY time_created
                    """,
                    (turn.session_id, parent_msg_id),
                )
                visible_texts: List[str] = []
                synthetic_texts: List[str] = []
                has_compaction = False
                has_file = False
                for part_row in part_cursor:
                    try:
                        part = json.loads(part_row["data"])
                    except (json.JSONDecodeError, TypeError):
                        continue
                    if not isinstance(part, dict):
                        continue
                    part_type = part.get("type") or part.get("kind")
                    raw_meta = part.get("metadata")
                    meta = raw_meta if isinstance(raw_meta, dict) else {}
                    text_field = part.get("text")
                    is_synthetic = bool(
                        part.get("synthetic") in (True, 1)
                        or meta.get("synthetic") in (True, 1)
                        or (
                            isinstance(text_field, dict)
                            and text_field.get("synthetic") in (True, 1)
                        )
                    )
                    if part_type == "text" or (
                        part_type is None and ("text" in part or "content" in part)
                    ):
                        part_snippets = self._extract_text_from_value(part)
                        if (
                            not part_snippets
                            and isinstance(text_field, dict)
                            and isinstance(text_field.get("value"), str)
                            and text_field["value"].strip()
                        ):
                            part_snippets = [text_field["value"]]
                        if part_snippets:
                            if is_synthetic:
                                synthetic_texts.extend(part_snippets)
                            else:
                                visible_texts.extend(part_snippets)
                    elif part_type == "compaction":
                        has_compaction = True
                        comp_snippets = self._extract_text_from_value(part)
                        if (
                            isinstance(part.get("summary"), str)
                            and part["summary"].strip()
                        ):
                            comp_snippets.append(part["summary"])
                        if comp_snippets:
                            synthetic_texts.append(
                                f"[compaction] {' '.join(comp_snippets)}"
                            )
                    elif part_type == "file":
                        has_file = True

                if visible_texts:
                    text = self._truncate_turn_text("\n".join(visible_texts), 220)
                elif synthetic_texts:
                    joined_syn = self._truncate_turn_text(
                        "\n".join(synthetic_texts), 200
                    )
                    if joined_syn.lower().startswith(("[compaction]", "[synthetic]")):
                        text = self._truncate_turn_text(joined_syn, 220)
                    else:
                        text = self._truncate_turn_text(
                            f"[synthetic] {joined_syn}", 220
                        )
                elif has_compaction:
                    text = "[compaction]"
                elif has_file:
                    text = "[files attached]"
            self._turn_user_cache[cache_key] = text
            return text
        except Exception:
            self._turn_user_cache[cache_key] = ""
            return ""
        finally:
            conn.close()

    def _summarize_tool_payload(self, source: Any, max_length: int = 100) -> str:
        """Format compact human-readable tool input/output/error summary."""
        if source is None:
            return ""
        if isinstance(source, str):
            return self._truncate_turn_text(source, max_length)
        if isinstance(source, dict):
            cmd = source.get("command")
            if isinstance(cmd, str) and cmd.strip():
                return self._truncate_turn_text(cmd, max_length)

            pattern = source.get("pattern")
            path_val = (
                source.get("filePath")
                or source.get("path")
                or source.get("relative_path")
            )
            if (
                isinstance(pattern, str)
                and pattern.strip()
                and isinstance(path_val, str)
                and path_val.strip()
            ):
                return self._truncate_turn_text(
                    f"{pattern.strip()} ({path_val.strip()})", max_length
                )

            if isinstance(path_val, str) and path_val.strip():
                offset = source.get("offset")
                if isinstance(offset, int) and not isinstance(offset, bool):
                    return self._truncate_turn_text(
                        f"{path_val.strip()}:{offset}", max_length
                    )
                return self._truncate_turn_text(path_val, max_length)

            for key in (
                "pattern",
                "query",
                "name_path_pattern",
                "name_path",
                "qualified_name",
                "memory_name",
                "url",
                "description",
                "prompt",
                "id",
                "name",
                "message",
                "text",
            ):
                val = source.get(key)
                if isinstance(val, str) and val.strip():
                    return self._truncate_turn_text(val, max_length)
        return self._truncate_turn_text(source, max_length)

    def _extract_tool_parts_from_value(self, value: Any) -> List[Dict[str, str]]:
        """Extract tool-call summaries from nested raw message/part structures."""
        tools: List[Dict[str, str]] = []
        if isinstance(value, list):
            for item in value:
                tools.extend(self._extract_tool_parts_from_value(item))
            return tools
        if not isinstance(value, dict):
            return tools

        part_type = value.get("type") or value.get("kind")
        is_explicit_tool_part = part_type in {
            "tool",
            "tool_call",
            "tool-result",
            "tool_result",
        }
        tool_name = value.get("tool") or value.get("name") or value.get("toolName")
        is_implicit_tool_part = part_type is None and bool(
            value.get("tool")
            or value.get("toolName")
            or (
                value.get("name")
                and any(k in value for k in ("state", "status", "input"))
            )
        )
        if is_explicit_tool_part or is_implicit_tool_part:
            state_raw = value.get("state")
            state = state_raw if isinstance(state_raw, dict) else {}
            status = (
                value.get("status")
                or state.get("status")
                or (value.get("state") if isinstance(value.get("state"), str) else None)
            )
            summary_source = (
                value.get("text")
                or value.get("input")
                or value.get("output")
                or value.get("error")
                or state.get("input")
                or state.get("output")
                or state.get("error")
            )
            tools.append(
                {
                    "tool": str(tool_name or "unknown"),
                    "status": str(status or "unknown"),
                    "summary": self._summarize_tool_payload(summary_source, 100),
                }
            )
            return tools

        for key in ("content", "parts", "messages", "state"):
            child = value.get(key)
            if child is not value:
                tools.extend(self._extract_tool_parts_from_value(child))
        return tools

    def _load_sqlite_tool_parts_for_turn(
        self, turn: InteractionFile
    ) -> List[Dict[str, str]]:
        """Load SQLite part-table tool rows related to a selected message turn."""
        tools: List[Dict[str, str]] = []
        for payload in self._load_sqlite_part_payloads_for_turn(turn):
            tools.extend(self._extract_tool_parts_from_value(payload))
        return tools

    def _extract_turn_tool_summary(
        self, turn: InteractionFile, max_tools: int = 8
    ) -> List[Dict[str, str]]:
        """Extract a compact list of tools used by a selected turn."""
        path_str = str(getattr(turn, "file_path", "") or "")
        if "#keepalive:" in path_str or "#dcp:" in path_str:
            return []
        tools = self._extract_tool_parts_from_value(turn.raw_data or {})
        if not tools:
            tools = self._load_sqlite_tool_parts_for_turn(turn)
        if max_tools > 0:
            return tools[:max_tools]
        return tools

    def _format_tool_result_trigger(self, tools: List[Dict[str, str]]) -> str:
        """Format preceding assistant tool calls as a `Tool result(s)` trigger label."""
        if not tools:
            return "Tool results"
        if len(tools) == 1:
            name = str(tools[0].get("tool") or "").strip()
            status = str(tools[0].get("status") or "").strip().lower()
            if not name or name == "unknown":
                return "Tool results"
            if status == "error":
                return f"Tool result ({name}:err)"
            return f"Tool result ({name})"

        total = len(tools)
        err_count = sum(
            1
            for tool in tools
            if str(tool.get("status") or "").strip().lower() == "error"
        )
        counts: Dict[str, int] = {}
        for tool in tools:
            name = str(tool.get("tool") or "").strip()
            if not name or name == "unknown":
                continue
            counts[name] = counts.get(name, 0) + 1
        if not counts:
            return "Tool results"

        collapsed = ", ".join(
            f"{name} ×{count}" if count > 1 else name
            for name, count in counts.items()
        )
        err_part = f", {err_count} err" if err_count > 0 else ""
        prefix = f"Tool results ({total}{err_part}: "
        full = f"{prefix}{collapsed})"
        if len(full) <= 38:
            return full
        inner_budget = max(10, 38 - len(prefix) - 1)
        return f"{prefix}{self._truncate_turn_text(collapsed, inner_budget)})"

    def _load_sqlite_turn_trigger_for_turn(
        self, turn: InteractionFile
    ) -> Optional[str]:
        """Return `Tool result(s) ...` when `turn` immediately follows an assistant tool step."""
        path_str = str(getattr(turn, "file_path", "") or "")
        if "#keepalive:" in path_str or "#dcp:" in path_str:
            return None
        message_id = self._turn_message_id(turn)
        if not message_id:
            return None

        cache_key = f"{turn.session_id}:{message_id}"
        if cache_key in self._turn_trigger_cache:
            return self._turn_trigger_cache[cache_key]

        db_path = self._resolve_turn_db_path()
        if not db_path or not db_path.exists():
            self._turn_trigger_cache[cache_key] = None
            return None

        raw_time = (turn.raw_data or {}).get("_message_time_created")
        message_time: Optional[int] = None
        if raw_time is not None:
            try:
                message_time = int(raw_time)
            except (TypeError, ValueError):
                message_time = None

        conn = SQLiteProcessor._get_connection(db_path)
        try:
            schema = SQLiteProcessor._detect_schema_version(conn)
            if schema == "v2":
                seq_row = conn.execute(
                    """
                    SELECT seq
                    FROM session_message
                    WHERE session_id = ? AND id = ?
                    LIMIT 1
                    """,
                    (turn.session_id, message_id),
                ).fetchone()
                if seq_row is not None:
                    prev_row = conn.execute(
                        """
                        SELECT id, type, data
                        FROM session_message
                        WHERE session_id = ?
                          AND seq < ?
                          AND type NOT IN ('agent-switched', 'model-switched', 'location-switched', 'system')
                        ORDER BY seq DESC
                        LIMIT 1
                        """,
                        (turn.session_id, int(seq_row["seq"])),
                    ).fetchone()
                elif message_time is not None:
                    prev_row = conn.execute(
                        """
                        SELECT id, type, data
                        FROM session_message
                        WHERE session_id = ?
                          AND time_created <= ?
                          AND id != ?
                          AND type NOT IN ('agent-switched', 'model-switched', 'location-switched', 'system')
                        ORDER BY seq DESC, time_created DESC
                        LIMIT 1
                        """,
                        (turn.session_id, message_time, message_id),
                    ).fetchone()
                else:
                    prev_row = None

                if prev_row is not None and str(prev_row["type"] or "") == "assistant":
                    prev_msg_id = str(prev_row["id"])
                    prev_tools: List[Dict[str, str]] = []
                    if SQLiteProcessor._has_session_part_table(conn):
                        sp_rows = conn.execute(
                            """
                            SELECT data
                            FROM session_part
                            WHERE session_id = ?
                              AND message_id = ?
                              AND type = 'tool'
                            ORDER BY ordinal ASC
                            """,
                            (turn.session_id, prev_msg_id),
                        ).fetchall()
                        for sp_row in sp_rows:
                            try:
                                prev_tools.extend(
                                    self._extract_tool_parts_from_value(
                                        json.loads(sp_row["data"])
                                    )
                                )
                            except (json.JSONDecodeError, TypeError):
                                continue

                    prev_data: Any = None
                    try:
                        prev_data = json.loads(prev_row["data"])
                    except (json.JSONDecodeError, TypeError):
                        prev_data = None

                    if (
                        not prev_tools
                        and isinstance(prev_data, dict)
                        and isinstance(prev_data.get("content"), list)
                    ):
                        prev_tools.extend(
                            self._extract_tool_parts_from_value(prev_data["content"])
                        )

                    prev_finish = (
                        prev_data.get("finish") if isinstance(prev_data, dict) else None
                    )
                    if prev_tools or prev_finish == "tool-calls":
                        trigger = self._format_tool_result_trigger(prev_tools)
                        self._turn_trigger_cache[cache_key] = trigger
                        return trigger

                self._turn_trigger_cache[cache_key] = None
                return None

            raw_parent = (turn.raw_data or {}).get("parentID")
            parent_id = (
                raw_parent.strip()
                if isinstance(raw_parent, str) and raw_parent.strip()
                else None
            )
            if not parent_id or message_time is None:
                cur_row = conn.execute(
                    """
                    SELECT time_created,
                           CASE WHEN json_valid(data) = 1
                                THEN json_extract(data, '$.parentID')
                           END AS parent_id
                    FROM message
                    WHERE session_id = ? AND id = ?
                    LIMIT 1
                    """,
                    (turn.session_id, message_id),
                ).fetchone()
                if cur_row is not None:
                    if message_time is None and cur_row["time_created"] is not None:
                        try:
                            message_time = int(cur_row["time_created"])
                        except (TypeError, ValueError):
                            message_time = None
                    if (
                        not parent_id
                        and isinstance(cur_row["parent_id"], str)
                        and cur_row["parent_id"].strip()
                    ):
                        parent_id = cur_row["parent_id"].strip()

            if parent_id:
                if message_time is not None:
                    prev_v1 = conn.execute(
                        """
                        SELECT id, data
                        FROM message
                        WHERE session_id = ?
                          AND id != ?
                          AND json_valid(data) = 1
                          AND json_extract(data, '$.role') = 'assistant'
                          AND json_extract(data, '$.parentID') = ?
                          AND (time_created < ? OR (time_created = ? AND id < ?))
                        ORDER BY time_created DESC, id DESC
                        LIMIT 1
                        """,
                        (
                            turn.session_id,
                            message_id,
                            parent_id,
                            message_time,
                            message_time,
                            message_id,
                        ),
                    ).fetchone()
                else:
                    prev_v1 = conn.execute(
                        """
                        SELECT id, data
                        FROM message
                        WHERE session_id = ?
                          AND id < ?
                          AND json_valid(data) = 1
                          AND json_extract(data, '$.role') = 'assistant'
                          AND json_extract(data, '$.parentID') = ?
                        ORDER BY id DESC
                        LIMIT 1
                        """,
                        (turn.session_id, message_id, parent_id),
                    ).fetchone()

                if prev_v1 is not None:
                    prev_msg_id = str(prev_v1["id"])
                    prev_tools = []
                    part_rows = conn.execute(
                        """
                        SELECT data
                        FROM part
                        WHERE session_id = ? AND message_id = ?
                        ORDER BY time_created ASC, id ASC
                        """,
                        (turn.session_id, prev_msg_id),
                    ).fetchall()
                    for part_row in part_rows:
                        try:
                            prev_tools.extend(
                                self._extract_tool_parts_from_value(
                                    json.loads(part_row["data"])
                                )
                            )
                        except (json.JSONDecodeError, TypeError):
                            continue
                    if not prev_tools:
                        try:
                            prev_v1_data = json.loads(prev_v1["data"])
                            prev_tools.extend(
                                self._extract_tool_parts_from_value(prev_v1_data)
                            )
                        except (json.JSONDecodeError, TypeError):
                            pass
                    trigger = self._format_tool_result_trigger(prev_tools)
                    self._turn_trigger_cache[cache_key] = trigger
                    return trigger

            self._turn_trigger_cache[cache_key] = None
            return None
        except Exception:
            self._turn_trigger_cache[cache_key] = None
            return None
        finally:
            conn.close()

    def _format_v2_user_row_text(self, msg_type: str, data_str: Any) -> str:
        """Format a SQLite v2 user/synthetic/compaction/shell row into compact trigger text."""
        try:
            payload = json.loads(data_str)
        except (json.JSONDecodeError, TypeError):
            return ""
        snippets = self._extract_text_from_value(payload)
        if msg_type == "user":
            text = self._truncate_turn_text("\n".join(snippets), 220)
            if (
                not text
                and isinstance(payload, dict)
                and isinstance(payload.get("files"), list)
                and len(payload["files"]) > 0
            ):
                text = "[files attached]"
            return text
        if not snippets and isinstance(payload, dict):
            for extra_key in ("command", "summary", "reason", "prompt"):
                extra_val = payload.get(extra_key)
                if isinstance(extra_val, str) and extra_val.strip():
                    snippets.append(extra_val)
                    break
        body = self._truncate_turn_text("\n".join(snippets), 200)
        prefix = f"[{msg_type}]"
        if body:
            return self._truncate_turn_text(
                body if body.lower().startswith(prefix) else f"{prefix} {body}",
                220,
            )
        return prefix

    def _prefetch_sqlite_turn_caches(
        self, page_turns: Sequence[InteractionFile]
    ) -> None:
        """Batch-populate v2 part, user, and trigger caches for ``page_turns`` in 1 connection."""
        for helper_name in (
            "_load_sqlite_part_payloads_for_turn",
            "_load_sqlite_text_parts_for_turn",
            "_load_sqlite_tool_parts_for_turn",
            "_load_sqlite_user_text_for_turn",
            "_load_sqlite_turn_trigger_for_turn",
        ):
            if helper_name in self.__dict__:
                return
            if getattr(type(self), helper_name, None) is not _ORIG_LIVE_MONITOR_METHODS.get(
                helper_name
            ):
                return

        need_parts: List[Tuple[str, str, str]] = []
        need_user: List[Tuple[str, str, str, Optional[int]]] = []
        need_trig: List[Tuple[str, str, str, Optional[int]]] = []

        for turn in page_turns:
            if not isinstance(turn, InteractionFile):
                continue
            path_str = str(getattr(turn, "file_path", "") or "")
            if "#keepalive:" in path_str or "#dcp:" in path_str:
                continue
            mid = self._turn_message_id(turn)
            if not mid:
                continue
            sid = str(turn.session_id)
            raw = turn.raw_data or {}
            has_inline_content = (
                isinstance(raw.get("content"), list) and len(raw["content"]) > 0
            )
            part_key = (
                f"{sid}:{mid}:"
                f"{raw.get('_message_time_updated')}:{turn.tokens.total}:{turn.finish_reason}"
            )
            if not has_inline_content and part_key not in self._turn_part_cache:
                need_parts.append((sid, mid, part_key))

            ut_key = f"{sid}:{mid}"
            raw_time = raw.get("_message_time_created")
            msg_time: Optional[int] = None
            if raw_time is not None:
                try:
                    msg_time = int(raw_time)
                except (TypeError, ValueError):
                    msg_time = None
            if ut_key not in self._turn_user_cache:
                need_user.append((sid, mid, ut_key, msg_time))
            if ut_key not in self._turn_trigger_cache:
                need_trig.append((sid, mid, ut_key, msg_time))

        if not need_parts and not need_user and not need_trig:
            return

        db_path = self._resolve_turn_db_path()
        if not db_path or not db_path.exists():
            return

        conn = SQLiteProcessor._get_connection(db_path)
        try:
            if SQLiteProcessor._detect_schema_version(conn) != "v2":
                return
            has_sp = SQLiteProcessor._has_session_part_table(conn)

            if need_parts:
                part_pairs = list({(sid, mid) for sid, mid, _ in need_parts})
                payloads_by_pair: Dict[Tuple[str, str], List[Any]] = {
                    pair: [] for pair in part_pairs
                }
                p_sids = list({sid for sid, _ in part_pairs})
                p_mids = list({mid for _, mid in part_pairs})
                s_ph = ",".join("?" for _ in p_sids)
                m_ph = ",".join("?" for _ in p_mids)
                if has_sp:
                    for prow in conn.execute(
                        f"""
                        SELECT session_id, message_id,
                               CASE WHEN json_valid(data) = 1
                                    THEN json_remove(data, '$.native', '$.snapshot')
                                    ELSE data END AS data
                        FROM session_part
                        WHERE session_id IN ({s_ph}) AND message_id IN ({m_ph})
                        ORDER BY session_id, message_id, ordinal ASC
                        """,
                        p_sids + p_mids,
                    ):
                        pair = (str(prow["session_id"]), str(prow["message_id"]))
                        if pair not in payloads_by_pair:
                            continue
                        try:
                            payloads_by_pair[pair].append(json.loads(prow["data"]))
                        except (json.JSONDecodeError, TypeError):
                            continue

                missing_pairs = [
                    pair for pair, plist in payloads_by_pair.items() if not plist
                ]
                if missing_pairs:
                    ms_sids = list({sid for sid, _ in missing_pairs})
                    ms_mids = list({mid for _, mid in missing_pairs})
                    ms_s_ph = ",".join("?" for _ in ms_sids)
                    ms_m_ph = ",".join("?" for _ in ms_mids)
                    missing_set = set(missing_pairs)
                    for mrow in conn.execute(
                        f"""
                        SELECT session_id, id,
                               CASE WHEN json_valid(data) = 1 AND json_type(data, '$.content') = 'array'
                                    THEN json_extract(data, '$.content') END AS content_json
                        FROM session_message
                        WHERE session_id IN ({ms_s_ph}) AND id IN ({ms_m_ph})
                        """,
                        ms_sids + ms_mids,
                    ):
                        pair = (str(mrow["session_id"]), str(mrow["id"]))
                        if pair not in missing_set or not mrow["content_json"]:
                            continue
                        try:
                            content_val = json.loads(mrow["content_json"])
                        except (json.JSONDecodeError, TypeError):
                            continue
                        if isinstance(content_val, list):
                            payloads_by_pair[pair].extend(content_val)

                for sid, mid, part_key in need_parts:
                    self._turn_part_cache[part_key] = payloads_by_pair[(sid, mid)]

            ut_pairs = list(
                {(sid, mid) for sid, mid, _, _ in need_user}
                | {(sid, mid) for sid, mid, _, _ in need_trig}
            )
            seq_by_pair: Dict[Tuple[str, str], int] = {}
            if ut_pairs:
                u_sids = list({sid for sid, _ in ut_pairs})
                u_mids = list({mid for _, mid in ut_pairs})
                us_ph = ",".join("?" for _ in u_sids)
                um_ph = ",".join("?" for _ in u_mids)
                for srow in conn.execute(
                    f"""
                    SELECT session_id, id, seq
                    FROM session_message
                    WHERE session_id IN ({us_ph}) AND id IN ({um_ph})
                    """,
                    u_sids + u_mids,
                ):
                    if srow["seq"] is not None:
                        seq_by_pair[(str(srow["session_id"]), str(srow["id"]))] = int(
                            srow["seq"]
                        )

            for sid, mid, ut_key, msg_time in need_user:
                if ut_key in self._turn_user_cache:
                    continue
                seq_val = seq_by_pair.get((sid, mid))
                if seq_val is not None:
                    urow = conn.execute(
                        """
                        SELECT type,
                               CASE WHEN json_valid(data) = 1
                                    THEN json_remove(data, '$.native', '$.snapshot')
                                    ELSE data END AS data
                        FROM session_message
                        WHERE session_id = ?
                          AND seq < ?
                          AND type IN ('user', 'synthetic', 'compaction', 'shell')
                          AND json_valid(data) = 1
                        ORDER BY seq DESC
                        LIMIT 1
                        """,
                        (sid, seq_val),
                    ).fetchone()
                elif msg_time is not None:
                    urow = conn.execute(
                        """
                        SELECT type,
                               CASE WHEN json_valid(data) = 1
                                    THEN json_remove(data, '$.native', '$.snapshot')
                                    ELSE data END AS data
                        FROM session_message
                        WHERE session_id = ?
                          AND time_created <= ?
                          AND id != ?
                          AND type IN ('user', 'synthetic', 'compaction', 'shell')
                          AND json_valid(data) = 1
                        ORDER BY seq DESC, time_created DESC
                        LIMIT 1
                        """,
                        (sid, msg_time, mid),
                    ).fetchone()
                else:
                    urow = None

                if urow is None:
                    self._turn_user_cache[ut_key] = ""
                else:
                    self._turn_user_cache[ut_key] = self._format_v2_user_row_text(
                        str(urow["type"] or "user"), urow["data"]
                    )

            pending_asst_triggers: List[Tuple[str, str, str, Any]] = []
            for sid, mid, ut_key, msg_time in need_trig:
                if ut_key in self._turn_trigger_cache:
                    continue
                seq_val = seq_by_pair.get((sid, mid))
                if seq_val is not None:
                    prow = conn.execute(
                        """
                        SELECT id, type,
                               CASE WHEN json_valid(data) = 1
                                    THEN json_remove(data, '$.native', '$.snapshot')
                                    ELSE data END AS data
                        FROM session_message
                        WHERE session_id = ?
                          AND seq < ?
                          AND type NOT IN ('agent-switched', 'model-switched', 'location-switched', 'system')
                        ORDER BY seq DESC
                        LIMIT 1
                        """,
                        (sid, seq_val),
                    ).fetchone()
                elif msg_time is not None:
                    prow = conn.execute(
                        """
                        SELECT id, type,
                               CASE WHEN json_valid(data) = 1
                                    THEN json_remove(data, '$.native', '$.snapshot')
                                    ELSE data END AS data
                        FROM session_message
                        WHERE session_id = ?
                          AND time_created <= ?
                          AND id != ?
                          AND type NOT IN ('agent-switched', 'model-switched', 'location-switched', 'system')
                        ORDER BY seq DESC, time_created DESC
                        LIMIT 1
                        """,
                        (sid, msg_time, mid),
                    ).fetchone()
                else:
                    prow = None

                if prow is not None and str(prow["type"] or "") == "assistant":
                    pending_asst_triggers.append(
                        (ut_key, sid, str(prow["id"]), prow["data"])
                    )
                else:
                    self._turn_trigger_cache[ut_key] = None

            if pending_asst_triggers:
                prev_tools_by_pair: Dict[Tuple[str, str], List[Dict[str, str]]] = {
                    (sid, prev_mid): []
                    for _, sid, prev_mid, _ in pending_asst_triggers
                }
                if has_sp:
                    pt_sids = list({sid for _, sid, _, _ in pending_asst_triggers})
                    pt_mids = list({prev_mid for _, _, prev_mid, _ in pending_asst_triggers})
                    pts_ph = ",".join("?" for _ in pt_sids)
                    ptm_ph = ",".join("?" for _ in pt_mids)
                    for sp_row in conn.execute(
                        f"""
                        SELECT session_id, message_id,
                               CASE WHEN json_valid(data) = 1
                                    THEN json_remove(data, '$.native', '$.snapshot')
                                    ELSE data END AS data
                        FROM session_part
                        WHERE session_id IN ({pts_ph})
                          AND message_id IN ({ptm_ph})
                          AND type = 'tool'
                        ORDER BY session_id, message_id, ordinal ASC
                        """,
                        pt_sids + pt_mids,
                    ):
                        pair = (str(sp_row["session_id"]), str(sp_row["message_id"]))
                        if pair not in prev_tools_by_pair:
                            continue
                        try:
                            prev_tools_by_pair[pair].extend(
                                self._extract_tool_parts_from_value(
                                    json.loads(sp_row["data"])
                                )
                            )
                        except (json.JSONDecodeError, TypeError):
                            continue

                for ut_key, sid, prev_mid, prev_data_str in pending_asst_triggers:
                    prev_tools = list(prev_tools_by_pair.get((sid, prev_mid), ()))
                    prev_data: Any = None
                    try:
                        prev_data = json.loads(prev_data_str)
                    except (json.JSONDecodeError, TypeError):
                        prev_data = None
                    if (
                        not prev_tools
                        and isinstance(prev_data, dict)
                        and isinstance(prev_data.get("content"), list)
                    ):
                        prev_tools.extend(
                            self._extract_tool_parts_from_value(prev_data["content"])
                        )
                    prev_finish = (
                        prev_data.get("finish") if isinstance(prev_data, dict) else None
                    )
                    if prev_tools or prev_finish == "tool-calls":
                        self._turn_trigger_cache[ut_key] = (
                            self._format_tool_result_trigger(prev_tools)
                        )
                    else:
                        self._turn_trigger_cache[ut_key] = None
        except Exception:
            return
        finally:
            conn.close()

    def _format_turn_time(self, timestamp: float) -> str:
        """Format a turn timestamp for compact picker/detail display."""
        if timestamp <= 0:
            return "unknown"
        return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")

    def _format_turn_duration(self, duration_ms: Optional[int]) -> str:
        """Format an optional turn duration."""
        if duration_ms is None:
            return "unknown"
        return self.dashboard_ui.format_duration(duration_ms)

    @staticmethod
    def _fmt_mmss(seconds: int) -> str:
        """Format non-negative seconds as ``Ys``, ``Xm YYs``, or ``Xh YYm``."""
        secs = max(0, int(seconds))
        if secs < 60:
            return f"{secs}s"
        mins, rem = divmod(secs, 60)
        if mins < 60:
            return f"{mins}m {rem:02d}s"
        hours, rem_m = divmod(mins, 60)
        return f"{hours}h {rem_m:02d}m"

    @staticmethod
    def _fmt_overview_compact_tokens(count: int) -> str:
        """Format token counts compactly (``249.9k``, ``1.2M``) for overview KPIs."""
        n = max(0, int(count))
        if n >= 1_000_000:
            return f"{n / 1_000_000:.1f}M"
        if n >= 10_000:
            return f"{n / 1_000:.1f}k"
        return f"{n:,}"

    def _build_recent_turns_overview_panel(
        self,
        workflow: Any,
        all_descriptors: Sequence[Dict[str, Any]],
        completed_turn_counts: Optional[Dict[str, int]] = None,
        *,
        console_width: Optional[int] = None,
        console_height: Optional[int] = None,
        now_ts: Optional[float] = None,
    ) -> Panel:
        """Build the ``Session Overview`` header panel rendered above Recent Turns.

        Invariants, Threading & Error Behavior:
            - Pure read-only renderable builder that never mutates terminal state or
              touches SQLite; safe to test headlessly via ``rich.console.Console``.
            - Supports SQLite workflow dicts, ``SessionWorkflow``/``WorkflowWrapper``
              instances, and lightweight ``SimpleNamespace`` test doubles without raising.
            - Escapes / wraps dynamic strings in literal ``Text`` objects so bracketed
              session titles, project names, or ``[keepalive]`` badges never trigger Rich
              markup parsing errors or style injection.
        """
        if now_ts is None:
            ref_ts = time.time()
            ref_dt = datetime.fromtimestamp(ref_ts)
        elif isinstance(now_ts, datetime):
            ref_dt = now_ts
            ref_ts = now_ts.timestamp()
        else:
            ref_ts = float(now_ts)
            ref_dt = datetime.fromtimestamp(ref_ts)

        effective_width: Optional[int] = None
        if console_width is not None:
            effective_width = max(1, int(console_width))
        elif isinstance(self.console, Console) and (
            self.console.is_terminal
            or getattr(self.console, "_width", None) is not None
        ):
            effective_width = self.console.size.width

        effective_height: Optional[int] = None
        if console_height is not None:
            effective_height = max(1, int(console_height))
        elif isinstance(self.console, Console) and (
            self.console.is_terminal
            or getattr(self.console, "_height", None) is not None
        ):
            effective_height = self.console.size.height

        compact_height = effective_height is not None and effective_height < 24
        compact_model = effective_width is not None and effective_width < 135
        compact_kpi = effective_width is not None and effective_width < 140

        sessions = self._get_workflow_sessions(workflow)
        main_session = (
            workflow.get("main_session")
            if isinstance(workflow, dict)
            else getattr(workflow, "main_session", None)
        )
        if main_session is None and sessions:
            main_session = sessions[0]

        all_turns_files: List[InteractionFile] = []
        for session in sessions:
            sess_files = getattr(session, "non_zero_token_files", None)
            if sess_files is None:
                raw_files = getattr(session, "files", None) or ()
                sess_files = [
                    f
                    for f in raw_files
                    if isinstance(f, InteractionFile) and f.tokens.total > 0
                ]
            for f in sess_files:
                if isinstance(f, InteractionFile):
                    all_turns_files.append(f)

        if not all_turns_files:
            for d in all_descriptors:
                cand_turn = d.get("turn")
                if isinstance(cand_turn, InteractionFile) and cand_turn.tokens.total > 0:
                    all_turns_files.append(cand_turn)

        raw_id = (
            workflow.get("workflow_id")
            if isinstance(workflow, dict)
            else getattr(workflow, "workflow_id", None)
        )
        if not raw_id and main_session is not None:
            raw_id = getattr(main_session, "session_id", None)
        if not raw_id and all_descriptors:
            raw_id = all_descriptors[0].get("session_id")
        raw_id_str = str(raw_id or "unknown")
        short_id = (
            raw_id_str[:12]
            if raw_id_str.startswith("ses_") or len(raw_id_str) <= 12
            else raw_id_str[:8]
        )

        raw_proj = (
            workflow.get("project_name")
            if isinstance(workflow, dict)
            else getattr(workflow, "project_name", None)
        )
        if (not raw_proj or raw_proj == "Unknown") and main_session is not None:
            cand_proj = getattr(main_session, "project_name", None)
            if cand_proj and cand_proj != "Unknown":
                raw_proj = cand_proj
        if not raw_proj or raw_proj == "Unknown":
            for s in sessions:
                cand_proj = getattr(s, "project_name", None)
                if cand_proj and cand_proj != "Unknown":
                    raw_proj = cand_proj
                    break
        if not raw_proj or raw_proj == "Unknown":
            for f in all_turns_files:
                if f.project_name and f.project_name != "Unknown":
                    raw_proj = f.project_name
                    break
        project_name = str(raw_proj or "Unknown")

        project_path: Optional[str] = None
        wf_pp = (
            workflow.get("project_path")
            if isinstance(workflow, dict)
            else getattr(workflow, "project_path", None)
        )
        if isinstance(wf_pp, str) and wf_pp.strip():
            project_path = wf_pp.strip()
        if not project_path and main_session is not None:
            main_files = (
                getattr(main_session, "files", None)
                or getattr(main_session, "non_zero_token_files", None)
                or ()
            )
            main_paths = [
                str(f.project_path).strip()
                for f in main_files
                if getattr(f, "project_path", None) and str(f.project_path).strip()
            ]
            if main_paths:
                project_path = Counter(main_paths).most_common(1)[0][0]
        if not project_path:
            all_paths = [
                str(f.project_path).strip()
                for f in all_turns_files
                if getattr(f, "project_path", None) and str(f.project_path).strip()
            ]
            if all_paths:
                project_path = Counter(all_paths).most_common(1)[0][0]
        workspace_str = project_path or "—"
        if len(workspace_str) > 56:
            workspace_str = "…" + workspace_str[-55:]

        total_sub_count = max(0, len(sessions) - 1)
        if main_session is not None:
            main_sid = getattr(main_session, "session_id", None)
            sub_sessions = [
                s
                for s in sessions
                if s is not main_session
                and (main_sid is None or getattr(s, "session_id", None) != main_sid)
            ]
            if len(sub_sessions) != total_sub_count and len(sessions) > 1:
                sub_sessions = list(sessions[1:])
        else:
            sub_sessions = list(sessions[1:])
        active_sub_count = sum(
            1
            for s in sub_sessions
            if bool(getattr(s, "non_zero_token_files", None))
        )

        raw_title: Optional[str] = None
        if main_session is not None:
            cand_title = getattr(main_session, "session_title", None)
            if isinstance(cand_title, str) and cand_title.strip():
                raw_title = cand_title.strip()
        if not raw_title:
            cand_title = (
                workflow.get("display_title")
                if isinstance(workflow, dict)
                else (
                    getattr(workflow, "session_title", None)
                    or getattr(workflow, "display_title", None)
                )
            )
            if isinstance(cand_title, str) and cand_title.strip():
                raw_title = cand_title.strip()
        if not raw_title and main_session is not None:
            cand_title = getattr(main_session, "display_title", None)
            if isinstance(cand_title, str) and cand_title.strip():
                raw_title = cand_title.strip()
        title_str = " ".join((raw_title or "—").split()) or "—"
        if len(title_str) > 80:
            title_str = title_str[:79].rstrip() + "…"

        if completed_turn_counts is not None:
            raw_prompts = self._completed_turn_summary(completed_turn_counts)
            prompts_cell: Any = (
                raw_prompts if isinstance(raw_prompts, Text) else Text(str(raw_prompts))
            )
            if compact_height and isinstance(prompts_cell, Text) and "\n" in prompts_cell.plain:
                prompts_cell = prompts_cell.split("\n")[0]
        else:
            if (
                main_session is not None
                and getattr(main_session, "interaction_count", None) is not None
            ):
                inter_count = int(main_session.interaction_count)
            elif main_session is not None:
                inter_count = len(
                    getattr(main_session, "files", None)
                    or getattr(main_session, "non_zero_token_files", None)
                    or ()
                )
            else:
                inter_count = len(all_descriptors)
            prompts_cell = Text(f"{inter_count:,} interactions", style="dim")

        indexed_all = list(enumerate(all_turns_files))
        non_sidecar_all = [
            (idx, t)
            for idx, t in indexed_all
            if not self._is_keepalive_turn(t) and not self._is_dcp_sidecar_turn(t)
        ]
        latest_non_sidecar: Optional[InteractionFile] = None
        if non_sidecar_all:
            latest_non_sidecar = max(
                non_sidecar_all,
                key=lambda item: (self._get_turn_activity_ts(item[1]), item[0]),
            )[1]
        elif indexed_all:
            latest_non_sidecar = max(
                indexed_all,
                key=lambda item: (self._get_turn_activity_ts(item[1]), item[0]),
            )[1]

        active_model_str = (
            latest_non_sidecar.display_model
            if latest_non_sidecar is not None and latest_non_sidecar.display_model
            else "Unknown"
        )
        if compact_model and active_model_str != "Unknown":
            active_model_str = (
                FileProcessor.compact_model_id(active_model_str) or active_model_str
            )

        root_turns: List[InteractionFile] = []
        if main_session is not None:
            raw_root_nz = getattr(main_session, "non_zero_token_files", None)
            if raw_root_nz is None:
                raw_root_files = getattr(main_session, "files", None) or ()
                raw_root_nz = [
                    f
                    for f in raw_root_files
                    if isinstance(f, InteractionFile) and f.tokens.total > 0
                ]
            root_turns = [f for f in raw_root_nz if isinstance(f, InteractionFile)]

        indexed_root = list(enumerate(root_turns))
        non_sidecar_root = [
            (idx, t)
            for idx, t in indexed_root
            if not self._is_keepalive_turn(t) and not self._is_dcp_sidecar_turn(t)
        ]
        warm_ka_root = [
            (idx, t)
            for idx, t in indexed_root
            if self._is_keepalive_turn(t) and t.tokens.cache_read > 0
        ]
        last_asst_pair = (
            max(
                non_sidecar_root,
                key=lambda item: (self._get_turn_activity_ts(item[1]), item[0]),
            )
            if non_sidecar_root
            else None
        )
        last_ka_pair = (
            max(
                warm_ka_root,
                key=lambda item: (self._get_turn_activity_ts(item[1]), item[0]),
            )
            if warm_ka_root
            else None
        )

        anchor_turn: Optional[InteractionFile] = None
        anchor_ts = 0.0
        warmed_by_keepalive = False
        if last_ka_pair is not None:
            ka_idx, ka_turn = last_ka_pair
            ka_ts = self._get_turn_activity_ts(ka_turn)
            if last_asst_pair is None:
                anchor_turn = ka_turn
                anchor_ts = ka_ts
                warmed_by_keepalive = True
            else:
                asst_idx, asst_turn = last_asst_pair
                asst_ts = self._get_turn_activity_ts(asst_turn)
                if (ka_ts, ka_idx) > (asst_ts, asst_idx):
                    anchor_turn = ka_turn
                    anchor_ts = ka_ts
                    warmed_by_keepalive = True
                else:
                    anchor_turn = asst_turn
                    anchor_ts = asst_ts
        elif last_asst_pair is not None:
            _, anchor_turn = last_asst_pair
            anchor_ts = self._get_turn_activity_ts(anchor_turn)

        if anchor_turn is None or anchor_ts <= 0.0:
            cache_ttl_cell = Text("— (no turns yet)", style="dim")
        else:
            ttl_turn = anchor_turn
            if (
                warmed_by_keepalive
                and last_asst_pair is not None
                and (not ttl_turn.model_id or ttl_turn.model_id == "unknown")
            ):
                ttl_turn = last_asst_pair[1]
            ttl_s = estimate_cache_ttl_seconds(
                ttl_turn.provider_id,
                ttl_turn.model_id,
                self._extract_turn_variant(ttl_turn),
            )
            idle_s = max(0, int(ref_ts - anchor_ts))
            rem_s = ttl_s - idle_s
            mmss = self._fmt_mmss(idle_s)
            ttl_lbl = (
                f"~{ttl_s // 60}m{ttl_s % 60:02d}s"
                if ttl_s % 60
                else f"~{ttl_s // 60}m"
            )
            ka_tag = " [keepalive]" if warmed_by_keepalive else ""
            if rem_s > 45:
                rem_mmss = self._fmt_mmss(rem_s)
                cache_ttl_cell = Text(
                    f"WARM · idle {mmss} · ~{rem_mmss} left ({ttl_lbl} TTL){ka_tag}",
                    style="status.success",
                )
            elif rem_s > 0:
                rem_mmss = self._fmt_mmss(rem_s)
                cache_ttl_cell = Text(
                    f"EXPIRING · idle {mmss} · ~{rem_mmss} left ({ttl_lbl} TTL){ka_tag}",
                    style="status.warning",
                )
            else:
                cache_ttl_cell = Text(
                    f"COLD · idle {mmss} (expired >{ttl_lbl} TTL)",
                    style="status.error",
                )

        total_turns = len(all_descriptors)
        full_misses = sum(
            1
            for d in all_descriptors
            if bool(
                d.get(
                    "is_cache_miss",
                    (
                        int(d.get("tokens_input", 0) or 0) > 0
                        or int(d.get("tokens_cache_write", 0) or 0) > 0
                    )
                    and int(d.get("tokens_cache_read", 0) or 0) == 0,
                )
            )
        )
        partial_misses = sum(
            1 for d in all_descriptors if bool(d.get("is_partial_miss", False))
        )
        excess_total = sum(
            (
                d.get("miss_excess_cost", Decimal("0")) or Decimal("0")
                for d in all_descriptors
            ),
            Decimal("0"),
        )
        if partial_misses > 0 or excess_total > Decimal("0"):
            excess_fmt = self.dashboard_ui._fmt_cost(excess_total)
            misses_str = (
                f"{full_misses} full, {partial_misses} partial / {total_turns} turns "
                f"(+{excess_fmt})"
            )
        else:
            misses_str = f"{full_misses} / {total_turns} turns"

        if full_misses > 1:
            misses_style = "status.error"
        elif full_misses == 1 or partial_misses > 0:
            misses_style = "status.warning"
        else:
            misses_style = "status.success"

        meta = Table.grid(padding=(0, 2), expand=True)
        meta.add_column(style="dashboard.project", no_wrap=True)
        meta.add_column(
            ratio=1,
            no_wrap=compact_height,
            overflow="ellipsis" if compact_height else "fold",
        )
        meta.add_column(style="dashboard.project", no_wrap=True)
        meta.add_column(
            ratio=1,
            no_wrap=compact_height,
            overflow="ellipsis" if compact_height else "fold",
        )

        meta.add_row(
            "Session",
            Text(f"{short_id} ({project_name})", style="dashboard.session"),
            "Model",
            Text(active_model_str, style="table.row.model"),
        )
        meta.add_row(
            "Workspace",
            Text(workspace_str, style="dim"),
            "Subagents",
            Text(f"{active_sub_count} active / {total_sub_count} total"),
        )
        meta.add_row(
            "Title",
            Text(title_str),
            "Prompts",
            prompts_cell,
        )
        meta.add_row(
            "Cache TTL",
            cache_ttl_cell,
            "Misses",
            Text(misses_str, style=misses_style),
        )

        calls_count = len(all_turns_files)
        uncached_in = sum(t.tokens.input for t in all_turns_files)
        cache_read = sum(t.tokens.cache_read for t in all_turns_files)
        cache_write = sum(t.tokens.cache_write for t in all_turns_files)
        output_tok = sum(t.tokens.output for t in all_turns_files)
        reasoning_tok = sum(t.tokens.reasoning for t in all_turns_files)
        total_tok = sum(t.tokens.total for t in all_turns_files)
        prompt_total = uncached_in + cache_read + cache_write

        if prompt_total > 0:
            cache_pct = (cache_read / prompt_total) * 100.0
            if cache_pct >= 85.0:
                cache_pct_style = "status.success"
            elif cache_pct >= 50.0:
                cache_pct_style = "status.warning"
            else:
                cache_pct_style = "status.error"
            cache_pct_cell = Text(f"{cache_pct:.1f}%", style=cache_pct_style)
        else:
            cache_pct_cell = Text("—", style="dim")

        latest_ctx = (
            latest_non_sidecar.tokens.prompt_tokens
            if latest_non_sidecar is not None
            else 0
        )
        peak_ctx = max((t.tokens.total for t in all_turns_files), default=0)
        ctx_str = (
            f"{self._fmt_overview_compact_tokens(latest_ctx)} / "
            f"{self._fmt_overview_compact_tokens(peak_ctx)}"
        )

        total_cost = Decimal("0.0")
        for t in all_turns_files:
            try:
                total_cost += t.calculate_cost(self.pricing_data)
            except (TypeError, ValueError, AttributeError):
                pass
        cost_str = self.dashboard_ui._fmt_cost(total_cost)

        fmt_kpi_tok = (
            self._fmt_overview_compact_tokens
            if compact_kpi
            else (lambda n: f"{int(n):,}")
        )

        kpis = Table.grid(padding=(0, 2), expand=True)
        for _ in range(10):
            kpis.add_column(justify="right", no_wrap=True)

        kpis.add_row(
            Text("Calls", style="dim"),
            Text("In" if compact_kpi else "Uncached In", style="dim"),
            Text("C.Read" if compact_kpi else "Cache Read", style="dim"),
            Text("C.Write" if compact_kpi else "Cache Write", style="dim"),
            Text("Cache%" if compact_kpi else "Cache %", style="dim"),
            Text("Out" if compact_kpi else "Output", style="dim"),
            Text("Think" if compact_kpi else "Reasoning", style="dim"),
            Text("Total" if compact_kpi else "Total Tokens", style="dim"),
            Text("Ctx" if compact_kpi else "Latest / Peak Ctx", style="dim"),
            Text("Cost" if compact_kpi else "Est. Cost", style="dim"),
        )
        kpis.add_row(
            Text(f"{calls_count:,}", style="metric.value"),
            Text(fmt_kpi_tok(uncached_in), style="metric.tokens"),
            Text(fmt_kpi_tok(cache_read), style="status.success"),
            Text(fmt_kpi_tok(cache_write), style="status.info"),
            cache_pct_cell,
            Text(fmt_kpi_tok(output_tok), style="dashboard.info"),
            Text(fmt_kpi_tok(reasoning_tok), style="dashboard.title"),
            Text(fmt_kpi_tok(total_tok), style="metric.value"),
            Text(ctx_str, style="table.row.tokens"),
            Text(cost_str, style="metric.cost"),
        )

        body = Group(meta, kpis) if compact_height else Group(meta, Text(""), kpis)
        return Panel(
            body,
            title=f"OpenCode Live Monitor  •  updated {ref_dt.strftime('%H:%M:%S')}",
            title_align="left",
            border_style="dashboard.border",
        )

    def _build_recent_turn_picker_table(
        self,
        descriptors: List[Dict[str, Any]],
        title: str,
        page: int = 0,
        page_size: int = RECENT_TURN_PAGE_SIZE,
        refresh_interval: Optional[int] = None,
        active_filter: Optional[str] = None,
        console_width: Optional[int] = None,
    ) -> Table:
        """Build the live Recent Turns renderable, marking cache misses explicitly."""
        page_size = max(1, int(page_size))
        total_pages = max(1, (len(descriptors) + page_size - 1) // page_size)
        page = max(0, min(page, total_pages - 1))
        page_start = page * page_size
        page_descriptors = descriptors[page_start : page_start + page_size]
        filter_suffix = f" — {active_filter}" if active_filter else ""

        effective_width: Optional[int] = None
        if console_width is not None:
            effective_width = max(1, int(console_width))
        elif isinstance(self.console, Console) and (
            self.console.is_terminal or getattr(self.console, "_width", None) is not None
        ):
            effective_width = self.console.size.width

        compact_models = effective_width is not None and effective_width < 155
        compact_metrics = effective_width is not None and effective_width < 135
        tight_padding = effective_width is not None and effective_width < 115
        agent_max_width = (
            (10 if tight_padding else 12)
            if compact_metrics
            else (16 if compact_models else None)
        )
        model_max_width = (
            (15 if tight_padding else 18)
            if compact_metrics
            else (22 if compact_models else None)
        )

        table = Table(
            title=f"{title}{filter_suffix} (page {page + 1}/{total_pages}, {len(descriptors)} turns)",
            show_header=True,
            expand=True,
            padding=(0, 0) if tight_padding else (0, 1),
        )
        table.add_column("#", justify="right", style="metric.value", no_wrap=True)
        table.add_column("When", style="table.row.time", no_wrap=True)
        table.add_column(
            "Agent",
            style="dashboard.info",
            no_wrap=True,
            overflow="ellipsis",
            max_width=agent_max_width,
        )
        table.add_column(
            "Model",
            style="table.row.main",
            no_wrap=True,
            overflow="ellipsis",
            max_width=model_max_width,
        )
        table.add_column("Input", justify="right", style="metric.tokens", no_wrap=True)
        table.add_column("Output", justify="right", style="metric.tokens", no_wrap=True)
        table.add_column(
            "C.Read" if compact_metrics else "Cache Read",
            justify="right",
            style="metric.tokens",
            no_wrap=True,
        )
        table.add_column(
            "C.Write" if compact_metrics else "Cache Write",
            justify="right",
            style="metric.tokens",
            no_wrap=True,
        )
        table.add_column(
            "Total" if compact_metrics else "Turn Tokens",
            justify="right",
            style="metric.tokens",
            no_wrap=True,
        )
        table.add_column("Cache", justify="center", no_wrap=True)
        table.add_column("Cost", justify="right", style="metric.cost", no_wrap=True)
        table.add_column(
            "Dur" if compact_metrics else "Duration",
            justify="right",
            style="metric.value",
            no_wrap=True,
        )
        table.add_column(
            "Preview",
            style="dim",
            ratio=1,
            no_wrap=True,
            overflow="ellipsis",
        )

        fmt_tokens = (
            self._format_compact_tokens
            if compact_metrics
            else (lambda count: f"{count:,}")
        )
        show_cache_reason = effective_width is None or effective_width >= 120
        self._prefetch_sqlite_turn_caches(
            [
                cast(InteractionFile, d["turn"])
                for d in page_descriptors
                if isinstance(d.get("turn"), InteractionFile)
            ]
        )

        for offset, descriptor in enumerate(page_descriptors, start=1):
            idx = page_start + offset
            model = str(descriptor["model"])
            if compact_models:
                model = FileProcessor.compact_model_id(model) or model
            if len(model) > 34:
                model = model[:31] + "..."

            turn = cast(InteractionFile, descriptor["turn"])
            message_summary = self._extract_turn_message_summary(turn)
            all_tools = self._extract_turn_tool_summary(turn, max_tools=0)

            user_raw = message_summary["user"]
            has_user = (
                user_raw != "not available in this turn record"
                and bool(user_raw.strip())
            )
            assistant_raw = message_summary["assistant"]
            has_assistant = (
                assistant_raw != "not available in this turn record"
                and bool(assistant_raw.strip())
            )

            outcome_parts: List[str] = []
            if has_assistant:
                assistant_budget = 64 if all_tools else 96
                outcome_parts.append(
                    f"A: {self._truncate_turn_text(assistant_raw, max(12, assistant_budget - 3))}"
                )

            if all_tools:
                collapsed_tools: Dict[Tuple[str, str], int] = {}
                for tool in all_tools:
                    t_name = str(tool.get("tool") or "unknown").strip() or "unknown"
                    raw_status = str(tool.get("status") or "").strip().lower()
                    if raw_status in ("completed", "unknown", ""):
                        norm_status = ""
                    elif raw_status == "error":
                        norm_status = "err"
                    else:
                        norm_status = raw_status
                    key = (t_name, norm_status)
                    collapsed_tools[key] = collapsed_tools.get(key, 0) + 1

                tool_items: List[str] = []
                for (t_name, norm_status), count in collapsed_tools.items():
                    base = t_name if not norm_status else f"{t_name}:{norm_status}"
                    tool_items.append(f"{base} ×{count}" if count > 1 else base)

                tool_prefix = "Tool: " if len(all_tools) == 1 else "Tools: "
                tool_budget = 56 if has_assistant else 76
                outcome_parts.append(
                    self._truncate_turn_text(
                        f"{tool_prefix}{', '.join(tool_items)}", tool_budget
                    )
                )

            if outcome_parts:
                outcome = " | ".join(outcome_parts)
            else:
                reasoning_raw = self._extract_turn_reasoning_summary(turn)
                if reasoning_raw:
                    outcome = f"Think: {self._truncate_turn_text(reasoning_raw, 84)}"
                elif turn.finish_reason == "tool-calls":
                    outcome = "Tools requested"
                elif turn.tokens.reasoning > 0:
                    outcome = f"Think ({turn.tokens.reasoning:,} tok)"
                elif turn.tokens.output > 0:
                    outcome = f"Assistant ({turn.tokens.output:,} tok)"
                else:
                    outcome = ""

            trigger = self._load_sqlite_turn_trigger_for_turn(turn) or ""
            if not trigger and has_user:
                is_trigger_tag = user_raw.startswith(
                    ("[synthetic]", "[compaction]", "[shell]")
                )
                trigger_budget = 50 if outcome else 96
                if is_trigger_tag:
                    trigger = self._truncate_turn_text(user_raw, trigger_budget)
                else:
                    trigger = (
                        f"U: {self._truncate_turn_text(user_raw, trigger_budget - 3)}"
                    )

            if trigger and outcome:
                preview = f"{trigger} → {outcome}"
            elif outcome:
                preview = outcome
            elif trigger:
                preview = trigger
            else:
                preview = "No message/tool preview available"

            in_tok = int(descriptor.get("tokens_input", 0) or 0)
            cw_tok = int(descriptor.get("tokens_cache_write", 0) or 0)
            cr_tok = int(descriptor.get("tokens_cache_read", 0) or 0)
            prompt_tok = int(
                descriptor.get("prompt_tokens", in_tok + cr_tok + cw_tok) or 0
            )
            is_cache_miss = bool(
                descriptor.get(
                    "is_cache_miss",
                    (in_tok > 0 or cw_tok > 0) and cr_tok == 0,
                )
            )
            is_partial_miss = bool(descriptor.get("is_partial_miss", False))
            miss_reason = str(descriptor.get("miss_reason", "") or "")
            cache_hit_pct = float(
                descriptor.get(
                    "cache_hit_pct",
                    (cr_tok / prompt_tok * 100.0) if prompt_tok > 0 else 0.0,
                )
            )

            if is_cache_miss:
                miss_label = (
                    f"MISS ({miss_reason})"
                    if (miss_reason and show_cache_reason)
                    else "MISS"
                )
                cache_cell: Any = Text(miss_label, style="status.error")
            elif is_partial_miss:
                partial_reason = miss_reason or "prefix"
                partial_label = (
                    f"{cache_hit_pct:.1f}% ({partial_reason})"
                    if show_cache_reason
                    else f"{cache_hit_pct:.1f}%"
                )
                cache_cell = Text(partial_label, style="status.warning")
            elif cr_tok > 0:
                if cache_hit_pct >= 85.0:
                    hit_style = "status.success"
                elif cache_hit_pct >= 50.0:
                    hit_style = "status.warning"
                else:
                    hit_style = "status.error"
                cache_cell = Text(f"{cache_hit_pct:.1f}%", style=hit_style)
            else:
                cache_cell = "—"

            table.add_row(
                str(idx),
                self._format_relative_time(descriptor["activity_ts"]),
                Text(str(descriptor["agent"]), no_wrap=True, overflow="ellipsis"),
                model,
                fmt_tokens(in_tok),
                fmt_tokens(descriptor["tokens_output"]),
                fmt_tokens(cr_tok),
                fmt_tokens(cw_tok),
                fmt_tokens(descriptor["tokens_total"]),
                cache_cell,
                self.dashboard_ui._fmt_cost(descriptor["cost"]),
                self._format_turn_duration(descriptor["duration_ms"]),
                Text(
                    self._truncate_turn_text(preview, 180),
                    no_wrap=True,
                    overflow="ellipsis",
                ),
                style="status.warning" if is_cache_miss else "",
            )
        filter_legend = ", ".join(
            f"{key}={legend}" for key, (_, _, legend) in self.RECENT_TURN_AGENT_FILTERS.items()
        )
        full_misses = sum(
            1
            for d in descriptors
            if bool(
                d.get(
                    "is_cache_miss",
                    (int(d.get("tokens_input", 0) or 0) > 0 or int(d.get("tokens_cache_write", 0) or 0) > 0)
                    and int(d.get("tokens_cache_read", 0) or 0) == 0,
                )
            )
        )
        partial_misses = sum(
            1 for d in descriptors if bool(d.get("is_partial_miss", False))
        )
        excess_total = sum(
            (d.get("miss_excess_cost", Decimal("0")) or Decimal("0") for d in descriptors),
            Decimal("0"),
        )
        miss_summary = ""
        if full_misses > 0 or partial_misses > 0:
            excess_fmt = self.dashboard_ui._fmt_cost(excess_total)
            if effective_width is not None and effective_width < 105:
                miss_summary = f" Misses: {full_misses} full, {partial_misses} partial."
            elif effective_width is not None and effective_width < 130:
                miss_summary = (
                    f" Misses: {full_misses} full, {partial_misses} partial (+{excess_fmt})."
                )
            else:
                miss_summary = (
                    f" Misses: {full_misses} full, {partial_misses} partial (+{excess_fmt} excess)."
                )

        first_line = f"MISS rows are highlighted.{miss_summary}"
        if refresh_interval is not None:
            if page == 0:
                refresh_status = f"Auto-refresh every {refresh_interval}s (page 1)"
            else:
                refresh_status = (
                    f"Auto-refresh paused on page {page + 1} "
                    f"(every {refresh_interval}s on page 1)"
                )
            first_line = f"{refresh_status}. {first_line}"
        second_line = (
            f"Filters: {filter_legend}. "
            "Keys: n/p page, number + Enter select, R refresh, q/back return."
        )
        table.caption = f"{first_line}\n{second_line}"
        return table

    def _resolve_target_console(self, live: Optional[Live] = None) -> Any:
        """Resolve the Rich Console driving live updates, preserving non-Console test doubles."""
        if live is not None:
            live_console = getattr(live, "console", None)
            if isinstance(live_console, Console):
                return live_console
            if live_console is not None:
                return live_console
        return self.console

    def _resolve_recent_turn_page_size(
        self,
        live: Optional[Live],
        workflow_summary: Any,
        title: str,
        refresh_interval: Optional[int] = None,
        active_filter: Optional[str] = None,
    ) -> int:
        """Compute a viewport-fitted page size for Recent Turns on interactive terminals."""
        max_page_size = max(1, int(self.RECENT_TURN_PAGE_SIZE))
        target_console = self._resolve_target_console(live)
        if not isinstance(target_console, Console) or not target_console.is_terminal:
            return max_page_size

        empty_picker_table = LiveMonitor._build_recent_turn_picker_table(
            self,
            [],
            title,
            0,
            max_page_size,
            refresh_interval=refresh_interval,
            active_filter=active_filter,
            console_width=target_console.size.width,
        )
        chrome_lines = len(
            target_console.render_lines(
                Group(workflow_summary, empty_picker_table),
                target_console.options,
            )
        )
        return max(1, min(max_page_size, target_console.size.height - chrome_lines - 1))

    def _print_recent_turn_picker_table(
        self,
        descriptors: List[Dict[str, Any]],
        title: str,
        page: int = 0,
        page_size: int = RECENT_TURN_PAGE_SIZE,
    ) -> None:
        """Render a picker table for recent workflow turns."""
        self.console.print(
            self._build_recent_turn_picker_table(descriptors, title, page, page_size)
        )

    def _prompt_for_recent_turn_selection(
        self,
        workflow: Any,
        title: str,
        limit: int = RECENT_TURN_LIMIT,
        refresh_workflow: Optional[Callable[[], Any]] = None,
    ) -> Optional[InteractionFile]:
        """Prompt user to select a recent turn from the current workflow."""
        current_workflow = workflow
        descriptors = self._describe_recent_turns(current_workflow, limit)
        if not descriptors:
            self.console.print(
                "[status.warning]No recent non-zero-token turns available.[/status.warning]"
            )
            self._live_status_line = "No recent turns available."
            return None

        page = 0
        page_size = self.RECENT_TURN_PAGE_SIZE
        while True:
            total_pages = max(1, (len(descriptors) + page_size - 1) // page_size)
            page = max(0, min(page, total_pages - 1))
            picker_printer_unpatched = (
                "_print_recent_turn_picker_table" not in self.__dict__
                and getattr(type(self), "_print_recent_turn_picker_table", None)
                is _ORIG_LIVE_MONITOR_METHODS.get("_print_recent_turn_picker_table")
            )
            if current_workflow is not None and picker_printer_unpatched:
                overview_panel = self._build_recent_turns_overview_panel(
                    current_workflow, descriptors
                )
                if (
                    isinstance(self.console, Console)
                    and "print" not in self.console.__dict__
                    and "dashboard.border"
                    not in self.console._theme_stack._entries[-1]
                ):
                    with self.console.use_theme(get_theme("dark")):
                        self.console.print(overview_panel)
                else:
                    self.console.print(overview_panel)
            self._print_recent_turn_picker_table(descriptors, title, page, page_size)
            choice = (
                self.console.input(
                    "[metric.label]Select turn #, n/p page, r refresh, q back to live: [/metric.label]"
                )
                .strip()
                .lower()
            )

            if not choice or choice in {"q", "quit", "back", "b"}:
                self._live_status_line = "Turn history cancelled."
                return None
            if choice in {"n", "next"}:
                if page < total_pages - 1:
                    page += 1
                else:
                    self.console.print(
                        "[status.info]Already on last page.[/status.info]"
                    )
                continue
            if choice in {"p", "prev", "previous"}:
                if page > 0:
                    page -= 1
                else:
                    self.console.print(
                        "[status.info]Already on first page.[/status.info]"
                    )
                continue
            if choice in {"r", "refresh"}:
                if refresh_workflow is not None:
                    refreshed_workflow = refresh_workflow()
                    if refreshed_workflow is not None:
                        current_workflow = refreshed_workflow
                descriptors = self._describe_recent_turns(current_workflow, limit)
                if not descriptors:
                    self.console.print(
                        "[status.warning]No recent non-zero-token turns available after refresh.[/status.warning]"
                    )
                    self._live_status_line = "No recent turns available after refresh."
                    return None
                page = 0
                self._live_status_line = f"Refreshed {len(descriptors)} recent turns."
                continue
            if not choice.isdigit():
                self.console.print(
                    "[status.warning]Enter a turn number, n/p to page, r to refresh, or q to leave history.[/status.warning]"
                )
                continue

            selected_idx = int(choice)
            if selected_idx < 1 or selected_idx > len(descriptors):
                self.console.print(
                    "[status.warning]Selection out of range.[/status.warning]"
                )
                continue
            return cast(InteractionFile, descriptors[selected_idx - 1]["turn"])

    def _print_turn_detail(self, turn: InteractionFile) -> None:
        """Render detailed stats for one historical turn."""
        detail, tool_table = self._build_turn_detail_renderables(turn)
        self.console.print(detail)
        self.console.print(tool_table)

    def _fmt_excess_cost_detail(self, amount: Decimal) -> str:
        """Format positive excess miss cost for Turn Details with sub-cent precision when tiny."""
        if self.currency_converter is not None:
            return self.currency_converter.format(amount)
        if Decimal("0") < amount < Decimal("0.005"):
            return f"${amount:.4f}"
        return self.dashboard_ui._fmt_cost(amount)

    def _build_turn_detail_renderables(self, turn: InteractionFile) -> Tuple[Panel, Table]:
        """Build the complete turn-detail panel and tool table for live or printed display."""
        duration_ms = turn.time_data.duration_ms if turn.time_data else None
        output_rate = "unknown"
        if duration_ms and duration_ms > 0 and turn.tokens.output > 0:
            output_rate = f"{turn.tokens.output / (duration_ms / 1000):.1f} tok/s"

        try:
            cost = turn.calculate_cost(self.pricing_data)
        except (TypeError, ValueError, AttributeError):
            cost = Decimal("0.0")

        message_summary = self._extract_turn_message_summary(turn)
        tool_summary = self._extract_turn_tool_summary(turn)
        cache_diag = self._resolve_turn_cache_diagnostics(turn)

        idle_gap_s = cache_diag.get("idle_gap_s")
        elapsed_gap_s = cache_diag.get("elapsed_gap_s")
        if idle_gap_s is not None:
            idle_label = fmt_short_gap(float(idle_gap_s))
            if elapsed_gap_s is not None:
                idle_before_text = (
                    f"{idle_label} idle ({fmt_short_gap(float(elapsed_gap_s))} start-to-start)"
                )
            else:
                idle_before_text = f"{idle_label} idle"
        elif elapsed_gap_s is not None:
            idle_before_text = f"{fmt_short_gap(float(elapsed_gap_s))} start-to-start"
        else:
            idle_before_text = "— (first turn in session)"

        prompt_tok = int(cache_diag.get("prompt_tokens", 0) or 0)
        cache_hit_pct = float(cache_diag.get("cache_hit_pct", 0.0) or 0.0)
        is_miss = bool(cache_diag.get("is_cache_miss", False))
        is_partial = bool(cache_diag.get("is_partial_miss", False))
        miss_reason = str(cache_diag.get("miss_reason", "") or "")
        evicted_tok = int(cache_diag.get("evicted_tokens", 0) or 0)
        miss_excess = cache_diag.get("miss_excess_cost", Decimal("0")) or Decimal("0")

        if is_miss:
            miss_parts = ["0% hit"]
            if miss_reason:
                miss_parts.append(miss_reason)
            if evicted_tok > 0:
                miss_parts.append(f"{evicted_tok:,} evicted")
            if miss_excess > Decimal("0"):
                miss_parts.append(f"+{self._fmt_excess_cost_detail(miss_excess)} excess")
            cache_efficiency_text = f"MISS ({', '.join(miss_parts)})"
        elif is_partial:
            partial_parts = [f"partial miss: {miss_reason or 'prefix'}"]
            if evicted_tok > 0:
                partial_parts.append(f"{evicted_tok:,} evicted")
            if miss_excess > Decimal("0"):
                partial_parts.append(
                    f"+{self._fmt_excess_cost_detail(miss_excess)} excess"
                )
            cache_efficiency_text = f"{cache_hit_pct:.1f}% ({', '.join(partial_parts)})"
        elif prompt_tok > 0:
            cache_efficiency_text = f"{cache_hit_pct:.1f}%"
        else:
            cache_efficiency_text = "—"

        detail = Table.grid(padding=(0, 2))
        detail.add_column(style="metric.label")
        detail.add_column(style="metric.value")
        detail.add_row("Role", Text(str(message_summary["role"])))
        detail.add_row("Session", Text(str(turn.session_id)))
        detail.add_row("Agent", Text(str(turn.agent or "main")))
        detail.add_row("Project", Text(str(turn.project_name)))
        detail.add_row("Model", Text(str(turn.display_model)))
        detail.add_row(
            "Activity", self._format_turn_time(self._get_turn_activity_ts(turn))
        )
        detail.add_row("Idle Before Call", Text(idle_before_text))
        detail.add_row("Duration", self._format_turn_duration(duration_ms))
        detail.add_row("Finish", Text(str(turn.finish_reason or "unknown")))
        detail.add_row("File", Text(str(turn.file_name)))
        detail.add_row("Input", f"{turn.tokens.input:,}")
        detail.add_row("Output", f"{turn.tokens.output:,}")
        detail.add_row("Cache Read", f"{turn.tokens.cache_read:,}")
        detail.add_row("Cache Write", f"{turn.tokens.cache_write:,}")
        detail.add_row("Cache Efficiency", Text(cache_efficiency_text))
        detail.add_row("Total Tokens", f"{turn.tokens.total:,}")
        detail.add_row("Cost", self.dashboard_ui._fmt_cost(cost))
        detail.add_row("Output Rate", output_rate)
        detail.add_row("User", Text(str(message_summary["user"])))
        detail.add_row("Assistant", Text(str(message_summary["assistant"])))

        detail_panel = Panel(
            detail,
            title="Turn Details",
            title_align="left",
            border_style="dashboard.border",
        )
        tool_table = Table(title="Turn Tool Calls", show_header=True)
        tool_table.add_column("#", justify="right", style="metric.value")
        tool_table.add_column("Tool", style="table.row.main")
        tool_table.add_column("Status", style="dashboard.info")
        tool_table.add_column("Preview", style="dim")
        if tool_summary:
            for idx, tool in enumerate(tool_summary, start=1):
                tool_table.add_row(
                    str(idx),
                    escape(str(tool["tool"])),
                    escape(str(tool["status"])),
                    Text(str(tool["summary"] or "—")),
                )
        else:
            tool_table.add_row("—", "No tool calls found", "—", "—")
        return detail_panel, tool_table

    def _poll_recent_turn_command(self) -> Optional[str]:
        """Poll Recent Turns keys without blocking the running live renderer."""
        if not sys.stdin.isatty():
            return None
        try:
            ready, _, _ = select.select([sys.stdin], [], [], 0)
        except (OSError, ValueError):
            return None
        if not ready:
            return None

        if self._stdin_fd is not None:
            try:
                raw = os.read(self._stdin_fd, 1)
            except OSError:
                return None
            if not raw:
                return None
            char = raw.decode(errors="ignore")
            if char == "\x03":
                raise KeyboardInterrupt
            if char in {"\r", "\n"}:
                choice, self._input_buffer = self._input_buffer, ""
                return choice or None
            if char in {"\x7f", "\b"}:
                self._input_buffer = self._input_buffer[:-1]
                return None
            if char.isdigit():
                self._input_buffer += char
                return None
            if char in {"n", "p", "q", "R"} or char in self.RECENT_TURN_AGENT_FILTERS:
                self._input_buffer = ""
                return char
            return None

        try:
            line = sys.stdin.readline()
        except (OSError, ValueError):
            return None
        return line.strip() or None

    def _inspect_recent_turns_during_live(
        self,
        live: Live,
        workflow: Any,
        title: str,
        interactive_switch: bool,
        limit: int = RECENT_TURN_LIMIT,
        refresh_workflow: Optional[Callable[[], Any]] = None,
        refresh_interval: int = 5,
        resolve_completed_turn_counts: Optional[Callable[[Any], Optional[Dict[str, int]]]] = None,
    ) -> bool:
        """Show a persistent turn table and optional selected-workflow count summary."""
        current_workflow = workflow
        all_descriptors = self._describe_recent_turns(current_workflow, limit)
        filter_options = self.RECENT_TURN_AGENT_FILTERS
        filter_keys_hint = "/".join(filter_options)
        active_filter: Optional[str] = None
        active_filter_agents: Optional[FrozenSet[str]] = None

        def filtered_descriptors() -> List[Dict[str, Any]]:
            if active_filter_agents is None:
                return all_descriptors
            return [
                descriptor for descriptor in all_descriptors
                if str(descriptor.get("agent", "main")).casefold() in active_filter_agents
            ]

        descriptors = filtered_descriptors()
        completed_turn_counts = (
            resolve_completed_turn_counts(current_workflow)
            if resolve_completed_turn_counts else None
        )
        target_console = self._resolve_target_console(live)

        def build_overview_panel() -> Panel:
            cw: Optional[int] = None
            ch: Optional[int] = None
            if isinstance(target_console, Console) and target_console.is_terminal:
                cw = target_console.size.width
                ch = target_console.size.height
            return self._build_recent_turns_overview_panel(
                current_workflow,
                all_descriptors,
                completed_turn_counts,
                console_width=cw,
                console_height=ch,
            )

        workflow_summary: Any = build_overview_panel()

        def build_picker_table(
            rows: List[Dict[str, Any]],
            pg: int,
            pg_size: int,
            interval: Optional[int] = None,
        ) -> Table:
            kwargs: Dict[str, Any] = {"active_filter": active_filter}
            if interval is not None:
                kwargs["refresh_interval"] = interval
            if isinstance(target_console, Console) and target_console.is_terminal:
                kwargs["console_width"] = target_console.size.width
            return self._build_recent_turn_picker_table(
                rows, title, pg, pg_size, **kwargs
            )

        page = 0
        if not sys.stdin.isatty():
            page_size = self._resolve_recent_turn_page_size(
                live, workflow_summary, title, active_filter=active_filter
            )
            self._live_status_line = "Recent Turns requires an interactive terminal."
            live.update(
                Group(
                    workflow_summary,
                    build_picker_table(descriptors, page, page_size),
                ),
                refresh=True,
            )
            return True

        page_size = self._resolve_recent_turn_page_size(
            live,
            workflow_summary,
            title,
            refresh_interval=refresh_interval,
            active_filter=active_filter,
        )
        last_console_size = (
            target_console.size if isinstance(target_console, Console) else None
        )
        self._live_status_line = (
            f"Recent Turns — {filter_keys_hint} filter, n/p page, number + Enter select, "
            "R refresh, q return."
        )
        live.update(
            Group(
                workflow_summary,
                build_picker_table(
                    descriptors, page, page_size, interval=refresh_interval
                ),
            ),
            refresh=True,
        )
        next_refresh_at = time.monotonic() + max(0, refresh_interval)
        showing_detail = False
        selected_turn: Optional[InteractionFile] = None
        force_refresh = False
        selection_unavailable = False
        try:
            while True:
                needs_repaint = False
                command = self._poll_recent_turn_command()
                if showing_detail and command:
                    showing_detail = False
                    selected_turn = None
                    needs_repaint = True
                    self._live_status_line = (
                        f"Recent Turns — {filter_keys_hint} filter, n/p page, number + Enter select, "
                        "R refresh, q return."
                    )
                    if command in {"q", "quit", "back"}:
                        break
                    command = None
                if command in {"q", "quit", "back"}:
                    break

                current_console_size = (
                    target_console.size if isinstance(target_console, Console) else None
                )
                if (
                    current_console_size is not None
                    and last_console_size is not None
                    and current_console_size != last_console_size
                ):
                    last_console_size = current_console_size
                    if not selection_unavailable:
                        workflow_summary = build_overview_panel()
                        new_page_size = self._resolve_recent_turn_page_size(
                            live,
                            workflow_summary,
                            title,
                            refresh_interval=refresh_interval,
                            active_filter=active_filter,
                        )
                        anchor = page * page_size
                        page_size = new_page_size
                        page = anchor // page_size
                    if target_console.is_terminal:
                        target_console.clear()
                    needs_repaint = True
                if command in filter_options:
                    label, agents, _ = filter_options[command]
                    if active_filter == label:
                        active_filter = None
                        active_filter_agents = None
                    else:
                        active_filter = label
                        active_filter_agents = agents
                    descriptors = filtered_descriptors()
                    page = 0
                    if not selection_unavailable:
                        page_size = self._resolve_recent_turn_page_size(
                            live,
                            workflow_summary,
                            title,
                            refresh_interval=refresh_interval,
                            active_filter=active_filter,
                        )
                    needs_repaint = True
                elif command in {"n", "next"}:
                    page += 1
                    needs_repaint = True
                elif command in {"p", "prev", "previous"}:
                    page -= 1
                    needs_repaint = True
                elif command in {"R", "refresh"}:
                    force_refresh = True
                elif command and command.isdigit():
                    selected_idx = int(command)
                    if 1 <= selected_idx <= len(descriptors):
                        selected = cast(InteractionFile, descriptors[selected_idx - 1]["turn"])
                        selected_turn = selected
                        detail_panel, tool_table = self._build_turn_detail_renderables(selected)
                        live.update(
                            Group(
                                detail_panel,
                                tool_table,
                                "[dim]Press any key to return to Recent Turns.[/dim]",
                            ),
                            refresh=True,
                        )
                        showing_detail = True
                        self._live_status_line = f"Viewed turn {selected.file_name}."
                        time.sleep(0.05)
                        continue
                now = time.monotonic()
                if not selection_unavailable and (
                    force_refresh or (page == 0 and now >= next_refresh_at)
                ):
                    if refresh_workflow is not None:
                        refreshed = refresh_workflow()
                        if refreshed is None:
                            selection_unavailable = True
                            self._live_status_line = "Selected workflow is no longer available. Live monitoring will stop."
                            all_descriptors = []
                            descriptors = []
                            completed_turn_counts = None
                            workflow_summary = (
                                "[status.error]Selected workflow is no longer available. Live monitoring will stop.[/status.error]"
                            )
                            page = 0
                            force_refresh = False
                            next_refresh_at = float("inf")
                            live.update(
                                Group(
                                    workflow_summary,
                                    build_picker_table([], 0, page_size),
                                ),
                                refresh=True,
                            )
                            time.sleep(0.05)
                            continue
                        current_workflow = refreshed
                        if resolve_completed_turn_counts:
                            completed_turn_counts = resolve_completed_turn_counts(current_workflow)
                    all_descriptors = self._describe_recent_turns(current_workflow, limit)
                    workflow_summary = build_overview_panel()
                    page_size = self._resolve_recent_turn_page_size(
                        live,
                        workflow_summary,
                        title,
                        refresh_interval=refresh_interval,
                        active_filter=active_filter,
                    )
                    if showing_detail and selected_turn is not None:
                        sel_sid = str(selected_turn.session_id)
                        sel_mid = self._turn_message_id(selected_turn)
                        sel_fp = str(getattr(selected_turn, "file_path", "") or "")
                        for desc_item in all_descriptors:
                            cand = cast(InteractionFile, desc_item["turn"])
                            if str(cand.session_id) != sel_sid:
                                continue
                            cand_mid = self._turn_message_id(cand)
                            if sel_mid and cand_mid == sel_mid:
                                selected_turn = cand
                                break
                            if (
                                not sel_mid
                                and sel_fp
                                and str(getattr(cand, "file_path", "") or "") == sel_fp
                            ):
                                selected_turn = cand
                                break
                    descriptors = filtered_descriptors()
                    page = 0
                    next_refresh_at = now + max(0, refresh_interval)
                    force_refresh = False
                    needs_repaint = True
                total_pages = max(1, (len(descriptors) + page_size - 1) // page_size)
                page = max(0, min(page, total_pages - 1))
                if showing_detail and needs_repaint and selected_turn is not None:
                    detail_panel, tool_table = self._build_turn_detail_renderables(
                        selected_turn
                    )
                    live.update(
                        Group(
                            detail_panel,
                            tool_table,
                            "[dim]Press any key to return to Recent Turns.[/dim]",
                        ),
                        refresh=True,
                    )
                elif not showing_detail and needs_repaint:
                    live.update(
                        Group(
                            workflow_summary,
                            build_picker_table(
                                descriptors,
                                page,
                                page_size,
                                interval=None if selection_unavailable else refresh_interval,
                            ),
                        ),
                        refresh=True,
                    )
                time.sleep(0.05)
        finally:
            self._input_buffer = ""
            if "no longer available" not in self._live_status_line.lower():
                self._live_status_line = "Ready."
        return "no longer available" not in self._live_status_line.lower()

    def _handle_live_switch_command(
        self,
        command: str,
        descriptors: List[Dict[str, Any]],
        current_workflow_id: str,
    ) -> Tuple[Optional[str], bool]:
        """Process one interactive switch command.

        Returns:
            Tuple of (new_workflow_id_or_none, should_quit)
        """
        if command in {"q", "quit", "exit"}:
            self._live_status_line = "Quitting live monitor."
            return None, True

        if not descriptors:
            return None, False

        workflow_ids = [str(d["workflow_id"]) for d in descriptors]
        if current_workflow_id in workflow_ids:
            current_idx = workflow_ids.index(current_workflow_id)
        else:
            current_idx = 0

        if command in {"l", "list", "s", "show"}:
            self._print_workflow_picker_table(descriptors, "Live Workflow Switcher")
            return None, False
        if command in {"n", "next"}:
            if len(workflow_ids) == 1:
                self.console.print(
                    "[status.info]Only one active workflow available.[/status.info]"
                )
                self._live_status_line = "Only one active workflow available."
                return None, False
            self._live_status_line = "Switching to next workflow."
            return workflow_ids[(current_idx + 1) % len(workflow_ids)], False
        if command in {"p", "prev", "previous"}:
            if len(workflow_ids) == 1:
                self.console.print(
                    "[status.info]Only one active workflow available.[/status.info]"
                )
                self._live_status_line = "Only one active workflow available."
                return None, False
            self._live_status_line = "Switching to previous workflow."
            return workflow_ids[(current_idx - 1) % len(workflow_ids)], False
        if command.isdigit():
            idx = int(command) - 1
            if 0 <= idx < len(workflow_ids):
                self._live_status_line = f"Jumping to workflow #{idx + 1}."
                return workflow_ids[idx], False
            self.console.print(
                "[status.warning]Selection out of range.[/status.warning]"
            )
            self._live_status_line = "Selection out of range."
            return None, False

        self.console.print(
            "[status.warning]Unknown command. Use next/prev/list/turns/<number>/quit (or n/p/l/t/q).[/status.warning]"
        )
        self._live_status_line = "Unknown command."
        return None, False

    def _apply_switch_command_selection(
        self,
        selected_session_id: Optional[str],
        current_workflow_id: str,
        new_id: Optional[str],
    ) -> Tuple[Optional[str], bool]:
        """Apply switch command result to selected target.

        Returns:
            Tuple of (updated_selected_session_id, switched)
        """
        if not new_id or new_id == current_workflow_id:
            return selected_session_id, False
        return new_id, True

    def _poll_live_switch_command(self) -> Optional[str]:
        """Poll stdin for a switch command without blocking."""
        if not sys.stdin.isatty():
            return None
        try:
            ready, _, _ = select.select([sys.stdin], [], [], 0)
        except (OSError, ValueError):
            return None
        if not ready:
            return None

        # Raw single-key mode: consume one char without echo/newline.
        if self._stdin_fd is not None:
            try:
                raw = os.read(self._stdin_fd, 1)
            except OSError:
                return None
            if not raw:
                return None

            ch = raw.decode(errors="ignore").lower()
            if ch == "\x03":  # Ctrl+C
                raise KeyboardInterrupt
            if ch in {"\r", "\n"}:
                if self._input_buffer:
                    command = self._input_buffer
                    self._input_buffer = ""
                    return command
                return None
            if ch in {"\x7f", "\b"}:  # Backspace
                self._input_buffer = self._input_buffer[:-1]
                return None

            # Fast path for ergonomic keybinds.
            if ch in {"n", "p", "l", "t", "q"} or ch.isdigit():
                self._input_buffer = ""
                if ch == "l":
                    return "list"
                if ch == "t":
                    return "turns"
                if ch == "q":
                    return "quit"
                return ch

            # Optional support for full-word commands when typed quickly.
            if ch.isalpha():
                self._input_buffer += ch
                if self._input_buffer in {
                    "next",
                    "prev",
                    "previous",
                    "list",
                    "show",
                    "turn",
                    "turns",
                    "history",
                    "quit",
                    "exit",
                }:
                    command = self._input_buffer
                    self._input_buffer = ""
                    return command
            return None

        # Fallback: canonical line mode (requires Enter).
        line = sys.stdin.readline()
        if not line:
            return None
        command = line.strip().lower()
        return command or None

    def _enable_raw_input_mode(self) -> bool:
        """Enable non-canonical no-echo input mode for live keybinds."""
        if not sys.stdin.isatty():
            return False
        try:
            import termios
        except ImportError:
            return False

        try:
            fd = sys.stdin.fileno()
            state = termios.tcgetattr(fd)
            new_state = termios.tcgetattr(fd)
            new_state[3] = new_state[3] & ~(termios.ECHO | termios.ICANON)
            termios.tcsetattr(fd, termios.TCSANOW, new_state)
            self._stdin_fd = fd
            self._stdin_termios_state = state
            self._input_buffer = ""
            return True
        except (OSError, termios.error, ValueError) as exc:
            print(
                f"Warning: failed to enable raw input mode in _enable_raw_input_mode: {exc}",
                file=sys.stderr,
            )
            self._stdin_fd = None
            self._stdin_termios_state = None
            self._input_buffer = ""
            return False

    def _disable_raw_input_mode(self) -> None:
        """Restore terminal input mode after live keybinds."""
        if self._stdin_fd is None or self._stdin_termios_state is None:
            return
        try:
            import termios
        except ImportError:
            return

        try:
            termios.tcsetattr(
                self._stdin_fd, termios.TCSANOW, self._stdin_termios_state
            )
        except (OSError, termios.error, ValueError) as exc:
            print(
                f"Warning: failed to restore terminal mode in _disable_raw_input_mode: {exc}",
                file=sys.stderr,
            )
        finally:
            self._stdin_fd = None
            self._stdin_termios_state = None
            self._input_buffer = ""

    def _pick_workflow_during_live(
        self,
        live: Live,
        descriptors: List[Dict[str, Any]],
        title: str,
        interactive_switch: bool,
        *,
        refresh_descriptors: Optional[Callable[[], List[Dict[str, Any]]]] = None,
        active_workflow_id: Optional[str] = None,
        key_reader: Optional[Callable[[], Optional[str]]] = None,
    ) -> Optional[str]:
        """Run workflow picker in-place inside ``live`` (TTY) or via line-input fallback."""
        if not descriptors:
            self.console.print(
                "[status.warning]No workflows available to pick.[/status.warning]"
            )
            return None

        if self._should_use_interactive_workflow_picker(key_reader):
            return self._prompt_for_workflow_selection(
                descriptors,
                title,
                refresh_descriptors=refresh_descriptors,
                active_workflow_id=active_workflow_id,
                live=live,
                key_reader=key_reader,
            )

        raw_mode_was_enabled = self._stdin_fd is not None
        if raw_mode_was_enabled:
            self._disable_raw_input_mode()

        selected_id: Optional[str] = None
        try:
            live.stop()
            selected_id = self._prompt_for_workflow_selection(
                descriptors,
                title,
                refresh_descriptors=refresh_descriptors,
                active_workflow_id=active_workflow_id,
            )
        finally:
            live.start(refresh=True)
            if interactive_switch and raw_mode_was_enabled:
                self._enable_raw_input_mode()
        return selected_id

    def _execute_workflow_switch(
        self,
        new_id: Optional[str],
        selected_session_id: Optional[str],
        current_workflow_id: str,
        current_workflow: SessionWorkflow,
        active_workflows: List[SessionWorkflow],
        live: Live,
        descriptors: List[Dict[str, Any]],
        interactive_switch: bool,
        refresh_interval: int,
    ) -> Tuple[str, SessionWorkflow, Optional[str]]:
        """Execute workflow switch with state updates.

        Args:
            new_id: Target workflow ID to switch to
            selected_session_id: Currently selected session ID (if any)
            current_workflow_id: Current workflow ID
            current_workflow: Current workflow object
            active_workflows: List of available workflows
            live: Rich Live instance for updates
            descriptors: Workflow descriptors for display
            interactive_switch: Whether keyboard controls enabled
            refresh_interval: Update frequency in seconds

        Returns:
            Tuple of (updated_workflow_id, updated_workflow, updated_selected_session_id)
        """
        selected_session_id, switched = self._apply_switch_command_selection(
            selected_session_id, current_workflow_id, new_id
        )

        if not switched or not selected_session_id:
            return current_workflow_id, current_workflow, selected_session_id

        self.prev_tracked = set()
        self._live_status_line = f"Switched to workflow {selected_session_id}."
        self.console.print(
            f"[status.info]Switched to workflow [metric.value]{selected_session_id}[/metric.value][/status.info]"
        )

        immediate_current = self._resolve_selected_file_workflow(
            active_workflows, selected_session_id
        )

        if not immediate_current:
            return current_workflow_id, current_workflow, selected_session_id

        if immediate_current.workflow_id != current_workflow_id:
            current_workflow_id = immediate_current.workflow_id
            self.prev_tracked = set()

        current_workflow = immediate_current
        self.prev_tracked |= set(s.session_id for s in current_workflow.all_sessions)

        live.update(
            self._generate_workflow_dashboard(
                current_workflow, self._controls_hint(interactive_switch)
            ),
            refresh=True,
        )

        return current_workflow_id, current_workflow, selected_session_id

    def _handle_list_command(
        self,
        live: Live,
        descriptors: List[Dict[str, Any]],
        selected_session_id: Optional[str],
        current_workflow_id: str,
        current_workflow: SessionWorkflow,
        active_workflows: List[SessionWorkflow],
        interactive_switch: bool,
        refresh_interval: int,
        *,
        refresh_descriptors: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    ) -> Tuple[str, SessionWorkflow, Optional[str]]:
        """Handle list/picker workflow switch command.

        Args:
            live: Rich Live instance
            descriptors: Workflow descriptors for display
            selected_session_id: Currently selected session ID
            current_workflow_id: Current workflow ID
            current_workflow: Current workflow object
            active_workflows: List of available workflows
            interactive_switch: Whether keyboard controls enabled
            refresh_interval: Update frequency in seconds

        Returns:
            Tuple of (updated_workflow_id, updated_workflow, updated_selected_session_id)
        """
        if refresh_descriptors is not None:
            selected_from_picker = self._pick_workflow_during_live(
                live,
                descriptors,
                "Live Workflow Switcher",
                interactive_switch,
                refresh_descriptors=refresh_descriptors,
                active_workflow_id=current_workflow_id,
            )
        else:
            selected_from_picker = self._pick_workflow_during_live(
                live, descriptors, "Live Workflow Switcher", interactive_switch
            )
        if not selected_from_picker:
            return current_workflow_id, current_workflow, selected_session_id

        return self._execute_workflow_switch(
            selected_from_picker,
            selected_session_id,
            current_workflow_id,
            current_workflow,
            active_workflows,
            live,
            descriptors,
            interactive_switch,
            refresh_interval,
        )

    def _handle_navigation_command(
        self,
        command: str,
        descriptors: List[Dict[str, Any]],
        selected_session_id: Optional[str],
        current_workflow_id: str,
        current_workflow: SessionWorkflow,
        active_workflows: List[SessionWorkflow],
        live: Live,
        interactive_switch: bool,
        refresh_interval: int,
    ) -> Tuple[bool, str, SessionWorkflow, Optional[str]]:
        """Handle n/p/1-9 navigation commands.

        Args:
            command: The command string (n, p, 1-9, etc)
            descriptors: Workflow descriptors
            selected_session_id: Currently selected session ID
            current_workflow_id: Current workflow ID
            current_workflow: Current workflow object
            active_workflows: List of available workflows
            live: Rich Live instance
            interactive_switch: Whether keyboard controls enabled
            refresh_interval: Update frequency in seconds

        Returns:
            Tuple of (should_quit, updated_workflow_id, updated_workflow, updated_selected_session_id)
        """
        new_id, should_quit = self._handle_live_switch_command(
            command, descriptors, current_workflow_id
        )
        if should_quit:
            return True, current_workflow_id, current_workflow, selected_session_id

        new_workflow_id, new_workflow, new_selected = self._execute_workflow_switch(
            new_id,
            selected_session_id,
            current_workflow_id,
            current_workflow,
            active_workflows,
            live,
            descriptors,
            interactive_switch,
            refresh_interval,
        )
        return False, new_workflow_id, new_workflow, new_selected

    def start_monitoring(
        self,
        base_path: str,
        refresh_interval: int = 5,
        selected_session_id: Optional[str] = None,
        interactive_switch: bool = False,
        last: Optional[int] = None,
    ):
        """Monitor one file workflow, hydrating its members on each refresh.

        Picker metadata is retained between refreshes. Only explicit picker/navigation
        actions rediscover candidate metadata; timer and Recent Turns refreshes hydrate
        the currently selected workflow only.
        """
        try:
            candidates = self._get_file_workflow_metadata(
                base_path, allow_fallback=True, limit=last
            )
            selected_metadata = next(
                (item for item in candidates if selected_session_id and
                 (item.workflow_id == selected_session_id or any(
                     member.session_id == selected_session_id for member in item.all_sessions
                 ))),
                None,
            ) if selected_session_id else (candidates[0] if candidates else None)
            if selected_metadata is None and selected_session_id:
                expanded = self._get_file_workflow_metadata(base_path, True, None)
                selected_metadata = next(
                    (item for item in expanded if item.workflow_id == selected_session_id or any(
                        member.session_id == selected_session_id for member in item.all_sessions
                    )), None
                )
            current_workflow = (
                self._hydrate_file_metadata_workflow(base_path, selected_metadata)
                if selected_metadata else None
            )
            if current_workflow is None:
                self.console.print(f"[status.error]No sessions found in {base_path}[/status.error]")
                return
            selected_anchor_id = selected_session_id or current_workflow.workflow_id
            metadata_cache = SessionMetadataCache(
                entries={
                    member.session_id: member
                    for candidate in [*candidates, selected_metadata]
                    for member in candidate.all_sessions
                },
                dir_mtimes_ns={},
                known_dir_ids=FileProcessor.list_session_directory_ids(base_path),
            )
            for session_id, metadata in metadata_cache.entries.items():
                try:
                    metadata_cache.dir_mtimes_ns[session_id] = metadata.session_path.stat().st_mtime_ns
                except (AttributeError, OSError):
                    pass

            def refresh_selected_metadata():
                nonlocal selected_metadata, metadata_cache
                candidate_limit = last * 10 if last is not None and last > 0 else 50
                metadata_cache = FileProcessor.refresh_session_metadata(
                    base_path, metadata_cache, limit=candidate_limit
                )
                refreshed_candidates = self.session_grouper.group_session_metadata(
                    list(metadata_cache.entries.values())
                )
                refreshed_selected = next(
                    (item for item in refreshed_candidates
                     if item.workflow_id == selected_anchor_id or any(
                         member.session_id == selected_anchor_id
                         for member in item.all_sessions
                     )),
                    None,
                )
                selected_metadata = refreshed_selected
                return selected_metadata

            current_workflow_id = current_workflow.workflow_id
            self.prev_tracked = {s.session_id for s in current_workflow.all_sessions}
            self.console.print(
                f"[status.success]Starting live monitoring of workflow: {current_workflow.main_session.session_id}[/status.success]"
            )
            self.console.print(
                "[status.info]Pinned mode: tracking selected workflow[/status.info]"
                if selected_session_id else
                "[status.info]Auto mode: monitoring the workflow selected at startup (selection stays fixed)[/status.info]"
            )
            if current_workflow.has_sub_agents:
                self.console.print(
                    f"[status.info]Tracking {current_workflow.session_count} sessions (1 main + {current_workflow.sub_agent_count} sub-agents)[/status.info]"
                )
            self.console.print(f"[status.info]Update interval: {refresh_interval} seconds[/status.info]")
            if interactive_switch:
                raw_mode_enabled = self._enable_raw_input_mode()
                self._live_status_line = "Ready."
                self.console.print("[status.info]Interactive controls enabled: press n/p/l/t/1..9/q[/status.info]")
                if not raw_mode_enabled:
                    self.console.print("[status.warning]Raw-key mode unavailable; fallback requires Enter.[/status.warning]")
                    self._live_status_line = "Raw-key mode unavailable; commands require Enter."
            self.console.print("[dim]Press Ctrl+C to exit[/dim]\n")

            with Live(
                self._generate_workflow_dashboard(current_workflow, self._controls_hint(interactive_switch)),
                auto_refresh=False,
                console=self.console,
                screen=self._use_alternate_screen(self.console),
                vertical_overflow="crop",
            ) as live:
                target_console = self._resolve_target_console(live)
                last_console_size = (
                    target_console.size if isinstance(target_console, Console) else None
                )
                descriptors = self._describe_file_workflows(candidates)
                next_refresh_at = time.time() + refresh_interval
                while True:
                    if interactive_switch:
                        command = self._poll_live_switch_command()
                        if command in {"q", "quit", "exit"}:
                            break
                        if command in {"t", "turn", "turns", "history"}:
                            def refresh_current_turn_workflow():
                                nonlocal current_workflow
                                refreshed_metadata = refresh_selected_metadata()
                                if refreshed_metadata is None:
                                    return None
                                refreshed = self._hydrate_file_metadata_workflow(base_path, refreshed_metadata)
                                if refreshed is None:
                                    return None
                                current_workflow = refreshed
                                self.prev_tracked |= {s.session_id for s in refreshed.all_sessions}
                                return refreshed
                            available = self._inspect_recent_turns_during_live(
                                live, current_workflow, "Recent Turns", interactive_switch,
                                refresh_workflow=refresh_current_turn_workflow,
                                refresh_interval=refresh_interval,
                                resolve_completed_turn_counts=lambda selected: self._get_completed_turn_counts(
                                    selected, sqlite_mode=False
                                ),
                            )
                            if not available:
                                break
                            current_console_size = (
                                target_console.size
                                if isinstance(target_console, Console)
                                else None
                            )
                            if (
                                current_console_size is not None
                                and last_console_size is not None
                                and current_console_size != last_console_size
                            ):
                                last_console_size = current_console_size
                                if target_console.is_terminal:
                                    target_console.clear()
                            live.update(self._generate_workflow_dashboard(current_workflow, self._controls_hint(interactive_switch)), refresh=True)
                            next_refresh_at = time.time() + refresh_interval
                            continue
                        if command in {"l", "list", "s", "show", "n", "next", "p", "prev", "previous"} or (command and command.isdigit()):
                            candidates = self._get_file_workflow_metadata(base_path, True, last)
                            descriptors = self._describe_file_workflows(candidates)
                            if command in {"l", "list", "s", "show"}:
                                def refresh_file_switcher_descriptors() -> List[Dict[str, Any]]:
                                    nonlocal candidates, descriptors
                                    candidates = self._get_file_workflow_metadata(
                                        base_path, True, last
                                    )
                                    descriptors = self._describe_file_workflows(candidates)
                                    return descriptors

                                target_id = self._pick_workflow_during_live(
                                    live,
                                    descriptors,
                                    "Live Workflow Switcher",
                                    interactive_switch,
                                    refresh_descriptors=refresh_file_switcher_descriptors,
                                    active_workflow_id=current_workflow_id,
                                )
                            else:
                                target_id, quit_requested = self._handle_live_switch_command(command, descriptors, current_workflow_id)
                                if quit_requested:
                                    break
                            target_metadata = next((item for item in candidates if item.workflow_id == target_id or any(member.session_id == target_id for member in item.all_sessions)), None)
                            if target_metadata:
                                selected_anchor_id = target_id
                                for member in target_metadata.all_sessions:
                                    metadata_cache.entries[member.session_id] = member
                                    try:
                                        metadata_cache.dir_mtimes_ns[member.session_id] = member.session_path.stat().st_mtime_ns
                                    except (AttributeError, OSError):
                                        pass
                                refreshed = self._hydrate_file_metadata_workflow(base_path, target_metadata)
                                if refreshed:
                                    selected_metadata = target_metadata
                                    selected_session_id = target_id
                                    selected_anchor_id = target_id
                                    current_workflow = refreshed
                                    current_workflow_id = refreshed.workflow_id
                                    self.prev_tracked = {s.session_id for s in refreshed.all_sessions}
                                    live.update(self._generate_workflow_dashboard(refreshed, self._controls_hint(interactive_switch)), refresh=True)
                                    next_refresh_at = time.time() + refresh_interval
                                    continue
                            live.update(self._generate_workflow_dashboard(current_workflow, self._controls_hint(interactive_switch)), refresh=True)
                            continue
                        elif command:
                            _, quit_requested = self._handle_live_switch_command(command, descriptors, current_workflow_id)
                            if quit_requested:
                                break
                            live.update(self._generate_workflow_dashboard(current_workflow, self._controls_hint(interactive_switch)), refresh=True)
                            continue
                    current_console_size = (
                        target_console.size if isinstance(target_console, Console) else None
                    )
                    if (
                        current_console_size is not None
                        and last_console_size is not None
                        and current_console_size != last_console_size
                    ):
                        last_console_size = current_console_size
                        if target_console.is_terminal:
                            target_console.clear()
                        live.update(
                            self._generate_workflow_dashboard(
                                current_workflow, self._controls_hint(interactive_switch)
                            ),
                            refresh=True,
                        )
                    if time.time() < next_refresh_at:
                        time.sleep(0.05)
                        continue
                    refreshed_metadata = refresh_selected_metadata()
                    refreshed = (
                        self._hydrate_file_metadata_workflow(base_path, refreshed_metadata)
                        if refreshed_metadata is not None else None
                    )
                    if refreshed is None:
                        self.console.print("[status.warning]Selected workflow is no longer available.[/status.warning]")
                        break
                    current_workflow = refreshed
                    self.prev_tracked |= {s.session_id for s in refreshed.all_sessions}
                    live.update(self._generate_workflow_dashboard(refreshed, self._controls_hint(interactive_switch)), refresh=True)
                    next_refresh_at = time.time() + refresh_interval
        except KeyboardInterrupt:
            self.console.print("\n[status.warning]Live monitoring stopped.[/status.warning]")
        finally:
            self._disable_raw_input_mode()

    def _generate_dashboard(self, session: SessionData):
        """Generate dashboard layout for the session.

        Args:
            session: Session to monitor

        Returns:
            Rich layout for the dashboard
        """
        # Get the most recent file (excluding zero-token files)
        recent_file = None
        if session.non_zero_token_files:
            recent_file = max(
                session.non_zero_token_files, key=lambda f: f.modification_time
            )
        elif session.files:
            recent_file = max(session.files, key=lambda f: f.modification_time)

        # Get model pricing for quota
        quota = None
        if recent_file:
            pricing = self._lookup_pricing_for_file(recent_file)
            if pricing is not None:
                quota = pricing.session_quota

        # Calculate per-model output rates for this session
        per_model_output_rates = self._calculate_session_output_rates(session)
        per_model_context = self._get_session_context_usage(session)

        # Live output rate (tok/s) over the last 5 minutes for this session
        burn_rate = self._calculate_output_rate(session)

        return self.dashboard_ui.create_dashboard_layout(
            session=session,
            recent_file=recent_file,
            pricing_data=self.pricing_data,
            quota=quota,
            per_model_output_rates=per_model_output_rates,
            per_model_context=per_model_context,
            burn_rate=burn_rate,
        )

    def _calculate_session_output_rates(self, session: SessionData) -> Dict[str, float]:
        """Calculate p50 output token rate per model for a single session.

        For each model, collects eligible interactions and computes p50 rate.

        Args:
            session: Session to analyze

        Returns:
            Dict mapping model_id to p50 output tokens per second
        """
        if not session.files:
            return {}

        model_files: Dict[str, List[InteractionFile]] = {}
        for f in session.non_zero_token_files:
            if f.model_id not in model_files:
                model_files[f.model_id] = []
            model_files[f.model_id].append(f)

        result = {}
        for model_id, files in model_files.items():
            result[model_id] = compute_p50_output_rate(files)

        return result

    def _get_session_context_usage(
        self, session: SessionData
    ) -> Dict[str, Dict[str, Any]]:
        """Get context window usage for each model in a single session.

        For each model, finds the most recent interaction and calculates context usage.

        Args:
            session: Session to analyze

        Returns:
            Dict mapping model_id to context usage info (context_size, context_window, usage_percentage)
        """
        if not session.files:
            return {}

        model_most_recent: Dict[str, InteractionFile] = {}
        for f in session.non_zero_token_files:
            if f.model_id not in model_most_recent:
                model_most_recent[f.model_id] = f
            elif f.modification_time > model_most_recent[f.model_id].modification_time:
                model_most_recent[f.model_id] = f

        result = {}
        default_context_window = 200000

        for model_id, recent_file in model_most_recent.items():
            pricing = self._lookup_pricing_for_file(recent_file)
            if pricing is not None:
                context_window = pricing.context_window
            else:
                context_window = default_context_window

            context_size = (
                recent_file.tokens.input
                + recent_file.tokens.cache_read
                + recent_file.tokens.cache_write
            )

            usage_pct = (
                (context_size / context_window) * 100 if context_window > 0 else 0
            )

            result[model_id] = {
                "context_size": context_size,
                "context_window": context_window,
                "usage_percentage": min(100.0, usage_pct),
            }

        return result

    def _generate_workflow_dashboard(
        self, workflow: SessionWorkflow, controls_hint: Optional[str] = None
    ):
        """Generate dashboard layout for a workflow (main + sub-agents).

        Args:
            workflow: Workflow to monitor

        Returns:
            Rich layout for the dashboard
        """
        # Get all files from all sessions in the workflow
        all_files: List[InteractionFile] = []
        for session in workflow.all_sessions:
            all_files.extend(session.non_zero_token_files)

        # Get the most recent file across all sessions
        recent_file = None
        if all_files:
            recent_file = max(all_files, key=lambda f: f.modification_time)

        # Calculate per-model output rates
        per_model_output_rates = self._calculate_per_model_output_rates(workflow)

        # Calculate per-model context usage
        per_model_context = self._get_per_model_context_usage(workflow)

        # Workflow-wide live output rate (tok/s) for the Output Rate panel
        burn_rate = self._calculate_workflow_output_rate(workflow.all_sessions)

        # Get model pricing for quota
        quota = None
        if recent_file:
            pricing = self._lookup_pricing_for_file(recent_file)
            if pricing is not None:
                quota = pricing.session_quota

        # Load tool usage statistics (file mode - no SQLite fallback)
        tool_stats = self._load_tool_stats_for_workflow(
            workflow, preferred_source="files"
        )
        tool_stats_by_model = self._load_tool_stats_by_model_for_workflow(
            workflow, preferred_source="files"
        )

        # Create a combined session-like view for the dashboard
        # We'll pass workflow info to the dashboard UI
        return self.dashboard_ui.create_dashboard_layout(
            session=workflow.main_session,
            recent_file=recent_file,
            pricing_data=self.pricing_data,
            quota=quota,
            per_model_output_rates=per_model_output_rates,
            per_model_context=per_model_context,
            workflow=workflow,  # Pass workflow for additional display
            tool_stats=tool_stats,
            tool_stats_by_model=tool_stats_by_model,
            controls_hint=controls_hint,
            burn_rate=burn_rate,
            completed_turn_counts=None,
            input_counts=None,
        )

    def _calculate_per_model_output_rates(
        self, workflow: SessionWorkflow
    ) -> Dict[str, float]:
        """Calculate p50 output token rate per model across workflow.

        For each model, collects eligible interactions and computes p50 rate.

        Args:
            workflow: Workflow containing all sessions

        Returns:
            Dict mapping model_id to p50 output tokens per second
        """
        model_files: Dict[str, List[InteractionFile]] = {}
        for session in workflow.all_sessions:
            for f in session.non_zero_token_files:
                key = SessionData.agent_model_key(f.agent, f.model_id)
                if key not in model_files:
                    model_files[key] = []
                model_files[key].append(f)

        if not model_files:
            return {}

        result = {}
        for model_id, files in model_files.items():
            result[model_id] = compute_p50_output_rate(files)

        return result

    def _get_per_model_context_usage(
        self, workflow: SessionWorkflow
    ) -> Dict[str, Dict[str, Any]]:
        """Get context window usage for each model in workflow.

        For each model, finds the most recent interaction and calculates context usage.

        Args:
            workflow: Workflow containing all sessions

        Returns:
            Dict mapping model_id to context usage info (context_size, context_window, usage_percentage)
        """
        all_files: List[InteractionFile] = []
        for session in workflow.all_sessions:
            all_files.extend(session.non_zero_token_files)

        if not all_files:
            return {}

        model_most_recent: Dict[str, InteractionFile] = {}
        for f in all_files:
            key = SessionData.agent_model_key(f.agent, f.model_id)
            if key not in model_most_recent:
                model_most_recent[key] = f
            elif f.modification_time > model_most_recent[key].modification_time:
                model_most_recent[key] = f

        result = {}
        default_context_window = 200000

        for model_id, recent_file in model_most_recent.items():
            pricing = self._lookup_pricing_for_file(recent_file)
            if pricing is not None:
                context_window = pricing.context_window
            else:
                context_window = default_context_window

            context_size = (
                recent_file.tokens.input
                + recent_file.tokens.cache_read
                + recent_file.tokens.cache_write
            )

            usage_pct = (
                (context_size / context_window) * 100 if context_window > 0 else 0
            )

            result[model_id] = {
                "context_size": context_size,
                "context_window": context_window,
                "usage_percentage": min(100.0, usage_pct),
            }

        return result

    def _calculate_output_rate(self, session: SessionData) -> float:
        """Calculate p50 output token rate over the last 5 minutes of activity.

        Args:
            session: SessionData object containing all interactions

        Returns:
            P50 output tokens per second over the last 5 minutes
        """
        if not session.files:
            return 0.0

        # Calculate the cutoff time (5 minutes ago)
        cutoff_time = datetime.now() - timedelta(minutes=5)

        # Filter interactions from the last 5 minutes
        recent_interactions = [
            f for f in session.files if f.modification_time >= cutoff_time
        ]

        if not recent_interactions:
            return 0.0

        # Compute p50 from eligible interactions in the window
        rate = compute_p50_output_rate(recent_interactions)
        if rate > 0:
            return rate

        # Fallback: aggregate mean for the window if no eligible interactions
        total_output_tokens = sum(f.tokens.output for f in recent_interactions)
        if total_output_tokens == 0:
            return 0.0

        total_duration_ms = 0
        for f in recent_interactions:
            if f.time_data and f.time_data.duration_ms:
                total_duration_ms += f.time_data.duration_ms

        total_duration_seconds = total_duration_ms / 1000

        if total_duration_seconds > 0:
            return total_output_tokens / total_duration_seconds

        return 0.0

    def _calculate_workflow_output_rate(self, sessions: List[SessionData]) -> float:
        """Calculate p50 output token rate over the last 5 minutes across sessions.

        Pools interactions from every session in a workflow and mirrors the
        single-session logic in _calculate_output_rate (p50 with a mean
        fallback) so the live Output Rate panel reflects the whole workflow.

        Args:
            sessions: All sessions belonging to the workflow

        Returns:
            P50 output tokens per second over the last 5 minutes, or 0.0
        """
        all_files: List[InteractionFile] = []
        for session in sessions:
            all_files.extend(session.files)

        if not all_files:
            return 0.0

        # Use the shared activity-timestamp resolver (time_data first, with a
        # guarded mtime fallback) so this works for SQLite-sourced interactions
        # whose file_path is a non-existent placeholder. A raw modification_time
        # read would raise FileNotFoundError in SQLite mode.
        cutoff_ts = (datetime.now() - timedelta(minutes=5)).timestamp()
        recent_interactions = [
            f for f in all_files if self._get_turn_activity_ts(f) >= cutoff_ts
        ]

        if not recent_interactions:
            return 0.0

        rate = compute_p50_output_rate(recent_interactions)
        if rate > 0:
            return rate

        total_output_tokens = sum(f.tokens.output for f in recent_interactions)
        if total_output_tokens == 0:
            return 0.0

        total_duration_ms = 0
        for f in recent_interactions:
            if f.time_data and f.time_data.duration_ms:
                total_duration_ms += f.time_data.duration_ms

        total_duration_seconds = total_duration_ms / 1000
        if total_duration_seconds > 0:
            return total_output_tokens / total_duration_seconds

        return 0.0

    def _load_tool_stats_for_workflow(
        self,
        workflow: Any,
        preferred_source: Optional[Literal["sqlite", "files"]] = None,
    ) -> List[ToolUsageStats]:
        """Load tool usage statistics for a workflow's sessions.

        Args:
            workflow: Workflow object (SessionWorkflow or WorkflowWrapper)
            preferred_source: Override source selection ("sqlite" or "files").
                Ensures file-mode monitoring doesn't fall back to SQLite.

        Returns:
            List of ToolUsageStats sorted by total_calls descending
        """
        session_ids = [s.session_id for s in workflow.all_sessions]
        return self.data_loader.load_tool_usage(session_ids, preferred_source)

    def _load_tool_stats_by_model_for_workflow(
        self,
        workflow: Any,
        preferred_source: Optional[Literal["sqlite", "files"]] = None,
    ) -> List[ModelToolUsage]:
        """Load tool usage statistics grouped by model for a workflow's sessions.

        Args:
            workflow: Workflow object (SessionWorkflow or WorkflowWrapper)
            preferred_source: Override source selection ("sqlite" or "files").
                Ensures file-mode monitoring doesn't fall back to SQLite.

        Returns:
            List of ModelToolUsage sorted by total_calls descending
        """
        session_ids = [s.session_id for s in workflow.all_sessions]
        return self.data_loader.load_tool_usage_by_model(session_ids, preferred_source)

    def get_session_status(self, base_path: str) -> Dict[str, Any]:
        """Get current status of the most recent session.

        Args:
            base_path: Path to directory containing sessions

        Returns:
            Dictionary with session status information
        """
        recent_session = FileProcessor.get_most_recent_session(base_path)
        if not recent_session:
            return {"status": "no_sessions", "message": "No sessions found"}

        recent_file = None
        if recent_session.files:
            recent_file = max(recent_session.files, key=lambda f: f.modification_time)

        # Calculate how long ago the last activity was
        last_activity = None
        if recent_file:
            last_activity = time.time() - recent_file.modification_time.timestamp()

        # Determine activity status
        activity_status = "unknown"
        if last_activity is not None:
            if last_activity < 60:  # Less than 1 minute
                activity_status = "active"
            elif last_activity < 300:  # Less than 5 minutes
                activity_status = "recent"
            elif last_activity < 1800:  # Less than 30 minutes
                activity_status = "idle"
            else:
                activity_status = "inactive"

        return {
            "status": "found",
            "session_id": recent_session.session_id,
            "interaction_count": recent_session.interaction_count,
            "total_tokens": recent_session.total_tokens.total,
            "total_cost": float(recent_session.calculate_total_cost(self.pricing_data)),
            "models_used": recent_session.models_used,
            "last_activity_seconds": last_activity,
            "activity_status": activity_status,
            "output_rate": self._calculate_output_rate(recent_session),
            "recent_file": {
                "name": recent_file.file_name,
                "model": recent_file.model_id,
                "tokens": recent_file.tokens.total,
            }
            if recent_file
            else None,
        }

    def monitor_single_update(self, base_path: str) -> Optional[Dict[str, Any]]:
        """Get a single update of the monitoring data.

        Args:
            base_path: Path to directory containing sessions

        Returns:
            Monitoring data or None if no session found
        """
        recent_session = FileProcessor.get_most_recent_session(base_path)
        if not recent_session:
            return None

        recent_file = None
        if recent_session.files:
            recent_file = max(recent_session.files, key=lambda f: f.modification_time)

        return {
            "timestamp": time.time(),
            "session": {
                "id": recent_session.session_id,
                "interaction_count": recent_session.interaction_count,
                "total_tokens": recent_session.total_tokens.model_dump(),
                "total_cost": float(
                    recent_session.calculate_total_cost(self.pricing_data)
                ),
                "models_used": recent_session.models_used,
            },
            "recent_interaction": {
                "file_name": recent_file.file_name,
                "model_id": recent_file.model_id,
                "tokens": recent_file.tokens.model_dump(),
                "cost": float(recent_file.calculate_cost(self.pricing_data)),
                "modification_time": recent_file.modification_time.isoformat(),
            }
            if recent_file
            else None,
            "output_rate": self._calculate_output_rate(recent_session),
            "context_usage": self._calculate_context_usage(recent_file)
            if recent_file
            else None,
        }

    def _calculate_context_usage(
        self, interaction_file: InteractionFile
    ) -> Dict[str, Any]:
        """Calculate context window usage for an interaction.

        Args:
            interaction_file: Interaction file to analyze

        Returns:
            Context usage information
        """
        model_pricing = self._lookup_pricing_for_file(interaction_file)
        if model_pricing is None:
            return {
                "context_size": 0,
                "context_window": 200000,
                "usage_percentage": 0.0,
            }

        context_window = model_pricing.context_window

        # Context size = input + cache read + cache write
        context_size = (
            interaction_file.tokens.input
            + interaction_file.tokens.cache_read
            + interaction_file.tokens.cache_write
        )

        usage_percentage = (
            (context_size / context_window) * 100 if context_window > 0 else 0
        )

        return {
            "context_size": context_size,
            "context_window": context_window,
            "usage_percentage": min(100.0, usage_percentage),
        }

    def start_sqlite_workflow_monitoring(
        self,
        refresh_interval: int = 5,
        selected_session_id: Optional[str] = None,
        interactive_switch: bool = False,
        last: Optional[int] = None,
    ):
        """Monitor one SQLite workflow, hydrating only its selected members.

        Candidate metadata is held stable across timer refreshes. Explicit picker
        and navigation commands refresh candidate metadata; Recent Turns and timer
        refreshes load messages only for the selected workflow.
        """
        try:
            db_path = SQLiteProcessor.find_database_path()
            if not db_path:
                self.console.print("[status.error]SQLite database not found.[/status.error]")
                return
            candidates = self._get_sqlite_workflow_metadata(db_path, True, last)
            selected_metadata = next(
                (item for item in candidates if selected_session_id and
                 (item["workflow_id"] == selected_session_id or
                  selected_session_id in item.get("member_session_ids", []))),
                None,
            ) if selected_session_id else (candidates[0] if candidates else None)
            if selected_metadata is None and selected_session_id:
                selected_metadata = SQLiteProcessor.get_workflow_metadata_by_id(selected_session_id, db_path)
            current_workflow = self._hydrate_sqlite_metadata_workflow(selected_metadata, db_path) if selected_metadata else None
            if current_workflow is None:
                self.console.print("[status.error]No sessions found in database.[/status.error]")
                return
            if selected_metadata is None:
                return
            selected_workflow_id = selected_metadata["workflow_id"]
            current_workflow_id = current_workflow["workflow_id"]
            self.prev_tracked = {s.session_id for s in current_workflow["all_sessions"]}
            self.console.print(f"[status.success]Starting live monitoring of workflow: {current_workflow_id}[/status.success]")
            if selected_session_id:
                self.console.print(f"[status.info]Pinned mode: tracking selected ID [metric.value]{selected_session_id}[/metric.value][/status.info]")
            else:
                self.console.print("[status.info]Auto mode: monitoring the workflow selected at startup (selection stays fixed)[/status.info]")
            if current_workflow["has_sub_agents"]:
                self.console.print(f"[status.info]Tracking {current_workflow['session_count']} sessions (1 main + {current_workflow['sub_agent_count']} sub-agents)[/status.info]")
            self.console.print(f"[status.info]Update interval: {refresh_interval} seconds[/status.info]")
            if interactive_switch:
                raw_mode_enabled = self._enable_raw_input_mode()
                self._live_status_line = "Ready."
                self.console.print("[status.info]Interactive controls enabled: press n/p/l/t/1..9/q[/status.info]")
                if not raw_mode_enabled:
                    self.console.print("[status.warning]Raw-key mode unavailable; fallback requires Enter.[/status.warning]")
                    self._live_status_line = "Raw-key mode unavailable; commands require Enter."
            self.console.print("[dim]Press Ctrl+C to exit[/dim]\n")
            with Live(
                self._generate_sqlite_workflow_dashboard(current_workflow, self._controls_hint(interactive_switch)),
                auto_refresh=False,
                console=self.console,
                screen=self._use_alternate_screen(self.console),
                vertical_overflow="crop",
            ) as live:
                target_console = self._resolve_target_console(live)
                last_console_size = (
                    target_console.size if isinstance(target_console, Console) else None
                )
                descriptors = self._describe_sqlite_workflows(candidates)
                next_refresh_at = time.time() + refresh_interval
                while True:
                    if interactive_switch:
                        command = self._poll_live_switch_command()
                        if command in {"q", "quit", "exit"}:
                            break
                        if command in {"t", "turn", "turns", "history"}:
                            def refresh_current_turn_workflow():
                                nonlocal current_workflow, selected_metadata
                                if selected_metadata is None:
                                    return None
                                selected_metadata = self._refresh_sqlite_workflow_metadata(
                                    selected_metadata, db_path
                                )
                                if selected_metadata is None:
                                    return None
                                refreshed = self._hydrate_sqlite_metadata_workflow(selected_metadata, db_path)
                                if refreshed is None:
                                    return None
                                current_workflow = refreshed
                                self.prev_tracked |= {s.session_id for s in refreshed["all_sessions"]}
                                return refreshed
                            available = self._inspect_recent_turns_during_live(
                                live, current_workflow, "Recent Turns", interactive_switch,
                                refresh_workflow=refresh_current_turn_workflow,
                                refresh_interval=refresh_interval,
                                resolve_completed_turn_counts=lambda selected: self._get_completed_turn_counts(
                                    selected, sqlite_mode=True
                                ),
                            )
                            if not available:
                                break
                            current_console_size = (
                                target_console.size
                                if isinstance(target_console, Console)
                                else None
                            )
                            if (
                                current_console_size is not None
                                and last_console_size is not None
                                and current_console_size != last_console_size
                            ):
                                last_console_size = current_console_size
                                if target_console.is_terminal:
                                    target_console.clear()
                            live.update(self._generate_sqlite_workflow_dashboard(current_workflow, self._controls_hint(interactive_switch)), refresh=True)
                            next_refresh_at = time.time() + refresh_interval
                            continue
                        if command in {"l", "list", "s", "show", "n", "next", "p", "prev", "previous"} or (command and command.isdigit()):
                            candidates = self._get_sqlite_workflow_metadata(db_path, True, last)
                            if command in {"l", "list", "s", "show"}:
                                descriptors = self._describe_sqlite_workflows(
                                    candidates, enrich_metrics=True, db_path=db_path
                                )

                                def refresh_sqlite_switcher_descriptors() -> List[Dict[str, Any]]:
                                    nonlocal candidates, descriptors
                                    candidates = self._get_sqlite_workflow_metadata(
                                        db_path, True, last
                                    )
                                    descriptors = self._describe_sqlite_workflows(
                                        candidates, enrich_metrics=True, db_path=db_path
                                    )
                                    return descriptors

                                target_id = self._pick_workflow_during_live(
                                    live,
                                    descriptors,
                                    "Live Workflow Switcher",
                                    interactive_switch,
                                    refresh_descriptors=refresh_sqlite_switcher_descriptors,
                                    active_workflow_id=current_workflow_id,
                                )
                            else:
                                descriptors = self._describe_sqlite_workflows(candidates)
                                target_id, quit_requested = self._handle_live_switch_command(command, descriptors, current_workflow_id)
                                if quit_requested:
                                    break
                            target_metadata = next((item for item in candidates if item["workflow_id"] == target_id or target_id in item.get("member_session_ids", [])), None) if target_id else None
                            if target_metadata is None and target_id:
                                target_metadata = SQLiteProcessor.get_workflow_metadata_by_id(target_id, db_path)
                            if target_metadata:
                                refreshed = self._hydrate_sqlite_metadata_workflow(target_metadata, db_path)
                                if refreshed:
                                    selected_metadata = target_metadata
                                    selected_workflow_id = target_metadata["workflow_id"]
                                    selected_session_id = target_id
                                    current_workflow = refreshed
                                    current_workflow_id = refreshed["workflow_id"]
                                    self.prev_tracked = {s.session_id for s in refreshed["all_sessions"]}
                                    live.update(self._generate_sqlite_workflow_dashboard(refreshed, self._controls_hint(interactive_switch)), refresh=True)
                                    next_refresh_at = time.time() + refresh_interval
                                    continue
                            live.update(self._generate_sqlite_workflow_dashboard(current_workflow, self._controls_hint(interactive_switch)), refresh=True)
                            continue
                        elif command:
                            _, quit_requested = self._handle_live_switch_command(command, descriptors, current_workflow_id)
                            if quit_requested:
                                break
                            live.update(self._generate_sqlite_workflow_dashboard(current_workflow, self._controls_hint(interactive_switch)), refresh=True)
                            continue
                    current_console_size = (
                        target_console.size if isinstance(target_console, Console) else None
                    )
                    if (
                        current_console_size is not None
                        and last_console_size is not None
                        and current_console_size != last_console_size
                    ):
                        last_console_size = current_console_size
                        if target_console.is_terminal:
                            target_console.clear()
                        live.update(
                            self._generate_sqlite_workflow_dashboard(
                                current_workflow, self._controls_hint(interactive_switch)
                            ),
                            refresh=True,
                        )
                    if time.time() < next_refresh_at:
                        time.sleep(0.05)
                        continue
                    refreshed_metadata = (
                        self._refresh_sqlite_workflow_metadata(selected_metadata, db_path)
                        if selected_metadata is not None else None
                    )
                    refreshed = (
                        self._hydrate_sqlite_metadata_workflow(refreshed_metadata, db_path)
                        if refreshed_metadata is not None else None
                    )
                    if refreshed is None:
                        self.console.print("[status.warning]Selected workflow is no longer available.[/status.warning]")
                        break
                    selected_metadata = refreshed_metadata
                    current_workflow = refreshed
                    self.prev_tracked |= {s.session_id for s in refreshed["all_sessions"]}
                    live.update(self._generate_sqlite_workflow_dashboard(refreshed, self._controls_hint(interactive_switch)), refresh=True)
                    next_refresh_at = time.time() + refresh_interval
        except KeyboardInterrupt:
            self.console.print("\n[status.warning]Live monitoring stopped.[/status.warning]")
        finally:
            self._disable_raw_input_mode()

    def _select_most_recent_workflow(
        self, workflows: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """Select the workflow with most recent activity.

        Args:
            workflows: List of workflow dicts

        Returns:
            The workflow with the most recent file modification
        """
        if not workflows:
            raise NoWorkflowsError()
        if len(workflows) == 1:
            return workflows[0]

        def get_latest_activity(workflow: Dict[str, Any]) -> float:
            """Return latest parent-session activity timestamp for workflow sorting."""
            latest = 0.0
            has_file_activity = False
            main_session = workflow.get("main_session")
            if main_session:
                for f in main_session.files:
                    if f.time_data and f.time_data.created:
                        latest = max(latest, f.time_data.created / 1000.0)
                        has_file_activity = True
            if not has_file_activity and main_session:
                start_time = main_session.start_time
                if isinstance(start_time, datetime):
                    latest = start_time.timestamp()
                elif isinstance(start_time, (int, float)):
                    latest = float(start_time)
                else:
                    latest = 0.0
            return latest

        return max(workflows, key=get_latest_activity)

    def _select_most_recent_file_workflow(
        self, workflows: List[SessionWorkflow]
    ) -> SessionWorkflow:
        """Select the file-based workflow with most recent activity.

        Args:
            workflows: List of SessionWorkflow objects

        Returns:
            The workflow with the most recent file modification
        """
        if not workflows:
            raise NoWorkflowsError()
        if len(workflows) == 1:
            return workflows[0]

        def get_latest_parent_activity(workflow: SessionWorkflow) -> float:
            """Return latest main-session file modification timestamp."""
            latest = 0.0
            main = workflow.main_session
            if main:
                for f in main.files:
                    if f.modification_time:
                        latest = max(latest, f.modification_time.timestamp())
            return latest

        return max(workflows, key=get_latest_parent_activity)

    def _generate_sqlite_workflow_dashboard(
        self, workflow: Dict[str, Any], controls_hint: Optional[str] = None
    ):
        """Generate dashboard layout for a SQLite workflow (main + sub-agents).

        Args:
            workflow: Workflow dict from SQLiteProcessor.get_most_recent_workflow()

        Returns:
            Rich layout for the dashboard
        """
        # Get all files from all sessions in the workflow
        all_files = []
        for session in workflow["all_sessions"]:
            all_files.extend(session.non_zero_token_files)

        # Get the most recent file across all sessions
        recent_file = None
        if all_files:
            recent_file = max(
                all_files,
                key=lambda f: (
                    f.time_data.created if f.time_data and f.time_data.created else 0
                ),
            )

        # Calculate per-model output rates for SQLite workflow
        per_model_output_rates = self._calculate_sqlite_per_model_output_rates(workflow)

        # Calculate per-model context usage for SQLite workflow
        per_model_context = self._get_sqlite_per_model_context_usage(workflow)

        # Workflow-wide live output rate (tok/s) for the Output Rate panel
        burn_rate = self._calculate_workflow_output_rate(workflow["all_sessions"])

        # Get model pricing for quota (prefer non-sidecar turns so sidecar pings/compressions
        # do not overwrite the session's primary model quota)
        quota = None
        quota_candidates = [
            f
            for f in all_files
            if (f.agent or "").strip().lower() not in ("keepalive", "dcp")
        ] or all_files
        if quota_candidates:
            quota_file = max(
                quota_candidates,
                key=lambda f: (
                    f.time_data.created if f.time_data and f.time_data.created else 0
                ),
            )
            pricing = self._lookup_pricing_for_file(quota_file)
            if pricing is not None:
                quota = pricing.session_quota

        # Create a workflow wrapper for the dashboard UI
        workflow_wrapper = WorkflowWrapper(workflow, self.pricing_data)

        # Load tool usage statistics (SQLite mode, cached across unchanged ticks)
        db_path_for_tools = self._resolve_turn_db_path()
        can_cache_tools = (
            "_load_tool_stats_for_workflow" not in self.__dict__
            and "_load_tool_stats_by_model_for_workflow" not in self.__dict__
            and getattr(type(self), "_load_tool_stats_for_workflow", None)
            is _ORIG_LIVE_MONITOR_METHODS.get("_load_tool_stats_for_workflow")
            and getattr(type(self), "_load_tool_stats_by_model_for_workflow", None)
            is _ORIG_LIVE_MONITOR_METHODS.get("_load_tool_stats_by_model_for_workflow")
            and type(self.data_loader) is DataLoader
            and "load_tool_usage" not in self.data_loader.__dict__
            and "load_tool_usage_by_model" not in self.data_loader.__dict__
            and getattr(DataLoader, "load_tool_usage", None)
            is _ORIG_DATA_LOADER_METHODS.get("load_tool_usage")
            and getattr(DataLoader, "load_tool_usage_by_model", None)
            is _ORIG_DATA_LOADER_METHODS.get("load_tool_usage_by_model")
            and getattr(
                SQLiteProcessor.load_tool_usage_for_sessions,
                "__func__",
                SQLiteProcessor.load_tool_usage_for_sessions,
            )
            is _ORIG_SQLITE_PROCESSOR_METHODS.get("load_tool_usage_for_sessions")
            and getattr(
                SQLiteProcessor.load_tool_usage_by_model_for_sessions,
                "__func__",
                SQLiteProcessor.load_tool_usage_by_model_for_sessions,
            )
            is _ORIG_SQLITE_PROCESSOR_METHODS.get(
                "load_tool_usage_by_model_for_sessions"
            )
            and db_path_for_tools is not None
            and (
                self.data_loader._resolved_db_path is None
                or Path(self.data_loader._resolved_db_path) == Path(db_path_for_tools)
            )
        )
        db_tool_sig = (
            self._db_file_stat_signature(db_path_for_tools)
            if can_cache_tools
            else None
        )
        if can_cache_tools and db_tool_sig is not None:
            session_tool_sig = tuple(
                (s.session_id, len(s.files), s.total_tokens.total)
                for s in workflow_wrapper.all_sessions
            )
            tool_cache_key = (db_tool_sig, session_tool_sig)
            if tool_cache_key not in self._sqlite_tool_stats_cache:
                self._sqlite_tool_stats_cache.clear()
                by_model_res = self._load_tool_stats_by_model_for_workflow(
                    workflow_wrapper, preferred_source="sqlite"
                )
                if len(by_model_res) > 1:
                    agg_tools: Dict[str, Dict[str, int]] = {}
                    for m_usage in by_model_res:
                        for t_stat in m_usage.tool_stats:
                            t_acc = agg_tools.setdefault(
                                t_stat.tool_name,
                                {
                                    "total_calls": 0,
                                    "success_count": 0,
                                    "failure_count": 0,
                                    "input_tokens": 0,
                                    "output_tokens": 0,
                                    "cache_read_tokens": 0,
                                    "cache_write_tokens": 0,
                                },
                            )
                            t_acc["total_calls"] += t_stat.total_calls
                            t_acc["success_count"] += t_stat.success_count
                            t_acc["failure_count"] += t_stat.failure_count
                            t_acc["input_tokens"] += t_stat.input_tokens
                            t_acc["output_tokens"] += t_stat.output_tokens
                            t_acc["cache_read_tokens"] += t_stat.cache_read_tokens
                            t_acc["cache_write_tokens"] += t_stat.cache_write_tokens
                    flat_res: List[ToolUsageStats] = [
                        ToolUsageStats(tool_name=t_name, **vals)
                        for t_name, vals in agg_tools.items()
                    ]
                    flat_res.sort(key=lambda s: s.total_calls, reverse=True)
                elif len(by_model_res) == 1:
                    flat_res = list(by_model_res[0].tool_stats)
                else:
                    flat_res = self._load_tool_stats_for_workflow(
                        workflow_wrapper, preferred_source="sqlite"
                    )
                self._sqlite_tool_stats_cache[tool_cache_key] = (flat_res, by_model_res)
            tool_stats, tool_stats_by_model = self._sqlite_tool_stats_cache[tool_cache_key]
        else:
            tool_stats = self._load_tool_stats_for_workflow(
                workflow_wrapper, preferred_source="sqlite"
            )
            tool_stats_by_model = self._load_tool_stats_by_model_for_workflow(
                workflow_wrapper, preferred_source="sqlite"
            )

        # Use the existing dashboard UI
        # Note: WorkflowWrapper mimics SessionWorkflow interface for dashboard compatibility

        return self.dashboard_ui.create_dashboard_layout(
            session=workflow["main_session"],
            recent_file=recent_file,
            pricing_data=self.pricing_data,
            quota=quota,
            per_model_output_rates=per_model_output_rates,
            per_model_context=per_model_context,
            workflow=cast(Any, workflow_wrapper),
            tool_stats=tool_stats,
            tool_stats_by_model=tool_stats_by_model,
            controls_hint=controls_hint,
            burn_rate=burn_rate,
            completed_turn_counts=self._get_completed_turn_counts(workflow, sqlite_mode=True),
            input_counts=self._get_input_counts(workflow, sqlite_mode=True),
        )

    def _calculate_sqlite_per_model_output_rates(
        self, workflow: Dict[str, Any]
    ) -> Dict[str, float]:
        """Calculate p50 output token rate per model for SQLite workflow.

        For each model, collects eligible interactions and computes p50 rate.

        Args:
            workflow: Workflow dict from SQLite

        Returns:
            Dict mapping model_id to p50 output tokens per second
        """
        model_files: Dict[str, List[InteractionFile]] = {}
        for session in workflow["all_sessions"]:
            for f in session.non_zero_token_files:
                key = SessionData.agent_model_key(f.agent, f.model_id)
                if key not in model_files:
                    model_files[key] = []
                model_files[key].append(f)

        if not model_files:
            return {}

        result = {}
        for model_id, files in model_files.items():
            result[model_id] = compute_p50_output_rate(files)

        return result

    def _get_sqlite_per_model_context_usage(
        self, workflow: Dict[str, Any]
    ) -> Dict[str, Dict[str, Any]]:
        """Get context window usage for each model in SQLite workflow.

        For each model, finds the most recent interaction and calculates context usage.

        Args:
            workflow: Workflow dict from SQLite

        Returns:
            Dict mapping model_id to context usage info
        """
        all_files = []
        for session in workflow["all_sessions"]:
            all_files.extend(session.non_zero_token_files)

        if not all_files:
            return {}

        model_most_recent: Dict[str, Any] = {}
        for f in all_files:
            key = SessionData.agent_model_key(f.agent, f.model_id)
            if key not in model_most_recent:
                model_most_recent[key] = f
            elif f.time_data and f.time_data.created:
                existing = model_most_recent[key]
                existing_time = (
                    existing.time_data.created
                    if existing.time_data and existing.time_data.created
                    else 0
                )
                if f.time_data.created > existing_time:
                    model_most_recent[key] = f

        result = {}
        default_context_window = 200000

        for model_id, recent_file in model_most_recent.items():
            pricing = self._lookup_pricing_for_file(recent_file)
            if pricing is not None:
                context_window = pricing.context_window
            else:
                context_window = default_context_window

            context_size = (
                recent_file.tokens.input
                + recent_file.tokens.cache_read
                + recent_file.tokens.cache_write
            )

            usage_pct = (
                (context_size / context_window) * 100 if context_window > 0 else 0
            )

            result[model_id] = {
                "context_size": context_size,
                "context_window": context_window,
                "usage_percentage": min(100.0, usage_pct),
            }

        return result

    def validate_monitoring_setup(
        self, base_path: Optional[str] = None
    ) -> Dict[str, Any]:
        """Validate that monitoring can be set up properly.

        Args:
            base_path: Path to directory containing sessions (optional, for legacy mode)

        Returns:
            Validation results
        """
        issues = []
        warnings = []
        info = {}

        # First check for SQLite database (v1.2.0+)
        db_path = SQLiteProcessor.find_database_path()
        if db_path:
            stats = SQLiteProcessor.get_database_stats(db_path)
            if stats.get("exists"):
                info["sqlite"] = {
                    "available": True,
                    "path": str(db_path),
                    "sessions": stats.get("session_count", 0),
                    "sub_agents": stats.get("sub_agent_count", 0),
                }
            else:
                warnings.append("SQLite database found but cannot read stats")
        else:
            info["sqlite"] = {"available": False}

        # Check for file-based storage (legacy)
        base_path = base_path or (
            self.paths_config.messages_dir if self.paths_config else None
        )
        if base_path:
            base_path_obj = Path(base_path)
            if base_path_obj.exists() and base_path_obj.is_dir():
                session_dirs = FileProcessor.find_session_directories(base_path)
                if session_dirs:
                    info["files"] = {
                        "available": True,
                        "path": str(base_path),
                        "sessions": len(session_dirs),
                    }
                else:
                    info["files"] = {
                        "available": True,
                        "path": str(base_path),
                        "sessions": 0,
                    }
            else:
                info["files"] = {"available": False}
        else:
            info["files"] = {"available": False}

        # Check pricing data
        if not self.pricing_data:
            zero_cost = (
                self.currency_converter.format(Decimal("0"))
                if self.currency_converter
                else "$0.00"
            )
            warnings.append(
                f"No pricing data available - costs will show as {zero_cost}"
            )

        # Determine if at least one source is available
        if not info["sqlite"]["available"] and not info["files"].get("available"):
            issues.append(
                "No session data source found. Expected SQLite database or file storage."
            )

        return {
            "valid": len(issues) == 0,
            "issues": issues,
            "warnings": warnings,
            "info": info,
        }


_ORIG_LIVE_MONITOR_METHODS: Dict[str, Any] = {
    name: getattr(LiveMonitor, name)
    for name in (
        "_print_workflow_picker_table",
        "_print_recent_turn_picker_table",
        "_load_sqlite_part_payloads_for_turn",
        "_load_sqlite_text_parts_for_turn",
        "_load_sqlite_tool_parts_for_turn",
        "_load_sqlite_user_text_for_turn",
        "_load_sqlite_turn_trigger_for_turn",
        "_load_tool_stats_for_workflow",
        "_load_tool_stats_by_model_for_workflow",
    )
    if hasattr(LiveMonitor, name)
}

_ORIG_DATA_LOADER_METHODS: Dict[str, Any] = {
    name: getattr(DataLoader, name)
    for name in ("load_tool_usage", "load_tool_usage_by_model")
    if hasattr(DataLoader, name)
}
