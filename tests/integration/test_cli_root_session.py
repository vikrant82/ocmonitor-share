"""Public CLI tests for the root-level live-session shortcut."""

from __future__ import annotations

import fcntl
import json
import os
import pty
import re
import select
import sqlite3
import struct
import subprocess
import sys
import termios
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from ocmonitor.cli import cli


REQUESTED_SESSION_ID = "ses_requested_dashboard"


def _create_two_workflow_database(database_path: Path) -> None:
    """Create two real v2 workflows, with the requested one not most recent."""
    now_ms = int(time.time() * 1000)
    conn = sqlite3.connect(database_path)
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
        ("proj_cli", "/workspace/cli-shortcut", "cli-shortcut", now_ms - 60000, now_ms),
    )

    sessions = [
        (REQUESTED_SESSION_ID, "Requested Dashboard Focus", now_ms - 20000),
        ("ses_default_distractor", "Default Dashboard Distractor", now_ms - 5000),
    ]
    for session_id, title, updated_at in sessions:
        conn.execute(
            "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                session_id,
                "proj_cli",
                None,
                "root",
                "/workspace/cli-shortcut",
                title,
                "2.1.4",
                None,
                None,
                "build",
                json.dumps({"providerID": "openai", "id": "gpt-test"}),
                updated_at - 10000,
                updated_at,
            ),
        )
        conn.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                f"{session_id}_user",
                session_id,
                1,
                "user",
                updated_at - 3000,
                updated_at - 3000,
                json.dumps({"time": {"created": updated_at - 3000}, "text": "Inspect this workflow"}),
            ),
        )
        conn.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                f"{session_id}_assistant",
                session_id,
                2,
                "assistant",
                updated_at - 2000,
                updated_at - 1000,
                json.dumps(
                    {
                        "time": {"created": updated_at - 2000, "completed": updated_at - 1000},
                        "agent": "build",
                        "model": {"providerID": "openai", "id": "gpt-test"},
                        "cost": 0.01,
                        "finish": "stop",
                        "tokens": {
                            "input": 800,
                            "output": 200,
                            "reasoning": 0,
                            "cache": {"read": 50, "write": 0},
                        },
                        "content": [{"type": "text", "text": title}],
                    }
                ),
            ),
        )
    conn.commit()
    conn.close()


def _prepare_cli_environment(tmp_path: Path) -> tuple[Path, Path]:
    database_path = tmp_path / "opencode.db"
    _create_two_workflow_database(database_path)
    config_path = tmp_path / "config.toml"
    config_path.write_text("[ui]\nlive_refresh_interval = 13\n", encoding="utf-8")
    return database_path, config_path


def _prepare_cli_runner_environment(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    config_path = tmp_path / "isolated-config.toml"
    config_path.write_text("[ui]\nlive_refresh_interval = 13\n", encoding="utf-8")
    xdg_path = tmp_path / "isolated-xdg"
    xdg_path.mkdir()
    return config_path, {
        "XDG_DATA_HOME": str(xdg_path),
        "OCMONITOR_DATABASE_FILE": str(tmp_path / "missing-opencode.db"),
    }


def _run_cli_in_pty(
    args: list[str], database_path: Path, tmp_path: Path
) -> tuple[int, str]:
    """Run the installed public CLI entry point on a bounded pseudo-terminal."""
    master_fd, slave_fd = pty.openpty()
    fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 48, 180, 0, 0))
    isolated_xdg = tmp_path / "xdg"
    isolated_xdg.mkdir(exist_ok=True)
    env = os.environ.copy()
    project_root = Path(__file__).resolve().parents[2]
    env.update(
        {
            "XDG_DATA_HOME": str(isolated_xdg),
            "OCMONITOR_DATABASE_FILE": str(database_path),
            "PYTHONPATH": str(project_root)
            + os.pathsep
            + env.get("PYTHONPATH", ""),
            "PYTHONUNBUFFERED": "1",
            "TERM": "xterm-256color",
        }
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", "from ocmonitor.cli import main; main()", *args],
        cwd=project_root,
        env=env,
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        close_fds=True,
        start_new_session=True,
    )
    os.close(slave_fd)
    output = bytearray()
    sent_quit = False
    deadline = time.monotonic() + 12
    try:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            readable, _, _ = select.select([master_fd], [], [], 0.1)
            if readable:
                try:
                    output.extend(os.read(master_fd, 65536))
                except OSError:
                    break
            plain_output = re.sub(
                r"\x1b\[[0-?]*[ -/]*[@-~]", "", output.decode("utf-8", errors="replace")
            )
            if (
                not sent_quit
                and f"Pinned mode: tracking selected ID {REQUESTED_SESSION_ID}" in plain_output
                and "Interactive controls enabled: press n/p/l/t/1..9/q" in plain_output
                and "Requested Dashboard Focus" in plain_output
            ):
                os.write(master_fd, b"q")
                sent_quit = True

        if not sent_quit:
            plain_output = re.sub(
                r"\x1b\[[0-?]*[ -/]*[@-~]", "", output.decode("utf-8", errors="replace")
            )
            raise AssertionError(
                "CLI did not display the pinned interactive requested workflow before timeout; "
                f"exit={proc.poll()}, output={plain_output[-4000:]}"
            )
        return_code = proc.wait(timeout=5)
        while select.select([master_fd], [], [], 0)[0]:
            try:
                chunk = os.read(master_fd, 65536)
                if not chunk:
                    break
                output.extend(chunk)
            except OSError:
                break
        return return_code, re.sub(
            r"\x1b\[[0-?]*[ -/]*[@-~]", "", output.decode("utf-8", errors="replace")
        )
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
        os.close(master_fd)


