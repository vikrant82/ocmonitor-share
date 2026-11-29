"""Unit tests for OpenCode v2 keepalive replay ledger ingestion and rendering."""

import json
import sqlite3
from io import StringIO
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Iterable

from rich.console import Console

from ocmonitor.config import ConfigManager, ModelPricing
from ocmonitor.models.tool_usage import ModelToolUsage
from ocmonitor.services.live_monitor import LiveMonitor
from ocmonitor.ui.dashboard import DashboardUI
from ocmonitor.ui.theme import get_theme
from ocmonitor.utils.sqlite_utils import SQLiteProcessor


def _create_v2_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE project (
            id TEXT PRIMARY KEY,
            worktree TEXT NOT NULL,
            name TEXT,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL
        );
        CREATE TABLE session_v2 (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            parent_id TEXT,
            slug TEXT NOT NULL,
            directory TEXT NOT NULL,
            title TEXT NOT NULL,
            version TEXT NOT NULL,
            compact_offset INTEGER,
            compact_summary TEXT,
            agent TEXT,
            model TEXT,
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
        "INSERT INTO project VALUES (?, ?, ?, ?, ?)",
        ("proj_1", "/workspace/demo-app", "demo-app", 500, 30000),
    )
    conn.execute(
        "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "ses_main",
            "proj_1",
            None,
            "main-slug",
            "/workspace/demo-app",
            "Main Session",
            "2.1.4",
            None,
            None,
            "build",
            json.dumps({"providerID": "github-copilot", "id": "claude-opus-5.5"}),
            900,
            25000,
        ),
    )
    conn.commit()
    conn.close()


def _insert_v2_assistant_turn(
    db_path: Path,
    *,
    msg_id: str,
    session_id: str,
    seq: int,
    created_ms: int,
    completed_ms: int,
    agent: str = "build",
    provider_id: str = "github-copilot",
    model_id: str = "claude-opus-5.5",
    input_tokens: int = 1000,
    output_tokens: int = 200,
    cache_read: int = 50000,
    cache_write: int = 0,
    text: str = "Turn complete.",
) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            msg_id,
            session_id,
            seq,
            "assistant",
            created_ms,
            completed_ms,
            json.dumps(
                {
                    "time": {"created": created_ms, "completed": completed_ms},
                    "agent": agent,
                    "model": {"providerID": provider_id, "id": model_id},
                    "finish": "stop",
                    "tokens": {
                        "input": input_tokens,
                        "output": output_tokens,
                        "reasoning": 0,
                        "cache": {"read": cache_read, "write": cache_write},
                    },
                    "content": [{"type": "text", "text": text}],
                }
            ),
        ),
    )
    conn.commit()
    conn.close()


def _write_jsonl_lines(path: Path, records: Iterable[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record) + "\n")


