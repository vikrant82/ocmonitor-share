"""Behavior-focused tests for DCP side-LLM (Luna) JSONL ledger ingestion and display."""

import io
import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from rich.console import Console

from ocmonitor.config import ModelPricing, PathsConfig
from ocmonitor.models.tool_usage import ModelToolUsage, ToolUsageStats
from ocmonitor.services.live_monitor import LiveMonitor
from ocmonitor.services.metrics_server import OCMonitorCollector
from ocmonitor.services.report_generator import ReportGenerator
from ocmonitor.services.session_analyzer import SessionAnalyzer
from ocmonitor.ui.dashboard import DashboardUI
from ocmonitor.ui.theme import get_theme
from ocmonitor.utils.sqlite_utils import SQLiteProcessor


def _make_pricing() -> dict:
    return {
        "github-copilot/claude-sonnet-4.5": ModelPricing(
            input=Decimal("3.0"),
            output=Decimal("15.0"),
            cacheWrite=Decimal("3.75"),
            cacheRead=Decimal("0.30"),
            contextWindow=200_000,
            sessionQuota=Decimal("10.0"),
        ),
        "github-copilot/gpt-6-luna": ModelPricing(
            input=Decimal("0.10"),
            output=Decimal("0.50"),
            cacheWrite=Decimal("0.125"),
            cacheRead=Decimal("0.01"),
            contextWindow=1_050_000,
            sessionQuota=Decimal("5.0"),
        ),
        "openai/gpt-5.4": ModelPricing(
            input=Decimal("2.50"),
            output=Decimal("10.0"),
            cacheWrite=Decimal("0.0"),
            cacheRead=Decimal("0.25"),
            contextWindow=400_000,
            sessionQuota=Decimal("10.0"),
        ),
    }


def _create_v2_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE project (
                id TEXT PRIMARY KEY,
                worktree TEXT NOT NULL,
                name TEXT
            );
            CREATE TABLE session_v2 (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                parent_id TEXT,
                title TEXT NOT NULL,
                directory TEXT NOT NULL,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL
            );
            CREATE TABLE session_message (
                id TEXT NOT NULL UNIQUE,
                session_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                type TEXT NOT NULL,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL,
                data TEXT NOT NULL,
                PRIMARY KEY (session_id, seq)
            );
            """
        )
        conn.execute(
            "INSERT INTO project (id, worktree, name) VALUES (?, ?, ?)",
            ("proj_1", "/workspace/demo", "demo"),
        )
        conn.commit()
    finally:
        conn.close()


def _insert_session(
    db_path: Path,
    session_id: str,
    *,
    title: str = "Main Workflow",
    parent_id: str | None = None,
    directory: str = "/workspace/demo",
    created_ms: int = 1_794_979_400_000,
    updated_ms: int = 1_794_979_600_000,
) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            INSERT INTO session_v2 (id, project_id, parent_id, title, directory, time_created, time_updated)
            VALUES (?, 'proj_1', ?, ?, ?, ?, ?)
            """,
            (session_id, parent_id, title, directory, created_ms, updated_ms),
        )
        conn.commit()
    finally:
        conn.close()


def _insert_user_message(
    db_path: Path,
    *,
    msg_id: str,
    session_id: str,
    seq: int,
    created_ms: int,
    text: str,
) -> None:
    payload = {
        "role": "user",
        "content": [{"type": "text", "text": text}],
        "time": {"created": created_ms},
    }
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            INSERT INTO session_message (id, session_id, seq, type, time_created, time_updated, data)
            VALUES (?, ?, ?, 'user', ?, ?, ?)
            """,
            (msg_id, session_id, seq, created_ms, created_ms, json.dumps(payload)),
        )
        conn.commit()
    finally:
        conn.close()


def _insert_assistant_message(
    db_path: Path,
    *,
    msg_id: str,
    session_id: str,
    seq: int,
    created_ms: int,
    completed_ms: int,
    agent: str = "build",
    provider_id: str = "github-copilot",
    model_id: str = "claude-sonnet-4.5",
    input_tokens: int = 10_000,
    output_tokens: int = 500,
    reasoning_tokens: int = 0,
    cache_read: int = 70_000,
    cache_write: int = 5_000,
    cost: float | None = None,
    text: str | None = None,
    tools: list[tuple[str, str]] | None = None,
) -> None:
    content = []
    if text:
        content.append({"type": "text", "text": text})
    for idx, (tool_name, status) in enumerate(tools or ()):
        content.append(
            {
                "type": "tool",
                "id": f"call_{msg_id}_{idx}",
                "name": tool_name,
                "state": {"status": status},
            }
        )
    payload: dict = {
        "role": "assistant",
        "agent": agent,
        "model": {"providerID": provider_id, "id": model_id},
        "tokens": {
            "input": input_tokens,
            "output": output_tokens,
            "reasoning": reasoning_tokens,
            "cache": {"read": cache_read, "write": cache_write},
        },
        "time": {"created": created_ms, "completed": completed_ms},
        "path": {"cwd": "/workspace/demo"},
        "content": content,
    }
    if cost is not None:
        payload["cost"] = cost

    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            INSERT INTO session_message (id, session_id, seq, type, time_created, time_updated, data)
            VALUES (?, ?, ?, 'assistant', ?, ?, ?)
            """,
            (msg_id, session_id, seq, created_ms, completed_ms, json.dumps(payload)),
        )
        conn.commit()
    finally:
        conn.close()


