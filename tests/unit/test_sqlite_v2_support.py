"""Unit tests for OpenCode 2.x (session_v2 / session_message) compatibility."""

import json
import sqlite3
import time
from decimal import Decimal
from pathlib import Path

import pytest

from ocmonitor.config import ModelPricing, PathsConfig, opencode_db_path
from ocmonitor.services.agent_registry import AgentRegistry
from ocmonitor.services.live_monitor import LiveMonitor
from ocmonitor.utils.file_utils import FileProcessor
from ocmonitor.utils.sqlite_utils import SQLiteProcessor


def _create_v1_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE project (
            id TEXT PRIMARY KEY,
            worktree TEXT NOT NULL,
            name TEXT,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL
        );
        CREATE TABLE session (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            parent_id TEXT,
            slug TEXT NOT NULL,
            directory TEXT NOT NULL,
            title TEXT NOT NULL,
            version TEXT NOT NULL,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL
        );
        CREATE TABLE message (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL,
            data TEXT NOT NULL
        );
        CREATE TABLE part (
            id TEXT PRIMARY KEY,
            message_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL,
            data TEXT NOT NULL
        );
        """
    )


def _create_v2_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS project (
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



def _create_v2_turn_count_db(path: Path, sessions):
    conn = sqlite3.connect(path)
    _create_v2_schema(conn)
    now_ms = 1_000
    conn.execute(
        "INSERT INTO project VALUES (?, ?, ?, ?, ?)",
        ("proj_turn_counts", "/workspace/demo", "demo", now_ms, now_ms),
    )
    for session_id, parent_id, agent in sessions:
        conn.execute(
            "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                session_id,
                "proj_turn_counts",
                parent_id,
                session_id,
                "/workspace/demo",
                session_id,
                "2.3.0",
                None,
                None,
                agent,
                None,
                now_ms,
                now_ms,
            ),
        )
    return conn


def _insert_v2_turn_count_rows(conn: sqlite3.Connection, session_id: str, rows) -> None:
    for seq, msg_type, payload in rows:
        conn.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                f"{session_id}-m-{seq}",
                session_id,
                seq,
                msg_type,
                seq * 1_000,
                seq * 1_000,
                json.dumps(payload),
            ),
        )
    conn.commit()


def test_input_counts_v2_include_all_outcomes_and_reused_child_prompts(tmp_path):
    db_path = tmp_path / "inputs.db"
    conn = _create_v2_turn_count_db(db_path, [("root", None, "review"), ("child", "root", "explore")])
    conn.execute("ALTER TABLE session_v2 ADD COLUMN time_busy INTEGER")
    conn.execute("ALTER TABLE session_v2 ADD COLUMN time_idle INTEGER")
    conn.execute("UPDATE session_v2 SET time_busy = 20, time_idle = 10 WHERE id = 'root'")
    _insert_v2_turn_count_rows(conn, "root", [
        (1, "user", {"text": "success"}),
        (2, "assistant", {"agent": "build", "finish": "stop"}),
        (3, "idle", {"outcome": "succeeded"}),
        (4, "agent-switched", {"agent": "review"}),
        (5, "user", {"text": "failed"}),
        (6, "assistant", {"agent": "review", "finish": "error"}),
        (7, "idle", {"outcome": "failed"}),
        (8, "user", {"text": "interrupted"}),
        (9, "assistant", {"agent": "review"}),
        (10, "idle", {"outcome": "interrupted"}),
        (11, "user", {"text": "in flight"}),
    ])
    _insert_v2_turn_count_rows(conn, "child", [
        (1, "user", {"text": "first"}),
        (2, "assistant", {"agent": "explore", "finish": "stop"}),
        (3, "idle", {"outcome": "succeeded"}),
        (4, "user", {"text": "second"}),
        (5, "assistant", {"agent": "explore"}),
    ])
    conn.close()
    assert SQLiteProcessor.get_input_counts(["root", "child"], db_path) == {
        "by_agent": {"build": 1, "review": 3, "explore": 2},
        "unattributed": 0, "total": 6,
    }


def test_input_counts_v2_do_not_guess_across_synthetic_switch_or_user_boundaries(tmp_path):
    db_path = tmp_path / "boundaries.db"
    conn = _create_v2_turn_count_db(db_path, [("root", None, "latest")])
    _insert_v2_turn_count_rows(conn, "root", [
        (1, "synthetic", {"text": "system continuation"}),
        (2, "assistant", {"agent": "old", "finish": "tool-calls"}),
        (3, "user", {"text": "no response"}),
        (4, "agent-switched", {"agent": "new"}),
        (5, "user", {"text": "mixed"}),
        (6, "assistant", {"agent": "build", "finish": "tool-calls"}),
        (7, "synthetic", {"text": "continue"}),
        (8, "assistant", {"agent": "review", "finish": "stop"}),
        (9, "idle", {"outcome": "succeeded"}),
        (10, "user", {"text": "orphan before empty"}),
        (11, "user", {"text": ""}),
        (12, "assistant", {"agent": "empty-target"}),
        (13, "user", {"text": "active"}),
        (14, "agent-switched", {"agent": "latest"}),
    ])
    conn.close()
    assert SQLiteProcessor.get_input_counts(["root"], db_path) == {
        "by_agent": {}, "unattributed": 4, "total": 4,
    }


def test_input_counts_v2_agent_attachment_only_is_counted_unattributed(tmp_path):
    db_path = tmp_path / "agent-attachment.db"
    conn = _create_v2_turn_count_db(db_path, [("root", None, "build")])
    _insert_v2_turn_count_rows(
        conn,
        "root",
        [(1, "user", {"text": "", "agents": [{"name": "review"}]})],
    )
    conn.close()

    assert SQLiteProcessor.get_input_counts(["root"], db_path) == {
        "by_agent": {}, "unattributed": 1, "total": 1,
    }


def test_input_counts_v2_empty_agent_attachments_are_not_substantive(tmp_path):
    db_path = tmp_path / "empty-agent-attachments.db"
    conn = _create_v2_turn_count_db(db_path, [("root", None, "build")])
    _insert_v2_turn_count_rows(
        conn,
        "root",
        [(1, "user", {"text": "", "agents": []})],
    )
    conn.close()

    assert SQLiteProcessor.get_input_counts(["root"], db_path) == {
        "by_agent": {}, "unattributed": 0, "total": 0,
    }


def test_input_counts_v2_skill_attachment_only_is_counted_unattributed(tmp_path):
    db_path = tmp_path / "skill-attachment.db"
    conn = _create_v2_turn_count_db(db_path, [("root", None, "build")])
    _insert_v2_turn_count_rows(
        conn,
        "root",
        [(1, "user", {"text": "", "skills": [{"id": "skill_example", "name": "example"}]})],
    )
    conn.close()

    assert SQLiteProcessor.get_input_counts(["root"], db_path) == {
        "by_agent": {}, "unattributed": 1, "total": 1,
    }


def test_input_counts_v2_empty_skill_attachments_are_not_substantive(tmp_path):
    db_path = tmp_path / "empty-skill-attachments.db"
    conn = _create_v2_turn_count_db(db_path, [("root", None, "build")])
    _insert_v2_turn_count_rows(
        conn,
        "root",
        [(1, "user", {"text": "", "skills": []})],
    )
    conn.close()

    assert SQLiteProcessor.get_input_counts(["root"], db_path) == {
        "by_agent": {}, "unattributed": 0, "total": 0,
    }


def test_input_counts_v2_malformed_skill_attachments_are_unavailable(tmp_path):
    db_path = tmp_path / "malformed-skill-attachments.db"
    conn = _create_v2_turn_count_db(db_path, [("root", None, "build")])
    _insert_v2_turn_count_rows(
        conn,
        "root",
        [(1, "user", {"text": "", "skills": {"id": "skill_example"}})],
    )
    conn.close()

    assert SQLiteProcessor.get_input_counts(["root"], db_path) is None


def test_input_counts_v2_skill_attachment_uses_assistant_agent_evidence(tmp_path):
    db_path = tmp_path / "skill-attachment-attributed.db"
    conn = _create_v2_turn_count_db(db_path, [("root", None, "build")])
    _insert_v2_turn_count_rows(
        conn,
        "root",
        [
            (1, "user", {"text": "", "skills": [{"id": "skill_example", "name": "example"}]}),
            (2, "assistant", {"agent": "review"}),
        ],
    )
    conn.close()

    assert SQLiteProcessor.get_input_counts(["root"], db_path) == {
        "by_agent": {"review": 1}, "unattributed": 0, "total": 1,
    }


def test_input_counts_v2_skill_only_input_after_overflow_is_unavailable(tmp_path):
    db_path = tmp_path / "skill-attachment-overflow.db"
    conn = _create_v2_turn_count_db(db_path, [("root", None, "build")])
    _insert_v2_turn_count_rows(
        conn,
        "root",
        [
            (1, "compaction", {"reason": "auto"}),
            (2, "user", {"text": "", "skills": [{"id": "skill_example", "name": "example"}]}),
        ],
    )
    conn.execute(
        "CREATE TABLE part (id TEXT, message_id TEXT, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT)"
    )
    conn.execute(
        "INSERT INTO part VALUES ('p', 'root-m-1', 'root', 1, 1, ?)",
        (json.dumps({"type": "compaction", "auto": True, "overflow": True}),),
    )
    conn.commit()
    conn.close()

    assert SQLiteProcessor.get_input_counts(["root"], db_path) is None


def test_input_counts_v2_file_only_and_unknown_target(tmp_path):
    db_path = tmp_path / "files.db"
    conn = _create_v2_turn_count_db(db_path, [("root", None, "build")])
    _insert_v2_turn_count_rows(conn, "root", [
        (1, "user", {"text": "", "files": [{"mime": "image/png", "data": "AA==", "source": {"type": "inline"}}]}),
        (2, "assistant", {"agent": "build"}),
        (3, "idle", {"outcome": "failed"}),
        (4, "compaction", {}),
        (5, "synthetic", {"text": "generated"}),
        (6, "user", {"text": "unknown"}),
        (7, "assistant", {"agent": {"unsupported": "shape"}}),
    ])
    conn.close()
    assert SQLiteProcessor.get_input_counts(["root"], db_path) == {
        "by_agent": {"build": 1}, "unattributed": 1, "total": 2,
    }


def test_input_counts_v2_migrated_and_resumed_without_relying_on_idle(tmp_path):
    db_path = tmp_path / "migration.db"
    conn = _create_v2_turn_count_db(db_path, [("root", None, "review")])
    _insert_v2_turn_count_rows(conn, "root", [
        (0, "user", {"text": "old"}),
        (1, "assistant", {"agent": "build", "finish": "stop"}),
        (2, "user", {"text": "old failed"}),
        (3, "assistant", {"agent": "review", "finish": "error"}),
        (4, "system", {"text": "migration notice"}),
        (5, "user", {"text": "resumed"}),
        (6, "assistant", {"agent": "review"}),
        (7, "idle", {"outcome": "succeeded"}),
    ])
    conn.close()
    assert SQLiteProcessor.get_input_counts(["root"], db_path) == {
        "by_agent": {"build": 1, "review": 2}, "unattributed": 0, "total": 3,
    }


def test_input_counts_migration_with_retained_overflow_marker_is_unavailable(tmp_path):
    db_path = tmp_path / "migration-overflow.db"
    conn = _create_v2_turn_count_db(db_path, [("root", None, "build")])
    _insert_v2_turn_count_rows(conn, "root", [
        (0, "user", {"text": "original"}),
        (1, "compaction", {"reason": "auto"}),
        (2, "user", {"text": "original"}),
    ])
    conn.execute("CREATE TABLE part (id TEXT, message_id TEXT, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT)")
    conn.execute("INSERT INTO part VALUES ('p', 'root-m-1', 'root', 1, 1, ?)", (json.dumps({"type": "compaction", "auto": True, "overflow": True}),))
    conn.commit()
    conn.close()
    assert SQLiteProcessor.get_input_counts(["root"], db_path) is None


def test_input_counts_migration_with_lost_auto_compaction_provenance_is_unavailable(tmp_path):
    db_path = tmp_path / "migration-lost-overflow.db"
    conn = _create_v2_turn_count_db(db_path, [("root", None, "build")])
    conn.execute("UPDATE session_v2 SET version = '1.18.32'")
    _insert_v2_turn_count_rows(conn, "root", [
        (0, "user", {"text": "original"}),
        (1, "assistant", {"agent": "build"}),
        (2, "compaction", {"reason": "auto", "status": "completed"}),
        (3, "user", {"text": "original"}),
    ])
    conn.close()
    assert SQLiteProcessor.get_input_counts(["root"], db_path) is None


def test_input_counts_migration_with_known_nonoverflow_compaction_remains_available(tmp_path):
    db_path = tmp_path / "migration-nonoverflow.db"
    conn = _create_v2_turn_count_db(db_path, [("root", None, "build")])
    conn.execute("UPDATE session_v2 SET version = '1.18.32'")
    _insert_v2_turn_count_rows(conn, "root", [
        (0, "user", {"text": "first"}),
        (1, "assistant", {"agent": "build"}),
        (2, "compaction", {"reason": "auto", "status": "completed"}),
        (3, "user", {"text": "second"}),
        (4, "assistant", {"agent": "build"}),
    ])
    conn.execute("CREATE TABLE part (id TEXT, message_id TEXT, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT)")
    conn.execute("INSERT INTO part VALUES ('p', 'root-m-2', 'root', 1, 1, ?)", (json.dumps({"type": "compaction", "auto": True, "overflow": False}),))
    conn.commit()
    conn.close()
    assert SQLiteProcessor.get_input_counts(["root"], db_path) == {
        "by_agent": {"build": 2}, "unattributed": 0, "total": 2,
    }


def test_input_counts_migration_overflow_without_later_user_keeps_original(tmp_path):
    db_path = tmp_path / "migration-overflow-pending.db"
    conn = _create_v2_turn_count_db(db_path, [("root", None, "build")])
    _insert_v2_turn_count_rows(conn, "root", [
        (0, "user", {"text": "original"}),
        (1, "assistant", {"agent": "build"}),
        (2, "compaction", {"reason": "auto"}),
    ])
    conn.execute("CREATE TABLE part (id TEXT, message_id TEXT, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT)")
    conn.execute("INSERT INTO part VALUES ('p', 'root-m-2', 'root', 1, 1, ?)", (json.dumps({"type": "compaction", "auto": True, "overflow": True}),))
    conn.commit()
    conn.close()
    assert SQLiteProcessor.get_input_counts(["root"], db_path) == {
        "by_agent": {"build": 1}, "unattributed": 0, "total": 1,
    }


def test_input_counts_v2_missing_active_status_does_not_infer_current_agent(tmp_path):
    db_path = tmp_path / "unknown-status.db"
    conn = _create_v2_turn_count_db(db_path, [("root", None, "review")])
    _insert_v2_turn_count_rows(conn, "root", [(0, "user", {"text": "old unresolved"})])
    conn.close()
    assert SQLiteProcessor.get_input_counts(["root"], db_path) == {
        "by_agent": {}, "unattributed": 1, "total": 1,
    }


def test_input_counts_v2_idle_status_does_not_infer_current_agent(tmp_path):
    db_path = tmp_path / "idle-status.db"
    conn = _create_v2_turn_count_db(db_path, [("root", None, "review")])
    conn.execute("ALTER TABLE session_v2 ADD COLUMN time_busy INTEGER")
    conn.execute("ALTER TABLE session_v2 ADD COLUMN time_idle INTEGER")
    conn.execute("UPDATE session_v2 SET time_busy = 10, time_idle = 20")
    _insert_v2_turn_count_rows(conn, "root", [(0, "user", {"text": "old unresolved"})])
    conn.close()
    assert SQLiteProcessor.get_input_counts(["root"], db_path) == {
        "by_agent": {}, "unattributed": 1, "total": 1,
    }


def test_input_counts_v2_omit_unprojected_inbox_without_guessing_deduplication(tmp_path):
    db_path = tmp_path / "inbox.db"
    conn = _create_v2_turn_count_db(db_path, [("root", None, "build")])
    _insert_v2_turn_count_rows(conn, "root", [
        (1, "user", {"text": "projected"}),
        (2, "assistant", {"agent": "build"}),
    ])
    conn.execute("CREATE TABLE session_inbox (id TEXT, session_id TEXT, type TEXT, payload TEXT, delivery TEXT)")
    conn.execute("INSERT INTO session_inbox VALUES ('pending', 'root', 'user', ?, 'queue')", (json.dumps({"text": "queued"}),))
    conn.commit()
    conn.close()
    assert SQLiteProcessor.get_input_counts(["root"], db_path) == {
        "by_agent": {"build": 1}, "unattributed": 0, "total": 1,
    }


def test_v2_completed_turn_counts_collapses_synthetic_continuations_and_counts_reused_child_prompts(
    tmp_path,
):
    db_path = tmp_path / "v2_synthetic_continuations.db"
    conn = _create_v2_turn_count_db(
        db_path,
        [("root", None, "build"), ("child", "root", "explore")],
    )
    _insert_v2_turn_count_rows(
        conn,
        "root",
        [
            (1, "idle", {"outcome": "succeeded"}),
            (2, "user", {"text": "Root prompt", "files": [], "agents": []}),
            (3, "assistant", {"agent": "build", "finish": "stop", "content": [{"type": "text", "text": "First response"}]}),
            (4, "synthetic", {"text": "Continue after background completion"}),
            (5, "assistant", {"agent": "build", "finish": "tool-calls", "content": [{"type": "tool", "id": "call-1", "name": "shell", "state": {"status": "completed"}}]}),
            (6, "assistant", {"agent": "build", "finish": "stop", "content": [{"type": "text", "text": "Second response"}]}),
            (7, "synthetic", {"text": "Continue after another completion"}),
            (8, "assistant", {"agent": "build", "finish": "stop", "content": [{"type": "text", "text": "Final response"}]}),
            (9, "idle", {"outcome": "succeeded"}),
        ],
    )
    _insert_v2_turn_count_rows(
        conn,
        "child",
        [
            (1, "user", {"text": "Child prompt one", "files": [], "agents": []}),
            (2, "assistant", {"agent": "explore", "finish": "stop", "content": [{"type": "text", "text": "Child response one"}]}),
            (3, "idle", {"outcome": "succeeded"}),
            (4, "user", {"text": "Child prompt two", "files": [], "agents": []}),
            (5, "assistant", {"agent": "explore", "finish": "stop", "content": [{"type": "text", "text": "Child response two"}]}),
            (6, "idle", {"outcome": "succeeded"}),
        ],
    )
    conn.close()

    assert SQLiteProcessor.get_completed_turn_counts(["root", "child"], db_path) == {
        "build": 1,
        "explore": 2,
    }


def test_v2_completed_turn_counts_fails_closed_for_multiple_real_users_in_one_segment(tmp_path):
    db_path = tmp_path / "v2_multiple_users.db"
    conn = _create_v2_turn_count_db(db_path, [("root", None, "build")])
    _insert_v2_turn_count_rows(
        conn,
        "root",
        [
            (1, "idle", {"outcome": "succeeded"}),
            (2, "user", {"text": "First prompt", "files": [], "agents": []}),
            (3, "user", {"text": "Second prompt", "files": [], "agents": []}),
            (4, "assistant", {"agent": "build", "finish": "stop", "content": []}),
            (5, "idle", {"outcome": "succeeded"}),
        ],
    )
    conn.close()

    assert SQLiteProcessor.get_completed_turn_counts(["root"], db_path) is None



def test_v2_completed_turn_counts_rejects_terminals_before_the_user(tmp_path):
    db_path = tmp_path / "v2_terminals_before_user.db"
    conn = _create_v2_turn_count_db(db_path, [("root", None, "build")])
    _insert_v2_turn_count_rows(
        conn,
        "root",
        [
            (1, "idle", {"outcome": "succeeded"}),
            (2, "assistant", {"agent": "build", "finish": "stop", "content": []}),
            (3, "synthetic", {"text": "Continue after background completion"}),
            (4, "assistant", {"agent": "build", "finish": "stop", "content": []}),
            (5, "user", {"text": "Later prompt", "files": [], "agents": []}),
            (6, "idle", {"outcome": "succeeded"}),
        ],
    )
    conn.close()

    assert SQLiteProcessor.get_completed_turn_counts(["root"], db_path) is None


def test_v2_completed_turn_counts_rejects_background_started_before_user(tmp_path):
    db_path = tmp_path / "v2_background_before_user.db"
    conn = _create_v2_turn_count_db(db_path, [("root", None, "build")])
    _insert_v2_turn_count_rows(
        conn,
        "root",
        [
            (1, "idle", {"outcome": "succeeded"}),
            (
                2,
                "assistant",
                {
                    "agent": "build",
                    "finish": "tool-calls",
                    "content": [{"type": "tool", "state": {"status": "running"}}],
                },
            ),
            (3, "user", {"text": "Later prompt", "files": [], "agents": []}),
            (4, "assistant", {"agent": "build", "finish": "stop", "content": []}),
            (5, "idle", {"outcome": "succeeded"}),
        ],
    )
    conn.close()

    assert SQLiteProcessor.get_completed_turn_counts(["root"], db_path) is None


def test_v2_completed_turn_counts_rejects_collapse_with_malformed_and_valid_synthetics(
    tmp_path,
):
    db_path = tmp_path / "v2_mixed_synthetic_separators.db"
    conn = _create_v2_turn_count_db(db_path, [("root", None, "build")])
    _insert_v2_turn_count_rows(
        conn,
        "root",
        [
            (1, "idle", {"outcome": "succeeded"}),
            (2, "user", {"text": "Prompt", "files": [], "agents": []}),
            (3, "assistant", {"agent": "build", "finish": "stop", "content": []}),
            (4, "synthetic", {"text": None}),
            (5, "synthetic", {"text": "Valid continuation"}),
            (6, "assistant", {"agent": "build", "finish": "stop", "content": []}),
            (7, "idle", {"outcome": "succeeded"}),
        ],
    )
    conn.close()

    assert SQLiteProcessor.get_completed_turn_counts(["root"], db_path) is None


@pytest.mark.parametrize(
    "synthetic_payload",
    [{}, {"text": None}, {"text": {"unexpected": "shape"}}],
    ids=["missing-text", "null-text", "non-string-text"],
)
def test_v2_completed_turn_counts_rejects_malformed_synthetic_separator(
    tmp_path, synthetic_payload
):
    db_path = tmp_path / "v2_malformed_synthetic.db"
    conn = _create_v2_turn_count_db(db_path, [("root", None, "build")])
    _insert_v2_turn_count_rows(
        conn,
        "root",
        [
            (1, "idle", {"outcome": "succeeded"}),
            (2, "user", {"text": "Prompt", "files": [], "agents": []}),
            (3, "assistant", {"agent": "build", "finish": "stop", "content": []}),
            (4, "synthetic", synthetic_payload),
            (5, "assistant", {"agent": "build", "finish": "stop", "content": []}),
            (6, "idle", {"outcome": "succeeded"}),
        ],
    )
    conn.close()

    assert SQLiteProcessor.get_completed_turn_counts(["root"], db_path) is None


def test_v2_completed_turn_counts_accepts_empty_text_synthetic_separator(tmp_path):
    db_path = tmp_path / "v2_empty_text_synthetic.db"
    conn = _create_v2_turn_count_db(db_path, [("root", None, "build")])
    _insert_v2_turn_count_rows(
        conn,
        "root",
        [
            (1, "idle", {"outcome": "succeeded"}),
            (2, "user", {"text": "Prompt", "files": [], "agents": []}),
            (3, "assistant", {"agent": "build", "finish": "stop", "content": []}),
            (4, "synthetic", {"text": ""}),
            (5, "assistant", {"agent": "build", "finish": "stop", "content": []}),
            (6, "idle", {"outcome": "succeeded"}),
        ],
    )
    conn.close()

    assert SQLiteProcessor.get_completed_turn_counts(["root"], db_path) == {"build": 1}


def test_v2_completed_turn_counts_keeps_multiple_terminal_assistants_without_continuation_ambiguous(
    tmp_path,
):
    db_path = tmp_path / "v2_no_continuation.db"
    conn = _create_v2_turn_count_db(db_path, [("root", None, "build")])
    _insert_v2_turn_count_rows(
        conn,
        "root",
        [
            (1, "idle", {"outcome": "succeeded"}),
            (2, "user", {"text": "Prompt", "files": [], "agents": []}),
            (3, "assistant", {"agent": "build", "finish": "stop", "content": []}),
            (4, "assistant", {"agent": "build", "finish": "stop", "content": []}),
            (5, "idle", {"outcome": "succeeded"}),
        ],
    )
    conn.close()

    assert SQLiteProcessor.get_completed_turn_counts(["root"], db_path) is None


def test_v2_completed_turn_counts_keeps_mixed_terminal_agents_ambiguous_despite_continuation(
    tmp_path,
):
    db_path = tmp_path / "v2_mixed_terminal_agents.db"
    conn = _create_v2_turn_count_db(db_path, [("root", None, "build")])
    _insert_v2_turn_count_rows(
        conn,
        "root",
        [
            (1, "idle", {"outcome": "succeeded"}),
            (2, "user", {"text": "Prompt", "files": [], "agents": []}),
            (3, "assistant", {"agent": "build", "finish": "stop", "content": []}),
            (4, "synthetic", {"text": "Continue"}),
            (5, "assistant", {"agent": "review", "finish": "stop", "content": []}),
            (6, "idle", {"outcome": "succeeded"}),
        ],
    )
    conn.close()

    assert SQLiteProcessor.get_completed_turn_counts(["root"], db_path) is None


def test_input_counts_v1_agent_part_without_text_uses_message_target(tmp_path):
    db_path = tmp_path / "v1-agent-attachment.db"
    conn = sqlite3.connect(db_path)
    _create_v1_schema(conn)
    conn.execute(
        "INSERT INTO project VALUES (?, ?, ?, ?, ?)",
        ("project", "/workspace/demo", "demo", 1, 1),
    )
    conn.execute(
        "INSERT INTO session VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("root", "project", None, "root", "/workspace/demo", "Root", "1.18.32", 1, 1),
    )
    conn.execute(
        "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
        (
            "user-agent-only", "root", 2, 2,
            json.dumps({
                "id": "user-agent-only", "sessionID": "root", "role": "user",
                "agent": "build", "model": {"providerID": "anthropic", "modelID": "sonnet"},
                "time": {"created": 2},
            }),
        ),
    )
    conn.execute(
        "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
        (
            "agent-part", "user-agent-only", "root", 2, 2,
            json.dumps({
                "id": "agent-part", "sessionID": "root", "messageID": "user-agent-only",
                "type": "agent", "name": "review",
                "source": {"value": "@review", "start": 0, "end": 7},
            }),
        ),
    )
    conn.commit()
    conn.close()

    assert SQLiteProcessor.get_input_counts(["root"], db_path) == {
        "by_agent": {"build": 1}, "unattributed": 0, "total": 1,
    }


def _populate_v1_workflow(db_path: Path, now_ms: int) -> None:
    conn = sqlite3.connect(db_path)
    _create_v1_schema(conn)
    conn.execute(
        "INSERT INTO project VALUES (?, ?, ?, ?, ?)",
        ("proj_1", "/workspace/demo-app", "demo-app", now_ms - 10000, now_ms),
    )
    conn.execute(
        "INSERT INTO session VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "ses_root",
            "proj_1",
            None,
            "root",
            "/workspace/demo-app",
            "Root Session",
            "1.18.32",
            now_ms - 9000,
            now_ms - 1000,
        ),
    )
    conn.execute(
        "INSERT INTO session VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "ses_child",
            "proj_1",
            "ses_root",
            "child",
            "/workspace/demo-app",
            "Child Worker",
            "1.18.32",
            now_ms - 8000,
            now_ms - 2000,
        ),
    )
    # Root user + assistant + parts
    conn.execute(
        "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
        (
            "msg_u1",
            "ses_root",
            now_ms - 8500,
            now_ms - 8500,
            json.dumps({"role": "user", "agent": "build"}),
        ),
    )
    conn.execute(
        "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
        (
            "prt_u1",
            "msg_u1",
            "ses_root",
            now_ms - 8500,
            now_ms - 8500,
            json.dumps({"type": "text", "text": "Inspect repo"}),
        ),
    )
    conn.execute(
        "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
        (
            "msg_a1",
            "ses_root",
            now_ms - 8000,
            now_ms - 7000,
            json.dumps(
                {
                    "role": "assistant",
                    "parentID": "msg_u1",
                    "agent": "build",
                    "modelID": "claude-sonnet-4-5",
                    "providerID": "anthropic",
                    "cost": 0.015,
                    "finish": "stop",
                    "tokens": {
                        "input": 1000,
                        "output": 300,
                        "cache": {"read": 500, "write": 100},
                    },
                    "time": {"created": now_ms - 8000, "completed": now_ms - 7000},
                    "path": {"cwd": "/workspace/demo-app", "root": "/workspace/demo-app"},
                }
            ),
        ),
    )
    conn.execute(
        "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
        (
            "prt_t1",
            "msg_a1",
            "ses_root",
            now_ms - 7800,
            now_ms - 7500,
            json.dumps(
                {
                    "type": "tool",
                    "tool": "read",
                    "state": {"status": "completed", "input": {"filePath": "README.md"}},
                    "metadata": {"providerExecuted": True},
                }
            ),
        ),
    )
    # Child user + assistant
    conn.execute(
        "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
        (
            "msg_u2",
            "ses_child",
            now_ms - 6500,
            now_ms - 6500,
            json.dumps({"role": "user", "agent": "implementer"}),
        ),
    )
    conn.execute(
        "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
        (
            "prt_u2",
            "msg_u2",
            "ses_child",
            now_ms - 6500,
            now_ms - 6500,
            json.dumps({"type": "text", "text": "Run task"}),
        ),
    )
    conn.execute(
        "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
        (
            "msg_a2",
            "ses_child",
            now_ms - 6000,
            now_ms - 5000,
            json.dumps(
                {
                    "role": "assistant",
                    "parentID": "msg_u2",
                    "agent": "implementer",
                    "modelID": "gpt-5.4",
                    "providerID": "openai",
                    "cost": 0.005,
                    "finish": "stop",
                    "tokens": {
                        "input": 400,
                        "output": 200,
                        "cache": {"read": 50, "write": 0},
                    },
                    "time": {"created": now_ms - 6000, "completed": now_ms - 5000},
                    "path": {"cwd": "/workspace/demo-app", "root": "/workspace/demo-app"},
                }
            ),
        ),
    )
    conn.commit()
    conn.close()


def _populate_v2_workflow(db_path: Path, now_ms: int) -> None:
    conn = sqlite3.connect(db_path)
    _create_v2_schema(conn)
    conn.execute(
        "INSERT INTO project VALUES (?, ?, ?, ?, ?)",
        ("proj_1", "/workspace/demo-app", None, now_ms - 10000, now_ms),
    )
    conn.execute(
        "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "ses_root",
            "proj_1",
            None,
            "root",
            "/workspace/demo-app",
            "Root Session",
            "2.1.4",
            None,
            None,
            "build",
            json.dumps({"providerID": "anthropic", "id": "claude-sonnet-4-5"}),
            now_ms - 9000,
            now_ms - 1000,
        ),
    )
    conn.execute(
        "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "ses_child",
            "proj_1",
            "ses_root",
            "child",
            "/workspace/demo-app",
            "Child Worker",
            "2.1.4",
            None,
            None,
            "implementer",
            json.dumps({"providerID": "openai", "id": "gpt-5.4"}),
            now_ms - 8000,
            now_ms - 2000,
        ),
    )
    # Root turn in session_message
    conn.execute(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "msg_u1",
            "ses_root",
            1,
            "user",
            now_ms - 8500,
            now_ms - 8500,
            json.dumps(
                {
                    "time": {"created": now_ms - 8500},
                    "text": "Inspect repo",
                    "files": [],
                    "agents": [],
                }
            ),
        ),
    )
    conn.execute(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "msg_a1",
            "ses_root",
            2,
            "assistant",
            now_ms - 8000,
            now_ms - 7000,
            json.dumps(
                {
                    "time": {"created": now_ms - 8000, "completed": now_ms - 7000},
                    "agent": "build",
                    "model": {"providerID": "anthropic", "id": "claude-sonnet-4-5"},
                    "cost": 0.015,
                    "finish": "stop",
                    "tokens": {
                        "input": 1000,
                        "output": 300,
                        "reasoning": 0,
                        "cache": {"read": 500, "write": 100},
                    },
                    "content": [
                        {
                            "type": "tool",
                            "id": "call_1",
                            "name": "read",
                            "executed": True,
                            "state": {
                                "status": "completed",
                                "time": {"start": now_ms - 7900, "end": now_ms - 7500},
                                "input": {"filePath": "README.md"},
                                "output": "readme contents",
                            },
                        },
                        {"type": "text", "text": "Inspection complete."},
                    ],
                }
            ),
        ),
    )
    conn.execute(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "msg_idle1",
            "ses_root",
            3,
            "idle",
            now_ms - 6900,
            now_ms - 6900,
            json.dumps({"time": {"created": now_ms - 6900}, "outcome": "succeeded"}),
        ),
    )
    # Child turn in session_message
    conn.execute(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "msg_u2",
            "ses_child",
            1,
            "user",
            now_ms - 6500,
            now_ms - 6500,
            json.dumps(
                {
                    "time": {"created": now_ms - 6500},
                    "text": "Run task",
                    "files": [],
                    "agents": [],
                }
            ),
        ),
    )
    conn.execute(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "msg_a2",
            "ses_child",
            2,
            "assistant",
            now_ms - 6000,
            now_ms - 5000,
            json.dumps(
                {
                    "time": {"created": now_ms - 6000, "completed": now_ms - 5000},
                    "agent": "implementer",
                    "model": {"providerID": "openai", "id": "gpt-5.4"},
                    "cost": 0.005,
                    "finish": "stop",
                    "tokens": {
                        "input": 400,
                        "output": 200,
                        "reasoning": 0,
                        "cache": {"read": 50, "write": 0},
                    },
                    "content": [{"type": "text", "text": "Task done."}],
                }
            ),
        ),
    )
    conn.execute(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "msg_idle2",
            "ses_child",
            3,
            "idle",
            now_ms - 4900,
            now_ms - 4900,
            json.dumps({"time": {"created": now_ms - 4900}, "outcome": "succeeded"}),
        ),
    )
    conn.commit()
    conn.close()


def _add_input_metric_scope_sessions(
    db_path: Path, schema: str, now_ms: int
) -> None:
    """Add no-token direct inputs plus nested and unrelated noise to a fixture."""
    conn = sqlite3.connect(db_path)
    sessions = (
        ("ses_input_only", "ses_root"),
        ("ses_failed", "ses_root"),
        ("ses_inflight", "ses_root"),
        ("ses_grandchild", "ses_input_only"),
        ("ses_unrelated", None),
    )
    for offset, (session_id, parent_id) in enumerate(sessions, 10):
        if schema == "v1":
            conn.execute(
                "INSERT INTO session VALUES (?, 'proj_1', ?, ?, ?, ?, ?, ?, ?)",
                (session_id, parent_id, session_id, "/workspace/demo-app", session_id,
                 "1.18.32", now_ms + offset, now_ms + offset),
            )
            user_id = f"msg_{session_id}_user"
            conn.execute(
                "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
                (user_id, session_id, now_ms + offset, now_ms + offset,
                 json.dumps({"role": "user", "agent": "implementer"})),
            )
            conn.execute(
                "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
                (f"part_{session_id}", user_id, session_id, now_ms + offset,
                 now_ms + offset, json.dumps({"type": "text", "text": "Do work"})),
            )
            if session_id == "ses_failed":
                conn.execute(
                    "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
                    (f"msg_{session_id}_assistant", session_id, now_ms + offset + 1,
                     now_ms + offset + 1,
                     json.dumps({"role": "assistant", "parentID": user_id,
                                 "finish": "error", "error": "failed"})),
                )
        else:
            conn.execute(
                "INSERT INTO session_v2 VALUES (?, 'proj_1', ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, ?, ?)",
                (session_id, parent_id, session_id, "/workspace/demo-app", session_id,
                 "2.1.4", now_ms + offset, now_ms + offset),
            )
            user_id = f"msg_{session_id}_user"
            conn.execute(
                "INSERT INTO session_message VALUES (?, ?, 1, 'user', ?, ?, ?)",
                (user_id, session_id, now_ms + offset, now_ms + offset,
                 json.dumps({"text": "Do work", "files": [], "agents": []})),
            )
            if session_id == "ses_failed":
                conn.execute(
                    "INSERT INTO session_message VALUES (?, ?, 2, 'assistant', ?, ?, ?)",
                    (f"msg_{session_id}_assistant", session_id, now_ms + offset + 1,
                     now_ms + offset + 1,
                     json.dumps({"agent": "implementer", "finish": "error",
                                 "error": "failed", "tokens": {}})),
                )
    conn.commit()
    conn.close()


@pytest.mark.parametrize("schema", ["v1", "v2"])
def test_selected_workflow_input_counts_include_direct_non_token_sessions_only(
    schema, tmp_path, monkeypatch
):
    now_ms = int(time.time() * 1000)
    db_path = tmp_path / f"{schema}-workflow-inputs.db"
    if schema == "v1":
        _populate_v1_workflow(db_path, now_ms)
    else:
        _populate_v2_workflow(db_path, now_ms)
    _add_input_metric_scope_sessions(db_path, schema, now_ms)
    monkeypatch.setenv("OCMONITOR_DATABASE_FILE", str(db_path))

    metadata = SQLiteProcessor.get_workflow_metadata_by_id("ses_root", db_path)
    assert metadata is not None
    hydrated = SQLiteProcessor.load_workflow_from_metadata(metadata, db_path)
    assert hydrated is not None
    assert "ses_input_only" not in [s.session_id for s in hydrated["all_sessions"]]
    monitor = LiveMonitor(pricing_data={}, init_from_db=False)
    selected = {**hydrated, "workflow_id": "ses_root"}

    # Root + existing completed child + input-only, failed, and in-flight direct children.
    expected = 5
    counts = monitor._get_input_counts(selected, sqlite_mode=True)
    assert counts is not None
    assert counts["total"] == expected
    child_selection = {**selected, "workflow_id": "ses_input_only"}
    child_counts = monitor._get_input_counts(child_selection, sqlite_mode=True)
    assert child_counts is not None
    assert child_counts["total"] == expected
    assert monitor._get_input_counts(
        {**selected, "workflow_id": "missing-workflow"}, sqlite_mode=True
    ) is None
    assert SQLiteProcessor.get_workflow_input_counts(
        "ses_root", tmp_path / "missing.db"
    ) is None
    explicit_counts = SQLiteProcessor.get_input_counts(
        ["ses_root", "ses_grandchild", "ses_unrelated"], db_path
    )
    assert explicit_counts is not None
    assert explicit_counts["total"] == 3


@pytest.mark.parametrize("schema", ["v1", "v2"])
def test_orphan_workflow_input_counts_use_parent_id_and_direct_children(
    schema, tmp_path, monkeypatch
):
    now_ms = int(time.time() * 1000)
    db_path = tmp_path / f"{schema}-orphan-inputs.db"
    if schema == "v1":
        _populate_v1_workflow(db_path, now_ms)
    else:
        _populate_v2_workflow(db_path, now_ms)
    _add_input_metric_scope_sessions(db_path, schema, now_ms)
    conn = sqlite3.connect(db_path)
    conn.execute("DELETE FROM session WHERE id = 'ses_root'" if schema == "v1"
                 else "DELETE FROM session_v2 WHERE id = 'ses_root'")
    conn.commit()
    conn.close()
    monkeypatch.setenv("OCMONITOR_DATABASE_FILE", str(db_path))

    metadata = SQLiteProcessor.get_workflow_metadata_by_id("ses_input_only", db_path)
    assert metadata is not None
    assert metadata["workflow_id"] == "ses_root"
    hydrated = SQLiteProcessor.load_workflow_from_metadata(metadata, db_path)
    assert hydrated is not None
    selected = {**hydrated, "workflow_id": metadata["workflow_id"]}
    counts = LiveMonitor(pricing_data={}, init_from_db=False)._get_input_counts(
        selected, sqlite_mode=True
    )
    # The missing root is represented by its direct child group; nested noise stays out.
    assert counts is not None
    assert counts["total"] == 4


def test_v1_and_v2_fixtures_produce_identical_outcomes(tmp_path):
    now_ms = int(time.time() * 1000)
    v1_db = tmp_path / "v1.db"
    v2_db = tmp_path / "v2.db"
    _populate_v1_workflow(v1_db, now_ms)
    _populate_v2_workflow(v2_db, now_ms)

    for db_path in (v1_db, v2_db):
        sessions = SQLiteProcessor.load_all_sessions(db_path)
        assert [s.session_id for s in sessions] == ["ses_child", "ses_root"]

        by_id = {s.session_id: s for s in sessions}
        root = by_id["ses_root"]
        child = by_id["ses_child"]

        assert root.is_sub_agent is False
        assert root.agent == "build"
        assert root.models_used == ["anthropic/claude-sonnet-4-5"]
        assert root.total_tokens.input == 1000
        assert root.total_tokens.output == 300
        assert root.total_tokens.cache_read == 500
        assert root.total_tokens.cache_write == 100
        assert root.total_tokens.total == 1900
        assert root.calculate_total_cost({}) == Decimal("0.015")
        assert root.project_name == "demo-app"

        assert child.is_sub_agent is True
        assert child.parent_id == "ses_root"
        assert child.agent == "implementer"
        assert child.models_used == ["openai/gpt-5.4"]
        assert child.total_tokens.total == 650
        assert child.calculate_total_cost({}) == Decimal("0.005")
        assert child.project_name == "demo-app"

        hierarchy = SQLiteProcessor.load_session_hierarchy(db_path)
        assert len(hierarchy["root_sessions"]) == 1
        assert hierarchy["root_sessions"][0]["session"].session_id == "ses_root"
        assert [s.session_id for s in hierarchy["root_sessions"][0]["sub_agents"]] == [
            "ses_child"
        ]

        recent_meta = SQLiteProcessor.list_recent_workflow_metadata(db_path, limit=5)
        assert len(recent_meta) == 1
        assert recent_meta[0]["workflow_id"] == "ses_root"
        assert recent_meta[0]["member_session_ids"] == ["ses_root", "ses_child"]
        assert recent_meta[0]["project_name"] == "demo-app"

        hydrated = SQLiteProcessor.load_workflow_from_metadata(recent_meta[0], db_path)
        assert hydrated is not None
        assert hydrated["session_count"] == 2
        assert hydrated["sub_agent_count"] == 1

        active_meta = SQLiteProcessor.list_active_workflow_metadata(
            db_path, active_threshold_minutes=30
        )
        assert len(active_meta) == 1
        assert active_meta[0]["workflow_id"] == "ses_root"

        by_child_meta = SQLiteProcessor.get_workflow_metadata_by_id("ses_child", db_path)
        assert by_child_meta is not None
        assert by_child_meta["workflow_id"] == "ses_root"

        tools = SQLiteProcessor.load_tool_usage_for_sessions(
            ["ses_root", "ses_child"], db_path
        )
        assert len(tools) == 1
        assert tools[0].tool_name == "read"
        assert tools[0].total_calls == 1
        assert tools[0].success_count == 1
        assert tools[0].failure_count == 0
        assert tools[0].input_tokens == 1000
        assert tools[0].output_tokens == 300

        model_tools = SQLiteProcessor.load_tool_usage_by_model_for_sessions(
            ["ses_root", "ses_child"], db_path
        )
        assert len(model_tools) == 1
        assert model_tools[0].model_name == "claude-sonnet-4-5"
        assert model_tools[0].agent_name == "build"
        assert model_tools[0].tool_stats[0].tool_name == "read"

        matched_models = SQLiteProcessor.find_matching_models("sonnet", db_path)
        assert matched_models == ["claude-sonnet-4-5"]

        pricing = {
            "anthropic/claude-sonnet-4-5": ModelPricing(
                input=Decimal("3.0"),
                output=Decimal("15.0"),
                cacheWrite=Decimal("3.75"),
                cacheRead=Decimal("0.30"),
                contextWindow=200000,
                sessionQuota=Decimal("10.0"),
            )
        }
        detail = SQLiteProcessor.get_model_detail_stats(
            "claude-sonnet-4-5", pricing, db_path
        )
        assert detail is not None
        assert detail.total_sessions == 1
        assert detail.total_interactions == 1
        assert detail.total_tokens.total == 1900
        assert detail.total_cost == Decimal("0.015")
        assert detail.tool_stats[0].tool_name == "read"
        assert detail.tool_stats[0].total_calls == 1

        turns = SQLiteProcessor.get_completed_turn_counts(
            ["ses_root", "ses_child"], db_path
        )
        assert turns == {"build": 1, "implementer": 1}

        picker_summary = SQLiteProcessor.summarize_workflow_picker_metrics(
            recent_meta, db_path=db_path, pricing_data=pricing
        )
        assert picker_summary == {
            "ses_root": {
                "interaction_count": 2,
                "total_tokens": 2550,
                "total_cost": Decimal("0.020"),
                "model_id": "claude-sonnet-4-5",
                "context_used": 1600,
                "context_window": 200000,
            }
        }


def test_picker_summary_merges_keepalive_replays_without_hydrating(
    tmp_path, monkeypatch
):
    now_ms = int(time.time() * 1000)
    db_path = tmp_path / "opencode.db"
    _populate_v2_workflow(db_path, now_ms)

    keepalive_dir = tmp_path / "storage" / "plugin" / "keepalive"
    keepalive_dir.mkdir(parents=True)
    # Add orphan workflow whose missing/ineligible parent also has a keepalive entry;
    # orphan summary must NOT query or expose orphan parent's context_used.
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO session_v2 (id, project_id, parent_id, slug, directory, title, version, time_created, time_updated) "
        "VALUES ('ses_orphan_parent', 'proj_1', NULL, 'orphan-p', '/work/demo', 'Orphan Parent', '2.3.0', ?, ?)",
        (now_ms - 500, now_ms - 500),
    )
    conn.execute(
        "INSERT INTO session_v2 (id, project_id, parent_id, slug, directory, title, version, time_created, time_updated) "
        "VALUES ('ses_orphan_child', 'proj_1', 'ses_orphan_parent', 'orphan-c', '/work/demo', 'Orphan Child', '2.3.0', ?, ?)",
        (now_ms - 400, now_ms - 400),
    )
    conn.execute(
        "INSERT INTO session_message VALUES ('msg_orphan_c1', 'ses_orphan_child', 1, 'assistant', ?, ?, ?)",
        (
            now_ms - 300,
            now_ms - 200,
            json.dumps(
                {
                    "providerID": "anthropic",
                    "modelID": "claude-sonnet-4-5",
                    "cost": 0.005,
                    "tokens": {"input": 400, "output": 100, "cache": {"read": 0, "write": 0}},
                    "time": {"created": now_ms - 300, "completed": now_ms - 200},
                }
            ),
        ),
    )
    conn.commit()
    conn.close()

    # Zero-token 200 keepalive replay omitting modelID/providerID inherits 1600 prompt tokens
    # AND preserves ses_root's known model context_window (1,000,000 rather than 200,000).
    (keepalive_dir / "replays-v2.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "v": 1,
                        "sessionID": "ses_root",
                        "at": now_ms + 500,
                        "latencyMs": 100,
                        "status": 200,
                        "inputTokens": 0,
                        "outputTokens": 0,
                        "cacheRead": 0,
                        "cacheWrite": 0,
                        "gapId": "g1",
                        "seq": 1,
                        "cap": 3,
                    }
                ),
                json.dumps(
                    {
                        "v": 1,
                        "sessionID": "ses_orphan_parent",
                        "at": now_ms + 600,
                        "latencyMs": 90,
                        "status": 200,
                        "inputTokens": 9000,
                        "outputTokens": 10,
                        "cacheRead": 0,
                        "cacheWrite": 0,
                        "gapId": "g2",
                        "seq": 1,
                        "cap": 3,
                    }
                ),
            ]
        )
        + "\n"
    )

    active_meta = SQLiteProcessor.list_active_workflow_metadata(db_path)
    monkeypatch.setattr(
        SQLiteProcessor,
        "load_session_data",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not hydrate")),
    )
    pricing = {
        "anthropic/claude-sonnet-4-5": ModelPricing(
            input=Decimal("3.0"),
            output=Decimal("15.0"),
            cacheWrite=Decimal("3.75"),
            cacheRead=Decimal("0.30"),
            contextWindow=1_000_000,
            sessionQuota=Decimal("10.0"),
        )
    }

    picker_summary = SQLiteProcessor.summarize_workflow_picker_metrics(
        active_meta, db_path=db_path, pricing_data=pricing
    )
    # Trailing keepalive has unknown model -> cost 0, visible tokens +1600 -> 4150, context_window preserved as 1,000,000
    assert picker_summary["ses_root"] == {
        "interaction_count": 3,
        "total_tokens": 4150,
        "total_cost": Decimal("0.020"),
        "model_id": "claude-sonnet-4-5",
        "context_used": 1600,
        "context_window": 1_000_000,
    }
    assert picker_summary["ses_orphan_parent"] == {
        "interaction_count": 1,
        "total_tokens": 500,
        "total_cost": Decimal("0.005"),
        "model_id": "claude-sonnet-4-5",
        "context_used": None,
        "context_window": None,
    }


def test_coexisting_v1_and_v2_tables_prefer_v2(tmp_path):
    now_ms = int(time.time() * 1000)
    db_path = tmp_path / "migrated.db"
    _populate_v1_workflow(db_path, now_ms)

    # Add v2 tables into the same DB with a newer v2-only session and tool usage
    conn = sqlite3.connect(db_path)
    _create_v2_schema(conn)
    conn.execute(
        "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "ses_v2_only",
            "proj_1",
            None,
            "v2-only",
            "/workspace/demo-app",
            "V2 Migrated Session",
            "2.1.4",
            None,
            None,
            "build_peer",
            json.dumps({"providerID": "openai", "id": "gpt-5.4"}),
            now_ms - 4000,
            now_ms - 500,
        ),
    )
    conn.execute(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "m_v2_u1",
            "ses_v2_only",
            1,
            "user",
            now_ms - 3500,
            now_ms - 3500,
            json.dumps(
                {
                    "time": {"created": now_ms - 3500},
                    "text": "Run shell and subagent",
                    "files": [],
                    "agents": [],
                }
            ),
        ),
    )
    conn.execute(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "m_v2_a1",
            "ses_v2_only",
            2,
            "assistant",
            now_ms - 3000,
            now_ms - 2000,
            json.dumps(
                {
                    "time": {"created": now_ms - 3000, "completed": now_ms - 2000},
                    "agent": "build_peer",
                    "model": {"providerID": "openai", "id": "gpt-5.4"},
                    "cost": 0.042,
                    "finish": "stop",
                    "tokens": {
                        "input": 600,
                        "output": 100,
                        "reasoning": 0,
                        "cache": {"read": 0, "write": 0},
                    },
                    "content": [
                        {
                            "type": "tool",
                            "id": "call_shell",
                            "name": "shell",
                            "state": {"status": "completed"},
                        },
                        {
                            "type": "tool",
                            "id": "call_sub",
                            "name": "subagent",
                            "state": {"status": "error"},
                        },
                    ],
                }
            ),
        ),
    )
    conn.execute(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "m_v2_idle1",
            "ses_v2_only",
            3,
            "idle",
            now_ms - 1900,
            now_ms - 1900,
            json.dumps({"time": {"created": now_ms - 1900}, "outcome": "succeeded"}),
        ),
    )
    conn.commit()
    conn.close()

    sessions = SQLiteProcessor.load_all_sessions(db_path)
    assert [s.session_id for s in sessions] == ["ses_v2_only"]
    assert sessions[0].models_used == ["openai/gpt-5.4"]
    assert sessions[0].calculate_total_cost({}) == Decimal("0.042")

    stats = SQLiteProcessor.get_database_stats(db_path)
    assert stats["session_count"] == 1
    assert stats["message_count"] == 3
    assert stats["sub_agent_count"] == 0

    tools = SQLiteProcessor.load_tool_usage_for_sessions(["ses_v2_only"], db_path)
    by_tool = {t.tool_name: t for t in tools}
    assert set(by_tool.keys()) == {"shell", "subagent"}
    assert by_tool["shell"].success_count == 1
    assert by_tool["shell"].failure_count == 0
    assert by_tool["shell"].input_tokens == 300
    assert by_tool["subagent"].success_count == 0
    assert by_tool["subagent"].failure_count == 1
    assert by_tool["subagent"].input_tokens == 300

    turns = SQLiteProcessor.get_completed_turn_counts(["ses_v2_only"], db_path)
    assert turns == {"build_peer": 1}


def test_v2_completed_turn_counts_filters_failed_interrupted_synthetic_and_inflight(tmp_path):
    now_ms = int(time.time() * 1000)
    db_path = tmp_path / "v2_turns.db"
    conn = sqlite3.connect(db_path)
    _create_v2_schema(conn)
    conn.execute(
        "INSERT INTO project VALUES (?, ?, ?, ?, ?)",
        ("proj_1", "/workspace/demo", "demo", now_ms, now_ms),
    )
    conn.execute(
        "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "ses_turns",
            "proj_1",
            None,
            "turns",
            "/workspace/demo",
            "Turns Session",
            "2.1.4",
            None,
            None,
            "build",
            None,
            now_ms,
            now_ms,
        ),
    )

    rows = [
        # Turn 1: user -> assistant(tool-calls) -> synthetic -> assistant(stop) -> idle(succeeded) => +1 build
        (1, "agent-switched", {"time": {"created": 1}, "agent": "build"}),
        (2, "user", {"time": {"created": 2}, "text": "First prompt", "files": [], "agents": []}),
        (
            3,
            "assistant",
            {
                "time": {"created": 3, "completed": 4},
                "agent": "build",
                "model": {"providerID": "openai", "id": "gpt-5.4"},
                "finish": "tool-calls",
                "tokens": {"input": 10, "output": 5, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                "content": [{"type": "tool", "id": "c1", "name": "shell", "state": {"status": "completed"}}],
            },
        ),
        (4, "synthetic", {"time": {"created": 5}, "text": "Continue"}),
        (
            5,
            "assistant",
            {
                "time": {"created": 6, "completed": 7},
                "agent": "build",
                "model": {"providerID": "openai", "id": "gpt-5.4"},
                "finish": "stop",
                "tokens": {"input": 20, "output": 10, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                "content": [{"type": "text", "text": "Done 1"}],
            },
        ),
        (6, "idle", {"time": {"created": 8}, "outcome": "succeeded"}),
        # Turn 2: failed turn => not counted
        (7, "user", {"time": {"created": 9}, "text": "Second prompt", "files": [], "agents": []}),
        (
            8,
            "assistant",
            {
                "time": {"created": 10, "completed": 11},
                "agent": "build",
                "model": {"providerID": "openai", "id": "gpt-5.4"},
                "finish": "error",
                "error": {"type": "provider.error", "message": "HTTP 400"},
                "tokens": {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                "content": [],
            },
        ),
        (
            9,
            "idle",
            {
                "time": {"created": 12},
                "outcome": "failed",
                "error": {"type": "provider.error", "message": "HTTP 400"},
            },
        ),
        # Turn 3: interrupted turn => not counted
        (10, "user", {"time": {"created": 13}, "text": "Third prompt", "files": [], "agents": []}),
        (
            11,
            "assistant",
            {
                "time": {"created": 14, "completed": 15},
                "agent": "build",
                "model": {"providerID": "openai", "id": "gpt-5.4"},
                "finish": "error",
                "tokens": {"input": 10, "output": 2, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                "content": [],
            },
        ),
        (12, "idle", {"time": {"created": 16}, "outcome": "interrupted"}),
        # Turn 4: synthetic-only wake (no user message in segment) => not counted
        (13, "synthetic", {"time": {"created": 17}, "text": "Background notification"}),
        (
            14,
            "assistant",
            {
                "time": {"created": 18, "completed": 19},
                "agent": "build",
                "model": {"providerID": "openai", "id": "gpt-5.4"},
                "finish": "stop",
                "tokens": {"input": 10, "output": 5, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                "content": [{"type": "text", "text": "Ack"}],
            },
        ),
        (15, "idle", {"time": {"created": 20}, "outcome": "succeeded"}),
        # Turn 5: switched to build_peer -> user -> assistant(stop) -> idle(succeeded) => +1 build_peer
        (16, "agent-switched", {"time": {"created": 21}, "agent": "build_peer"}),
        (17, "user", {"time": {"created": 22}, "text": "Peer turn", "files": [], "agents": []}),
        (
            18,
            "assistant",
            {
                "time": {"created": 23, "completed": 24},
                "agent": "build_peer",
                "model": {"providerID": "anthropic", "id": "claude-opus-4-6"},
                "finish": "stop",
                "tokens": {"input": 30, "output": 15, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                "content": [{"type": "text", "text": "Peer done"}],
            },
        ),
        (19, "idle", {"time": {"created": 25}, "outcome": "succeeded"}),
        # Trailing in-flight turn (no idle yet) => not counted
        (20, "user", {"time": {"created": 26}, "text": "In flight", "files": [], "agents": []}),
        (
            21,
            "assistant",
            {
                "time": {"created": 27},
                "agent": "build_peer",
                "model": {"providerID": "anthropic", "id": "claude-opus-4-6"},
                "finish": "tool-calls",
                "tokens": {"input": 10, "output": 5, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                "content": [{"type": "tool", "id": "c2", "name": "shell", "state": {"status": "running"}}],
            },
        ),
    ]
    for seq, msg_type, payload in rows:
        conn.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            (f"m_{seq}", "ses_turns", seq, msg_type, seq * 1000, seq * 1000, json.dumps(payload)),
        )
    conn.commit()
    conn.close()

    assert SQLiteProcessor.get_completed_turn_counts(["ses_turns"], db_path) == {
        "build": 1,
        "build_peer": 1,
    }
    assert SQLiteProcessor.get_completed_turn_counts(["missing_session"], db_path) is None


def test_v2_completed_turn_counts_fails_closed_on_malformed_or_incomplete_turn(tmp_path):
    now_ms = int(time.time() * 1000)
    db_path = tmp_path / "v2_bad_turns.db"
    conn = sqlite3.connect(db_path)
    _create_v2_schema(conn)
    conn.execute(
        "INSERT INTO project VALUES (?, ?, ?, ?, ?)",
        ("proj_1", "/workspace/demo", "demo", now_ms, now_ms),
    )
    conn.execute(
        "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "ses_bad",
            "proj_1",
            None,
            "bad",
            "/workspace/demo",
            "Bad Session",
            "2.1.4",
            None,
            None,
            "build",
            None,
            now_ms,
            now_ms,
        ),
    )
    # Succeeded idle after user prompt, but assistant finished with tool-calls instead of terminal stop
    conn.execute(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "m_u",
            "ses_bad",
            1,
            "user",
            1000,
            1000,
            json.dumps({"time": {"created": 1000}, "text": "Hello", "files": [], "agents": []}),
        ),
    )
    conn.execute(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "m_a",
            "ses_bad",
            2,
            "assistant",
            2000,
            2000,
            json.dumps(
                {
                    "time": {"created": 2000, "completed": 2500},
                    "agent": "build",
                    "model": {"providerID": "openai", "id": "gpt-5.4"},
                    "finish": "tool-calls",
                    "tokens": {"input": 10, "output": 5, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                    "content": [],
                }
            ),
        ),
    )
    conn.execute(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "m_idle",
            "ses_bad",
            3,
            "idle",
            3000,
            3000,
            json.dumps({"time": {"created": 3000}, "outcome": "succeeded"}),
        ),
    )
    conn.commit()
    conn.close()

    assert SQLiteProcessor.get_completed_turn_counts(["ses_bad"], db_path) is None


def test_xdg_data_home_and_agent_registry_v2_paths(tmp_path, monkeypatch):
    xdg_data = tmp_path / "xdg_data"
    db_file = xdg_data / "opencode" / "opencode.db"
    db_file.parent.mkdir(parents=True)
    _populate_v2_workflow(db_file, int(time.time() * 1000))

    monkeypatch.delenv("OCMONITOR_DATABASE_FILE", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))

    assert opencode_db_path() == str(db_file)
    assert PathsConfig().database_file == str(db_file)
    assert SQLiteProcessor.find_database_path() == db_file

    xdg_config = tmp_path / "xdg_config"
    legacy_agent_dir = xdg_config / "opencode" / "agent"
    v2_agents_dir = xdg_config / "opencode" / "agents"
    legacy_agent_dir.mkdir(parents=True)
    v2_agents_dir.mkdir(parents=True)

    (legacy_agent_dir / "legacy-helper.md").write_text("---\nmode: subagent\n---\nLegacy\n")
    (legacy_agent_dir / "override-me.md").write_text("---\nmode: subagent\n---\nOld mode\n")
    (v2_agents_dir / "build_peer.md").write_text("---\nmode: primary\n---\nPeer primary\n")
    (v2_agents_dir / "bash-executor.md").write_text("---\nmode: subagent\n---\nBash runner\n")
    (v2_agents_dir / "override-me.md").write_text("---\nmode: primary\n---\nNew mode\n")

    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_config))
    registry = AgentRegistry()

    assert registry.agents_dir == v2_agents_dir
    assert registry.is_sub_agent("legacy-helper") is True
    assert registry.is_sub_agent("bash-executor") is True
    assert registry.is_main_agent("build_peer") is True
    assert registry.is_main_agent("override-me") is True
    assert registry.is_sub_agent("override-me") is False


def test_file_processor_and_live_monitor_v2_turn_helpers(tmp_path, monkeypatch):
    now_ms = int(time.time() * 1000)
    db_path = tmp_path / "v2_live.db"
    _populate_v2_workflow(db_path, now_ms)
    monkeypatch.setenv("OCMONITOR_DATABASE_FILE", str(db_path))

    # Verify FileProcessor also parses v2 nested model.id + model.providerID
    v2_json = tmp_path / "interaction.json"
    v2_json.write_text(
        json.dumps(
            {
                "agent": "build",
                "model": {"providerID": "anthropic", "id": "claude-sonnet-4-5"},
                "tokens": {"input": 100, "output": 50, "cache": {"read": 0, "write": 0}},
                "time": {"created": now_ms - 1000, "completed": now_ms},
                "finish": "stop",
            }
        )
    )
    parsed = FileProcessor.parse_interaction_file(v2_json, "ses_root")
    assert parsed is not None
    assert parsed.model_id == "claude-sonnet-4.5"
    assert parsed.provider_id == "anthropic"

    # Verify LiveMonitor SQLite turn helpers against v2 session_message
    sessions = SQLiteProcessor.load_all_sessions(db_path)
    root = next(s for s in sessions if s.session_id == "ses_root")
    turn = root.files[0]

    monitor = LiveMonitor(pricing_data={}, init_from_db=False)
    summary = monitor._extract_turn_message_summary(turn)
    assert summary["user"] == "Inspect repo"
    assert "Inspection complete." in summary["assistant"]

    tools = monitor._extract_turn_tool_summary(turn)
    assert any(t["tool"] == "read" and t["status"] == "completed" for t in tools)


def test_v2_completed_turn_counts_accepts_system_skill_shell_and_location_switched_rows(tmp_path):
    now_ms = int(time.time() * 1000)
    db_path = tmp_path / "v2_extra_types.db"
    conn = sqlite3.connect(db_path)
    _create_v2_schema(conn)
    conn.execute(
        "INSERT INTO project VALUES (?, ?, ?, ?, ?)",
        ("proj_1", "/workspace/demo", "demo", now_ms, now_ms),
    )
    conn.execute(
        "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "ses_types",
            "proj_1",
            None,
            "types",
            "/workspace/demo",
            "Types Session",
            "2.1.4",
            None,
            None,
            "build",
            None,
            now_ms,
            now_ms,
        ),
    )
    rows = [
        (1, "location-switched", {"time": {"created": 1}, "location": {"type": "local"}}),
        (2, "system", {"time": {"created": 2}, "text": "Instructions updated: AGENTS.md"}),
        (3, "user", {"time": {"created": 3}, "text": "Run skill and shell", "files": [], "agents": []}),
        (4, "skill", {"time": {"created": 4}, "skill": "tdd", "name": "TDD", "text": "Use TDD"}),
        (
            5,
            "shell",
            {
                "time": {"created": 5, "completed": 6},
                "shellID": "sh_1",
                "command": "pytest",
                "status": "completed",
                "exit": 0,
            },
        ),
        (
            6,
            "assistant",
            {
                "time": {"created": 7, "completed": 8},
                "agent": "build",
                "model": {"providerID": "openai", "id": "gpt-5.4"},
                "finish": "stop",
                "tokens": {"input": 25, "output": 10, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                "content": [{"type": "text", "text": "Completed"}],
            },
        ),
        (7, "idle", {"time": {"created": 9}, "outcome": "succeeded"}),
    ]
    for seq, msg_type, payload in rows:
        conn.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            (f"m_{seq}", "ses_types", seq, msg_type, seq * 1000, seq * 1000, json.dumps(payload)),
        )
    conn.commit()
    conn.close()

    assert SQLiteProcessor.get_completed_turn_counts(["ses_types"], db_path) == {"build": 1}


def test_v2_completed_turn_counts_segments_v1_migrated_and_resumed_sessions(tmp_path):
    now_ms = int(time.time() * 1000)
    db_path = tmp_path / "v2_migrated_turns.db"
    conn = sqlite3.connect(db_path)
    _create_v2_schema(conn)
    conn.execute(
        "INSERT INTO project VALUES (?, ?, ?, ?, ?)",
        ("proj_1", "/workspace/demo", "demo", now_ms, now_ms),
    )
    for sid in ("ses_migrated_only", "ses_migrated_resumed"):
        conn.execute(
            "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                sid,
                "proj_1",
                None,
                sid,
                "/workspace/demo",
                sid,
                "1.18.32",
                None,
                None,
                "build",
                None,
                now_ms,
                now_ms,
            ),
        )

    # Pure V1-migrated session (transformSession emits no idle rows, plus trailing system tool notice):
    # - Turn 1: user -> assistant(tool-calls) -> assistant(stop, build) => +1 build
    # - Turn 2: user -> assistant(error, finish="error", review) => 0 (errored turn skipped, not None)
    # - Turn 3: synthetic-only V1 prompt -> assistant(stop, build) => 0 (synthetic-only prompt not counted)
    # - Turn 4: user -> assistant(stop, explore) => +1 explore
    # - Turn 5: user -> assistant(finish=None, explore) => 0 (incomplete turn skipped)
    # - Trailing system notice from legacyToolNotice
    migrated_only_rows = [
        (0, "user", {"time": {"created": 1}, "text": "Turn 1", "files": [], "agents": []}),
        (
            1,
            "assistant",
            {
                "time": {"created": 2, "completed": 3},
                "agent": "build",
                "model": {"providerID": "openai", "id": "gpt-5.4"},
                "finish": "tool-calls",
                "tokens": {"input": 10, "output": 5, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                "content": [{"type": "tool", "id": "c1", "name": "bash", "state": {"status": "completed"}}],
            },
        ),
        (
            2,
            "assistant",
            {
                "time": {"created": 4, "completed": 5},
                "agent": "build",
                "model": {"providerID": "openai", "id": "gpt-5.4"},
                "finish": "stop",
                "tokens": {"input": 20, "output": 10, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                "content": [{"type": "text", "text": "Done 1"}],
            },
        ),
        (3, "user", {"time": {"created": 6}, "text": "Turn 2 fails", "files": [], "agents": []}),
        (
            4,
            "assistant",
            {
                "time": {"created": 7, "completed": 8},
                "agent": "review",
                "model": {"providerID": "openai", "id": "gpt-5.4"},
                "finish": "error",
                "error": {"type": "provider.error", "message": "API failure"},
                "tokens": {"input": 5, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                "content": [],
            },
        ),
        (5, "synthetic", {"time": {"created": 9}, "text": "Auto-continue synthetic"}),
        (
            6,
            "assistant",
            {
                "time": {"created": 10, "completed": 11},
                "agent": "build",
                "model": {"providerID": "openai", "id": "gpt-5.4"},
                "finish": "stop",
                "tokens": {"input": 10, "output": 5, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                "content": [{"type": "text", "text": "Synthetic reply"}],
            },
        ),
        (7, "user", {"time": {"created": 12}, "text": "Turn 4 explore", "files": [], "agents": []}),
        (
            8,
            "assistant",
            {
                "time": {"created": 13, "completed": 14},
                "agent": "explore",
                "model": {"providerID": "openai", "id": "gpt-5.4"},
                "finish": "stop",
                "tokens": {"input": 15, "output": 8, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                "content": [{"type": "text", "text": "Explore done"}],
            },
        ),
        (9, "user", {"time": {"created": 15}, "text": "Turn 5 incomplete", "files": [], "agents": []}),
        (
            10,
            "assistant",
            {
                "time": {"created": 16},
                "agent": "explore",
                "model": {"providerID": "openai", "id": "gpt-5.4"},
                "tokens": {"input": 5, "output": 1, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                "content": [],
            },
        ),
        # Migrated V1 user message whose parts were ignored:true -> text:"" followed by an errored assistant
        (11, "user", {"time": {"created": 17}, "text": ""}),
        (
            12,
            "assistant",
            {
                "time": {"created": 18, "completed": 19},
                "agent": "build",
                "model": {"providerID": "openai", "id": "gpt-5.4"},
                "error": {"type": "api", "message": "Prefill error"},
                "tokens": {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                "content": [],
            },
        ),
        (13, "system", {"time": {"created": 20}, "text": "The available tools have changed."}),
    ]
    for seq, msg_type, payload in migrated_only_rows:
        conn.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            (f"mo_{seq}", "ses_migrated_only", seq, msg_type, seq * 1000, seq * 1000, json.dumps(payload)),
        )

    # Migrated session with 2 pre-migration completed turns, then resumed in 2.1.4 for 1 idle-completed turn:
    resumed_rows = [
        (0, "user", {"time": {"created": 1}, "text": "Pre-migration 1", "files": [], "agents": []}),
        (
            1,
            "assistant",
            {
                "time": {"created": 2, "completed": 3},
                "agent": "build",
                "model": {"providerID": "openai", "id": "gpt-5.4"},
                "finish": "stop",
                "tokens": {"input": 10, "output": 5, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                "content": [{"type": "text", "text": "Pre 1 done"}],
            },
        ),
        (2, "user", {"time": {"created": 4}, "text": "Pre-migration 2", "files": [], "agents": []}),
        (
            3,
            "assistant",
            {
                "time": {"created": 5, "completed": 6},
                "agent": "build",
                "model": {"providerID": "openai", "id": "gpt-5.4"},
                "finish": "stop",
                "tokens": {"input": 10, "output": 5, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                "content": [{"type": "text", "text": "Pre 2 done"}],
            },
        ),
        (4, "system", {"time": {"created": 6}, "text": "The available tools have changed."}),
        (5, "user", {"time": {"created": 7}, "text": "Resumed in 2.1.4", "files": [], "agents": []}),
        (
            6,
            "assistant",
            {
                "time": {"created": 8, "completed": 9},
                "agent": "build_peer",
                "model": {"providerID": "openai", "id": "gpt-5.4"},
                "finish": "stop",
                "tokens": {"input": 12, "output": 6, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                "content": [{"type": "text", "text": "Post-migration done"}],
            },
        ),
        (7, "idle", {"time": {"created": 10}, "outcome": "succeeded"}),
    ]
    for seq, msg_type, payload in resumed_rows:
        conn.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            (f"mr_{seq}", "ses_migrated_resumed", seq, msg_type, seq * 1000, seq * 1000, json.dumps(payload)),
        )

    conn.commit()
    conn.close()

    assert SQLiteProcessor.get_completed_turn_counts(["ses_migrated_only"], db_path) == {
        "build": 1,
        "explore": 1,
    }
    assert SQLiteProcessor.get_completed_turn_counts(["ses_migrated_resumed"], db_path) == {
        "build": 2,
        "build_peer": 1,
    }


def test_v2_completed_turn_counts_skips_assistant_with_error_and_finish_error(tmp_path):
    now_ms = int(time.time() * 1000)
    db_path = tmp_path / "v2_finish_error.db"
    conn = sqlite3.connect(db_path)
    _create_v2_schema(conn)
    conn.execute(
        "INSERT INTO project VALUES (?, ?, ?, ?, ?)",
        ("proj_1", "/workspace/demo", "demo", now_ms, now_ms),
    )
    conn.execute(
        "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "ses_err",
            "proj_1",
            None,
            "err",
            "/workspace/demo",
            "Error Session",
            "2.1.4",
            None,
            None,
            "build",
            None,
            now_ms,
            now_ms,
        ),
    )
    rows = [
        (1, "user", {"time": {"created": 1}, "text": "Good turn", "files": [], "agents": []}),
        (
            2,
            "assistant",
            {
                "time": {"created": 2, "completed": 3},
                "agent": "build",
                "model": {"providerID": "openai", "id": "gpt-5.4"},
                "finish": "stop",
                "tokens": {"input": 10, "output": 5, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                "content": [{"type": "text", "text": "OK"}],
            },
        ),
        (3, "idle", {"time": {"created": 4}, "outcome": "succeeded"}),
        # Succeeded idle marker on a turn whose final assistant has finish="error" AND an error object
        # (should be skipped via error_type check rather than returning None for the whole session)
        (4, "user", {"time": {"created": 5}, "text": "Errored assistant", "files": [], "agents": []}),
        (
            5,
            "assistant",
            {
                "time": {"created": 6, "completed": 7},
                "agent": "build",
                "model": {"providerID": "openai", "id": "gpt-5.4"},
                "finish": "error",
                "error": {"type": "provider.error", "message": "boom"},
                "tokens": {"input": 5, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                "content": [],
            },
        ),
        (6, "idle", {"time": {"created": 8}, "outcome": "succeeded"}),
    ]
    for seq, msg_type, payload in rows:
        conn.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            (f"me_{seq}", "ses_err", seq, msg_type, seq * 1000, seq * 1000, json.dumps(payload)),
        )
    conn.commit()
    conn.close()

    assert SQLiteProcessor.get_completed_turn_counts(["ses_err"], db_path) == {"build": 1}


def test_xdg_data_home_precedence_no_host_fallback_and_paths_default_factory(tmp_path, monkeypatch):
    from ocmonitor.config import Config, config_manager

    xdg_empty = tmp_path / "xdg_empty"
    xdg_empty.mkdir(parents=True)
    host_default_db = tmp_path / "host_default.db"
    host_default_db.touch()

    monkeypatch.delenv("OCMONITOR_DATABASE_FILE", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_empty))
    monkeypatch.setattr(SQLiteProcessor, "DEFAULT_DB_PATH", host_default_db)

    # PathsConfig uses default_factory for messages_dir and opencode_storage_dir as well as database_file
    paths_cfg = PathsConfig()
    assert paths_cfg.messages_dir == str(xdg_empty / "opencode" / "storage" / "message")
    assert paths_cfg.opencode_storage_dir == str(xdg_empty / "opencode" / "storage")
    assert paths_cfg.database_file == str(xdg_empty / "opencode" / "opencode.db")

    # Shipped config.toml default ("~/.local/share/opencode/opencode.db") counts as not customized;
    # when XDG_DATA_HOME is set and has no DB, do NOT fall back to host default DB.
    monkeypatch.setattr(
        config_manager,
        "_config",
        Config(paths=PathsConfig(database_file="~/.local/share/opencode/opencode.db")),
    )
    assert SQLiteProcessor.find_database_path() is None

    # When config.paths.database_file IS explicitly customized, it wins over XDG_DATA_HOME.
    xdg_with_db = tmp_path / "xdg_with_db"
    xdg_db = xdg_with_db / "opencode" / "opencode.db"
    xdg_db.parent.mkdir(parents=True)
    xdg_db.touch()
    custom_cfg_db = tmp_path / "custom_configured.db"
    custom_cfg_db.touch()

    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_with_db))
    monkeypatch.setattr(
        config_manager,
        "_config",
        Config(paths=PathsConfig(database_file=str(custom_cfg_db))),
    )
    assert SQLiteProcessor.find_database_path() == custom_cfg_db

    # Explicit OCMONITOR_DATABASE_FILE env override wins over customized config and XDG_DATA_HOME.
    env_db = tmp_path / "env_override.db"
    env_db.touch()
    monkeypatch.setenv("OCMONITOR_DATABASE_FILE", str(env_db))
    assert SQLiteProcessor.find_database_path() == env_db


def test_agent_registry_plural_agents_dir_overrides_subagent_with_default_or_all_mode(tmp_path, monkeypatch):
    xdg_config = tmp_path / "xdg_config"
    legacy_agent_dir = xdg_config / "opencode" / "agent"
    v2_agents_dir = xdg_config / "opencode" / "agents"
    legacy_agent_dir.mkdir(parents=True)
    v2_agents_dir.mkdir(parents=True)

    (legacy_agent_dir / "no-mode-override.md").write_text("---\nmode: subagent\n---\nLegacy subagent\n")
    (legacy_agent_dir / "all-mode-override.md").write_text("---\nmode: subagent\n---\nLegacy subagent\n")
    (v2_agents_dir / "no-mode-override.md").write_text("---\ndescription: Default mode agent\n---\nMain\n")
    (v2_agents_dir / "all-mode-override.md").write_text("---\nmode: all\n---\nAll mode\n")

    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_config))
    registry = AgentRegistry()

    assert registry.is_sub_agent("no-mode-override") is False
    assert registry.is_main_agent("no-mode-override") is True
    assert registry.is_sub_agent("all-mode-override") is False
    assert registry.is_main_agent("all-mode-override") is True


def test_sqlite_model_detail_matches_model_breakdown_for_stored_cost_and_reasoning_fallback(tmp_path):
    from ocmonitor.models.analytics import TimeframeAnalyzer
    from ocmonitor.utils.data_loader import DataLoader

    now_ms = int(time.time() * 1000)
    db_path = tmp_path / "model_detail_cost.db"
    conn = sqlite3.connect(db_path)
    _create_v2_schema(conn)
    conn.execute(
        "INSERT INTO project VALUES (?, ?, ?, ?, ?)",
        ("proj_1", "/workspace/demo", "demo", now_ms - 5000, now_ms),
    )
    conn.execute(
        "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "ses_cost",
            "proj_1",
            None,
            "cost",
            "/workspace/demo",
            "Cost Session",
            "2.1.4",
            None,
            None,
            "build",
            json.dumps({"providerID": "anthropic", "id": "claude-sonnet-4-5"}),
            now_ms - 4000,
            now_ms - 1000,
        ),
    )
    # Message 1: positive stored cost (0.025) differing from token rate (0.008025)
    conn.execute(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "m_stored",
            "ses_cost",
            1,
            "assistant",
            now_ms - 3000,
            now_ms - 2500,
            json.dumps(
                {
                    "time": {"created": now_ms - 3000, "completed": now_ms - 2500},
                    "agent": "build",
                    "model": {"providerID": "anthropic", "id": "claude-sonnet-4-5"},
                    "cost": 0.025,
                    "finish": "stop",
                    "tokens": {
                        "input": 1000,
                        "output": 300,
                        "reasoning": 0,
                        "cache": {"read": 500, "write": 100},
                    },
                    "content": [{"type": "text", "text": "First"}],
                }
            ),
        ),
    )
    # Message 2: zero stored cost (0.0) with reasoning tokens (200) + cache read (500) + cache write (100)
    # Token fallback cost = (1000*3 + (300+200)*15 + 500*0.30 + 100*3.75) / 1_000_000 = 0.011025
    conn.execute(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "m_fallback",
            "ses_cost",
            2,
            "assistant",
            now_ms - 2000,
            now_ms - 1000,
            json.dumps(
                {
                    "time": {"created": now_ms - 2000, "completed": now_ms - 1000},
                    "agent": "build",
                    "model": {"providerID": "anthropic", "id": "claude-sonnet-4-5"},
                    "cost": 0.0,
                    "finish": "stop",
                    "tokens": {
                        "input": 1000,
                        "output": 300,
                        "reasoning": 200,
                        "cache": {"read": 500, "write": 100},
                    },
                    "content": [{"type": "text", "text": "Second"}],
                }
            ),
        ),
    )
    conn.commit()
    conn.close()

    pricing = {
        "anthropic/claude-sonnet-4-5": ModelPricing(
            input=Decimal("3.0"),
            output=Decimal("15.0"),
            cacheWrite=Decimal("3.75"),
            cacheRead=Decimal("0.30"),
            contextWindow=200000,
            sessionQuota=Decimal("10.0"),
        )
    }

    sessions = SQLiteProcessor.load_all_sessions(db_path)
    breakdown = TimeframeAnalyzer.create_model_breakdown(sessions, pricing, force_recalculate=False)
    loader = DataLoader(db_path=db_path)
    detail_default = loader.get_model_detail("claude-sonnet-4-5", pricing)

    # Default mode: m_stored uses 0.025, m_fallback recomputes 0.011025 -> total 0.036025
    assert breakdown.total_cost == Decimal("0.036025")
    assert detail_default is not None
    assert detail_default.total_cost == Decimal("0.036025")
    assert detail_default.total_tokens.reasoning == 200
    assert detail_default.total_tokens.model_dump() == {
        "input": 2000,
        "output": 600,
        "cache_write": 200,
        "cache_read": 1000,
        "total": 3800,
    }

    # Recalculated mode: m_stored (0.008025) + m_fallback (0.011025) = 0.019050
    breakdown_recalc = TimeframeAnalyzer.create_model_breakdown(sessions, pricing, force_recalculate=True)
    detail_recalc = loader.get_model_detail("claude-sonnet-4-5", pricing, force_recalculate=True)
    assert breakdown_recalc.total_cost == Decimal("0.019050")
    assert detail_recalc is not None
    assert detail_recalc.total_cost == Decimal("0.019050")


def test_copilot_opus_5_5_write_omission_is_corrected_in_rendered_turns_and_model_session_summaries(
    tmp_path,
):
    from rich.console import Console
    from ocmonitor.config import ConfigManager
    from ocmonitor.models.analytics import TimeframeAnalyzer
    from ocmonitor.services.live_monitor import LiveMonitor, WorkflowWrapper
    from ocmonitor.utils.data_loader import DataLoader

    now_ms = int(time.time() * 1000)
    db_path = tmp_path / "copilot_turns.db"
    conn = sqlite3.connect(db_path)
    _create_v2_schema(conn)
    conn.execute(
        "INSERT INTO project VALUES (?, ?, ?, ?, ?)",
        ("proj_cop", "/workspace/copilot-demo", "copilot-demo", now_ms - 5000, now_ms),
    )
    conn.execute(
        "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "ses_cop",
            "proj_cop",
            None,
            "cop",
            "/workspace/copilot-demo",
            "Copilot Opus Session",
            "2.1.4",
            None,
            None,
            "build",
            json.dumps({"providerID": "github-copilot", "id": "claude-opus-5.5"}),
            now_ms - 4000,
            now_ms - 1000,
        ),
    )
    conn.execute(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "msg_u_cop",
            "ses_cop",
            1,
            "user",
            now_ms - 3500,
            now_ms - 3500,
            json.dumps(
                {
                    "time": {"created": now_ms - 3500},
                    "text": "Audit pricing",
                    "files": [],
                    "agents": [],
                }
            ),
        ),
    )
    conn.execute(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "msg_a_cop",
            "ses_cop",
            2,
            "assistant",
            now_ms - 3000,
            now_ms - 2000,
            json.dumps(
                {
                    "time": {"created": now_ms - 3000, "completed": now_ms - 2000},
                    "agent": "build",
                    "model": {"providerID": "github-copilot", "id": "claude-opus-5.5"},
                    "cost": 0.010636,
                    "finish": "stop",
                    "tokens": {
                        "input": 4,
                        "output": 427,
                        "reasoning": 104,
                        "cache": {"read": 0, "write": 125978},
                    },
                    "content": [{"type": "text", "text": "Done"}],
                }
            ),
        ),
    )
    conn.commit()
    conn.close()

    pricing = ConfigManager().load_pricing_data(no_remote=True)
    sessions = SQLiteProcessor.load_all_sessions(db_path)
    assert len(sessions) == 1
    session = sessions[0]

    # 1. Session summary and model breakdown use corrected .640526 cost
    assert session.calculate_total_cost(pricing) == Decimal("0.640526")
    breakdown = TimeframeAnalyzer.create_model_breakdown(sessions, pricing)
    assert breakdown.total_cost == Decimal("0.640526")

    # 2. SQLite model detail uses shared calculate_cost and matches .640526
    loader = DataLoader(db_path=db_path)
    detail = loader.get_model_detail("claude-opus-5.5", pricing)
    assert detail is not None
    assert detail.total_cost == Decimal("0.640526")

    # 3. Rendered Turns picker table and Turn detail show corrected cost
    from rich.console import Console
    from ocmonitor.ui.theme import get_theme

    console = Console(
        record=True, width=120, force_terminal=False, theme=get_theme("dark")
    )
    monitor = LiveMonitor(pricing_data=pricing, console=console)
    monitor._db_path = db_path
    workflow = WorkflowWrapper(
        {
            "main_session": session,
            "sub_agents": [],
            "all_sessions": [session],
            "project_name": "copilot-demo",
            "display_title": "Copilot Opus Session",
            "session_count": 1,
            "sub_agent_count": 0,
            "has_sub_agents": False,
            "workflow_id": "ses_cop",
        },
        pricing_data=pricing,
    )
    assert workflow.total_tokens.reasoning == 104

    turn_rows = monitor._describe_recent_turns(workflow)
    assert len(turn_rows) == 1
    assert turn_rows[0]["cost"] == Decimal("0.640526")

    picker_table = monitor._build_recent_turn_picker_table(
        turn_rows, title="Copilot Opus Session"
    )
    with monitor.console.capture() as capture:
        monitor.console.print(picker_table)
    picker_text = capture.get()
    assert "$0.64" in picker_text

    detail_renderables = monitor._build_turn_detail_renderables(session.files[0])
    with monitor.console.capture() as capture:
        for renderable in detail_renderables:
            monitor.console.print(renderable)
    detail_text = capture.get()
    assert "$0.64" in detail_text
    assert "$0.01" not in detail_text


def test_session_analyzer_forwards_force_recalculate_to_get_model_detail_consistently_with_overview(
    tmp_path, monkeypatch
):
    from ocmonitor.services.session_analyzer import SessionAnalyzer

    now_ms = int(time.time() * 1000)
    db_path = tmp_path / "analyzer_recalc.db"
    conn = sqlite3.connect(db_path)
    _create_v2_schema(conn)
    conn.execute(
        "INSERT INTO project VALUES (?, ?, ?, ?, ?)",
        ("proj_r", "/workspace/recalc-demo", "recalc-demo", now_ms - 5000, now_ms),
    )
    conn.execute(
        "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "ses_recalc",
            "proj_r",
            None,
            "recalc",
            "/workspace/recalc-demo",
            "Recalc Session",
            "2.1.4",
            None,
            None,
            "build",
            json.dumps({"providerID": "anthropic", "id": "claude-sonnet-4-5"}),
            now_ms - 4000,
            now_ms - 1000,
        ),
    )
    # Recorded positive cost 0.050 intentionally differs from token estimate:
    # (1000*3 + (300+200)*15 + 500*0.30 + 100*3.75) / 1M = 0.011025
    conn.execute(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "msg_r1",
            "ses_recalc",
            1,
            "assistant",
            now_ms - 3000,
            now_ms - 2000,
            json.dumps(
                {
                    "time": {"created": now_ms - 3000, "completed": now_ms - 2000},
                    "agent": "build",
                    "model": {"providerID": "anthropic", "id": "claude-sonnet-4-5"},
                    "cost": 0.050,
                    "finish": "stop",
                    "tokens": {
                        "input": 1000,
                        "output": 300,
                        "reasoning": 200,
                        "cache": {"read": 500, "write": 100},
                    },
                    "content": [{"type": "text", "text": "Answer"}],
                }
            ),
        ),
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("OCMONITOR_DATABASE_FILE", str(db_path))
    pricing = {
        "anthropic/claude-sonnet-4-5": ModelPricing(
            input=Decimal("3.0"),
            output=Decimal("15.0"),
            cacheWrite=Decimal("3.75"),
            cacheRead=Decimal("0.30"),
            contextWindow=200000,
            sessionQuota=Decimal("10.0"),
        )
    }

    analyzer = SessionAnalyzer(pricing_data=pricing)
    sessions = analyzer.analyze_all_sessions()

    # 1. Default and explicit force_recalculate=False preserve recorded positive cost (0.050)
    overview_default = analyzer.create_model_breakdown(sessions)
    detail_default = analyzer.get_model_detail("claude-sonnet-4-5")
    overview_false = analyzer.create_model_breakdown(sessions, force_recalculate=False)
    detail_false = analyzer.get_model_detail(
        "claude-sonnet-4-5", force_recalculate=False
    )

    assert overview_default.total_cost == Decimal("0.050")
    assert detail_default is not None
    assert detail_default.total_cost == Decimal("0.050")
    assert overview_false.total_cost == Decimal("0.050")
    assert detail_false is not None
    assert detail_false.total_cost == Decimal("0.050")

    # 2. Explicit force_recalculate=True recalculates consistently in overview and detail
    overview_recalc = analyzer.create_model_breakdown(sessions, force_recalculate=True)
    detail_recalc = analyzer.get_model_detail(
        "claude-sonnet-4-5", force_recalculate=True
    )

    assert overview_recalc.total_cost == Decimal("0.011025")
    assert detail_recalc is not None
    assert detail_recalc.total_cost == Decimal("0.011025")


def test_v2_recent_turn_trigger_lookup_distinguishes_user_synthetic_compaction_shell_and_files(
    tmp_path, monkeypatch
):
    """Verify v2 seq-ordered trigger lookup resolves user, compaction, synthetic, shell, and file prompts."""
    from ocmonitor.models.session import SessionData
    from ocmonitor.services.live_monitor import LiveMonitor, WorkflowWrapper

    db_path = tmp_path / "opencode.db"
    conn = _create_v2_turn_count_db(db_path, [("ses_trig", None, "build")])

    def _assistant_payload(text_part=None, reasoning_part=None):
        content = []
        if reasoning_part:
            content.append({"type": "reasoning", "text": reasoning_part})
        if text_part:
            content.append({"type": "text", "text": text_part})
        return {
            "agent": "build",
            "model": {"providerID": "anthropic", "modelID": "claude-sonnet-4-5"},
            "tokens": {"input": 400, "output": 80, "cache": {"read": 100, "write": 0}},
            "time": {"created": 5_000, "completed": 6_000},
            "content": content,
        }

    # Intentionally give seq 1..10 identical or non-monotonic time_created values so seq ordering decides
    rows = [
        (1, "user", {"type": "user", "content": [{"type": "text", "text": "Initial human feature request"}]}),
        (2, "assistant", _assistant_payload(text_part="Implemented initial slice")),
        (3, "compaction", {"type": "compaction", "summary": "Summarized 40 earlier messages"}),
        (4, "assistant", _assistant_payload(text_part="Resumed after context compaction")),
        (5, "synthetic", {"type": "synthetic", "content": [{"type": "text", "text": "Continue verification check"}]}),
        (6, "assistant", _assistant_payload(reasoning_part="Inspecting verification output before replying")),
        (7, "shell", {"type": "shell", "command": "git status --short"}),
        (8, "assistant", _assistant_payload(text_part="Checked working tree status")),
        (9, "user", {"type": "user", "content": [], "files": [{"name": "screenshot.png"}]}),
        (10, "assistant", _assistant_payload(text_part="Reviewed attached screenshot")),
    ]
    for seq, msg_type, payload in rows:
        conn.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                f"ses_trig-m-{seq}",
                "ses_trig",
                seq,
                msg_type,
                5_000,
                6_000,
                json.dumps(payload),
            ),
        )
    conn.commit()

    turns = SQLiteProcessor.load_session_messages(conn, "ses_trig")
    conn.close()
    assert [t.raw_data["_message_id"] for t in turns] == [
        "ses_trig-m-2",
        "ses_trig-m-4",
        "ses_trig-m-6",
        "ses_trig-m-8",
        "ses_trig-m-10",
    ]

    monkeypatch.setenv("OCMONITOR_DATABASE_FILE", str(db_path))
    monitor = LiveMonitor(pricing_data={}, init_from_db=False)

    summaries = [monitor._extract_turn_message_summary(turn) for turn in turns]
    assert summaries[0]["user"] == "Initial human feature request"
    assert summaries[1]["user"] == "[compaction] Summarized 40 earlier messages"
    assert summaries[2]["user"] == "[synthetic] Continue verification check"
    assert summaries[2]["assistant"] == "not available in this turn record"
    assert (
        monitor._extract_turn_reasoning_summary(turns[2])
        == "Inspecting verification output before replying"
    )
    assert summaries[3]["user"] == "[shell] git status --short"
    assert summaries[4]["user"] == "[files attached]"

    session = SessionData(
        session_id="ses_trig",
        files=turns,
        session_title="Trigger Demo",
        project_path="/workspace/demo",
        agent="build",
    )
    workflow = WorkflowWrapper(
        {
            "main_session": session,
            "sub_agents": [],
            "all_sessions": [session],
            "project_name": "demo",
            "display_title": "Trigger Demo",
            "session_count": 1,
            "sub_agent_count": 0,
            "has_sub_agents": False,
            "workflow_id": "ses_trig",
        },
        pricing_data={},
    )
    descriptors = [
        {
            "turn": turn,
            "session_id": turn.session_id,
            "agent": turn.agent or "build",
            "model": turn.display_model,
            "tokens_input": turn.tokens.input,
            "tokens_output": turn.tokens.output,
            "tokens_cache_read": turn.tokens.cache_read,
            "tokens_cache_write": turn.tokens.cache_write,
            "tokens_total": turn.tokens.total,
            "duration_ms": 1000,
            "cost": Decimal("0.01"),
            "finish_reason": "stop",
            "activity_ts": float(idx + 1),
        }
        for idx, turn in enumerate(turns)
    ]
    table = monitor._build_recent_turn_picker_table(descriptors, "Recent Turns")
    previews = [cell.plain for cell in table.columns[12]._cells]

    assert (
        previews[0]
        == "U: Initial human feature request → A: Implemented initial slice"
    )
    assert "U: [compaction]" not in previews[1]
    assert (
        previews[1]
        == "[compaction] Summarized 40 earlier messages → A: Resumed after context compaction"
    )
    assert (
        previews[2]
        == "[synthetic] Continue verification check → Think: Inspecting verification output before replying"
    )
    assert (
        previews[3]
        == "[shell] git status --short → A: Checked working tree status"
    )
    assert previews[4] == "U: [files attached] → A: Reviewed attached screenshot"


def test_v2_session_part_tool_usage_aggregates_counts_tokens_models_and_hybrid_fallback(
    tmp_path,
):
    """Verify Contract 1: OpenCode v2 `session_part` tool queries + hybrid inline fallback without double-counting."""
    db_path = tmp_path / "opencode_session_part.db"
    conn = sqlite3.connect(db_path)
    _create_v2_schema(conn)
    assert SQLiteProcessor._has_session_part_table(conn) is False

    conn.executescript(
        """
        CREATE TABLE session_part (
            message_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            ordinal INTEGER NOT NULL,
            type TEXT NOT NULL,
            call_id TEXT,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL,
            data TEXT NOT NULL,
            PRIMARY KEY (message_id, ordinal)
        );
        """
    )
    assert SQLiteProcessor._has_session_part_table(conn) is True

    now_ms = 10_000
    conn.execute(
        "INSERT INTO project VALUES (?, ?, ?, ?, ?)",
        ("proj_sp", "/workspace/sp", "sp-demo", now_ms, now_ms),
    )
    for sid, parent_id, agent in [
        ("ses_root", None, "build_oc_v2"),
        ("ses_child", "ses_root", "explore"),
    ]:
        conn.execute(
            "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                sid,
                "proj_sp",
                parent_id,
                sid,
                "/workspace/sp",
                sid,
                "2.4.0",
                None,
                None,
                agent,
                None,
                now_ms,
                now_ms,
            ),
        )

    # 1) Post-migration v2 message: content=[], tool parts live in session_part.
    #    3 terminal tools (read completed, read error, shell completed) + 1 running + 1 reasoning.
    #    Tokens (300 in, 90 out, 600 cr, 30 cw) split evenly across the 3 terminal tools (100/30/200/10 each).
    conn.execute(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "m_sp_1",
            "ses_root",
            1,
            "assistant",
            1_000,
            2_000,
            json.dumps(
                {
                    "agent": "build_oc_v2",
                    "model": {"providerID": "openai", "id": "gpt-5.4"},
                    "tokens": {
                        "input": 300,
                        "output": 90,
                        "reasoning": 0,
                        "cache": {"read": 600, "write": 30},
                    },
                    "time": {"created": 1_000, "completed": 2_000},
                    "finish": "tool-calls",
                    "content": [],
                }
            ),
        ),
    )
    sp_rows_1 = [
        (0, "reasoning", None, {"type": "reasoning", "text": "Checking files"}),
        (1, "tool", "c1", {"type": "tool", "name": "read", "state": {"status": "completed", "input": {"path": "a.py"}}}),
        (2, "tool", "c2", {"type": "tool", "name": "read", "state": {"status": "error", "input": {"path": "missing.py"}}}),
        (3, "tool", "c3", {"type": "tool", "name": "shell", "state": {"status": "completed", "input": {"command": "pytest"}}}),
        (4, "tool", "c4", {"type": "tool", "name": "shell", "state": {"status": "running", "input": {"command": "sleep 5"}}}),
    ]
    for ordinal, ptype, call_id, pdata in sp_rows_1:
        conn.execute(
            "INSERT INTO session_part VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("m_sp_1", "ses_root", ordinal, ptype, call_id, 1_100, 1_200, json.dumps(pdata)),
        )

    # 2) Hybrid pre-migration v2 message in child session: inline $.content only, NO session_part rows.
    conn.execute(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "m_inline",
            "ses_child",
            1,
            "assistant",
            3_000,
            4_000,
            json.dumps(
                {
                    "agent": "explore",
                    "model": {"providerID": "anthropic", "id": "claude-sonnet-4-5"},
                    "tokens": {
                        "input": 100,
                        "output": 40,
                        "reasoning": 0,
                        "cache": {"read": 200, "write": 10},
                    },
                    "time": {"created": 3_000, "completed": 4_000},
                    "finish": "tool-calls",
                    "content": [
                        {
                            "type": "tool",
                            "name": "grep",
                            "state": {"status": "completed", "input": {"pattern": "TODO"}},
                        }
                    ],
                }
            ),
        ),
    )

    # 3) Message with BOTH session_part AND inline $.content must NOT double-count inline $.content.
    conn.execute(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "m_both",
            "ses_root",
            2,
            "assistant",
            5_000,
            6_000,
            json.dumps(
                {
                    "agent": "build_oc_v2",
                    "model": {"providerID": "openai", "id": "gpt-5.4"},
                    "tokens": {
                        "input": 50,
                        "output": 10,
                        "reasoning": 0,
                        "cache": {"read": 0, "write": 0},
                    },
                    "time": {"created": 5_000, "completed": 6_000},
                    "finish": "tool-calls",
                    "content": [
                        {
                            "type": "tool",
                            "name": "shell",
                            "state": {"status": "completed"},
                        }
                    ],
                }
            ),
        ),
    )
    conn.execute(
        "INSERT INTO session_part VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "m_both",
            "ses_root",
            0,
            "tool",
            "c_both",
            5_100,
            5_200,
            json.dumps({"type": "tool", "name": "shell", "state": {"status": "completed"}}),
        ),
    )
    conn.commit()
    conn.close()

    # Site 1: load_tool_usage_for_sessions
    flat_stats = SQLiteProcessor.load_tool_usage_for_sessions(
        ["ses_root", "ses_child"], db_path
    )
    flat_by_name = {s.tool_name: s for s in flat_stats}
    assert set(flat_by_name) == {"read", "shell", "grep"}

    assert flat_by_name["read"].total_calls == 2
    assert flat_by_name["read"].success_count == 1
    assert flat_by_name["read"].failure_count == 1
    assert flat_by_name["read"].input_tokens == 200
    assert flat_by_name["read"].output_tokens == 60
    assert flat_by_name["read"].cache_read_tokens == 400
    assert flat_by_name["read"].cache_write_tokens == 20

    assert flat_by_name["shell"].total_calls == 2
    assert flat_by_name["shell"].success_count == 2
    assert flat_by_name["shell"].failure_count == 0
    assert flat_by_name["shell"].input_tokens == 150
    assert flat_by_name["shell"].output_tokens == 40
    assert flat_by_name["shell"].cache_read_tokens == 200
    assert flat_by_name["shell"].cache_write_tokens == 10

    assert flat_by_name["grep"].total_calls == 1
    assert flat_by_name["grep"].success_count == 1
    assert flat_by_name["grep"].input_tokens == 100
    assert flat_by_name["grep"].output_tokens == 40

    # Site 2: load_tool_usage_by_model_for_sessions
    by_model = SQLiteProcessor.load_tool_usage_by_model_for_sessions(
        ["ses_root", "ses_child"], db_path
    )
    grouped = {(m.agent_name, m.model_name): m for m in by_model}
    assert set(grouped) == {
        ("build_oc_v2", "gpt-5.4"),
        ("explore", "claude-sonnet-4-5"),
    }
    build_tools = {t.tool_name: t for t in grouped[("build_oc_v2", "gpt-5.4")].tool_stats}
    assert build_tools["read"].total_calls == 2
    assert build_tools["read"].input_tokens == 200
    assert build_tools["shell"].total_calls == 2
    assert build_tools["shell"].input_tokens == 150
    explore_tools = {t.tool_name: t for t in grouped[("explore", "claude-sonnet-4-5")].tool_stats}
    assert explore_tools["grep"].total_calls == 1
    assert explore_tools["grep"].input_tokens == 100

    # Site 3: get_model_detail_stats Query 3
    gpt_detail = SQLiteProcessor.get_model_detail_stats("gpt-5.4", {}, db_path=db_path)
    assert gpt_detail is not None
    gpt_detail_tools = {t.tool_name: t for t in gpt_detail.tool_stats}
    assert gpt_detail_tools["read"].total_calls == 2
    assert gpt_detail_tools["read"].success_count == 1
    assert gpt_detail_tools["read"].failure_count == 1
    assert gpt_detail_tools["shell"].total_calls == 2
    assert gpt_detail_tools["shell"].success_count == 2

    sonnet_detail = SQLiteProcessor.get_model_detail_stats(
        "anthropic/claude-sonnet-4-5", {}, db_path=db_path
    )
    assert sonnet_detail is not None
    assert [(t.tool_name, t.total_calls) for t in sonnet_detail.tool_stats] == [
        ("grep", 1)
    ]