def test_interleaves_keepalive_replays_chronologically_in_session_and_recent_turns(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "opencode.db"
    _create_v2_db(db_path)
    _insert_v2_assistant_turn(
        db_path,
        msg_id="msg_a1",
        session_id="ses_main",
        seq=1,
        created_ms=1794423740000,
        completed_ms=1794423742000,
        input_tokens=1000,
        output_tokens=200,
        cache_read=50000,
        cache_write=0,
        text="Initial build turn",
    )
    _insert_v2_assistant_turn(
        db_path,
        msg_id="msg_a2",
        session_id="ses_main",
        seq=2,
        created_ms=1794423760000,
        completed_ms=1794423763000,
        input_tokens=500,
        output_tokens=100,
        cache_read=119665,
        cache_write=0,
        text="Follow-up build turn",
    )

    replay_path = (
        tmp_path / "storage" / "plugin" / "keepalive" / "replays-v2.jsonl"
    )
    _write_jsonl_lines(
        replay_path,
        [
            {
                "v": 1,
                "at": 1794423749074,
                "completedAt": 1794423756216,
                "latencyMs": 7142,
                "sessionID": "ses_main",
                "agent": "build",
                "providerID": "github-copilot",
                "modelID": "claude-opus-5.5",
                "api": "messages",
                "gapId": 46,
                "seq": 1,
                "cap": 9,
                "status": 200,
                "checkpoint": "message_start",
                "inputTokens": 2,
                "outputTokens": 0,
                "cacheRead": 119665,
                "cacheWrite": 0,
            },
            {
                "v": 1,
                "at": 1794423750000,
                "completedAt": 1794423751000,
                "latencyMs": 1000,
                "sessionID": "ses_other",
                "agent": "build",
                "providerID": "github-copilot",
                "modelID": "claude-opus-5.5",
                "api": "messages",
                "gapId": 99,
                "seq": 1,
                "cap": 9,
                "status": 200,
                "checkpoint": "message_start",
                "inputTokens": 999,
                "outputTokens": 0,
                "cacheRead": 999,
                "cacheWrite": 0,
            },
            {
                "v": 1,
                "at": 1794423770000,
                "latencyMs": 4000,
                "sessionID": "ses_main",
                "agent": "",
                "providerID": "github-copilot",
                "modelID": "github-copilot/claude-opus-5.5",
                "api": "messages",
                "gapId": 47,
                "seq": 2,
                "cap": 9,
                "status": 200,
                "checkpoint": "headers",
                "inputTokens": 0,
                "outputTokens": 0,
                "cacheRead": 0,
                "cacheWrite": 120000,
            },
        ],
    )

    conn = sqlite3.connect(db_path)
    try:
        interactions = SQLiteProcessor.load_session_messages(conn, "ses_main")
    finally:
        conn.close()

    assert [(i.agent, i.time_data.created, i.time_data.completed) for i in interactions] == [
        ("build", 1794423740000, 1794423742000),
        ("keepalive", 1794423749074, 1794423756216),
        ("build", 1794423760000, 1794423763000),
        ("keepalive", 1794423770000, 1794423774000),
    ]

    warm_ping = interactions[1]
    cold_ping = interactions[3]
    assert warm_ping.file_path == Path(f"{db_path}#keepalive:46:1:1794423749074")
    assert warm_ping.model_id == "claude-opus-5.5"
    assert warm_ping.provider_id == "github-copilot"
    assert warm_ping.display_model == "github-copilot/claude-opus-5.5"
    assert warm_ping.raw_data["assistant"] == "[keepalive 1/9] (build, abort=message_start)"
    assert "_message_id" not in warm_ping.raw_data

    assert cold_ping.file_path == Path(f"{db_path}#keepalive:47:2:1794423770000")
    assert cold_ping.model_id == "claude-opus-5.5"
    assert cold_ping.display_model == "github-copilot/claude-opus-5.5"
    assert cold_ping.raw_data["assistant"] == "[keepalive 2/9] (main, abort=headers)"
    assert "_message_id" not in cold_ping.raw_data

    pricing = {
        "github-copilot/claude-opus-5.5": ModelPricing(
            input=Decimal("5.0"),
            output=Decimal("25.0"),
            cacheWrite=Decimal("6.25"),
            cacheRead=Decimal("0.50"),
            contextWindow=200000,
            sessionQuota=Decimal("10.0"),
        )
    }
    # warm_ping cost: (2 * 5.0 + 119665 * 0.50) / 1_000_000 = 59842.5 / 1_000_000 = 0.0598425
    assert warm_ping.calculate_cost(pricing) == Decimal("0.0598425")
    # cold_ping cost: (120000 * 6.25) / 1_000_000 = 0.75
    assert cold_ping.calculate_cost(pricing) == Decimal("0.75")

    workflow = SQLiteProcessor.get_workflow_by_id("ses_main", db_path)
    assert workflow is not None
    main_session = workflow["main_session"]
    assert main_session.agent == "build"
    assert main_session.project_name == "demo-app"
    assert main_session.interaction_count == 4
    assert set(main_session.get_agent_model_breakdown(pricing).keys()) == {
        "build::github-copilot/claude-opus-5.5",
        "keepalive::github-copilot/claude-opus-5.5",
    }

    monitor = LiveMonitor(pricing_data=pricing, init_from_db=False)
    descriptors = monitor._describe_recent_turns(workflow)
    assert [d["agent"] for d in descriptors] == [
        "keepalive",
        "build",
        "keepalive",
        "build",
    ]
    assert descriptors[0]["model"] == "github-copilot/claude-opus-5.5"
    assert descriptors[0]["duration_ms"] == 4000
    assert descriptors[0]["cost"] == Decimal("0.75")
    assert descriptors[2]["tokens_cache_read"] == 119665
    assert descriptors[2]["duration_ms"] == 7142
    assert descriptors[2]["cost"] == Decimal("0.0598425")

    table = monitor._build_recent_turn_picker_table(descriptors, "Recent Turns")
    by_header = {col.header: col._cells for col in table.columns}
    assert [cell.plain for cell in by_header["Agent"]] == [
        "keepalive",
        "build",
        "keepalive",
        "build",
    ]
    assert by_header["Model"] == [
        "github-copilot/claude-opus-5.5",
        "github-copilot/claude-opus-5.5",
        "github-copilot/claude-opus-5.5",
        "github-copilot/claude-opus-5.5",
    ]
    assert by_header["Cache Read"] == ["0", "119,665", "119,665", "50,000"]
    assert by_header["Cache Write"] == ["120,000", "0", "0", "0"]
    assert [
        cell.plain if hasattr(cell, "plain") else str(cell)
        for cell in by_header["Cache"]
    ] == ["MISS (lapsed)", "99.6%", "100.0%", "98.0%"]
    assert table.rows[0].style == "status.warning"
    assert table.rows[2].style == ""
    # msg_a1 cost: (1000*5 + 200*25 + 50000*0.50)/1e6 = 0.035 -> "$0.04"
    assert by_header["Cost"] == ["$0.75", "$0.06", "$0.06", "$0.04"]
    assert by_header["Duration"] == ["4s", "3s", "7s", "2s"]
    assert by_header["Preview"][0].plain == "A: [keepalive 2/9] (main, abort=headers)"
    assert by_header["Preview"][2].plain == "A: [keepalive 1/9] (build, abort=message_start)"

    summary = monitor._extract_turn_message_summary(warm_ping)
    assert summary == {
        "role": "assistant",
        "user": "not available in this turn record",
        "assistant": "[keepalive 1/9] (build, abort=message_start)",
    }
    assert monitor._extract_turn_tool_summary(warm_ping) == []


def test_refreshes_cache_on_append_and_preserves_rotated_ledger_order(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "opencode.db"
    _create_v2_db(db_path)
    _insert_v2_assistant_turn(
        db_path,
        msg_id="msg_a1",
        session_id="ses_main",
        seq=1,
        created_ms=1000,
        completed_ms=1500,
    )

    keepalive_dir = tmp_path / "storage" / "plugin" / "keepalive"
    rotated_path = keepalive_dir / "replays-v2.jsonl.1"
    active_path = keepalive_dir / "replays-v2.jsonl"

    _write_jsonl_lines(
        rotated_path,
        [
            {
                "v": 1,
                "at": 2000,
                "completedAt": 2400,
                "latencyMs": 400,
                "sessionID": "ses_main",
                "agent": "build",
                "providerID": "github-copilot",
                "modelID": "claude-opus-5.5",
                "gapId": 10,
                "seq": 1,
                "cap": 9,
                "checkpoint": "message_start",
                "inputTokens": 2,
                "outputTokens": 0,
                "cacheRead": 50000,
                "cacheWrite": 0,
            }
        ],
    )
    _write_jsonl_lines(
        active_path,
        [
            {
                "v": 1,
                "at": 4000,
                "completedAt": 4500,
                "latencyMs": 500,
                "sessionID": "ses_main",
                "agent": "build",
                "providerID": "github-copilot",
                "modelID": "claude-opus-5.5",
                "gapId": 10,
                "seq": 2,
                "cap": 9,
                "checkpoint": "message_start",
                "inputTokens": 2,
                "outputTokens": 0,
                "cacheRead": 50000,
                "cacheWrite": 0,
            }
        ],
    )

    conn = sqlite3.connect(db_path)
    try:
        first_load = SQLiteProcessor.load_session_messages(conn, "ses_main")
        second_load = SQLiteProcessor.load_session_messages(conn, "ses_main")

        assert [i.file_name for i in first_load] == [
            "ses_main",
            "opencode.db#keepalive:10:1:2000",
            "opencode.db#keepalive:10:2:4000",
        ]
        assert [i.file_name for i in second_load] == [
            "ses_main",
            "opencode.db#keepalive:10:1:2000",
            "opencode.db#keepalive:10:2:4000",
        ]

        # Append a new replay line to active ledger; size/mtime change refreshes cached records
        with active_path.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "v": 1,
                        "at": 6000,
                        "completedAt": 6600,
                        "latencyMs": 600,
                        "sessionID": "ses_main",
                        "agent": "build",
                        "providerID": "github-copilot",
                        "modelID": "claude-opus-5.5",
                        "gapId": 10,
                        "seq": 3,
                        "cap": 9,
                        "checkpoint": "message_start",
                        "inputTokens": 2,
                        "outputTokens": 0,
                        "cacheRead": 50000,
                        "cacheWrite": 0,
                    }
                )
                + "\n"
            )

        third_load = SQLiteProcessor.load_session_messages(conn, "ses_main")
        assert [i.file_name for i in third_load] == [
            "ses_main",
            "opencode.db#keepalive:10:1:2000",
            "opencode.db#keepalive:10:2:4000",
            "opencode.db#keepalive:10:3:6000",
        ]

        # Removing active ledger invalidates cached entries while preserving rotated .1 records
        active_path.unlink()
        fourth_load = SQLiteProcessor.load_session_messages(conn, "ses_main")
        assert [i.file_name for i in fourth_load] == [
            "ses_main",
            "opencode.db#keepalive:10:1:2000",
        ]
    finally:
        conn.close()