def _write_jsonl(path: Path, lines: list[str | dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = [
        line if isinstance(line, str) else json.dumps(line) for line in lines
    ]
    path.write_text("\n".join(serialized) + "\n", encoding="utf-8")


def _render_plain(renderable, *, width: int = 160, height: int = 55) -> str:
    buf = io.StringIO()
    console = Console(
        file=buf,
        theme=get_theme("dark"),
        force_terminal=False,
        width=width,
        height=height,
    )
    console.print(renderable)
    return buf.getvalue()


class TestDCPSideCallIngestionAndCache:
    """Ledger parsing, rotation deduplication, and stat+inode cache invalidation."""

    def test_loads_interleaves_and_rotates_dcp_side_calls_with_exact_wire_contract(
        self, tmp_path
    ):
        db_path = tmp_path / "opencode.db"
        _create_v2_db(db_path)
        _insert_session(db_path, "ses_main")
        _insert_assistant_message(
            db_path,
            msg_id="m_1",
            session_id="ses_main",
            seq=1,
            created_ms=1_794_979_450_000,
            completed_ms=1_794_979_455_000,
            agent="build_oc_v2",
            input_tokens=5_000,
            output_tokens=200,
            cache_read=20_000,
            cache_write=0,
        )

        dcp_dir = tmp_path / "storage" / "plugin" / "dcp"
        rotated_call = {
            "v": 1,
            "id": "dcp_side_1794979420000_0",
            "at": 1_794_979_410_000,
            "latencyMs": 10_000,
            "sessionID": "ses_main",
            "purpose": "topics",
            "providerID": "GitHub-Copilot",
            "modelID": "github-copilot/gpt-6-luna",
            "inputTokens": 4_000,
            "outputTokens": 300,
            "reasoningTokens": 50,
            "cacheRead": 1_000,
            "cacheWrite": 0,
            "estimated": True,
        }
        active_call = {
            "v": 1,
            "id": "dcp_side_1794979548349_1",
            "at": 1_794_979_496_951,
            "completedAt": 1_794_979_548_349,
            "latencyMs": 51_398,
            "sessionID": "ses_main",
            "agent": "build_oc_v2",
            "purpose": "compress",
            "label": "DCP Delegated Compress",
            "providerID": "github-copilot",
            "modelID": "gpt-6-luna",
            "variant": "medium",
            "inputTokens": 12_450,
            "outputTokens": 1_001,
            "reasoningTokens": 0,
            "cacheRead": 0,
            "cacheWrite": 0,
            "cost": 0.0017455,
            "estimated": False,
        }

        _write_jsonl(
            dcp_dir / "side-calls-v1.jsonl.1",
            [
                rotated_call,
                active_call,  # Duplicate across .jsonl and .jsonl.1 must deduplicate
                "{truncated-json",
                {"v": 2, "id": "bad_ver", "at": 1_794_979_500_000, "sessionID": "ses_main", "inputTokens": 100},
                {"v": 1, "id": "other_ses", "at": 1_794_979_500_000, "sessionID": "ses_other", "inputTokens": 100},
            ],
        )
        active_file = dcp_dir / "side-calls-v1.jsonl"
        _write_jsonl(active_file, [active_call])

        pricing = _make_pricing()
        sessions = SQLiteProcessor.load_all_sessions(db_path)
        assert len(sessions) == 1
        session = sessions[0]
        assert session.agent == "build_oc_v2"

        files = session.files
        assert [f.agent for f in files] == ["dcp", "build_oc_v2", "dcp"]

        first_dcp, _, second_dcp = files
        assert first_dcp.provider_id == "github-copilot"
        assert first_dcp.model_id == "gpt-6-luna"
        assert first_dcp.time_data.created == 1_794_979_410_000
        assert first_dcp.time_data.completed == 1_794_979_420_000
        assert first_dcp.tokens.reasoning == 50
        assert first_dcp.raw_data["assistant"] == "[dcp topics] (main, est)"
        # Fallback pricing for first_dcp (no stored cost):
        # 4000*0.10/1M + (300+50)*0.50/1M + 1000*0.01/1M = 0.0004 + 0.000175 + 0.00001 = 0.000585
        assert first_dcp.calculate_cost(pricing) == Decimal("0.000585")

        assert second_dcp.file_path == Path(
            f"{db_path}#dcp:dcp_side_1794979548349_1:1794979496951"
        )
        assert second_dcp.raw_data["role"] == "assistant"
        assert second_dcp.raw_data["assistant"] == "[dcp compress] (build_oc_v2)"
        assert second_dcp.calculate_cost(pricing) == Decimal("0.0017455")
        # Force recalculate: 12450*0.10/1M + 1001*0.50/1M = 0.001245 + 0.0005005 = 0.0017455
        assert second_dcp.calculate_cost(pricing, force_recalculate=True) == Decimal(
            "0.0017455"
        )

        # Atomic file replacement with identical byte length & mtime_ns (inode changes) refreshes cache
        orig_stat = active_file.stat()
        replacement_call = dict(active_call)
        replacement_call["purpose"] = "handbook"  # Same 8-char length as "compress"
        tmp_replacement = dcp_dir / "side-calls-v1.jsonl.tmp"
        _write_jsonl(tmp_replacement, [replacement_call])
        assert tmp_replacement.stat().st_size == orig_stat.st_size
        os.utime(tmp_replacement, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
        tmp_replacement.replace(active_file)
        (dcp_dir / "side-calls-v1.jsonl.1").unlink()

        refreshed = SQLiteProcessor.load_all_sessions(db_path)[0]
        assert [f.raw_data.get("assistant") for f in refreshed.files if f.agent == "dcp"] == [
            "[dcp handbook] (build_oc_v2)"
        ]

        # Removing active ledger evicts cache cleanly
        active_file.unlink()
        after_unlink = SQLiteProcessor.load_all_sessions(db_path)[0]
        assert [f.agent for f in after_unlink.files] == ["build_oc_v2"]

    def test_skips_zero_token_dcp_calls_and_preserves_parent_prompt_for_keepalive_fallback(
        self, tmp_path
    ):
        db_path = tmp_path / "opencode.db"
        _create_v2_db(db_path)
        _insert_session(db_path, "ses_isolation")
        # Build turn has 1,000 + 40,000 + 10,000 = 51,000 prompt tokens at t=1000
        _insert_assistant_message(
            db_path,
            msg_id="m_build",
            session_id="ses_isolation",
            seq=1,
            created_ms=1_794_979_401_000,
            completed_ms=1_794_979_402_000,
            agent="build",
            input_tokens=1_000,
            output_tokens=250,
            cache_read=40_000,
            cache_write=10_000,
        )

        dcp_dir = tmp_path / "storage" / "plugin" / "dcp"
        _write_jsonl(
            dcp_dir / "side-calls-v1.jsonl",
            [
                # Zero-token DCP call at t=1500 must be skipped (never inherits 51,000)
                {
                    "v": 1,
                    "id": "dcp_zero",
                    "at": 1_794_979_401_500,
                    "completedAt": 1_794_979_401_600,
                    "latencyMs": 100,
                    "sessionID": "ses_isolation",
                    "agent": "build",
                    "purpose": "compress",
                    "providerID": "github-copilot",
                    "modelID": "gpt-6-luna",
                    "inputTokens": 0,
                    "outputTokens": 0,
                    "reasoningTokens": 120,
                    "cacheRead": 0,
                    "cacheWrite": 0,
                },
                # Positive-token DCP call at t=2500 has 12,450 prompt tokens
                {
                    "v": 1,
                    "id": "dcp_pos",
                    "at": 1_794_979_402_500,
                    "completedAt": 1_794_979_403_000,
                    "latencyMs": 500,
                    "sessionID": "ses_isolation",
                    "agent": "build",
                    "purpose": "compress",
                    "providerID": "github-copilot",
                    "modelID": "gpt-6-luna",
                    "inputTokens": 12_450,
                    "outputTokens": 400,
                    "reasoningTokens": 0,
                    "cacheRead": 0,
                    "cacheWrite": 0,
                },
            ],
        )

        keepalive_dir = tmp_path / "storage" / "plugin" / "keepalive"
        _write_jsonl(
            keepalive_dir / "replays-v2.jsonl",
            [
                # Zero-token 200 keepalive at t=4000 must inherit build's 51,000, NOT dcp's 12,450
                {
                    "v": 1,
                    "at": 1_794_979_404_000,
                    "completedAt": 1_794_979_404_500,
                    "latencyMs": 500,
                    "gapId": 1,
                    "seq": 1,
                    "cap": 9,
                    "sessionID": "ses_isolation",
                    "agent": "build",
                    "providerID": "github-copilot",
                    "modelID": "claude-sonnet-4.5",
                    "status": 200,
                    "checkpoint": "first_byte",
                    "inputTokens": 0,
                    "outputTokens": 0,
                    "cacheRead": 0,
                    "cacheWrite": 0,
                }
            ],
        )

        session = SQLiteProcessor.load_all_sessions(db_path)[0]
        assert [(f.agent, f.tokens.prompt_tokens) for f in session.files] == [
            ("build", 51_000),
            ("dcp", 12_450),
            ("keepalive", 51_000),
        ]
        assert session.files[2].tokens.cache_read == 51_000


class TestPickerLiveMonitorAndDashboardSidecarGuards:
    """Workflow picker metrics, Recent Turns filter/preview, and multi-agent Tool Usage Grid."""

    def test_picker_and_hydrated_workflow_metrics_include_dcp_totals_without_hijacking_model_or_context(
        self, tmp_path
    ):
        db_path = tmp_path / "opencode.db"
        _create_v2_db(db_path)
        _insert_session(db_path, "ses_root", title="Build Feature")
        # Root build turn: 10k in + 70k read + 5k write = 85,000 prompt tokens; 500 output -> 85,500 visible
        # Cost: 10k*3/1M + 500*15/1M + 70k*0.30/1M + 5k*3.75/1M = 0.03 + 0.0075 + 0.021 + 0.01875 = 0.07725
        _insert_assistant_message(
            db_path,
            msg_id="m_root_1",
            session_id="ses_root",
            seq=1,
            created_ms=1_794_979_410_000,
            completed_ms=1_794_979_420_000,
            agent="build",
            provider_id="github-copilot",
            model_id="claude-sonnet-4.5",
            input_tokens=10_000,
            output_tokens=500,
            cache_read=70_000,
            cache_write=5_000,
        )

        # Trailing /dcp topics call on gpt-6-luna (12,450 in + 1,001 out = 13,451 tokens, cost=0.0017455)
        dcp_dir = tmp_path / "storage" / "plugin" / "dcp"
        _write_jsonl(
            dcp_dir / "side-calls-v1.jsonl",
            [
                {
                    "v": 1,
                    "id": "dcp_trailing_topics",
                    "at": 1_794_979_500_000,
                    "completedAt": 1_794_979_505_000,
                    "latencyMs": 5_000,
                    "sessionID": "ses_root",
                    "agent": "build",
                    "purpose": "topics",
                    "providerID": "github-copilot",
                    "modelID": "gpt-6-luna",
                    "inputTokens": 12_450,
                    "outputTokens": 1_001,
                    "reasoningTokens": 0,
                    "cacheRead": 0,
                    "cacheWrite": 0,
                    "cost": 0.0017455,
                    "estimated": False,
                }
            ],
        )

        # Trailing zero-token 200 keepalive after DCP inherits 85,000 -> cost 85k*0.30/1M = 0.0255
        keepalive_dir = tmp_path / "storage" / "plugin" / "keepalive"
        _write_jsonl(
            keepalive_dir / "replays-v2.jsonl",
            [
                {
                    "v": 1,
                    "at": 1_794_979_520_000,
                    "completedAt": 1_794_979_521_000,
                    "latencyMs": 1_000,
                    "gapId": 1,
                    "seq": 1,
                    "cap": 9,
                    "sessionID": "ses_root",
                    "agent": "build",
                    "providerID": "github-copilot",
                    "modelID": "claude-sonnet-4.5",
                    "status": 200,
                    "checkpoint": "first_byte",
                    "inputTokens": 0,
                    "outputTokens": 0,
                    "cacheRead": 0,
                    "cacheWrite": 0,
                }
            ],
        )

        pricing = _make_pricing()
        monitor = LiveMonitor(pricing_data=pricing, init_from_db=False)
        candidates = monitor._get_sqlite_workflow_metadata(db_path, allow_fallback=True, limit=5)
        (picker_desc,) = monitor._describe_sqlite_workflows(
            candidates, enrich_metrics=True, db_path=db_path
        )

        hydrated_wf = SQLiteProcessor.load_workflow_from_metadata(candidates[0], db_path)
        assert hydrated_wf is not None
        (hydrated_desc,) = monitor._describe_sqlite_workflows([hydrated_wf])

        expected_cost = Decimal("0.07725") + Decimal("0.0017455") + Decimal("0.0255")
        expected_tokens = 85_500 + 13_451 + 85_000

        for desc in (picker_desc, hydrated_desc):
            assert desc["model_id"] == "claude-sonnet-4.5"
            assert desc["context_used"] == 85_000
            assert desc["context_window"] == 200_000
            assert desc["interaction_count"] == 3
            assert desc["total_tokens"] == expected_tokens
            assert desc["total_cost"] == expected_cost

    def test_live_monitor_recent_turns_preview_filter_and_dashboard_tool_grid_render_dcp(
        self, tmp_path, monkeypatch
    ):
        db_path = tmp_path / "opencode.db"
        _create_v2_db(db_path)
        _insert_session(db_path, "ses_live", title="Live DCP Session")
        _insert_user_message(
            db_path,
            msg_id="u_1",
            session_id="ses_live",
            seq=1,
            created_ms=1_794_979_400_500,
            text="Implement the feature cleanly",
        )
        _insert_assistant_message(
            db_path,
            msg_id="m_1",
            session_id="ses_live",
            seq=2,
            created_ms=1_794_979_410_000,
            completed_ms=1_794_979_420_000,
            agent="build",
            provider_id="github-copilot",
            model_id="claude-sonnet-4.5",
            input_tokens=10_000,
            output_tokens=600,
            cache_read=50_000,
            cache_write=0,
            text="Implemented core module.",
            tools=[("bash", "completed")],
        )
        _insert_session(
            db_path,
            "ses_sub",
            title="Subagent Worker",
            parent_id="ses_live",
        )
        _insert_assistant_message(
            db_path,
            msg_id="m_sub_1",
            session_id="ses_sub",
            seq=1,
            created_ms=1_794_979_430_000,
            completed_ms=1_794_979_440_000,
            agent="implementer",
            provider_id="openai",
            model_id="gpt-5.4",
            input_tokens=8_000,
            output_tokens=400,
            cache_read=0,
            cache_write=0,
            tools=[("read", "completed")],
        )

        dcp_dir = tmp_path / "storage" / "plugin" / "dcp"
        _write_jsonl(
            dcp_dir / "side-calls-v1.jsonl",
            [
                {
                    "v": 1,
                    "id": "dcp_side_1794979548349_1",
                    "at": 1_794_979_496_951,
                    "completedAt": 1_794_979_548_349,
                    "latencyMs": 51_398,
                    "sessionID": "ses_live",
                    "agent": "build_oc_v2",
                    "purpose": "compress",
                    "label": "DCP Delegated Compress",
                    "providerID": "github-copilot",
                    "modelID": "gpt-6-luna",
                    "variant": "medium",
                    "inputTokens": 12_450,
                    "outputTokens": 1_001,
                    "reasoningTokens": 0,
                    "cacheRead": 0,
                    "cacheWrite": 0,
                    "cost": 0.0017455,
                    "estimated": False,
                }
            ],
        )

        monkeypatch.setenv("OCMONITOR_DATABASE_FILE", str(db_path))
        pricing = _make_pricing()
        monitor = LiveMonitor(
            pricing_data=pricing,
            paths_config=PathsConfig(database_file=str(db_path)),
            init_from_db=False,
        )

        workflows = monitor._get_sqlite_active_workflows(allow_fallback=True)
        assert len(workflows) == 1
        workflow = workflows[0]

        # Verify Recent Turns descriptors and clean preview without false U: user pairing
        descriptors = monitor._describe_recent_turns(workflow)
        assert [d["agent"] for d in descriptors] == ["dcp", "implementer", "build"]
        table = monitor._build_recent_turn_picker_table(descriptors, "Recent Turns")
        assert [
            c.plain if hasattr(c, "plain") else str(c)
            for c in table.columns[9]._cells
        ] == ["MISS (dcp-side)", "MISS (cold)", "83.3%"]
        rendered_turns = _render_plain(table, width=220)
        assert "d=dcp" in str(table.caption)
        assert "A: [dcp compress] (build_oc_v2)" in rendered_turns
        assert "U: Implement the feature cleanly | A: [dcp compress]" not in rendered_turns

        # Verify 'd' filter matches both 'dcp' and 'luna' aliases in interactive Recent Turns
        luna_alias_turn = descriptors[0]["turn"].model_copy(update={"agent": "luna"})
        filter_wf = SimpleNamespace(
            all_sessions=[
                SimpleNamespace(
                    session_id="ses_filter",
                    non_zero_token_files=[
                        descriptors[0]["turn"],
                        luna_alias_turn,
                        descriptors[2]["turn"],
                    ],
                )
            ]
        )
        live = MagicMock()
        monkeypatch.setattr("ocmonitor.services.live_monitor.sys.stdin.isatty", lambda: True)
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.monotonic", lambda: 0)
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.sleep", MagicMock())
        monitor._poll_recent_turn_command = MagicMock(side_effect=["d", "q"])
        monitor._inspect_recent_turns_during_live(live, filter_wf, "Recent Turns", True)
        filtered_titles = [
            call.args[0].renderables[1].title for call in live.update.call_args_list
        ]
        assert any("— dcp (page 1/1, 2 turns)" in title for title in filtered_titles)

        # Verify per-model context includes both primary models and dcp::gpt-6-luna
        per_model_ctx = monitor._get_sqlite_per_model_context_usage(workflow)
        assert per_model_ctx["build::claude-sonnet-4.5"]["context_size"] == 60_000
        assert per_model_ctx["build::claude-sonnet-4.5"]["context_window"] == 200_000
        assert per_model_ctx["dcp::gpt-6-luna"]["context_size"] == 12_450
        assert per_model_ctx["dcp::gpt-6-luna"]["context_window"] == 1_050_000

        # Multi-agent dashboard (2 tool-using models -> Tool Usage Grid) includes tool-less dcp card
        # and preserves primary model quota ($10.00 rather than Luna's $5.00)
        layout = monitor._generate_sqlite_workflow_dashboard(workflow)
        rendered_dashboard = _render_plain(layout, width=180, height=85)
        assert "$10.00" in rendered_dashboard
        assert "dcp" in rendered_dashboard
        assert "gpt-6-luna" in rendered_dashboard
        assert "No tool activity" in rendered_dashboard

        # Single-model tool layout also renders dcp row in Models panel
        ui = DashboardUI()
        single_layout = ui.create_dashboard_layout(
            session=workflow["main_session"],
            recent_file=descriptors[0]["turn"],
            pricing_data=pricing,
            per_model_context=per_model_ctx,
            tool_stats=[ToolUsageStats(tool_name="bash", total_calls=1, success_count=1, failure_count=0)],
            tool_stats_by_model=[
                ModelToolUsage(
                    model_name="claude-sonnet-4.5",
                    agent_name="build",
                    tool_stats=[
                        ToolUsageStats(tool_name="bash", total_calls=1, success_count=1, failure_count=0)
                    ],
                )
            ],
        )
        rendered_single = _render_plain(single_layout, width=160, height=50)
        assert "gpt-6-luna" in rendered_single
        assert "dcp" in rendered_single


class TestDownstreamAnalyticsModelDetailAndMetrics:
    """Sessions, models, model <name>, daily/weekly/monthly, projects, export, and Prometheus metrics."""

    def test_analytics_reports_export_metrics_and_model_detail_stats_include_dcp_side_calls(
        self, tmp_path, monkeypatch
    ):
        db_path = tmp_path / "opencode.db"
        _create_v2_db(db_path)
        day1_ms = int(datetime(2026, 5, 10, 14, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
        day2_ms = int(datetime(2026, 5, 11, 15, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)

        _insert_session(
            db_path,
            "ses_a",
            title="Session Alpha",
            directory="/workspace/demo",
            created_ms=day1_ms,
            updated_ms=day1_ms + 60_000,
        )
        _insert_assistant_message(
            db_path,
            msg_id="m_alpha",
            session_id="ses_a",
            seq=1,
            created_ms=day1_ms + 1_000,
            completed_ms=day1_ms + 6_000,
            agent="build",
            provider_id="github-copilot",
            model_id="claude-sonnet-4.5",
            input_tokens=10_000,
            output_tokens=500,
            cache_read=0,
            cache_write=0,
            cost=0.0375,
        )

        _insert_session(
            db_path,
            "ses_b",
            title="Session Beta",
            directory="/workspace/demo",
            created_ms=day2_ms,
            updated_ms=day2_ms + 60_000,
        )
        _insert_assistant_message(
            db_path,
            msg_id="m_beta",
            session_id="ses_b",
            seq=1,
            created_ms=day2_ms + 1_000,
            completed_ms=day2_ms + 6_000,
            agent="build",
            provider_id="github-copilot",
            model_id="claude-sonnet-4.5",
            input_tokens=5_000,
            output_tokens=200,
            cache_read=0,
            cache_write=0,
            cost=0.018,
        )

        # Two DCP Luna calls across ses_a (day 1, stored cost=0.005) and ses_b (day 2, reasoningTokens=200)
        dcp_dir = tmp_path / "storage" / "plugin" / "dcp"
        _write_jsonl(
            dcp_dir / "side-calls-v1.jsonl",
            [
                {
                    "v": 1,
                    "id": "dcp_alpha_1",
                    "at": day1_ms + 10_000,
                    "completedAt": day1_ms + 20_000,  # 10s duration, 1,000 out -> 100.0 tok/s
                    "latencyMs": 10_000,
                    "sessionID": "ses_a",
                    "agent": "build",
                    "purpose": "compress",
                    "providerID": "github-copilot",
                    "modelID": "gpt-6-luna",
                    "inputTokens": 10_000,
                    "outputTokens": 1_000,
                    "reasoningTokens": 0,
                    "cacheRead": 0,
                    "cacheWrite": 0,
                    "cost": 0.005,  # Intentionally distinct from token rate (0.001 + 0.0005 = 0.0015)
                    "estimated": False,
                },
                {
                    "v": 1,
                    "id": "dcp_beta_1",
                    "at": day2_ms + 10_000,
                    "completedAt": day2_ms + 15_000,  # 5s duration, 500 out -> 100.0 tok/s
                    "latencyMs": 5_000,
                    "sessionID": "ses_b",
                    "agent": "build",
                    "purpose": "topics",
                    "providerID": "github-copilot",
                    "modelID": "gpt-6-luna",
                    "inputTokens": 20_000,
                    "outputTokens": 500,
                    "reasoningTokens": 200,
                    "cacheRead": 10_000,
                    "cacheWrite": 0,
                    # No stored cost -> 20k*0.10/1M + (500+200)*0.50/1M + 10k*0.01/1M
                    # = 0.002 + 0.00035 + 0.0001 = 0.00245
                    "estimated": True,
                },
            ],
        )

        monkeypatch.setenv("OCMONITOR_DATABASE_FILE", str(db_path))
        pricing = _make_pricing()
        analyzer = SessionAnalyzer(pricing_data=pricing)
        generator = ReportGenerator(analyzer=analyzer)

        all_sessions = analyzer.analyze_all_sessions()
        assert len(all_sessions) == 2

        # Models breakdown includes github-copilot/gpt-6-luna across both sessions
        models_report = analyzer.create_model_breakdown(all_sessions)
        by_model = {m.display_model: m for m in models_report.model_stats}
        assert "github-copilot/gpt-6-luna" in by_model
        luna_row = by_model["github-copilot/gpt-6-luna"]
        assert luna_row.total_sessions == 2
        assert luna_row.total_interactions == 2
        assert luna_row.total_tokens.input == 30_000
        assert luna_row.total_tokens.output == 1_500
        assert luna_row.total_tokens.cache_read == 10_000
        assert luna_row.total_cost == Decimal("0.00745")

        # Daily / weekly / monthly / projects / export views all include DCP tokens & cost
        total_expected_cost = Decimal("0.0375") + Decimal("0.018") + Decimal("0.00745")
        daily = analyzer.create_daily_breakdown(all_sessions)
        weekly = analyzer.create_weekly_breakdown(all_sessions)
        monthly = analyzer.create_monthly_breakdown(all_sessions)
        projects = analyzer.create_project_breakdown(all_sessions)
        assert sum((d.calculate_total_cost(pricing) for d in daily), Decimal("0")) == total_expected_cost
        assert sum((w.calculate_total_cost(pricing) for w in weekly), Decimal("0")) == total_expected_cost
        assert sum((m.calculate_total_cost(pricing) for m in monthly), Decimal("0")) == total_expected_cost
        assert projects.project_stats[0].total_cost == total_expected_cost

        export_sessions = generator.generate_sessions_summary_report(
            str(tmp_path), output_format="json"
        )
        assert export_sessions["summary"]["total_cost"] == float(total_expected_cost)
        export_models = generator.generate_models_report(
            str(tmp_path), output_format="json"
        )
        assert any(
            row["model_name"] == "github-copilot/gpt-6-luna"
            for row in export_models["models"]
        )

        # Model search & detail stats (`ocmonitor model luna` / `ocmonitor model gpt-6-luna`)
        assert SQLiteProcessor.find_matching_models("luna", db_path) == ["gpt-6-luna"]
        detail_stored = SQLiteProcessor.get_model_detail_stats(
            "gpt-6-luna", pricing, db_path, force_recalculate=False
        )
        assert detail_stored is not None
        assert detail_stored.total_sessions == 2
        assert detail_stored.total_days_used == 2
        assert detail_stored.total_interactions == 2
        assert detail_stored.total_tokens.total == 41_500
        assert detail_stored.total_tokens.reasoning == 200
        assert detail_stored.total_cost == Decimal("0.00745")
        assert detail_stored.p50_output_rate == 100.0

        # With force_recalculate=True, dcp_alpha_1 recalculates to 0.0015 -> 0.0015 + 0.00245 = 0.00395
        detail_recalc = SQLiteProcessor.get_model_detail_stats(
            "gpt-6-luna", pricing, db_path, force_recalculate=True
        )
        assert detail_recalc is not None
        assert detail_recalc.total_cost == Decimal("0.00395")

        model_detail_json = generator.generate_model_detail_report(
            "luna", output_format="json"
        )
        assert model_detail_json is not None
        assert model_detail_json["model_name"] == "gpt-6-luna"
        assert model_detail_json["total_interactions"] == 2

        # Prometheus metrics collector emits github-copilot/gpt-6-luna series
        collector = OCMonitorCollector(pricing_data=pricing)
        metric_families = {m.name: m for m in collector.collect()}
        input_samples = {
            s.labels["model"]: s.value
            for s in metric_families["ocmonitor_tokens_input_total"].samples
        }
        output_samples = {
            s.labels["model"]: s.value
            for s in metric_families["ocmonitor_tokens_output_total"].samples
        }
        cache_read_samples = {
            s.labels["model"]: s.value
            for s in metric_families["ocmonitor_tokens_cache_read_total"].samples
        }
        cost_samples = {
            s.labels["model"]: s.value
            for s in metric_families["ocmonitor_cost_dollars_total"].samples
        }
        assert input_samples["github-copilot/gpt-6-luna"] == 30_000.0
        assert output_samples["github-copilot/gpt-6-luna"] == 1_500.0
        assert cache_read_samples["github-copilot/gpt-6-luna"] == 10_000.0
        assert abs(cost_samples["github-copilot/gpt-6-luna"] - 0.00745) < 1e-9

        # Also verify merging when SQLite itself ALSO has a gpt-6-luna assistant turn on ses_a (day 1):
        # distinct sessions (2) and distinct UTC days (2) must not double-count ses_a / day 1.
        _insert_assistant_message(
            db_path,
            msg_id="m_alpha_luna_sql",
            session_id="ses_a",
            seq=2,
            created_ms=day1_ms + 30_000,
            completed_ms=day1_ms + 32_000,
            agent="lite-worker",
            provider_id="github-copilot",
            model_id="gpt-6-luna",
            input_tokens=5_000,
            output_tokens=200,
            cache_read=0,
            cache_write=0,
            cost=0.0006,
        )
        merged_detail = SQLiteProcessor.get_model_detail_stats(
            "gpt-6-luna", pricing, db_path, force_recalculate=False
        )
        assert merged_detail is not None
        assert merged_detail.total_sessions == 2
        assert merged_detail.total_days_used == 2
        assert merged_detail.total_interactions == 3
        assert merged_detail.total_tokens.total == 46_700
        assert merged_detail.total_cost == Decimal("0.00805")

    def test_model_detail_stats_and_find_matching_models_match_provider_qualified_and_case_variants(
        self, tmp_path, monkeypatch
    ):
        db_path = tmp_path / "opencode.db"
        _create_v2_db(db_path)
        day_ms = int(datetime(2026, 5, 12, 10, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)

        _insert_session(db_path, "ses_copilot_sql", created_ms=day_ms, updated_ms=day_ms + 60_000)
        _insert_assistant_message(
            db_path,
            msg_id="m_copilot_luna",
            session_id="ses_copilot_sql",
            seq=1,
            created_ms=day_ms + 1_000,
            completed_ms=day_ms + 3_000,
            agent="lite-worker",
            provider_id="github-copilot",
            model_id="gpt-6-luna",
            input_tokens=6_000,
            output_tokens=300,
            cache_read=0,
            cache_write=0,
            cost=0.00075,
            tools=[("read", "completed")],
        )

        _insert_session(db_path, "ses_dcp_copilot", created_ms=day_ms + 5_000, updated_ms=day_ms + 60_000)

        _insert_session(db_path, "ses_openai_luna", created_ms=day_ms + 10_000, updated_ms=day_ms + 60_000)
        _insert_assistant_message(
            db_path,
            msg_id="m_openai_luna",
            session_id="ses_openai_luna",
            seq=1,
            created_ms=day_ms + 11_000,
            completed_ms=day_ms + 13_000,
            agent="lite-worker",
            provider_id="openai",
            model_id="gpt-6-luna",
            input_tokens=9_000,
            output_tokens=400,
            cache_read=0,
            cache_write=0,
            cost=0.005,
            tools=[("bash", "completed")],
        )

        dcp_dir = tmp_path / "storage" / "plugin" / "dcp"
        _write_jsonl(
            dcp_dir / "side-calls-v1.jsonl",
            [
                {
                    "v": 1,
                    "id": "dcp_copilot_1",
                    "at": day_ms + 20_000,
                    "completedAt": day_ms + 25_000,
                    "latencyMs": 5_000,
                    "sessionID": "ses_dcp_copilot",
                    "agent": "build",
                    "purpose": "compress",
                    "providerID": "github-copilot",
                    "modelID": "gpt-6-luna",
                    "inputTokens": 12_000,
                    "outputTokens": 700,
                    "reasoningTokens": 0,
                    "cacheRead": 0,
                    "cacheWrite": 0,
                    "cost": 0.00155,
                    "estimated": False,
                },
                {
                    "v": 1,
                    "id": "dcp_openai_1",
                    "at": day_ms + 30_000,
                    "completedAt": day_ms + 32_000,
                    "latencyMs": 2_000,
                    "sessionID": "ses_openai_luna",
                    "agent": "build",
                    "purpose": "topics",
                    "providerID": "openai",
                    "modelID": "gpt-6-luna",
                    "inputTokens": 3_000,
                    "outputTokens": 100,
                    "reasoningTokens": 0,
                    "cacheRead": 0,
                    "cacheWrite": 0,
                    "cost": 0.001,
                    "estimated": False,
                },
            ],
        )

        monkeypatch.setenv("OCMONITOR_DATABASE_FILE", str(db_path))
        pricing = _make_pricing()

        assert SQLiteProcessor.find_matching_models("github-copilot/gpt-6-luna", db_path) == [
            "github-copilot/gpt-6-luna"
        ]
        assert SQLiteProcessor.find_matching_models("GitHub-Copilot/GPT-6-Luna", db_path) == [
            "github-copilot/gpt-6-luna"
        ]

        copilot_detail = SQLiteProcessor.get_model_detail_stats(
            "GitHub-Copilot/GPT-6-Luna", pricing, db_path, force_recalculate=False
        )
        assert copilot_detail is not None
        assert copilot_detail.total_sessions == 2
        assert copilot_detail.total_interactions == 2
        assert copilot_detail.total_tokens.input == 18_000
        assert copilot_detail.total_tokens.output == 1_000
        assert copilot_detail.total_tokens.total == 19_000
        assert copilot_detail.total_cost == Decimal("0.00230")
        assert [(t.tool_name, t.total_calls) for t in copilot_detail.tool_summary.tool_stats] == [
            ("read", 1)
        ]

        bare_case_detail = SQLiteProcessor.get_model_detail_stats(
            "GPT-6-LUNA", pricing, db_path, force_recalculate=False
        )
        assert bare_case_detail is not None
        assert bare_case_detail.total_sessions == 3
        assert bare_case_detail.total_interactions == 4
        assert bare_case_detail.total_tokens.total == 31_500
        assert bare_case_detail.total_cost == Decimal("0.00830")

        generator = ReportGenerator(analyzer=SessionAnalyzer(pricing_data=pricing))
        report = generator.generate_model_detail_report(
            "github-copilot/gpt-6-luna", output_format="json"
        )
        assert report is not None
        assert report["model_name"] == "github-copilot/gpt-6-luna"
        assert report["total_interactions"] == 2
        assert report["total_cost"] == 0.0023

    def test_dcp_only_session_surfaces_across_metadata_discovery_recent_and_live_workflows(
        self, tmp_path, monkeypatch
    ):
        db_path = tmp_path / "opencode.db"
        _create_v2_db(db_path)
        now_ms = int(time.time() * 1000)

        # Session 1: zero-token DCP record only -> must remain excluded
        _insert_session(
            db_path,
            "ses_dcp_zero",
            title="Zero DCP",
            created_ms=now_ms - 30_000,
            updated_ms=now_ms - 30_000,
        )
        # Session 2: user prompt in SQLite + positive-token DCP side call (no SQLite assistant rows)
        _insert_session(
            db_path,
            "ses_dcp_with_user",
            title="DCP With User Prompt",
            created_ms=now_ms - 20_000,
            updated_ms=now_ms - 19_000,
        )
        _insert_user_message(
            db_path,
            msg_id="u_only",
            session_id="ses_dcp_with_user",
            seq=1,
            created_ms=now_ms - 19_000,
            text="/dcp topics",
        )
        # Session 3: zero rows in session_message at all + positive-token DCP side call
        _insert_session(
            db_path,
            "ses_dcp_pure",
            title="Pure DCP Session",
            created_ms=now_ms - 10_000,
            updated_ms=now_ms - 10_000,
        )

        dcp_dir = tmp_path / "storage" / "plugin" / "dcp"
        _write_jsonl(
            dcp_dir / "side-calls-v1.jsonl",
            [
                {
                    "v": 1,
                    "id": "dcp_zero_1",
                    "at": now_ms - 25_000,
                    "completedAt": now_ms - 24_000,
                    "latencyMs": 1_000,
                    "sessionID": "ses_dcp_zero",
                    "agent": "build",
                    "purpose": "topics",
                    "providerID": "github-copilot",
                    "modelID": "gpt-6-luna",
                    "inputTokens": 0,
                    "outputTokens": 0,
                },
                {
                    "v": 1,
                    "id": "dcp_user_1",
                    "at": now_ms - 5_000,
                    "completedAt": now_ms - 4_000,
                    "latencyMs": 1_000,
                    "sessionID": "ses_dcp_with_user",
                    "agent": "build",
                    "purpose": "topics",
                    "providerID": "github-copilot",
                    "modelID": "gpt-6-luna",
                    "inputTokens": 8_000,
                    "outputTokens": 500,
                    "cost": 0.00105,
                },
                {
                    "v": 1,
                    "id": "dcp_pure_1",
                    "at": now_ms - 3_000,
                    "completedAt": now_ms - 2_000,
                    "latencyMs": 1_000,
                    "sessionID": "ses_dcp_pure",
                    "agent": "build",
                    "purpose": "compress",
                    "providerID": "github-copilot",
                    "modelID": "gpt-6-luna",
                    "inputTokens": 4_000,
                    "outputTokens": 200,
                    "cost": 0.0005,
                },
            ],
        )

        conn = SQLiteProcessor._get_connection(db_path)
        try:
            meta_rows = SQLiteProcessor._metadata_session_rows(
                conn, ["ses_dcp_zero", "ses_dcp_with_user", "ses_dcp_pure"]
            )
        finally:
            conn.close()

        by_id = {row["id"]: row for row in meta_rows}
        assert set(by_id) == {"ses_dcp_with_user", "ses_dcp_pure"}
        assert by_id["ses_dcp_with_user"]["has_messages"] == 1
        assert by_id["ses_dcp_with_user"]["first_token_activity_ts"] == now_ms - 5_000
        assert by_id["ses_dcp_with_user"]["last_activity_ts"] == now_ms - 4_000
        assert by_id["ses_dcp_pure"]["has_messages"] == 1
        assert by_id["ses_dcp_pure"]["first_token_activity_ts"] == now_ms - 3_000
        assert by_id["ses_dcp_pure"]["last_activity_ts"] == now_ms - 2_000

        recent_meta = SQLiteProcessor.list_recent_workflow_metadata(db_path, limit=5)
        assert [w["workflow_id"] for w in recent_meta] == [
            "ses_dcp_pure",
            "ses_dcp_with_user",
        ]

        active_meta = SQLiteProcessor.list_active_workflow_metadata(
            db_path, active_threshold_minutes=30
        )
        assert [w["workflow_id"] for w in active_meta] == [
            "ses_dcp_pure",
            "ses_dcp_with_user",
        ]
        assert all(w["active"] is True for w in active_meta)

        by_id_meta = SQLiteProcessor.get_workflow_metadata_by_id("ses_dcp_pure", db_path)
        assert by_id_meta is not None
        assert by_id_meta["workflow_id"] == "ses_dcp_pure"

        recent_workflows = SQLiteProcessor.get_recent_workflows(db_path, limit=5)
        assert [w["workflow_id"] for w in recent_workflows] == [
            "ses_dcp_pure",
            "ses_dcp_with_user",
        ]
        active_workflows = SQLiteProcessor.get_all_active_workflows(
            db_path, active_threshold_minutes=30
        )
        assert [w["workflow_id"] for w in active_workflows] == [
            "ses_dcp_pure",
            "ses_dcp_with_user",
        ]

        monkeypatch.setenv("OCMONITOR_DATABASE_FILE", str(db_path))
        monitor = LiveMonitor(
            pricing_data=_make_pricing(),
            paths_config=PathsConfig(database_file=str(db_path)),
            init_from_db=False,
        )
        live_workflows = monitor._get_sqlite_active_workflows(allow_fallback=True)
        assert len(live_workflows) == 1
        assert live_workflows[0]["workflow_id"] == "ses_dcp_pure"
        assert live_workflows[0]["main_session"].total_tokens.total == 4_200
        assert live_workflows[0]["main_session"].calculate_total_cost(_make_pricing()) == Decimal(
            "0.0005"
        )

