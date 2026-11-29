"""File utility functions for OpenCode Monitor."""

import json
import math
import os
import re
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Dict, List, Optional, Any, Generator, Set, Tuple
from datetime import datetime

from ..models.session import SessionData, InteractionFile, TokenUsage, TimeData


CostRecord = Tuple[str, Optional[str], int, int, int, int, int, Optional[str]]


@dataclass(frozen=True)
class SessionMetadata:
    """Lightweight session fields needed for workflow discovery and picking.

    Invariants & Threading:
        - Immutable frozen dataclass safe for concurrent reads across threads.
        - Never retains raw interaction payloads (messages, parts, or paths).
        - ``start_time``/``end_time`` are local datetimes converted from source
          millisecond timestamps; ``last_activity_ts`` is a filesystem mtime in
          Unix seconds (zero when it cannot be read).
        - Scalar picker summary fields default to ``None``/empty so lightweight
          test stubs without summary data remain valid and render ``"-"``.
    """

    session_id: str
    session_path: Path
    agent: Optional[str]
    project_name: str
    start_time: Optional[datetime]
    end_time: Optional[datetime]
    display_title: str
    last_activity_ts: float
    interaction_count: Optional[int] = None
    total_tokens: Optional[int] = None
    latest_turn_model_id: Optional[str] = None
    latest_turn_provider_id: Optional[str] = None
    latest_prompt_tokens: Optional[int] = None
    latest_model_id: Optional[str] = None
    latest_model_ts: float = 0.0
    stored_cost_total: Decimal = Decimal("0")
    cost_records: Tuple[CostRecord, ...] = ()

    def calculate_cost(self, pricing_data: Dict[str, Any]) -> Decimal:
        """Compute exact session total cost from scalar discovery summaries.

        Invariants & Error Behavior:
            - Matches ``SessionData.calculate_total_cost(pricing_data)`` without
              hydrating ``InteractionFile`` payloads.
            - Pure read-only calculation; missing pricing entries resolve to ``0``.
        """
        total = self.stored_cost_total
        for (
            model_id,
            provider_id,
            tok_in,
            tok_out,
            tok_cw,
            tok_cr,
            tok_reas,
            stored_cost,
        ) in self.cost_records:
            total += FileProcessor.calculate_interaction_cost(
                pricing_data,
                model_id=model_id,
                provider_id=provider_id,
                input_tokens=tok_in,
                output_tokens=tok_out,
                cache_write=tok_cw,
                cache_read=tok_cr,
                reasoning=tok_reas,
                stored_cost=stored_cost,
            )
        return total


@dataclass
class SessionMetadataCache:
    """Mutable lightweight metadata and directory mtimes for live refreshes.

    The cache belongs to its caller and has no internal synchronization; do
    not share it across concurrent refreshes. Directory mtimes are nanoseconds.
    """

    entries: Dict[str, SessionMetadata]
    dir_mtimes_ns: Dict[str, int]
    known_dir_ids: Optional[Set[str]] = None