def _assert_requested_dashboard(output: str) -> None:
    assert f"Pinned mode: tracking selected ID {REQUESTED_SESSION_ID}" in output
    assert "Interactive controls enabled: press n/p/l/t/1..9/q" in output
    assert "Update interval: 13 seconds" in output
    assert "Requested Dashboard Focus" in output
    assert "Default Dashboard Distractor" not in output


@pytest.mark.parametrize("root_option", ["-s", "--session-id"])
def test_root_session_id_opens_requested_interactive_workflow(
    tmp_path: Path, root_option: str
) -> None:
    database_path, config_path = _prepare_cli_environment(tmp_path)
    return_code, output = _run_cli_in_pty(
        ["--config", str(config_path), "--no-remote", root_option, REQUESTED_SESSION_ID],
        database_path,
        tmp_path,
    )

    assert return_code == 0
    _assert_requested_dashboard(output)


def test_live_short_source_option_still_selects_sqlite(tmp_path: Path) -> None:
    database_path, config_path = _prepare_cli_environment(tmp_path)
    return_code, output = _run_cli_in_pty(
        [
            "--config",
            str(config_path),
            "--no-remote",
            "live",
            "-s",
            "sqlite",
            "--session-id",
            REQUESTED_SESSION_ID,
            "--interactive-switch",
        ],
        database_path,
        tmp_path,
    )

    assert return_code == 0
    _assert_requested_dashboard(output)


def test_root_session_id_requires_value() -> None:
    result = CliRunner().invoke(cli, ["-s"])

    assert result.exit_code == 2
    assert "requires an argument" in result.output


def test_no_arguments_still_displays_root_help() -> None:
    result = CliRunner().invoke(cli, [])

    assert result.exit_code in {0, 2}
    assert "Usage:" in result.output
    assert "Options:" in result.output
    assert "-s, --session-id TEXT" in result.output


def test_root_options_without_command_keep_missing_command_error(
    tmp_path: Path,
) -> None:
    config_path, env = _prepare_cli_runner_environment(tmp_path)
    result = CliRunner().invoke(
        cli,
        ["--config", str(config_path), "--no-remote"],
        env=env,
    )

    assert result.exit_code == 2
    assert "Missing command." in result.output


@pytest.mark.parametrize("session_value", ["", "  \t\n"])
@pytest.mark.parametrize("option", ["-s", "--session-id"])
def test_root_session_id_rejects_empty_or_whitespace_values(
    tmp_path: Path, option: str, session_value: str
) -> None:
    config_path, env = _prepare_cli_runner_environment(tmp_path)
    result = CliRunner().invoke(
        cli,
        [
            "--config",
            str(config_path),
            "--no-remote",
            option,
            session_value,
        ],
        env=env,
    )

    assert result.exit_code == 2
    assert "must not be empty or whitespace" in result.output


def test_root_session_id_cannot_be_combined_with_subcommand(tmp_path: Path) -> None:
    _, config_path = _prepare_cli_environment(tmp_path)
    result = CliRunner().invoke(
        cli,
        [
            "--config",
            str(config_path),
            "--no-remote",
            "-s",
            REQUESTED_SESSION_ID,
            "config",
            "show",
        ],
    )

    assert result.exit_code == 2
    assert "cannot be combined with a subcommand" in result.output
