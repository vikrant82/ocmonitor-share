"""Loading-boundary tests for pinned live refresh and workflow pickers.

These tests exercise the public picker entry points and data-source seams. They
intentionally make hydration APIs fail so metadata-only discovery cannot regress
into loading interaction histories just to display a choice.
"""

from datetime import datetime
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch
import pytest
from rich.console import Console

from ocmonitor.services.live_monitor import LiveMonitor
from ocmonitor.utils.file_utils import FileProcessor
from ocmonitor.utils.sqlite_utils import SQLiteProcessor
import ocmonitor.services.live_monitor as live_monitor_module


def _file_session_metadata(session_id: str) -> SimpleNamespace:
    return SimpleNamespace(
        session_id=session_id,
        session_path=Path("/sessions") / session_id,
        agent=None,
        project_name="project",
        start_time=datetime(2025, 1, 1),
        end_time=None,
        display_title=f"Title {session_id}",
        last_activity_ts=1_735_689_600.0,
    )


def _metadata_only_failure(*args, **kwargs):
    raise AssertionError("picker hydrated session interaction history")


class TestMetadataOnlyWorkflowPicker:
    def test_file_picker_discovers_metadata_without_hydrating_sessions(
        self, monkeypatch, tmp_path
    ):
        discovered = [_file_session_metadata("file-workflow")]
        discover = patch.object(
            FileProcessor, "discover_session_metadata", return_value=discovered
        )
        monkeypatch.setattr(FileProcessor, "load_all_sessions", _metadata_only_failure)
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        monkeypatch.setattr(monitor.console, "input", lambda _: "1")
        monkeypatch.setattr(monitor, "_print_workflow_picker_table", lambda *_: None)

        with discover as discover_mock:
            selected = monitor.pick_file_workflow(str(tmp_path))

        assert selected == "file-workflow"
        discover_mock.assert_called_once_with(str(tmp_path), limit=50)

    def test_sqlite_picker_discovers_metadata_without_hydrating_sessions(
        self, monkeypatch, tmp_path
    ):
        db_path = tmp_path / "opencode.db"
        db_path.touch()
        metadata = {
            "workflow_id": "sqlite-workflow",
            "main_session_id": "sqlite-workflow",
            "member_session_ids": ["sqlite-workflow", "sqlite-subagent"],
            "display_title": "SQLite title",
            "project_name": "project",
            "session_count": 2,
            "sub_agent_count": 1,
            "last_activity_ts": 1_735_689_600_000,
        }
        monkeypatch.setattr(SQLiteProcessor, "find_database_path", lambda: db_path)
        active = patch.object(
            SQLiteProcessor, "list_active_workflow_metadata", return_value=[]
        )
        recent = patch.object(
            SQLiteProcessor, "list_recent_workflow_metadata", return_value=[metadata]
        )
        monkeypatch.setattr(
            SQLiteProcessor, "get_all_active_workflows", _metadata_only_failure
        )
        monkeypatch.setattr(
            SQLiteProcessor, "get_recent_workflows", _metadata_only_failure
        )
        monkeypatch.setattr(SQLiteProcessor, "get_workflow_by_id", _metadata_only_failure)
        monkeypatch.setattr(SQLiteProcessor, "load_session_data", _metadata_only_failure)
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        monkeypatch.setattr(monitor.console, "input", lambda _: "1")
        monkeypatch.setattr(monitor, "_print_workflow_picker_table", lambda *_: None)

        with active, recent as recent_mock:
            selected = monitor.pick_sqlite_workflow()

        assert selected == "sqlite-workflow"
        recent_mock.assert_called_once_with(db_path, limit=5)

    def test_sqlite_picker_renders_metrics_without_hydrating_sessions_or_reading_parts(
        self, monkeypatch, tmp_path
    ):
        from io import StringIO
        from decimal import Decimal
        from ocmonitor.config import ModelPricing
        from ocmonitor.ui.theme import get_theme

        db_path = tmp_path / "opencode.db"
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            CREATE TABLE project (id TEXT PRIMARY KEY, worktree TEXT, name TEXT);
            CREATE TABLE session_v2 (
                id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT,
                title TEXT, directory TEXT, time_created INTEGER NOT NULL
            );
            CREATE TABLE session_message (
                id TEXT NOT NULL UNIQUE, session_id TEXT NOT NULL,
                seq INTEGER NOT NULL, type TEXT NOT NULL,
                time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL,
                data TEXT NOT NULL, PRIMARY KEY (session_id, seq)
            );
            CREATE TABLE part (
                id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT, data TEXT
            );
            """
        )
        conn.execute(
            "INSERT INTO project VALUES (?, ?, ?)",
            ("proj", "/work/picker-app", "picker-app"),
        )
        conn.execute(
            "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?)",
            ("ses_root_long_id_001", "proj", None, "Picker Root", "/work/picker-app", 1000),
        )
        conn.execute(
            "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?)",
            ("ses_sub_001", "proj", "ses_root_long_id_001", "Sub Worker", "/work/picker-app", 2000),
        )
        conn.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "m1",
                "ses_root_long_id_001",
                1,
                "assistant",
                1000,
                1500,
                json.dumps(
                    {
                        "time": {"created": 1000, "completed": 1500},
                        "model": {"providerID": "anthropic", "id": "claude-sonnet-4.5"},
                        "cost": 0.42,
                        "tokens": {
                            "input": 20000,
                            "output": 2000,
                            "reasoning": 500,
                            "cache": {"read": 80000, "write": 0},
                        },
                    }
                ),
            ),
        )
        conn.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "m2",
                "ses_sub_001",
                1,
                "assistant",
                2000,
                2500,
                json.dumps(
                    {
                        "time": {"created": 2000, "completed": 2500},
                        "model": {"providerID": "openai", "id": "gpt-5.4"},
                        "cost": 0.08,
                        "tokens": {
                            "input": 5000,
                            "output": 500,
                            "reasoning": 100,
                            "cache": {"read": 34500, "write": 0},
                        },
                    }
                ),
            ),
        )
        conn.commit()
        conn.close()

        monkeypatch.setattr(SQLiteProcessor, "find_database_path", lambda: db_path)
        monkeypatch.setattr(
            SQLiteProcessor, "get_all_active_workflows", _metadata_only_failure
        )
        monkeypatch.setattr(
            SQLiteProcessor, "get_recent_workflows", _metadata_only_failure
        )
        monkeypatch.setattr(SQLiteProcessor, "get_workflow_by_id", _metadata_only_failure)
        monkeypatch.setattr(SQLiteProcessor, "load_session_data", _metadata_only_failure)
        monkeypatch.setattr(
            SQLiteProcessor, "load_session_messages", _metadata_only_failure
        )

        real_get_conn = SQLiteProcessor._get_connection

        def guarded_conn(path):
            raw_conn = real_get_conn(path)
            raw_conn.set_authorizer(
                lambda action, arg1, *_rest: (
                    sqlite3.SQLITE_DENY
                    if arg1 in {"part", "session_part"}
                    else sqlite3.SQLITE_OK
                )
            )
            return raw_conn

        monkeypatch.setattr(SQLiteProcessor, "_get_connection", staticmethod(guarded_conn))

        pricing = {
            "anthropic/claude-sonnet-4.5": ModelPricing(
                input=Decimal("3.0"),
                output=Decimal("15.0"),
                cacheWrite=Decimal("3.75"),
                cacheRead=Decimal("0.30"),
                contextWindow=200000,
                sessionQuota=Decimal("10.0"),
            )
        }
        buf = StringIO()
        console = Console(file=buf, theme=get_theme("dark"), force_terminal=False)
        monitor = LiveMonitor(pricing_data=pricing, console=console, init_from_db=False)
        monkeypatch.setattr(monitor.console, "input", lambda _: "1")

        selected = monitor.pick_sqlite_workflow(last=5)

        assert selected == "ses_root_long_id_001"
        rendered = buf.getvalue()
        assert "claude-sonnet-4.5" in rendered
        assert "1+1 sub" in rendered
        assert "142k" in rendered
        assert "100k/200k (50%)" in rendered
        assert "$0.50" in rendered
        assert "ses_root_long_id_001" in rendered

    def test_sqlite_picker_summary_skips_init_poll_and_np_navigation_but_runs_on_list(
        self, monkeypatch, tmp_path
    ):
        db_path = tmp_path / "opencode.db"
        db_path.touch()
        monkeypatch.setattr(SQLiteProcessor, "find_database_path", lambda: db_path)

        wf_a = {
            "workflow_id": "wf-a",
            "main_session_id": "wf-a",
            "member_session_ids": ["wf-a"],
            "display_title": "Workflow A",
            "project_name": "proj",
            "session_count": 1,
            "sub_agent_count": 0,
            "last_activity_ts": 2_000_000,
            "active": True,
        }
        wf_b = {
            "workflow_id": "wf-b",
            "main_session_id": "wf-b",
            "member_session_ids": ["wf-b"],
            "display_title": "Workflow B",
            "project_name": "proj",
            "session_count": 1,
            "sub_agent_count": 0,
            "last_activity_ts": 1_000_000,
            "active": True,
        }
        monkeypatch.setattr(
            SQLiteProcessor, "list_active_workflow_metadata", lambda *_a, **_k: [wf_a, wf_b]
        )
        monkeypatch.setattr(
            SQLiteProcessor, "list_recent_workflow_metadata", lambda *_a, **_k: []
        )

        summary_calls = []
        monkeypatch.setattr(
            SQLiteProcessor,
            "summarize_workflow_picker_metrics",
            classmethod(
                lambda cls, workflows, **_kwargs: (
                    summary_calls.append([w["workflow_id"] for w in workflows]) or {}
                )
            ),
        )

        # 1. __init__(init_from_db=True) must NOT run picker summary
        monitor = LiveMonitor(pricing_data={}, init_from_db=True)
        assert summary_calls == []

        class _NoopLive:
            def __init__(self, *_a, **_k):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def update(self, *_a, **_k):
                pass

            def stop(self):
                pass

            def start(self, **_k):
                pass

        hydrated_stub = lambda wf_id: {
            "workflow_id": wf_id,
            "main_session": SimpleNamespace(session_id=wf_id, files=[], non_zero_token_files=[]),
            "sub_agents": [],
            "all_sessions": [SimpleNamespace(session_id=wf_id, files=[], non_zero_token_files=[])],
            "project_name": "proj",
            "display_title": wf_id,
            "session_count": 1,
            "sub_agent_count": 0,
            "has_sub_agents": False,
        }
        monkeypatch.setattr(live_monitor_module, "Live", _NoopLive)
        monkeypatch.setattr(monitor, "_enable_raw_input_mode", lambda: True)
        monkeypatch.setattr(monitor, "_disable_raw_input_mode", lambda: None)
        monkeypatch.setattr(
            monitor, "_hydrate_sqlite_metadata_workflow", lambda meta, _db: hydrated_stub(meta["workflow_id"])
        )
        monkeypatch.setattr(
            monitor, "_refresh_sqlite_workflow_metadata", lambda meta, _db: meta
        )
        monkeypatch.setattr(
            monitor, "_generate_sqlite_workflow_dashboard", lambda *_a, **_k: "dash"
        )
        monkeypatch.setattr(
            monitor, "_pick_workflow_during_live", lambda *_a, **_k: None
        )

        # 2. Startup + timer poll (None) + 'n' + '1' must NOT run picker summary; 'l' MUST run it once
        commands = iter([None, "n", "1", "l", "q"])
        monkeypatch.setattr(monitor, "_poll_live_switch_command", lambda: next(commands))

        monitor.start_sqlite_workflow_monitoring(
            refresh_interval=0, interactive_switch=True
        )
        assert summary_calls == [["wf-a", "wf-b"]]


class TestPinnedRefreshLoadingScope:
    """Pinned refresh must not fall back to eager workflow enumeration."""

    def test_file_pinned_refresh_uses_selected_workflow_without_grouping_others(
        self, monkeypatch, tmp_path
    ):
        selected = _file_session_metadata("selected")
        other = _file_session_metadata("other")
        discovered = patch.object(
            FileProcessor,
            "discover_session_metadata",
            return_value=[selected, other],
        )
        monkeypatch.setattr(FileProcessor, "load_all_sessions", _metadata_only_failure)
        monkeypatch.setattr(
            FileProcessor, "load_sessions_by_id",
            lambda _path, ids: [SimpleNamespace(session_id=ids[0])],
        )
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        monkeypatch.setattr(
            monitor.session_grouper, "group_sessions",
            lambda sessions: [SimpleNamespace(workflow_id=sessions[0].session_id)],
        )

        with discovered:
            # The selected-only entry point is expected to return just the
            # pinned workflow, even when discovery sees unrelated metadata.
            workflows = monitor._get_file_active_workflows(
                str(tmp_path), selected_session_id="selected"
            )

        assert [workflow.workflow_id for workflow in workflows] == ["selected"]

    def test_sqlite_pinned_refresh_does_not_hydrate_unselected_workflows(
        self, monkeypatch, tmp_path
    ):
        db_path = tmp_path / "opencode.db"
        db_path.touch()
        selected = {
            "workflow_id": "selected",
            "main_session_id": "selected",
            "member_session_ids": ["selected"],
            "display_title": "Selected",
            "project_name": "project",
            "session_count": 1,
            "sub_agent_count": 0,
            "last_activity_ts": 1_735_689_600_000,
            "active": True,
            "is_orphan": True,
        }
        other = {**selected, "workflow_id": "other", "main_session_id": "other"}
        monkeypatch.setattr(SQLiteProcessor, "find_database_path", lambda: db_path)
        monkeypatch.setattr(
            SQLiteProcessor,
            "list_active_workflow_metadata",
            lambda *_args, **_kwargs: [selected, other],
        )
        monkeypatch.setattr(
            SQLiteProcessor, "list_recent_workflow_metadata", lambda *_args, **_kwargs: []
        )
        monkeypatch.setattr(
            SQLiteProcessor, "get_all_active_workflows", _metadata_only_failure
        )
        hydrate = patch.object(
            SQLiteProcessor, "load_workflow_from_metadata",
            return_value={"workflow_id": "selected"},
        )
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)

        with hydrate as hydrate_mock:
            workflows = monitor._get_sqlite_active_workflows(selected_session_id="selected")

        assert [workflow["workflow_id"] for workflow in workflows] == ["selected"]
        assert hydrate_mock.call_args.args[0]["workflow_id"] == "selected"


class TestLiveLoopLoadingScope:
    class _Live:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def update(self, *_args, **_kwargs):
            pass

        def stop(self):
            pass

        def start(self, **_kwargs):
            pass

    @staticmethod
    def _workflow(workflow_id):
        session = SimpleNamespace(session_id=workflow_id)
        return SimpleNamespace(
            workflow_id=workflow_id,
            main_session=SimpleNamespace(session_id=workflow_id),
            all_sessions=[session],
            has_sub_agents=False,
            session_count=1,
            sub_agent_count=0,
        )

    @staticmethod
    def _candidate(workflow_id, activity):
        member = SimpleNamespace(session_id=workflow_id)
        return SimpleNamespace(
            workflow_id=workflow_id,
            all_sessions=[member],
            main_session=member,
            display_title=workflow_id,
            project_name="project",
            session_count=1,
            sub_agent_count=0,
            last_activity_ts=activity,
            end_time=None,
        )

    @staticmethod
    def _sqlite_candidate(workflow_id, activity):
        return {
            "workflow_id": workflow_id,
            "main_session_id": workflow_id,
            "member_session_ids": [workflow_id],
            "display_title": workflow_id,
            "project_name": "project",
            "session_count": 1,
            "sub_agent_count": 0,
            "last_activity_ts": activity,
            "active": True,
            "is_orphan": False,
        }

    def test_file_timer_refresh_hydrates_only_initially_selected_workflow(
        self, monkeypatch, tmp_path
    ):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        candidates = [self._candidate("selected", 2), self._candidate("other", 1)]
        hydrate = patch.object(
            monitor, "_hydrate_file_metadata_workflow",
            side_effect=lambda _path, metadata: self._workflow(metadata.workflow_id),
        )
        monkeypatch.setattr(monitor, "_get_file_workflow_metadata", lambda *_a, **_k: candidates)
        monkeypatch.setattr(monitor.session_grouper, "group_session_metadata", lambda *_a, **_k: candidates)
        monkeypatch.setattr(FileProcessor, "refresh_session_metadata", lambda _path, cache, **_kwargs: cache)
        monkeypatch.setattr(monitor, "_generate_workflow_dashboard", lambda *_a, **_k: "view")
        monkeypatch.setattr(monitor, "_poll_live_switch_command", lambda: None)
        commands = iter([None, "q"])
        monkeypatch.setattr(monitor, "_poll_live_switch_command", lambda: next(commands))
        monkeypatch.setattr(monitor, "_enable_raw_input_mode", lambda: True)
        monkeypatch.setattr(live_monitor_module, "Live", self._Live)

        with hydrate as hydrate_mock:
            monitor.start_monitoring(str(tmp_path), refresh_interval=0, interactive_switch=True)

        assert [call.args[1].workflow_id for call in hydrate_mock.call_args_list] == [
            "selected", "selected"
        ]
        assert monitor._get_file_workflow_metadata  # metadata provider remains separate

    def test_file_live_switch_refreshes_metadata_then_hydrates_only_target(
        self, monkeypatch, tmp_path
    ):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        selected = self._candidate("selected", 2)
        other = self._candidate("other", 1)
        candidates = [selected, other]
        discover = patch.object(
            monitor, "_get_file_workflow_metadata", return_value=candidates
        )
        hydrated = patch.object(
            monitor, "_hydrate_file_metadata_workflow",
            side_effect=lambda _path, metadata: self._workflow(metadata.workflow_id),
        )
        monkeypatch.setattr(monitor, "_generate_workflow_dashboard", lambda *_a, **_k: "view")
        commands = iter(["l", "q"])
        monkeypatch.setattr(monitor, "_poll_live_switch_command", lambda: next(commands))
        monkeypatch.setattr(monitor, "_pick_workflow_during_live", lambda *_a, **_k: "other")
        monkeypatch.setattr(monitor, "_enable_raw_input_mode", lambda: True)
        monkeypatch.setattr(live_monitor_module, "Live", self._Live)

        with discover as discover_mock, hydrated as hydrate_mock:
            monitor.start_monitoring(str(tmp_path), refresh_interval=60, interactive_switch=True)

        assert discover_mock.call_count == 2  # startup snapshot plus explicit l refresh
        assert [call.args[1].workflow_id for call in hydrate_mock.call_args_list] == [
            "selected", "other"
        ]

    def test_sqlite_timer_refresh_hydrates_only_selected_metadata(self, monkeypatch):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        selected = self._sqlite_candidate("selected", 2)
        other = self._sqlite_candidate("other", 1)
        monkeypatch.setattr(SQLiteProcessor, "find_database_path", lambda: Path("/tmp/db"))
        discover = patch.object(monitor, "_get_sqlite_workflow_metadata", return_value=[selected, other])
        hydrate = patch.object(
            monitor, "_hydrate_sqlite_metadata_workflow",
            side_effect=lambda metadata, _db: {"workflow_id": metadata["workflow_id"],
                                               "main_session": SimpleNamespace(session_id=metadata["workflow_id"]),
                                               "all_sessions": [SimpleNamespace(session_id=metadata["workflow_id"])],
                                               "has_sub_agents": False, "session_count": 1,
                                               "sub_agent_count": 0},
        )
        refreshed_selected = {**selected, "member_session_ids": ["selected", "spawned-child"], "session_count": 2}
        monkeypatch.setattr(SQLiteProcessor, "get_workflow_metadata_by_id", lambda workflow_id, _db: {**refreshed_selected, "workflow_id": workflow_id})
        monkeypatch.setattr(monitor, "_generate_sqlite_workflow_dashboard", lambda *_a, **_k: "view")
        commands = iter([None, "q"])
        monkeypatch.setattr(monitor, "_poll_live_switch_command", lambda: next(commands))
        monkeypatch.setattr(monitor, "_enable_raw_input_mode", lambda: True)
        monkeypatch.setattr(live_monitor_module, "Live", self._Live)

        with discover as discover_mock, hydrate as hydrate_mock:
            monitor.start_sqlite_workflow_monitoring(refresh_interval=0, interactive_switch=True)

        assert [call.args[0]["member_session_ids"] for call in hydrate_mock.call_args_list] == [
            ["selected"], ["selected", "spawned-child"],
        ]
        discover_mock.assert_called_once()

    def test_sqlite_orphan_survives_repeated_refresh_using_metadata_snapshot(
        self, monkeypatch
    ):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        orphan = {
            **self._sqlite_candidate("missing-parent", 0),
            "main_session_id": "orphan-child-a",
            "member_session_ids": ["orphan-child-a", "orphan-child-b"],
            "is_orphan": True,
            "last_activity_ts": None,
        }
        refreshed_orphan = {**orphan, "member_session_ids": [
            "orphan-child-a", "orphan-child-b", "orphan-child-c"
        ]}
        monkeypatch.setattr(SQLiteProcessor, "find_database_path", lambda: Path("/tmp/db"))
        discover = patch.object(monitor, "_get_sqlite_workflow_metadata", return_value=[orphan])
        hydration_ids = []

        def hydrate(metadata, _db):
            hydration_ids.append((metadata["workflow_id"], list(metadata["member_session_ids"])))
            return {
                "workflow_id": metadata["workflow_id"],
                "main_session": SimpleNamespace(session_id=metadata["main_session_id"]),
                "all_sessions": [SimpleNamespace(session_id=item) for item in metadata["member_session_ids"]],
                "has_sub_agents": True,
                "session_count": 2,
                "sub_agent_count": 1,
            }

        monkeypatch.setattr(monitor, "_hydrate_sqlite_metadata_workflow", hydrate)
        monkeypatch.setattr(SQLiteProcessor, "get_workflow_metadata_by_id", lambda workflow_id, _db: refreshed_orphan)
        monkeypatch.setattr(monitor, "_generate_sqlite_workflow_dashboard", lambda *_a, **_k: "view")
        commands = iter([None, None, "q"])
        monkeypatch.setattr(monitor, "_poll_live_switch_command", lambda: next(commands))
        monkeypatch.setattr(monitor, "_enable_raw_input_mode", lambda: True)
        monkeypatch.setattr(live_monitor_module, "Live", self._Live)

        with discover as discover_mock:
            monitor.start_sqlite_workflow_monitoring(
                refresh_interval=0, selected_session_id="orphan-child-a", interactive_switch=True
            )

        assert hydration_ids == [
            ("missing-parent", ["orphan-child-a", "orphan-child-b"]),
            ("missing-parent", ["orphan-child-a", "orphan-child-b", "orphan-child-c"]),
            ("missing-parent", ["orphan-child-a", "orphan-child-b", "orphan-child-c"]),
        ]
        discover_mock.assert_called_once()

    def test_recent_turn_refresh_reloads_selected_only_without_candidate_scan(
        self, monkeypatch, tmp_path
    ):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        selected = self._candidate("selected", 2)
        other = self._candidate("other", 1)
        monkeypatch.setattr(monitor, "_get_file_workflow_metadata", lambda *_a, **_k: [selected, other])
        monkeypatch.setattr(monitor.session_grouper, "group_session_metadata", lambda *_a, **_k: [selected, other])
        monkeypatch.setattr(FileProcessor, "refresh_session_metadata", lambda _path, cache, **_kwargs: cache)
        hydrate = patch.object(
            monitor, "_hydrate_file_metadata_workflow",
            side_effect=lambda _path, metadata: self._workflow(metadata.workflow_id),
        )
        inspect = patch.object(monitor, "_inspect_recent_turns_during_live", side_effect=lambda _live, _workflow, _title, _interactive, **kwargs: kwargs["refresh_workflow"]())
        monkeypatch.setattr(monitor, "_generate_workflow_dashboard", lambda *_a, **_k: "view")
        commands = iter(["t", "q"])
        monkeypatch.setattr(monitor, "_poll_live_switch_command", lambda: next(commands))
        monkeypatch.setattr(monitor, "_enable_raw_input_mode", lambda: True)
        monkeypatch.setattr(live_monitor_module, "Live", self._Live)

        with hydrate as hydrate_mock, inspect:
            monitor.start_monitoring(str(tmp_path), refresh_interval=60, interactive_switch=True)

        assert [call.args[1].workflow_id for call in hydrate_mock.call_args_list] == [
            "selected", "selected"
        ]

    @pytest.mark.parametrize("refresh_via_turns", [False, True])
    def test_file_refresh_discovers_new_child_without_requery_or_unrelated_hydration(
        self, monkeypatch, tmp_path, refresh_via_turns
    ):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        selected = self._candidate("selected", 2)
        other = self._candidate("other", 1)
        discover = patch.object(
            monitor, "_get_file_workflow_metadata", return_value=[selected, other]
        )
        child = _file_session_metadata("ses_child")
        child = SimpleNamespace(**{**child.__dict__, "agent": "subagent"})

        def refresh_metadata(_path, cache, limit=None):
            cache.entries[child.session_id] = child
            return cache

        monkeypatch.setattr(FileProcessor, "refresh_session_metadata", refresh_metadata)

        def group_metadata(sessions):
            by_id = {item.session_id: item for item in sessions}
            root = by_id["selected"]
            return [
                SimpleNamespace(
                    workflow_id="selected",
                    all_sessions=[root, *([by_id["ses_child"]] if "ses_child" in by_id else [])],
                    end_time=None,
                ),
                SimpleNamespace(workflow_id="other", all_sessions=[by_id["other"]], end_time=None),
            ]

        monkeypatch.setattr(monitor.session_grouper, "group_session_metadata", group_metadata)
        hydration_ids = []

        def hydrate(_path, metadata):
            hydration_ids.append([item.session_id for item in metadata.all_sessions])
            return self._workflow(metadata.workflow_id)

        monkeypatch.setattr(monitor, "_hydrate_file_metadata_workflow", hydrate)
        monkeypatch.setattr(monitor, "_generate_workflow_dashboard", lambda *_a, **_k: "view")
        if refresh_via_turns:
            monkeypatch.setattr(
                monitor, "_inspect_recent_turns_during_live",
                lambda _live, _workflow, _title, _interactive, **kwargs: kwargs["refresh_workflow"](),
            )
        commands = iter(["t", "q"] if refresh_via_turns else [None, "q"])
        monkeypatch.setattr(monitor, "_poll_live_switch_command", lambda: next(commands))
        monkeypatch.setattr(monitor, "_enable_raw_input_mode", lambda: True)
        monkeypatch.setattr(live_monitor_module, "Live", self._Live)

        with discover as discover_mock:
            monitor.start_monitoring(
                str(tmp_path), refresh_interval=0 if not refresh_via_turns else 60,
                interactive_switch=True,
            )

        discover_mock.assert_called_once()
        assert hydration_ids == [["selected"], ["selected", "ses_child"]]

    def test_file_live_refresh_finds_child_outside_candidate_limit_without_old_parses(
        self, monkeypatch, tmp_path
    ):
        import json
        import os

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)

        def write_session(session_id, agent, created):
            session_dir = tmp_path / session_id
            session_dir.mkdir()
            (session_dir / "inter_0001.json").write_text(json.dumps({
                "agent": agent,
                "tokens": {"input": 1},
                "time": {"created": created, "completed": created + 1000},
                "path": {"cwd": "/work/project"},
            }))
            return session_dir

        selected_dir = write_session("ses_selected", "main", 1700000000000)
        os.utime(selected_dir, (500, 500))
        old_dirs = [
            write_session(f"ses_old_{index}", "main", 1700000000000 + index)
            for index in range(10)
        ]
        for index, path in enumerate(old_dirs):
            os.utime(path, (400 - index, 400 - index))

        selected = _file_session_metadata("ses_selected")
        selected = SimpleNamespace(**{**selected.__dict__, "session_path": selected_dir})
        candidate = SimpleNamespace(
            workflow_id="ses_selected", all_sessions=[selected], main_session=selected,
            display_title="selected", project_name="project", session_count=1,
            sub_agent_count=0, last_activity_ts=1, end_time=None,
        )
        startup_candidates = [candidate]
        for index, old_dir in enumerate(old_dirs):
            old_metadata = _file_session_metadata(f"ses_old_{index}")
            old_metadata = SimpleNamespace(**{**old_metadata.__dict__, "session_path": old_dir})
            startup_candidates.append(SimpleNamespace(
                workflow_id=old_metadata.session_id, all_sessions=[old_metadata],
                main_session=old_metadata, display_title=old_metadata.session_id,
                project_name="project", session_count=1, sub_agent_count=0,
                last_activity_ts=1, end_time=None,
            ))
        monkeypatch.setattr(monitor, "_get_file_workflow_metadata", lambda *_a, **_k: startup_candidates)

        def group_metadata(sessions):
            by_id = {item.session_id: item for item in sessions}
            return [SimpleNamespace(
                workflow_id="ses_selected",
                all_sessions=[by_id["ses_selected"]] + ([by_id["ses_child"]] if "ses_child" in by_id else []),
                end_time=None,
            )]

        monkeypatch.setattr(monitor.session_grouper, "group_session_metadata", group_metadata)
        parsed = []
        original = FileProcessor._discover_session_directory_metadata

        def recording_parser(path):
            parsed.append(Path(path).name)
            return original(path)

        monkeypatch.setattr(FileProcessor, "_discover_session_directory_metadata", recording_parser)
        hydrated = []

        def hydrate(_path, metadata):
            ids = [item.session_id for item in metadata.all_sessions]
            hydrated.append(ids)
            return self._workflow(metadata.workflow_id)

        monkeypatch.setattr(monitor, "_hydrate_file_metadata_workflow", hydrate)
        monkeypatch.setattr(monitor, "_generate_workflow_dashboard", lambda *_a, **_k: "view")
        commands = iter([None, "q"])
        monkeypatch.setattr(monitor, "_poll_live_switch_command", lambda: next(commands))
        monkeypatch.setattr(monitor, "_enable_raw_input_mode", lambda: True)
        monkeypatch.setattr(live_monitor_module, "Live", self._Live)

        def add_child():
            child_dir = write_session("ses_child", "subagent", 1700000005000)
            os.utime(child_dir, (1, 1))  # Older than every pre-existing candidate.

        # Add after startup has recorded the baseline, before the timer refresh.
        original_poll = monitor._poll_live_switch_command
        first = True

        def poll_and_add():
            nonlocal first
            command = original_poll()
            if first:
                add_child()
                first = False
            return command

        monkeypatch.setattr(monitor, "_poll_live_switch_command", poll_and_add)
        monitor.start_monitoring(
            str(tmp_path), refresh_interval=0, interactive_switch=True, last=1
        )

        assert parsed == ["ses_child"]
        assert hydrated == [["ses_selected"], ["ses_selected", "ses_child"]]

    def test_completed_turn_counts_query_selected_sqlite_ids_only(self, monkeypatch):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        workflow = {"all_sessions": [SimpleNamespace(session_id="main"), SimpleNamespace(session_id="child")]}
        monkeypatch.setattr(SQLiteProcessor, "find_database_path", lambda: Path("/tmp/db"))
        count = patch.object(SQLiteProcessor, "get_completed_turn_counts", return_value={"agent": 3})

        with count as count_mock:
            assert monitor._get_completed_turn_counts(workflow, sqlite_mode=True) == {"agent": 3}
            assert monitor._get_completed_turn_counts(workflow, sqlite_mode=True) == {"agent": 3}
            assert monitor._get_completed_turn_counts(self._workflow("file"), sqlite_mode=False) is None

        count_mock.assert_called_once_with(["main", "child"], Path("/tmp/db"))

    def test_recent_turn_summary_uses_stored_prompt_metric_and_unavailable_label(self):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)

        available = monitor._completed_turn_summary({"build": 2}).plain
        unavailable = monitor._completed_turn_summary(None).plain

        assert "Completed stored prompts by agent:" in available
        assert "known synthetic excluded" in available
        assert "build: 2" in available
        assert "Completed stored prompts by agent:" in unavailable
        assert "Unavailable" in unavailable
        assert "known synthetic excluded" in unavailable

    def test_file_mode_input_counts_stay_unavailable_and_recent_turns_stay_completed_only(self):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        workflow = {"all_sessions": [SimpleNamespace(session_id="file-session")]}

        input_counts = monitor._get_input_counts(workflow, sqlite_mode=False)
        recent_turn_summary = monitor._completed_turn_summary({"build": 2}).plain

        assert input_counts is None
        assert "Completed stored prompts by agent:" in recent_turn_summary
        assert "build: 2" in recent_turn_summary
        assert "Inputs (approx)" not in recent_turn_summary

    def test_sqlite_input_estimates_use_separate_data_from_recent_completed_turns(
        self, monkeypatch, tmp_path
    ):
        db_path = tmp_path / "input-counts.db"
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            CREATE TABLE session (
                id TEXT PRIMARY KEY, project_id TEXT NOT NULL, parent_id TEXT,
                title TEXT, time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL
            );
            CREATE TABLE message (
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
                time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL, data TEXT NOT NULL
            );
            CREATE TABLE part (
                id TEXT PRIMARY KEY, message_id TEXT NOT NULL, session_id TEXT NOT NULL,
                time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL, data TEXT NOT NULL
            );
            """
        )
        conn.execute(
            "INSERT INTO session VALUES ('root', 'project', NULL, 'title', 1, 1)"
        )
        messages = [
            ("u1", 2, {"role": "user", "agent": "build"}),
            ("a1", 3, {"role": "assistant", "parentID": "u1", "finish": "stop"}),
            ("u2", 4, {"role": "user", "agent": "build"}),
        ]
        for message_id, timestamp, payload in messages:
            conn.execute(
                "INSERT INTO message VALUES (?, 'root', ?, ?, ?)",
                (message_id, timestamp, timestamp, json.dumps(payload)),
            )
        for part_id, message_id, timestamp in (("p1", "u1", 2), ("p2", "u2", 4)):
            conn.execute(
                "INSERT INTO part VALUES (?, ?, 'root', ?, ?, ?)",
                (
                    part_id,
                    message_id,
                    timestamp,
                    timestamp,
                    json.dumps({"type": "text", "text": "user request"}),
                ),
            )
        conn.commit()
        conn.close()
        monkeypatch.setenv("OCMONITOR_DATABASE_FILE", str(db_path))

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        workflow = {"all_sessions": [SimpleNamespace(session_id="root")]}
        input_counts = monitor._get_input_counts(workflow, sqlite_mode=True)
        completed_turn_counts = monitor._get_completed_turn_counts(
            workflow, sqlite_mode=True
        )

        assert input_counts == {
            "by_agent": {"build": 2}, "unattributed": 0, "total": 2
        }
        assert completed_turn_counts == {"build": 1}
        summary = monitor._completed_turn_summary(completed_turn_counts).plain
        assert "Completed stored prompts by agent:" in summary
        assert "build: 1" in summary
        assert "Inputs (approx)" not in summary

    def test_recent_turn_manual_refresh_updates_completed_count_summary(self, monkeypatch):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        monkeypatch.setattr("ocmonitor.services.live_monitor.sys.stdin.isatty", lambda: True)
        monkeypatch.setattr(monitor, "_describe_recent_turns", lambda *_a, **_k: [])
        commands = iter(["R", "q"])
        monkeypatch.setattr(monitor, "_poll_recent_turn_command", lambda: next(commands))
        refreshed_workflow = {"all_sessions": [SimpleNamespace(session_id="selected")]}
        monkeypatch.setattr(monitor, "_generate_workflow_dashboard", lambda *_a, **_k: "view")
        live = SimpleNamespace(update=lambda *_a, **_k: None)
        refresh = lambda: refreshed_workflow
        counts = iter([{"agent": 1}, {"agent": 2}])
        count_calls = []
        rendered_counts = []

        def resolve(workflow):
            count_calls.append(workflow)
            return next(counts)

        monkeypatch.setattr(
            monitor, "_completed_turn_summary",
            lambda summary: rendered_counts.append(summary) or "summary",
        )

        monitor._inspect_recent_turns_during_live(
            live,
            {"all_sessions": [SimpleNamespace(session_id="selected")]},
            "Recent Turns",
            False,
            refresh_workflow=refresh,
            refresh_interval=99,
            resolve_completed_turn_counts=resolve,
        )

        assert len(count_calls) == 2
        assert count_calls[1] is refreshed_workflow
        assert rendered_counts == [{"agent": 1}, {"agent": 2}]

    @pytest.mark.parametrize("refresh_mode", ["timer", "manual"])
    def test_recent_turn_disappeared_file_selection_clears_stale_data_and_can_quit(
        self, monkeypatch, tmp_path, refresh_mode
    ):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        monkeypatch.setattr("ocmonitor.services.live_monitor.sys.stdin.isatty", lambda: True)
        rendered_tables = []

        def build_table(descriptors, *_args, **_kwargs):
            rendered_tables.append(list(descriptors))
            return f"turns:{descriptors}"

        monkeypatch.setattr(monitor, "_build_recent_turn_picker_table", build_table)
        turn_commands = iter(([None, "q"] if refresh_mode == "timer" else ["R", "q"]))
        monkeypatch.setattr(monitor, "_poll_recent_turn_command", lambda: next(turn_commands))
        live_commands = iter(["t", "q"])
        monkeypatch.setattr(monitor, "_poll_live_switch_command", lambda: next(live_commands))
        monkeypatch.setattr(monitor, "_enable_raw_input_mode", lambda: True)
        monkeypatch.setattr(live_monitor_module, "Live", self._Live)
        selected = self._candidate("deleted-parent", 2)
        monkeypatch.setattr(monitor, "_get_file_workflow_metadata", lambda *_a, **_k: [selected])
        monkeypatch.setattr(monitor, "_hydrate_file_metadata_workflow", lambda _path, metadata: self._workflow(metadata.workflow_id))
        monkeypatch.setattr(FileProcessor, "refresh_session_metadata", lambda _path, cache, **_kwargs: SimpleNamespace(
            entries={}, dir_mtimes_ns={}, known_dir_ids=set()
        ))
        monkeypatch.setattr(monitor, "_describe_recent_turns", lambda *_a, **_k: [{"turn": "deleted-parent-turn"}])
        monkeypatch.setattr(monitor, "_generate_workflow_dashboard", lambda *_a, **_k: "view")
        updates = []
        monkeypatch.setattr(self._Live, "update", lambda self, renderable, **_kwargs: updates.append(renderable))

        monitor.start_monitoring(
            str(tmp_path), refresh_interval=0 if refresh_mode == "timer" else 99,
            interactive_switch=True,
        )

        assert rendered_tables[-1] == []
        assert updates[-1].renderables[0] == (
            "[status.error]Selected workflow is no longer available. "
            "Live monitoring will stop.[/status.error]"
        )
        assert "deleted-parent-turn" not in str(updates[-1].renderables)
        assert monitor._live_status_line == (
            "Selected workflow is no longer available. Live monitoring will stop."
        )