class FileProcessor:
    """Handles file processing and session discovery."""

    @staticmethod
    def find_session_directories(base_path: str) -> List[Path]:
        """Find all session directories in the base path.

        Args:
            base_path: Path to search for session directories

        Returns:
            List of session directory paths sorted by modification time (newest first)
        """
        base_dir = Path(base_path)
        if not base_dir.exists():
            return []

        # Find all directories that start with 'ses_'
        session_dirs = [
            d for d in base_dir.iterdir()
            if d.is_dir() and d.name.startswith('ses_')
        ]

        # Sort by modification time (most recent first)
        session_dirs.sort(key=lambda x: x.stat().st_mtime, reverse=True)
        return session_dirs

    @staticmethod
    def find_json_files(directory: Path) -> List[Path]:
        """Find all JSON files in a directory.

        Args:
            directory: Directory to search

        Returns:
            List of JSON file paths sorted by modification time (newest first)
        """
        if not directory.exists() or not directory.is_dir():
            return []

        json_files = list(directory.glob("*.json"))
        json_files.sort(key=lambda x: x.stat().st_mtime, reverse=True)
        return json_files

    @staticmethod
    def load_json_file(file_path: Path) -> Optional[Dict[str, Any]]:
        """Load and parse a JSON file.

        Args:
            file_path: Path to JSON file

        Returns:
            Parsed JSON data or None if failed
        """
        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except (json.JSONDecodeError, FileNotFoundError, PermissionError, UnicodeDecodeError):
            return None

    @staticmethod
    def _extract_model_name(model_id: str) -> str:
        """Extract model name from fully qualified model ID.
        
        Args:
            model_id: Full model ID (e.g., 'qwen/qwen3-coder' or 'claude-sonnet-4-20250514')
            
        Returns:
            Extracted model name (normalized for pricing lookup)
        """
        if '/' in model_id:
            return model_id.lower()
        return FileProcessor._normalize_model_name(model_id)

    @staticmethod
    def _normalize_model_name(model_id: str) -> str:
        """Normalize model name for flexible pricing lookup.
        
        Handles various model ID formats:
        - Strips date suffixes (e.g., -20250514, -20251101)
        - Normalizes version separators (-X-Y to -X.Y)
        - Converts to lowercase
        
        Args:
            model_id: Raw model ID from OpenCode
            
        Returns:
            Normalized model name for pricing lookup
        """
        model_id = model_id.lower()
        
        # Strip date suffixes like -20250514, -20251101, -20241001, etc.
        model_id = re.sub(r'-\d{8}$', '', model_id)
        
        # Normalize version separators: -X-Y to -X.Y
        # E.g., claude-opus-4-5 -> claude-opus-4.5
        # Be careful not to create double dots or mess up existing dots
        model_id = re.sub(r'-(\d+)-(\d+)(?![.\d])', r'-\1.\2', model_id)
        
        # Handle special cases for known model families
        
        # Claude family: claude-opus-4-5 -> claude-opus-4.5, claude-sonnet-4-5 -> claude-sonnet-4.5
        model_id = re.sub(r'claude-(opus|sonnet|haiku|fable)-(\d+)-(\d+)', r'claude-\1-\2.\3', model_id)
        
        # Gemini family: gemini-3-pro -> gemini-3-pro (keep as is)
        # GPT family: gpt-5-1 -> gpt-5.1, gpt-5-2 -> gpt-5.2
        model_id = re.sub(r'gpt-(\d+)-(\d+)', r'gpt-\1.\2', model_id)
        
        # Kimi family: kimi-k-2 -> kimi-k2 (remove middle dash)
        model_id = re.sub(r'kimi-k-(\d+)', r'kimi-k\1', model_id)
        
        return model_id

    @staticmethod
    def lookup_same_provider_pricing(
        pricing_data: Dict[str, Any], model_id: str, provider_id: Optional[str] = None
    ) -> Optional[Any]:
        """Lookup pricing strictly within the same explicit provider (no bare or cross-provider fallback).

        Matches:
          1. ``provider_id/model_id`` exact match
          2. ``provider_id/normalize(model_id)`` match
          3. Case-insensitive or normalized-alias match on keys prefixed with ``provider_id/``

        Args:
            pricing_data: Dictionary of model pricing information
            model_id: Raw or provider-prefixed model ID
            provider_id: Explicit provider ID (or inferred from ``provider/model`` prefix)

        Returns:
            Matched pricing object for the same provider, or None
        """
        if not pricing_data:
            return None

        raw_model = (model_id or "unknown").strip().lower()
        provider = (provider_id or "").strip().lower() or None

        if "/" in raw_model:
            embedded_provider, _, remainder = raw_model.partition("/")
            if not provider:
                provider = embedded_provider or None
                raw_model = remainder
            elif provider == embedded_provider:
                raw_model = remainder

        if not provider or not raw_model:
            return None

        normalized = FileProcessor._normalize_model_name(raw_model)

        # Step 1: exact provider/raw_model
        exact_key = f"{provider}/{raw_model}"
        if exact_key in pricing_data:
            return pricing_data[exact_key]

        # Step 2: provider/normalize(raw_model)
        norm_key = f"{provider}/{normalized}"
        if norm_key in pricing_data:
            return pricing_data[norm_key]

        # Step 3: same-provider normalized/case-insensitive alias scan
        for key, value in pricing_data.items():
            if not isinstance(key, str) or "/" not in key:
                continue
            key_provider, key_model = key.split("/", 1)
            if key_provider.lower() != provider:
                continue
            key_model_lower = key_model.lower()
            if (
                key_model_lower == raw_model
                or key_model_lower == normalized
                or FileProcessor._normalize_model_name(key_model_lower) == normalized
            ):
                return value

        return None

    @staticmethod
    def lookup_pricing(
        pricing_data: Dict[str, Any], model_id: str, provider_id: Optional[str] = None
    ) -> Optional[Any]:
        """Lookup pricing with provider-aware, backward-compatible fallback chain.

        Lookup chain (stops at first match):
          1. provider_id/model_id            - exact provider+model match
          2. provider_id/normalize(model_id) - provider + normalized model
          3. model_id                         - bare exact (backward compat)
          4. normalize(model_id)             - bare normalized (backward compat)
          5. scan */model_id or */normalize  - any provider, model-only match

        Args:
            pricing_data: Dictionary of model pricing information
            model_id: Raw or normalized model id
            provider_id: Optional provider id

        Returns:
            Matched pricing object or None
        """
        if not pricing_data:
            return None

        raw_model = (model_id or "unknown").lower()
        normalized = FileProcessor._normalize_model_name(raw_model)
        provider = (provider_id or "").lower() or None

        # Steps 1 & 2: same-provider exact / normalized match
        same_provider_match = FileProcessor.lookup_same_provider_pricing(
            pricing_data, model_id=raw_model, provider_id=provider
        )
        if same_provider_match is not None:
            return same_provider_match

        bare_raw = raw_model.split("/", 1)[1] if "/" in raw_model else raw_model
        bare_normalized = FileProcessor._normalize_model_name(bare_raw)

        # Step 3: bare model_id exact match (backward compat / old models.json)
        if raw_model in pricing_data:
            return pricing_data[raw_model]
        if bare_raw in pricing_data:
            return pricing_data[bare_raw]

        # Step 4: bare normalized exact match (backward compat)
        if normalized in pricing_data:
            return pricing_data[normalized]
        if bare_normalized in pricing_data:
            return pricing_data[bare_normalized]

        # Step 5: scan all keys for */model_id or */normalized
        for key, value in pricing_data.items():
            if not isinstance(key, str):
                continue
            if '/' in key:
                _, key_model = key.split('/', 1)
                key_model_lower = key_model.lower()
                if (
                    key_model_lower == bare_raw
                    or key_model_lower == bare_normalized
                    or FileProcessor._normalize_model_name(key_model_lower) == bare_normalized
                ):
                    return value
            else:
                key_lower = key.lower()
                # Existing prefix-scan for -extended variant matching
                if key_lower.replace('-extended', '') == bare_normalized or \
                   bare_normalized.replace('-extended', '') == key_lower:
                    return value

        return None

    @staticmethod
    def split_provider_model(display_model: str) -> tuple[str, str]:
        """Split 'provider/model' into (provider, model). Bare model -> ('', model)."""
        if '/' in display_model:
            provider, _, model = display_model.partition('/')
            return provider, model
        return "", display_model

    @staticmethod
    def compact_model_id(
        model_id: Optional[str], provider_id: Optional[str] = None
    ) -> Optional[str]:
        """Return compact bare model identifier without provider prefix, or ``None``.

        Invariants & Error Behavior:
            - Strips ``provider_id/`` and any nested ``provider/`` prefix.
            - Treats ``None``, empty strings, and ``"unknown"`` as absent (``None``).
            - Pure read-only string normalization; never raises on arbitrary input.
        """
        if not isinstance(model_id, str):
            return None
        candidate = model_id.strip()
        if not candidate or candidate.lower() == "unknown":
            return None
        if isinstance(provider_id, str) and provider_id.strip():
            prefix = f"{provider_id.strip().lower()}/"
            if candidate.lower().startswith(prefix):
                candidate = candidate[len(prefix) :].strip()
        if "/" in candidate:
            candidate = candidate.rsplit("/", 1)[-1].strip()
        if not candidate or candidate.lower() == "unknown":
            return None
        return candidate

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

    @staticmethod
    def calculate_interaction_cost(
        pricing_data: Dict[str, Any],
        *,
        model_id: str,
        provider_id: Optional[str] = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_write: int = 0,
        cache_read: int = 0,
        reasoning: int = 0,
        stored_cost: Any = None,
        force_recalculate: bool = False,
    ) -> Decimal:
        """Compute exact cost for one assistant interaction from scalar fields.

        Invariants & Error Behavior:
            - Preserves ``InteractionFile.calculate_cost`` semantics: uses valid
              positive ``stored_cost`` (with ``github-copilot`` ``cache_write`` fee
              recovery when ``stored_cost`` matches the non-write subtotal within
              ``1e-9``), falling back to ``pricing.resolve_rates(prompt_tokens)``
              with ``output_tokens + reasoning`` billed at the output rate.
            - Pure read-only ``Decimal`` calculation; invalid ``stored_cost`` values
              and unlisted models fall back cleanly without raising.
        """
        if not force_recalculate and stored_cost is not None and not isinstance(stored_cost, bool):
            try:
                stored_dec = Decimal(str(stored_cost))
            except (InvalidOperation, ValueError, TypeError, ArithmeticError):
                stored_dec = None

            if stored_dec is not None and stored_dec.is_finite() and stored_dec > Decimal("0"):
                is_copilot = (
                    provider_id.strip().lower() == "github-copilot"
                    if (provider_id is not None and provider_id.strip())
                    else (model_id or "").strip().lower().startswith("github-copilot/")
                )
                if is_copilot and cache_write > 0 and pricing_data:
                    same_provider_pricing = FileProcessor.lookup_same_provider_pricing(
                        pricing_data,
                        model_id=model_id,
                        provider_id="github-copilot",
                    )
                    if same_provider_pricing is not None:
                        million = Decimal("1000000")
                        context_tokens = input_tokens + cache_read + cache_write
                        input_rate, output_rate, write_rate, read_rate = (
                            InteractionFile._resolve_pricing_rates(
                                same_provider_pricing, context_tokens
                            )
                        )
                        if write_rate > Decimal("0"):
                            subtotal_without_write = (
                                Decimal(input_tokens) * input_rate
                                + Decimal(output_tokens + reasoning) * output_rate
                                + Decimal(cache_read) * read_rate
                            ) / million
                            if abs(stored_dec - subtotal_without_write) <= Decimal("1e-9"):
                                return (
                                    stored_dec
                                    + (Decimal(cache_write) * write_rate) / million
                                )
                return stored_dec

        pricing = FileProcessor.lookup_pricing(
            pricing_data,
            model_id=model_id,
            provider_id=provider_id,
        )
        if pricing is None:
            return Decimal("0.0")

        million = Decimal("1000000")
        context_tokens = input_tokens + cache_read + cache_write
        input_rate, output_rate, cache_write_rate, cache_read_rate = (
            InteractionFile._resolve_pricing_rates(pricing, context_tokens)
        )
        return (
            Decimal(input_tokens) * input_rate
            + Decimal(output_tokens + reasoning) * output_rate
            + Decimal(cache_write) * cache_write_rate
            + Decimal(cache_read) * cache_read_rate
        ) / million

    @staticmethod
    def extract_project_name(path_str: str) -> str:
        """Extract project name from a file path.
        
        Args:
            path_str: Full path string (e.g., '/Users/shelli/Documents/apps/ocmonitor')
            
        Returns:
            Project name (last directory in path) or 'Unknown' if empty
        """
        if not path_str:
            return "Unknown"
        
        path = Path(path_str)
        return path.name if path.name else "Unknown"

    @staticmethod
    def get_opencode_storage_path() -> Optional[Path]:
        """Get the OpenCode storage path.
        
        Returns:
            Path to OpenCode storage directory or None if not found
        """
        # Try to get from configuration first
        try:
            from ..config import config_manager
            storage_path = Path(config_manager.config.paths.opencode_storage_dir)
            if storage_path.exists():
                return storage_path
        except ImportError:
            pass
        
        # Standard OpenCode storage location as fallback
        home = Path.home()
        storage_path = home / ".local" / "share" / "opencode" / "storage"
        
        if storage_path.exists():
            return storage_path
        
        return None

    @staticmethod
    def find_session_title(session_id: str) -> Optional[str]:
        """Find and load session title from OpenCode storage.
        
        Args:
            session_id: Session ID to search for
            
        Returns:
            Session title or None if not found
        """
        storage_path = FileProcessor.get_opencode_storage_path()
        if not storage_path:
            return None
        
        session_storage = storage_path / "session"
        if not session_storage.exists():
            return None
        
        # Search through all project directories (including global)
        for project_dir in session_storage.iterdir():
            if not project_dir.is_dir():
                continue

            session_file = project_dir / f"{session_id}.json"
            if session_file.exists():
                session_data = FileProcessor.load_json_file(session_file)
                if session_data and "title" in session_data:
                    return session_data["title"]

        return None

    @staticmethod
    def parse_interaction_file(file_path: Path, session_id: str) -> Optional[InteractionFile]:
        """Parse a single interaction JSON file.

        Args:
            file_path: Path to the interaction file
            session_id: ID of the session this file belongs to

        Returns:
            InteractionFile object or None if parsing failed
        """
        data = FileProcessor.load_json_file(file_path)
        if not data:
            return None

        try:
            # Extract basic information
            nested_model = data.get('model') if isinstance(data.get('model'), dict) else {}
            model_id = (
                data.get('modelID')
                or nested_model.get('modelID')
                or nested_model.get('id')
                or 'unknown'
            )
            raw_provider = data.get('providerID') or nested_model.get('providerID') or ''
            provider_id = str(raw_provider).lower() or None

            # Handle fully qualified model names
            model_id = FileProcessor._extract_model_name(model_id)

            # Extract token usage
            tokens_data = data.get('tokens', {})
            cache_data = tokens_data.get('cache', {})

            tokens = TokenUsage(
                input=max(0, tokens_data.get('input', 0) or 0),
                output=max(0, tokens_data.get('output', 0) or 0),
                cache_write=max(0, cache_data.get('write', 0) or 0),
                cache_read=max(0, cache_data.get('read', 0) or 0),
                reasoning=max(0, tokens_data.get('reasoning', 0) or 0),
            )

            # Extract time data
            time_data = None
            if 'time' in data:
                time_info = data['time']
                time_data = TimeData(
                    created=time_info.get('created'),
                    completed=time_info.get('completed')
                )

            # Extract project path data
            project_path = None
            if 'path' in data:
                path_info = data['path']
                # Use 'cwd' as the project path, fallback to 'root' if needed
                project_path = path_info.get('cwd') or path_info.get('root')

            # Extract agent type (e.g., 'explore', 'plan', 'build')
            agent = data.get('agent')

            # Extract finish reason (e.g., 'stop', 'tool-calls')
            finish_reason = data.get('finish')

            return InteractionFile(
                file_path=file_path,
                session_id=session_id,
                model_id=model_id,
                provider_id=provider_id,
                tokens=tokens,
                time_data=time_data,
                project_path=project_path,
                agent=agent,
                finish_reason=finish_reason,
                raw_data=data
            )

        except (KeyError, ValueError, TypeError):
            return None

    @staticmethod
    def load_session_data(session_path: Path) -> Optional[SessionData]:
        """Load complete session data from a session directory.

        Args:
            session_path: Path to session directory

        Returns:
            SessionData object or None if loading failed
        """
        if not session_path.exists() or not session_path.is_dir():
            return None

        session_id = session_path.name
        json_files = FileProcessor.find_json_files(session_path)

        if not json_files:
            return None

        interaction_files = []
        for json_file in json_files:
            interaction = FileProcessor.parse_interaction_file(json_file, session_id)
            if interaction:
                # Filter out interactions with zero token usage
                if interaction.tokens.total > 0:
                    interaction_files.append(interaction)

        if not interaction_files:
            return None

        # Load session title from OpenCode storage
        session_title = FileProcessor.find_session_title(session_id)

        # Get agent type from first interaction file (sorted by time)
        sorted_files = sorted(
            interaction_files,
            key=lambda f: f.time_data.created if f.time_data and f.time_data.created else 0
        )
        session_agent = sorted_files[0].agent if sorted_files else None

        return SessionData(
            session_id=session_id,
            session_path=session_path,
            files=interaction_files,
            session_title=session_title,
            agent=session_agent
        )

    @staticmethod
    def discover_session_metadata(
        base_path: str, limit: Optional[int] = None
    ) -> List[SessionMetadata]:
        """Discover recent sessions using only grouping and picker metadata.

        ``limit`` applies to the newest session-directory candidates before
        parsing, matching ``load_all_sessions`` selection semantics. Each JSON
        payload is parsed transiently; only session ID/path, agent, project,
        start/end times, display title, and latest interaction mtime are kept.
        Source timestamps are milliseconds; ``last_activity_ts`` is a file
        mtime in Unix seconds. Malformed/unreadable files are skipped, and
        sessions with no valid non-zero-token interactions are omitted.
        """
        session_dirs = FileProcessor.find_session_directories(base_path)
        if limit:
            session_dirs = session_dirs[:limit]

        return [
            metadata for session_dir in session_dirs
            if (metadata := FileProcessor._discover_session_directory_metadata(session_dir)) is not None
        ]

    @staticmethod
    def _discover_session_directory_metadata(session_dir: Path) -> Optional[SessionMetadata]:
        """Extract grouping and picker summary metadata from one session directory without retaining payloads."""
        json_files = FileProcessor.find_json_files(session_dir)
        interactions = []
        total_visible_tokens = 0
        stored_cost_total = Decimal("0")
        cost_records: List[CostRecord] = []

        for json_file in json_files:
            data = FileProcessor.load_json_file(json_file)
            if not isinstance(data, dict) or not data:
                continue
            try:
                tokens = data.get("tokens") or {}
                if not isinstance(tokens, dict):
                    continue
                cache = tokens.get("cache") or {}
                if not isinstance(cache, dict):
                    cache = {}

                tok_in = FileProcessor._coerce_nonneg_int(tokens.get("input", 0))
                tok_out = FileProcessor._coerce_nonneg_int(tokens.get("output", 0))
                tok_cw = FileProcessor._coerce_nonneg_int(cache.get("write", 0))
                tok_cr = FileProcessor._coerce_nonneg_int(cache.get("read", 0))
                tok_reas = FileProcessor._coerce_nonneg_int(tokens.get("reasoning", 0))
                visible_tokens = tok_in + tok_out + tok_cw + tok_cr
                if visible_tokens <= 0:
                    continue

                time_info = data.get("time") or {}
                path_info = data.get("path") or {}
                created = time_info.get("created") if isinstance(time_info, dict) else None
                completed = time_info.get("completed") if isinstance(time_info, dict) else None
                created_ms = (
                    int(created)
                    if isinstance(created, (int, float)) and not isinstance(created, bool)
                    else None
                )
                completed_ms = (
                    int(completed)
                    if isinstance(completed, (int, float)) and not isinstance(completed, bool)
                    else None
                )
                created_time = (
                    datetime.fromtimestamp(created_ms / 1000)
                    if created_ms is not None and created_ms > 0
                    else None
                )
                completed_time = (
                    datetime.fromtimestamp(completed_ms / 1000)
                    if completed_ms is not None and completed_ms > 0
                    else None
                )
                project_path = (
                    (path_info.get("cwd") or path_info.get("root"))
                    if isinstance(path_info, dict)
                    else None
                )

                raw_nested = data.get("model")
                nested_model = raw_nested if isinstance(raw_nested, dict) else {}
                raw_model_val = (
                    data.get("modelID")
                    or nested_model.get("modelID")
                    or nested_model.get("id")
                    or "unknown"
                )
                model_id = (
                    FileProcessor._extract_model_name(str(raw_model_val))
                    if isinstance(raw_model_val, str) and raw_model_val.strip()
                    else "unknown"
                )
                raw_provider = data.get("providerID") or nested_model.get("providerID") or ""
                provider_id = (
                    str(raw_provider).strip().lower() or None
                    if isinstance(raw_provider, str)
                    else None
                )

                try:
                    file_mtime = json_file.stat().st_mtime
                except OSError:
                    file_mtime = 0.0

                raw_cost = data.get("cost")
                stored_dec: Optional[Decimal] = None
                if raw_cost is not None and not isinstance(raw_cost, bool):
                    try:
                        candidate_dec = Decimal(str(raw_cost))
                        if candidate_dec.is_finite() and candidate_dec > Decimal("0"):
                            stored_dec = candidate_dec
                    except (InvalidOperation, ValueError, TypeError, ArithmeticError):
                        stored_dec = None

                is_copilot = (
                    provider_id == "github-copilot"
                    if provider_id
                    else model_id.startswith("github-copilot/")
                )
                if stored_dec is not None and not (is_copilot and tok_cw > 0):
                    stored_cost_total += stored_dec
                else:
                    cost_records.append(
                        (
                            model_id,
                            provider_id,
                            tok_in,
                            tok_out,
                            tok_cw,
                            tok_cr,
                            tok_reas,
                            str(stored_dec) if stored_dec is not None else None,
                        )
                    )

                total_visible_tokens += visible_tokens
                primary_ms = (
                    created_ms
                    if created_ms is not None and created_ms > 0
                    else (
                        completed_ms
                        if completed_ms is not None and completed_ms > 0
                        else int(file_mtime * 1000)
                    )
                )
                secondary_ms = (
                    completed_ms
                    if completed_ms is not None and completed_ms > 0
                    else primary_ms
                )
                prompt_tokens = tok_in + tok_cr + tok_cw
                interactions.append(
                    (
                        file_mtime,
                        data.get("agent"),
                        project_path,
                        created_time,
                        completed_time,
                        (primary_ms, secondary_ms, file_mtime, json_file.name),
                        model_id,
                        provider_id,
                        prompt_tokens,
                    )
                )
            except (AttributeError, TypeError, ValueError, OverflowError, OSError):
                continue

        if not interactions:
            return None

        first = min(interactions, key=lambda row: row[3] or datetime.min)
        projects = [row[2] for row in interactions if row[2]]
        project_path = Counter(projects).most_common(1)[0][0] if projects else None
        last_activity_ts = max(row[0] for row in interactions)
        start_times = [row[3] for row in interactions if row[3] is not None]
        end_times = [row[4] for row in interactions if row[4] is not None]

        latest_turn = max(interactions, key=lambda row: row[5])
        known_model_turns = [
            row
            for row in interactions
            if FileProcessor.compact_model_id(row[6], row[7]) is not None
        ]
        latest_known_turn = (
            max(known_model_turns, key=lambda row: row[5])
            if known_model_turns
            else None
        )
        latest_compact_model = (
            FileProcessor.compact_model_id(latest_known_turn[6], latest_known_turn[7])
            if latest_known_turn is not None
            else None
        )
        latest_model_ts = (
            latest_known_turn[5][0] / 1000.0
            if latest_known_turn is not None
            else 0.0
        )

        ctx_model_turn = (
            latest_known_turn if latest_known_turn is not None else latest_turn
        )

        return SessionMetadata(
            session_id=session_dir.name,
            session_path=session_dir,
            agent=first[1],
            project_name=Path(project_path).name if project_path else "Unknown",
            start_time=min(start_times) if start_times else None,
            end_time=max(end_times) if end_times else None,
            display_title=FileProcessor.find_session_title(session_dir.name) or session_dir.name,
            last_activity_ts=last_activity_ts,
            interaction_count=len(interactions),
            total_tokens=total_visible_tokens,
            latest_turn_model_id=ctx_model_turn[6],
            latest_turn_provider_id=ctx_model_turn[7],
            latest_prompt_tokens=latest_turn[8],
            latest_model_id=latest_compact_model,
            latest_model_ts=latest_model_ts,
            stored_cost_total=stored_cost_total,
            cost_records=tuple(cost_records),
        )

    @staticmethod
    def refresh_session_metadata(
        base_path: str,
        existing_cache: Optional[SessionMetadataCache],
        limit: Optional[int] = None,
    ) -> SessionMetadataCache:
        """Refresh candidate metadata by statting directories and parsing changed ones.

        The newest ``limit`` directories are candidates on each call; directories
        already present in the cache are also checked and retained, preserving the
        original candidate window and any selected parent metadata. Removed
        directories are discarded. Directory mtimes cannot detect edits to JSON
        files in place when the containing directory mtime is unchanged. This
        mutates and returns the caller-owned, unsynchronized cache; directories
        that cannot be statted are skipped, and changed directories without valid
        metadata are removed from its entries.
        """
        cache = existing_cache or SessionMetadataCache(entries={}, dir_mtimes_ns={})
        base_dir = Path(base_path)
        current_dirs = {}
        try:
            for path in base_dir.iterdir():
                try:
                    if not path.name.startswith("ses_") or not path.is_dir():
                        continue
                    try:
                        current_dirs[path.name] = (path, path.stat().st_mtime_ns)
                    except OSError:
                        continue
                except OSError:
                    continue
        except OSError:
            pass

        ordered = sorted(current_dirs.values(), key=lambda item: item[1], reverse=True)
        candidate_ids = {path.name for path, _ in (ordered[:limit] if limit else ordered)}
        current_ids = set(current_dirs)
        newly_seen_ids = current_ids - cache.known_dir_ids if cache.known_dir_ids is not None else set()
        refresh_ids = candidate_ids | (set(cache.entries) & current_ids) | newly_seen_ids
        cache.entries = {key: value for key, value in cache.entries.items() if key in current_dirs}
        cache.dir_mtimes_ns = {key: value for key, value in cache.dir_mtimes_ns.items() if key in current_dirs}

        for session_id in refresh_ids:
            session_dir, mtime_ns = current_dirs[session_id]
            if cache.dir_mtimes_ns.get(session_id) != mtime_ns:
                metadata = FileProcessor._discover_session_directory_metadata(session_dir)
                if metadata is None:
                    cache.entries.pop(session_id, None)
                else:
                    cache.entries[session_id] = metadata
                cache.dir_mtimes_ns[session_id] = mtime_ns

        cache.known_dir_ids = current_ids
        return cache

    @staticmethod
    def list_session_directory_ids(base_path: str) -> Set[str]:
        """List session directory names only, without reading interaction JSON."""
        base_dir = Path(base_path)
        session_ids = set()
        try:
            for path in base_dir.iterdir():
                try:
                    if path.name.startswith("ses_") and path.is_dir():
                        session_ids.add(path.name)
                except OSError:
                    continue
        except OSError:
            pass
        return session_ids

    @staticmethod
    def load_sessions_by_id(base_path: str, session_ids: List[str]) -> List[SessionData]:
        """Hydrate only the requested session directories after picker selection.

        Missing IDs and sessions that fail normal loading are skipped. The
        returned ``SessionData`` records use the existing full loader. Duplicate
        IDs are loaded once, in first-requested order; this performs no shared
        caching and returns an empty list when no requested session can load.
        """
        base_dir = Path(base_path)
        sessions = []
        for session_id in dict.fromkeys(session_ids):
            session_path = base_dir / session_id
            if not session_id.startswith("ses_") or session_path.parent != base_dir:
                continue
            session = FileProcessor.load_session_data(session_path)
            if session is not None:
                sessions.append(session)
        return sessions

    @staticmethod
    def get_most_recent_session(base_path: str) -> Optional[SessionData]:
        """Get the most recently modified session.

        Args:
            base_path: Path to search for sessions

        Returns:
            Most recent SessionData or None if no sessions found
        """
        session_dirs = FileProcessor.find_session_directories(base_path)
        if not session_dirs:
            return None

        return FileProcessor.load_session_data(session_dirs[0])

    @staticmethod
    def get_most_recent_file(session_path: Path) -> Optional[InteractionFile]:
        """Get the most recently modified file in a session.

        Args:
            session_path: Path to session directory

        Returns:
            Most recent InteractionFile or None if no files found
        """
        json_files = FileProcessor.find_json_files(session_path)
        if not json_files:
            return None

        session_id = session_path.name
        return FileProcessor.parse_interaction_file(json_files[0], session_id)

    @staticmethod
    def load_all_sessions(base_path: str, limit: Optional[int] = None) -> List[SessionData]:
        """Load all sessions from the base path.

        Args:
            base_path: Path to search for sessions
            limit: Maximum number of sessions to load (None for all)

        Returns:
            List of SessionData objects
        """
        session_dirs = FileProcessor.find_session_directories(base_path)

        if limit:
            session_dirs = session_dirs[:limit]

        sessions = []
        for session_dir in session_dirs:
            session_data = FileProcessor.load_session_data(session_dir)
            if session_data:
                sessions.append(session_data)

        return sessions

    @staticmethod
    def session_generator(base_path: str) -> Generator[SessionData, None, None]:
        """Generator that yields sessions one by one (memory efficient).

        Args:
            base_path: Path to search for sessions

        Yields:
            SessionData objects
        """
        session_dirs = FileProcessor.find_session_directories(base_path)

        for session_dir in session_dirs:
            session_data = FileProcessor.load_session_data(session_dir)
            if session_data:
                yield session_data

    @staticmethod
    def validate_session_structure(session_path: Path) -> bool:
        """Validate that a directory contains valid session structure.

        Args:
            session_path: Path to potential session directory

        Returns:
            True if valid session structure, False otherwise
        """
        if not session_path.exists() or not session_path.is_dir():
            return False

        if not session_path.name.startswith('ses_'):
            return False

        json_files = FileProcessor.find_json_files(session_path)
        if not json_files:
            return False

        # Check if at least one file has valid structure
        for json_file in json_files[:3]:  # Check first 3 files
            data = FileProcessor.load_json_file(json_file)
            if data and ('tokens' in data or 'modelID' in data):
                return True

        return False

    @staticmethod
    def get_session_stats(session_path: Path) -> Dict[str, Any]:
        """Get basic statistics about a session without loading all data.

        Args:
            session_path: Path to session directory

        Returns:
            Dictionary with basic session statistics
        """
        if not FileProcessor.validate_session_structure(session_path):
            return {}

        json_files = FileProcessor.find_json_files(session_path)

        stats = {
            'session_id': session_path.name,
            'file_count': len(json_files),
            'first_file': None,
            'last_file': None,
            'total_size_bytes': 0
        }

        if json_files:
            stats['first_file'] = json_files[-1].name  # Oldest file
            stats['last_file'] = json_files[0].name    # Newest file

            # Calculate total size
            for json_file in json_files:
                try:
                    stats['total_size_bytes'] += json_file.stat().st_size
                except OSError:
                    pass

        return stats
