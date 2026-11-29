"""SQLite database utilities for OpenCode v1.2.0+ session storage."""

import json
import math
import os
import sqlite3
import statistics
import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import Dict, FrozenSet, List, Optional, Any, Generator, Sequence, Tuple
from datetime import datetime, timezone

from ..utils.file_utils import FileProcessor
from ..models.session import SessionData, InteractionFile, TokenUsage, TimeData
from ..models.tool_usage import ToolUsageStats, ToolUsageSummary, ModelToolUsage
from ..models.analytics import ModelDetailStats


class SQLiteProcessor:
    """Handles SQLite database queries for OpenCode v1.2.0+ session storage."""

    DEFAULT_DB_PATH = Path.home() / ".local" / "share" / "opencode" / "opencode.db"
    _SIDECAR_AGENTS: FrozenSet[str] = frozenset({"keepalive", "dcp"})
    _keepalive_replay_cache: Dict[
        Tuple[str, int, int], Dict[str, List[Dict[str, Any]]]
    ] = {}
    _keepalive_cache_lock = threading.Lock()
    _dcp_side_call_cache: Dict[
        Tuple[str, int, int, int], Dict[str, List[Dict[str, Any]]]
    ] = {}
    _dcp_cache_lock = threading.Lock()

    @staticmethod
    def find_database_path(custom_path: Optional[Path] = None) -> Optional[Path]:
        """Find the OpenCode SQLite database.

        Args:
            custom_path: Optional custom path to check first

        Returns:
            Path to database file if found, None otherwise
        """
        import os

        candidates: List[Path] = []

        # 1) Explicit custom path (highest priority)
        if custom_path:
            candidates.append(Path(custom_path))

        # 2) Environment override
        env_db_path = os.environ.get("OCMONITOR_DATABASE_FILE")
        if env_db_path:
            candidates.append(Path(os.path.expanduser(os.path.expandvars(env_db_path))))

        xdg_data_home = os.environ.get("XDG_DATA_HOME")
        xdg_db_path = (
            Path(os.path.expanduser(os.path.expandvars(xdg_data_home)))
            / "opencode"
            / "opencode.db"
            if xdg_data_home
            else None
        )
        shipped_default_db_path = Path(
            os.path.expanduser("~/.local/share/opencode/opencode.db")
        )

        # 3) Explicitly customized config path (if available)
        configured_is_custom = False
        try:
            from ..config import config_manager

            paths_cfg = config_manager.config.paths
            configured_db_path = paths_cfg.database_file
            if configured_db_path:
                expanded_cfg_path = Path(
                    os.path.expanduser(os.path.expandvars(configured_db_path))
                )
                is_default_field = "database_file" not in getattr(
                    paths_cfg, "model_fields_set", {"database_file"}
                )
                if (
                    not is_default_field
                    and expanded_cfg_path != shipped_default_db_path
                    and expanded_cfg_path != SQLiteProcessor.DEFAULT_DB_PATH
                ):
                    configured_is_custom = True
                    candidates.append(expanded_cfg_path)
        except Exception:
            # Config is optional for path discovery; continue with defaults
            pass

        # 4) Default database location:
        #    XDG_DATA_HOME supplies the default only when database_file is not customized;
        #    when XDG_DATA_HOME is set, do not fall back to the host default.
        if xdg_db_path is not None:
            if not configured_is_custom:
                candidates.append(xdg_db_path)
        else:
            candidates.append(SQLiteProcessor.DEFAULT_DB_PATH)

            if os.name == "nt":
                candidates.append(
                    Path(os.environ.get("APPDATA", "")) / "opencode" / "opencode.db"
                )

        for candidate in candidates:
            if candidate.exists():
                return candidate

        return None

    @staticmethod
    def _get_connection(db_path: Path) -> sqlite3.Connection:
        """Create a database connection with proper settings."""
        conn = sqlite3.connect(db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    @classmethod
    def _detect_schema_version(cls, conn: sqlite3.Connection) -> str:
        """Detect OpenCode SQLite schema version.

        Prefers 'v2' (session_v2 + session_message) when both tables exist,
        including after in-place migration where frozen V1 tables remain.
        """
        try:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('session_v2', 'session_message')"
            ).fetchall()
            if {row[0] for row in rows} == {"session_v2", "session_message"}:
                return "v2"
        except sqlite3.Error:
            pass
        return "v1"

    @staticmethod
    def _has_session_part_table(conn: sqlite3.Connection) -> bool:
        """Return True when OpenCode v2's `session_part` table exists on `conn`."""
        try:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'session_part'"
            ).fetchone()
            return row is not None
        except sqlite3.Error:
            return False

    @classmethod
    def _session_table(cls, conn: sqlite3.Connection) -> str:
        """Return active session table name for the connection's schema."""
        return "session_v2" if cls._detect_schema_version(conn) == "v2" else "session"

    @classmethod
    def _message_table(cls, conn: sqlite3.Connection) -> str:
        """Return active message table name for the connection's schema."""
        return "session_message" if cls._detect_schema_version(conn) == "v2" else "message"

    @staticmethod
    def _extract_model_name(model_data: Any) -> str:
        """Extract model name from various possible locations in message data."""
        if isinstance(model_data, dict):
            # Try modelID directly
            if "modelID" in model_data and model_data["modelID"]:
                return model_data["modelID"]
            # Try nested model.modelID (1.x) or model.id (2.x)
            if "model" in model_data and isinstance(model_data["model"], dict):
                nested = model_data["model"]
                return nested.get("modelID") or nested.get("id") or "unknown"
        return "unknown"

    @staticmethod
    def _extract_provider_id(model_data: Any) -> Optional[str]:
        """Extract provider ID from top-level providerID (1.x) or nested model.providerID (2.x)."""
        if isinstance(model_data, dict):
            raw_provider = model_data.get("providerID")
            if not raw_provider and isinstance(model_data.get("model"), dict):
                raw_provider = model_data["model"].get("providerID")
            if raw_provider and isinstance(raw_provider, str):
                return raw_provider.lower() or None
        return None

    @staticmethod
    def _extract_tokens(message_json: Dict[str, Any]) -> TokenUsage:
        """Extract token usage from message JSON data."""
        tokens_data = message_json.get("tokens", {})
        cache_data = tokens_data.get("cache", {})

        return TokenUsage(
            input=max(0, tokens_data.get("input", 0) or 0),
            output=max(0, tokens_data.get("output", 0) or 0),
            cache_write=max(0, cache_data.get("write", 0) or 0),
            cache_read=max(0, cache_data.get("read", 0) or 0),
            reasoning=max(0, tokens_data.get("reasoning", 0) or 0),
        )

    @staticmethod
    def _extract_time_data(message_json: Dict[str, Any]) -> Optional[TimeData]:
        """Extract timing information from message JSON data."""
        time_data = message_json.get("time", {})
        if time_data:
            return TimeData(
                created=time_data.get("created"), completed=time_data.get("completed")
            )
        return None

    @staticmethod
    def _extract_project_path(message_json: Dict[str, Any]) -> Optional[str]:
        """Extract project path from message JSON data."""
        path_data = message_json.get("path", {})
        if path_data:
            # Prefer cwd, fallback to root
            return path_data.get("cwd") or path_data.get("root")
        return None

    @staticmethod
    def _extract_agent(message_json: Dict[str, Any]) -> Optional[str]:
        """Extract agent type from message JSON data."""
        return message_json.get("agent")

    @classmethod
    def parse_message_data(
        cls,
        message_data_str: str,
        session_id: str,
        message_id: Optional[str] = None,
        time_created: Optional[int] = None,
        time_updated: Optional[int] = None,
        message_type: Optional[str] = None,
    ) -> Optional[InteractionFile]:
        """Parse a message data JSON string into an InteractionFile.

        Args:
            message_data_str: JSON string from message.data column
            session_id: ID of the session this message belongs to
            message_id: Optional SQLite message ID for related part lookup
            time_created: Optional SQLite message creation timestamp
            time_updated: Optional SQLite message update timestamp
            message_type: Optional v2 session_message.type column value

        Returns:
            InteractionFile object or None if parsing failed
        """
        try:
            data = json.loads(message_data_str)
        except (json.JSONDecodeError, TypeError):
            return None

        if not isinstance(data, dict):
            return None

        # Only process assistant messages with tokens
        role = message_type or data.get("role", "")
        if not role and "tokens" in data and isinstance(data.get("model"), dict):
            role = "assistant"
        if role != "assistant":
            return None

        tokens = cls._extract_tokens(data)
        time_data = cls._extract_time_data(data)
        project_path = cls._extract_project_path(data)
        agent = cls._extract_agent(data)
        model_id = cls._extract_model_name(data).lower()
        provider_id = cls._extract_provider_id(data)
        finish_reason = data.get("finish")
        raw_data = dict(data)
        if message_id is not None:
            raw_data["_message_id"] = message_id
        if time_created is not None:
            raw_data["_message_time_created"] = time_created
        if time_updated is not None:
            raw_data["_message_time_updated"] = time_updated

        return InteractionFile(
            file_path=Path("sqlite") / session_id,  # Placeholder path
            session_id=session_id,
            model_id=model_id,
            provider_id=provider_id,
            tokens=tokens,
            time_data=time_data,
            project_path=project_path,
            agent=agent,
            finish_reason=finish_reason,
            raw_data=raw_data,
        )

    @staticmethod
    def _resolve_connection_db_path(conn: sqlite3.Connection) -> Optional[Path]:
        """Resolve filesystem path for ``conn``'s ``main`` database, or ``None`` if transient."""
        try:
            rows = conn.execute("PRAGMA database_list").fetchall()
        except sqlite3.Error:
            return None
        for row in rows:
            try:
                name = row[1]
                file_path_str = row[2]
            except (IndexError, KeyError, TypeError):
                continue
            if name == "main":
                if (
                    not file_path_str
                    or not isinstance(file_path_str, str)
                    or file_path_str == ":memory:"
                ):
                    return None
                return Path(file_path_str)
        return None

    @staticmethod
    def _coerce_nonneg_int(value: Any, default: int = 0) -> int:
        """Coerce numeric value to a non-negative integer, rejecting booleans and non-finite floats."""
        if isinstance(value, bool) or value is None:
            return default
        if isinstance(value, float) and not math.isfinite(value):
            return default
        try:
            return max(0, int(value))
        except (TypeError, ValueError, OverflowError):
            return default

    @classmethod
    def _load_keepalive_replay_file(
        cls, file_path: Path
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Load and cache keepalive v2 JSONL records grouped by ``sessionID``.

        Invariants & Threading:
            - Keyed by ``(str(file_path), st.st_mtime_ns, st.st_size)`` so polling
              across many sessions parses each file write at most once.
            - Protected by ``_keepalive_cache_lock`` and evicts stale entries for
              the same file path when mtime/size changes or the file disappears.
            - Malformed or truncated trailing JSONL lines are skipped without error.
        """
        file_key = str(file_path)
        try:
            st = file_path.stat()
        except OSError:
            with cls._keepalive_cache_lock:
                stale = [k for k in cls._keepalive_replay_cache if k[0] == file_key]
                for k in stale:
                    cls._keepalive_replay_cache.pop(k, None)
            return {}

        cache_key = (file_key, st.st_mtime_ns, st.st_size)
        with cls._keepalive_cache_lock:
            cached = cls._keepalive_replay_cache.get(cache_key)
        if cached is not None:
            return cached

        grouped: Dict[str, List[Dict[str, Any]]] = {}
        try:
            with file_path.open("r", encoding="utf-8", errors="replace") as fh:
                for raw_line in fh:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except (json.JSONDecodeError, TypeError, ValueError):
                        continue
                    if not isinstance(record, dict):
                        continue
                    sid = record.get("sessionID")
                    if not isinstance(sid, str) or not sid:
                        continue
                    grouped.setdefault(sid, []).append(record)
        except OSError:
            return {}

        with cls._keepalive_cache_lock:
            stale = [
                k
                for k in cls._keepalive_replay_cache
                if k[0] == file_key and k != cache_key
            ]
            for k in stale:
                cls._keepalive_replay_cache.pop(k, None)
            cls._keepalive_replay_cache[cache_key] = grouped
        return grouped

    @classmethod
    def _parse_keepalive_replay_record(
        cls, record: Dict[str, Any], session_id: str, db_path: Path
    ) -> Optional[InteractionFile]:
        """Convert one keepalive v2 JSONL record into a synthetic ``InteractionFile``."""
        raw_version = record.get("v")
        if isinstance(raw_version, bool) or raw_version != 1:
            return None

        raw_at = record.get("at")
        if isinstance(raw_at, bool) or raw_at is None:
            return None
        if isinstance(raw_at, float) and not math.isfinite(raw_at):
            return None
        try:
            at_ms = int(raw_at)
            datetime.fromtimestamp(at_ms / 1000.0)
        except (TypeError, ValueError, OverflowError, OSError):
            return None

        latency_ms = cls._coerce_nonneg_int(record.get("latencyMs"), 0)
        raw_completed = record.get("completedAt")
        completed_ms: Optional[int] = None
        if not isinstance(raw_completed, bool) and raw_completed is not None:
            if isinstance(raw_completed, float) and not math.isfinite(raw_completed):
                return None
            try:
                completed_ms = int(raw_completed)
            except (TypeError, ValueError, OverflowError):
                return None
        if completed_ms is None:
            completed_ms = at_ms + latency_ms
        try:
            datetime.fromtimestamp(completed_ms / 1000.0)
        except (TypeError, ValueError, OverflowError, OSError):
            return None

        raw_provider = record.get("providerID")
        provider_id = (
            raw_provider.strip().lower()
            if isinstance(raw_provider, str) and raw_provider.strip()
            else None
        )

        raw_model = record.get("modelID")
        model_id = "unknown"
        if isinstance(raw_model, str) and raw_model.strip():
            candidate_model = raw_model.strip()
            if provider_id and candidate_model.lower().startswith(f"{provider_id}/"):
                candidate_model = candidate_model[len(provider_id) + 1 :].strip()
            if candidate_model:
                model_id = candidate_model.lower()

        gap_val = record.get("gapId")
        gap_str = (
            str(gap_val)
            if gap_val is not None and not isinstance(gap_val, bool)
            else "0"
        )
        seq_val = record.get("seq")
        seq_str = (
            str(seq_val)
            if seq_val is not None and not isinstance(seq_val, bool)
            else "?"
        )
        cap_val = record.get("cap")
        cap_str = (
            str(cap_val)
            if cap_val is not None and not isinstance(cap_val, bool)
            else "?"
        )
        raw_source_agent = record.get("agent")
        source_agent = (
            raw_source_agent.strip()
            if isinstance(raw_source_agent, str) and raw_source_agent.strip()
            else "main"
        )
        raw_checkpoint = record.get("checkpoint")
        checkpoint = (
            raw_checkpoint.strip()
            if isinstance(raw_checkpoint, str) and raw_checkpoint.strip()
            else "unknown"
        )

        tokens = TokenUsage(
            input=cls._coerce_nonneg_int(record.get("inputTokens"), 0),
            output=cls._coerce_nonneg_int(record.get("outputTokens"), 0),
            reasoning=0,
            cache_write=cls._coerce_nonneg_int(record.get("cacheWrite"), 0),
            cache_read=cls._coerce_nonneg_int(record.get("cacheRead"), 0),
        )
        time_data = TimeData(created=at_ms, completed=completed_ms)
        raw_data = dict(record)
        raw_data.pop("_message_id", None)
        raw_data["role"] = "assistant"
        raw_data["assistant"] = (
            f"[keepalive {seq_str}/{cap_str}] ({source_agent}, abort={checkpoint})"
        )

        return InteractionFile(
            file_path=Path(f"{db_path}#keepalive:{gap_str}:{seq_str}:{at_ms}"),
            session_id=session_id,
            model_id=model_id,
            provider_id=provider_id,
            tokens=tokens,
            time_data=time_data,
            agent="keepalive",
            raw_data=raw_data,
        )

    @classmethod
    def _load_keepalive_replay_interactions(
        cls, conn: sqlite3.Connection, session_id: str
    ) -> List[InteractionFile]:
        """Load keepalive v2 replay interactions for ``session_id`` across active + rotated ledgers."""
        db_path = cls._resolve_connection_db_path(conn)
        if db_path is None:
            return []

        keepalive_dir = db_path.parent / "storage" / "plugin" / "keepalive"
        replay_files = (
            keepalive_dir / "replays-v2.jsonl",
            keepalive_dir / "replays-v2.jsonl.1",
        )
        interactions: List[InteractionFile] = []
        seen_paths: set = set()
        for replay_file in replay_files:
            grouped = cls._load_keepalive_replay_file(replay_file)
            for record in grouped.get(session_id, ()):
                interaction = cls._parse_keepalive_replay_record(
                    record, session_id, db_path
                )
                if interaction is None:
                    continue
                if interaction.file_path in seen_paths:
                    continue
                seen_paths.add(interaction.file_path)
                interactions.append(interaction)
        return interactions

    @classmethod
    def _load_dcp_side_call_file(
        cls, file_path: Path
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Load and cache DCP side-call v1 JSONL records grouped by ``sessionID``.

        Invariants & Threading:
            - Keyed by ``(resolved_path, st.st_mtime_ns, st.st_size, st.st_ino)`` so
              repeated polls across sessions parse each ledger write at most once and
              detect atomic file rotation even when size or mtime collides.
            - Protected by ``_dcp_cache_lock`` and evicts stale entries for the same
              resolved path when stat metadata changes or the file is removed.
            - Malformed or truncated trailing JSONL lines are skipped without raising.
        """
        resolved_key = os.path.realpath(file_path)
        try:
            st = file_path.stat()
        except OSError:
            with cls._dcp_cache_lock:
                stale = [
                    k for k in cls._dcp_side_call_cache if k[0] == resolved_key
                ]
                for k in stale:
                    cls._dcp_side_call_cache.pop(k, None)
            return {}

        cache_key = (resolved_key, st.st_mtime_ns, st.st_size, st.st_ino)
        with cls._dcp_cache_lock:
            cached = cls._dcp_side_call_cache.get(cache_key)
        if cached is not None:
            return cached

        grouped: Dict[str, List[Dict[str, Any]]] = {}
        try:
            with file_path.open("r", encoding="utf-8", errors="replace") as fh:
                for raw_line in fh:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except (json.JSONDecodeError, TypeError, ValueError):
                        continue
                    if not isinstance(record, dict):
                        continue
                    sid = record.get("sessionID")
                    if not isinstance(sid, str) or not sid:
                        continue
                    grouped.setdefault(sid, []).append(record)
        except OSError:
            return {}

        with cls._dcp_cache_lock:
            stale = [
                k
                for k in cls._dcp_side_call_cache
                if k[0] == resolved_key and k != cache_key
            ]
            for k in stale:
                cls._dcp_side_call_cache.pop(k, None)
            cls._dcp_side_call_cache[cache_key] = grouped
        return grouped

    @classmethod
    def _parse_dcp_side_call_record(
        cls, record: Dict[str, Any], session_id: str, db_path: Path
    ) -> Optional[InteractionFile]:
        """Convert one DCP side-call v1 JSONL record into a synthetic ``InteractionFile``.

        Invariants & Error Behavior:
            - Requires ``v == 1``, a valid finite timestamp ``at``, and positive visible
              ``tokens.total > 0`` (DCP side calls never inherit parent prompt tokens).
            - Normalizes ``provider_id`` and strips any leading ``"{provider_id}/"`` prefix
              from ``model_id``.
            - Preserves valid finite non-negative numeric ``cost`` when present and formats
              ``raw_data["assistant"]`` as ``"[dcp <purpose>] (<source_agent>[, est])"``.
        """
        raw_version = record.get("v")
        if isinstance(raw_version, bool) or raw_version != 1:
            return None

        raw_at = record.get("at")
        if isinstance(raw_at, bool) or raw_at is None:
            return None
        if isinstance(raw_at, float) and not math.isfinite(raw_at):
            return None
        try:
            at_ms = int(raw_at)
            datetime.fromtimestamp(at_ms / 1000.0)
        except (TypeError, ValueError, OverflowError, OSError):
            return None

        latency_ms = cls._coerce_nonneg_int(record.get("latencyMs"), 0)
        raw_completed = record.get("completedAt")
        completed_ms: Optional[int] = None
        if not isinstance(raw_completed, bool) and raw_completed is not None:
            if isinstance(raw_completed, float) and not math.isfinite(raw_completed):
                return None
            try:
                completed_ms = int(raw_completed)
            except (TypeError, ValueError, OverflowError):
                return None
        if completed_ms is None:
            completed_ms = at_ms + latency_ms
        try:
            datetime.fromtimestamp(completed_ms / 1000.0)
        except (TypeError, ValueError, OverflowError, OSError):
            return None

        tokens = TokenUsage(
            input=cls._coerce_nonneg_int(record.get("inputTokens"), 0),
            output=cls._coerce_nonneg_int(record.get("outputTokens"), 0),
            reasoning=cls._coerce_nonneg_int(record.get("reasoningTokens"), 0),
            cache_write=cls._coerce_nonneg_int(record.get("cacheWrite"), 0),
            cache_read=cls._coerce_nonneg_int(record.get("cacheRead"), 0),
        )
        if tokens.total == 0:
            return None

        raw_provider = record.get("providerID")
        provider_id = (
            raw_provider.strip().lower()
            if isinstance(raw_provider, str) and raw_provider.strip()
            else None
        )

        raw_model = record.get("modelID")
        model_id = "unknown"
        if isinstance(raw_model, str) and raw_model.strip():
            candidate_model = raw_model.strip()
            if provider_id and candidate_model.lower().startswith(f"{provider_id}/"):
                candidate_model = candidate_model[len(provider_id) + 1 :].strip()
            if candidate_model:
                model_id = candidate_model.lower()

        raw_purpose = record.get("purpose")
        purpose = (
            raw_purpose.strip()
            if isinstance(raw_purpose, str) and raw_purpose.strip()
            else "side"
        )
        raw_source_agent = record.get("agent")
        source_agent = (
            raw_source_agent.strip()
            if isinstance(raw_source_agent, str) and raw_source_agent.strip()
            else "main"
        )
        estimated = record.get("estimated") is True

        raw_id = record.get("id")
        if isinstance(raw_id, str) and raw_id.strip():
            call_id = raw_id.strip()
        elif raw_id is not None and not isinstance(raw_id, bool):
            call_id = str(raw_id)
        else:
            call_id = f"{purpose}:{source_agent}"

        time_data = TimeData(created=at_ms, completed=completed_ms)
        raw_data = dict(record)
        raw_data.pop("_message_id", None)
        raw_data["role"] = "assistant"
        raw_cost = record.get("cost")
        if (
            isinstance(raw_cost, (int, float))
            and not isinstance(raw_cost, bool)
            and math.isfinite(raw_cost)
            and raw_cost >= 0
        ):
            raw_data["cost"] = raw_cost
        else:
            raw_data.pop("cost", None)
        raw_data["assistant"] = (
            f"[dcp {purpose}] ({source_agent}{', est' if estimated else ''})"
        )

        return InteractionFile(
            file_path=Path(f"{db_path}#dcp:{call_id}:{at_ms}"),
            session_id=session_id,
            model_id=model_id,
            provider_id=provider_id,
            tokens=tokens,
            time_data=time_data,
            agent="dcp",
            raw_data=raw_data,
        )

    @classmethod
    def _load_dcp_side_call_interactions(
        cls, conn: sqlite3.Connection, session_id: str
    ) -> List[InteractionFile]:
        """Load DCP side-call v1 interactions for ``session_id`` across active + rotated ledgers."""
        db_path = cls._resolve_connection_db_path(conn)
        if db_path is None:
            return []

        dcp_dir = db_path.parent / "storage" / "plugin" / "dcp"
        ledger_files = (
            dcp_dir / "side-calls-v1.jsonl",
            dcp_dir / "side-calls-v1.jsonl.1",
        )
        interactions: List[InteractionFile] = []
        seen_paths: set = set()
        for ledger_file in ledger_files:
            grouped = cls._load_dcp_side_call_file(ledger_file)
            for record in grouped.get(session_id, ()):
                interaction = cls._parse_dcp_side_call_record(
                    record, session_id, db_path
                )
                if interaction is None:
                    continue
                if interaction.file_path in seen_paths:
                    continue
                seen_paths.add(interaction.file_path)
                interactions.append(interaction)
        return interactions

    @classmethod
    def _iter_all_dcp_side_call_interactions(
        cls, db_path: Path
    ) -> List[InteractionFile]:
        """Load deduplicated positive-token DCP side-call interactions across all sessions for ``db_path``."""
        dcp_dir = db_path.parent / "storage" / "plugin" / "dcp"
        ledger_files = (
            dcp_dir / "side-calls-v1.jsonl",
            dcp_dir / "side-calls-v1.jsonl.1",
        )
        interactions: List[InteractionFile] = []
        seen_keys: set = set()
        for ledger_file in ledger_files:
            grouped = cls._load_dcp_side_call_file(ledger_file)
            for session_id, records in grouped.items():
                for record in records:
                    interaction = cls._parse_dcp_side_call_record(
                        record, session_id, db_path
                    )
                    if interaction is None:
                        continue
                    dedup_key = (session_id, interaction.file_path)
                    if dedup_key in seen_keys:
                        continue
                    seen_keys.add(dedup_key)
                    interactions.append(interaction)
        return interactions

    @classmethod
    def _positive_dcp_session_activity(
        cls,
        db_path: Optional[Path],
        session_ids: Optional[set] = None,
    ) -> Dict[str, Tuple[int, int]]:
        """Return ``{session_id: (first_created_ms, last_activity_ms)}`` for positive-token DCP side calls.

        Scans mtime-cached DCP side-call ledgers (``side-calls-v1.jsonl[.1]``) without
        hydrating SQLite message rows. Keepalive replays intentionally remain excluded here
        so passive keepalive pings on an empty ACP/orphan parent never promote that parent
        over its orphan child group.
        """
        if db_path is None:
            return {}

        dcp_dir = db_path.parent / "storage" / "plugin" / "dcp"
        dcp_files = (
            dcp_dir / "side-calls-v1.jsonl",
            dcp_dir / "side-calls-v1.jsonl.1",
        )

        activity: Dict[str, Tuple[int, int]] = {}
        seen_keys: set = set()

        for ledger_file in dcp_files:
            grouped = cls._load_dcp_side_call_file(ledger_file)
            if not grouped:
                continue
            target_sids = (
                (sid for sid in session_ids if sid in grouped)
                if session_ids is not None
                else grouped.keys()
            )
            for sid in target_sids:
                for record in grouped.get(sid, ()):
                    interaction = cls._parse_dcp_side_call_record(record, sid, db_path)
                    if interaction is None or interaction.tokens.total <= 0:
                        continue
                    dedup_key = (sid, interaction.file_path)
                    if dedup_key in seen_keys:
                        continue
                    seen_keys.add(dedup_key)
                    if interaction.time_data is None or interaction.time_data.created is None:
                        continue
                    created_ms = interaction.time_data.created
                    completed_ms = (
                        interaction.time_data.completed
                        if interaction.time_data.completed is not None
                        else created_ms
                    )
                    last_ms = max(created_ms, completed_ms)
                    prev = activity.get(sid)
                    if prev is None:
                        activity[sid] = (created_ms, last_ms)
                    else:
                        activity[sid] = (min(prev[0], created_ms), max(prev[1], last_ms))

        return activity

    @staticmethod
    def _interaction_sort_key(
        interaction: InteractionFile, index: int
    ) -> Tuple[int, int, int]:
        """Return deterministic chronological sort key ``(created_ms, completed_ms, index)``."""
        created_ms: Optional[int] = None
        completed_ms: Optional[int] = None
        if interaction.time_data is not None:
            created_ms = interaction.time_data.created
            completed_ms = interaction.time_data.completed
        raw = interaction.raw_data or {}
        if created_ms is None:
            raw_created = raw.get("_message_time_created")
            if isinstance(raw_created, (int, float)) and not isinstance(
                raw_created, bool
            ):
                created_ms = int(raw_created)
        if completed_ms is None:
            raw_updated = raw.get("_message_time_updated")
            if isinstance(raw_updated, (int, float)) and not isinstance(
                raw_updated, bool
            ):
                completed_ms = int(raw_updated)
        primary = (
            created_ms
            if created_ms is not None
            else (completed_ms if completed_ms is not None else 0)
        )
        secondary = completed_ms if completed_ms is not None else primary
        return (primary, secondary, index)

    @classmethod
    def _assemble_session_interactions(
        cls,
        session_id: str,
        sql_interactions: List[InteractionFile],
        keepalive_interactions: List[InteractionFile],
        dcp_interactions: List[InteractionFile],
    ) -> List[InteractionFile]:
        """Merge SQLite assistant turns with sidecar ledgers and backfill keepalive cache."""
        if not keepalive_interactions and not dcp_interactions:
            return sql_interactions

        combined = sql_interactions + keepalive_interactions + dcp_interactions
        ordered = [
            item
            for _, item in sorted(
                enumerate(combined),
                key=lambda pair: cls._interaction_sort_key(pair[1], pair[0]),
            )
        ]

        if keepalive_interactions:
            last_prompt_tokens = 0
            for item in ordered:
                if item.agent not in cls._SIDECAR_AGENTS:
                    prompt_tokens = (
                        item.tokens.input
                        + item.tokens.cache_read
                        + item.tokens.cache_write
                    )
                    if prompt_tokens > 0:
                        last_prompt_tokens = prompt_tokens
                elif (
                    item.agent == "keepalive"
                    and item.tokens.total == 0
                    and last_prompt_tokens > 0
                ):
                    raw_status = (item.raw_data or {}).get("status")
                    if raw_status is None or (
                        isinstance(raw_status, int)
                        and not isinstance(raw_status, bool)
                        and 200 <= raw_status < 300
                    ):
                        item.tokens.cache_read = last_prompt_tokens

        return ordered

    @classmethod
    def load_session_messages(
        cls, conn: sqlite3.Connection, session_id: str
    ) -> List[InteractionFile]:
        """Load all messages, keepalive replays, and DCP side calls for a session in chronological order.

        Invariants & Error Behavior:
            - Merges SQLite ``assistant`` rows with matching ``sessionID`` entries from
              ``<db_dir>/storage/plugin/keepalive/replays-v2.jsonl[.1]`` and
              ``<db_dir>/storage/plugin/dcp/side-calls-v1.jsonl[.1]`` when ``conn``
              is backed by a filesystem database.
            - Sidecar turns (``keepalive``, ``dcp``) never overwrite ``last_prompt_tokens``,
              so a zero-token keepalive replay inherits the preceding primary turn's
              positive prompt-token total as ``cache_read`` only when status is absent
              or a non-boolean integer HTTP 2xx response; failed or invalid statuses stay zero.
            - Missing ledger files, transient ``:memory:`` databases, and malformed JSONL
              lines degrade gracefully without raising.

        Args:
            conn: Database connection
            session_id: Session ID to load messages for

        Returns:
            Chronologically ordered list of ``InteractionFile`` objects
        """
        if cls._detect_schema_version(conn) == "v2":
            cursor = conn.execute(
                """
                SELECT id, time_created, time_updated, type,
                       CASE WHEN json_valid(data) = 1
                            THEN json_remove(data, '$.native', '$.snapshot')
                            ELSE data END AS data
                FROM session_message
                WHERE session_id = ? AND type = 'assistant'
                ORDER BY seq ASC, time_created ASC
                """,
                (session_id,),
            )
        else:
            cursor = conn.execute(
                "SELECT id, time_created, time_updated, NULL AS type, data FROM message WHERE session_id = ? ORDER BY time_created",
                (session_id,),
            )

        interactions = []
        for row in cursor:
            interaction = cls.parse_message_data(
                row[4],
                session_id,
                message_id=row[0],
                time_created=row[1],
                time_updated=row[2],
                message_type=row[3],
            )
            if interaction:
                interactions.append(interaction)

        keepalive_interactions = cls._load_keepalive_replay_interactions(
            conn, session_id
        )
        dcp_interactions = cls._load_dcp_side_call_interactions(conn, session_id)
        return cls._assemble_session_interactions(
            session_id, interactions, keepalive_interactions, dcp_interactions
        )

    @classmethod
    def load_session_data(
        cls, conn: sqlite3.Connection, session_row: sqlite3.Row
    ) -> Optional[SessionData]:
        """Load complete session data from a database row.

        Args:
            conn: Database connection
            session_row: Row from session table

        Returns:
            SessionData object or None if loading failed
        """
        session_id = session_row["id"]

        # Load all messages/interactions for this session
        interaction_files = cls.load_session_messages(conn, session_id)

        # Filter out zero-token interactions (consistent with FileProcessor)
        interaction_files = [f for f in interaction_files if f.tokens.total > 0]

        if not interaction_files:
            return None

        if cls._detect_schema_version(conn) == "v2":
            row_keys = session_row.keys() if hasattr(session_row, "keys") else ()
            fallback_project_path = (
                (session_row["directory"] if "directory" in row_keys else None)
                or (session_row["project_path"] if "project_path" in row_keys else None)
            )
            if fallback_project_path:
                for f in interaction_files:
                    if not f.project_path:
                        f.project_path = fallback_project_path

        # Get agent from first non-sidecar interaction (fallback to first interaction)
        sorted_files = sorted(
            interaction_files,
            key=lambda f: (
                f.time_data.created if f.time_data and f.time_data.created else 0
            ),
        )
        primary_files = [
            f for f in sorted_files if f.agent not in cls._SIDECAR_AGENTS
        ] or sorted_files
        session_agent = primary_files[0].agent if primary_files else None

        # Determine if this is a sub-agent
        parent_id = session_row["parent_id"]
        is_sub_agent = parent_id is not None

        return SessionData(
            session_id=session_id,
            session_path=None,  # SQLite sessions don't have file paths
            parent_id=parent_id,
            is_sub_agent=is_sub_agent,
            files=interaction_files,
            session_title=session_row["title"],
            agent=session_agent,
            source="sqlite",
        )

    _ORIG_LOAD_SESSION_DATA = load_session_data.__func__
    _ORIG_LOAD_SESSION_MESSAGES = load_session_messages.__func__

    @classmethod
    def load_all_sessions(
        cls, db_path: Optional[Path] = None, limit: Optional[int] = None
    ) -> List[SessionData]:
        """Load all sessions from the SQLite database.

        Args:
            db_path: Path to database (uses default if not provided)
            limit: Maximum number of sessions to load (None for all)

        Returns:
            List of SessionData objects sorted by creation time (newest first)
        """
        if db_path is None:
            db_path = cls.find_database_path()

        if not db_path or not db_path.exists():
            return []

        conn = cls._get_connection(db_path)
        try:
            session_table = cls._session_table(conn)
            # Query all sessions with project info
            query = f"""
                SELECT s.*, p.worktree as project_path, p.name as project_name
                FROM {session_table} s
                LEFT JOIN project p ON s.project_id = p.id
                ORDER BY s.time_created DESC
            """

            if limit:
                query += f" LIMIT {limit}"

            cursor = conn.execute(query)
            sessions = []

            for row in cursor:
                session_data = cls.load_session_data(conn, row)
                if session_data:
                    sessions.append(session_data)

            return sessions
        finally:
            conn.close()

    @classmethod
    def load_session_hierarchy(cls, db_path: Optional[Path] = None) -> Dict[str, Any]:
        """Load sessions organized by parent-child hierarchy.

        Args:
            db_path: Path to database (uses default if not provided)

        Returns:
            Dictionary with:
                - 'root_sessions': List of parent sessions with sub_agents
                - 'all_sessions': Flat list of all sessions
                - 'source': 'sqlite'
        """
        all_sessions = cls.load_all_sessions(db_path)

        # Organize by parent_id
        parent_map: Dict[str, List[SessionData]] = {}
        root_sessions: List[Dict[str, Any]] = []
        session_lookup: Dict[str, SessionData] = {}

        for session in all_sessions:
            session_lookup[session.session_id] = session

        # Group sub-agents by parent
        for session in all_sessions:
            if session.parent_id:
                if session.parent_id not in parent_map:
                    parent_map[session.parent_id] = []
                parent_map[session.parent_id].append(session)

        # Build hierarchy
        for session in all_sessions:
            if not session.parent_id:  # Root session
                sub_agents = parent_map.get(session.session_id, [])
                # Sort sub-agents by creation time
                sub_agents.sort(key=lambda s: s.start_time or datetime.min)

                root_sessions.append({"session": session, "sub_agents": sub_agents})

        # Sort root sessions by creation time (newest first)
        root_sessions.sort(
            key=lambda x: x["session"].start_time or datetime.min, reverse=True
        )

        return {
            "root_sessions": root_sessions,
            "all_sessions": all_sessions,
            "source": "sqlite",
        }

    @classmethod
    def session_generator(
        cls, db_path: Optional[Path] = None
    ) -> Generator[SessionData, None, None]:
        """Generator that yields sessions one by one (memory efficient).

        Args:
            db_path: Path to database (uses default if not provided)

        Yields:
            SessionData objects
        """
        if db_path is None:
            db_path = cls.find_database_path()

        if not db_path or not db_path.exists():
            return

        conn = cls._get_connection(db_path)
        try:
            session_table = cls._session_table(conn)
            cursor = conn.execute(f"""
                SELECT s.*, p.worktree as project_path, p.name as project_name
                FROM {session_table} s
                LEFT JOIN project p ON s.project_id = p.id
                ORDER BY s.time_created DESC
            """)

            for row in cursor:
                session_data = cls.load_session_data(conn, row)
                if session_data:
                    yield session_data
        finally:
            conn.close()

    @classmethod
    def get_most_recent_workflow(
        cls, db_path: Optional[Path] = None
    ) -> Optional[Dict[str, Any]]:
        """Get the most recent workflow (parent session + sub-agents).

        Finds the most recent parent session that has actual message data
        (interactions), skipping empty sessions like ACP sessions.

        Args:
            db_path: Path to database (uses default if not provided)

        Returns:
            Dictionary with workflow data compatible with SessionWorkflow:
                - 'main_session': SessionData (parent session)
                - 'sub_agents': List[SessionData] (sorted by creation time)
                - 'all_sessions': List[SessionData] (main + sub-agents)
                - 'project_name': str
                - 'display_title': str
                - 'session_count': int (total sessions in workflow)
                - 'sub_agent_count': int (number of sub-agents)
                - 'has_sub_agents': bool
                - 'workflow_id': str (main session ID)

        Returns None if no sessions with data found.
        """
        if db_path is None:
            db_path = cls.find_database_path()

        if not db_path or not db_path.exists():
            return None

        conn = cls._get_connection(db_path)
        try:
            session_table = cls._session_table(conn)
            # Get recent parent sessions (no parent_id) and check which have messages
            # We check up to 10 recent parents to find one with actual data
            parent_rows = conn.execute(f"""
                SELECT s.*, p.worktree as project_path, p.name as project_name
                FROM {session_table} s
                LEFT JOIN project p ON s.project_id = p.id
                WHERE s.parent_id IS NULL
                ORDER BY s.time_created DESC
                LIMIT 10
            """).fetchall()

            if not parent_rows:
                return None

            # Try each parent until we find one with data
            main_session = None
            for parent_row in parent_rows:
                session = cls.load_session_data(conn, parent_row)
                if session and session.files:  # Has interactions
                    main_session = session
                    break

            if not main_session:
                return None

            return cls._build_workflow_dict(conn, main_session)
        finally:
            conn.close()

    @classmethod
    def get_recent_workflows(
        cls, db_path: Optional[Path] = None, limit: int = 5
    ) -> List[Dict[str, Any]]:
        """Get the most recent workflows (parent session + sub-agents).

        Finds parent sessions that have actual message data (interactions),
        skipping empty sessions, up to the specified limit.

        Args:
            db_path: Path to database (uses default if not provided)
            limit: Maximum number of workflows to return

        Returns:
            List of dictionaries with workflow data compatible with SessionWorkflow.
        """
        if db_path is None:
            db_path = cls.find_database_path()

        if not db_path or not db_path.exists():
            return []

        conn = cls._get_connection(db_path)
        try:
            session_table = cls._session_table(conn)
            # Get recent parent sessions (no parent_id)
            parent_rows = conn.execute(
                f"""
                SELECT s.*, p.worktree as project_path, p.name as project_name
                FROM {session_table} s
                LEFT JOIN project p ON s.project_id = p.id
                WHERE s.parent_id IS NULL
                ORDER BY s.time_created DESC
                LIMIT ?
            """,
                (limit * 5,),
            ).fetchall()

            if not parent_rows:
                return []

            workflows = []
            for parent_row in parent_rows:
                session = cls.load_session_data(conn, parent_row)
                if session and session.files:  # Has interactions
                    workflows.append(cls._build_workflow_dict(conn, session))
                    if len(workflows) >= limit:
                        break

            return workflows
        finally:
            conn.close()

    @classmethod
    def get_workflow_by_id(
        cls, workflow_id: str, db_path: Optional[Path] = None
    ) -> Optional[Dict[str, Any]]:
        """Get a specific workflow by its ID (main session or sub-agent ID)."""
        if db_path is None:
            db_path = cls.find_database_path()

        if not db_path or not db_path.exists():
            return None

        conn = cls._get_connection(db_path)
        try:
            session_table = cls._session_table(conn)
            # First, check if the session exists and get its parent_id
            row = conn.execute(
                f"""
                SELECT s.*, p.worktree as project_path, p.name as project_name
                FROM {session_table} s
                LEFT JOIN project p ON s.project_id = p.id
                WHERE s.id = ?
            """,
                (workflow_id,),
            ).fetchone()

            if not row:
                return None

            parent_id = row["parent_id"]
            is_orphan = False
            if parent_id:
                # It's a sub-agent, load the parent session instead
                parent_row = conn.execute(
                    f"""
                    SELECT s.*, p.worktree as project_path, p.name as project_name
                    FROM {session_table} s
                    LEFT JOIN project p ON s.project_id = p.id
                    WHERE s.id = ?
                """,
                    (parent_id,),
                ).fetchone()
                if parent_row:
                    main_session = cls.load_session_data(conn, parent_row)
                else:
                    # Parent not found (orphan), treat the sub-agent as its own main
                    main_session = cls.load_session_data(conn, row)
                    is_orphan = True
            else:
                main_session = cls.load_session_data(conn, row)

            if not main_session:
                return None

            workflow_dict = cls._build_workflow_dict(conn, main_session)
            if is_orphan:
                workflow_dict["is_orphan"] = True
            return workflow_dict
        finally:
            conn.close()

    @classmethod
    def _metadata_session_rows(
        cls, conn: sqlite3.Connection, session_ids: List[str]
    ) -> List[Any]:
        """Return eligible metadata only for the supplied candidate session IDs.

        Callers first bound roots by recency/activity, then add only their direct
        children. JSON is inspected inside SQLite; message data is never returned.
        Sessions whose only positive-token usage comes from DCP side-call ledgers
        are also eligible and enriched with DCP activity timestamps.
        """
        if not session_ids:
            return []
        schema = cls._detect_schema_version(conn)
        session_table = "session_v2" if schema == "v2" else "session"
        message_table = "session_message" if schema == "v2" else "message"
        assistant_pred = (
            "m.type = 'assistant'"
            if schema == "v2"
            else "CASE WHEN json_valid(m.data) = 1 THEN json_extract(m.data, '$.role') END = 'assistant'"
        )
        extra_cols = ", p.worktree AS project_worktree, s.directory AS session_directory" if schema == "v2" else ""
        placeholders = ",".join("?" for _ in session_ids)

        db_path = cls._resolve_connection_db_path(conn)
        sidecar_activity = cls._positive_dcp_session_activity(
            db_path, set(session_ids)
        )
        sidecar_ids = [
            sid for sid in dict.fromkeys(session_ids) if sid in sidecar_activity
        ]
        sidecar_clause = ""
        params: List[Any] = list(session_ids)
        if sidecar_ids:
            sidecar_placeholders = ",".join("?" for _ in sidecar_ids)
            sidecar_clause = f" OR s.id IN ({sidecar_placeholders})"
            params.extend(sidecar_ids)

        query = f"""
            SELECT s.id, s.parent_id, s.title, s.time_created,
                   p.name AS project_name{extra_cols},
                   (SELECT MAX(m.time_created) FROM {message_table} m
                    WHERE m.session_id = s.id) AS last_activity_ts,
                   (SELECT MIN(CAST(CASE WHEN json_valid(m.data) = 1
                       THEN json_extract(m.data, '$.time.created') END AS INTEGER))
                    FROM {message_table} m WHERE m.session_id = s.id
                      AND {assistant_pred}
                      AND (CAST(COALESCE(CASE WHEN json_valid(m.data) = 1
                                      THEN json_extract(m.data, '$.tokens.input') END, 0) AS INTEGER) > 0
                        OR CAST(COALESCE(CASE WHEN json_valid(m.data) = 1
                                      THEN json_extract(m.data, '$.tokens.output') END, 0) AS INTEGER) > 0
                        OR CAST(COALESCE(CASE WHEN json_valid(m.data) = 1
                                      THEN json_extract(m.data, '$.tokens.cache.read') END, 0) AS INTEGER) > 0
                        OR CAST(COALESCE(CASE WHEN json_valid(m.data) = 1
                                      THEN json_extract(m.data, '$.tokens.cache.write') END, 0) AS INTEGER) > 0)
                   ) AS first_token_activity_ts,
                   EXISTS (SELECT 1 FROM {message_table} m WHERE m.session_id = s.id) AS has_messages
            FROM {session_table} s
            LEFT JOIN project p ON s.project_id = p.id
            WHERE s.id IN ({placeholders})
              AND (
                EXISTS (
                  SELECT 1 FROM {message_table} m WHERE m.session_id = s.id
                    AND {assistant_pred}
                    AND (CAST(COALESCE(CASE WHEN json_valid(m.data) = 1
                                    THEN json_extract(m.data, '$.tokens.input') END, 0) AS INTEGER) > 0
                      OR CAST(COALESCE(CASE WHEN json_valid(m.data) = 1
                                    THEN json_extract(m.data, '$.tokens.output') END, 0) AS INTEGER) > 0
                      OR CAST(COALESCE(CASE WHEN json_valid(m.data) = 1
                                    THEN json_extract(m.data, '$.tokens.cache.read') END, 0) AS INTEGER) > 0
                      OR CAST(COALESCE(CASE WHEN json_valid(m.data) = 1
                                    THEN json_extract(m.data, '$.tokens.cache.write') END, 0) AS INTEGER) > 0)
                ){sidecar_clause}
              )
        """
        rows = conn.execute(query, params).fetchall()
        if not sidecar_ids:
            return rows

        enriched_rows: List[Any] = []
        for row in rows:
            sid = row["id"]
            if sid not in sidecar_activity:
                enriched_rows.append(row)
                continue
            sc_first, sc_last = sidecar_activity[sid]
            merged = dict(row)
            sql_last = merged.get("last_activity_ts")
            merged["last_activity_ts"] = (
                max(sql_last, sc_last) if sql_last is not None else sc_last
            )
            sql_first = merged.get("first_token_activity_ts")
            merged["first_token_activity_ts"] = (
                min(sql_first, sc_first) if sql_first is not None else sc_first
            )
            merged["has_messages"] = 1
            enriched_rows.append(merged)
        return enriched_rows

    @staticmethod
    def _metadata_title(row: sqlite3.Row) -> str:
        title = row["title"]
        if title:
            return title[:47] + "..." if len(title) > 50 else title
        return row["id"]

    @classmethod
    def _build_workflow_metadata(
        cls,
        workflow_id: str,
        main_row: sqlite3.Row,
        member_rows: List[sqlite3.Row],
        *,
        is_orphan: bool = False,
        active: bool = False,
        last_activity_ts: Optional[int] = None,
    ) -> Dict[str, Any]:
        project_name = main_row["project_name"]
        if not project_name and hasattr(main_row, "keys"):
            row_keys = main_row.keys()
            fallback_dir = (
                (main_row["session_directory"] if "session_directory" in row_keys else None)
                or (main_row["project_worktree"] if "project_worktree" in row_keys else None)
            )
            if fallback_dir:
                project_name = FileProcessor.extract_project_name(fallback_dir)
        return {
            "workflow_id": workflow_id,
            "member_session_ids": [row["id"] for row in member_rows],
            "main_session_id": main_row["id"],
            "project_name": project_name or "Unknown",
            "display_title": cls._metadata_title(main_row),
            "session_count": len(member_rows),
            "sub_agent_count": max(0, len(member_rows) - 1),
            # Milliseconds, from the parent session's message.time_created column.
            "last_activity_ts": last_activity_ts,
            "active": active,
            "is_orphan": is_orphan,
        }

    @staticmethod
    def _matches_workflow_exclusion(
        title: Optional[str],
        project_name: Optional[str],
        exclude: Sequence[str] = (),
        exclude_eval: bool = False,
    ) -> bool:
        """Return True if a workflow matches eval-harness/numeric or substring exclusions."""
        title_lower = (title or "").lower()
        proj_stripped = (project_name or "").strip()
        proj_lower = proj_stripped.lower()
        if exclude_eval and (
            "eval-harness" in title_lower
            or "eval-harness" in proj_lower
            or proj_stripped.isdigit()
        ):
            return True
        for term in exclude:
            cleaned = term.strip().lower()
            if cleaned and (cleaned in title_lower or cleaned in proj_lower):
                return True
        return False

    @classmethod
    def list_recent_workflow_metadata(
        cls,
        db_path: Optional[Path] = None,
        limit: int = 5,
        *,
        exclude: Sequence[str] = (),
        exclude_eval: bool = False,
    ) -> List[Dict[str, Any]]:
        """List recent token-bearing parent workflows using bounded metadata SQL.

        ``limit`` bounds returned workflows, not candidate roots. A missing
        database or non-positive limit produces an empty list. Each call uses
        and closes its own connection; a populated ``last_activity_ts`` is in
        Unix milliseconds.
        """
        if db_path is None:
            db_path = cls.find_database_path()
        if not db_path or not db_path.exists() or limit <= 0:
            return []
        conn = cls._get_connection(db_path)
        try:
            schema = cls._detect_schema_version(conn)
            session_table = "session_v2" if schema == "v2" else "session"
            has_filters = bool(exclude_eval or any(t.strip() for t in exclude))
            extra_cols = (
                ", p.worktree AS project_worktree, s.directory AS session_directory"
                if schema == "v2"
                else ""
            )
            batch_size = max(limit * 5, 200) if has_filters else limit * 5
            offset = 0
            workflows: List[Dict[str, Any]] = []

            while len(workflows) < limit:
                if has_filters:
                    parents = conn.execute(
                        f"""SELECT s.id, s.title, p.name AS project_name{extra_cols}
                            FROM {session_table} s
                            LEFT JOIN project p ON s.project_id = p.id
                            WHERE s.parent_id IS NULL
                            ORDER BY s.time_created DESC LIMIT ? OFFSET ?""",
                        (batch_size, offset),
                    ).fetchall()
                else:
                    parents = conn.execute(
                        f"""SELECT id FROM {session_table} WHERE parent_id IS NULL
                            ORDER BY time_created DESC LIMIT ?""",
                        (batch_size,),
                    ).fetchall()

                if not parents:
                    break

                if has_filters:
                    parent_ids = []
                    for row in parents:
                        proj_name = row["project_name"]
                        if not proj_name and hasattr(row, "keys"):
                            row_keys = row.keys()
                            fallback_dir = (
                                (row["session_directory"] if "session_directory" in row_keys else None)
                                or (row["project_worktree"] if "project_worktree" in row_keys else None)
                            )
                            if fallback_dir:
                                proj_name = FileProcessor.extract_project_name(fallback_dir)
                        if not cls._matches_workflow_exclusion(
                            row["title"],
                            proj_name,
                            exclude=exclude,
                            exclude_eval=exclude_eval,
                        ):
                            parent_ids.append(row["id"])
                else:
                    parent_ids = [row["id"] for row in parents]

                if parent_ids:
                    placeholders = ",".join("?" for _ in parent_ids)
                    child_rows = conn.execute(
                        f"SELECT id FROM {session_table} WHERE parent_id IN ({placeholders})",
                        parent_ids,
                    ).fetchall()
                    candidate_ids = parent_ids + [row["id"] for row in child_rows]
                    metadata = cls._metadata_session_rows(conn, candidate_ids)
                    by_id = {row["id"]: row for row in metadata}
                    for parent_id in parent_ids:
                        main = by_id.get(parent_id)
                        if main is None or not main["has_messages"]:
                            continue
                        members = [main] + sorted(
                            (row for row in metadata if row["parent_id"] == parent_id),
                            key=lambda row: (row["time_created"] or 0, row["id"]),
                        )
                        workflows.append(
                            cls._build_workflow_metadata(
                                parent_id, main, members,
                                last_activity_ts=main["last_activity_ts"],
                            )
                        )
                        if len(workflows) >= limit:
                            break

                if not has_filters or len(parents) < batch_size:
                    break
                offset += len(parents)

            return workflows
        finally:
            conn.close()

    @classmethod
    def summarize_workflow_picker_metrics(
        cls,
        workflows: Sequence[Dict[str, Any]],
        db_path: Optional[Path] = None,
        pricing_data: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """Compute picker summary metrics in one batched scalar query without hydration.

        Invariants, Threading & Error Behavior:
            - Queries scalar token, cost, model, provider, and timestamp fields from
              ``message`` (v1.2+) or ``session_message`` (v2) only for ``member_session_ids``
              across ``workflows``; never calls ``load_session_data`` or touches ``part`` tables.
            - Merges mtime-cached keepalive v2 replay ledgers when present on disk,
              preserving zero-token 2xx prompt-cache inheritance.
            - Opens and closes its own read connection; thread-safe across concurrent readers.
            - Missing databases or schemas without a message table return ``{}`` without raising
              so unpopulated metadata stubs continue rendering ``"-"``.
        """
        if not workflows:
            return {}
        if db_path is None:
            db_path = cls.find_database_path()
        if not db_path or not db_path.exists():
            return {}

        ordered_session_ids: List[str] = []
        seen_ids: set = set()
        for wf in workflows:
            wf_id = wf.get("workflow_id")
            main_id = wf.get("main_session_id") or wf_id
            raw_members = wf.get("member_session_ids")
            members = (
                list(raw_members)
                if raw_members
                else ([main_id] if isinstance(main_id, str) and main_id else [])
            )
            for sid in members:
                if isinstance(sid, str) and sid and sid not in seen_ids:
                    seen_ids.add(sid)
                    ordered_session_ids.append(sid)

        if not ordered_session_ids:
            return {}

        pricing = pricing_data or {}
        conn = cls._get_connection(db_path)
        try:
            schema = cls._detect_schema_version(conn)
            message_table = "session_message" if schema == "v2" else "message"
            try:
                cols = {
                    row[1]
                    for row in conn.execute(f"PRAGMA table_info({message_table})").fetchall()
                }
            except sqlite3.Error:
                return {}
            if "session_id" not in cols or "data" not in cols:
                return {}

            msg_created_expr = "m.time_created" if "time_created" in cols else "NULL"
            msg_updated_expr = "m.time_updated" if "time_updated" in cols else "NULL"
            if schema == "v2" and "type" in cols:
                assistant_pred = "m.type = 'assistant'"
            else:
                assistant_pred = (
                    "(json_extract(m.data, '$.role') = 'assistant' "
                    "OR (COALESCE(json_extract(m.data, '$.role'), '') = '' "
                    "AND json_type(m.data, '$.tokens') = 'object' "
                    "AND json_type(m.data, '$.model') = 'object'))"
                )

            if schema == "v2" and "seq" in cols:
                order_clause = (
                    "m.session_id, m.seq ASC, m.time_created ASC"
                    if "time_created" in cols
                    else "m.session_id, m.seq ASC"
                )
            elif "time_created" in cols:
                order_clause = "m.session_id, m.time_created ASC"
            else:
                order_clause = "m.session_id, m.rowid ASC"

            raw_turns_by_session: Dict[str, List[Dict[str, Any]]] = {
                sid: [] for sid in ordered_session_ids
            }

            chunk_size = 500
            for offset in range(0, len(ordered_session_ids), chunk_size):
                chunk = ordered_session_ids[offset : offset + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                query = f"""
                    SELECT
                        m.session_id AS session_id,
                        {msg_created_expr} AS msg_time_created,
                        {msg_updated_expr} AS msg_time_updated,
                        CASE WHEN json_type(m.data, '$.time.created') IN ('integer', 'real')
                             THEN CAST(json_extract(m.data, '$.time.created') AS INTEGER) END AS json_time_created,
                        CASE WHEN json_type(m.data, '$.time.completed') IN ('integer', 'real')
                             THEN CAST(json_extract(m.data, '$.time.completed') AS INTEGER) END AS json_time_completed,
                        CASE WHEN json_type(m.data, '$.tokens.input') IN ('integer', 'real')
                             THEN json_extract(m.data, '$.tokens.input') ELSE 0 END AS tok_input,
                        CASE WHEN json_type(m.data, '$.tokens.output') IN ('integer', 'real')
                             THEN json_extract(m.data, '$.tokens.output') ELSE 0 END AS tok_output,
                        CASE WHEN json_type(m.data, '$.tokens.cache.write') IN ('integer', 'real')
                             THEN json_extract(m.data, '$.tokens.cache.write') ELSE 0 END AS tok_cache_write,
                        CASE WHEN json_type(m.data, '$.tokens.cache.read') IN ('integer', 'real')
                             THEN json_extract(m.data, '$.tokens.cache.read') ELSE 0 END AS tok_cache_read,
                        CASE WHEN json_type(m.data, '$.tokens.reasoning') IN ('integer', 'real')
                             THEN json_extract(m.data, '$.tokens.reasoning') ELSE 0 END AS tok_reasoning,
                        CASE WHEN json_type(m.data, '$.cost') IN ('integer', 'real', 'text')
                             THEN json_extract(m.data, '$.cost') END AS raw_cost,
                        CASE WHEN json_type(m.data, '$.agent') = 'text'
                             THEN json_extract(m.data, '$.agent') END AS agent,
                        COALESCE(
                            CASE WHEN json_type(m.data, '$.modelID') = 'text' AND json_extract(m.data, '$.modelID') != ''
                                 THEN json_extract(m.data, '$.modelID') END,
                            CASE WHEN json_type(m.data, '$.model.modelID') = 'text' AND json_extract(m.data, '$.model.modelID') != ''
                                 THEN json_extract(m.data, '$.model.modelID') END,
                            CASE WHEN json_type(m.data, '$.model.id') = 'text' AND json_extract(m.data, '$.model.id') != ''
                                 THEN json_extract(m.data, '$.model.id') END,
                            'unknown'
                        ) AS raw_model_id,
                        COALESCE(
                            CASE WHEN json_type(m.data, '$.providerID') = 'text' AND json_extract(m.data, '$.providerID') != ''
                                 THEN json_extract(m.data, '$.providerID') END,
                            CASE WHEN json_type(m.data, '$.model.providerID') = 'text' AND json_extract(m.data, '$.model.providerID') != ''
                                 THEN json_extract(m.data, '$.model.providerID') END
                        ) AS raw_provider_id
                    FROM {message_table} m
                    WHERE m.session_id IN ({placeholders})
                      AND json_valid(m.data) = 1
                      AND json_type(m.data) = 'object'
                      AND {assistant_pred}
                    ORDER BY {order_clause}
                """
                for row in conn.execute(query, chunk).fetchall():
                    sid = row["session_id"]
                    created_ms = row["json_time_created"]
                    if created_ms is None and isinstance(row["msg_time_created"], (int, float)):
                        created_ms = int(row["msg_time_created"])
                    completed_ms = row["json_time_completed"]
                    if completed_ms is None and isinstance(row["msg_time_updated"], (int, float)):
                        completed_ms = int(row["msg_time_updated"])
                    primary_ms = (
                        created_ms
                        if created_ms is not None
                        else (completed_ms if completed_ms is not None else 0)
                    )
                    secondary_ms = completed_ms if completed_ms is not None else primary_ms
                    raw_provider = row["raw_provider_id"]
                    provider_id = (
                        raw_provider.strip().lower() or None
                        if isinstance(raw_provider, str)
                        else None
                    )
                    raw_model = row["raw_model_id"]
                    model_id = (
                        raw_model.strip().lower()
                        if isinstance(raw_model, str) and raw_model.strip()
                        else "unknown"
                    )
                    raw_turns_by_session.setdefault(sid, []).append(
                        {
                            "primary_ms": primary_ms,
                            "secondary_ms": secondary_ms,
                            "input": cls._coerce_nonneg_int(row["tok_input"], 0),
                            "output": cls._coerce_nonneg_int(row["tok_output"], 0),
                            "cache_write": cls._coerce_nonneg_int(row["tok_cache_write"], 0),
                            "cache_read": cls._coerce_nonneg_int(row["tok_cache_read"], 0),
                            "reasoning": cls._coerce_nonneg_int(row["tok_reasoning"], 0),
                            "raw_cost": row["raw_cost"],
                            "agent": row["agent"],
                            "model_id": model_id,
                            "provider_id": provider_id,
                            "status": 200,
                        }
                    )

            keepalive_dir = db_path.parent / "storage" / "plugin" / "keepalive"
            replay_ledgers = [
                cls._load_keepalive_replay_file(keepalive_dir / "replays-v2.jsonl"),
                cls._load_keepalive_replay_file(keepalive_dir / "replays-v2.jsonl.1"),
            ]
            has_any_keepalive = any(replay_ledgers)

            dcp_dir = db_path.parent / "storage" / "plugin" / "dcp"
            dcp_ledgers = [
                cls._load_dcp_side_call_file(dcp_dir / "side-calls-v1.jsonl"),
                cls._load_dcp_side_call_file(dcp_dir / "side-calls-v1.jsonl.1"),
            ]
            has_any_dcp = any(dcp_ledgers)

            turns_by_session: Dict[str, List[Dict[str, Any]]] = {}
            for sid in ordered_session_ids:
                session_turns = list(raw_turns_by_session.get(sid, ()))
                ka_turns: List[Dict[str, Any]] = []
                if has_any_keepalive:
                    seen_ka_keys: set = set()
                    for grouped in replay_ledgers:
                        for record in grouped.get(sid, ()):
                            parsed_ka = cls._parse_keepalive_replay_record(record, sid, db_path)
                            if parsed_ka is None or parsed_ka.file_path in seen_ka_keys:
                                continue
                            seen_ka_keys.add(parsed_ka.file_path)
                            ka_created = (
                                parsed_ka.time_data.created
                                if parsed_ka.time_data and parsed_ka.time_data.created is not None
                                else 0
                            )
                            ka_completed = (
                                parsed_ka.time_data.completed
                                if parsed_ka.time_data and parsed_ka.time_data.completed is not None
                                else ka_created
                            )
                            ka_raw = parsed_ka.raw_data or {}
                            ka_cost = ka_raw.get("cost")
                            if isinstance(ka_cost, bool):
                                ka_cost = None
                            ka_turns.append(
                                {
                                    "primary_ms": ka_created,
                                    "secondary_ms": ka_completed,
                                    "input": parsed_ka.tokens.input,
                                    "output": parsed_ka.tokens.output,
                                    "cache_write": parsed_ka.tokens.cache_write,
                                    "cache_read": parsed_ka.tokens.cache_read,
                                    "reasoning": parsed_ka.tokens.reasoning,
                                    "raw_cost": ka_cost,
                                    "agent": "keepalive",
                                    "model_id": parsed_ka.model_id,
                                    "provider_id": parsed_ka.provider_id,
                                    "status": ka_raw.get("status"),
                                }
                            )

                dcp_turns: List[Dict[str, Any]] = []
                if has_any_dcp:
                    seen_dcp_keys: set = set()
                    for grouped in dcp_ledgers:
                        for record in grouped.get(sid, ()):
                            parsed_dcp = cls._parse_dcp_side_call_record(record, sid, db_path)
                            if parsed_dcp is None or parsed_dcp.file_path in seen_dcp_keys:
                                continue
                            seen_dcp_keys.add(parsed_dcp.file_path)
                            dcp_created = (
                                parsed_dcp.time_data.created
                                if parsed_dcp.time_data and parsed_dcp.time_data.created is not None
                                else 0
                            )
                            dcp_completed = (
                                parsed_dcp.time_data.completed
                                if parsed_dcp.time_data and parsed_dcp.time_data.completed is not None
                                else dcp_created
                            )
                            dcp_raw = parsed_dcp.raw_data or {}
                            dcp_cost = dcp_raw.get("cost")
                            if isinstance(dcp_cost, bool):
                                dcp_cost = None
                            dcp_turns.append(
                                {
                                    "primary_ms": dcp_created,
                                    "secondary_ms": dcp_completed,
                                    "input": parsed_dcp.tokens.input,
                                    "output": parsed_dcp.tokens.output,
                                    "cache_write": parsed_dcp.tokens.cache_write,
                                    "cache_read": parsed_dcp.tokens.cache_read,
                                    "reasoning": parsed_dcp.tokens.reasoning,
                                    "raw_cost": dcp_cost,
                                    "agent": "dcp",
                                    "model_id": parsed_dcp.model_id,
                                    "provider_id": parsed_dcp.provider_id,
                                    "status": None,
                                }
                            )

                if ka_turns or dcp_turns:
                    merged = [
                        turn
                        for _, turn in sorted(
                            enumerate(session_turns + ka_turns + dcp_turns),
                            key=lambda pair: (
                                pair[1]["primary_ms"],
                                pair[1]["secondary_ms"],
                                pair[0],
                            ),
                        )
                    ]
                    if ka_turns:
                        last_prompt = 0
                        for turn in merged:
                            if turn["agent"] not in cls._SIDECAR_AGENTS:
                                prompt_val = (
                                    turn["input"] + turn["cache_read"] + turn["cache_write"]
                                )
                                if prompt_val > 0:
                                    last_prompt = prompt_val
                            elif turn["agent"] == "keepalive":
                                vis = (
                                    turn["input"]
                                    + turn["output"]
                                    + turn["cache_write"]
                                    + turn["cache_read"]
                                )
                                raw_status = turn["status"]
                                if vis == 0 and last_prompt > 0 and (
                                    raw_status is None
                                    or (
                                        isinstance(raw_status, int)
                                        and not isinstance(raw_status, bool)
                                        and 200 <= raw_status < 300
                                    )
                                ):
                                    turn["cache_read"] = last_prompt
                    session_turns = merged
                else:
                    session_turns = [
                        turn
                        for _, turn in sorted(
                            enumerate(session_turns),
                            key=lambda pair: (
                                pair[1]["primary_ms"],
                                pair[1]["secondary_ms"],
                                pair[0],
                            ),
                        )
                    ]

                turns_by_session[sid] = [
                    turn
                    for turn in session_turns
                    if (
                        turn["input"]
                        + turn["output"]
                        + turn["cache_write"]
                        + turn["cache_read"]
                    )
                    > 0
                ]

            summaries: Dict[str, Dict[str, Any]] = {}
            for wf in workflows:
                wf_id = wf.get("workflow_id")
                if not isinstance(wf_id, str) or not wf_id:
                    continue
                main_id = wf.get("main_session_id") or wf_id
                raw_members = wf.get("member_session_ids")
                member_ids = (
                    list(raw_members)
                    if raw_members
                    else ([main_id] if isinstance(main_id, str) and main_id else [])
                )

                interaction_count = 0
                total_tokens = 0
                total_cost = Decimal("0.0")
                workflow_model_candidates: List[Tuple[Tuple[int, int, int, int], str]] = []
                sidecar_model_candidates: List[Tuple[Tuple[int, int, int, int], str]] = []

                for member_idx, sid in enumerate(member_ids):
                    for turn_idx, turn in enumerate(turns_by_session.get(sid, ())):
                        interaction_count += 1
                        total_tokens += (
                            turn["input"]
                            + turn["output"]
                            + turn["cache_write"]
                            + turn["cache_read"]
                        )
                        total_cost += FileProcessor.calculate_interaction_cost(
                            pricing,
                            model_id=turn["model_id"],
                            provider_id=turn["provider_id"],
                            input_tokens=turn["input"],
                            output_tokens=turn["output"],
                            cache_write=turn["cache_write"],
                            cache_read=turn["cache_read"],
                            reasoning=turn["reasoning"],
                            stored_cost=turn["raw_cost"],
                        )
                        compact_mod = FileProcessor.compact_model_id(
                            turn["model_id"], turn["provider_id"]
                        )
                        if compact_mod is not None:
                            cand_item = (
                                (
                                    turn["primary_ms"],
                                    turn["secondary_ms"],
                                    member_idx,
                                    turn_idx,
                                ),
                                compact_mod,
                            )
                            if turn["agent"] in cls._SIDECAR_AGENTS:
                                sidecar_model_candidates.append(cand_item)
                            else:
                                workflow_model_candidates.append(cand_item)

                root_turns = (
                    []
                    if wf.get("is_orphan")
                    else turns_by_session.get(main_id, [])
                )
                primary_root_turns = [
                    t for t in root_turns if t["agent"] not in cls._SIDECAR_AGENTS
                ]
                effective_root_turns = primary_root_turns or root_turns

                model_id: Optional[str] = None
                for turn in reversed(effective_root_turns):
                    compact_mod = FileProcessor.compact_model_id(
                        turn["model_id"], turn["provider_id"]
                    )
                    if compact_mod is not None:
                        model_id = compact_mod
                        break
                if model_id is None:
                    effective_candidates = (
                        workflow_model_candidates or sidecar_model_candidates
                    )
                    if effective_candidates:
                        model_id = max(effective_candidates, key=lambda item: item[0])[1]

                context_used: Optional[int] = None
                context_window: Optional[int] = None
                if effective_root_turns:
                    latest_root = effective_root_turns[-1]
                    context_used = (
                        latest_root["input"]
                        + latest_root["cache_read"]
                        + latest_root["cache_write"]
                    )
                    ctx_model_id = latest_root["model_id"]
                    ctx_provider_id = latest_root["provider_id"]
                    if FileProcessor.compact_model_id(ctx_model_id, ctx_provider_id) is None:
                        for turn in reversed(effective_root_turns):
                            if (
                                FileProcessor.compact_model_id(
                                    turn["model_id"], turn["provider_id"]
                                )
                                is not None
                            ):
                                ctx_model_id = turn["model_id"]
                                ctx_provider_id = turn["provider_id"]
                                break
                    matched_pricing = FileProcessor.lookup_pricing(
                        pricing,
                        model_id=ctx_model_id,
                        provider_id=ctx_provider_id,
                    )
                    context_window = (
                        int(matched_pricing.context_window)
                        if (
                            matched_pricing is not None
                            and getattr(matched_pricing, "context_window", 0) > 0
                        )
                        else 200_000
                    )

                summaries[wf_id] = {
                    "interaction_count": interaction_count,
                    "total_tokens": total_tokens,
                    "total_cost": total_cost,
                    "model_id": model_id,
                    "context_used": context_used,
                    "context_window": context_window,
                }
            return summaries
        finally:
            conn.close()

    @classmethod
    def load_workflow_from_metadata(
        cls, metadata: Dict[str, Any], db_path: Optional[Path] = None
    ) -> Optional[Dict[str, Any]]:
        """Hydrate only the sessions selected by a metadata workflow.

        The metadata member order is preserved. A stale/missing main session or
        an invalid metadata payload returns ``None``; unavailable sub-agent rows
        are omitted without loading any sessions outside the selected IDs.
        Missing databases also return ``None``; the method opens and closes its
        own connection and does not cache hydrated sessions.
        """
        if db_path is None:
            db_path = cls.find_database_path()
        if not db_path or not db_path.exists():
            return None
        workflow_id = metadata.get("workflow_id")
        main_session_id = metadata.get("main_session_id")
        member_ids = metadata.get("member_session_ids")
        if not workflow_id or not main_session_id or not isinstance(member_ids, list):
            return None
        if main_session_id not in member_ids:
            return None
        conn = cls._get_connection(db_path)
        try:
            session_table = cls._session_table(conn)
            unique_members = list(dict.fromkeys(member_ids))
            if not unique_members:
                return None
            row_by_id = {}
            for start in range(0, len(unique_members), 500):
                m_chunk = unique_members[start : start + 500]
                placeholders = ",".join("?" for _ in m_chunk)
                for row in conn.execute(
                    f"""SELECT s.*, p.worktree AS project_path, p.name AS project_name
                        FROM {session_table} s LEFT JOIN project p ON s.project_id = p.id
                        WHERE s.id IN ({placeholders})""",
                    m_chunk,
                ):
                    row_by_id[row["id"]] = row
            main_row = row_by_id.get(main_session_id)
            if main_row is None:
                return None
            loaded_by_id = {}
            can_batch_hydrate = (
                getattr(cls.load_session_data, "__func__", cls.load_session_data)
                is _ORIG_SQLITE_PROCESSOR_METHODS["load_session_data"]
                and getattr(
                    cls.load_session_messages, "__func__", cls.load_session_messages
                )
                is _ORIG_SQLITE_PROCESSOR_METHODS["load_session_messages"]
            )
            schema = cls._detect_schema_version(conn) if can_batch_hydrate else None
            if can_batch_hydrate and schema in ("v1", "v2"):
                present_ids = [sid for sid in unique_members if sid in row_by_id]
                sql_by_sid: Dict[str, List[InteractionFile]] = {
                    sid: [] for sid in present_ids
                }
                for start in range(0, len(present_ids), 500):
                    p_chunk = present_ids[start : start + 500]
                    present_ph = ",".join("?" for _ in p_chunk)
                    if schema == "v2":
                        msg_cursor = conn.execute(
                            f"""
                            SELECT session_id, id, time_created, time_updated, type,
                                   CASE WHEN json_valid(data) = 1
                                        THEN json_remove(data, '$.native', '$.snapshot')
                                        ELSE data END AS data
                            FROM session_message
                            WHERE session_id IN ({present_ph}) AND type = 'assistant'
                            ORDER BY session_id, seq ASC, time_created ASC
                            """,
                            p_chunk,
                        )
                    else:
                        msg_cursor = conn.execute(
                            f"""
                            SELECT session_id, id, time_created, time_updated, NULL AS type, data
                            FROM message
                            WHERE session_id IN ({present_ph})
                            ORDER BY session_id, time_created ASC
                            """,
                            p_chunk,
                        )
                    for mrow in msg_cursor:
                        sid = mrow[0]
                        interaction = cls.parse_message_data(
                            mrow[5],
                            sid,
                            message_id=mrow[1],
                            time_created=mrow[2],
                            time_updated=mrow[3],
                            message_type=mrow[4],
                        )
                        if interaction is not None:
                            sql_by_sid[sid].append(interaction)

                conn_db_path = cls._resolve_connection_db_path(conn)
                ka_groups: List[Dict[str, List[Dict[str, Any]]]] = []
                dcp_groups: List[Dict[str, List[Dict[str, Any]]]] = []
                if conn_db_path is not None:
                    ka_dir = conn_db_path.parent / "storage" / "plugin" / "keepalive"
                    ka_groups = [
                        cls._load_keepalive_replay_file(ka_dir / "replays-v2.jsonl"),
                        cls._load_keepalive_replay_file(ka_dir / "replays-v2.jsonl.1"),
                    ]
                    dcp_dir = conn_db_path.parent / "storage" / "plugin" / "dcp"
                    dcp_groups = [
                        cls._load_dcp_side_call_file(dcp_dir / "side-calls-v1.jsonl"),
                        cls._load_dcp_side_call_file(dcp_dir / "side-calls-v1.jsonl.1"),
                    ]

                for session_id in present_ids:
                    row = row_by_id[session_id]
                    ka_items: List[InteractionFile] = []
                    if conn_db_path is not None and any(ka_groups):
                        seen_ka: set = set()
                        for grp in ka_groups:
                            for rec in grp.get(session_id, ()):
                                item = cls._parse_keepalive_replay_record(
                                    rec, session_id, conn_db_path
                                )
                                if item is not None and item.file_path not in seen_ka:
                                    seen_ka.add(item.file_path)
                                    ka_items.append(item)
                    dcp_items: List[InteractionFile] = []
                    if conn_db_path is not None and any(dcp_groups):
                        seen_dcp: set = set()
                        for grp in dcp_groups:
                            for rec in grp.get(session_id, ()):
                                item = cls._parse_dcp_side_call_record(
                                    rec, session_id, conn_db_path
                                )
                                if item is not None and item.file_path not in seen_dcp:
                                    seen_dcp.add(item.file_path)
                                    dcp_items.append(item)

                    interaction_files = cls._assemble_session_interactions(
                        session_id, sql_by_sid[session_id], ka_items, dcp_items
                    )
                    interaction_files = [
                        f for f in interaction_files if f.tokens.total > 0
                    ]
                    if not interaction_files:
                        continue
                    if schema == "v2":
                        row_keys = row.keys() if hasattr(row, "keys") else ()
                        fallback_project_path = (
                            (row["directory"] if "directory" in row_keys else None)
                            or (
                                row["project_path"]
                                if "project_path" in row_keys
                                else None
                            )
                        )
                        if fallback_project_path:
                            for f in interaction_files:
                                if not f.project_path:
                                    f.project_path = fallback_project_path

                    sorted_files = sorted(
                        interaction_files,
                        key=lambda f: (
                            f.time_data.created
                            if f.time_data and f.time_data.created
                            else 0
                        ),
                    )
                    primary_files = [
                        f for f in sorted_files if f.agent not in cls._SIDECAR_AGENTS
                    ] or sorted_files
                    session_agent = primary_files[0].agent if primary_files else None
                    parent_id = row["parent_id"]
                    loaded_by_id[session_id] = SessionData(
                        session_id=session_id,
                        session_path=None,
                        parent_id=parent_id,
                        is_sub_agent=parent_id is not None,
                        files=interaction_files,
                        session_title=row["title"],
                        agent=session_agent,
                        source="sqlite",
                    )
            else:
                for session_id in member_ids:
                    row = row_by_id.get(session_id)
                    if row is None:
                        continue
                    session = cls.load_session_data(conn, row)
                    if session is not None:
                        loaded_by_id[session_id] = session
            main_session = loaded_by_id.get(main_session_id)
            if main_session is None:
                return None
            all_sessions = [loaded_by_id[session_id] for session_id in member_ids
                            if session_id in loaded_by_id]
            sub_agents = [session for session in all_sessions if session.session_id != main_session_id]
            return {
                "main_session": main_session,
                "sub_agents": sub_agents,
                "all_sessions": all_sessions,
                "project_name": metadata.get("project_name", main_session.project_name),
                "display_title": metadata.get("display_title", main_session.display_title),
                "session_count": len(all_sessions),
                "sub_agent_count": len(sub_agents),
                "has_sub_agents": bool(sub_agents),
                "workflow_id": workflow_id,
                "is_orphan": bool(metadata.get("is_orphan", False)),
            }
        finally:
            conn.close()

    @classmethod
    def list_active_workflow_metadata(
        cls,
        db_path: Optional[Path] = None,
        active_threshold_minutes: int = 30,
    ) -> List[Dict[str, Any]]:
        """List active workflow metadata without loading message histories.

        ``last_activity_ts`` is the parent's latest ``message.time_created`` for
        normal workflows, or the latest child message for orphan groups, in Unix
        milliseconds. A missing database yields an empty list; each call uses
        its own connection and returns at most ten workflows.
        """
        if db_path is None:
            db_path = cls.find_database_path()
        if not db_path or not db_path.exists():
            return []
        threshold_ms = int(time.time() * 1000) - active_threshold_minutes * 60 * 1000
        conn = cls._get_connection(db_path)
        try:
            session_table = cls._session_table(conn)
            message_table = cls._message_table(conn)
            sql_parent_rows = conn.execute(
                f"""SELECT s.id, MAX(m.time_created) AS last_activity_ts
                    FROM {session_table} s JOIN {message_table} m ON m.session_id = s.id
                    WHERE s.parent_id IS NULL GROUP BY s.id
                    HAVING last_activity_ts > ? ORDER BY last_activity_ts DESC LIMIT 30""",
                (threshold_ms,),
            ).fetchall()
            sql_orphan_children = conn.execute(
                f"""SELECT s.id, s.parent_id, s.time_created, MAX(m.time_created) AS activity_ts
                    FROM {session_table} s JOIN {message_table} m ON m.session_id = s.id
                    WHERE s.parent_id IS NOT NULL AND m.time_created > ?
                    GROUP BY s.id ORDER BY activity_ts DESC LIMIT 30""",
                (threshold_ms,),
            ).fetchall()

            sidecar_activity = cls._positive_dcp_session_activity(db_path)
            active_sidecar = {
                sid: sc_last
                for sid, (_, sc_last) in sidecar_activity.items()
                if sc_last > threshold_ms
            }
            if active_sidecar:
                sc_ids = list(active_sidecar.keys())
                sc_placeholders = ",".join("?" for _ in sc_ids)
                sc_session_rows = conn.execute(
                    f"SELECT id, parent_id, time_created FROM {session_table} WHERE id IN ({sc_placeholders})",
                    sc_ids,
                ).fetchall()

                parent_ts_by_id: Dict[str, int] = {
                    row["id"]: int(row["last_activity_ts"])
                    for row in sql_parent_rows
                    if row["last_activity_ts"] is not None
                }
                child_by_id: Dict[str, Dict[str, Any]] = {
                    row["id"]: dict(row) for row in sql_orphan_children
                }
                for sc_row in sc_session_rows:
                    sid = sc_row["id"]
                    sc_ts = active_sidecar[sid]
                    if sc_row["parent_id"] is None:
                        parent_ts_by_id[sid] = max(
                            parent_ts_by_id.get(sid, 0), sc_ts
                        )
                    else:
                        existing_child = child_by_id.get(sid)
                        if existing_child is not None:
                            existing_child["activity_ts"] = max(
                                existing_child.get("activity_ts") or 0, sc_ts
                            )
                        else:
                            child_by_id[sid] = {
                                "id": sid,
                                "parent_id": sc_row["parent_id"],
                                "time_created": sc_row["time_created"],
                                "activity_ts": sc_ts,
                            }
                parent_rows: List[Any] = [
                    {"id": sid, "last_activity_ts": ts}
                    for sid, ts in sorted(
                        parent_ts_by_id.items(),
                        key=lambda item: item[1],
                        reverse=True,
                    )[:30]
                ]
                orphan_children: List[Any] = sorted(
                    child_by_id.values(),
                    key=lambda item: item["activity_ts"] or 0,
                    reverse=True,
                )[:30]
            else:
                parent_rows = sql_parent_rows
                orphan_children = sql_orphan_children

            parent_ids = [row["id"] for row in parent_rows]
            active_parent_set = set(parent_ids)
            orphan_parent_ids = []
            for child in orphan_children:
                parent_id = child["parent_id"]
                if parent_id not in active_parent_set and parent_id not in orphan_parent_ids:
                    orphan_parent_ids.append(parent_id)

            candidate_ids = list(parent_ids)
            all_roots = parent_ids + orphan_parent_ids
            if all_roots:
                placeholders = ",".join("?" for _ in all_roots)
                child_rows = conn.execute(
                    f"SELECT id FROM {session_table} WHERE parent_id IN ({placeholders})",
                    all_roots,
                ).fetchall()
                candidate_ids.extend(row["id"] for row in child_rows)
            metadata = cls._metadata_session_rows(conn, candidate_ids)
            by_id = {row["id"]: row for row in metadata}
            # Roots with recent messages but no positive-token assistant message
            # are not eligible parent workflows. If an active child exists,
            # expose the group's eligible children as a synthetic orphan.
            orphan_parent_ids.extend(
                parent_id
                for parent_id in parent_ids
                if parent_id not in by_id
                and parent_id not in orphan_parent_ids
                and any(child["parent_id"] == parent_id for child in orphan_children)
            )
            workflows = []
            for candidate in parent_rows:
                parent_id = candidate["id"]
                main = by_id.get(parent_id)
                if main is None:
                    continue
                members = [main] + sorted(
                    (row for row in metadata if row["parent_id"] == parent_id),
                    key=lambda row: (row["time_created"] or 0, row["id"]),
                )
                workflows.append(
                    cls._build_workflow_metadata(
                        parent_id, main, members, active=True,
                        last_activity_ts=candidate["last_activity_ts"],
                    )
                )
            for orphan_id in orphan_parent_ids:
                active_child_ids = {
                    child["id"] for child in orphan_children
                    if child["parent_id"] == orphan_id
                }
                members = sorted(
                    (row for row in metadata if row["parent_id"] == orphan_id
                     and row["id"] in active_child_ids),
                    key=lambda row: (row["first_token_activity_ts"] or 0, row["id"]),
                )
                if not members:
                    continue
                workflows.append(
                    cls._build_workflow_metadata(
                        orphan_id, members[0], members, is_orphan=True, active=True,
                        last_activity_ts=max(
                            row["last_activity_ts"] or 0 for row in members
                        ),
                    )
                )
            workflows.sort(
                key=lambda workflow: workflow["last_activity_ts"] or 0,
                reverse=True,
            )
            return workflows[:10]
        finally:
            conn.close()

    @classmethod
    def get_workflow_metadata_by_id(
        cls, workflow_id: str, db_path: Optional[Path] = None
    ) -> Optional[Dict[str, Any]]:
        """Resolve a parent, child, or synthetic orphan workflow ID to metadata.

        Child IDs resolve to their parent workflow; roots without eligible
        parent messages resolve to an orphan group of eligible children. Unknown
        IDs or a missing database return ``None``. The read connection is
        local to this call and is closed before returning.
        """
        if db_path is None:
            db_path = cls.find_database_path()
        if not db_path or not db_path.exists():
            return None
        conn = cls._get_connection(db_path)
        try:
            session_table = cls._session_table(conn)
            target = conn.execute(
                f"SELECT id, parent_id FROM {session_table} WHERE id = ?", (workflow_id,)
            ).fetchone()
            if target is None:
                return None
            main_id = target["id"] if target["parent_id"] is None else target["parent_id"]
            child_ids = conn.execute(
                f"SELECT id FROM {session_table} WHERE parent_id = ?", (main_id,)
            ).fetchall()
            candidate_ids = [main_id] + [row["id"] for row in child_ids]
            metadata = cls._metadata_session_rows(conn, candidate_ids)
            by_id = {row["id"]: row for row in metadata}
            main_row = by_id.get(main_id)
            if main_row is not None:
                members = [main_row] + sorted(
                    (row for row in metadata if row["parent_id"] == main_id),
                    key=lambda row: (row["time_created"] or 0, row["id"]),
                )
                return cls._build_workflow_metadata(main_id, main_row, members)

            # A root without positive-token assistant messages is represented by
            # its eligible children, just like a synthetic orphan group.
            members = sorted(
                (row for row in metadata if row["parent_id"] == main_id),
                key=lambda row: (row["first_token_activity_ts"] or 0, row["id"]),
            )
            if not members:
                return None
            return cls._build_workflow_metadata(
                main_id,
                members[0],
                members,
                is_orphan=True,
                last_activity_ts=max(row["last_activity_ts"] or 0 for row in members),
            )
        finally:
            conn.close()

    @classmethod
    def _build_workflow_dict(
        cls, conn: sqlite3.Connection, main_session: SessionData
    ) -> Dict[str, Any]:
        """Build workflow payload with parent session and loaded sub-agents."""
        session_table = cls._session_table(conn)
        sub_agent_rows = conn.execute(
            f"""
            SELECT s.*, p.worktree as project_path, p.name as project_name
            FROM {session_table} s
            LEFT JOIN project p ON s.project_id = p.id
            WHERE s.parent_id = ?
            ORDER BY s.time_created ASC
        """,
            (main_session.session_id,),
        ).fetchall()

        sub_agents = []
        for row in sub_agent_rows:
            sub_session = cls.load_session_data(conn, row)
            if sub_session:
                sub_agents.append(sub_session)

        all_sessions = [main_session] + sub_agents

        return {
            "main_session": main_session,
            "sub_agents": sub_agents,
            "all_sessions": all_sessions,
            "project_name": main_session.project_name,
            "display_title": main_session.display_title,
            "session_count": len(all_sessions),
            "sub_agent_count": len(sub_agents),
            "has_sub_agents": len(sub_agents) > 0,
            "workflow_id": main_session.session_id,
        }

    @classmethod
    def _find_orphan_subagent_workflows(
        cls,
        conn: sqlite3.Connection,
        threshold_ms: int,
        loaded_parent_ids: set,
    ) -> List[Dict[str, Any]]:
        """Find sub-agent workflows whose parents don't have token data.

        Some parent sessions (e.g., ACP sessions) may have messages but no token
        usage, causing them to be filtered out by load_session_data(). This method
        finds sub-agents that should be grouped together under a synthetic workflow.

        Args:
            conn: Database connection
            threshold_ms: Activity threshold in milliseconds
            loaded_parent_ids: Set of parent IDs that were already loaded successfully

        Returns:
            List of workflow dictionaries for orphan sub-agent groups
        """
        session_table = cls._session_table(conn)
        message_table = cls._message_table(conn)
        db_path = cls._resolve_connection_db_path(conn)
        active_sidecar_ids = [
            sid
            for sid, (_, sc_last) in cls._positive_dcp_session_activity(db_path).items()
            if sc_last > threshold_ms
        ]
        sidecar_clause = ""
        sidecar_params: List[Any] = []
        if active_sidecar_ids:
            sc_placeholders = ",".join("?" * len(active_sidecar_ids))
            sidecar_clause = f" OR s.id IN ({sc_placeholders})"
            sidecar_params = active_sidecar_ids

        if loaded_parent_ids:
            placeholders = ",".join("?" * len(loaded_parent_ids))
            query = f"""
                SELECT s.*, p.worktree as project_path, p.name as project_name
                FROM {session_table} s
                LEFT JOIN project p ON s.project_id = p.id
                WHERE s.parent_id IS NOT NULL
                AND s.parent_id NOT IN ({placeholders})
                AND (
                    EXISTS (
                        SELECT 1 FROM {message_table} m
                        WHERE m.session_id = s.id AND m.time_created > ?
                    ){sidecar_clause}
                )
                ORDER BY s.time_created DESC
            """
            params = list(loaded_parent_ids) + [threshold_ms] + sidecar_params
        else:
            query = f"""
                SELECT s.*, p.worktree as project_path, p.name as project_name
                FROM {session_table} s
                LEFT JOIN project p ON s.project_id = p.id
                WHERE s.parent_id IS NOT NULL
                AND (
                    EXISTS (
                        SELECT 1 FROM {message_table} m
                        WHERE m.session_id = s.id AND m.time_created > ?
                    ){sidecar_clause}
                )
                ORDER BY s.time_created DESC
            """
            params = [threshold_ms] + sidecar_params

        sub_agent_rows = conn.execute(query, params).fetchall()

        sub_agents_by_parent: Dict[str, List[SessionData]] = {}
        for row in sub_agent_rows:
            sub_session = cls.load_session_data(conn, row)
            if sub_session and sub_session.parent_id:
                parent_id: str = sub_session.parent_id
                if parent_id not in sub_agents_by_parent:
                    sub_agents_by_parent[parent_id] = []
                sub_agents_by_parent[parent_id].append(sub_session)

        orphan_workflows = []
        for parent_id, sub_agents in sub_agents_by_parent.items():
            if len(sub_agents) == 0:
                continue

            sub_agents.sort(key=lambda s: s.start_time or datetime.min)
            first_sub = sub_agents[0]

            remaining_subs = sub_agents[1:] if len(sub_agents) > 1 else []

            workflow = {
                "main_session": first_sub,
                "sub_agents": remaining_subs,
                "all_sessions": sub_agents,
                "project_name": first_sub.project_name,
                "display_title": first_sub.display_title
                or f"Orphan workflow ({parent_id[:12]}...)",
                "session_count": len(sub_agents),
                "sub_agent_count": len(remaining_subs),
                "has_sub_agents": len(remaining_subs) > 0,
                "workflow_id": parent_id,
                "is_orphan": True,
            }
            orphan_workflows.append(workflow)

        return orphan_workflows

    @classmethod
    def get_all_active_workflows(
        cls, db_path: Optional[Path] = None, active_threshold_minutes: int = 30
    ) -> List[Dict[str, Any]]:
        """Get all active workflows (parent sessions that are still ongoing).

        A workflow is considered active if its most recent message is within
        active_threshold_minutes (default 30). This avoids relying on time_archived
        which may not be set reliably when sessions end.

        Also handles orphan sub-agents whose parent sessions don't have token data
        (e.g., ACP sessions). These are grouped by parent_id and shown as workflows.

        Args:
            db_path: Path to database (uses default if not provided)
            active_threshold_minutes: Consider session active if activity within this window

        Returns:
            List of workflow dictionaries, sorted by most recent activity first.
            Each dict has the same structure as get_most_recent_workflow().
        """
        if db_path is None:
            db_path = cls.find_database_path()

        if not db_path or not db_path.exists():
            return []

        conn = cls._get_connection(db_path)
        try:
            session_table = cls._session_table(conn)
            message_table = cls._message_table(conn)
            threshold_ms = int(time.time() * 1000) - (
                active_threshold_minutes * 60 * 1000
            )

            sql_parent_rows = conn.execute(
                f"""
                SELECT s.*, p.worktree as project_path, p.name as project_name,
                       MAX(m.time_created) as last_parent_message_time
                FROM {session_table} s
                LEFT JOIN project p ON s.project_id = p.id
                JOIN {message_table} m ON m.session_id = s.id
                WHERE s.parent_id IS NULL
                GROUP BY s.id
                HAVING last_parent_message_time > ?
                ORDER BY last_parent_message_time DESC
                LIMIT 30
            """,
                (threshold_ms,),
            ).fetchall()

            active_sidecar = {
                sid: sc_last
                for sid, (_, sc_last) in cls._positive_dcp_session_activity(db_path).items()
                if sc_last > threshold_ms
            }
            if active_sidecar:
                parent_row_by_id: Dict[str, Tuple[int, Any]] = {
                    row["id"]: (
                        max(int(row["last_parent_message_time"] or 0), active_sidecar.get(row["id"], 0)),
                        row,
                    )
                    for row in sql_parent_rows
                }
                missing_sc_ids = [
                    sid for sid in active_sidecar if sid not in parent_row_by_id
                ]
                if missing_sc_ids:
                    sc_placeholders = ",".join("?" for _ in missing_sc_ids)
                    extra_parent_rows = conn.execute(
                        f"""
                        SELECT s.*, p.worktree as project_path, p.name as project_name
                        FROM {session_table} s
                        LEFT JOIN project p ON s.project_id = p.id
                        WHERE s.parent_id IS NULL AND s.id IN ({sc_placeholders})
                        """,
                        missing_sc_ids,
                    ).fetchall()
                    for extra_row in extra_parent_rows:
                        parent_row_by_id[extra_row["id"]] = (
                            active_sidecar[extra_row["id"]],
                            extra_row,
                        )
                parent_rows: List[Any] = [
                    item[1]
                    for item in sorted(
                        parent_row_by_id.values(),
                        key=lambda pair: pair[0],
                        reverse=True,
                    )[:30]
                ]
            else:
                parent_rows = sql_parent_rows

            active_workflows = []
            loaded_parent_ids = set()

            for parent_row in parent_rows:
                session = cls.load_session_data(conn, parent_row)
                if session and session.files:
                    loaded_parent_ids.add(session.session_id)
                    active_workflows.append(cls._build_workflow_dict(conn, session))

            orphan_workflows = cls._find_orphan_subagent_workflows(
                conn, threshold_ms, loaded_parent_ids
            )
            active_workflows.extend(orphan_workflows)

            return active_workflows[:10]
        finally:
            conn.close()

    @classmethod
    def get_database_stats(cls, db_path: Optional[Path] = None) -> Dict[str, Any]:
        """Get statistics about the SQLite database.

        Args:
            db_path: Path to database (uses default if not provided)

        Returns:
            Dictionary with database statistics
        """
        if db_path is None:
            db_path = cls.find_database_path()

        if not db_path or not db_path.exists():
            return {"exists": False}

        conn = cls._get_connection(db_path)
        try:
            session_table = cls._session_table(conn)
            message_table = cls._message_table(conn)
            stats = {"exists": True, "path": str(db_path)}

            # Get counts
            stats["session_count"] = conn.execute(
                f"SELECT COUNT(*) FROM {session_table}"
            ).fetchone()[0]

            stats["message_count"] = conn.execute(
                f"SELECT COUNT(*) FROM {message_table}"
            ).fetchone()[0]

            stats["project_count"] = conn.execute(
                "SELECT COUNT(*) FROM project"
            ).fetchone()[0]

            # Get sub-agent count
            stats["sub_agent_count"] = conn.execute(
                f"SELECT COUNT(*) FROM {session_table} WHERE parent_id IS NOT NULL"
            ).fetchone()[0]

            # Get file size
            stats["file_size_bytes"] = db_path.stat().st_size

            return stats
        finally:
            conn.close()

    @classmethod
    def load_tool_usage_for_sessions(
        cls, session_ids: List[str], db_path: Optional[Path] = None
    ) -> List[ToolUsageStats]:
        """Load tool usage statistics for the given sessions.

        Queries `part` (v1) or `session_part` with `session_message` `$.content`
        fallback (v2) for tool entries with terminal statuses (`completed` or
        `error`) and aggregates counts and attributed message tokens by tool name.

        Args:
            session_ids: List of session IDs to aggregate tool usage for
            db_path: Path to database (uses default if not provided)

        Returns:
            List of ToolUsageStats sorted by total_calls descending
        """
        if not session_ids:
            return []

        if db_path is None:
            db_path = cls.find_database_path()

        if not db_path or not db_path.exists():
            return []

        conn = cls._get_connection(db_path)
        try:
            schema = cls._detect_schema_version(conn)
            has_session_part = (
                cls._has_session_part_table(conn) if schema == "v2" else False
            )
            unique_sids = list(dict.fromkeys(session_ids))

            if schema == "v2":
                chunk_size = 450 if has_session_part else 500
                agg_v2: Dict[str, Dict[str, Any]] = {}
                for start in range(0, len(unique_sids), chunk_size):
                    sid_chunk = unique_sids[start : start + chunk_size]
                    placeholders = ",".join("?" * len(sid_chunk))
                    if has_session_part:
                        v2_single_query = f"""
                            WITH terminal_tools AS (
                                SELECT
                                    m.session_id,
                                    m.id as message_id,
                                    COALESCE(json_extract(sp.data, '$.name'), json_extract(sp.data, '$.tool')) as tool_name,
                                    json_extract(sp.data, '$.state.status') as status,
                                    COALESCE(json_extract(m.data, '$.tokens.input'), 0) as tok_in,
                                    COALESCE(json_extract(m.data, '$.tokens.output'), 0) as tok_out,
                                    COALESCE(json_extract(m.data, '$.tokens.cache.read'), 0) as tok_cr,
                                    COALESCE(json_extract(m.data, '$.tokens.cache.write'), 0) as tok_cw
                                FROM session_part sp
                                JOIN session_message m
                                  ON sp.session_id = m.session_id
                                 AND sp.message_id = m.id
                                WHERE sp.session_id IN ({placeholders})
                                  AND m.type = 'assistant'
                                  AND sp.type = 'tool'
                                  AND json_valid(sp.data) = 1
                                  AND json_valid(m.data) = 1
                                  AND CASE WHEN json_valid(sp.data) = 1
                                           THEN COALESCE(json_extract(sp.data, '$.name'), json_extract(sp.data, '$.tool'))
                                      END IS NOT NULL
                                  AND CASE WHEN json_valid(sp.data) = 1
                                           THEN json_extract(sp.data, '$.state.status')
                                      END IN ('completed', 'error')
                                UNION ALL
                                SELECT
                                    m.session_id,
                                    m.id as message_id,
                                    COALESCE(json_extract(p.value, '$.name'), json_extract(p.value, '$.tool')) as tool_name,
                                    json_extract(p.value, '$.state.status') as status,
                                    COALESCE(json_extract(m.data, '$.tokens.input'), 0) as tok_in,
                                    COALESCE(json_extract(m.data, '$.tokens.output'), 0) as tok_out,
                                    COALESCE(json_extract(m.data, '$.tokens.cache.read'), 0) as tok_cr,
                                    COALESCE(json_extract(m.data, '$.tokens.cache.write'), 0) as tok_cw
                                FROM session_message m,
                                     json_each(CASE WHEN instr(m.data, '"tool"') > 0 AND json_valid(m.data) = 1 AND json_type(m.data, '$.content') = 'array'
                                                    THEN json_extract(m.data, '$.content') ELSE '[]' END) p
                                WHERE m.session_id IN ({placeholders})
                                  AND m.type = 'assistant'
                                  AND instr(m.data, '"tool"') > 0
                                  AND json_valid(m.data) = 1
                                  AND NOT EXISTS (
                                      SELECT 1 FROM session_part sp0
                                      WHERE sp0.session_id = m.session_id
                                        AND sp0.message_id = m.id
                                  )
                                  AND json_valid(p.value) = 1
                                  AND json_extract(p.value, '$.type') = 'tool'
                                  AND COALESCE(json_extract(p.value, '$.name'), json_extract(p.value, '$.tool')) IS NOT NULL
                                  AND json_extract(p.value, '$.state.status') IN ('completed', 'error')
                            ),
                            message_tool_counts AS (
                                SELECT session_id, message_id, COUNT(*) as tool_count
                                FROM terminal_tools
                                GROUP BY session_id, message_id
                            )
                            SELECT
                                t.tool_name,
                                SUM(CASE WHEN t.status = 'completed' THEN 1 ELSE 0 END) as success_count,
                                SUM(CASE WHEN t.status = 'error' THEN 1 ELSE 0 END) as failure_count,
                                SUM(t.tok_in * 1.0 / mtc.tool_count) as input_tokens,
                                SUM(t.tok_out * 1.0 / mtc.tool_count) as output_tokens,
                                SUM(t.tok_cr * 1.0 / mtc.tool_count) as cache_read_tokens,
                                SUM(t.tok_cw * 1.0 / mtc.tool_count) as cache_write_tokens
                            FROM terminal_tools t
                            JOIN message_tool_counts mtc
                              ON t.session_id = mtc.session_id
                             AND t.message_id = mtc.message_id
                            GROUP BY t.tool_name
                        """
                        query_params: Sequence[Any] = sid_chunk + sid_chunk
                    else:
                        v2_single_query = f"""
                            WITH terminal_tools AS (
                                SELECT
                                    m.session_id,
                                    m.id as message_id,
                                    COALESCE(json_extract(p.value, '$.name'), json_extract(p.value, '$.tool')) as tool_name,
                                    json_extract(p.value, '$.state.status') as status,
                                    COALESCE(json_extract(m.data, '$.tokens.input'), 0) as tok_in,
                                    COALESCE(json_extract(m.data, '$.tokens.output'), 0) as tok_out,
                                    COALESCE(json_extract(m.data, '$.tokens.cache.read'), 0) as tok_cr,
                                    COALESCE(json_extract(m.data, '$.tokens.cache.write'), 0) as tok_cw
                                FROM session_message m,
                                     json_each(CASE WHEN instr(m.data, '"tool"') > 0 AND json_valid(m.data) = 1 AND json_type(m.data, '$.content') = 'array'
                                                    THEN json_extract(m.data, '$.content') ELSE '[]' END) p
                                WHERE m.session_id IN ({placeholders})
                                  AND m.type = 'assistant'
                                  AND instr(m.data, '"tool"') > 0
                                  AND json_valid(m.data) = 1
                                  AND json_valid(p.value) = 1
                                  AND json_extract(p.value, '$.type') = 'tool'
                                  AND COALESCE(json_extract(p.value, '$.name'), json_extract(p.value, '$.tool')) IS NOT NULL
                                  AND json_extract(p.value, '$.state.status') IN ('completed', 'error')
                            ),
                            message_tool_counts AS (
                                SELECT session_id, message_id, COUNT(*) as tool_count
                                FROM terminal_tools
                                GROUP BY session_id, message_id
                            )
                            SELECT
                                t.tool_name,
                                SUM(CASE WHEN t.status = 'completed' THEN 1 ELSE 0 END) as success_count,
                                SUM(CASE WHEN t.status = 'error' THEN 1 ELSE 0 END) as failure_count,
                                SUM(t.tok_in * 1.0 / mtc.tool_count) as input_tokens,
                                SUM(t.tok_out * 1.0 / mtc.tool_count) as output_tokens,
                                SUM(t.tok_cr * 1.0 / mtc.tool_count) as cache_read_tokens,
                                SUM(t.tok_cw * 1.0 / mtc.tool_count) as cache_write_tokens
                            FROM terminal_tools t
                            JOIN message_tool_counts mtc
                              ON t.session_id = mtc.session_id
                             AND t.message_id = mtc.message_id
                            GROUP BY t.tool_name
                        """
                        query_params = sid_chunk

                    for row in conn.execute(v2_single_query, query_params):
                        t_name = row["tool_name"]
                        entry = agg_v2.setdefault(
                            t_name,
                            {
                                "success": 0,
                                "failure": 0,
                                "in_tok": 0.0,
                                "out_tok": 0.0,
                                "cr_tok": 0.0,
                                "cw_tok": 0.0,
                            },
                        )
                        entry["success"] += int(row["success_count"] or 0)
                        entry["failure"] += int(row["failure_count"] or 0)
                        entry["in_tok"] += float(row["input_tokens"] or 0.0)
                        entry["out_tok"] += float(row["output_tokens"] or 0.0)
                        entry["cr_tok"] += float(row["cache_read_tokens"] or 0.0)
                        entry["cw_tok"] += float(row["cache_write_tokens"] or 0.0)

                stats = [
                    ToolUsageStats(
                        tool_name=t_name,
                        total_calls=c["success"] + c["failure"],
                        success_count=c["success"],
                        failure_count=c["failure"],
                        input_tokens=round(c["in_tok"]),
                        output_tokens=round(c["out_tok"]),
                        cache_read_tokens=round(c["cr_tok"]),
                        cache_write_tokens=round(c["cw_tok"]),
                    )
                    for t_name, c in agg_v2.items()
                ]
                stats.sort(key=lambda s: s.total_calls, reverse=True)
                return stats

            # Aggregate by tool name (v1, chunked by 500)
            tool_data: Dict[str, Dict[str, Any]] = {}
            for start in range(0, len(unique_sids), 500):
                sid_chunk = unique_sids[start : start + 500]
                placeholders = ",".join("?" * len(sid_chunk))
                query = f"""
                    SELECT 
                        COALESCE(json_extract(data, '$.tool'), json_extract(data, '$.name')) as tool_name,
                        json_extract(data, '$.state.status') as status,
                        COUNT(*) as count
                    FROM part
                    WHERE session_id IN ({placeholders})
                      AND instr(data, '"tool"') > 0
                      AND json_valid(data) = 1
                      AND json_extract(data, '$.type') = 'tool'
                      AND COALESCE(json_extract(data, '$.tool'), json_extract(data, '$.name')) IS NOT NULL
                      AND json_extract(data, '$.state.status') IN ('completed', 'error')
                    GROUP BY tool_name, status
                """
                for row in conn.execute(query, sid_chunk):
                    tool_name = row["tool_name"]
                    status = row["status"]
                    count = row["count"]
                    if tool_name not in tool_data:
                        tool_data[tool_name] = {
                            "success": 0,
                            "failure": 0,
                            "input_tokens": 0.0,
                            "output_tokens": 0.0,
                            "cache_read_tokens": 0.0,
                            "cache_write_tokens": 0.0,
                        }
                    if status == "completed":
                        tool_data[tool_name]["success"] += count
                    elif status == "error":
                        tool_data[tool_name]["failure"] += count

            # Attribute message-level tokens to tools (v1 part + message).
            try:
                for start in range(0, len(unique_sids), 500):
                    sid_chunk = unique_sids[start : start + 500]
                    placeholders = ",".join("?" * len(sid_chunk))
                    token_query = f"""
                        WITH terminal_tools AS (
                            SELECT
                                p.session_id,
                                p.message_id,
                                COALESCE(json_extract(p.data, '$.tool'), json_extract(p.data, '$.name')) as tool_name,
                                COALESCE(json_extract(m.data, '$.tokens.input'), 0) as tok_in,
                                COALESCE(json_extract(m.data, '$.tokens.output'), 0) as tok_out,
                                COALESCE(json_extract(m.data, '$.tokens.cache.read'), 0) as tok_cr,
                                COALESCE(json_extract(m.data, '$.tokens.cache.write'), 0) as tok_cw
                            FROM part p
                            JOIN message m ON p.message_id = m.id
                            WHERE p.session_id IN ({placeholders})
                              AND instr(p.data, '"tool"') > 0
                              AND json_valid(p.data) = 1
                              AND json_valid(m.data) = 1
                              AND json_extract(p.data, '$.type') = 'tool'
                              AND COALESCE(json_extract(p.data, '$.tool'), json_extract(p.data, '$.name')) IS NOT NULL
                              AND json_extract(p.data, '$.state.status') IN ('completed', 'error')
                        ),
                        message_tool_counts AS (
                            SELECT session_id, message_id, COUNT(*) as tool_count
                            FROM terminal_tools
                            GROUP BY session_id, message_id
                        )
                        SELECT
                            t.tool_name,
                            SUM(t.tok_in * 1.0 / mtc.tool_count) as input_tokens,
                            SUM(t.tok_out * 1.0 / mtc.tool_count) as output_tokens,
                            SUM(t.tok_cr * 1.0 / mtc.tool_count) as cache_read_tokens,
                            SUM(t.tok_cw * 1.0 / mtc.tool_count) as cache_write_tokens
                        FROM terminal_tools t
                        JOIN message_tool_counts mtc
                          ON t.session_id = mtc.session_id
                         AND t.message_id = mtc.message_id
                        GROUP BY t.tool_name
                    """
                    for row in conn.execute(token_query, sid_chunk):
                        tool_name = row["tool_name"]
                        if tool_name not in tool_data:
                            continue
                        tool_data[tool_name]["input_tokens"] += float(
                            row["input_tokens"] or 0.0
                        )
                        tool_data[tool_name]["output_tokens"] += float(
                            row["output_tokens"] or 0.0
                        )
                        tool_data[tool_name]["cache_read_tokens"] += float(
                            row["cache_read_tokens"] or 0.0
                        )
                        tool_data[tool_name]["cache_write_tokens"] += float(
                            row["cache_write_tokens"] or 0.0
                        )
            except sqlite3.OperationalError:
                # Legacy/minimal DBs may not have a message table; keep counts.
                pass

            # Build ToolUsageStats list
            stats = []
            for tool_name, counts in tool_data.items():
                total = counts["success"] + counts["failure"]
                stats.append(
                    ToolUsageStats(
                        tool_name=tool_name,
                        total_calls=total,
                        success_count=counts["success"],
                        failure_count=counts["failure"],
                        input_tokens=round(counts["input_tokens"]),
                        output_tokens=round(counts["output_tokens"]),
                        cache_read_tokens=round(counts["cache_read_tokens"]),
                        cache_write_tokens=round(counts["cache_write_tokens"]),
                    )
                )

            # Sort by total_calls descending
            stats.sort(key=lambda s: s.total_calls, reverse=True)

            return stats
        finally:
            conn.close()

    @classmethod
    def load_tool_usage_by_model_for_sessions(
        cls, session_ids: List[str], db_path: Optional[Path] = None
    ) -> List[ModelToolUsage]:
        """Load tool usage statistics grouped by model for the given sessions.

        Queries `part` joined with `message` (v1) or `session_part` joined with
        `session_message` plus `$.content` fallback (v2) to get agent/model
        information for each tool call. Aggregates counts by agent, model, and tool.

        Args:
            session_ids: List of session IDs to aggregate tool usage for
            db_path: Path to database (uses default if not provided)

        Returns:
            List of ModelToolUsage sorted by total_calls descending
        """
        if not session_ids:
            return []

        if db_path is None:
            db_path = cls.find_database_path()

        if not db_path or not db_path.exists():
            return []

        conn = cls._get_connection(db_path)
        try:
            schema = cls._detect_schema_version(conn)
            has_session_part = (
                cls._has_session_part_table(conn) if schema == "v2" else False
            )
            unique_sids = list(dict.fromkeys(session_ids))

            if schema == "v2":
                chunk_size = 450 if has_session_part else 500
                model_data_v2: Dict[str, Dict[str, Any]] = {}
                for start in range(0, len(unique_sids), chunk_size):
                    sid_chunk = unique_sids[start : start + chunk_size]
                    placeholders = ",".join("?" * len(sid_chunk))
                    if has_session_part:
                        v2_model_query = f"""
                            WITH terminal_tools AS (
                                SELECT
                                    m.session_id,
                                    m.id as message_id,
                                    COALESCE(
                                        json_extract(m.data, '$.modelID'),
                                        json_extract(m.data, '$.model.modelID'),
                                        json_extract(m.data, '$.model.id'),
                                        'unknown'
                                    ) as model_id,
                                    COALESCE(NULLIF(json_extract(m.data, '$.agent'), ''), 'main') as agent_name,
                                    COALESCE(json_extract(sp.data, '$.name'), json_extract(sp.data, '$.tool')) as tool_name,
                                    json_extract(sp.data, '$.state.status') as status,
                                    COALESCE(json_extract(m.data, '$.tokens.input'), 0) as tok_in,
                                    COALESCE(json_extract(m.data, '$.tokens.output'), 0) as tok_out,
                                    COALESCE(json_extract(m.data, '$.tokens.cache.read'), 0) as tok_cr,
                                    COALESCE(json_extract(m.data, '$.tokens.cache.write'), 0) as tok_cw
                                FROM session_part sp
                                JOIN session_message m
                                  ON sp.session_id = m.session_id
                                 AND sp.message_id = m.id
                                WHERE sp.session_id IN ({placeholders})
                                  AND m.type = 'assistant'
                                  AND sp.type = 'tool'
                                  AND json_valid(sp.data) = 1
                                  AND json_valid(m.data) = 1
                                  AND CASE WHEN json_valid(sp.data) = 1
                                           THEN COALESCE(json_extract(sp.data, '$.name'), json_extract(sp.data, '$.tool'))
                                      END IS NOT NULL
                                  AND CASE WHEN json_valid(sp.data) = 1
                                           THEN json_extract(sp.data, '$.state.status')
                                      END IN ('completed', 'error')
                                UNION ALL
                                SELECT
                                    m.session_id,
                                    m.id as message_id,
                                    COALESCE(
                                        json_extract(m.data, '$.modelID'),
                                        json_extract(m.data, '$.model.modelID'),
                                        json_extract(m.data, '$.model.id'),
                                        'unknown'
                                    ) as model_id,
                                    COALESCE(NULLIF(json_extract(m.data, '$.agent'), ''), 'main') as agent_name,
                                    COALESCE(json_extract(p.value, '$.name'), json_extract(p.value, '$.tool')) as tool_name,
                                    json_extract(p.value, '$.state.status') as status,
                                    COALESCE(json_extract(m.data, '$.tokens.input'), 0) as tok_in,
                                    COALESCE(json_extract(m.data, '$.tokens.output'), 0) as tok_out,
                                    COALESCE(json_extract(m.data, '$.tokens.cache.read'), 0) as tok_cr,
                                    COALESCE(json_extract(m.data, '$.tokens.cache.write'), 0) as tok_cw
                                FROM session_message m,
                                     json_each(CASE WHEN instr(m.data, '"tool"') > 0 AND json_valid(m.data) = 1 AND json_type(m.data, '$.content') = 'array'
                                                    THEN json_extract(m.data, '$.content') ELSE '[]' END) p
                                WHERE m.session_id IN ({placeholders})
                                  AND m.type = 'assistant'
                                  AND instr(m.data, '"tool"') > 0
                                  AND json_valid(m.data) = 1
                                  AND NOT EXISTS (
                                      SELECT 1 FROM session_part sp0
                                      WHERE sp0.session_id = m.session_id
                                        AND sp0.message_id = m.id
                                  )
                                  AND json_valid(p.value) = 1
                                  AND json_extract(p.value, '$.type') = 'tool'
                                  AND COALESCE(json_extract(p.value, '$.name'), json_extract(p.value, '$.tool')) IS NOT NULL
                                  AND json_extract(p.value, '$.state.status') IN ('completed', 'error')
                            ),
                            message_tool_counts AS (
                                SELECT session_id, message_id, COUNT(*) as tool_count
                                FROM terminal_tools
                                GROUP BY session_id, message_id
                            )
                            SELECT
                                t.model_id,
                                t.agent_name,
                                t.tool_name,
                                SUM(CASE WHEN t.status = 'completed' THEN 1 ELSE 0 END) as success_count,
                                SUM(CASE WHEN t.status = 'error' THEN 1 ELSE 0 END) as failure_count,
                                SUM(t.tok_in * 1.0 / mtc.tool_count) as input_tokens,
                                SUM(t.tok_out * 1.0 / mtc.tool_count) as output_tokens,
                                SUM(t.tok_cr * 1.0 / mtc.tool_count) as cache_read_tokens,
                                SUM(t.tok_cw * 1.0 / mtc.tool_count) as cache_write_tokens
                            FROM terminal_tools t
                            JOIN message_tool_counts mtc
                              ON t.session_id = mtc.session_id
                             AND t.message_id = mtc.message_id
                            GROUP BY t.agent_name, t.model_id, t.tool_name
                        """
                        query_params: Sequence[Any] = sid_chunk + sid_chunk
                    else:
                        v2_model_query = f"""
                            WITH terminal_tools AS (
                                SELECT
                                    m.session_id,
                                    m.id as message_id,
                                    COALESCE(
                                        json_extract(m.data, '$.modelID'),
                                        json_extract(m.data, '$.model.modelID'),
                                        json_extract(m.data, '$.model.id'),
                                        'unknown'
                                    ) as model_id,
                                    COALESCE(NULLIF(json_extract(m.data, '$.agent'), ''), 'main') as agent_name,
                                    COALESCE(json_extract(p.value, '$.name'), json_extract(p.value, '$.tool')) as tool_name,
                                    json_extract(p.value, '$.state.status') as status,
                                    COALESCE(json_extract(m.data, '$.tokens.input'), 0) as tok_in,
                                    COALESCE(json_extract(m.data, '$.tokens.output'), 0) as tok_out,
                                    COALESCE(json_extract(m.data, '$.tokens.cache.read'), 0) as tok_cr,
                                    COALESCE(json_extract(m.data, '$.tokens.cache.write'), 0) as tok_cw
                                FROM session_message m,
                                     json_each(CASE WHEN instr(m.data, '"tool"') > 0 AND json_valid(m.data) = 1 AND json_type(m.data, '$.content') = 'array'
                                                    THEN json_extract(m.data, '$.content') ELSE '[]' END) p
                                WHERE m.session_id IN ({placeholders})
                                  AND m.type = 'assistant'
                                  AND instr(m.data, '"tool"') > 0
                                  AND json_valid(m.data) = 1
                                  AND json_valid(p.value) = 1
                                  AND json_extract(p.value, '$.type') = 'tool'
                                  AND COALESCE(json_extract(p.value, '$.name'), json_extract(p.value, '$.tool')) IS NOT NULL
                                  AND json_extract(p.value, '$.state.status') IN ('completed', 'error')
                            ),
                            message_tool_counts AS (
                                SELECT session_id, message_id, COUNT(*) as tool_count
                                FROM terminal_tools
                                GROUP BY session_id, message_id
                            )
                            SELECT
                                t.model_id,
                                t.agent_name,
                                t.tool_name,
                                SUM(CASE WHEN t.status = 'completed' THEN 1 ELSE 0 END) as success_count,
                                SUM(CASE WHEN t.status = 'error' THEN 1 ELSE 0 END) as failure_count,
                                SUM(t.tok_in * 1.0 / mtc.tool_count) as input_tokens,
                                SUM(t.tok_out * 1.0 / mtc.tool_count) as output_tokens,
                                SUM(t.tok_cr * 1.0 / mtc.tool_count) as cache_read_tokens,
                                SUM(t.tok_cw * 1.0 / mtc.tool_count) as cache_write_tokens
                            FROM terminal_tools t
                            JOIN message_tool_counts mtc
                              ON t.session_id = mtc.session_id
                             AND t.message_id = mtc.message_id
                            GROUP BY t.agent_name, t.model_id, t.tool_name
                        """
                        query_params = sid_chunk

                    for row in conn.execute(v2_model_query, query_params):
                        model_id = row["model_id"]
                        agent_name = row["agent_name"]
                        group_key = SessionData.agent_model_key(agent_name, model_id)
                        tool_name = row["tool_name"]
                        if group_key not in model_data_v2:
                            model_data_v2[group_key] = {
                                "agent_name": agent_name,
                                "model_name": model_id,
                                "tools": {},
                            }
                        t_entry = model_data_v2[group_key]["tools"].setdefault(
                            tool_name,
                            {
                                "success": 0,
                                "failure": 0,
                                "input_tokens": 0.0,
                                "output_tokens": 0.0,
                                "cache_read_tokens": 0.0,
                                "cache_write_tokens": 0.0,
                            },
                        )
                        t_entry["success"] += int(row["success_count"] or 0)
                        t_entry["failure"] += int(row["failure_count"] or 0)
                        t_entry["input_tokens"] += float(row["input_tokens"] or 0.0)
                        t_entry["output_tokens"] += float(row["output_tokens"] or 0.0)
                        t_entry["cache_read_tokens"] += float(
                            row["cache_read_tokens"] or 0.0
                        )
                        t_entry["cache_write_tokens"] += float(
                            row["cache_write_tokens"] or 0.0
                        )

                result_v2 = []
                for group in model_data_v2.values():
                    tool_stats = [
                        ToolUsageStats(
                            tool_name=t_name,
                            total_calls=c["success"] + c["failure"],
                            success_count=c["success"],
                            failure_count=c["failure"],
                            input_tokens=round(c["input_tokens"]),
                            output_tokens=round(c["output_tokens"]),
                            cache_read_tokens=round(c["cache_read_tokens"]),
                            cache_write_tokens=round(c["cache_write_tokens"]),
                        )
                        for t_name, c in group["tools"].items()
                    ]
                    tool_stats.sort(key=lambda s: s.total_calls, reverse=True)
                    result_v2.append(
                        ModelToolUsage(
                            model_name=group["model_name"],
                            agent_name=group["agent_name"],
                            tool_stats=tool_stats,
                        )
                    )
                result_v2.sort(key=lambda m: m.total_calls, reverse=True)
                return result_v2

            model_data: Dict[str, Dict[str, Any]] = {}
            for start in range(0, len(unique_sids), 500):
                sid_chunk = unique_sids[start : start + 500]
                placeholders = ",".join("?" * len(sid_chunk))
                query = f"""
                    SELECT 
                        COALESCE(
                            json_extract(m.data, '$.modelID'),
                            json_extract(m.data, '$.model.modelID'),
                            json_extract(m.data, '$.model.id'),
                            'unknown'
                        ) as model_id,
                        COALESCE(NULLIF(json_extract(m.data, '$.agent'), ''), 'main') as agent_name,
                        COALESCE(json_extract(p.data, '$.tool'), json_extract(p.data, '$.name')) as tool_name,
                        json_extract(p.data, '$.state.status') as status,
                        COUNT(*) as count
                    FROM part p
                    JOIN message m ON p.message_id = m.id
                    WHERE p.session_id IN ({placeholders})
                      AND instr(p.data, '"tool"') > 0
                      AND json_valid(p.data) = 1
                      AND json_valid(m.data) = 1
                      AND json_extract(p.data, '$.type') = 'tool'
                      AND COALESCE(json_extract(p.data, '$.tool'), json_extract(p.data, '$.name')) IS NOT NULL
                      AND json_extract(p.data, '$.state.status') IN ('completed', 'error')
                    GROUP BY agent_name, model_id, tool_name, status
                """
                for row in conn.execute(query, sid_chunk):
                    model_id = row["model_id"]
                    agent_name = row["agent_name"]
                    group_key = SessionData.agent_model_key(agent_name, model_id)
                    tool_name = row["tool_name"]
                    status = row["status"]
                    count = row["count"]
                    if group_key not in model_data:
                        model_data[group_key] = {
                            "agent_name": agent_name,
                            "model_name": model_id,
                            "tools": {},
                        }
                    tools = model_data[group_key]["tools"]
                    if tool_name not in tools:
                        tools[tool_name] = {
                            "success": 0,
                            "failure": 0,
                            "input_tokens": 0.0,
                            "output_tokens": 0.0,
                            "cache_read_tokens": 0.0,
                            "cache_write_tokens": 0.0,
                        }
                    if status == "completed":
                        tools[tool_name]["success"] += count
                    elif status == "error":
                        tools[tool_name]["failure"] += count

            for start in range(0, len(unique_sids), 500):
                sid_chunk = unique_sids[start : start + 500]
                placeholders = ",".join("?" * len(sid_chunk))
                token_query = f"""
                    WITH terminal_tools AS (
                        SELECT
                            p.session_id,
                            p.message_id,
                            COALESCE(
                                json_extract(m.data, '$.modelID'),
                                json_extract(m.data, '$.model.modelID'),
                                json_extract(m.data, '$.model.id'),
                                'unknown'
                            ) as model_id,
                            COALESCE(NULLIF(json_extract(m.data, '$.agent'), ''), 'main') as agent_name,
                            COALESCE(json_extract(p.data, '$.tool'), json_extract(p.data, '$.name')) as tool_name,
                            COALESCE(json_extract(m.data, '$.tokens.input'), 0) as tok_in,
                            COALESCE(json_extract(m.data, '$.tokens.output'), 0) as tok_out,
                            COALESCE(json_extract(m.data, '$.tokens.cache.read'), 0) as tok_cr,
                            COALESCE(json_extract(m.data, '$.tokens.cache.write'), 0) as tok_cw
                        FROM part p
                        JOIN message m ON p.message_id = m.id
                        WHERE p.session_id IN ({placeholders})
                          AND instr(p.data, '"tool"') > 0
                          AND json_valid(p.data) = 1
                          AND json_valid(m.data) = 1
                          AND json_extract(p.data, '$.type') = 'tool'
                          AND COALESCE(json_extract(p.data, '$.tool'), json_extract(p.data, '$.name')) IS NOT NULL
                          AND json_extract(p.data, '$.state.status') IN ('completed', 'error')
                    ),
                    message_tool_counts AS (
                        SELECT session_id, message_id, COUNT(*) as tool_count
                        FROM terminal_tools
                        GROUP BY session_id, message_id
                    )
                    SELECT
                        t.model_id,
                        t.agent_name,
                        t.tool_name,
                        SUM(t.tok_in * 1.0 / mtc.tool_count) as input_tokens,
                        SUM(t.tok_out * 1.0 / mtc.tool_count) as output_tokens,
                        SUM(t.tok_cr * 1.0 / mtc.tool_count) as cache_read_tokens,
                        SUM(t.tok_cw * 1.0 / mtc.tool_count) as cache_write_tokens
                    FROM terminal_tools t
                    JOIN message_tool_counts mtc
                      ON t.session_id = mtc.session_id
                     AND t.message_id = mtc.message_id
                    GROUP BY t.agent_name, t.model_id, t.tool_name
                """
                for row in conn.execute(token_query, sid_chunk):
                    model_id = row["model_id"]
                    agent_name = row["agent_name"]
                    group_key = SessionData.agent_model_key(agent_name, model_id)
                    tool_name = row["tool_name"]
                    if group_key not in model_data:
                        continue
                    tools = model_data[group_key]["tools"]
                    if tool_name not in tools:
                        continue
                    tools[tool_name]["input_tokens"] += float(
                        row["input_tokens"] or 0.0
                    )
                    tools[tool_name]["output_tokens"] += float(
                        row["output_tokens"] or 0.0
                    )
                    tools[tool_name]["cache_read_tokens"] += float(
                        row["cache_read_tokens"] or 0.0
                    )
                    tools[tool_name]["cache_write_tokens"] += float(
                        row["cache_write_tokens"] or 0.0
                    )

            result = []
            for group in model_data.values():
                tool_stats = []
                for tool_name, counts in group["tools"].items():
                    total = counts["success"] + counts["failure"]
                    tool_stats.append(
                        ToolUsageStats(
                            tool_name=tool_name,
                            total_calls=total,
                            success_count=counts["success"],
                            failure_count=counts["failure"],
                            input_tokens=round(counts["input_tokens"]),
                            output_tokens=round(counts["output_tokens"]),
                            cache_read_tokens=round(counts["cache_read_tokens"]),
                            cache_write_tokens=round(counts["cache_write_tokens"]),
                        )
                    )
                tool_stats.sort(key=lambda s: s.total_calls, reverse=True)
                result.append(
                    ModelToolUsage(
                        model_name=group["model_name"],
                        agent_name=group["agent_name"],
                        tool_stats=tool_stats,
                    )
                )

            result.sort(key=lambda m: m.total_calls, reverse=True)

            return result
        finally:
            conn.close()

    @staticmethod
    def _sqlite_model_match_clause(
        model_name: str, table_alias: str = "m"
    ) -> Tuple[str, Tuple[str, ...]]:
        """Build case-insensitive SQLite predicate and bind params for bare or ``provider/model`` names.

        Invariants:
            - Supports OpenCode v1 (``$.modelID``, ``$.model.modelID``, ``$.providerID``)
              and v2 (``$.model.id``, ``$.model.providerID``) message payloads.
            - Strips redundant leading ``"{provider}/"`` prefixes on stored model IDs.
            - Unqualified queries (no ``"/"``) match bare ``model_id`` case-insensitively;
              provider-qualified queries match ``"{provider_id}/{bare_model_id}"`` (or bare
              model IDs that inherently contain ``"/"`` when ``provider_id`` is absent/different).
        """
        target_lower = model_name.strip().lower()
        raw_model = (
            f"TRIM(COALESCE("
            f"json_extract({table_alias}.data, '$.modelID'), "
            f"json_extract({table_alias}.data, '$.model.modelID'), "
            f"json_extract({table_alias}.data, '$.model.id'), "
            f"''))"
        )
        raw_provider = (
            f"LOWER(TRIM(COALESCE("
            f"json_extract({table_alias}.data, '$.providerID'), "
            f"json_extract({table_alias}.data, '$.model.providerID'), "
            f"'')))"
        )
        bare_lower = (
            f"(CASE WHEN {raw_provider} != '' "
            f"AND SUBSTR(LOWER({raw_model}), 1, LENGTH({raw_provider}) + 1) = ({raw_provider} || '/') "
            f"THEN TRIM(SUBSTR(LOWER({raw_model}), LENGTH({raw_provider}) + 2)) "
            f"ELSE LOWER({raw_model}) END)"
        )
        if "/" not in target_lower:
            return (
                f"({bare_lower} != '' AND {bare_lower} != 'unknown' AND {bare_lower} = ?)",
                (target_lower,),
            )

        qualified_lower = (
            f"(CASE WHEN {raw_provider} != '' "
            f"THEN ({raw_provider} || '/' || {bare_lower}) "
            f"ELSE {bare_lower} END)"
        )
        return (
            f"({bare_lower} != '' AND {bare_lower} != 'unknown' AND ({qualified_lower} = ? OR {bare_lower} = ?))",
            (target_lower, target_lower),
        )

    @classmethod
    def find_matching_models(
        cls, query: str, db_path: Optional[Path] = None
    ) -> List[str]:
        """Find model names matching a query string (case-insensitive substring match).

        Includes both SQLite assistant message models and DCP side-call ledger models
        under ``<db_dir>/storage/plugin/dcp/side-calls-v1.jsonl[.1]``. Queries containing
        ``"/"`` match against ``provider_id/model_id`` and return qualified model names;
        unqualified queries match and return bare model names.

        Args:
            query: Substring to search for in model names
            db_path: Path to database (uses default if not provided)

        Returns:
            List of distinct model name strings matching the query
        """
        if db_path is None:
            db_path = cls.find_database_path()

        if not db_path or not db_path.exists():
            return []

        query_lower = query.strip().lower()
        has_slash = "/" in query_lower
        raw_pairs: List[Tuple[str, str]] = []

        conn = cls._get_connection(db_path)
        try:
            schema = cls._detect_schema_version(conn)
            message_table = "session_message" if schema == "v2" else "message"
            assistant_pred = "m.type = 'assistant'" if schema == "v2" else "json_extract(m.data, '$.role') = 'assistant'"
            cursor = conn.execute(
                f"""
                SELECT DISTINCT
                    TRIM(COALESCE(
                        json_extract(m.data, '$.modelID'),
                        json_extract(m.data, '$.model.modelID'),
                        json_extract(m.data, '$.model.id'),
                        ''
                    )) as raw_model,
                    LOWER(TRIM(COALESCE(
                        json_extract(m.data, '$.providerID'),
                        json_extract(m.data, '$.model.providerID'),
                        ''
                    ))) as provider_id
                FROM {message_table} m
                WHERE json_valid(m.data) = 1
                  AND {assistant_pred}
                ORDER BY raw_model
                """
            )
            for row in cursor:
                raw_pairs.append((row["raw_model"] or "", row["provider_id"] or ""))
        finally:
            conn.close()

        for dcp_interaction in cls._iter_all_dcp_side_call_interactions(db_path):
            raw_pairs.append(
                (dcp_interaction.model_id or "", (dcp_interaction.provider_id or "").strip().lower())
            )

        matches: List[str] = []
        seen_lower: set = set()
        for raw_model, provider_id in raw_pairs:
            bare_model = raw_model.strip()
            if provider_id and bare_model.lower().startswith(f"{provider_id}/"):
                bare_model = bare_model[len(provider_id) + 1 :].strip()
            if not bare_model or bare_model.lower() == "unknown":
                continue

            if has_slash:
                qualified = f"{provider_id}/{bare_model}" if provider_id else bare_model
                if query_lower in qualified.lower():
                    candidate = qualified
                elif query_lower in bare_model.lower():
                    candidate = bare_model
                else:
                    continue
            else:
                if query_lower not in bare_model.lower():
                    continue
                candidate = bare_model

            cand_key = candidate.lower()
            if cand_key not in seen_lower:
                seen_lower.add(cand_key)
                matches.append(candidate)

        return sorted(matches)

    @classmethod
    def get_model_detail_stats(
        cls,
        model_name: str,
        pricing_data: Dict[str, Any],
        db_path: Optional[Path] = None,
        force_recalculate: bool = False,
    ) -> Optional[ModelDetailStats]:
        """Get detailed statistics for a single model across SQLite messages and DCP side calls.

        Matches ``model_name`` case-insensitively against bare ``model_id`` (when
        unqualified) or ``provider_id/model_id`` (when ``"/"`` is present) across both
        SQLite v1/v2 assistant messages and DCP side-call ledgers. Cost calculation is
        delegated per interaction to ``InteractionFile.calculate_cost`` so stored
        OpenCode/DCP costs, reasoning-token fallback rates, and ``force_recalculate``
        behave identically to session and model-breakdown reports. Opens a short-lived
        SQLite connection and returns ``None`` when the database or matching
        assistant/side-call interactions are absent.

        Args:
            model_name: Bare model ID or ``provider/model`` name to query
            pricing_data: Model pricing information for cost calculation
            db_path: Path to database (uses default if not provided)
            force_recalculate: If True, ignore stored costs and recalculate from pricing data

        Returns:
            ModelDetailStats object or None if no data found
        """
        if db_path is None:
            db_path = cls.find_database_path()

        if not db_path or not db_path.exists():
            return None

        target_lower = model_name.strip().lower()
        if not target_lower or target_lower == "unknown":
            return None

        if "/" not in target_lower:
            dcp_matches = [
                interaction
                for interaction in cls._iter_all_dcp_side_call_interactions(db_path)
                if interaction.model_id != "unknown"
                and interaction.model_id.lower() == target_lower
            ]
        else:
            dcp_matches = [
                interaction
                for interaction in cls._iter_all_dcp_side_call_interactions(db_path)
                if interaction.model_id != "unknown"
                and (
                    interaction.model_id.lower() == target_lower
                    or (
                        interaction.provider_id
                        and f"{interaction.provider_id.lower()}/{interaction.model_id.lower()}"
                        == target_lower
                    )
                )
            ]

        conn = cls._get_connection(db_path)
        try:
            schema = cls._detect_schema_version(conn)
            message_table = "session_message" if schema == "v2" else "message"
            assistant_pred = "m.type = 'assistant'" if schema == "v2" else "json_extract(m.data, '$.role') = 'assistant'"
            model_pred, model_params = cls._sqlite_model_match_clause(model_name, "m")

            # Query 1: Basic aggregate stats
            row = conn.execute(
                f"""
                SELECT
                    MIN(json_extract(m.data, '$.time.created')) as first_used,
                    MAX(COALESCE(
                        json_extract(m.data, '$.time.completed'),
                        json_extract(m.data, '$.time.created')
                    )) as last_used,
                    COUNT(DISTINCT m.session_id) as total_sessions,
                    COUNT(DISTINCT date(
                        json_extract(m.data, '$.time.created') / 1000, 'unixepoch'
                    )) as total_days,
                    COUNT(m.id) as total_interactions,
                    SUM(MAX(0, COALESCE(json_extract(m.data, '$.tokens.input'), 0))) as input_tokens,
                    SUM(MAX(0, COALESCE(json_extract(m.data, '$.tokens.output'), 0))) as output_tokens,
                    SUM(MAX(0, COALESCE(json_extract(m.data, '$.tokens.reasoning'), 0))) as reasoning_tokens,
                    SUM(MAX(0, COALESCE(json_extract(m.data, '$.tokens.cache.read'), 0))) as cache_read,
                    SUM(MAX(0, COALESCE(json_extract(m.data, '$.tokens.cache.write'), 0))) as cache_write
                FROM {message_table} m
                WHERE json_valid(m.data) = 1
                  AND {assistant_pred}
                  AND {model_pred}
                """,
                model_params,
            ).fetchone()

            sql_interactions = int(row["total_interactions"] or 0) if row else 0
            if sql_interactions == 0 and not dcp_matches:
                return None

            first_used_ms: Optional[int] = (
                int(row["first_used"])
                if row and row["first_used"] is not None
                else None
            )
            last_used_ms: Optional[int] = (
                int(row["last_used"])
                if row and row["last_used"] is not None
                else None
            )

            tokens = TokenUsage(
                input=max(0, (row["input_tokens"] if row else 0) or 0),
                output=max(0, (row["output_tokens"] if row else 0) or 0),
                cache_read=max(0, (row["cache_read"] if row else 0) or 0),
                cache_write=max(0, (row["cache_write"] if row else 0) or 0),
                reasoning=max(0, (row["reasoning_tokens"] if row else 0) or 0),
            )

            # Query 2: Per-interaction cost (via shared InteractionFile.calculate_cost) and p50 output rates
            total_cost = Decimal("0.0")
            interaction_rates: List[float] = []
            distinct_sessions: set = set()
            distinct_utc_days: set = set()

            if sql_interactions > 0:
                type_select = "m.type as type" if schema == "v2" else "NULL as type"
                rate_cursor = conn.execute(
                    f"""
                    SELECT
                        m.id,
                        m.session_id,
                        m.time_created,
                        m.time_updated,
                        {type_select},
                        m.data,
                        COALESCE(json_extract(m.data, '$.tokens.output'), 0) as output_tokens,
                        json_extract(m.data, '$.time.created') as created,
                        json_extract(m.data, '$.time.completed') as completed,
                        json_extract(m.data, '$.finish') as finish_reason
                    FROM {message_table} m
                    WHERE json_valid(m.data) = 1
                      AND {assistant_pred}
                      AND {model_pred}
                    """,
                    model_params,
                )

                for rate_row in rate_cursor:
                    if rate_row["session_id"]:
                        distinct_sessions.add(rate_row["session_id"])
                    created_ms = rate_row["created"]
                    if isinstance(created_ms, (int, float)) and not isinstance(
                        created_ms, bool
                    ):
                        try:
                            distinct_utc_days.add(
                                datetime.fromtimestamp(
                                    created_ms / 1000.0, tz=timezone.utc
                                ).strftime("%Y-%m-%d")
                            )
                        except (OSError, OverflowError, ValueError):
                            pass

                    interaction = cls.parse_message_data(
                        rate_row["data"],
                        rate_row["session_id"] or "",
                        message_id=rate_row["id"],
                        time_created=rate_row["time_created"],
                        time_updated=rate_row["time_updated"],
                        message_type=rate_row["type"],
                    )
                    if interaction is not None:
                        total_cost += interaction.calculate_cost(
                            pricing_data, force_recalculate=force_recalculate
                        )

                    output_tok = rate_row["output_tokens"] or 0
                    completed_ms = rate_row["completed"]
                    finish = rate_row["finish_reason"]

                    if not created_ms or not completed_ms:
                        continue
                    duration_ms = completed_ms - created_ms
                    if duration_ms <= 0 or output_tok < 100:
                        continue
                    # Skip tool-call-only interactions
                    if finish == "tool-calls":
                        continue
                    rate = output_tok / (duration_ms / 1000)
                    interaction_rates.append(rate)

            for dcp_item in dcp_matches:
                tokens = tokens + dcp_item.tokens
                total_cost += dcp_item.calculate_cost(
                    pricing_data, force_recalculate=force_recalculate
                )
                if dcp_item.session_id:
                    distinct_sessions.add(dcp_item.session_id)
                if dcp_item.time_data is not None:
                    dcp_created = dcp_item.time_data.created
                    dcp_completed = (
                        dcp_item.time_data.completed
                        if dcp_item.time_data.completed is not None
                        else dcp_created
                    )
                    if dcp_created is not None:
                        if first_used_ms is None or dcp_created < first_used_ms:
                            first_used_ms = dcp_created
                        try:
                            distinct_utc_days.add(
                                datetime.fromtimestamp(
                                    dcp_created / 1000.0, tz=timezone.utc
                                ).strftime("%Y-%m-%d")
                            )
                        except (OSError, OverflowError, ValueError):
                            pass
                    if dcp_completed is not None:
                        if last_used_ms is None or dcp_completed > last_used_ms:
                            last_used_ms = dcp_completed
                    if (
                        dcp_created is not None
                        and dcp_completed is not None
                        and dcp_completed - dcp_created > 0
                        and dcp_item.tokens.output >= 100
                    ):
                        interaction_rates.append(
                            dcp_item.tokens.output
                            / ((dcp_completed - dcp_created) / 1000.0)
                        )

            first_used = None
            last_used = None
            if first_used_ms is not None:
                try:
                    first_used = datetime.fromtimestamp(first_used_ms / 1000)
                except (OSError, ValueError):
                    pass
            if last_used_ms is not None:
                try:
                    last_used = datetime.fromtimestamp(last_used_ms / 1000)
                except (OSError, ValueError):
                    pass

            if dcp_matches:
                total_sessions = len(distinct_sessions)
                total_days = len(distinct_utc_days)
            else:
                total_sessions = int(row["total_sessions"] or 0) if row else 0
                total_days = int(row["total_days"] or 0) if row else 0
            total_interactions = sql_interactions + len(dcp_matches)

            avg_cost_per_day = (
                total_cost / total_days if total_days > 0 else Decimal("0.0")
            )
            avg_cost_per_session = (
                total_cost / total_sessions if total_sessions > 0 else Decimal("0.0")
            )

            # Query 3: Tool usage stats
            tool_stats = []
            if sql_interactions > 0:
                if schema == "v2":
                    if cls._has_session_part_table(conn):
                        tool_cursor = conn.execute(
                            f"""
                            SELECT
                                tool_name,
                                COUNT(*) as total_calls,
                                SUM(CASE WHEN status = 'completed'
                                    THEN 1 ELSE 0 END) as success,
                                SUM(CASE WHEN status = 'error'
                                    THEN 1 ELSE 0 END) as failed
                            FROM (
                                SELECT
                                    COALESCE(json_extract(sp.data, '$.name'), json_extract(sp.data, '$.tool')) as tool_name,
                                    json_extract(sp.data, '$.state.status') as status
                                FROM session_part sp
                                JOIN session_message m
                                  ON sp.session_id = m.session_id
                                 AND sp.message_id = m.id
                                WHERE m.type = 'assistant'
                                  AND sp.type = 'tool'
                                  AND json_valid(sp.data) = 1
                                  AND json_valid(m.data) = 1
                                  AND CASE WHEN json_valid(sp.data) = 1
                                           THEN COALESCE(json_extract(sp.data, '$.name'), json_extract(sp.data, '$.tool'))
                                      END IS NOT NULL
                                  AND CASE WHEN json_valid(sp.data) = 1
                                           THEN json_extract(sp.data, '$.state.status')
                                      END IN ('completed', 'error')
                                  AND CASE WHEN json_valid(m.data) = 1 THEN {model_pred} ELSE 0 END
                                UNION ALL
                                SELECT
                                    COALESCE(json_extract(p.value, '$.name'), json_extract(p.value, '$.tool')) as tool_name,
                                    json_extract(p.value, '$.state.status') as status
                                FROM session_message m,
                                     json_each(CASE WHEN json_valid(m.data) = 1 AND json_type(m.data, '$.content') = 'array'
                                                    THEN json_extract(m.data, '$.content') ELSE '[]' END) p
                                WHERE m.type = 'assistant'
                                  AND json_valid(m.data) = 1
                                  AND NOT EXISTS (
                                      SELECT 1 FROM session_part sp0
                                      WHERE sp0.session_id = m.session_id
                                        AND sp0.message_id = m.id
                                  )
                                  AND json_valid(p.value) = 1
                                  AND json_extract(p.value, '$.type') = 'tool'
                                  AND COALESCE(json_extract(p.value, '$.name'), json_extract(p.value, '$.tool')) IS NOT NULL
                                  AND json_extract(p.value, '$.state.status') IN ('completed', 'error')
                                  AND CASE WHEN json_valid(m.data) = 1 THEN {model_pred} ELSE 0 END
                            )
                            GROUP BY tool_name
                            ORDER BY total_calls DESC
                            """,
                            model_params + model_params,
                        )
                    else:
                        tool_cursor = conn.execute(
                            f"""
                            SELECT
                                COALESCE(json_extract(p.value, '$.name'), json_extract(p.value, '$.tool')) as tool_name,
                                COUNT(*) as total_calls,
                                SUM(CASE WHEN json_extract(p.value, '$.state.status') = 'completed'
                                    THEN 1 ELSE 0 END) as success,
                                SUM(CASE WHEN json_extract(p.value, '$.state.status') = 'error'
                                    THEN 1 ELSE 0 END) as failed
                            FROM session_message m,
                                 json_each(CASE WHEN json_valid(m.data) = 1 AND json_type(m.data, '$.content') = 'array'
                                                THEN json_extract(m.data, '$.content') ELSE '[]' END) p
                            WHERE m.type = 'assistant'
                              AND json_valid(m.data) = 1
                              AND json_valid(p.value) = 1
                              AND json_extract(p.value, '$.type') = 'tool'
                              AND COALESCE(json_extract(p.value, '$.name'), json_extract(p.value, '$.tool')) IS NOT NULL
                              AND json_extract(p.value, '$.state.status') IN ('completed', 'error')
                              AND {model_pred}
                            GROUP BY tool_name
                            ORDER BY total_calls DESC
                            """,
                            model_params,
                        )
                else:
                    tool_cursor = conn.execute(
                        f"""
                        SELECT
                            COALESCE(json_extract(p.data, '$.tool'), json_extract(p.data, '$.name')) as tool_name,
                            COUNT(*) as total_calls,
                            SUM(CASE WHEN json_extract(p.data, '$.state.status') = 'completed'
                                THEN 1 ELSE 0 END) as success,
                            SUM(CASE WHEN json_extract(p.data, '$.state.status') = 'error'
                                THEN 1 ELSE 0 END) as failed
                        FROM part p
                        JOIN message m ON p.message_id = m.id
                        WHERE json_valid(p.data) = 1
                          AND json_valid(m.data) = 1
                          AND json_extract(p.data, '$.type') = 'tool'
                          AND COALESCE(json_extract(p.data, '$.tool'), json_extract(p.data, '$.name')) IS NOT NULL
                          AND json_extract(p.data, '$.state.status') IN ('completed', 'error')
                          AND {model_pred}
                        GROUP BY tool_name
                        ORDER BY total_calls DESC
                        """,
                        model_params,
                    )

                for tool_row in tool_cursor:
                    tool_stats.append(
                        ToolUsageStats(
                            tool_name=tool_row["tool_name"],
                            total_calls=tool_row["total_calls"],
                            success_count=tool_row["success"],
                            failure_count=tool_row["failed"],
                        )
                    )

            tool_summary = ToolUsageSummary(tool_stats=tool_stats)

            return ModelDetailStats(
                model_name=model_name,
                first_used=first_used,
                last_used=last_used,
                total_sessions=total_sessions,
                total_days_used=total_days,
                total_interactions=total_interactions,
                total_tokens=tokens,
                total_cost=total_cost,
                avg_cost_per_day=avg_cost_per_day,
                avg_cost_per_session=avg_cost_per_session,
                interaction_rates=interaction_rates,
                tool_stats=tool_stats,
                tool_summary=tool_summary,
            )
        finally:
            conn.close()

    @staticmethod
    def _input_agent(value: Any) -> Optional[str]:
        """Return a usable agent name without interpreting unsupported target shapes."""
        return value.strip() if isinstance(value, str) and value.strip() else None

    @staticmethod
    def _input_json(value: Any) -> Dict[str, Any]:
        """Decode an object row; invalid storage cannot yield a reliable count."""
        def reject_non_json_number(_: str) -> None:
            raise ValueError("non-JSON numeric constant")

        data = json.loads(value, parse_constant=reject_non_json_number)
        if not isinstance(data, dict):
            raise ValueError("input row is not a JSON object")
        return data

    @staticmethod
    def _input_is_synthetic(data: Dict[str, Any]) -> bool:
        metadata = data.get("metadata")
        return data.get("synthetic") is True or (
            isinstance(metadata, dict) and metadata.get("synthetic") is True
        )

    @staticmethod
    def _input_is_overflow_compaction(data: Dict[str, Any]) -> bool:
        nested = data.get("compaction")
        nested = nested if isinstance(nested, dict) else {}
        return data.get("type") in ("compaction", "compaction_continue") and (
            data.get("auto") is True or nested.get("auto") is True
        ) and (data.get("overflow") is True or nested.get("overflow") is True)

    @classmethod
    def _get_v1_input_targets(
        cls, conn: sqlite3.Connection, ids: List[str]
    ) -> List[Optional[str]]:
        placeholders = ",".join("?" for _ in ids)
        messages = conn.execute(
            f"SELECT id, session_id, time_created, data FROM message WHERE session_id IN ({placeholders})",
            ids,
        ).fetchall()
        parts = conn.execute(
            f"SELECT message_id, session_id, data FROM part WHERE session_id IN ({placeholders})",
            ids,
        ).fetchall()
        users: Dict[str, Tuple[str, Dict[str, Any]]] = {}
        all_messages = {}
        order = {}
        overflow_markers = set()
        for row in messages:
            data = cls._input_json(row["data"])
            if cls._input_is_overflow_compaction(data):
                overflow_markers.add(row["id"])
            if not row["id"] or row["id"] in all_messages:
                raise ValueError("invalid message identity")
            all_messages[row["id"]] = row["session_id"]
            order[row["id"]] = (row["time_created"], row["id"])
            if data.get("role") == "user":
                users[row["id"]] = (row["session_id"], data)

        substantive = set()
        compactions = set()
        for row in parts:
            data = cls._input_json(row["data"])
            if cls._input_is_overflow_compaction(data):
                overflow_markers.add(row["message_id"])
            message_id = row["message_id"]
            if all_messages.get(message_id) != row["session_id"]:
                raise ValueError("orphaned message part")
            if data.get("type") in ("compaction", "compaction_continue"):
                compactions.add(message_id)
            if message_id not in users or cls._input_is_synthetic(data) or data.get("ignored") is True:
                continue
            part_type = data.get("type")
            if part_type == "text":
                text = data.get("text")
                if text is not None and not isinstance(text, str):
                    raise ValueError("invalid input text")
                if isinstance(text, str) and text.strip():
                    substantive.add(message_id)
            elif part_type in ("file", "image", "agent"):
                substantive.add(message_id)

        countable = {
            message_id: (session_id, data)
            for message_id, (session_id, data) in users.items()
            if message_id in substantive and message_id not in compactions
            and not cls._input_is_synthetic(data)
            and data.get("type") not in ("compaction", "compaction_continue", "synthetic")
        }
        latest_by_session = {}
        for message_id, (session_id, _) in countable.items():
            latest_by_session[session_id] = max(
                latest_by_session.get(session_id, order[message_id]), order[message_id]
            )
        if any(
            marker in order
            and all_messages[marker] in latest_by_session
            and latest_by_session[all_messages[marker]] > order[marker]
            for marker in overflow_markers
        ):
            raise ValueError("overflow replay identity unavailable")
        return [cls._input_agent(data.get("agent")) for _, data in countable.values()]

    @classmethod
    def _get_v2_input_targets(
        cls, conn: sqlite3.Connection, ids: List[str], session_agents: Dict[str, Any],
        overflow_markers: set, known_compactions: set, migrated_sessions: set,
    ) -> List[Optional[str]]:
        placeholders = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT id, session_id, seq, type, data FROM session_message "
            f"WHERE session_id IN ({placeholders}) ORDER BY session_id, seq",
            ids,
        ).fetchall()
        targets: List[Optional[str]] = []
        current_session = None
        pending = None
        seen_overflow = False

        def finish(allow_fallback: bool = False) -> None:
            nonlocal pending
            if pending is None:
                return
            if pending["substantive"]:
                agents = pending["agents"]
                if not pending["ambiguous"] and len(agents) == 1:
                    target = next(iter(agents))
                elif (
                    allow_fallback and not pending["ambiguous"]
                    and not pending["closed"] and not pending["saw_assistant"]
                ):
                    target = cls._input_agent(
                        session_agents.get(current_session) if current_session is not None else None
                    )
                else:
                    target = None
                targets.append(target)
            pending = None

        for row in rows:
            sid = row["session_id"]
            if sid != current_session:
                finish(allow_fallback=True)
                current_session = sid
                seen_overflow = False
            data = cls._input_json(row["data"])
            msg_type = row["type"]
            if msg_type == "compaction" and (
                row["id"] in overflow_markers
                or (
                    sid in migrated_sessions and data.get("reason") == "auto"
                    and row["id"] not in known_compactions
                )
            ):
                seen_overflow = True
            if msg_type == "user":
                finish()
                text, files, agents, skills = (
                    data.get("text"), data.get("files"), data.get("agents"), data.get("skills")
                )
                if text is not None and not isinstance(text, str):
                    raise ValueError("invalid input text")
                if files is not None and not isinstance(files, list):
                    raise ValueError("invalid input files")
                if agents is not None and not isinstance(agents, list):
                    raise ValueError("invalid input agents")
                if skills is not None and not isinstance(skills, list):
                    raise ValueError("invalid input skills")
                if seen_overflow and ((text and text.strip()) or files or agents or skills) and not cls._input_is_synthetic(data):
                    raise ValueError("overflow replay identity unavailable")
                pending = {
                    "substantive": bool((text and text.strip()) or files or agents or skills)
                    and not cls._input_is_synthetic(data),
                    "agents": set(),
                    "ambiguous": False,
                    "closed": False,
                    "saw_assistant": False,
                }
            elif pending is not None:
                if msg_type == "idle":
                    pending["closed"] = True
                elif msg_type == "agent-switched" and not pending["closed"]:
                    pending["ambiguous"] = True
                elif msg_type in ("synthetic", "compaction") and not pending["closed"]:
                    if not pending["saw_assistant"]:
                        pending["ambiguous"] = True
                elif msg_type == "assistant" and not pending["closed"]:
                    pending["saw_assistant"] = True
                    agent = cls._input_agent(data.get("agent"))
                    if agent is None:
                        pending["ambiguous"] = True
                    else:
                        pending["agents"].add(agent)
        finish(allow_fallback=True)
        return targets

    @classmethod
    def get_workflow_input_counts(
        cls, workflow_id: str, db_path: Optional[Path] = None
    ) -> Optional[Dict[str, Any]]:
        """Count inputs for the selected workflow's root and direct children.

        Membership is resolved from the same read-only SQLite snapshot used for
        counting, so token-filtered hydrated sessions cannot omit input-only
        children and nested sessions cannot leak into this workflow's estimate.
        A child ID resolves through its parent; an orphan parent ID resolves to
        its persisted direct children. A missing database or empty orphan group
        is unavailable rather than a partial count.
        """
        if not isinstance(workflow_id, str) or not workflow_id:
            return None
        if db_path is None:
            db_path = cls.find_database_path()
        if not db_path:
            return None
        conn = None
        try:
            uri = Path(db_path).absolute().as_uri() + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=1)
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            schema = cls._detect_schema_version(conn)
            table = "session_v2" if schema == "v2" else "session"
            selected = conn.execute(
                f"SELECT id, parent_id FROM {table} WHERE id = ?", (workflow_id,)
            ).fetchone()
            root_id = (
                selected["parent_id"]
                if selected is not None and selected["parent_id"]
                else workflow_id
            )
            root = conn.execute(
                f"SELECT id FROM {table} WHERE id = ?", (root_id,)
            ).fetchone()
            children = conn.execute(
                f"SELECT id FROM {table} WHERE parent_id = ? ORDER BY time_created, id",
                (root_id,),
            ).fetchall()
            ids = ([root_id] if root is not None else []) + [
                row["id"] for row in children
            ]
            if not ids:
                return None
            return cls._get_input_counts_for_ids(conn, ids)
        except (sqlite3.Error, OSError, TypeError, ValueError):
            return None
        finally:
            if conn is not None:
                conn.close()

    @classmethod
    def _get_input_counts_for_ids(
        cls, conn: sqlite3.Connection, ids: List[str]
    ) -> Optional[Dict[str, Any]]:
        """Compute input counts for existing IDs on the caller's transaction."""
        schema = cls._detect_schema_version(conn)
        table = "session_v2" if schema == "v2" else "session"
        columns = "id, agent, version" if schema == "v2" else "id"
        has_status = False
        if schema == "v2":
            session_columns = {row["name"] for row in conn.execute("PRAGMA table_info(session_v2)")}
            has_status = {"time_busy", "time_idle"}.issubset(session_columns)
            if has_status:
                columns += ", time_busy, time_idle"
        placeholders = ",".join("?" for _ in ids)
        sessions = conn.execute(
            f"SELECT {columns} FROM {table} WHERE id IN ({placeholders})", ids
        ).fetchall()
        if {row["id"] for row in sessions} != set(ids):
            return None
        if schema == "v2":
            overflow_markers = set()
            known_compactions = set()
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='part'"
            ).fetchone():
                legacy_parts = conn.execute(
                    f"SELECT message_id, data FROM part WHERE session_id IN ({placeholders})", ids
                )
                for part in legacy_parts:
                    try:
                        legacy_data = cls._input_json(part["data"])
                    except (TypeError, ValueError):
                        continue
                    if legacy_data.get("type") in ("compaction", "compaction_continue"):
                        known_compactions.add(part["message_id"])
                    if cls._input_is_overflow_compaction(legacy_data):
                        overflow_markers.add(part["message_id"])
            agents = {
                row["id"]: row["agent"]
                for row in sessions
                if has_status
                and isinstance(row["time_busy"], int)
                and (row["time_idle"] is None or (
                    isinstance(row["time_idle"], int)
                    and row["time_busy"] > row["time_idle"]
                ))
            }
            migrated_sessions = {
                row["id"] for row in sessions
                if isinstance(row["version"], str) and row["version"].startswith("1.")
            }
            targets = cls._get_v2_input_targets(
                conn, ids, agents, overflow_markers, known_compactions, migrated_sessions
            )
        else:
            targets = cls._get_v1_input_targets(conn, ids)
        by_agent: Dict[str, int] = {}
        unattributed = 0
        for target in targets:
            if target is None:
                unattributed += 1
            else:
                by_agent[target] = by_agent.get(target, 0) + 1
        return {"by_agent": by_agent, "unattributed": unattributed, "total": len(targets)}

    @classmethod
    def get_input_counts(
        cls, session_ids: Sequence[str], db_path: Optional[Path] = None
    ) -> Optional[Dict[str, Any]]:
        """Count retained substantive user inputs independently of execution outcomes.

        Returns by-agent, unattributed and total counts, or None for unavailable or
        corrupt storage. V1 uses the user's agent; V2 approximates from following
        assistants within the same user interval, refusing conflicting evidence.
        The current session agent is used only for the last, still-open input with
        no assistant, switch, synthetic input or compaction after it, and only
        when persisted busy/idle timestamps indicate an active execution. Migration
        can erase historical targets and replay identity, so counts are approximate
        and such inputs may remain unattributed or indistinguishable from replays.
        When a substantive user message follows a V1 auto-overflow marker, its
        unmarked replay cannot reliably be distinguished from an independent input.
        Migrated V1 auto-compactions with lost source provenance are treated the
        same way, since the V2 projection does not preserve the overflow flag.

        Pending inbox rows are omitted: inbox schemas and projection lifecycles vary,
        so reliable cross-version identification/deduplication is not established.
        A read-only connection and one transaction give each call a consistent
        snapshot; calls share no mutable state and may be made concurrently.
        """
        if not session_ids:
            return {"by_agent": {}, "unattributed": 0, "total": 0}
        if any(not isinstance(sid, str) or not sid for sid in session_ids):
            return None
        ids = list(dict.fromkeys(session_ids))
        if db_path is None:
            db_path = cls.find_database_path()
        if not db_path:
            return None
        conn = None
        try:
            uri = Path(db_path).absolute().as_uri() + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=1)
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            return cls._get_input_counts_for_ids(conn, ids)
        except (sqlite3.Error, OSError, TypeError, ValueError):
            return None
        finally:
            if conn is not None:
                conn.close()

    @classmethod
    def _get_completed_turn_counts_v2(
        cls, conn: sqlite3.Connection, ids: List[str]
    ) -> Optional[Dict[str, int]]:
        """Count validated completed user turns for OpenCode v2 (session_v2 + session_message).

        In v2, turns are ordered by `seq` per session and terminated by `type = 'idle'`
        rows with `outcome` ('succeeded', 'interrupted', 'failed', 'stopped').
        Real user prompts have `type = 'user'`; synthetic continuations and compaction
        summaries have distinct top-level types ('synthetic', 'compaction').
        """
        placeholders = ",".join("?" for _ in ids)
        existing_sessions = conn.execute(
            f"SELECT id FROM session_v2 WHERE id IN ({placeholders})", ids
        ).fetchall()
        if {row["id"] for row in existing_sessions} != set(ids):
            return None

        rows = conn.execute(
            f"""
            SELECT id, session_id, seq, type,
                   json_valid(data) AS valid_json,
                   CASE WHEN json_valid(data) THEN json_type(data, '$') END AS root_type,
                   CASE WHEN json_valid(data) THEN json_extract(data, '$.outcome') END AS outcome,
                   CASE WHEN json_valid(data) THEN json_type(data, '$.outcome') END AS outcome_type,
                   CASE WHEN json_valid(data) THEN json_extract(data, '$.finish') END AS finish,
                   CASE WHEN json_valid(data) THEN json_type(data, '$.finish') END AS finish_type,
                   CASE WHEN json_valid(data) THEN json_extract(data, '$.agent') END AS agent,
                   CASE WHEN json_valid(data) THEN json_type(data, '$.agent') END AS agent_type,
                   CASE WHEN json_valid(data) THEN json_type(data, '$.error') END AS error_type,
                   CASE WHEN json_valid(data) THEN json_extract(data, '$.error') END AS error_value,
                   CASE WHEN json_valid(data) THEN json_type(data, '$.text') END AS text_type,
                   CASE WHEN json_valid(data) THEN length(json_extract(data, '$.text')) END AS text_length,
                   CASE WHEN json_valid(data) THEN json_type(data, '$.files') END AS files_type,
                   CASE WHEN json_valid(data) AND json_type(data, '$.files') = 'array'
                        THEN json_array_length(json_extract(data, '$.files')) END AS files_length,
                   CASE WHEN json_valid(data) THEN json_type(data, '$.content') END AS content_type
            FROM session_message
            WHERE session_id IN ({placeholders})
            ORDER BY session_id, seq ASC
            """,
            ids,
        ).fetchall()

        valid_types = {
            "user",
            "assistant",
            "synthetic",
            "system",
            "skill",
            "shell",
            "compaction",
            "agent-switched",
            "model-switched",
            "location-switched",
            "reverted",
            "idle",
        }
        seen_ids = set()
        rows_by_session: Dict[str, List[sqlite3.Row]] = {sid: [] for sid in ids}
        for row in rows:
            if not row["id"] or row["id"] in seen_ids:
                return None
            seen_ids.add(row["id"])
            if not row["valid_json"] or row["root_type"] != "object":
                return None
            if not isinstance(row["seq"], int) or row["type"] not in valid_types:
                return None
            msg_type = row["type"]
            if msg_type == "user":
                has_text_field = row["text_type"] == "text"
                has_files = row["files_type"] == "array" and (row["files_length"] or 0) > 0
                if not has_text_field and not has_files:
                    return None
            elif msg_type == "assistant":
                if row["agent_type"] != "text" or not row["agent"]:
                    return None
                if row["finish_type"] not in (None, "text", "null"):
                    return None
                if row["content_type"] not in ("array", None, "null"):
                    return None
            elif msg_type == "idle":
                if row["outcome_type"] != "text" or row["outcome"] not in {
                    "succeeded",
                    "interrupted",
                    "failed",
                    "stopped",
                }:
                    return None
            rows_by_session[row["session_id"]].append(row)

        def _evaluate_segment(
            current_segment: List[sqlite3.Row],
            idle_row: Optional[sqlite3.Row],
            counts_acc: Dict[str, int],
        ) -> bool:
            if idle_row is not None:
                if idle_row["outcome"] != "succeeded":
                    return True
                if (
                    idle_row["error_type"] not in (None, "null")
                    and idle_row["error_value"] is not None
                ):
                    return True

            raw_user_rows = [r for r in current_segment if r["type"] == "user"]
            user_rows = [
                r
                for r in raw_user_rows
                if (r["text_type"] == "text" and (r["text_length"] or 0) > 0)
                or (r["files_type"] == "array" and (r["files_length"] or 0) > 0)
            ]
            assistant_rows = [r for r in current_segment if r["type"] == "assistant"]
            if raw_user_rows and not user_rows:
                return idle_row is None
            if not user_rows:
                return True

            if not assistant_rows:
                return idle_row is None

            terminal_assistants = [
                r
                for r in assistant_rows
                if not (
                    r["error_type"] not in (None, "null")
                    and r["error_value"] is not None
                )
                and r["finish_type"] == "text"
                and bool(r["finish"])
                and r["finish"] not in ("tool-calls", "unknown", "error")
            ]
            if len(user_rows) > 1:
                return False

            user_id = user_rows[0]["id"]
            user_index = next(
                index for index, row in enumerate(current_segment)
                if row["id"] == user_id
            )
            if any(row["type"] == "assistant" for row in current_segment[:user_index]):
                return False

            if len(terminal_assistants) > 1:
                terminal_agents = {r["agent"] for r in terminal_assistants}
                if len(terminal_agents) != 1:
                    return False

                # Synthetic inputs can continue the same V2 execution before idle;
                # require one between each completed assistant before collapsing.
                terminal_ids = {r["id"] for r in terminal_assistants}
                terminal_indexes = [
                    index
                    for index, row in enumerate(current_segment)
                    if row["id"] in terminal_ids
                ]
                for left, right in zip(terminal_indexes, terminal_indexes[1:]):
                    separators = [
                        row
                        for row in current_segment[left + 1 : right]
                        if row["type"] == "synthetic"
                    ]
                    if not separators or any(
                        row["text_type"] != "text" for row in separators
                    ):
                        return False

            last_asst = assistant_rows[-1]
            if (
                last_asst["error_type"] not in (None, "null")
                and last_asst["error_value"] is not None
            ):
                return True

            finish = last_asst["finish"]
            if last_asst["finish_type"] != "text" or not finish or finish in (
                "tool-calls",
                "unknown",
                "error",
            ):
                return idle_row is None

            agent = last_asst["agent"]
            counts_acc[agent] = counts_acc.get(agent, 0) + 1
            return True

        counts: Dict[str, int] = {}
        for sid in ids:
            session_rows = rows_by_session[sid]
            segment: List[sqlite3.Row] = []
            seen_idle = False
            for row in session_rows:
                msg_type = row["type"]
                if msg_type == "idle":
                    seen_idle = True
                    if not _evaluate_segment(segment, row, counts):
                        return None
                    segment = []
                    continue

                if not seen_idle:
                    starts_new_unidled_turn = (
                        msg_type in ("user", "compaction")
                        and any(r["type"] in ("user", "assistant") for r in segment)
                    ) or (
                        msg_type == "synthetic"
                        and (
                            any(
                                r["type"] == "assistant" and r["finish"] != "tool-calls"
                                for r in segment
                            )
                            or any(
                                r["type"] == "user"
                                and not (
                                    (r["text_type"] == "text" and (r["text_length"] or 0) > 0)
                                    or (
                                        r["files_type"] == "array"
                                        and (r["files_length"] or 0) > 0
                                    )
                                )
                                for r in segment
                            )
                        )
                    )
                    if starts_new_unidled_turn:
                        if not _evaluate_segment(segment, None, counts):
                            return None
                        segment = [row]
                        continue

                segment.append(row)

            if not seen_idle and segment:
                if not _evaluate_segment(segment, None, counts):
                    return None

        return counts

    @classmethod
    def get_completed_turn_counts(
        cls, session_ids: Sequence[str], db_path: Optional[Path] = None
    ) -> Optional[Dict[str, int]]:
        """Count validated completed user turns by the triggering user's agent.

        Supports both OpenCode v1 (session/message/part) and v2
        (session_v2/session_message with seq + type='idle').
        """
        if not session_ids:
            return {}
        ids = list(dict.fromkeys(session_ids))
        if any(not isinstance(session_id, str) or not session_id for session_id in ids):
            return None

        if db_path is None:
            db_path = cls.find_database_path()
        if not db_path or not db_path.exists():
            return None

        placeholders = ",".join("?" for _ in ids)
        conn = cls._get_connection(db_path)
        try:
            if cls._detect_schema_version(conn) == "v2":
                return cls._get_completed_turn_counts_v2(conn, ids)

            existing_sessions = conn.execute(
                f"SELECT id FROM session WHERE id IN ({placeholders})", ids
            ).fetchall()
            if {row["id"] for row in existing_sessions} != set(ids):
                return None
            # CASE guards ensure malformed JSON never reaches json_extract.
            messages = conn.execute(
                f"""
                SELECT id, session_id,
                       CASE WHEN json_valid(data) THEN json_type(data, '$') END AS root_type,
                       CASE WHEN json_valid(data) THEN json_extract(data, '$.role') END AS role,
                       CASE WHEN json_valid(data) THEN json_type(data, '$.role') END AS role_type,
                       CASE WHEN json_valid(data) THEN json_extract(data, '$.parentID') END AS parent_id,
                       CASE WHEN json_valid(data) THEN json_type(data, '$.parentID') END AS parent_type,
                       CASE WHEN json_valid(data) THEN json_extract(data, '$.finish') END AS finish,
                       CASE WHEN json_valid(data) THEN json_type(data, '$.finish') END AS finish_type,
                       CASE WHEN json_valid(data) THEN json_extract(data, '$.agent') END AS agent,
                       CASE WHEN json_valid(data) THEN json_type(data, '$.agent') END AS agent_type,
                       CASE WHEN json_valid(data) THEN json_type(data, '$.error') END AS error_type,
                       CASE WHEN json_valid(data) THEN json_extract(data, '$.error') END AS error_value,
                       CASE WHEN json_valid(data) THEN json_extract(data, '$.type') END AS message_type,
                       CASE WHEN json_valid(data) THEN json_extract(data, '$.auto') END AS auto_flag,
                       CASE WHEN json_valid(data) THEN json_extract(data, '$.overflow') END AS overflow_flag,
                       CASE WHEN json_valid(data) THEN json_extract(data, '$.compaction.auto') END AS compact_auto,
                       CASE WHEN json_valid(data) THEN json_extract(data, '$.compaction.overflow') END AS compact_overflow,
                       json_valid(data) AS valid_json
                FROM message WHERE session_id IN ({placeholders})
                """,
                ids,
            ).fetchall()
            parts = conn.execute(
                f"""
                SELECT id, message_id, session_id,
                       CASE WHEN json_valid(data) THEN json_type(data, '$') END AS root_type,
                       CASE WHEN json_valid(data) THEN json_extract(data, '$.type') END AS part_type,
                       CASE WHEN json_valid(data) THEN json_type(data, '$.type') END AS part_type_type,
                       CASE WHEN json_valid(data) THEN json_type(data, '$.text') END AS text_type,
                       CASE WHEN json_valid(data) THEN length(json_extract(data, '$.text')) END AS text_length,
                       CASE WHEN json_valid(data) THEN json_extract(data, '$.synthetic') END AS synthetic,
                       CASE WHEN json_valid(data) THEN json_type(data, '$.synthetic') END AS synthetic_type,
                       CASE WHEN json_valid(data) THEN json_extract(data, '$.text.synthetic') END AS text_synthetic,
                       CASE WHEN json_valid(data) THEN json_type(data, '$.text.synthetic') END AS text_synthetic_type,
                       CASE WHEN json_valid(data) THEN json_extract(data, '$.metadata.synthetic') END AS metadata_synthetic,
                       CASE WHEN json_valid(data) THEN json_type(data, '$.metadata.synthetic') END AS metadata_synthetic_type,
                       CASE WHEN json_valid(data) THEN json_extract(data, '$.metadata.providerExecuted') END AS provider_executed,
                       CASE WHEN json_valid(data) THEN json_type(data, '$.metadata.providerExecuted') END AS provider_executed_type,
                       CASE WHEN json_valid(data) THEN json_extract(data, '$.state.status') END AS status,
                       CASE WHEN json_valid(data) THEN json_type(data, '$.state.status') END AS status_type,
                       CASE WHEN json_valid(data) THEN json_extract(data, '$.state.metadata.interrupted') END AS interrupted,
                       CASE WHEN json_valid(data) THEN json_type(data, '$.state.metadata.interrupted') END AS interrupted_type,
                       CASE WHEN json_valid(data) THEN json_extract(data, '$.auto') END AS auto_flag,
                       CASE WHEN json_valid(data) THEN json_extract(data, '$.overflow') END AS overflow_flag,
                       CASE WHEN json_valid(data) THEN json_extract(data, '$.compaction.auto') END AS compact_auto,
                       CASE WHEN json_valid(data) THEN json_extract(data, '$.compaction.overflow') END AS compact_overflow,
                       json_valid(data) AS valid_json
                FROM part WHERE session_id IN ({placeholders})
                """,
                ids,
            ).fetchall()

            if any(not row["valid_json"] or row["root_type"] != "object" for row in messages):
                return None
            if any(not row["valid_json"] or row["root_type"] != "object" for row in parts):
                return None

            message_by_id: Dict[str, Any] = {}
            messages_by_session: Dict[str, List[Any]] = {sid: [] for sid in ids}
            for row in messages:
                if not row["id"] or row["id"] in message_by_id:
                    return None
                if row["role_type"] != "text" or row["role"] not in ("user", "assistant"):
                    return None
                message_by_id[row["id"]] = row
                messages_by_session[row["session_id"]].append(row)
                is_compaction = row["message_type"] in ("compaction", "compaction_continue")
                auto = row["auto_flag"] == 1 or row["compact_auto"] == 1
                overflow = row["overflow_flag"] == 1 or row["compact_overflow"] == 1
                if is_compaction:
                    for flag_name, flag_value in (
                        ("auto", row["auto_flag"]),
                        ("overflow", row["overflow_flag"]),
                        ("compaction.auto", row["compact_auto"]),
                        ("compaction.overflow", row["compact_overflow"]),
                    ):
                        if flag_value is not None and flag_value not in (0, 1):
                            return None
                if is_compaction and auto and overflow:
                    return None
                if row["role"] == "user":
                    if row["agent_type"] != "text" or not row["agent"]:
                        return None
                    if not isinstance(row["agent"], str):
                        return None
                else:
                    if row["parent_type"] != "text" or not row["parent_id"]:
                        return None

            for row in messages:
                if row["role"] == "assistant":
                    parent = message_by_id.get(row["parent_id"])
                    if (
                        parent is None
                        or parent["session_id"] != row["session_id"]
                        or parent["role"] != "user"
                    ):
                        return None

            parts_by_message: Dict[str, List[Any]] = {}
            for part in parts:
                if not part["message_id"] or part["message_id"] not in message_by_id:
                    return None
                if message_by_id[part["message_id"]]["session_id"] != part["session_id"]:
                    return None
                if part["part_type_type"] != "text" or not isinstance(part["part_type"], str):
                    return None
                for type_column in (
                    "synthetic_type", "text_synthetic_type", "metadata_synthetic_type"
                ):
                    if part[type_column] not in (None, "true", "false", "null"):
                        return None
                if part["part_type"] == "text" and part["text_type"] not in (
                    "text", "null", None
                ):
                    return None
                parts_by_message.setdefault(part["message_id"], []).append(part)
                if part["part_type"] in ("compaction", "compaction_continue"):
                    auto = part["auto_flag"] == 1 or part["compact_auto"] == 1
                    overflow = part["overflow_flag"] == 1 or part["compact_overflow"] == 1
                    for flag_value in (
                        part["auto_flag"], part["overflow_flag"],
                        part["compact_auto"], part["compact_overflow"],
                    ):
                        if flag_value is not None and flag_value not in (0, 1):
                            return None
                    if auto and overflow:
                        return None

            # Part states are checked before counting, so unknown tool-state
            # variants fail closed instead of being treated as completed.
            tool_parts_by_message: Dict[str, List[Any]] = {}
            for part in parts:
                if part["part_type"] != "tool":
                    if message_by_id[part["message_id"]]["role"] == "user" and part["part_type"] not in {
                        "text", "file", "image", "compaction", "compaction_continue"
                    }:
                        return None
                    continue
                if part["status_type"] != "text" or part["status"] not in {
                    "completed", "error", "running", "pending"
                }:
                    return None
                if part["provider_executed_type"] not in (None, "true", "false"):
                    return None
                if part["interrupted_type"] not in (None, "true", "false"):
                    return None
                tool_parts_by_message.setdefault(part["message_id"], []).append(part)

            # A non-synthetic non-empty text part is the only positive evidence
            # accepted here for an ordinary user-originated prompt.
            user_is_countable: Dict[str, bool] = {}
            for row in messages:
                if row["role"] != "user":
                    continue
                user_parts = parts_by_message.get(row["id"], [])
                if not user_parts:
                    return None
                compaction_only = all(
                    part["part_type"] in ("compaction", "compaction_continue")
                    for part in user_parts
                )
                text_parts = [part for part in user_parts if part["part_type"] == "text"]
                nonempty_text = [part for part in text_parts if (part["text_length"] or 0) > 0]
                for part in nonempty_text:
                    flags = [
                        part["synthetic"], part["text_synthetic"], part["metadata_synthetic"]
                    ]
                    known_flags = [flag for flag in flags if flag is not None]
                    if any(flag not in (0, 1) for flag in known_flags):
                        return None
                    if len(set(known_flags)) > 1:
                        return None
                synthetic_only = bool(nonempty_text) and all(
                    any(
                        flag == 1
                        for flag in (
                            part["synthetic"], part["text_synthetic"],
                            part["metadata_synthetic"],
                        )
                    )
                    for part in nonempty_text
                )
                has_ordinary_text = any(
                    not any(
                        flag == 1
                        for flag in (
                            part["synthetic"], part["text_synthetic"],
                            part["metadata_synthetic"],
                        )
                    )
                    for part in nonempty_text
                )
                if not compaction_only and not synthetic_only and not has_ordinary_text:
                    return None
                user_is_countable[row["id"]] = not compaction_only and not synthetic_only

            candidates_by_parent: Dict[str, List[Any]] = {}
            for row in messages:
                if row["role"] != "assistant":
                    continue
                finish = row["finish"]
                if row["finish_type"] not in (None, "text", "null"):
                    return None
                plausible_complete = bool(finish) and finish not in ("tool-calls", "unknown")
                if not plausible_complete:
                    continue
                parent_id = row["parent_id"]
                parent = message_by_id.get(parent_id)
                if parent is None or parent["session_id"] != row["session_id"] or parent["role"] != "user":
                    return None
                if row["finish_type"] != "text":
                    return None
                if row["error_type"] not in (None, "null") and row["error_value"] is not None:
                    continue
                disqualifying_tool = any(
                    part["provider_executed"] != 1
                    and not (
                        part["status"] == "error"
                        and part["interrupted"] == 1
                    )
                    for part in tool_parts_by_message.get(row["id"], [])
                )
                if not disqualifying_tool and user_is_countable[parent_id]:
                    candidates_by_parent.setdefault(parent_id, []).append(row)

            counts: Dict[str, int] = {}
            for user_id, candidates in candidates_by_parent.items():
                if len(candidates) != 1:
                    return None
                agent = message_by_id[user_id]["agent"]
                counts[agent] = counts.get(agent, 0) + 1
            return counts
        except (sqlite3.Error, TypeError, ValueError):
            return None
        finally:
            conn.close()


_ORIG_SQLITE_PROCESSOR_METHODS: Dict[str, Any] = {
    name: getattr(getattr(SQLiteProcessor, name), "__func__", getattr(SQLiteProcessor, name))
    for name in (
        "load_session_data",
        "load_session_messages",
        "get_completed_turn_counts",
        "get_input_counts",
        "get_workflow_input_counts",
        "load_tool_usage_for_sessions",
        "load_tool_usage_by_model_for_sessions",
    )
    if hasattr(SQLiteProcessor, name)
}
