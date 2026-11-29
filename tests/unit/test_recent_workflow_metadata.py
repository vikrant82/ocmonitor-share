import json
import sqlite3
import time

import pytest
from click.testing import CliRunner

from ocmonitor.cli import cli
from ocmonitor.utils.sqlite_utils import SQLiteProcessor


def _create_recent_workflow_database(db_path, schema, now_ms):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE project (id TEXT PRIMARY KEY, worktree TEXT, name TEXT)"
    )
    conn.execute(
        "INSERT INTO project VALUES (?, ?, ?)",
        ("project", "/workspace/demo-app", "demo-app"),
    )

    if schema == "v1":
        conn.executescript(
            """
            CREATE TABLE session (
                id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT,
                title TEXT, time_created INTEGER NOT NULL
            );
            CREATE TABLE message (
                id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER,
                data TEXT NOT NULL
            );
            """
        )
    else:
        conn.executescript(
            """
            CREATE TABLE session_v2 (
                id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT,
                title TEXT, directory TEXT, time_created INTEGER NOT NULL
            );
            CREATE TABLE session_message (
                id TEXT PRIMARY KEY, session_id TEXT, type TEXT,
                time_created INTEGER, data TEXT NOT NULL
            );
            """
        )

    parent_times = {
        "parent-60m": now_ms - 60 * 60 * 1000,
        "parent-120m": now_ms - 120 * 60 * 1000,
    }
    sessions = [
        ("parent-60m", None, parent_times["parent-60m"]),
        ("child-60m", "parent-60m", parent_times["parent-60m"] + 5_000),
        ("parent-120m", None, parent_times["parent-120m"]),
        ("child-120m", "parent-120m", parent_times["parent-120m"] + 5_000),
        ("parent-unknown", None, now_ms - 10 * 60 * 1000),
    ]
    for session_id, parent_id, created in sessions:
        if schema == "v1":
            conn.execute(
                "INSERT INTO session VALUES (?, ?, ?, ?, ?)",
                (session_id, "project", parent_id, session_id, created),
            )
        else:
            conn.execute(
                "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?)",
                (
                    session_id,
                    "project",
                    parent_id,
                    session_id,
                    "/workspace/demo-app",
                    created,
                ),
            )

    assistant_data = json.dumps({"role": "assistant", "tokens": {"input": 1}})
    message_index = 0
    for parent_id, parent_ts in parent_times.items():
        for timestamp in (parent_ts - 5_000, parent_ts):
            message_index += 1
            _insert_assistant_message(
                conn, schema, f"message-{message_index}", parent_id, timestamp, assistant_data
            )
        message_index += 1
        _insert_assistant_message(
            conn,
            schema,
            f"message-{message_index}",
            f"child-{parent_id.removeprefix('parent-')}",
            parent_ts + 5_000,
            assistant_data,
        )
    _insert_assistant_message(
        conn, schema, "message-unknown", "parent-unknown", None, assistant_data
    )
    conn.commit()
    conn.close()
    return parent_times


def _insert_assistant_message(conn, schema, message_id, session_id, timestamp, data):
    if schema == "v1":
        conn.execute(
            "INSERT INTO message VALUES (?, ?, ?, ?)",
            (message_id, session_id, timestamp, data),
        )
    else:
        conn.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?)",
            (message_id, session_id, "assistant", timestamp, data),
        )


@pytest.mark.parametrize("schema", ["v1", "v2"])
def test_recent_picker_uses_parent_activity_time_and_preserves_unknown(
    tmp_path, schema
):
    db_path = tmp_path / f"{schema}.db"
    now_ms = int(time.time() * 1000)
    parent_times = _create_recent_workflow_database(db_path, schema, now_ms)

    recent = SQLiteProcessor.list_recent_workflow_metadata(db_path, limit=5)
    recent_by_id = {workflow["workflow_id"]: workflow for workflow in recent}
    assert recent_by_id["parent-60m"]["last_activity_ts"] == parent_times["parent-60m"]
    assert recent_by_id["parent-120m"]["last_activity_ts"] == parent_times["parent-120m"]
    assert recent_by_id["parent-unknown"]["last_activity_ts"] is None

    result = CliRunner().invoke(
        cli,
        [
            "--no-remote",
            "live",
            "--source",
            "sqlite",
            "--pick",
            "--last",
            "5",
            "--no-color",
        ],
        input="\n",
        env={"OCMONITOR_DATABASE_FILE": str(db_path), "COLUMNS": "180"},
    )
    assert result.exit_code == 0, result.output

    rendered_picker = result.output
    assert rendered_picker.index("parent-60m") < rendered_picker.index("parent-120m")
    assert rendered_picker.index("parent-120m") < rendered_picker.index("parent-unknown")
    assert "1h ago" in rendered_picker
    assert "2h ago" in rendered_picker
    assert "unknown" in rendered_picker.lower()
    assert "No workflow selected" in rendered_picker