def test_handles_missing_ledger_malformed_lines_and_in_memory_db_gracefully(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "opencode.db"
    _create_v2_db(db_path)
    _insert_v2_assistant_turn(
        db_path,
        msg_id="msg_a1",
        session_id="ses_main",
        seq=1,
        created_ms=1000,
        completed_ms=2000,
    )

    conn = sqlite3.connect(db_path)
    try:
        # 1) Missing keepalive directory/files
        without_ledger = SQLiteProcessor.load_session_messages(conn, "ses_main")
        assert [(i.agent, i.time_data.created) for i in without_ledger] == [
            ("build", 1000)
        ]

        # 2) Ledger with blank lines, non-object JSON, missing required fields, and truncated trailing write
        active_path = tmp_path / "storage" / "plugin" / "keepalive" / "replays-v2.jsonl"
        active_path.parent.mkdir(parents=True, exist_ok=True)
        valid_record = {
            "v": 1,
            "at": 3000,
            "completedAt": 3500,
            "latencyMs": 500,
            "sessionID": "ses_main",
            "agent": "build",
            "providerID": "",
            "modelID": "",
            "gapId": 1,
            "seq": 1,
            "cap": 9,
            "checkpoint": "message_start",
            "inputTokens": 2,
            "outputTokens": 0,
            "cacheRead": 1000,
            "cacheWrite": 0,
        }
        active_path.write_text(
            "\n"
            + "[1, 2, 3]\n"
            + json.dumps({"v": 1, "at": 2500})
            + "\n"
            + json.dumps({"v": 2, "sessionID": "ses_main", "at": 2600, "cacheRead": 500})
            + "\n"
            + json.dumps({"v": True, "sessionID": "ses_main", "at": 2700, "cacheRead": 500})
            + "\n"
            + '{"v": 1, "sessionID": "ses_main", "at": Infinity, "cacheRead": 500}\n'
            + json.dumps({"v": 1, "sessionID": "ses_main", "at": 99999999999999999999, "cacheRead": 500})
            + "\n"
            + json.dumps({"v": 1, "sessionID": "ses_main", "at": 2800, "completedAt": 99999999999999999999, "cacheRead": 500})
            + "\n"
            + json.dumps({"v": 1, "sessionID": "ses_main", "at": "not-an-int"})
            + "\n"
            + json.dumps(valid_record)
            + "\n"
            + '{"v":1,"sessionID":"ses_main","at":9000,"inputTok',
            encoding="utf-8",
        )

        with_partial_ledger = SQLiteProcessor.load_session_messages(conn, "ses_main")
        assert [(i.agent, i.model_id, i.provider_id, i.time_data.created) for i in with_partial_ledger] == [
            ("build", "claude-opus-5.5", "github-copilot", 1000),
            ("keepalive", "unknown", None, 3000),
        ]
    finally:
        conn.close()

    # 3) Transient :memory: SQLite connection skips filesystem lookup cleanly
    mem_conn = sqlite3.connect(":memory:")
    try:
        mem_conn.executescript(
            """
            CREATE TABLE session_v2 (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                parent_id TEXT,
                slug TEXT NOT NULL,
                directory TEXT NOT NULL,
                title TEXT NOT NULL,
                version TEXT NOT NULL,
                compact_offset INTEGER,
                compact_summary TEXT,
                agent TEXT,
                model TEXT,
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
        mem_conn.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "msg_mem_1",
                "ses_mem",
                1,
                "assistant",
                500,
                900,
                json.dumps(
                    {
                        "time": {"created": 500, "completed": 900},
                        "agent": "build",
                        "model": {"providerID": "openai", "id": "gpt-5.4"},
                        "finish": "stop",
                        "tokens": {"input": 10, "output": 5, "cache": {"read": 0, "write": 0}},
                        "content": [],
                    }
                ),
            ),
        )
        mem_messages = SQLiteProcessor.load_session_messages(mem_conn, "ses_mem")
        assert [(m.agent, m.model_id) for m in mem_messages] == [("build", "gpt-5.4")]
    finally:
        mem_conn.close()



def test_first_chunk_zero_token_replay_backfills_cache_and_renders_everywhere(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "opencode.db"
    _create_v2_db(db_path)
    _insert_v2_assistant_turn(
        db_path,
        msg_id="msg_carbon",
        session_id="ses_main",
        seq=1,
        created_ms=1794423740000,
        completed_ms=1794423742000,
        agent="build_peer",
        model_id="gemini-4-carbon",
        input_tokens=9240,
        output_tokens=287,
        cache_read=46474,
        cache_write=0,
    )
    replay_path = tmp_path / "storage" / "plugin" / "keepalive" / "replays-v2.jsonl"
    _write_jsonl_lines(
        replay_path,
        [
            {
                "v": 1,
                "at": 1794423749074,
                "completedAt": 1794423756216,
                "latencyMs": 7142,
                "sessionID": "ses_main",
                "agent": "build_peer",
                "providerID": "github-copilot",
                "modelID": "gemini-4-carbon",
                "api": "chat",
                "gapId": 46,
                "seq": 1,
                "cap": 18,
                "status": 200,
                "checkpoint": "first-chunk",
                "inputTokens": 0,
                "outputTokens": 0,
                "cacheRead": 0,
                "cacheWrite": 0,
            }
        ],
    )

    models_path = Path(__file__).parents[2] / "ocmonitor" / "models.json"
    config_path = tmp_path / "ocmonitor-config.toml"
    config_path.write_text(
        "[models]\n"
        f'config_file = "{models_path}"\n'
        "remote_fallback = false\n"
        'user_file = ""\n',
        encoding="utf-8",
    )
    pricing = ConfigManager(str(config_path)).load_pricing_data(no_remote=True)
    carbon_pricing = pricing["github-copilot/gemini-4-carbon"]
    assert (
        carbon_pricing.input,
        carbon_pricing.output,
        carbon_pricing.cache_write,
        carbon_pricing.cache_read,
        carbon_pricing.context_window,
        carbon_pricing.session_quota,
    ) == (
        Decimal("2"),
        Decimal("10"),
        Decimal("0.0"),
        Decimal("0.1"),
        1048576,
        Decimal("5.0"),
    )

    workflow = SQLiteProcessor.get_workflow_by_id("ses_main", db_path)
    assert workflow is not None
    session = workflow["main_session"]
    keepalive = [item for item in session.files if item.agent == "keepalive"]
    assert len(keepalive) == 1
    assert keepalive[0].tokens.cache_read == 55714
    assert keepalive[0].tokens.input == 0
    assert set(session.get_agent_model_breakdown(pricing)) >= {
        "keepalive::github-copilot/gemini-4-carbon"
    }
    assert keepalive[0].calculate_cost(pricing) == Decimal("0.0055714")

    monitor = LiveMonitor(pricing_data=pricing, init_from_db=False)
    descriptors = monitor._describe_recent_turns(workflow)
    keepalive_turn = next(turn for turn in descriptors if turn["agent"] == "keepalive")
    assert keepalive_turn["tokens_cache_read"] == 55714
    assert keepalive_turn["tokens_input"] == 0
    table = monitor._build_recent_turn_picker_table(descriptors, "Recent Turns")
    by_header = {column.header: column._cells for column in table.columns}
    assert by_header["Cache Read"][0] == "55,714"
    assert by_header["Input"][0] == "0"
    assert by_header["Preview"][0].plain == (
        "A: [keepalive 1/18] (build_peer, abort=first-chunk)"
    )

    output = StringIO()
    console = Console(
        file=output, width=220, height=60, theme=get_theme(), color_system=None
    )
    console.print(table)
    assert "[keepalive 1/18] (build_peer, abort=first-chunk)" in output.getvalue()
    dashboard = DashboardUI(console=console)

    def render_summary(tool_rows: list[ModelToolUsage]) -> str:
        output.seek(0)
        output.truncate()
        console.print(
            dashboard.create_dashboard_layout(
                session,
                session.files[-1],
                pricing,
                tool_stats_by_model=tool_rows,
            )
        )
        return output.getvalue()

    single_model_summary = render_summary(
        [ModelToolUsage(model_name="gemini-4-carbon", agent_name="build_peer")]
    )
    assert "keepalive" in single_model_summary
    assert "55,714" in single_model_summary

    multi_model_summary = render_summary(
        [
            ModelToolUsage(model_name="gemini-4-carbon", agent_name="build_peer"),
            ModelToolUsage(model_name="gemini-4-argon", agent_name="build_peer"),
        ]
    )
    assert "keepalive" in multi_model_summary
    assert "55,714" in multi_model_summary
