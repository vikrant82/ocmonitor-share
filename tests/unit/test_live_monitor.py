from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import pytest
from rich.text import Text
from ocmonitor.config import PathsConfig
from ocmonitor.services.live_monitor import LiveMonitor


class TestMultiWorkflowTracking:
    @staticmethod
    def _metadata(workflow_id, activity, **extra):
        return {
            "workflow_id": workflow_id,
            "main_session_id": workflow_id,
            "member_session_ids": [workflow_id],
            "last_activity_ts": activity,
            "active": True,
            **extra,
        }

    def test_tracks_multiple_active_workflows_from_metadata(self, monkeypatch, tmp_path):
        candidates = [self._metadata("session-a", 10), self._metadata("session-b", 20)]
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.find_database_path",
            lambda: str(tmp_path / "test.db"),
        )
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.list_active_workflow_metadata",
            lambda _: candidates,
        )
        monitor = LiveMonitor(
            pricing_data={}, paths_config=PathsConfig(messages_dir=str(tmp_path))
        )

        assert monitor._get_tracked_workflow_ids() == {"session-a", "session-b"}
        assert monitor._displayed_workflow_id == "session-b"
        assert monitor._get_displayed_workflow() is candidates[1]

    def test_initial_tracking_uses_only_active_metadata(self, monkeypatch, tmp_path):
        active = self._metadata("session-active", 20)
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.find_database_path",
            lambda: str(tmp_path / "test.db"),
        )
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.list_active_workflow_metadata",
            lambda _: [active],
        )
        monitor = LiveMonitor(
            pricing_data={}, paths_config=PathsConfig(messages_dir=str(tmp_path))
        )

        assert monitor._get_tracked_workflow_ids() == {"session-active"}
        assert "session-ended" not in monitor._get_tracked_workflow_ids()

    def test_displays_most_recently_active_metadata(self, monkeypatch, tmp_path):
        older = self._metadata("session-old", 100)
        newer = self._metadata("session-new", 200)
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.find_database_path",
            lambda: str(tmp_path / "test.db"),
        )
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.list_active_workflow_metadata",
            lambda _: [older, newer],
        )
        monitor = LiveMonitor(
            pricing_data={}, paths_config=PathsConfig(messages_dir=str(tmp_path))
        )

        assert monitor._get_displayed_workflow() is newer

    def test_selected_workflow_switch_resolves_from_metadata(self, monkeypatch, tmp_path):
        candidates = [self._metadata("workflow-a", 100), self._metadata("workflow-b", 200)]
        hydrated = {"workflow_id": "workflow-b", "all_sessions": []}
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.find_database_path",
            lambda: tmp_path / "test.db",
        )
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.list_active_workflow_metadata",
            lambda *_args, **_kwargs: candidates,
        )
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.load_workflow_from_metadata",
            lambda metadata, _db: {"workflow_id": metadata["workflow_id"], "all_sessions": []},
        )
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)

        result = monitor._get_sqlite_active_workflows(selected_session_id="workflow-b")

        assert result == [hydrated]

    def test_selected_hydration_tracks_sub_agents(self, monkeypatch, tmp_path):
        candidate = self._metadata(
            "main-session", 200, member_session_ids=["main-session", "sub-agent-1"],
            session_count=2, sub_agent_count=1,
        )
        hydrated = {
            "workflow_id": "main-session",
            "all_sessions": [SimpleNamespace(session_id=sid) for sid in candidate["member_session_ids"]],
        }
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.find_database_path",
            lambda: tmp_path / "test.db",
        )
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.list_active_workflow_metadata",
            lambda *_args, **_kwargs: [candidate],
        )
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.load_workflow_from_metadata",
            lambda metadata, _db: hydrated,
        )
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)

        workflows = monitor._get_sqlite_active_workflows(selected_session_id="main-session")

        assert workflows == [hydrated]
        assert {s.session_id for s in workflows[0]["all_sessions"]} == {
            "main-session", "sub-agent-1"
        }
        assert candidate["sub_agent_count"] == 1

    def test_metadata_switch_does_not_hydrate_other_workflow(self, monkeypatch, tmp_path):
        candidates = [
            self._metadata("workflow-a", 100),
            self._metadata("workflow-b", 200),
        ]
        hydrated_ids = []

        def hydrate(metadata, _db):
            hydrated_ids.append(metadata["workflow_id"])
            return {"workflow_id": metadata["workflow_id"], "all_sessions": []}

        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.find_database_path",
            lambda: tmp_path / "test.db",
        )
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.list_active_workflow_metadata",
            lambda *_args, **_kwargs: candidates,
        )
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.load_workflow_from_metadata", hydrate
        )
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)

        selected = monitor._get_sqlite_active_workflows(selected_session_id="workflow-a")

        assert [item["workflow_id"] for item in selected] == ["workflow-a"]
        assert hydrated_ids == ["workflow-a"]


class TestParentActivitySelection:
    @staticmethod
    def _candidate(workflow_id, activity, member_ids=None, **extra):
        return {
            "workflow_id": workflow_id,
            "main_session_id": (member_ids or [workflow_id])[0],
            "member_session_ids": member_ids or [workflow_id],
            "last_activity_ts": activity,
            "active": True,
            **extra,
        }

    def test_selection_uses_parent_activity_only_not_sub_agent(self, monkeypatch, tmp_path):
        # Metadata activity is derived from the parent, not the newer child activity.
        parent_a = self._candidate("workflow-a", 100, ["parent-a", "sub-agent-a"])
        parent_b = self._candidate("workflow-b", 150)
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.find_database_path",
            lambda: tmp_path / "test.db",
        )
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.list_active_workflow_metadata",
            lambda *_args, **_kwargs: [parent_a, parent_b],
        )
        monitor = LiveMonitor(pricing_data={}, init_from_db=True)

        assert monitor._displayed_workflow_id == "workflow-b"
        assert monitor._get_displayed_workflow() is parent_b

    def test_parent_appears_when_dispatching_sub_agent(self, monkeypatch, tmp_path):
        dispatching_parent = self._candidate(
            "workflow-a", 200, ["parent-a", "sub-agent-a"], sub_agent_count=1
        )
        other_parent = self._candidate("workflow-b", 150)
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.find_database_path",
            lambda: tmp_path / "test.db",
        )
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.list_active_workflow_metadata",
            lambda *_args, **_kwargs: [other_parent, dispatching_parent],
        )
        monitor = LiveMonitor(pricing_data={}, init_from_db=True)

        assert monitor._displayed_workflow_id == "workflow-a"
        assert monitor._get_displayed_workflow()["member_session_ids"] == [
            "parent-a", "sub-agent-a"
        ]

    def test_workflow_metadata_includes_all_sub_agents_regardless_of_activity(
        self, monkeypatch, tmp_path
    ):
        candidate = self._candidate(
            "workflow-with-subs", 200,
            ["parent", "sub-ended", "sub-active"], sub_agent_count=2,
        )
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.find_database_path",
            lambda: tmp_path / "test.db",
        )
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.list_active_workflow_metadata",
            lambda *_args, **_kwargs: [candidate],
        )
        monitor = LiveMonitor(pricing_data={}, init_from_db=True)

        displayed = monitor._get_displayed_workflow()

        assert displayed["member_session_ids"] == ["parent", "sub-ended", "sub-active"]
        assert displayed["sub_agent_count"] == 2


class TestOrphanSubAgentDetection:
    @staticmethod
    def _orphan(workflow_id, member_ids, activity=0):
        return {
            "workflow_id": workflow_id,
            "main_session_id": member_ids[0],
            "member_session_ids": member_ids,
            "last_activity_ts": activity,
            "active": True,
            "is_orphan": True,
        }

    def test_single_orphan_group_is_available_from_metadata(self, monkeypatch, tmp_path):
        orphan = self._orphan("missing-parent-id", ["orphan-sub-1", "orphan-sub-2"])
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.find_database_path",
            lambda: tmp_path / "test.db",
        )
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.list_active_workflow_metadata",
            lambda *_args, **_kwargs: [orphan],
        )
        monitor = LiveMonitor(pricing_data={}, init_from_db=True)

        assert monitor._displayed_workflow_id == "missing-parent-id"
        assert monitor._get_displayed_workflow()["is_orphan"] is True
        assert monitor._get_displayed_workflow()["member_session_ids"] == [
            "orphan-sub-1", "orphan-sub-2"
        ]

    def test_multiple_orphan_groups_remain_separate_metadata_workflows(
        self, monkeypatch, tmp_path
    ):
        orphan_a = self._orphan("parent-a", ["sub-a1", "sub-a2"], 100)
        orphan_b = self._orphan("parent-b", ["sub-b1"], 200)
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.find_database_path",
            lambda: tmp_path / "test.db",
        )
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.list_active_workflow_metadata",
            lambda *_args, **_kwargs: [orphan_a, orphan_b],
        )
        monitor = LiveMonitor(pricing_data={}, init_from_db=True)

        assert monitor._get_tracked_workflow_ids() == {"parent-a", "parent-b"}
        assert monitor._displayed_workflow_id == "parent-b"

    def test_normal_and_orphan_workflows_both_remain_tracked(self, monkeypatch, tmp_path):
        normal = {
            **self._orphan("normal-parent", ["normal-parent", "normal-sub"], 200),
            "is_orphan": False,
        }
        orphan = self._orphan("orphan-parent", ["orphan-sub"], 100)
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.find_database_path",
            lambda: tmp_path / "test.db",
        )
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.list_active_workflow_metadata",
            lambda *_args, **_kwargs: [normal, orphan],
        )
        monitor = LiveMonitor(pricing_data={}, init_from_db=True)

        assert monitor._get_tracked_workflow_ids() == {"normal-parent", "orphan-parent"}


class TestLiveMonitorValidation:
    def test_validate_monitoring_setup_uses_default_file_storage_when_path_not_provided(
        self, monkeypatch, tmp_path
    ):
        sessions_dir = tmp_path / "message"
        sessions_dir.mkdir()

        paths_config = PathsConfig(messages_dir=str(sessions_dir))
        monitor = LiveMonitor(pricing_data={}, paths_config=paths_config)

        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.find_database_path",
            lambda: None,
        )
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.FileProcessor.find_session_directories",
            lambda _: [tmp_path / "session-1"],
        )

        result = monitor.validate_monitoring_setup()

        assert result["valid"] is True
        assert result["info"]["sqlite"]["available"] is False
        assert result["info"]["files"]["available"] is True
        assert result["info"]["files"]["path"] == str(sessions_dir)

    def test_validate_monitoring_setup_fails_when_default_file_storage_missing(
        self, monkeypatch, tmp_path
    ):
        missing_dir = tmp_path / "missing"

        paths_config = PathsConfig(messages_dir=str(missing_dir))
        monitor = LiveMonitor(pricing_data={}, paths_config=paths_config)

        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.find_database_path",
            lambda: None,
        )

        result = monitor.validate_monitoring_setup()

        assert result["valid"] is False
        assert (
            "No session data source found. Expected SQLite database or file storage."
            in result["issues"]
        )

    def test_validate_monitoring_setup_uses_explicit_base_path(
        self, monkeypatch, tmp_path
    ):
        explicit_path = tmp_path / "explicit-message"
        explicit_path.mkdir()

        paths_config = PathsConfig(messages_dir=str(tmp_path / "default-message"))
        monitor = LiveMonitor(pricing_data={}, paths_config=paths_config)

        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.find_database_path",
            lambda: None,
        )
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.FileProcessor.find_session_directories",
            lambda _: [tmp_path / "session-1"],
        )

        result = monitor.validate_monitoring_setup(str(explicit_path))

        assert result["valid"] is True
        assert result["info"]["files"]["path"] == str(explicit_path)

    def test_validate_monitoring_setup_no_paths_config_and_no_base_path(
        self, monkeypatch
    ):
        monitor = LiveMonitor(pricing_data={})

        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.find_database_path",
            lambda: None,
        )

        result = monitor.validate_monitoring_setup()

        assert result["valid"] is False
        assert result["info"]["files"]["available"] is False


class TestLiveMonitorToolStatsSourceSelection:
    """Tests for tool stats source selection in live monitor."""

    def test_file_mode_tool_loading_does_not_fallback_to_sqlite(
        self, monkeypatch, tmp_path
    ):
        """Verify file-mode workflow doesn't pull SQLite tool stats even if SQLite is available."""
        sessions_dir = tmp_path / "message"
        sessions_dir.mkdir()

        paths_config = PathsConfig(messages_dir=str(sessions_dir))
        monitor = LiveMonitor(pricing_data={}, paths_config=paths_config)

        # Mock SQLite as available
        db_path = tmp_path / "opencode.db"
        db_path.touch()
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.find_database_path",
            lambda: db_path,
        )

        # Mock file processor to return sessions
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.FileProcessor.find_session_directories",
            lambda _: [tmp_path / "session-1"],
        )

        # Create a mock workflow with session IDs
        from unittest.mock import MagicMock

        mock_workflow = MagicMock()
        mock_workflow.all_sessions = [MagicMock(session_id="ses_file_1")]

        # Call with preferred_source="files"
        tool_stats = monitor._load_tool_stats_for_workflow(
            mock_workflow, preferred_source="files"
        )

        # Should return empty list for file mode, not SQLite data
        assert tool_stats == []

    def test_sqlite_mode_tool_loading_uses_sqlite(self, monkeypatch, tmp_path):
        """Verify SQLite-mode workflow queries SQLite for tool stats."""
        monitor = LiveMonitor(pricing_data={})

        # Mock SQLite as available
        db_path = tmp_path / "opencode.db"
        db_path.touch()
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.find_database_path",
            lambda: db_path,
        )

        # Mock the SQLite processor method to track calls
        from unittest.mock import MagicMock, patch

        mock_stats = [MagicMock(tool_name="bash", total_calls=5)]
        with patch(
            "ocmonitor.services.live_monitor.SQLiteProcessor.load_tool_usage_for_sessions",
            return_value=mock_stats,
        ) as mock_load:
            # Create a mock workflow with session IDs
            mock_workflow = MagicMock()
            mock_workflow.all_sessions = [MagicMock(session_id="ses_sqlite_1")]

            # Call with preferred_source="sqlite"
            tool_stats = monitor._load_tool_stats_for_workflow(
                mock_workflow, preferred_source="sqlite"
            )

            # Should have called SQLite processor
            mock_load.assert_called_once()
            assert tool_stats == mock_stats


class TestLiveMonitorSelection:
    def test_resolve_selected_sqlite_workflow_by_sub_agent_id(self):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)

        workflow_a = {
            "workflow_id": "workflow-a",
            "main_session": MagicMock(session_id="main-a"),
            "all_sessions": [
                MagicMock(session_id="main-a"),
                MagicMock(session_id="sub-a1"),
            ],
            "display_title": "Workflow A",
            "project_name": "proj-a",
            "session_count": 2,
            "sub_agent_count": 1,
        }
        workflow_b = {
            "workflow_id": "workflow-b",
            "main_session": MagicMock(session_id="main-b"),
            "all_sessions": [MagicMock(session_id="main-b")],
            "display_title": "Workflow B",
            "project_name": "proj-b",
            "session_count": 1,
            "sub_agent_count": 0,
        }

        resolved = monitor._resolve_selected_sqlite_workflow(
            [workflow_a, workflow_b], "sub-a1"
        )

        assert resolved is workflow_a

    def test_resolve_selected_file_workflow_by_sub_agent_id(self):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)

        workflow_a = SimpleNamespace(
            workflow_id="workflow-a",
            main_session=SimpleNamespace(session_id="main-a"),
            all_sessions=[
                SimpleNamespace(session_id="main-a"),
                SimpleNamespace(session_id="sub-a1"),
            ],
        )
        workflow_b = SimpleNamespace(
            workflow_id="workflow-b",
            main_session=SimpleNamespace(session_id="main-b"),
            all_sessions=[SimpleNamespace(session_id="main-b")],
        )

        resolved = monitor._resolve_selected_file_workflow(
            [workflow_a, workflow_b], "sub-a1"
        )

        assert resolved is workflow_a

    def test_handle_live_switch_command_next_previous_and_number(self):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)

        descriptors = [
            {"workflow_id": "wf-1"},
            {"workflow_id": "wf-2"},
            {"workflow_id": "wf-3"},
        ]

        new_id, should_quit = monitor._handle_live_switch_command(
            "n", descriptors, "wf-1"
        )
        assert should_quit is False
        assert new_id == "wf-2"

        new_id, should_quit = monitor._handle_live_switch_command(
            "p", descriptors, "wf-2"
        )
        assert should_quit is False
        assert new_id == "wf-1"

        new_id, should_quit = monitor._handle_live_switch_command(
            "3", descriptors, "wf-1"
        )
        assert should_quit is False
        assert new_id == "wf-3"

    def test_file_loader_disables_fallback_in_pinned_mode(self, monkeypatch, tmp_path):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)

        ended_workflow = SimpleNamespace(workflow_id="wf-ended", end_time=1)
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.FileProcessor.load_all_sessions",
            lambda base_path, limit=50: [SimpleNamespace(session_id="ses_1")],
        )
        monkeypatch.setattr(
            monitor.session_grouper,
            "group_sessions",
            lambda sessions: [ended_workflow],
        )

        result = monitor._get_file_active_workflows(str(tmp_path), allow_fallback=False)
        assert result == []

    def test_file_loader_falls_back_to_recent_metadata_and_hydrates_one(
        self, monkeypatch, tmp_path
    ):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        metadata = [
            SimpleNamespace(
                workflow_id=f"wf-{i}",
                all_sessions=[SimpleNamespace(session_id=f"wf-{i}")],
                end_time=1,
                last_activity_ts=10 - i,
            )
            for i in range(10)
        ]
        monkeypatch.setattr(monitor, "_get_file_workflow_metadata", lambda *_a, **_k: metadata[:5])
        hydrated = []

        def hydrate(_base_path, selected):
            hydrated.append(selected.workflow_id)
            return SimpleNamespace(workflow_id=selected.workflow_id)

        monkeypatch.setattr(monitor, "_hydrate_file_metadata_workflow", hydrate)

        result = monitor._get_file_active_workflows(str(tmp_path), allow_fallback=True)

        assert [workflow.workflow_id for workflow in result] == ["wf-0"]
        assert hydrated == ["wf-0"]

    def test_sqlite_loader_disables_fallback_in_pinned_mode(
        self, monkeypatch, tmp_path
    ):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        db_path = tmp_path / "opencode.db"
        db_path.touch()
        active = {"workflow_id": "wf-active", "active": True, "member_session_ids": ["wf-active"]}
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.find_database_path",
            lambda: db_path,
        )
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.list_active_workflow_metadata",
            lambda *_args, **_kwargs: [active],
        )
        recent = MagicMock(return_value=[{"workflow_id": "wf-ended"}])
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.list_recent_workflow_metadata",
            recent,
        )
        hydrated = MagicMock(return_value={"workflow_id": "wf-active"})
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.load_workflow_from_metadata",
            hydrated,
        )

        result = monitor._get_sqlite_active_workflows(allow_fallback=False)

        assert result == [{"workflow_id": "wf-active"}]
        recent.assert_not_called()
        hydrated.assert_called_once_with(active, db_path)

    def test_sqlite_loader_falls_back_to_recent_metadata_and_hydrates_one(
        self, monkeypatch, tmp_path
    ):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        db_path = tmp_path / "opencode.db"
        db_path.touch()
        recent = [
            {
                "workflow_id": f"wf-{i}",
                "active": False,
                "member_session_ids": [f"wf-{i}"],
                "last_activity_ts": 10 - i,
            }
            for i in range(5)
        ]
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.find_database_path",
            lambda: db_path,
        )
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.list_active_workflow_metadata",
            lambda *_args, **_kwargs: [],
        )
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.list_recent_workflow_metadata",
            lambda _db, limit=5: recent[:limit],
        )
        hydrated = []

        def hydrate(metadata, _db):
            hydrated.append(metadata["workflow_id"])
            return {"workflow_id": metadata["workflow_id"]}

        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.load_workflow_from_metadata",
            hydrate,
        )

        result = monitor._get_sqlite_active_workflows(allow_fallback=True)

        assert [workflow["workflow_id"] for workflow in result] == ["wf-0"]
        assert hydrated == ["wf-0"]

    def test_handle_live_switch_command_show_does_not_switch(self):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        monitor._print_workflow_picker_table = MagicMock()

        new_id, should_quit = monitor._handle_live_switch_command(
            "s", [{"workflow_id": "wf-1"}], "wf-1"
        )

        assert should_quit is False
        assert new_id is None
        monitor._print_workflow_picker_table.assert_called_once()

    def test_handle_live_switch_command_invalid_number_does_not_switch(self):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        monitor.console.print = MagicMock()

        new_id, should_quit = monitor._handle_live_switch_command(
            "9", [{"workflow_id": "wf-1"}], "wf-1"
        )

        assert should_quit is False
        assert new_id is None
        monitor.console.print.assert_called()

    def test_handle_live_switch_command_unknown_does_not_switch(self):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        monitor.console.print = MagicMock()

        new_id, should_quit = monitor._handle_live_switch_command(
            "x", [{"workflow_id": "wf-1"}], "wf-1"
        )

        assert should_quit is False
        assert new_id is None
        monitor.console.print.assert_called()

    def test_apply_switch_command_selection_only_switches_on_new_id(self):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)

        selected, switched = monitor._apply_switch_command_selection(None, "wf-1", None)
        assert switched is False
        assert selected is None

        selected, switched = monitor._apply_switch_command_selection(
            None, "wf-1", "wf-1"
        )
        assert switched is False
        assert selected is None

        selected, switched = monitor._apply_switch_command_selection(
            None, "wf-1", "wf-2"
        )
        assert switched is True
        assert selected == "wf-2"

    def test_prompt_for_workflow_selection_accepts_number(self, monkeypatch):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        monkeypatch.setattr(
            monitor, "_print_workflow_picker_table", lambda descriptors, title: None
        )
        monkeypatch.setattr(monitor.console, "input", lambda _: "2")

        selected = monitor._prompt_for_workflow_selection(
            [
                {"workflow_id": "wf-1"},
                {"workflow_id": "wf-2"},
            ],
            "Select Workflow",
        )

        assert selected == "wf-2"

    def test_prompt_for_workflow_selection_interactive_filters_eval_and_text(
        self, monkeypatch
    ):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        rendered_tables = []

        def fake_print(descriptors, title):
            rendered_tables.append(([d["workflow_id"] for d in descriptors], title))

        monkeypatch.setattr(monitor, "_print_workflow_picker_table", fake_print)
        inputs = iter(["e", "-scratch", "1"])
        monkeypatch.setattr(monitor.console, "input", lambda _: next(inputs))

        descriptors = [
            {
                "workflow_id": "wf-eval-title",
                "display_title": "Eval-Harness Run #9",
                "project_name": "harness-repo",
            },
            {
                "workflow_id": "wf-numeric-proj",
                "display_title": "Benchmark Task",
                "project_name": "42019",
            },
            {
                "workflow_id": "wf-scratch",
                "display_title": "Scratch Experiment",
                "project_name": "my-app",
            },
            {
                "workflow_id": "wf-real",
                "display_title": "Fix Auth Flow",
                "project_name": "my-app",
            },
        ]

        selected = monitor._prompt_for_workflow_selection(
            descriptors, "Select Workflow"
        )

        assert selected == "wf-real"
        assert rendered_tables[0][0] == [
            "wf-eval-title",
            "wf-numeric-proj",
            "wf-scratch",
            "wf-real",
        ]
        assert rendered_tables[1][0] == ["wf-scratch", "wf-real"]
        assert "eval-harness/numeric" in rendered_tables[1][1]
        assert rendered_tables[2][0] == ["wf-real"]
        assert "-scratch" in rendered_tables[2][1]

    def test_prompt_for_workflow_selection_all_hidden_can_clear_and_select(
        self, monkeypatch
    ):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        rendered_tables = []
        monkeypatch.setattr(
            monitor,
            "_print_workflow_picker_table",
            lambda descriptors, title: rendered_tables.append(
                [d["workflow_id"] for d in descriptors]
            ),
        )
        inputs = iter(["c", "2"])
        monkeypatch.setattr(monitor.console, "input", lambda _: next(inputs))

        descriptors = [
            {
                "workflow_id": "wf-eval",
                "display_title": "eval-harness",
                "project_name": "101",
            },
            {
                "workflow_id": "wf-keep",
                "display_title": "Main Work",
                "project_name": "ocmonitor",
            },
        ]

        selected = monitor._prompt_for_workflow_selection(
            descriptors,
            "Select Workflow",
            exclude=("Main Work",),
            exclude_eval=True,
        )

        assert selected == "wf-keep"
        assert rendered_tables == [["wf-eval", "wf-keep"]]


class TestLiveMonitorToolStatsByModelSourceSelection:
    def test_file_mode_tool_by_model_returns_empty(self, monkeypatch, tmp_path):
        """Verify file-mode workflow returns empty for tool by model loading."""
        sessions_dir = tmp_path / "message"
        sessions_dir.mkdir()

        paths_config = PathsConfig(messages_dir=str(sessions_dir))
        monitor = LiveMonitor(pricing_data={}, paths_config=paths_config)

        db_path = tmp_path / "opencode.db"
        db_path.touch()
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.find_database_path",
            lambda: db_path,
        )

        from unittest.mock import MagicMock

        mock_workflow = MagicMock()
        mock_workflow.all_sessions = [MagicMock(session_id="ses_file_1")]

        tool_stats = monitor._load_tool_stats_by_model_for_workflow(
            mock_workflow, preferred_source="files"
        )

        assert tool_stats == []

    def test_sqlite_mode_tool_by_model_calls_sqlite(self, monkeypatch, tmp_path):
        """Verify SQLite-mode workflow queries SQLite for tool by model stats."""
        monitor = LiveMonitor(pricing_data={})

        db_path = tmp_path / "opencode.db"
        db_path.touch()
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.SQLiteProcessor.find_database_path",
            lambda: db_path,
        )

        from unittest.mock import MagicMock, patch

        mock_stats = [MagicMock(model_name="claude-3-5-sonnet", tool_stats=[])]
        with patch(
            "ocmonitor.services.live_monitor.SQLiteProcessor.load_tool_usage_by_model_for_sessions",
            return_value=mock_stats,
        ) as mock_load:
            mock_workflow = MagicMock()
            mock_workflow.all_sessions = [MagicMock(session_id="ses_sqlite_1")]

            tool_stats = monitor._load_tool_stats_by_model_for_workflow(
                mock_workflow, preferred_source="sqlite"
            )

            mock_load.assert_called_once()
            assert tool_stats == mock_stats


class TestExecuteWorkflowSwitch:
    """Tests for the _execute_workflow_switch refactored method."""

    def test_execute_workflow_switch_no_switch_when_no_new_id(self, tmp_path):
        """Should return unchanged state when new_id is None."""
        from ocmonitor.services.live_monitor import LiveMonitor
        from ocmonitor.config import PathsConfig

        paths_config = PathsConfig(messages_dir=str(tmp_path))
        monitor = LiveMonitor(pricing_data={}, paths_config=paths_config)
        monitor.prev_tracked = set()

        mock_workflow = MagicMock()
        mock_workflow.workflow_id = "wf-1"
        mock_workflow.all_sessions = [MagicMock(session_id="ses-1")]

        result_id, result_workflow, result_selected = monitor._execute_workflow_switch(
            new_id=None,
            selected_session_id=None,
            current_workflow_id="wf-1",
            current_workflow=mock_workflow,
            active_workflows=[mock_workflow],
            live=MagicMock(),
            descriptors=[],
            interactive_switch=False,
            refresh_interval=5,
        )

        assert result_id == "wf-1"
        assert result_workflow == mock_workflow
        assert result_selected is None
        assert monitor.prev_tracked == set()

    def test_execute_workflow_switch_no_switch_when_same_id(self, tmp_path):
        """Should return unchanged state when new_id matches current."""
        from ocmonitor.services.live_monitor import LiveMonitor
        from ocmonitor.config import PathsConfig

        paths_config = PathsConfig(messages_dir=str(tmp_path))
        monitor = LiveMonitor(pricing_data={}, paths_config=paths_config)

        mock_workflow = MagicMock()
        mock_workflow.workflow_id = "wf-1"
        mock_workflow.all_sessions = [MagicMock(session_id="ses-1")]

        result_id, result_workflow, result_selected = monitor._execute_workflow_switch(
            new_id="wf-1",
            selected_session_id=None,
            current_workflow_id="wf-1",
            current_workflow=mock_workflow,
            active_workflows=[mock_workflow],
            live=MagicMock(),
            descriptors=[],
            interactive_switch=False,
            refresh_interval=5,
        )

        assert result_id == "wf-1"
        assert result_selected is None

    def test_execute_workflow_switch_switches_to_new_workflow(self, tmp_path):
        """Should update state and dashboard when switching to new workflow."""
        from ocmonitor.services.live_monitor import LiveMonitor
        from ocmonitor.config import PathsConfig

        paths_config = PathsConfig(messages_dir=str(tmp_path))
        monitor = LiveMonitor(pricing_data={}, paths_config=paths_config)
        monitor.prev_tracked = {"old-session"}
        monitor._generate_workflow_dashboard = MagicMock(return_value="mock_dashboard")

        workflow_1 = MagicMock()
        workflow_1.workflow_id = "wf-1"
        workflow_1.all_sessions = [MagicMock(session_id="ses-1")]

        workflow_2 = MagicMock()
        workflow_2.workflow_id = "wf-2"
        workflow_2.all_sessions = [
            MagicMock(session_id="ses-2"),
            MagicMock(session_id="ses-2b"),
        ]

        live_mock = MagicMock()

        result_id, result_workflow, result_selected = monitor._execute_workflow_switch(
            new_id="wf-2",
            selected_session_id=None,
            current_workflow_id="wf-1",
            current_workflow=workflow_1,
            active_workflows=[workflow_1, workflow_2],
            live=live_mock,
            descriptors=[],
            interactive_switch=False,
            refresh_interval=5,
        )

        assert result_id == "wf-2"
        assert result_workflow == workflow_2
        assert result_selected == "wf-2"
        assert monitor.prev_tracked == {"ses-2", "ses-2b"}
        assert monitor._live_status_line is not None
        assert "Switched to workflow wf-2" in monitor._live_status_line
        live_mock.update.assert_called_once()


class TestHandleListCommand:
    """Tests for the _handle_list_command refactored method."""

    def test_handle_list_command_returns_unchanged_when_no_picker_selection(
        self, tmp_path
    ):
        """Should return unchanged state when picker returns None."""
        from ocmonitor.services.live_monitor import LiveMonitor
        from ocmonitor.config import PathsConfig

        paths_config = PathsConfig(messages_dir=str(tmp_path))
        monitor = LiveMonitor(pricing_data={}, paths_config=paths_config)
        monitor._pick_workflow_during_live = MagicMock(return_value=None)

        mock_workflow = MagicMock()
        mock_workflow.workflow_id = "wf-1"

        result_id, result_workflow, result_selected = monitor._handle_list_command(
            live=MagicMock(),
            descriptors=[{"workflow_id": "wf-1"}],
            selected_session_id="wf-1",
            current_workflow_id="wf-1",
            current_workflow=mock_workflow,
            active_workflows=[mock_workflow],
            interactive_switch=True,
            refresh_interval=5,
        )

        assert result_id == "wf-1"
        assert result_workflow == mock_workflow
        assert result_selected == "wf-1"

    def test_handle_list_command_switches_when_picker_selects(self, tmp_path):
        """Should switch workflow when picker returns a selection."""
        from ocmonitor.services.live_monitor import LiveMonitor
        from ocmonitor.config import PathsConfig

        paths_config = PathsConfig(messages_dir=str(tmp_path))
        monitor = LiveMonitor(pricing_data={}, paths_config=paths_config)

        workflow_1 = MagicMock()
        workflow_1.workflow_id = "wf-1"
        workflow_1.all_sessions = [MagicMock(session_id="ses-1")]

        workflow_2 = MagicMock()
        workflow_2.workflow_id = "wf-2"
        workflow_2.all_sessions = [MagicMock(session_id="ses-2")]

        monitor._pick_workflow_during_live = MagicMock(return_value="wf-2")
        monitor._resolve_selected_file_workflow = MagicMock(return_value=workflow_2)
        monitor._generate_workflow_dashboard = MagicMock(return_value="mock_dashboard")

        live_mock = MagicMock()

        result_id, result_workflow, result_selected = monitor._handle_list_command(
            live=live_mock,
            descriptors=[{"workflow_id": "wf-1"}, {"workflow_id": "wf-2"}],
            selected_session_id="wf-1",
            current_workflow_id="wf-1",
            current_workflow=workflow_1,
            active_workflows=[workflow_1, workflow_2],
            interactive_switch=True,
            refresh_interval=5,
        )

        assert result_id == "wf-2"
        assert result_workflow == workflow_2
        assert result_selected == "wf-2"
        monitor._pick_workflow_during_live.assert_called_once()


class TestHandleNavigationCommand:
    """Tests for the _handle_navigation_command refactored method."""

    def test_handle_navigation_quit_command(self, tmp_path):
        """Should return should_quit=True when quit command received."""
        from ocmonitor.services.live_monitor import LiveMonitor
        from ocmonitor.config import PathsConfig

        paths_config = PathsConfig(messages_dir=str(tmp_path))
        monitor = LiveMonitor(pricing_data={}, paths_config=paths_config)

        mock_workflow = MagicMock()
        mock_workflow.workflow_id = "wf-1"

        should_quit, workflow_id, workflow, selected = (
            monitor._handle_navigation_command(
                command="q",
                descriptors=[{"workflow_id": "wf-1"}],
                selected_session_id="wf-1",
                current_workflow_id="wf-1",
                current_workflow=mock_workflow,
                active_workflows=[mock_workflow],
                live=MagicMock(),
                interactive_switch=True,
                refresh_interval=5,
            )
        )

        assert should_quit is True
        assert workflow_id == "wf-1"
        assert workflow == mock_workflow
        assert selected == "wf-1"

    def test_handle_navigation_next_command_switches_workflow(self, tmp_path):
        """Should switch to next workflow on 'n' command."""
        from ocmonitor.services.live_monitor import LiveMonitor
        from ocmonitor.config import PathsConfig

        paths_config = PathsConfig(messages_dir=str(tmp_path))
        monitor = LiveMonitor(pricing_data={}, paths_config=paths_config)

        workflow_1 = MagicMock()
        workflow_1.workflow_id = "wf-1"
        workflow_1.all_sessions = [MagicMock(session_id="ses-1")]

        workflow_2 = MagicMock()
        workflow_2.workflow_id = "wf-2"
        workflow_2.all_sessions = [MagicMock(session_id="ses-2")]

        monitor._resolve_selected_file_workflow = MagicMock(return_value=workflow_2)
        monitor._generate_workflow_dashboard = MagicMock(return_value="mock_dashboard")

        live_mock = MagicMock()

        should_quit, workflow_id, workflow, selected = (
            monitor._handle_navigation_command(
                command="n",
                descriptors=[{"workflow_id": "wf-1"}, {"workflow_id": "wf-2"}],
                selected_session_id=None,
                current_workflow_id="wf-1",
                current_workflow=workflow_1,
                active_workflows=[workflow_1, workflow_2],
                live=live_mock,
                interactive_switch=True,
                refresh_interval=5,
            )
        )

        assert should_quit is False
        assert workflow_id == "wf-2"
        assert workflow == workflow_2
        assert selected == "wf-2"
        live_mock.update.assert_called_once()

    def test_handle_navigation_prev_command_switches_workflow(self, tmp_path):
        """Should switch to previous workflow on 'p' command."""
        from ocmonitor.services.live_monitor import LiveMonitor
        from ocmonitor.config import PathsConfig

        paths_config = PathsConfig(messages_dir=str(tmp_path))
        monitor = LiveMonitor(pricing_data={}, paths_config=paths_config)

        workflow_1 = MagicMock()
        workflow_1.workflow_id = "wf-1"
        workflow_1.all_sessions = [MagicMock(session_id="ses-1")]

        workflow_2 = MagicMock()
        workflow_2.workflow_id = "wf-2"
        workflow_2.all_sessions = [MagicMock(session_id="ses-2")]

        monitor._resolve_selected_file_workflow = MagicMock(return_value=workflow_1)
        monitor._generate_workflow_dashboard = MagicMock(return_value="mock_dashboard")

        live_mock = MagicMock()

        should_quit, workflow_id, workflow, selected = (
            monitor._handle_navigation_command(
                command="p",
                descriptors=[{"workflow_id": "wf-1"}, {"workflow_id": "wf-2"}],
                selected_session_id=None,
                current_workflow_id="wf-2",
                current_workflow=workflow_2,
                active_workflows=[workflow_1, workflow_2],
                live=live_mock,
                interactive_switch=True,
                refresh_interval=5,
            )
        )

        assert should_quit is False
        assert workflow_id == "wf-1"
        assert workflow == workflow_1
        assert selected == "wf-1"

    def test_handle_navigation_number_command_jumps_to_workflow(self, tmp_path):
        """Should jump to specific workflow on number command."""
        from ocmonitor.services.live_monitor import LiveMonitor
        from ocmonitor.config import PathsConfig

        paths_config = PathsConfig(messages_dir=str(tmp_path))
        monitor = LiveMonitor(pricing_data={}, paths_config=paths_config)

        workflow_1 = MagicMock()
        workflow_1.workflow_id = "wf-1"
        workflow_1.all_sessions = [MagicMock(session_id="ses-1")]

        workflow_2 = MagicMock()
        workflow_2.workflow_id = "wf-2"
        workflow_2.all_sessions = [MagicMock(session_id="ses-2")]

        workflow_3 = MagicMock()
        workflow_3.workflow_id = "wf-3"
        workflow_3.all_sessions = [MagicMock(session_id="ses-3")]

        monitor._resolve_selected_file_workflow = MagicMock(return_value=workflow_3)
        monitor._generate_workflow_dashboard = MagicMock(return_value="mock_dashboard")

        live_mock = MagicMock()

        should_quit, workflow_id, workflow, selected = (
            monitor._handle_navigation_command(
                command="3",
                descriptors=[
                    {"workflow_id": "wf-1"},
                    {"workflow_id": "wf-2"},
                    {"workflow_id": "wf-3"},
                ],
                selected_session_id=None,
                current_workflow_id="wf-1",
                current_workflow=workflow_1,
                active_workflows=[workflow_1, workflow_2, workflow_3],
                live=live_mock,
                interactive_switch=True,
                refresh_interval=5,
            )
        )

        assert should_quit is False
        assert workflow_id == "wf-3"
        assert workflow == workflow_3
        assert selected == "wf-3"


class TestLiveMonitorProviderAwareRegressions:
    """Regression tests for provider-aware pricing lookups in live monitor."""

    def test_session_context_usage_uses_provider_aware_context_window(self, tmp_path):
        """Provider/model pricing should be used instead of default context window."""
        from decimal import Decimal
        from ocmonitor.config import ModelPricing
        from ocmonitor.models.session import InteractionFile, SessionData, TokenUsage

        pricing_data = {
            "github-copilot/claude-sonnet-4.5": ModelPricing(
                input=Decimal("1.0"),
                output=Decimal("2.0"),
                cacheWrite=Decimal("0.0"),
                cacheRead=Decimal("0.0"),
                contextWindow=100000,
                sessionQuota=Decimal("5.0"),
            )
        }

        monitor = LiveMonitor(
            pricing_data=pricing_data,
            paths_config=PathsConfig(messages_dir=str(tmp_path)),
        )

        inter_file = tmp_path / "inter_0001.json"
        inter_file.write_text("{}")
        interaction = InteractionFile(
            file_path=inter_file,
            session_id="ses_test",
            model_id="claude-sonnet-4.5",
            provider_id="github-copilot",
            tokens=TokenUsage(input=1000, output=100, cache_read=200, cache_write=300),
            raw_data={},
        )
        session = SessionData(
            session_id="ses_test",
            session_path=tmp_path / "ses_test",
            files=[interaction],
        )

        result = monitor._get_session_context_usage(session)

        assert "claude-sonnet-4.5" in result
        assert result["claude-sonnet-4.5"]["context_window"] == 100000


class TestRecentTurnInspection:
    """Tests for live-monitor recent-turn history inspection."""

    def _make_turn(self, tmp_path, session_id, name, created, total_output=100, agent="build"):
        from ocmonitor.models.session import InteractionFile, TimeData, TokenUsage

        path = tmp_path / name
        path.write_text("{}")
        return InteractionFile(
            file_path=path,
            session_id=session_id,
            model_id="claude-sonnet-4.5",
            provider_id="github-copilot",
            tokens=TokenUsage(
                input=1000,
                output=total_output,
                cache_read=200,
                cache_write=50,
            ),
            time_data=TimeData(created=created, completed=created + 2000),
            project_path=str(tmp_path),
            agent=agent,
            finish_reason="stop",
            raw_data={
                "role": "assistant",
                "content": [
                    {"type": "text", "text": f"Assistant summary for {name}"},
                    {
                        "type": "tool",
                        "tool": "bash",
                        "state": {"status": "completed", "input": "pytest -q"},
                    },
                ],
                "user": f"User request for {name}",
            },
        )

    def test_describe_recent_turns_orders_by_activity_and_limits(self, tmp_path):
        from ocmonitor.models.session import SessionData

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        older = self._make_turn(tmp_path, "ses-1", "older.json", 1_000)
        newer = self._make_turn(tmp_path, "ses-1", "newer.json", 3_000)
        newest = self._make_turn(tmp_path, "ses-2", "newest.json", 5_000)
        workflow = SimpleNamespace(
            all_sessions=[
                SessionData(session_id="ses-1", files=[older, newer]),
                SessionData(session_id="ses-2", files=[newest]),
            ]
        )

        descriptors = monitor._describe_recent_turns(workflow, limit=2)

        assert [d["turn"].file_name for d in descriptors] == [
            "newest.json",
            "newer.json",
        ]
        assert descriptors[0]["tokens_total"] == newest.tokens.total

    def test_prompt_for_recent_turn_selection_accepts_number(self, tmp_path):
        from ocmonitor.models.session import SessionData

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        turn = self._make_turn(tmp_path, "ses-1", "turn.json", 1_000)
        workflow = SimpleNamespace(
            all_sessions=[SessionData(session_id="ses-1", files=[turn])]
        )
        monitor._print_recent_turn_picker_table = MagicMock()
        monitor.console.input = MagicMock(return_value="1")

        selected = monitor._prompt_for_recent_turn_selection(workflow, "Recent Turns")

        assert selected is turn

    def test_prompt_for_recent_turn_selection_paginates(self, tmp_path):
        from ocmonitor.models.session import SessionData

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        turns = [
            self._make_turn(tmp_path, "ses-1", f"turn-{idx}.json", idx * 1000)
            for idx in range(52)
        ]
        workflow = SimpleNamespace(
            all_sessions=[SessionData(session_id="ses-1", files=turns)]
        )
        monitor._print_recent_turn_picker_table = MagicMock()
        monitor.console.input = MagicMock(side_effect=["n", "51"])

        selected = monitor._prompt_for_recent_turn_selection(workflow, "Recent Turns")

        assert selected is turns[1]
        assert monitor._print_recent_turn_picker_table.call_args_list[0].args[2] == 0
        assert monitor._print_recent_turn_picker_table.call_args_list[1].args[2] == 1

    def test_prompt_for_recent_turn_selection_refreshes_turns(self, tmp_path):
        from ocmonitor.models.session import SessionData

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        old_turn = self._make_turn(tmp_path, "ses-1", "old.json", 1_000)
        new_turn = self._make_turn(tmp_path, "ses-1", "new.json", 3_000)
        workflow = SimpleNamespace(
            all_sessions=[SessionData(session_id="ses-1", files=[old_turn])]
        )
        refreshed_workflow = SimpleNamespace(
            all_sessions=[SessionData(session_id="ses-1", files=[new_turn])]
        )
        monitor._print_recent_turn_picker_table = MagicMock()
        monitor.console.input = MagicMock(side_effect=["r", "1"])
        refresh_workflow = MagicMock(return_value=refreshed_workflow)

        selected = monitor._prompt_for_recent_turn_selection(
            workflow, "Recent Turns", refresh_workflow=refresh_workflow
        )

        assert selected is new_turn
        refresh_workflow.assert_called_once()
        assert monitor._print_recent_turn_picker_table.call_count == 2

    def test_turn_message_and_tool_summaries_use_raw_data(self, tmp_path):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        turn = self._make_turn(tmp_path, "ses-1", "turn.json", 1_000)

        message = monitor._extract_turn_message_summary(turn)
        tools = monitor._extract_turn_tool_summary(turn)

        assert message["user"] == "User request for turn.json"
        assert "Assistant summary" in message["assistant"]
        assert tools == [
            {"tool": "bash", "status": "completed", "summary": "pytest -q"}
        ]

    def test_turn_activity_uses_sqlite_message_metadata_fallback(self, tmp_path):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        turn = self._make_turn(tmp_path, "ses-1", "turn.json", 1_000)
        turn.time_data = None
        turn.raw_data["_message_time_created"] = 10_000
        turn.raw_data["_message_time_updated"] = 12_000

        assert monitor._get_turn_activity_ts(turn) == 12.0

    def test_turn_message_summary_uses_sqlite_part_text_and_user_message(
        self, tmp_path
    ):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        turn = self._make_turn(tmp_path, "ses-1", "turn.json", 1_000)
        turn.raw_data = {
            "role": "assistant",
            "_message_id": "msg-2",
            "_message_time_created": 2_000,
        }
        monitor._load_sqlite_part_payloads_for_turn = MagicMock(
            return_value=[{"type": "text", "text": "Assistant text from part"}]
        )
        monitor._load_sqlite_user_text_for_turn = MagicMock(
            return_value="User text from previous message"
        )

        message = monitor._extract_turn_message_summary(turn)

        assert message["user"] == "User text from previous message"
        assert message["assistant"] == "Assistant text from part"

    def test_recent_turn_picker_preview_includes_user_assistant_and_tools(
        self, tmp_path
    ):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        turn = self._make_turn(tmp_path, "ses-1", "turn.json", 1_000)
        descriptors = monitor._describe_recent_turns(
            SimpleNamespace(all_sessions=[SimpleNamespace(non_zero_token_files=[turn])])
        )
        monitor.console.print = MagicMock()

        monitor._print_recent_turn_picker_table(descriptors, "Recent Turns")

        table = monitor.console.print.call_args.args[0]
        rendered_rows = [str(column._cells[0]) for column in table.columns]
        headers = [column.header for column in table.columns]
        assert "Session" not in headers
        assert headers[4:9] == [
            "Input",
            "Output",
            "Cache Read",
            "Cache Write",
            "Turn Tokens",
        ]
        assert "1,000" in rendered_rows
        assert "100" in rendered_rows
        assert "200" in rendered_rows
        assert "50" in rendered_rows
        assert "1,350" in rendered_rows
        assert any(
            "U: User request for turn.json → A: Assistant summary for turn.json | Tool: bash"
            in cell
            for cell in rendered_rows
        )

    def test_recent_turn_table_marks_cache_miss_rows(self, tmp_path):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        miss = self._make_turn(tmp_path, "ses-1", "miss.json", 1_000)
        miss.tokens.cache_read = 0
        hit = self._make_turn(tmp_path, "ses-1", "hit.json", 2_000)
        hit.tokens.cache_read = 1
        descriptors = monitor._describe_recent_turns(
            SimpleNamespace(all_sessions=[SimpleNamespace(non_zero_token_files=[miss, hit])])
        )

        table = monitor._build_recent_turn_picker_table(descriptors, "Recent Turns")

        assert table.columns[9].header == "Cache"
        assert [
            c.plain if hasattr(c, "plain") else str(c)
            for c in table.columns[9]._cells
        ] == ["0.1%", "MISS (cold)"]
        assert table.columns[9]._cells[0].style == "status.error"
        assert table.columns[9]._cells[1].style == "status.error"
        assert table.rows[0].style == ""
        assert table.rows[1].style == "status.warning"
        assert "Misses: 1 full, 0 partial (+$0.00 excess)." in table.caption
        assert "MISS rows are highlighted" in table.caption
        assert "not a provider miss event" not in table.caption

    def test_recent_turn_table_renders_agent_markup_literally(self, tmp_path):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        turn = self._make_turn(tmp_path, "ses-1", "turn.json", 1_000)
        descriptors = monitor._describe_recent_turns(
            SimpleNamespace(all_sessions=[SimpleNamespace(non_zero_token_files=[turn])])
        )
        descriptors[0]["agent"] = "[red]PWNED[/red]"

        table = monitor._build_recent_turn_picker_table(descriptors, "Recent Turns")

        agent_cell = table.columns[2]._cells[0]
        assert isinstance(agent_cell, Text)
        assert agent_cell.plain == "[red]PWNED[/red]"
        assert all(span.style != "red" for span in agent_cell.spans)

    def test_live_recent_turns_manual_refresh_resets_to_newest_page(
        self, tmp_path, monkeypatch
    ):
        from ocmonitor.models.session import SessionData

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        old_turns = [
            self._make_turn(tmp_path, "ses-1", f"old-{idx}.json", idx * 1000)
            for idx in range(51)
        ]
        new_turn = self._make_turn(tmp_path, "ses-1", "newest.json", 99_000)
        initial = SimpleNamespace(all_sessions=[SessionData(session_id="ses-1", files=old_turns)])
        refreshed = SimpleNamespace(all_sessions=[SessionData(session_id="ses-1", files=[new_turn])])
        live = MagicMock()
        monkeypatch.setattr("ocmonitor.services.live_monitor.sys.stdin.isatty", lambda: True)
        monitor._poll_recent_turn_command = MagicMock(side_effect=["n", "R", "q"])
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.monotonic", lambda: 0)
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.sleep", MagicMock())
        refresh_workflow = MagicMock(return_value=refreshed)

        monitor._inspect_recent_turns_during_live(
            live, initial, "Recent Turns", True,
            refresh_workflow=refresh_workflow, refresh_interval=1,
        )

        refresh_workflow.assert_called_once_with()
        assert live.update.call_count >= 3
        final_table = live.update.call_args.args[0].renderables[1]
        assert "1/1" in final_table.title
        assert "1 turns" in final_table.title
        assert monitor._live_status_line == "Ready."

    def test_live_recent_turn_navigation_and_exit(self, tmp_path, monkeypatch):
        from ocmonitor.models.session import SessionData

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        turns = [
            self._make_turn(tmp_path, "ses-1", f"turn-{idx}.json", idx * 1000)
            for idx in range(51)
        ]
        workflow = SimpleNamespace(all_sessions=[SessionData(session_id="ses-1", files=turns)])
        live = MagicMock()
        monkeypatch.setattr("ocmonitor.services.live_monitor.sys.stdin.isatty", lambda: True)
        monitor._poll_recent_turn_command = MagicMock(side_effect=["n", "p", "q"])
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.monotonic", lambda: 0)
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.sleep", MagicMock())

        monitor._inspect_recent_turns_during_live(live, workflow, "Recent Turns", True)

        pages = [call.args[0].renderables[1].title for call in live.update.call_args_list]
        assert any("page 2/2" in title for title in pages)
        assert pages[-1].find("page 1/2") >= 0
        assert monitor._live_status_line == "Ready."

    def test_live_recent_turns_empty_initial_view_refreshes(self, monkeypatch):
        from pathlib import Path
        from ocmonitor.models.session import SessionData

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        turn = self._make_turn(Path("."), "ses-1", "arrived.json", 1_000)
        initial = SimpleNamespace(all_sessions=[])
        refreshed = SimpleNamespace(all_sessions=[SessionData(session_id="ses-1", files=[turn])])
        live = MagicMock()
        monkeypatch.setattr("ocmonitor.services.live_monitor.sys.stdin.isatty", lambda: True)
        monitor._poll_recent_turn_command = MagicMock(side_effect=[None, "q"])
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.monotonic", MagicMock(side_effect=[0, 1, 1.1]))
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.sleep", MagicMock())

        monitor._inspect_recent_turns_during_live(
            live, initial, "Recent Turns", True,
            refresh_workflow=MagicMock(return_value=refreshed), refresh_interval=1,
        )

        assert "1 turns" in live.update.call_args.args[0].renderables[1].title

    def test_live_recent_turns_auto_refresh_waits_for_page_one(self, tmp_path, monkeypatch):
        from ocmonitor.models.session import SessionData

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        turns = [
            self._make_turn(tmp_path, "ses-1", f"turn-{idx}.json", idx * 1000)
            for idx in range(51)
        ]
        initial = SimpleNamespace(all_sessions=[SessionData(session_id="ses-1", files=turns)])
        refreshed = SimpleNamespace(all_sessions=[SessionData(session_id="ses-1", files=turns)])
        live = MagicMock()
        monkeypatch.setattr("ocmonitor.services.live_monitor.sys.stdin.isatty", lambda: True)
        monitor._poll_recent_turn_command = MagicMock(
            side_effect=["n", None, "p", None, "q"]
        )
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.time.monotonic",
            MagicMock(side_effect=[0, 0.5, 1.1, 1.2, 1.3, 1.4]),
        )
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.sleep", MagicMock())
        refresh_workflow = MagicMock(return_value=refreshed)
        describe_turns = MagicMock(wraps=monitor._describe_recent_turns)
        monitor._describe_recent_turns = describe_turns

        monitor._inspect_recent_turns_during_live(
            live, initial, "Recent Turns", True,
            refresh_workflow=refresh_workflow, refresh_interval=1,
        )

        refresh_workflow.assert_called_once_with()
        assert describe_turns.call_count == 2  # Initial descriptors and resumed refresh only.
        tables = [call.args[0].renderables[1] for call in live.update.call_args_list]
        pages = [table.title for table in tables]
        assert any("page 2/2" in title for title in pages)
        assert pages[-1].find("page 1/2") >= 0
        page_two = next(table for table in tables if "page 2/2" in table.title)
        assert "Auto-refresh paused on page 2 (every 1s on page 1)" in page_two.caption
        assert "Auto-refresh every 1s (page 1)" in tables[-1].caption
        assert "MISS rows are highlighted" in tables[-1].caption
        assert "not a provider miss event" not in tables[-1].caption
        assert "Keys: n/p page" in tables[-1].caption

    def test_live_recent_turns_accepts_multidigit_selection(self, tmp_path, monkeypatch):
        from ocmonitor.models.session import SessionData

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        turns = [
            self._make_turn(tmp_path, "ses-1", f"turn-{idx}.json", idx * 1000)
            for idx in range(12)
        ]
        workflow = SimpleNamespace(all_sessions=[SessionData(session_id="ses-1", files=turns)])
        monitor._stdin_fd = 42
        monkeypatch.setattr("ocmonitor.services.live_monitor.sys.stdin.isatty", lambda: True)
        monkeypatch.setattr("ocmonitor.services.live_monitor.select.select", lambda *a, **k: ([sys.stdin], [], []))
        import os
        import sys
        keys = iter([b"1", b"2", b"\n", b"q"])
        monkeypatch.setattr("ocmonitor.services.live_monitor.sys.stdin.isatty", lambda: True)
        monkeypatch.setattr(os, "read", lambda fd, size: next(keys))
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.monotonic", lambda: 0)
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.sleep", MagicMock())
        live = MagicMock()

        monitor._inspect_recent_turns_during_live(live, workflow, "Recent Turns", True)

        assert monitor._live_status_line == "Ready."
        assert any(
            getattr(getattr(call.args[0], "renderables", [None])[0], "title", "").startswith("Turn Details")
            for call in live.update.call_args_list
        )

    def test_live_recent_turns_non_tty_does_not_poll(self, monkeypatch):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        live = MagicMock()
        monkeypatch.setattr("ocmonitor.services.live_monitor.sys.stdin.isatty", lambda: False)
        monitor._poll_recent_turn_command = MagicMock()

        monitor._inspect_recent_turns_during_live(
            live, SimpleNamespace(all_sessions=[]), "Recent Turns", True
        )

        monitor._poll_recent_turn_command.assert_not_called()
        assert "interactive terminal" in monitor._live_status_line

    def test_inspect_recent_turns_keeps_live_running_and_restores_status(self, tmp_path, monkeypatch):
        from ocmonitor.models.session import SessionData

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        live = MagicMock()
        turn = self._make_turn(tmp_path, "ses-1", "turn.json", 1_000)
        workflow = SimpleNamespace(all_sessions=[SessionData(session_id="ses-1", files=[turn])])
        monitor._stdin_fd = 9
        monitor._stdin_termios_state = object()
        monitor._poll_recent_turn_command = MagicMock(side_effect=["1", "q"])
        monkeypatch.setattr("ocmonitor.services.live_monitor.sys.stdin.isatty", lambda: True)
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.monotonic", lambda: 0)
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.sleep", MagicMock())

        monitor._inspect_recent_turns_during_live(
            live, workflow, "Recent Turns", True
        )

        live.stop.assert_not_called()
        live.start.assert_not_called()
        assert any(
            getattr(getattr(call.args[0], "renderables", [None])[0], "title", "").startswith("Turn Details")
            for call in live.update.call_args_list
        )
        assert monitor._live_status_line == "Ready."

    def test_inspect_recent_turns_can_select_another_turn(self, tmp_path, monkeypatch):
        from ocmonitor.models.session import SessionData

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        live = MagicMock()
        turn_1 = self._make_turn(tmp_path, "ses-1", "turn-1.json", 1_000)
        turn_2 = self._make_turn(tmp_path, "ses-1", "turn-2.json", 2_000)
        workflow = SimpleNamespace(all_sessions=[SessionData(session_id="ses-1", files=[turn_1, turn_2])])
        monitor._poll_recent_turn_command = MagicMock(side_effect=["1", "n", "2", "q"])
        monkeypatch.setattr("ocmonitor.services.live_monitor.sys.stdin.isatty", lambda: True)
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.monotonic", lambda: 0)
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.sleep", MagicMock())

        monitor._inspect_recent_turns_during_live(
            live, workflow, "Recent Turns", True
        )

        details = [
            call.args[0] for call in live.update.call_args_list
            if getattr(getattr(call.args[0], "renderables", [None])[0], "title", "").startswith("Turn Details")
        ]
        assert len(details) == 2

    def test_live_turn_detail_preserves_full_fields_and_tools(self, tmp_path, monkeypatch):
        from ocmonitor.models.session import SessionData

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        turn = self._make_turn(tmp_path, "ses-1", "detailed.json", 1_000)
        workflow = SimpleNamespace(all_sessions=[SessionData(session_id="ses-1", files=[turn])])
        monitor._poll_recent_turn_command = MagicMock(side_effect=["1", "q"])
        monkeypatch.setattr("ocmonitor.services.live_monitor.sys.stdin.isatty", lambda: True)
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.monotonic", lambda: 0)
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.sleep", MagicMock())
        live = MagicMock()

        monitor._inspect_recent_turns_during_live(live, workflow, "Recent Turns", True)

        detail_renderables = next(
            call.args[0].renderables for call in live.update.call_args_list
            if any(getattr(item, "title", None) == "Turn Details" for item in call.args[0].renderables)
        )
        panel, tools_table = detail_renderables[:2]
        assert panel.title == "Turn Details"
        detail_labels = [str(cell) for cell in panel.renderable.columns[0]._cells]
        assert {"Project", "Duration", "Finish", "Cache Write", "Total Tokens", "Cost", "Output Rate"}.issubset(detail_labels)
        assert tools_table.title == "Turn Tool Calls"
        assert tools_table.columns[1]._cells == ["bash"]

    def test_poll_live_switch_command_maps_t_to_turns(self, monkeypatch):
        import os
        import select
        import sys

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        monitor._stdin_fd = 42
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(
            select, "select", lambda *args, **kwargs: ([sys.stdin], [], [])
        )
        monkeypatch.setattr(os, "read", lambda fd, size: b"t")

        assert monitor._poll_live_switch_command() == "turns"

    def test_recent_turn_raw_poll_preserves_uppercase_refresh(self, monkeypatch):
        import os
        import select
        import sys

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        monitor._stdin_fd = 42
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(select, "select", lambda *a, **k: ([sys.stdin], [], []))
        monkeypatch.setattr(os, "read", lambda fd, size: b"R")

        assert monitor._poll_recent_turn_command() == "R"

    def test_recent_turn_raw_poll_maps_lowercase_reviewer_without_back_alias(self, monkeypatch):
        import os
        import select
        import sys

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        monitor._stdin_fd = 42
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(select, "select", lambda *a, **k: ([sys.stdin], [], []))
        keys = iter([b"r", b"b"])
        monkeypatch.setattr(os, "read", lambda fd, size: next(keys))

        assert monitor._poll_recent_turn_command() == "r"
        assert monitor._poll_recent_turn_command() == "b"

    def test_live_recent_turn_filter_exact_match_toggle_and_switch(self, tmp_path, monkeypatch):
        from ocmonitor.models.session import SessionData

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        turns = [
            self._make_turn(tmp_path, "ses-1", "build.json", 1000, agent="Build"),
            self._make_turn(tmp_path, "ses-1", "bash.json", 2000, agent="bash-executor"),
            self._make_turn(tmp_path, "ses-1", "builder.json", 3000, agent="builder"),
            self._make_turn(tmp_path, "ses-1", "reviewer.json", 4000, agent="Reviewer"),
        ]
        workflow = SimpleNamespace(all_sessions=[SessionData(session_id="ses-1", files=turns)])
        live = MagicMock()
        monkeypatch.setattr("ocmonitor.services.live_monitor.sys.stdin.isatty", lambda: True)
        monitor._poll_recent_turn_command = MagicMock(side_effect=["b", "x", "x", "q"])
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.monotonic", lambda: 0)
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.sleep", MagicMock())

        monitor._inspect_recent_turns_during_live(live, workflow, "Recent Turns", True)

        tables = [call.args[0].renderables[1] for call in live.update.call_args_list]
        assert any("— build" in table.title and "1 turns" in table.title for table in tables)
        assert any("— bash-executor" in table.title and "1 turns" in table.title for table in tables)
        assert any("page 1/1, 4 turns" in table.title for table in tables)
        assert all("builder" not in str(table.rows) for table in tables if "— build" in table.title)

    def test_recent_turn_filter_keys_cover_all_agents_without_reserved_collisions(self):
        keys = LiveMonitor.RECENT_TURN_AGENT_FILTERS
        agents = set().union(*(aliases for _, aliases, _ in keys.values()))

        assert {
            "build", "build_oc_peers", "build_oc_v2", "build_peer", "plan", "explore", "bash-executor",
            "keepalive", "lite-worker", "lite-reviewer", "implementer", "oracle", "reviewer",
        } <= agents
        assert len(set().union(*(aliases for _, aliases, _ in keys.values()))) == sum(
            len(aliases) for _, aliases, _ in keys.values()
        )
        assert not set(keys) & {"n", "p", "q", "R"}
        assert not any(key.isdigit() for key in keys)

    def test_recent_turn_raw_poll_accepts_every_agent_filter_key(self, monkeypatch):
        import os
        import select
        import sys

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        monitor._stdin_fd = 42
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(select, "select", lambda *a, **k: ([sys.stdin], [], []))
        expected = list(LiveMonitor.RECENT_TURN_AGENT_FILTERS)
        keys = iter([key.encode() for key in expected])
        monkeypatch.setattr(os, "read", lambda fd, size: next(keys))

        assert [monitor._poll_recent_turn_command() for _ in expected] == expected

    def test_live_recent_turn_build_key_groups_build_variants_only(self, tmp_path, monkeypatch):
        from ocmonitor.models.session import SessionData

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        turns = [
            self._make_turn(tmp_path, "ses-1", "build.json", 1000, agent="build"),
            self._make_turn(tmp_path, "ses-1", "peers.json", 2000, agent="build_oc_peers"),
            self._make_turn(tmp_path, "ses-1", "peer.json", 3000, agent="build_peer"),
            self._make_turn(tmp_path, "ses-1", "rev.json", 4000, agent="reviewer"),
            self._make_turn(tmp_path, "ses-1", "builder.json", 5000, agent="builder"),
            self._make_turn(tmp_path, "ses-1", "v2.json", 6000, agent="build_oc_v2"),
        ]
        workflow = SimpleNamespace(all_sessions=[SessionData(session_id="ses-1", files=turns)])
        live = MagicMock()
        monkeypatch.setattr("ocmonitor.services.live_monitor.sys.stdin.isatty", lambda: True)
        monitor._poll_recent_turn_command = MagicMock(side_effect=["b", "q"])
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.monotonic", lambda: 0)
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.sleep", MagicMock())

        monitor._inspect_recent_turns_during_live(live, workflow, "Recent Turns", True)

        titles = [call.args[0].renderables[1].title for call in live.update.call_args_list]
        assert any("— build (page 1/1, 4 turns)" in title for title in titles)

    def test_live_recent_turn_filter_new_agent_keys_select_exact_agent(self, tmp_path, monkeypatch):
        from ocmonitor.models.session import SessionData

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        turns = [
            self._make_turn(tmp_path, "ses-1", "oracle.json", 1000, agent="oracle"),
            self._make_turn(tmp_path, "ses-1", "plan.json", 2000, agent="plan"),
            self._make_turn(tmp_path, "ses-1", "impl.json", 3000, agent="implementer"),
            self._make_turn(tmp_path, "ses-1", "lr.json", 4000, agent="lite-reviewer"),
            self._make_turn(tmp_path, "ses-1", "rev.json", 5000, agent="reviewer"),
        ]
        workflow = SimpleNamespace(all_sessions=[SessionData(session_id="ses-1", files=turns)])
        live = MagicMock()
        monkeypatch.setattr("ocmonitor.services.live_monitor.sys.stdin.isatty", lambda: True)
        monitor._poll_recent_turn_command = MagicMock(side_effect=["P", "i", "L", "o", "q"])
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.monotonic", lambda: 0)
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.sleep", MagicMock())

        monitor._inspect_recent_turns_during_live(live, workflow, "Recent Turns", True)

        titles = [call.args[0].renderables[1].title for call in live.update.call_args_list]
        for label in ("plan", "implementer", "lite-reviewer", "oracle"):
            assert any(f"— {label} (page 1/1, 1 turns)" in title for title in titles)

    def test_live_recent_turn_keepalive_key_filters_keepalive_rows(self, tmp_path, monkeypatch):
        import os

        from ocmonitor.models.session import SessionData

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        turns = [
            self._make_turn(tmp_path, "ses-1", "keepalive-1.json", 1000, agent="keepalive"),
            self._make_turn(tmp_path, "ses-1", "build.json", 2000, agent="build"),
            self._make_turn(tmp_path, "ses-1", "keepalive-2.json", 3000, agent="keepalive"),
        ]
        workflow = SimpleNamespace(all_sessions=[SessionData(session_id="ses-1", files=turns)])
        live = MagicMock()
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.monotonic", lambda: 0)
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.sleep", MagicMock())

        read_fd, write_fd = os.pipe()
        with os.fdopen(write_fd, "wb") as stdin_writer:
            stdin_writer.write(b"kq")
        with os.fdopen(read_fd, "rb", buffering=0) as stdin_pipe:
            class InteractiveInput:
                def isatty(self):
                    return True

                def fileno(self):
                    return stdin_pipe.fileno()

            monitor._stdin_fd = stdin_pipe.fileno()
            with monkeypatch.context() as input_patch:
                input_patch.setattr(
                    "ocmonitor.services.live_monitor.sys.stdin", InteractiveInput()
                )
                monitor._inspect_recent_turns_during_live(live, workflow, "Recent Turns", True)

        tables = [call.args[0].renderables[1] for call in live.update.call_args_list]
        filtered_table = next(table for table in tables if "— keepalive" in table.title)
        from rich.console import Console
        from rich.theme import Theme

        console = Console(
            width=300,
            record=True,
            theme=Theme({
                "metric.value": "white",
                "table.row.time": "white",
                "dashboard.info": "white",
                "table.row.main": "white",
                "metric.tokens": "white",
                "metric.cost": "white",
                "dim": "white",
            }),
        )
        console.print(filtered_table)
        rendered_table = console.export_text()
        assert filtered_table.title.endswith("page 1/1, 2 turns)")
        assert "keepalive-1.json" in rendered_table
        assert "keepalive-2.json" in rendered_table
        assert "build.json" not in rendered_table

    def test_live_recent_turn_filter_zero_matches_and_filtered_selection(self, tmp_path, monkeypatch):
        from ocmonitor.models.session import SessionData

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        turns = [
            self._make_turn(tmp_path, "ses-1", "build.json", 1000, agent="build"),
            self._make_turn(tmp_path, "ses-1", "review.json", 2000, agent="reviewer"),
        ]
        workflow = SimpleNamespace(all_sessions=[SessionData(session_id="ses-1", files=turns)])
        live = MagicMock()
        monitor._poll_recent_turn_command = MagicMock(side_effect=["e", "r", "1", "q"])
        monkeypatch.setattr("ocmonitor.services.live_monitor.sys.stdin.isatty", lambda: True)
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.monotonic", lambda: 0)
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.sleep", MagicMock())

        monitor._inspect_recent_turns_during_live(live, workflow, "Recent Turns", True)

        tables = [call.args[0].renderables[1] for call in live.update.call_args_list]
        assert any("— explore" in table.title and "0 turns" in table.title for table in tables)
        assert any("— reviewer" in table.title and "1 turns" in table.title for table in tables)
        details = [
            call.args[0] for call in live.update.call_args_list
            if hasattr(call.args[0], "renderables")
            and any(getattr(item, "title", None) == "Turn Details" for item in call.args[0].renderables)
        ]
        assert len(details) == 1
        assert details[0].renderables[0].renderable.columns[0]._cells[0] == "Role"

    def test_live_recent_turn_filter_persists_refresh_and_resets_page(self, tmp_path, monkeypatch):
        from ocmonitor.models.session import SessionData

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        old = [
            self._make_turn(tmp_path, "ses-1", f"old-{idx}.json", idx * 1000, agent="build")
            for idx in range(51)
        ]
        refreshed = [
            self._make_turn(tmp_path, "ses-1", "new.json", 99_000, agent="BUILD"),
            self._make_turn(tmp_path, "ses-1", "other.json", 98_000, agent="reviewer"),
        ]
        initial = SimpleNamespace(all_sessions=[SessionData(session_id="ses-1", files=old)])
        updated = SimpleNamespace(all_sessions=[SessionData(session_id="ses-1", files=refreshed)])
        live = MagicMock()
        monitor._poll_recent_turn_command = MagicMock(side_effect=["b", "n", "R", "q"])
        monkeypatch.setattr("ocmonitor.services.live_monitor.sys.stdin.isatty", lambda: True)
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.monotonic", lambda: 0)
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.sleep", MagicMock())
        refresh = MagicMock(return_value=updated)

        monitor._inspect_recent_turns_during_live(
            live, initial, "Recent Turns", True, refresh_workflow=refresh
        )

        refresh.assert_called_once_with()
        tables = [call.args[0].renderables[1] for call in live.update.call_args_list]
        assert any("page 2/2" in table.title for table in tables)
        assert "Recent Turns — build (page 1/1, 1 turns)" in tables[-1].title

    def test_live_recent_turn_filter_persists_automatic_refresh(self, tmp_path, monkeypatch):
        from ocmonitor.models.session import SessionData

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        turn = self._make_turn(tmp_path, "ses-1", "build.json", 1000, agent="build")
        workflow = SimpleNamespace(all_sessions=[SessionData(session_id="ses-1", files=[turn])])
        live = MagicMock()
        monitor._poll_recent_turn_command = MagicMock(side_effect=["b", None, "q"])
        monkeypatch.setattr("ocmonitor.services.live_monitor.sys.stdin.isatty", lambda: True)
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.time.monotonic",
            MagicMock(side_effect=[0, 1, 1.1]),
        )
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.sleep", MagicMock())
        refresh = MagicMock(return_value=workflow)

        monitor._inspect_recent_turns_during_live(
            live, workflow, "Recent Turns", True, refresh_workflow=refresh, refresh_interval=1
        )

        refresh.assert_called_once_with()
        tables = [call.args[0].renderables[1] for call in live.update.call_args_list]
        assert tables[-1].title == "Recent Turns — build (page 1/1, 1 turns)"

    def test_recent_turn_footer_shows_filters_and_uppercase_refresh(self, tmp_path):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        turn = self._make_turn(tmp_path, "ses-1", "turn.json", 1000)
        descriptor = monitor._describe_recent_turns(
            SimpleNamespace(all_sessions=[SimpleNamespace(non_zero_token_files=[turn])])
        )

        table = monitor._build_recent_turn_picker_table(descriptor, "Recent Turns")

        for key in (
            "b=build/build_oc_peers/build_oc_v2/build_peer", "x=bash-executor", "l=lite-worker",
            "L=lite-reviewer", "r=reviewer", "e=explore", "i=implementer", "o=oracle",
            "P=plan", "k=keepalive", "R refresh", "q/back return",
        ):
            assert key in str(table.caption)

    def test_recent_turn_filter_aliases_and_filtered_page_pauses_refresh(self, tmp_path, monkeypatch):
        from ocmonitor.models.session import SessionData

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        monkeypatch.setattr(monitor, "RECENT_TURN_PAGE_SIZE", 1)
        turns = [
            self._make_turn(tmp_path, "ses-1", "liteworker.json", 1000, agent="LITEWORKER"),
            self._make_turn(tmp_path, "ses-1", "explorer.json", 2000, agent="Explorer"),
            *[
                self._make_turn(tmp_path, "ses-1", f"build-{idx}.json", idx * 1000, agent="build")
                for idx in range(2, 51)
            ],
        ]
        workflow = SimpleNamespace(all_sessions=[SessionData(session_id="ses-1", files=turns)])
        live = MagicMock()
        monitor._poll_recent_turn_command = MagicMock(side_effect=["l", "e", "b", "n", None, "q"])
        monkeypatch.setattr("ocmonitor.services.live_monitor.sys.stdin.isatty", lambda: True)
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.monotonic", lambda: 0)
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.sleep", MagicMock())
        refresh = MagicMock(return_value=workflow)

        monitor._inspect_recent_turns_during_live(
            live, workflow, "Recent Turns", True, refresh_workflow=refresh, refresh_interval=1
        )

        refresh.assert_not_called()
        tables = [call.args[0].renderables[1] for call in live.update.call_args_list]
        assert any("— lite-worker" in table.title and "1 turns" in table.title for table in tables)
        assert any("— explore" in table.title and "1 turns" in table.title for table in tables)
        assert any("— build" in table.title and "page 2/49" in table.title for table in tables)
        assert any("Auto-refresh paused on page 2" in table.caption for table in tables)

    def test_reasoning_excluded_from_visible_assistant_summary_and_used_only_as_think_fallback(
        self, tmp_path
    ):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)

        visible_and_reasoning = self._make_turn(tmp_path, "ses-1", "vis.json", 3_000)
        visible_and_reasoning.raw_data = {
            "role": "assistant",
            "content": [
                {"type": "reasoning", "text": "Private chain-of-thought step"},
                {"type": "text", "text": "Updated table overflow rules"},
            ],
            "user": "Fix Recent Turns layout",
        }

        tools_and_reasoning = self._make_turn(tmp_path, "ses-1", "tools.json", 2_000)
        tools_and_reasoning.raw_data = {
            "role": "assistant",
            "content": [
                {"type": "reasoning", "text": "Planning pytest command"},
                {
                    "type": "tool",
                    "tool": "bash",
                    "state": {"status": "completed", "input": "pytest -q"},
                },
            ],
            "user": "Run unit tests",
        }

        reasoning_only = self._make_turn(tmp_path, "ses-1", "think.json", 1_000)
        reasoning_only.raw_data = {
            "role": "assistant",
            "content": [
                {"type": "reasoning", "text": "Analyzing viewport chrome lines"},
            ],
            "user": "Check terminal resize",
        }

        vis_summary = monitor._extract_turn_message_summary(visible_and_reasoning)
        assert set(vis_summary.keys()) == {"role", "user", "assistant"}
        assert vis_summary["assistant"] == "Updated table overflow rules"
        assert (
            monitor._extract_turn_reasoning_summary(visible_and_reasoning)
            == "Private chain-of-thought step"
        )

        think_summary = monitor._extract_turn_message_summary(reasoning_only)
        assert think_summary["assistant"] == "not available in this turn record"
        assert (
            monitor._extract_turn_reasoning_summary(reasoning_only)
            == "Analyzing viewport chrome lines"
        )

        descriptors = monitor._describe_recent_turns(
            SimpleNamespace(
                all_sessions=[
                    SimpleNamespace(
                        non_zero_token_files=[
                            visible_and_reasoning,
                            tools_and_reasoning,
                            reasoning_only,
                        ]
                    )
                ]
            )
        )
        table = monitor._build_recent_turn_picker_table(descriptors, "Recent Turns")
        previews = [cell.plain for cell in table.columns[12]._cells]

        assert (
            previews[0]
            == "U: Fix Recent Turns layout → A: Updated table overflow rules"
        )
        assert "Private chain-of-thought" not in previews[0]
        assert "Think:" not in previews[0]

        assert previews[1] == "U: Run unit tests → Tool: bash"
        assert "Planning pytest command" not in previews[1]
        assert "Think:" not in previews[1]

        assert (
            previews[2]
            == "U: Check terminal resize → Think: Analyzing viewport chrome lines"
        )

    def test_step_focused_preview_prioritizes_tools_and_assistant_before_compact_user_tail(
        self, tmp_path
    ):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        turn = self._make_turn(tmp_path, "ses-1", "step.json", 1_000)
        long_user = (
            "Please carefully audit every single column in the Recent Turns picker table "
            "and ensure long user instructions never push tools or assistant output off screen"
        )
        turn.raw_data = {
            "role": "assistant",
            "content": [
                {"type": "tool", "tool": "read", "state": {"status": "completed", "input": "a.py"}},
                {"type": "tool", "tool": "grep", "state": {"status": "completed", "input": "b.py"}},
                {"type": "tool", "tool": "edit", "state": {"status": "completed", "input": "c.py"}},
                {"type": "tool", "tool": "bash", "state": {"status": "completed", "input": "pytest"}},
                {"type": "tool", "tool": "write", "state": {"status": "completed", "input": "d.py"}},
                {"type": "text", "text": "Applied single-line nowrap and viewport sizing"},
            ],
            "user": long_user,
        }

        descriptors = monitor._describe_recent_turns(
            SimpleNamespace(all_sessions=[SimpleNamespace(non_zero_token_files=[turn])])
        )
        table = monitor._build_recent_turn_picker_table(descriptors, "Recent Turns")
        preview_cell = table.columns[12]._cells[0]

        assert isinstance(preview_cell, Text)
        assert preview_cell.no_wrap is True
        assert preview_cell.overflow == "ellipsis"
        plain = preview_cell.plain
        assert len(plain) <= 180
        assert plain.index("U:") < plain.index("→") < plain.index("A:") < plain.index("Tools:")
        assert "A: Applied single-line nowrap and viewport sizing" in plain
        assert "Tools: read, grep, edit, bash, write" in plain

    def test_sqlite_v1_parent_id_and_part_table_user_and_synthetic_lookup(
        self, tmp_path, monkeypatch
    ):
        import json
        import sqlite3
        from ocmonitor.utils.sqlite_utils import SQLiteProcessor

        db_path = tmp_path / "opencode_v1.db"
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            CREATE TABLE session (
                id TEXT PRIMARY KEY,
                parent_id TEXT,
                title TEXT,
                directory TEXT,
                time_created INTEGER,
                time_updated INTEGER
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
        conn.execute(
            "INSERT INTO session VALUES (?, ?, ?, ?, ?, ?)",
            ("ses_v1", None, "V1 Demo", "/workspace/v1", 1000, 5000),
        )
        # msg_u1 at t=1000 has empty text in message.data; real text lives in part table
        conn.execute(
            "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
            ("msg_u1", "ses_v1", 1000, 1000, json.dumps({"role": "user", "time": {"created": 1000}})),
        )
        conn.execute(
            "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
            (
                "prt_u1",
                "msg_u1",
                "ses_v1",
                1001,
                1001,
                json.dumps({"type": "text", "text": "Original parent user prompt"}),
            ),
        )
        # msg_u2_syn at t=2000 is an intervening synthetic user message before msg_a1 completes at t=3000
        conn.execute(
            "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
            ("msg_u2_syn", "ses_v1", 2000, 2000, json.dumps({"role": "user", "time": {"created": 2000}})),
        )
        conn.execute(
            "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
            (
                "prt_u2_syn",
                "msg_u2_syn",
                "ses_v1",
                2001,
                2001,
                json.dumps(
                    {
                        "type": "text",
                        "text": "Auto-continue after tool timeout",
                        "synthetic": True,
                    }
                ),
            ),
        )
        # msg_a1 at t=3000 explicitly points to parentID=msg_u1 (not msg_u2_syn at t=2000)
        conn.execute(
            "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
            (
                "msg_a1",
                "ses_v1",
                3000,
                3500,
                json.dumps(
                    {
                        "role": "assistant",
                        "parentID": "msg_u1",
                        "agent": "build",
                        "providerID": "anthropic",
                        "modelID": "claude-sonnet-4-5",
                        "tokens": {"input": 500, "output": 120, "cache": {"read": 0, "write": 0}},
                        "time": {"created": 3000, "completed": 3500},
                    }
                ),
            ),
        )
        conn.execute(
            "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
            (
                "prt_a1_reason",
                "msg_a1",
                "ses_v1",
                3100,
                3100,
                json.dumps({"type": "reasoning", "text": "Hidden v1 reasoning part"}),
            ),
        )
        conn.execute(
            "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
            (
                "prt_a1_txt",
                "msg_a1",
                "ses_v1",
                3200,
                3200,
                json.dumps({"type": "text", "text": "Answered original prompt"}),
            ),
        )
        # msg_a2 at t=4000 points to parentID=msg_u2_syn (synthetic-only part)
        conn.execute(
            "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
            (
                "msg_a2",
                "ses_v1",
                4000,
                4500,
                json.dumps(
                    {
                        "role": "assistant",
                        "parentID": "msg_u2_syn",
                        "agent": "build",
                        "providerID": "anthropic",
                        "modelID": "claude-sonnet-4-5",
                        "tokens": {"input": 600, "output": 90, "cache": {"read": 400, "write": 0}},
                        "time": {"created": 4000, "completed": 4500},
                    }
                ),
            ),
        )
        conn.execute(
            "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
            (
                "prt_a2_txt",
                "msg_a2",
                "ses_v1",
                4100,
                4100,
                json.dumps({"type": "text", "text": "Handled synthetic continuation"}),
            ),
        )
        conn.execute(
            "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
            (
                "prt_a2_tool",
                "msg_a2",
                "ses_v1",
                4200,
                4200,
                json.dumps(
                    {
                        "type": "tool",
                        "tool": "read",
                        "state": {"status": "completed", "input": {"filePath": "app.py"}},
                    }
                ),
            ),
        )
        # msg_a3 at t=5000 shares parentID=msg_u2_syn with earlier assistant msg_a2 -> triggered by msg_a2's tool result
        conn.execute(
            "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
            (
                "msg_a3",
                "ses_v1",
                5000,
                5500,
                json.dumps(
                    {
                        "role": "assistant",
                        "parentID": "msg_u2_syn",
                        "agent": "build",
                        "providerID": "anthropic",
                        "modelID": "claude-sonnet-4-5",
                        "tokens": {"input": 700, "output": 60, "cache": {"read": 500, "write": 0}},
                        "time": {"created": 5000, "completed": 5500},
                    }
                ),
            ),
        )
        conn.execute(
            "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
            (
                "prt_a3_txt",
                "msg_a3",
                "ses_v1",
                5100,
                5100,
                json.dumps({"type": "text", "text": "Summarized app.py"}),
            ),
        )
        conn.commit()

        turns = SQLiteProcessor.load_session_messages(conn, "ses_v1")
        conn.close()
        assert len(turns) == 3

        monkeypatch.setenv("OCMONITOR_DATABASE_FILE", str(db_path))
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)

        first_summary = monitor._extract_turn_message_summary(turns[0])
        assert first_summary["user"] == "Original parent user prompt"
        assert first_summary["assistant"] == "Answered original prompt"
        assert (
            monitor._extract_turn_reasoning_summary(turns[0])
            == "Hidden v1 reasoning part"
        )

        second_summary = monitor._extract_turn_message_summary(turns[1])
        assert second_summary["user"] == "[synthetic] Auto-continue after tool timeout"
        assert second_summary["assistant"] == "Handled synthetic continuation"

        descriptors = monitor._describe_recent_turns(
            SimpleNamespace(all_sessions=[SimpleNamespace(non_zero_token_files=turns)])
        )
        table = monitor._build_recent_turn_picker_table(descriptors, "Recent Turns")
        previews = [cell.plain for cell in table.columns[12]._cells]
        assert previews[0] == "Tool result (read) → A: Summarized app.py"
        assert "U: [synthetic]" not in previews[1]
        assert (
            previews[1]
            == "[synthetic] Auto-continue after tool timeout → A: Handled synthetic continuation | Tool: read"
        )
        assert (
            previews[2]
            == "U: Original parent user prompt → A: Answered original prompt"
        )

    def test_v2_session_part_multistep_recent_turns_trigger_to_outcome_and_encrypted_reasoning_fallback(
        self, tmp_path, monkeypatch
    ):
        import json
        import sqlite3
        from ocmonitor.utils.sqlite_utils import SQLiteProcessor

        db_path = tmp_path / "opencode_v2_turns.db"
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
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL
            );
            CREATE TABLE session_message (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                type TEXT NOT NULL,
                seq INTEGER NOT NULL,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL,
                data TEXT NOT NULL
            );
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
        conn.execute(
            "INSERT INTO project VALUES ('p1', '/workspace/demo', 'demo', 1000, 9000)"
        )
        conn.execute(
            "INSERT INTO session_v2 VALUES ('ses_loop', 'p1', NULL, 'loop', '/workspace/demo', 'Loop Session', '2.4.0', 1000, 9000)"
        )

        def add_msg(msg_id, seq, mtype, created_ms, data_dict, parts=()):
            conn.execute(
                "INSERT INTO session_message VALUES (?, 'ses_loop', ?, ?, ?, ?, ?)",
                (msg_id, mtype, seq, created_ms, created_ms + 500, json.dumps(data_dict)),
            )
            for ordinal, (ptype, pdata) in enumerate(parts):
                conn.execute(
                    "INSERT INTO session_part VALUES (?, 'ses_loop', ?, ?, ?, ?, ?, ?)",
                    (
                        msg_id,
                        ordinal,
                        ptype,
                        f"call_{msg_id}_{ordinal}",
                        created_ms + ordinal,
                        created_ms + ordinal + 100,
                        json.dumps(pdata),
                    ),
                )

        # seq 1: human user prompt
        add_msg(
            "m_u1",
            1,
            "user",
            1000,
            {"text": "Investigate cache miss", "time": {"created": 1000}},
        )

        # seq 2: assistant step 1 -> 4x read + 1x grep in session_part (content=[] in session_message)
        add_msg(
            "m_a1",
            2,
            "assistant",
            2000,
            {
                "agent": "build_oc_v2",
                "model": {"providerID": "openai", "id": "gpt-5.4"},
                "finish": "tool-calls",
                "tokens": {"input": 500, "output": 80, "reasoning": 0, "cache": {"read": 1000, "write": 0}},
                "time": {"created": 2000, "completed": 2500},
                "content": [],
            },
            parts=[
                ("tool", {"type": "tool", "name": "read", "state": {"status": "completed", "input": {"path": "a.py"}}}),
                ("tool", {"type": "tool", "name": "read", "state": {"status": "completed", "input": {"path": "b.py"}}}),
                ("tool", {"type": "tool", "name": "read", "state": {"status": "completed", "input": {"path": "c.py"}}}),
                ("tool", {"type": "tool", "name": "read", "state": {"status": "completed", "input": {"path": "d.py"}}}),
                ("tool", {"type": "tool", "name": "grep", "state": {"status": "completed", "input": {"pattern": "cache_read"}}}),
            ],
        )

        # seq 3: metadata-only row that must be ignored by trigger detection
        add_msg(
            "m_meta",
            3,
            "model-switched",
            2600,
            {"model": {"providerID": "openai", "id": "gpt-5.4"}},
        )

        # seq 4: assistant step 2 -> triggered by m_a1's 5 tools; calls serena_find_symbol (error), grep, shell
        add_msg(
            "m_a2",
            4,
            "assistant",
            3000,
            {
                "agent": "build_oc_v2",
                "model": {"providerID": "openai", "id": "gpt-5.4"},
                "finish": "tool-calls",
                "tokens": {"input": 600, "output": 90, "reasoning": 0, "cache": {"read": 1500, "write": 0}},
                "time": {"created": 3000, "completed": 3500},
                "content": [],
            },
            parts=[
                ("tool", {"type": "tool", "name": "serena_find_symbol", "state": {"status": "error", "input": {"name_path_pattern": "LiveMonitor"}}}),
                ("tool", {"type": "tool", "name": "grep", "state": {"status": "completed", "input": {"pattern": "Trigger"}}}),
                ("tool", {"type": "tool", "name": "shell", "state": {"status": "completed", "input": {"command": "pytest -q"}}}),
            ],
        )

        # seq 5: assistant step 3 -> triggered by m_a2's 3 tools (1 err); single shell call + brief text
        add_msg(
            "m_a3",
            5,
            "assistant",
            4000,
            {
                "agent": "build_oc_v2",
                "model": {"providerID": "openai", "id": "gpt-5.4"},
                "finish": "tool-calls",
                "tokens": {"input": 700, "output": 60, "reasoning": 0, "cache": {"read": 2000, "write": 0}},
                "time": {"created": 4000, "completed": 4500},
                "content": [],
            },
            parts=[
                ("text", {"type": "text", "text": "Running targeted check"}),
                ("tool", {"type": "tool", "name": "shell", "state": {"status": "completed", "input": {"command": "pytest tests/unit/test_live_monitor.py"}}}),
            ],
        )

        # seq 6: assistant step 4 -> triggered by single tool `shell`; final answer text
        add_msg(
            "m_a4",
            6,
            "assistant",
            5000,
            {
                "agent": "build_oc_v2",
                "model": {"providerID": "openai", "id": "gpt-5.4"},
                "finish": "stop",
                "tokens": {"input": 800, "output": 120, "reasoning": 0, "cache": {"read": 2500, "write": 0}},
                "time": {"created": 5000, "completed": 5500},
                "content": [],
            },
            parts=[
                ("text", {"type": "text", "text": "Root cause confirmed and fixed."}),
            ],
        )

        # seq 7 & 8: encrypted reasoning turn (empty reasoning part text, tokens.reasoning > 0, output == 0)
        add_msg(
            "m_syn",
            7,
            "synthetic",
            6000,
            {"text": "Background check finished"},
        )
        add_msg(
            "m_a5_enc",
            8,
            "assistant",
            7000,
            {
                "agent": "build_oc_v2",
                "model": {"providerID": "openai", "id": "gpt-5.4"},
                "finish": "stop",
                "tokens": {"input": 400, "output": 0, "reasoning": 340, "cache": {"read": 2500, "write": 0}},
                "time": {"created": 7000, "completed": 7500},
                "content": [],
            },
            parts=[
                ("reasoning", {"type": "reasoning", "text": ""}),
            ],
        )
        conn.commit()

        turns = SQLiteProcessor.load_session_messages(conn, "ses_loop")
        conn.close()
        assert len(turns) == 5

        monkeypatch.setenv("OCMONITOR_DATABASE_FILE", str(db_path))
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        descriptors = monitor._describe_recent_turns(
            SimpleNamespace(all_sessions=[SimpleNamespace(non_zero_token_files=turns)])
        )
        table = monitor._build_recent_turn_picker_table(descriptors, "Recent Turns")
        # Descriptors are newest-first: m_a5_enc, m_a4, m_a3, m_a2, m_a1
        previews = [cell.plain for cell in table.columns[12]._cells]

        assert previews[4] == "U: Investigate cache miss → Tools: read ×4, grep"
        assert (
            previews[3]
            == "Tool results (5: read ×4, grep) → Tools: serena_find_symbol:err, grep, shell"
        )
        assert previews[2].startswith("Tool results (3, 1 err: ")
        assert previews[2].endswith(") → A: Running targeted check | Tool: shell")
        assert (
            previews[1]
            == "Tool result (shell) → A: Root cause confirmed and fixed."
        )
        assert (
            previews[0]
            == "[synthetic] Background check finished → Think (340 tok)"
        )

        # Turn Tool Calls detail table also renders compact dict input summaries
        _, tool_table = monitor._build_turn_detail_renderables(turns[1])  # m_a2
        assert tool_table.columns[1]._cells == ["serena_find_symbol", "grep", "shell"]
        assert tool_table.columns[2]._cells == ["error", "completed", "completed"]
        assert [c.plain for c in tool_table.columns[3]._cells] == [
            "LiveMonitor",
            "Trigger",
            "pytest -q",
        ]

    def test_recent_turns_single_line_nowrap_and_viewport_fitted_height_at_zoomed_widths(
        self, tmp_path
    ):
        import io
        from rich.console import Console, Group
        from ocmonitor.ui.theme import get_theme

        turns = []
        for idx in range(35):
            turn = self._make_turn(
                tmp_path,
                "ses-zoom",
                f"turn-{idx:02d}.json",
                (idx + 1) * 1_000,
                agent="implementer-worker-agent",
            )
            turn.provider_id = "github-copilot"
            turn.model_id = "claude-opus-4-6"
            turn.tokens.input = 125_400
            turn.tokens.output = 3_250
            turn.tokens.cache_read = 98_500
            turn.tokens.cache_write = 12_000
            turn.raw_data = {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool",
                        "tool": "mcp_serena_find_symbol",
                        "state": {"status": "completed", "input": "LiveMonitor"},
                    },
                    {
                        "type": "text",
                        "text": (
                            f"Completed zoom-safe layout verification pass {idx} "
                            "with single-line truncation across narrow terminal widths"
                        ),
                    },
                ],
                "user": (
                    "Verify zoomed-in terminal rendering keeps every row strictly "
                    "on a single line without overflowing viewport height"
                ),
            }
            turns.append(turn)

        workflow = SimpleNamespace(
            all_sessions=[SimpleNamespace(non_zero_token_files=turns)]
        )

        for width, height in ((160, 28), (140, 24), (125, 22), (100, 18)):
            console = Console(
                file=io.StringIO(),
                theme=get_theme("dark"),
                force_terminal=True,
                width=width,
                height=height,
                _environ={"TERM": "xterm-256color"},
            )
            monitor = LiveMonitor(
                pricing_data={}, console=console, init_from_db=False
            )
            descriptors = monitor._describe_recent_turns(workflow)
            workflow_summary = monitor._build_recent_turns_overview_panel(
                workflow,
                descriptors,
                {"main": 12, "subagent": 23, "total": 35},
                console_width=width,
                console_height=height,
            )
            page_size = monitor._resolve_recent_turn_page_size(
                None,
                workflow_summary,
                "Recent Turns",
                refresh_interval=5,
            )
            populated_table = monitor._build_recent_turn_picker_table(
                descriptors,
                "Recent Turns",
                0,
                page_size,
                refresh_interval=5,
                console_width=width,
            )
            empty_table = monitor._build_recent_turn_picker_table(
                [],
                "Recent Turns",
                0,
                page_size,
                refresh_interval=5,
                console_width=width,
            )

            assert all(col.no_wrap is True for col in populated_table.columns)
            assert populated_table.columns[2].overflow == "ellipsis"
            assert populated_table.columns[3].overflow == "ellipsis"
            assert populated_table.columns[12].overflow == "ellipsis"
            assert populated_table.columns[12].ratio == 1

            total_lines = console.render_lines(
                Group(workflow_summary, populated_table), console.options
            )
            assert len(total_lines) <= height

            populated_table_lines = console.render_lines(
                populated_table, console.options
            )
            empty_table_lines = console.render_lines(empty_table, console.options)
            expected_rows = min(len(descriptors), page_size)
            assert len(populated_table_lines) - len(empty_table_lines) == expected_rows

            headers = [col.header for col in populated_table.columns]
            if width < 155:
                assert populated_table.columns[3]._cells[0] == "claude-opus-4-6"
            else:
                assert (
                    populated_table.columns[3]._cells[0]
                    == "github-copilot/claude-opus-4-6"
                )
            if width < 135:
                assert "C.Read" in headers
                assert "C.Write" in headers
                assert "Total" in headers
                assert "Dur" in headers
                assert populated_table.columns[4]._cells[0] == "125k"
            else:
                assert "Cache Read" in headers
                assert populated_table.columns[4]._cells[0] == "125,400"
            if width < 115:
                assert populated_table.padding == (0, 0, 0, 0)

    def test_live_recent_turns_and_dashboard_resize_recomputes_page_size_clears_and_preserves_anchor(
        self, tmp_path, monkeypatch
    ):
        import io
        from rich.console import Console, Group
        from ocmonitor.models.session import SessionData
        from ocmonitor.ui.theme import get_theme
        import ocmonitor.services.live_monitor as live_monitor_module

        buf = io.StringIO()
        console = Console(
            file=buf,
            theme=get_theme("dark"),
            force_terminal=True,
            width=150,
            height=30,
            _environ={"TERM": "xterm-256color"},
        )
        monitor = LiveMonitor(pricing_data={}, console=console, init_from_db=False)
        turns = [
            self._make_turn(tmp_path, "ses-r", f"turn-{idx:02d}.json", (idx + 1) * 1_000)
            for idx in range(40)
        ]
        workflow = SimpleNamespace(
            all_sessions=[SessionData(session_id="ses-r", files=turns)]
        )

        updates = []

        class _ConsoleBoundLive:
            def __init__(self, renderable=None, console=None, **kwargs):
                self.console = console
                self.kwargs = kwargs
                if renderable is not None:
                    updates.append(renderable)

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def update(self, renderable, **_kwargs):
                updates.append(renderable)

        live = _ConsoleBoundLive(console=console)

        # Poll sequence:
        # 1. "n" -> move to page 1 (anchor = initial_page_size)
        # 2. resize to (105, 18) + None -> recomputes smaller page_size, preserves anchor, clears screen
        # 3. "1" -> open Turn Details for turn #1
        # 4. resize to (95, 22) + None -> clears screen and repaints Turn Details in place
        # 5. "q" -> exit detail view and return from Recent Turns
        poll_steps = [
            ("cmd", "n"),
            ("resize", (105, 18)),
            ("cmd", "1"),
            ("resize", (95, 22)),
            ("cmd", "q"),
        ]
        step_iter = iter(poll_steps)

        def poll_with_resize():
            kind, payload = next(step_iter)
            if kind == "resize":
                new_w, new_h = payload
                console._width = new_w
                console._height = new_h
                return None
            return payload

        monkeypatch.setattr(monitor, "_poll_recent_turn_command", poll_with_resize)
        monkeypatch.setattr("ocmonitor.services.live_monitor.sys.stdin.isatty", lambda: True)
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.monotonic", lambda: 0)
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.sleep", lambda _s: None)

        monitor._inspect_recent_turns_during_live(
            live, workflow, "Recent Turns", True, refresh_interval=30
        )

        initial_table = updates[0].renderables[1]
        initial_page_size = len(initial_table.rows)
        assert 10 <= initial_page_size < 30

        # Update 1 is after pressing "n": top visible row # is initial_page_size + 1
        page2_table = updates[1].renderables[1]
        anchor_row_number = str(initial_page_size + 1)
        assert page2_table.columns[0]._cells[0] == anchor_row_number

        # Update 2 is after zooming terminal to (105, 18): page_size shrinks, anchor row remains on displayed page!
        resized_group = updates[2]
        resized_table = resized_group.renderables[1]
        resized_page_size = len(resized_table.rows)
        assert resized_page_size < initial_page_size
        assert anchor_row_number in resized_table.columns[0]._cells
        console._width = 105
        console._height = 18
        assert len(console.render_lines(resized_group, console.options)) <= 18

        # Updates 3 and 4 are initial Turn Details and resized Turn Details repaint
        assert updates[3].renderables[0].title == "Turn Details"
        assert updates[4].renderables[0].title == "Turn Details"
        # Two resizes occurred -> console.clear() emitted ANSI erase-display twice
        assert buf.getvalue().count("\x1b[2J") == 2

        # Also verify start_monitoring passes vertical_overflow="crop" and clears+repaints on resize
        import json

        files_root = tmp_path / "live_resize_files"
        ses_dir = files_root / "ses_live_resize"
        ses_dir.mkdir(parents=True)
        (ses_dir / "inter_0001.json").write_text(
            json.dumps(
                {
                    "agent": "build",
                    "providerID": "anthropic",
                    "modelID": "claude-sonnet-4-5",
                    "tokens": {"input": 1000, "output": 100, "cache": {"read": 0, "write": 0}},
                    "time": {"created": 1_000, "completed": 2_000},
                    "path": {"cwd": str(tmp_path)},
                }
            )
        )

        buf_main = io.StringIO()
        main_console = Console(
            file=buf_main,
            theme=get_theme("dark"),
            force_terminal=True,
            width=140,
            height=30,
            _environ={"TERM": "xterm-256color"},
        )
        main_monitor = LiveMonitor(
            pricing_data={}, console=main_console, init_from_db=False
        )
        captured_live_instances = []
        updates.clear()

        def make_live(renderable=None, **kwargs):
            inst = _ConsoleBoundLive(renderable=renderable, **kwargs)
            captured_live_instances.append(inst)
            return inst

        monkeypatch.setattr(live_monitor_module, "Live", make_live)
        monkeypatch.setattr(main_monitor, "_enable_raw_input_mode", lambda: True)
        monkeypatch.setattr(main_monitor, "_disable_raw_input_mode", lambda: None)
        main_polls = iter(["resize", "q"])

        def poll_main():
            action = next(main_polls)
            if action == "resize":
                main_console._width = 100
                main_console._height = 20
                return None
            return action

        monkeypatch.setattr(main_monitor, "_poll_live_switch_command", poll_main)
        main_monitor.start_monitoring(
            str(files_root), refresh_interval=60, interactive_switch=True
        )

        assert captured_live_instances[0].kwargs.get("vertical_overflow") == "crop"
        assert len(updates) == 2
        assert "\x1b[2J" in buf_main.getvalue()

    def test_turn_detail_renderables_preserve_bracketed_and_unmatched_markup_literals(
        self, tmp_path
    ):
        from rich.console import Console
        from ocmonitor.ui.theme import get_theme

        console = Console(
            record=True, width=200, force_terminal=False, theme=get_theme("dark")
        )
        monitor = LiveMonitor(pricing_data={}, console=console, init_from_db=False)

        turn_files = self._make_turn(tmp_path, "ses-lit", "file[1].json", 1_000, agent="[red]agent[/bad]")
        turn_files.finish_reason = "stop[/unmatched]"
        turn_files.raw_data = {
            "role": "assistant",
            "user": "[files attached]",
            "assistant": "[keepalive 1/9] literal [/foo] preserved",
            "content": [
                {
                    "type": "tool",
                    "tool": "bash",
                    "state": {
                        "status": "completed",
                        "input": 'sed -n "s/[/foo]//p" [files attached]',
                    },
                }
            ],
        }

        panel_1, tools_1 = monitor._build_turn_detail_renderables(turn_files)
        assert tools_1.columns[1]._cells == ["bash"]
        console.print(panel_1)
        console.print(tools_1)
        rendered_1 = console.export_text()

        assert "[files attached]" in rendered_1
        assert "[keepalive 1/9] literal [/foo] preserved" in rendered_1
        assert "[red]agent[/bad]" in rendered_1
        assert "stop[/unmatched]" in rendered_1
        assert 'sed -n "s/[/foo]//p" [files attached]' in rendered_1

        turn_shell = self._make_turn(tmp_path, "ses-lit", "shell.json", 2_000)
        turn_shell.raw_data = {
            "role": "assistant",
            "user": '[shell] sed -n "s/[/foo]//p"',
            "assistant": "Processed [/bar] output",
            "content": [
                {
                    "type": "tool",
                    "tool": "mcp[custom]",
                    "state": {"status": "err[/bad]", "output": "[/closing]"},
                }
            ],
        }
        panel_2, tools_2 = monitor._build_turn_detail_renderables(turn_shell)
        console.print(panel_2)
        console.print(tools_2)
        rendered_2 = console.export_text()

        assert '[shell] sed -n "s/[/foo]//p"' in rendered_2
        assert "Processed [/bar] output" in rendered_2
        assert "mcp[custom]" in rendered_2
        assert "err[/bad]" in rendered_2
        assert "[/closing]" in rendered_2

    def test_in_progress_sqlite_v1_and_v2_turn_refresh_updates_without_stale_or_duplicate_parts(
        self, tmp_path, monkeypatch
    ):
        import json
        import sqlite3
        from ocmonitor.utils.sqlite_utils import SQLiteProcessor

        # 1. SQLite v1: part row transitions running -> completed and adds visible assistant text
        v1_db = tmp_path / "refresh_v1.db"
        conn_v1 = sqlite3.connect(v1_db)
        conn_v1.executescript(
            """
            CREATE TABLE session (
                id TEXT PRIMARY KEY,
                parent_id TEXT,
                title TEXT,
                directory TEXT,
                time_created INTEGER,
                time_updated INTEGER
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
        conn_v1.execute(
            "INSERT INTO session VALUES (?, ?, ?, ?, ?, ?)",
            ("ses_v1_live", None, "Live V1", "/work/v1", 1000, 1000),
        )
        conn_v1.execute(
            "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
            (
                "msg_v1_a",
                "ses_v1_live",
                1000,
                1000,
                json.dumps(
                    {
                        "role": "assistant",
                        "agent": "build",
                        "providerID": "anthropic",
                        "modelID": "claude-sonnet-4-5",
                        "tokens": {"input": 200, "output": 10, "cache": {"read": 0, "write": 0}},
                        "time": {"created": 1000},
                    }
                ),
            ),
        )
        conn_v1.execute(
            "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
            (
                "prt_v1_tool",
                "msg_v1_a",
                "ses_v1_live",
                1001,
                1001,
                json.dumps(
                    {
                        "type": "tool",
                        "tool": "bash",
                        "state": {"status": "running", "input": "pytest -q"},
                    }
                ),
            ),
        )
        conn_v1.commit()

        monkeypatch.setenv("OCMONITOR_DATABASE_FILE", str(v1_db))
        monitor_v1 = LiveMonitor(pricing_data={}, init_from_db=False)

        (turn_initial,) = SQLiteProcessor.load_session_messages(conn_v1, "ses_v1_live")
        assert monitor_v1._extract_turn_tool_summary(turn_initial) == [
            {"tool": "bash", "status": "running", "summary": "pytest -q"}
        ]
        assert (
            monitor_v1._extract_turn_message_summary(turn_initial)["assistant"]
            == "not available in this turn record"
        )

        conn_v1.execute(
            "UPDATE part SET time_updated = ?, data = ? WHERE id = ?",
            (
                2000,
                json.dumps(
                    {
                        "type": "tool",
                        "tool": "bash",
                        "state": {"status": "completed", "input": "pytest -q"},
                    }
                ),
                "prt_v1_tool",
            ),
        )
        conn_v1.execute(
            "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
            (
                "prt_v1_text",
                "msg_v1_a",
                "ses_v1_live",
                2001,
                2001,
                json.dumps({"type": "text", "text": "Finished running suite"}),
            ),
        )
        conn_v1.execute(
            "UPDATE message SET time_updated = ?, data = ? WHERE id = ?",
            (
                2005,
                json.dumps(
                    {
                        "role": "assistant",
                        "agent": "build",
                        "providerID": "anthropic",
                        "modelID": "claude-sonnet-4-5",
                        "finish": "stop",
                        "tokens": {"input": 200, "output": 60, "cache": {"read": 0, "write": 0}},
                        "time": {"created": 1000, "completed": 2005},
                    }
                ),
                "msg_v1_a",
            ),
        )
        conn_v1.commit()

        (turn_refreshed,) = SQLiteProcessor.load_session_messages(conn_v1, "ses_v1_live")
        conn_v1.close()

        assert monitor_v1._extract_turn_tool_summary(turn_refreshed) == [
            {"tool": "bash", "status": "completed", "summary": "pytest -q"}
        ]
        assert (
            monitor_v1._extract_turn_message_summary(turn_refreshed)["assistant"]
            == "Finished running suite"
        )

        # 2. SQLite v2: session_message embeds content; updating DB before/after refresh never duplicates tools
        v2_db = tmp_path / "refresh_v2.db"
        conn_v2 = sqlite3.connect(v2_db)
        conn_v2.executescript(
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
        conn_v2.execute(
            "INSERT INTO project VALUES (?, ?, ?, ?, ?)",
            ("proj_v2", "/work/v2", "v2", 1000, 1000),
        )
        conn_v2.execute(
            "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("ses_v2_live", "proj_v2", None, "s", "/work/v2", "Live V2", "2.3.0", None, None, "build", None, 1000, 1000),
        )
        conn_v2.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "msg_v2_a",
                "ses_v2_live",
                1,
                "assistant",
                1000,
                1000,
                json.dumps(
                    {
                        "agent": "build",
                        "model": {"providerID": "anthropic", "modelID": "claude-sonnet-4-5"},
                        "tokens": {"input": 300, "output": 15, "cache": {"read": 0, "write": 0}},
                        "time": {"created": 1000},
                        "content": [
                            {
                                "type": "tool",
                                "tool": "bash",
                                "state": {"status": "running", "input": "pytest -q"},
                            }
                        ],
                    }
                ),
            ),
        )
        conn_v2.commit()

        monkeypatch.setenv("OCMONITOR_DATABASE_FILE", str(v2_db))
        monitor_v2 = LiveMonitor(pricing_data={}, init_from_db=False)
        (v2_turn_running,) = SQLiteProcessor.load_session_messages(conn_v2, "ses_v2_live")

        # Update DB row while v2_turn_running is still in memory to ensure embedded content isn't merged with DB
        conn_v2.execute(
            "UPDATE session_message SET time_updated = ?, data = ? WHERE id = ?",
            (
                2000,
                json.dumps(
                    {
                        "agent": "build",
                        "model": {"providerID": "anthropic", "modelID": "claude-sonnet-4-5"},
                        "finish": "stop",
                        "tokens": {"input": 300, "output": 80, "cache": {"read": 0, "write": 0}},
                        "time": {"created": 1000, "completed": 2000},
                        "content": [
                            {
                                "type": "tool",
                                "tool": "bash",
                                "state": {"status": "completed", "input": "pytest -q"},
                            },
                            {"type": "text", "text": "Completed v2 verification"},
                        ],
                    }
                ),
                "msg_v2_a",
            ),
        )
        conn_v2.commit()

        assert monitor_v2._extract_turn_tool_summary(v2_turn_running) == [
            {"tool": "bash", "status": "running", "summary": "pytest -q"}
        ]

        (v2_turn_completed,) = SQLiteProcessor.load_session_messages(conn_v2, "ses_v2_live")
        conn_v2.close()

        assert monitor_v2._extract_turn_tool_summary(v2_turn_completed) == [
            {"tool": "bash", "status": "completed", "summary": "pytest -q"}
        ]
        assert (
            monitor_v2._extract_turn_message_summary(v2_turn_completed)["assistant"]
            == "Completed v2 verification"
        )

    def test_tool_result_nested_content_does_not_leak_into_turn_message_summary(
        self, tmp_path
    ):
        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        turn = self._make_turn(tmp_path, "ses-tr", "tool-result.json", 1_000)
        turn.raw_data = {
            "role": "assistant",
            "content": [
                {
                    "type": "tool-result",
                    "toolName": "read",
                    "content": [
                        {"type": "text", "text": "RAW_FILE_DUMP_SHOULD_NOT_APPEAR"}
                    ],
                },
                {
                    "type": "tool_result",
                    "name": "bash",
                    "parts": [
                        {"type": "text", "text": "STDOUT_LOG_SHOULD_NOT_APPEAR"}
                    ],
                },
                {"type": "text", "text": "Concise assistant answer"},
            ],
            "user": "Inspect config",
        }

        summary = monitor._extract_turn_message_summary(turn)
        assert summary["assistant"] == "Concise assistant answer"
        assert "RAW_FILE_DUMP_SHOULD_NOT_APPEAR" not in summary["assistant"]
        assert "STDOUT_LOG_SHOULD_NOT_APPEAR" not in summary["assistant"]

    def test_estimate_cache_ttl_seconds_and_fmt_short_gap_follow_provider_model_and_variant_rules(
        self,
    ):
        from ocmonitor.services.live_monitor import (
            estimate_cache_ttl_seconds,
            fmt_short_gap,
        )

        assert estimate_cache_ttl_seconds("github-copilot", "gemini-2.5-pro", "") == 120
        assert estimate_cache_ttl_seconds("google", "gemini-2.5-pro", "") == 300
        assert estimate_cache_ttl_seconds("internal", "neon-v1", "") == 180
        assert estimate_cache_ttl_seconds("internal", "carbon-2", "medium") == 180
        assert estimate_cache_ttl_seconds("internal", "carbon-2", "high") == 240
        assert estimate_cache_ttl_seconds("anthropic", "claude-opus-4-6", "") == 300
        assert estimate_cache_ttl_seconds("internal", "argon-pro", "") == 300
        assert estimate_cache_ttl_seconds("internal", "hydrogen-1", "low") == 300
        assert estimate_cache_ttl_seconds("internal", "hydrogen-1", "high") == 600
        assert estimate_cache_ttl_seconds("openai", "gpt-5.4", "") == 1800
        assert estimate_cache_ttl_seconds("openai", "o3-pro", "") == 1800

        assert fmt_short_gap(0) == "0s"
        assert fmt_short_gap(8.4) == "8s"
        assert fmt_short_gap(60) == "1m"
        assert fmt_short_gap(95) == "1m35s"
        assert fmt_short_gap(3600) == "1h"
        assert fmt_short_gap(3725) == "1h02m"

    def test_describe_recent_turns_classifies_full_and_partial_cache_miss_reasons_and_isolates_side_calls(
        self, tmp_path
    ):
        from decimal import Decimal
        from pathlib import Path
        import pytest
        from ocmonitor.config import ModelPricing
        from ocmonitor.models.session import (
            InteractionFile,
            SessionData,
            TimeData,
            TokenUsage,
        )

        pricing = {
            "claude-sonnet-4.5": ModelPricing(
                input=Decimal("3.0"),
                output=Decimal("15.0"),
                cacheWrite=Decimal("3.75"),
                cacheRead=Decimal("0.30"),
                contextWindow=200_000,
                sessionQuota=Decimal("10.0"),
            ),
            "claude-opus-4-6": ModelPricing(
                input=Decimal("5.0"),
                output=Decimal("25.0"),
                cacheWrite=Decimal("6.25"),
                cacheRead=Decimal("0.50"),
                contextWindow=200_000,
                sessionQuota=Decimal("10.0"),
            ),
        }
        monitor = LiveMonitor(pricing_data=pricing, init_from_db=False)

        def _turn(
            name: str,
            created_ms: int,
            completed_ms: int,
            *,
            in_tok: int,
            cr_tok: int = 0,
            cw_tok: int = 0,
            out_tok: int = 100,
            agent: str = "build",
            provider_id: str = "github-copilot",
            model_id: str = "claude-sonnet-4.5",
            variant: str = "medium",
            tools: list[str] | None = None,
            path_override: Path | None = None,
        ) -> InteractionFile:
            fp = path_override or (tmp_path / name)
            if path_override is None:
                fp.write_text("{}")
            content = [{"type": "text", "text": name}]
            for tool_name in tools or []:
                content.append(
                    {
                        "type": "tool",
                        "tool": tool_name,
                        "state": {"status": "completed"},
                    }
                )
            return InteractionFile(
                file_path=fp,
                session_id="ses-diag",
                model_id=model_id,
                provider_id=provider_id,
                tokens=TokenUsage(
                    input=in_tok,
                    output=out_tok,
                    cache_read=cr_tok,
                    cache_write=cw_tok,
                ),
                time_data=TimeData(created=created_ms, completed=completed_ms),
                project_path=str(tmp_path),
                agent=agent,
                finish_reason="stop",
                raw_data={
                    "role": "assistant",
                    "model": {
                        "providerID": provider_id,
                        "modelID": model_id,
                        "variant": variant,
                    },
                    "content": content,
                },
            )

        turns = [
            _turn("t01_cold.json", 10_000, 15_000, in_tok=60_000),
            _turn(
                "t02_keepalive",
                16_000,
                17_000,
                in_tok=0,
                cw_tok=60_000,
                out_tok=0,
                agent="keepalive",
                path_override=Path(f"{tmp_path}/opencode.db#keepalive:ka1"),
            ),
            _turn("t03_hop.json", 23_000, 28_000, in_tok=62_000),
            _turn("t04_ttl.json", 260_000, 265_000, in_tok=65_000),
            _turn("t05_variant.json", 270_000, 275_000, in_tok=66_000, variant="high"),
            _turn(
                "t06_model.json",
                280_000,
                285_000,
                in_tok=66_000,
                model_id="claude-opus-4-6",
                variant="high",
            ),
            _turn(
                "t07_dcp_tool_hit.json",
                290_000,
                295_000,
                in_tok=10_000,
                cr_tok=56_000,
                model_id="claude-opus-4-6",
                variant="high",
                tools=["dcp_prune"],
            ),
            _turn(
                "t08_after_dcp.json",
                300_000,
                305_000,
                in_tok=50_000,
                agent="review",
                model_id="claude-opus-4-6",
                variant="high",
            ),
            _turn(
                "t09_compact.json",
                310_000,
                315_000,
                in_tok=45_000,
                agent="review",
                model_id="claude-opus-4-6",
                variant="high",
            ),
            _turn(
                "t10_agent.json",
                320_000,
                325_000,
                in_tok=46_000,
                agent="build",
                model_id="claude-opus-4-6",
                variant="high",
            ),
            _turn(
                "t11_partial.json",
                330_000,
                335_000,
                in_tok=35_000,
                cr_tok=15_000,
                agent="build",
                model_id="claude-opus-4-6",
                variant="high",
            ),
            _turn(
                "t12_dcp_side",
                336_000,
                337_000,
                in_tok=8_000,
                agent="dcp",
                model_id="gpt-6-luna",
                path_override=Path(f"{tmp_path}/opencode.db#dcp:side1"),
            ),
            _turn(
                "t13_after_side_dcp.json",
                340_000,
                345_000,
                in_tok=42_000,
                agent="build",
                model_id="claude-opus-4-6",
                variant="high",
            ),
        ]
        workflow = SimpleNamespace(
            all_sessions=[SessionData(session_id="ses-diag", files=turns)]
        )

        descriptors = monitor._describe_recent_turns(workflow, limit=50)
        by_name = {d["turn"].file_path.name: d for d in descriptors}

        assert by_name["t01_cold.json"]["is_cache_miss"] is True
        assert by_name["t01_cold.json"]["miss_reason"] == "cold"
        assert by_name["t01_cold.json"]["evicted_tokens"] == 0
        assert by_name["t01_cold.json"]["miss_excess_cost"] == Decimal("0")
        assert by_name["t01_cold.json"]["idle_gap_s"] is None
        assert by_name["t01_cold.json"]["elapsed_gap_s"] is None

        assert by_name["opencode.db#keepalive:ka1"]["is_cache_miss"] is True
        assert by_name["opencode.db#keepalive:ka1"]["miss_reason"] == "lapsed"
        assert by_name["opencode.db#keepalive:ka1"]["is_partial_miss"] is False

        assert by_name["t03_hop.json"]["idle_gap_s"] == 8.0
        assert by_name["t03_hop.json"]["elapsed_gap_s"] == 13.0
        assert by_name["t03_hop.json"]["miss_reason"] == "hop 8s"
        assert by_name["t03_hop.json"]["evicted_tokens"] == 60_000
        assert by_name["t03_hop.json"]["miss_excess_cost"] == Decimal("0.162")

        assert by_name["t04_ttl.json"]["idle_gap_s"] == 232.0
        assert by_name["t04_ttl.json"]["miss_reason"] == "ttl 3m52s"
        assert by_name["t04_ttl.json"]["evicted_tokens"] == 62_000
        assert by_name["t04_ttl.json"]["miss_excess_cost"] == Decimal("0.1674")

        assert by_name["t05_variant.json"]["miss_reason"] == "variant"
        assert by_name["t06_model.json"]["miss_reason"] == "model"

        assert by_name["t07_dcp_tool_hit.json"]["is_cache_miss"] is False
        assert by_name["t07_dcp_tool_hit.json"]["is_partial_miss"] is False
        assert by_name["t07_dcp_tool_hit.json"]["cache_hit_pct"] == pytest.approx(
            56_000 / 66_000 * 100.0
        )

        # Priority check: dcp beats agent change and token shrink
        assert by_name["t08_after_dcp.json"]["miss_reason"] == "dcp"
        assert by_name["t09_compact.json"]["miss_reason"] == "compact"
        assert by_name["t10_agent.json"]["miss_reason"] == "agent"

        assert by_name["t11_partial.json"]["is_cache_miss"] is False
        assert by_name["t11_partial.json"]["is_partial_miss"] is True
        assert by_name["t11_partial.json"]["miss_reason"] == "prefix"
        assert by_name["t11_partial.json"]["cache_hit_pct"] == pytest.approx(30.0)
        assert by_name["t11_partial.json"]["evicted_tokens"] == 31_000
        assert by_name["t11_partial.json"]["miss_excess_cost"] == Decimal("0.1395")

        assert by_name["opencode.db#dcp:side1"]["is_cache_miss"] is True
        assert by_name["opencode.db#dcp:side1"]["miss_reason"] == "dcp-side"

        # Sidecar DCP must NOT overwrite main model baseline to gpt-6-luna, and must mark saw_dcp
        assert by_name["t13_after_side_dcp.json"]["miss_reason"] == "dcp"
        assert by_name["t13_after_side_dcp.json"]["idle_gap_s"] == 5.0

    def test_recent_turn_picker_table_formats_wide_vs_narrow_cache_cells_caption_summary_and_manual_dicts(
        self, tmp_path
    ):
        from decimal import Decimal
        from ocmonitor.config import ModelPricing
        from ocmonitor.models.session import SessionData

        pricing = {
            "claude-sonnet-4.5": ModelPricing(
                input=Decimal("3.0"),
                output=Decimal("15.0"),
                cacheWrite=Decimal("3.75"),
                cacheRead=Decimal("0.30"),
                contextWindow=200_000,
                sessionQuota=Decimal("10.0"),
            )
        }
        monitor = LiveMonitor(pricing_data=pricing, init_from_db=False)

        t1 = self._make_turn(tmp_path, "ses-w", "t1.json", 10_000)
        t1.tokens.input = 50_000
        t1.tokens.cache_read = 0
        t1.tokens.cache_write = 0

        t2 = self._make_turn(tmp_path, "ses-w", "t2.json", 20_000)
        t2.tokens.input = 50_000
        t2.tokens.cache_read = 0
        t2.tokens.cache_write = 0

        t3 = self._make_turn(tmp_path, "ses-w", "t3.json", 30_000)
        t3.tokens.input = 35_000
        t3.tokens.cache_read = 15_000
        t3.tokens.cache_write = 0

        t4 = self._make_turn(tmp_path, "ses-w", "t4.json", 40_000)
        t4.tokens.input = 20_000
        t4.tokens.cache_read = 30_000
        t4.tokens.cache_write = 0

        t5 = self._make_turn(tmp_path, "ses-w", "t5.json", 50_000)
        t5.tokens.input = 5_000
        t5.tokens.cache_read = 45_000
        t5.tokens.cache_write = 0

        t6 = self._make_turn(tmp_path, "ses-w", "t6_zero_prompt.json", 60_000)
        t6.tokens.input = 0
        t6.tokens.cache_read = 0
        t6.tokens.cache_write = 0
        t6.tokens.output = 250

        descriptors = monitor._describe_recent_turns(
            SimpleNamespace(
                all_sessions=[
                    SessionData(session_id="ses-w", files=[t1, t2, t3, t4, t5, t6])
                ]
            )
        )

        wide_table = monitor._build_recent_turn_picker_table(
            descriptors, "Recent Turns", console_width=150
        )
        wide_cells = wide_table.columns[9]._cells
        assert [c.plain if hasattr(c, "plain") else str(c) for c in wide_cells] == [
            "—",
            "90.0%",
            "60.0%",
            "30.0% (prefix)",
            "MISS (hop 8s)",
            "MISS (cold)",
        ]
        assert wide_cells[1].style == "status.success"
        assert wide_cells[2].style == "status.warning"
        assert wide_cells[3].style == "status.warning"
        assert wide_cells[4].style == "status.error"
        assert wide_cells[5].style == "status.error"
        assert wide_table.rows[3].style == ""
        assert wide_table.rows[4].style == "status.warning"
        assert wide_table.rows[5].style == "status.warning"
        # Excess: t2 evicted 50k ($0.135) + t3 evicted 35k ($0.0945) = $0.2295 -> +$0.23
        assert "Misses: 2 full, 1 partial (+$0.23 excess)." in wide_table.caption
        assert "MISS rows are highlighted" in wide_table.caption

        narrow_table = monitor._build_recent_turn_picker_table(
            descriptors, "Recent Turns", console_width=110
        )
        narrow_cells = narrow_table.columns[9]._cells
        assert [c.plain if hasattr(c, "plain") else str(c) for c in narrow_cells] == [
            "—",
            "90.0%",
            "60.0%",
            "30.0%",
            "MISS",
            "MISS",
        ]

        # Manual descriptor dict without _describe_recent_turns enrichment keys
        manual_desc = [
            {
                "turn": t1,
                "activity_ts": 10.0,
                "session_id": "ses-manual",
                "agent": "build",
                "model": "github-copilot/claude-sonnet-4.5",
                "tokens_input": 10_000,
                "tokens_output": 100,
                "tokens_cache_read": 0,
                "tokens_cache_write": 0,
                "tokens_total": 10_100,
                "is_cache_miss": True,
                "cost": Decimal("0.03"),
                "duration_ms": 1_000,
            }
        ]
        manual_table = monitor._build_recent_turn_picker_table(
            manual_desc, "Recent Turns", console_width=150
        )
        assert manual_table.columns[9]._cells[0].plain == "MISS"
        assert manual_table.rows[0].style == "status.warning"

    def test_turn_detail_renderables_include_idle_before_call_and_cache_efficiency_for_session_and_standalone_turns(
        self, tmp_path
    ):
        from decimal import Decimal
        from ocmonitor.config import ModelPricing
        from ocmonitor.models.session import SessionData, TimeData

        pricing = {
            "claude-sonnet-4.5": ModelPricing(
                input=Decimal("3.0"),
                output=Decimal("15.0"),
                cacheWrite=Decimal("3.75"),
                cacheRead=Decimal("0.30"),
                contextWindow=200_000,
                sessionQuota=Decimal("10.0"),
            )
        }
        monitor = LiveMonitor(pricing_data=pricing, init_from_db=False)

        first = self._make_turn(tmp_path, "ses-det", "first.json", 10_000)
        first.time_data = TimeData(created=10_000, completed=44_000)
        first.tokens.input = 184_200
        first.tokens.cache_read = 0
        first.tokens.cache_write = 0

        second_miss = self._make_turn(tmp_path, "ses-det", "second_miss.json", 52_000)
        second_miss.time_data = TimeData(created=52_000, completed=60_000)
        second_miss.tokens.input = 190_000
        second_miss.tokens.cache_read = 0
        second_miss.tokens.cache_write = 0

        third_partial = self._make_turn(tmp_path, "ses-det", "third_partial.json", 70_000)
        third_partial.time_data = TimeData(created=70_000, completed=75_000)
        third_partial.tokens.input = 150_000
        third_partial.tokens.cache_read = 50_000
        third_partial.tokens.cache_write = 0

        fourth_hit = self._make_turn(tmp_path, "ses-det", "fourth_hit.json", 80_000)
        fourth_hit.time_data = TimeData(created=80_000, completed=85_000)
        fourth_hit.tokens.input = 6_400
        fourth_hit.tokens.cache_read = 193_600
        fourth_hit.tokens.cache_write = 0

        monitor._describe_recent_turns(
            SimpleNamespace(
                all_sessions=[
                    SessionData(
                        session_id="ses-det",
                        files=[first, second_miss, third_partial, fourth_hit],
                    )
                ]
            )
        )

        def _summary_map(turn_obj):
            panel, _ = monitor._build_turn_detail_renderables(turn_obj)
            summary_table = panel.renderable
            labels = list(summary_table.columns[0]._cells)
            vals = [
                c.plain if hasattr(c, "plain") else str(c)
                for c in summary_table.columns[1]._cells
            ]
            return labels, dict(zip(labels, vals))

        labels_1, map_1 = _summary_map(first)
        assert labels_1[0] == "Role"
        for required in (
            "Project",
            "Duration",
            "Idle Before Call",
            "Finish",
            "Cache Write",
            "Cache Efficiency",
            "Total Tokens",
            "Cost",
            "Output Rate",
        ):
            assert required in map_1
        assert map_1["Idle Before Call"] == "— (first turn in session)"
        assert map_1["Cache Efficiency"] == "MISS (0% hit, cold)"

        _, map_2 = _summary_map(second_miss)
        assert map_2["Idle Before Call"] == "8s idle (42s start-to-start)"
        # 184,200 * (3.00 - 0.30) / 1e6 = 0.49734 -> +$0.50 excess
        assert (
            map_2["Cache Efficiency"]
            == "MISS (0% hit, hop 8s, 184,200 evicted, +$0.50 excess)"
        )

        _, map_3 = _summary_map(third_partial)
        assert map_3["Idle Before Call"] == "10s idle (18s start-to-start)"
        # min(190,000, 200,000) - 50,000 = 140,000 evicted -> 140,000 * 2.70 / 1e6 = 0.378 -> +$0.38
        assert (
            map_3["Cache Efficiency"]
            == "25.0% (partial miss: prefix, 140,000 evicted, +$0.38 excess)"
        )

        _, map_4 = _summary_map(fourth_hit)
        assert map_4["Cache Efficiency"] == "96.8%"

        # Standalone turn never passed to _describe_recent_turns falls back cleanly
        standalone = self._make_turn(tmp_path, "ses-solo", "solo.json", 95_000)
        standalone.tokens.input = 10_000
        standalone.tokens.cache_read = 0
        standalone.tokens.cache_write = 0
        _, map_solo = _summary_map(standalone)
        assert map_solo["Idle Before Call"] == "— (first turn in session)"
        assert map_solo["Cache Efficiency"] == "MISS (0% hit, cold)"

    def test_recent_turn_picker_table_batches_sqlite_v2_turn_hydration_in_single_connection_and_strips_heavy_blobs(
        self, tmp_path, monkeypatch
    ):
        import json
        import sqlite3
        from ocmonitor.utils.sqlite_utils import SQLiteProcessor

        db_path = tmp_path / "batch_v2.db"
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
            CREATE TABLE session_part (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                message_id TEXT NOT NULL,
                ordinal INTEGER NOT NULL,
                type TEXT NOT NULL,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL,
                data TEXT NOT NULL
            );
            """
        )
        conn.execute(
            "INSERT INTO project VALUES (?, ?, ?, ?, ?)",
            ("proj_b", str(tmp_path), "batch", 1000, 9000),
        )
        conn.execute(
            "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "ses_batch",
                "proj_b",
                None,
                "s",
                str(tmp_path),
                "Batch Session",
                "2.3.0",
                None,
                None,
                "build",
                None,
                1000,
                9000,
            ),
        )
        for idx in range(5):
            u_seq = idx * 2 + 1
            a_seq = idx * 2 + 2
            t_base = (idx + 1) * 10_000
            conn.execute(
                "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    f"u_{idx}",
                    "ses_batch",
                    u_seq,
                    "user",
                    t_base,
                    t_base,
                    json.dumps({"content": [{"type": "text", "text": f"Prompt {idx}"}]}),
                ),
            )
            conn.execute(
                "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    f"a_{idx}",
                    "ses_batch",
                    a_seq,
                    "assistant",
                    t_base + 1_000,
                    t_base + 2_000,
                    json.dumps(
                        {
                            "agent": "build",
                            "model": {
                                "providerID": "anthropic",
                                "modelID": "claude-sonnet-4-5",
                            },
                            "tokens": {
                                "input": 5_000,
                                "output": 200,
                                "cache": {"read": 45_000 if idx > 0 else 0, "write": 0},
                            },
                            "time": {"created": t_base + 1_000, "completed": t_base + 2_000},
                            "native": {"reasoningEncryptedContent": "X" * 64_000},
                            "snapshot": "S" * 16_000,
                        }
                    ),
                ),
            )
            conn.execute(
                "INSERT INTO session_part VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    f"p_txt_{idx}",
                    "ses_batch",
                    f"a_{idx}",
                    1,
                    "text",
                    t_base + 1_100,
                    t_base + 1_100,
                    json.dumps(
                        {
                            "type": "text",
                            "text": f"Reply {idx}",
                            "native": {"blob": "Y" * 32_000},
                        }
                    ),
                ),
            )
            conn.execute(
                "INSERT INTO session_part VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    f"p_tool_{idx}",
                    "ses_batch",
                    f"a_{idx}",
                    2,
                    "tool",
                    t_base + 1_200,
                    t_base + 1_200,
                    json.dumps(
                        {
                            "type": "tool",
                            "tool": "bash",
                            "state": {"status": "completed", "input": f"echo {idx}"},
                        }
                    ),
                ),
            )
        conn.commit()
        conn.close()

        monkeypatch.setenv("OCMONITOR_DATABASE_FILE", str(db_path))
        meta = SQLiteProcessor.get_workflow_metadata_by_id("ses_batch", db_path)
        assert meta is not None
        workflow = SQLiteProcessor.load_workflow_from_metadata(meta, db_path)
        assert workflow is not None
        loaded_turns = workflow["main_session"].non_zero_token_files
        assert len(loaded_turns) == 5
        for loaded_turn in loaded_turns:
            assert "native" not in loaded_turn.raw_data
            assert "snapshot" not in loaded_turn.raw_data

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        descriptors = monitor._describe_recent_turns(workflow, limit=50)

        real_get_conn = SQLiteProcessor._get_connection
        opened_conns = 0

        def _counting_conn(*args, **kwargs):
            nonlocal opened_conns
            opened_conns += 1
            return real_get_conn(*args, **kwargs)

        monkeypatch.setattr(SQLiteProcessor, "_get_connection", _counting_conn)

        table_cold = monitor._build_recent_turn_picker_table(
            descriptors, "Recent Turns", console_width=180
        )
        assert opened_conns == 1
        previews = [c.plain for c in table_cold.columns[12]._cells]
        assert "U: Prompt 4" in previews[0]
        assert "A: Reply 4" in previews[0]
        assert "Tool: bash" in previews[0]

        opened_conns = 0
        monitor._build_recent_turn_picker_table(
            descriptors, "Recent Turns", console_width=180
        )
        assert opened_conns == 0

    def test_cache_write_miss_excess_cost_accounts_for_cache_write_rate_premium(
        self, tmp_path
    ):
        from decimal import Decimal
        from ocmonitor.config import ModelPricing
        from ocmonitor.models.session import SessionData, TimeData

        pricing = {
            "claude-opus-4-6": ModelPricing(
                input=Decimal("5.0"),
                output=Decimal("25.0"),
                cacheWrite=Decimal("6.25"),
                cacheRead=Decimal("0.50"),
                contextWindow=200_000,
                sessionQuota=Decimal("10.0"),
            )
        }
        monitor = LiveMonitor(pricing_data=pricing, init_from_db=False)

        t1 = self._make_turn(tmp_path, "ses-cw", "t1.json", 10_000)
        t1.model_id = "claude-opus-4-6"
        t1.time_data = TimeData(created=10_000, completed=15_000)
        t1.tokens.input = 100_000
        t1.tokens.cache_read = 0
        t1.tokens.cache_write = 0

        t2 = self._make_turn(tmp_path, "ses-cw", "t2.json", 25_000)
        t2.model_id = "claude-opus-4-6"
        t2.time_data = TimeData(created=25_000, completed=30_000)
        t2.tokens.input = 20_000
        t2.tokens.cache_write = 80_000
        t2.tokens.cache_read = 0

        descriptors = monitor._describe_recent_turns(
            SimpleNamespace(
                all_sessions=[SessionData(session_id="ses-cw", files=[t1, t2])]
            )
        )
        # 80,000 * (6.25 - 0.50)/1M + 20,000 * (5.00 - 0.50)/1M = 0.46 + 0.09 = 0.55
        assert descriptors[0]["evicted_tokens"] == 100_000
        assert descriptors[0]["miss_excess_cost"] == Decimal("0.55")

        panel, _ = monitor._build_turn_detail_renderables(t2)
        summary_table = panel.renderable
        summary_map = dict(
            zip(
                summary_table.columns[0]._cells,
                [
                    c.plain if hasattr(c, "plain") else str(c)
                    for c in summary_table.columns[1]._cells
                ],
            )
        )
        assert "+$0.55 excess" in summary_map["Cache Efficiency"]

    def test_class_level_patched_tool_stats_and_multi_model_flat_aggregation_in_sqlite_dashboard(
        self, tmp_path, monkeypatch
    ):
        import io
        import json
        import sqlite3
        from unittest.mock import patch
        from rich.console import Console
        from ocmonitor.config import PathsConfig
        from ocmonitor.models.tool_usage import ModelToolUsage, ToolUsageStats
        from ocmonitor.ui.theme import get_theme
        from ocmonitor.utils.sqlite_utils import SQLiteProcessor

        db_path = tmp_path / "tools_patch.db"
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
            ("proj_tp", str(tmp_path), "tp", 1000, 5000),
        )
        conn.execute(
            "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "ses_tp",
                "proj_tp",
                None,
                "s",
                str(tmp_path),
                "TP",
                "2.3.0",
                None,
                None,
                "build",
                None,
                1000,
                5000,
            ),
        )
        conn.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "m_tp_1",
                "ses_tp",
                1,
                "assistant",
                1000,
                2000,
                json.dumps(
                    {
                        "agent": "build",
                        "model": {"providerID": "anthropic", "modelID": "claude-sonnet-4-5"},
                        "tokens": {"input": 1000, "output": 100, "cache": {"read": 0, "write": 0}},
                        "time": {"created": 1000, "completed": 2000},
                        "content": [
                            {"type": "tool", "tool": "bash", "state": {"status": "completed"}},
                            {"type": "tool", "tool": "bash", "state": {"status": "completed"}},
                        ],
                    }
                ),
            ),
        )
        conn.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "m_tp_2",
                "ses_tp",
                2,
                "assistant",
                3000,
                4000,
                json.dumps(
                    {
                        "agent": "review",
                        "model": {"providerID": "openai", "modelID": "gpt-5.4"},
                        "tokens": {"input": 800, "output": 80, "cache": {"read": 0, "write": 0}},
                        "time": {"created": 3000, "completed": 4000},
                        "content": [
                            {"type": "tool", "tool": "bash", "state": {"status": "completed"}},
                            {"type": "tool", "tool": "read", "state": {"status": "completed"}},
                        ],
                    }
                ),
            ),
        )
        conn.commit()
        conn.close()

        monkeypatch.setenv("OCMONITOR_DATABASE_FILE", str(db_path))
        meta = SQLiteProcessor.get_workflow_metadata_by_id("ses_tp", db_path)
        assert meta is not None
        workflow = SQLiteProcessor.load_workflow_from_metadata(meta, db_path)
        assert workflow is not None

        console = Console(
            file=io.StringIO(), theme=get_theme("dark"), width=160, height=50
        )
        monitor = LiveMonitor(
            pricing_data={},
            paths_config=PathsConfig(database_file=str(db_path)),
            console=console,
            init_from_db=False,
        )

        # 1. Unpatched multi-model cache entry aggregates non-empty flat tool_stats
        monitor._generate_sqlite_workflow_dashboard(workflow)
        assert len(monitor._sqlite_tool_stats_cache) == 1
        cached_flat, cached_by_model = next(
            iter(monitor._sqlite_tool_stats_cache.values())
        )
        assert len(cached_by_model) == 2
        assert [(t.tool_name, t.total_calls) for t in cached_flat] == [
            ("bash", 3),
            ("read", 1),
        ]

        # 2. Class-level patch.object(LiveMonitor, ...) is NOT short-circuited by tautology
        first_models = [
            ModelToolUsage(
                model_name="claude-sonnet-4-5",
                agent_name="build",
                tool_stats=[
                    ToolUsageStats(tool_name="grep1", total_calls=1, success_count=1)
                ],
            ),
            ModelToolUsage(
                model_name="gpt-5.4",
                agent_name="review",
                tool_stats=[
                    ToolUsageStats(tool_name="read", total_calls=1, success_count=1)
                ],
            ),
        ]
        second_models = [
            ModelToolUsage(
                model_name="claude-sonnet-4-5",
                agent_name="build",
                tool_stats=[
                    ToolUsageStats(tool_name="grep2", total_calls=9, success_count=9)
                ],
            ),
            ModelToolUsage(
                model_name="gpt-5.4",
                agent_name="review",
                tool_stats=[
                    ToolUsageStats(tool_name="read", total_calls=1, success_count=1)
                ],
            ),
        ]
        with patch.object(
            LiveMonitor,
            "_load_tool_stats_by_model_for_workflow",
            side_effect=[first_models, second_models],
        ) as patched_by_model:
            lay1 = monitor._generate_sqlite_workflow_dashboard(workflow)
            lay2 = monitor._generate_sqlite_workflow_dashboard(workflow)
            assert patched_by_model.call_count == 2

        out1 = io.StringIO()
        Console(file=out1, theme=get_theme("dark"), width=180, height=60).print(lay1)
        out2 = io.StringIO()
        Console(file=out2, theme=get_theme("dark"), width=180, height=60).print(lay2)
        assert "grep1" in out1.getvalue()
        assert "grep2" in out2.getvalue()

    def test_live_turn_detail_auto_refresh_updates_in_progress_turn_and_preserves_session_cache_diagnostics(
        self, tmp_path, monkeypatch
    ):
        import io
        from decimal import Decimal
        from rich.console import Console
        from ocmonitor.config import ModelPricing
        from ocmonitor.models.session import SessionData, TimeData
        from ocmonitor.ui.theme import get_theme

        pricing = {
            "claude-sonnet-4.5": ModelPricing(
                input=Decimal("3.0"),
                output=Decimal("15.0"),
                cacheWrite=Decimal("3.75"),
                cacheRead=Decimal("0.30"),
                contextWindow=200_000,
                sessionQuota=Decimal("10.0"),
            )
        }
        console = Console(
            file=io.StringIO(), theme=get_theme("dark"), width=160, height=40
        )
        monitor = LiveMonitor(pricing_data=pricing, console=console, init_from_db=False)

        t1_init = self._make_turn(tmp_path, "ses-live-det", "t1.json", 10_000)
        t1_init.time_data = TimeData(created=10_000, completed=15_000)
        t1_init.tokens.input = 60_000
        t1_init.tokens.cache_read = 0
        t1_init.tokens.cache_write = 0
        t1_init.raw_data["_message_id"] = "msg_1"

        t2_running = self._make_turn(tmp_path, "ses-live-det", "t2.json", 23_000)
        t2_running.time_data = TimeData(created=23_000, completed=None)
        t2_running.finish_reason = None
        t2_running.tokens.input = 62_000
        t2_running.tokens.output = 50
        t2_running.tokens.cache_read = 0
        t2_running.tokens.cache_write = 0
        t2_running.raw_data["_message_id"] = "msg_2"

        t1_refreshed = t1_init.model_copy(deep=True)
        t2_completed = t2_running.model_copy(deep=True)
        t2_completed.time_data = TimeData(created=23_000, completed=28_000)
        t2_completed.finish_reason = "stop"
        t2_completed.tokens.output = 500

        initial_wf = SimpleNamespace(
            all_sessions=[
                SessionData(session_id="ses-live-det", files=[t1_init, t2_running])
            ]
        )
        refreshed_wf = SimpleNamespace(
            all_sessions=[
                SessionData(session_id="ses-live-det", files=[t1_refreshed, t2_completed])
            ]
        )

        live = MagicMock()
        live.console = console
        monkeypatch.setattr("ocmonitor.services.live_monitor.sys.stdin.isatty", lambda: True)
        monkeypatch.setattr("ocmonitor.services.live_monitor.time.sleep", MagicMock())
        # monotonic sequence: initial next_refresh_at=0+5=5 -> after selecting '1', next loop now=10 triggers auto-refresh -> 'q' exits detail & loop
        times = iter([0.0, 10.0, 11.0, 12.0])
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.time.monotonic",
            lambda: next(times, 20.0),
        )
        monitor._poll_recent_turn_command = MagicMock(side_effect=["1", None, "q"])

        monitor._inspect_recent_turns_during_live(
            live,
            initial_wf,
            "Recent Turns",
            True,
            refresh_workflow=lambda: refreshed_wf,
            refresh_interval=5,
        )

        detail_panels = [
            call.args[0].renderables[0]
            for call in live.update.call_args_list
            if hasattr(call.args[0], "renderables")
            and getattr(call.args[0].renderables[0], "title", None) == "Turn Details"
        ]
        assert len(detail_panels) == 2

        def _extract_map(panel):
            tbl = panel.renderable
            return dict(
                zip(
                    tbl.columns[0]._cells,
                    [
                        c.plain if hasattr(c, "plain") else str(c)
                        for c in tbl.columns[1]._cells
                    ],
                )
            )

        before_map = _extract_map(detail_panels[0])
        after_map = _extract_map(detail_panels[1])

        assert before_map["Duration"] == "unknown"
        assert before_map["Output"] == "50"
        assert after_map["Duration"] == "5s"
        assert after_map["Output"] == "500"
        assert after_map["Finish"] == "stop"
        assert after_map["Output Rate"] == "100.0 tok/s"
        assert after_map["Idle Before Call"] == "8s idle (13s start-to-start)"
        assert (
            after_map["Cache Efficiency"]
            == "MISS (0% hit, hop 8s, 60,000 evicted, +$0.16 excess)"
        )

    def test_sqlite_v1_compaction_detected_on_cold_monitor_without_user_cache(
        self, tmp_path, monkeypatch
    ):
        import json
        import sqlite3
        from ocmonitor.utils.sqlite_utils import SQLiteProcessor

        v1_db = tmp_path / "v1_compaction.db"
        conn = sqlite3.connect(v1_db)
        conn.executescript(
            """
            CREATE TABLE project (
                id TEXT PRIMARY KEY,
                worktree TEXT,
                name TEXT
            );
            CREATE TABLE session (
                id TEXT PRIMARY KEY,
                project_id TEXT,
                parent_id TEXT,
                title TEXT,
                directory TEXT,
                time_created INTEGER,
                time_updated INTEGER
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
        conn.execute("INSERT INTO project VALUES (?, ?, ?)", ("p1", str(tmp_path), "p1"))
        conn.execute(
            "INSERT INTO session VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("ses_v1_comp", "p1", None, "V1 Comp", str(tmp_path), 1000, 9000),
        )
        conn.execute(
            "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
            (
                "m_a1",
                "ses_v1_comp",
                1000,
                2000,
                json.dumps(
                    {
                        "role": "assistant",
                        "agent": "build",
                        "providerID": "anthropic",
                        "modelID": "claude-sonnet-4-5",
                        "tokens": {"input": 50_000, "output": 200, "cache": {"read": 0, "write": 0}},
                        "time": {"created": 1000, "completed": 2000},
                    }
                ),
            ),
        )
        conn.execute(
            "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
            (
                "m_u_comp",
                "ses_v1_comp",
                3000,
                3000,
                json.dumps({"role": "user", "time": {"created": 3000}}),
            ),
        )
        conn.execute(
            "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
            (
                "prt_comp",
                "m_u_comp",
                "ses_v1_comp",
                3100,
                3100,
                json.dumps({"type": "compaction", "summary": "Compacted history"}),
            ),
        )
        # Note: input grows 50,000 -> 52,000 so token-shrink heuristic (-2000) cannot fire
        conn.execute(
            "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
            (
                "m_a2",
                "ses_v1_comp",
                4000,
                5000,
                json.dumps(
                    {
                        "role": "assistant",
                        "parentID": "m_u_comp",
                        "agent": "build",
                        "providerID": "anthropic",
                        "modelID": "claude-sonnet-4-5",
                        "tokens": {"input": 52_000, "output": 200, "cache": {"read": 0, "write": 0}},
                        "time": {"created": 4000, "completed": 5000},
                    }
                ),
            ),
        )
        conn.commit()
        conn.close()

        monkeypatch.setenv("OCMONITOR_DATABASE_FILE", str(v1_db))
        meta = SQLiteProcessor.get_workflow_metadata_by_id("ses_v1_comp", v1_db)
        assert meta is not None
        workflow = SQLiteProcessor.load_workflow_from_metadata(meta, v1_db)
        assert workflow is not None

        cold_monitor = LiveMonitor(pricing_data={}, init_from_db=False)
        assert cold_monitor._turn_user_cache == {}
        descriptors = cold_monitor._describe_recent_turns(workflow, limit=20)
        assert [d["miss_reason"] for d in descriptors] == ["compact", "cold"]

    def test_start_sqlite_workflow_monitoring_resize_clears_console_and_repaints(
        self, tmp_path, monkeypatch
    ):
        import io
        import json
        import sqlite3
        from rich.console import Console
        from ocmonitor.ui.theme import get_theme
        import ocmonitor.services.live_monitor as live_monitor_module

        db_path = tmp_path / "sqlite_live_resize.db"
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
            ("proj_r", str(tmp_path), "resize-proj", 1000, 2000),
        )
        conn.execute(
            "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("ses_sql_r", "proj_r", None, "s", str(tmp_path), "SQLite Resize", "2.3.0", None, None, "build", None, 1000, 2000),
        )
        conn.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "msg_sql_r1",
                "ses_sql_r",
                1,
                "assistant",
                1000,
                2000,
                json.dumps(
                    {
                        "agent": "build",
                        "model": {"providerID": "anthropic", "modelID": "claude-sonnet-4-5"},
                        "tokens": {"input": 500, "output": 100, "cache": {"read": 0, "write": 0}},
                        "time": {"created": 1000, "completed": 2000},
                        "content": [{"type": "text", "text": "Ready"}],
                    }
                ),
            ),
        )
        conn.commit()
        conn.close()

        monkeypatch.setenv("OCMONITOR_DATABASE_FILE", str(db_path))
        buf = io.StringIO()
        sql_console = Console(
            file=buf,
            theme=get_theme("dark"),
            force_terminal=True,
            width=140,
            height=30,
            _environ={"TERM": "xterm-256color"},
        )
        monitor = LiveMonitor(
            pricing_data={}, console=sql_console, init_from_db=False
        )
        updates = []
        captured_lives = []

        class _ConsoleBoundLive:
            def __init__(self, renderable=None, console=None, **kwargs):
                self.console = console
                self.kwargs = kwargs
                if renderable is not None:
                    updates.append(renderable)

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def update(self, renderable, **_kwargs):
                updates.append(renderable)

        def make_live(renderable=None, **kwargs):
            inst = _ConsoleBoundLive(renderable=renderable, **kwargs)
            captured_lives.append(inst)
            return inst

        monkeypatch.setattr(live_monitor_module, "Live", make_live)
        monkeypatch.setattr(monitor, "_enable_raw_input_mode", lambda: True)
        monkeypatch.setattr(monitor, "_disable_raw_input_mode", lambda: None)
        polls = iter(["resize", "q"])

        def poll_sql():
            step = next(polls)
            if step == "resize":
                sql_console._width = 100
                sql_console._height = 20
                return None
            return step

        monkeypatch.setattr(monitor, "_poll_live_switch_command", poll_sql)
        monitor.start_sqlite_workflow_monitoring(
            refresh_interval=60, interactive_switch=True
        )

        assert captured_lives[0].kwargs.get("vertical_overflow") == "crop"
        assert len(updates) == 2
        assert "\x1b[2J" in buf.getvalue()


class TestLiveMonitorManualRefreshAndFlickerPrevention:
    """Behavioral regression tests ensuring live monitor does not repaint during idle polls."""

    @staticmethod
    def _make_terminal_console():
        import io
        from rich.console import Console
        from ocmonitor.ui.theme import get_theme

        buf = io.StringIO()
        console = Console(
            file=buf,
            theme=get_theme("dark"),
            force_terminal=True,
            color_system="truecolor",
            legacy_windows=False,
            width=120,
            height=40,
            _environ={"TERM": "xterm-256color"},
        )
        return console, buf

    @staticmethod
    def _open_pty_stdin(monkeypatch):
        import contextlib
        import os
        import pty
        import sys
        import termios

        @contextlib.contextmanager
        def _manager():
            master_fd, slave_fd = pty.openpty()
            initial_termios = termios.tcgetattr(slave_fd)
            slave_stream = os.fdopen(slave_fd, "r", encoding="utf-8", closefd=False)
            monkeypatch.setattr(sys, "stdin", slave_stream)
            try:
                yield master_fd, slave_fd, initial_termios
            finally:
                try:
                    slave_stream.close()
                finally:
                    for fd in (slave_fd, master_fd):
                        try:
                            os.close(fd)
                        except OSError:
                            pass

        return _manager()

    @staticmethod
    def _assert_termios_lifecycle(slave_fd, initial_termios, active_lflag):
        import sys
        import termios

        flags = termios.ECHO | termios.ICANON
        assert (initial_termios[3] & flags) == flags
        assert active_lflag is not None
        assert (active_lflag & flags) == 0

        restored_termios = termios.tcgetattr(slave_fd)
        assert restored_termios[:3] == initial_termios[:3]
        assert restored_termios[4:] == initial_termios[4:]
        assert (restored_termios[3] & flags) == (initial_termios[3] & flags)
        pendin_mask = getattr(
            termios, "PENDIN", 0x20000000 if sys.platform == "darwin" else 0
        )
        assert (restored_termios[3] & ~pendin_mask) == (
            initial_termios[3] & ~pendin_mask
        )

    @staticmethod
    def _write_file_session(base_dir, session_id, title, tokens_input, created_ms, agent="build"):
        import json

        session_dir = base_dir / session_id
        session_dir.mkdir(parents=True, exist_ok=True)
        (session_dir / "msg_001.json").write_text(
            json.dumps(
                {
                    "role": "assistant",
                    "agent": agent,
                    "modelID": "claude-sonnet-4.5",
                    "providerID": "anthropic",
                    "tokens": {
                        "input": tokens_input,
                        "output": 25,
                        "cache": {"read": 10, "write": 5},
                    },
                    "time": {"created": created_ms, "completed": created_ms + 1000},
                    "path": {"cwd": f"/work/{title}"},
                }
            )
        )
        return session_dir

    @staticmethod
    def _write_sqlite_db(db_path):
        import json
        import sqlite3
        import time

        now_ms = int(time.time() * 1000)
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE project (id TEXT PRIMARY KEY, worktree TEXT, name TEXT)"
        )
        conn.execute(
            """
            CREATE TABLE session (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                parent_id TEXT,
                title TEXT,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE message (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL,
                data TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE part (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                message_id TEXT NOT NULL,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL,
                data TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO project (id, worktree, name) VALUES (?, ?, ?)",
            ("proj-1", "/work/proj-1", "proj-1"),
        )
        for idx, (sid, title, tokens_in) in enumerate(
            [("ses-alpha", "Alpha Session", 111), ("ses-beta", "Beta Session", 222)]
        ):
            ts = now_ms - idx * 5000
            conn.execute(
                "INSERT INTO session VALUES (?, ?, ?, ?, ?, ?)",
                (sid, "proj-1", None, title, ts, ts),
            )
            msg_id = f"msg-{sid}-1"
            conn.execute(
                "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
                (
                    msg_id,
                    sid,
                    ts,
                    ts + 1000,
                    json.dumps(
                        {
                            "role": "assistant",
                            "agent": "build",
                            "modelID": "claude-sonnet-4.5",
                            "tokens": {
                                "input": tokens_in,
                                "output": 50,
                                "cache": {"read": 10, "write": 0},
                            },
                            "time": {"created": ts, "completed": ts + 1000},
                            "path": {"cwd": "/work/proj-1"},
                        }
                    ),
                ),
            )
            conn.execute(
                "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
                (
                    f"part-{sid}-1",
                    sid,
                    msg_id,
                    ts,
                    ts + 1000,
                    json.dumps({"type": "text", "text": f"Summary for {title}"}),
                ),
            )
        conn.commit()
        conn.close()

    def test_file_live_monitoring_emits_no_terminal_erase_frames_while_idle_and_repaints_on_timer(
        self, tmp_path, monkeypatch
    ):
        import json
        import os
        import pytest
        import termios
        import time

        now_ms = int(time.time() * 1000)
        session_dir = self._write_file_session(tmp_path, "ses_1", "alpha", 100, now_ms)
        console, buf = self._make_terminal_console()
        monitor = LiveMonitor(
            pricing_data={},
            console=console,
            paths_config=PathsConfig(messages_dir=str(tmp_path)),
            init_from_db=False,
        )

        real_time = time.time
        clock_offset = 0.0
        monkeypatch.setattr(time, "time", lambda: real_time() + clock_offset)

        idle_check_pos = None
        idle_end_pos = None
        refresh_end_pos = None
        active_lflag = None
        sleeps = 0

        with self._open_pty_stdin(monkeypatch) as (master_fd, slave_fd, initial_termios):

            def fake_sleep(_seconds):
                nonlocal sleeps, idle_check_pos, idle_end_pos, refresh_end_pos, clock_offset, active_lflag
                sleeps += 1
                if sleeps == 1:
                    active_lflag = termios.tcgetattr(slave_fd)[3]
                    idle_check_pos = buf.tell()
                    return
                if sleeps < 5:
                    return
                if sleeps == 5:
                    idle_end_pos = buf.tell()
                    (session_dir / "msg_002.json").write_text(
                        json.dumps(
                            {
                                "role": "assistant",
                                "agent": "coder",
                                "modelID": "claude-sonnet-4.5",
                                "providerID": "anthropic",
                                "tokens": {
                                    "input": 4321,
                                    "output": 50,
                                    "cache": {"read": 0, "write": 0},
                                },
                                "time": {"created": now_ms + 2000, "completed": now_ms + 3000},
                                "path": {"cwd": "/work/alpha"},
                            }
                        )
                    )
                    clock_offset = 65.0
                    return
                refresh_end_pos = buf.tell()
                os.write(master_fd, b"q")

            monkeypatch.setattr(time, "sleep", fake_sleep)
            monitor.start_monitoring(str(tmp_path), refresh_interval=60, interactive_switch=True)

            self._assert_termios_lifecycle(slave_fd, initial_termios, active_lflag)

        with pytest.raises(OSError):
            os.fstat(master_fd)
        with pytest.raises(OSError):
            os.fstat(slave_fd)

        full_output = buf.getvalue()
        assert "ses_1" in full_output
        idle_slice = full_output[idle_check_pos:idle_end_pos]
        assert idle_slice == ""
        assert idle_slice.count("\x1b[2K") == 0
        refresh_slice = full_output[idle_end_pos:refresh_end_pos]
        assert "4,421" in refresh_slice

    def test_sqlite_live_monitoring_emits_no_terminal_erase_frames_while_idle_and_repaints_on_switch(
        self, tmp_path, monkeypatch
    ):
        import os
        import pytest
        import termios
        import time

        db_path = tmp_path / "opencode.db"
        self._write_sqlite_db(db_path)
        monkeypatch.setenv("OCMONITOR_DATABASE_FILE", str(db_path))

        console, buf = self._make_terminal_console()
        monitor = LiveMonitor(
            pricing_data={},
            console=console,
            paths_config=PathsConfig(database_file=str(db_path)),
            init_from_db=False,
        )

        idle_start_pos = None
        idle_end_pos = None
        switch_end_pos = None
        active_lflag = None
        sleeps = 0

        with self._open_pty_stdin(monkeypatch) as (master_fd, slave_fd, initial_termios):

            def fake_sleep(_seconds):
                nonlocal sleeps, idle_start_pos, idle_end_pos, switch_end_pos, active_lflag
                sleeps += 1
                if sleeps == 1:
                    active_lflag = termios.tcgetattr(slave_fd)[3]
                    idle_start_pos = buf.tell()
                    return
                if sleeps < 5:
                    return
                if sleeps == 5:
                    idle_end_pos = buf.tell()
                    os.write(master_fd, b"n")
                    return
                switch_end_pos = buf.tell()
                os.write(master_fd, b"q")

            monkeypatch.setattr(time, "sleep", fake_sleep)
            monitor.start_sqlite_workflow_monitoring(refresh_interval=60, interactive_switch=True)

            self._assert_termios_lifecycle(slave_fd, initial_termios, active_lflag)

        with pytest.raises(OSError):
            os.fstat(master_fd)
        with pytest.raises(OSError):
            os.fstat(slave_fd)

        full_output = buf.getvalue()
        assert "Alpha Session" in full_output
        idle_slice = full_output[idle_start_pos:idle_end_pos]
        assert idle_slice == ""
        assert idle_slice.count("\x1b[2K") == 0
        switch_slice = full_output[idle_end_pos:switch_end_pos]
        assert "Beta Session" in switch_slice

    def test_recent_turns_during_live_repaints_only_on_view_changes_not_idle_polls(
        self, tmp_path, monkeypatch
    ):
        import os
        import pytest
        import termios
        import time

        db_path = tmp_path / "opencode.db"
        self._write_sqlite_db(db_path)
        monkeypatch.setenv("OCMONITOR_DATABASE_FILE", str(db_path))

        console, buf = self._make_terminal_console()
        monitor = LiveMonitor(
            pricing_data={},
            console=console,
            paths_config=PathsConfig(database_file=str(db_path)),
            init_from_db=False,
        )

        before_turns_pos = None
        turn_idle_start = None
        turn_idle_end = None
        detail_end = None
        detail_return_end = None
        dashboard_restore_end = None
        active_lflag = None
        sleeps = 0

        with self._open_pty_stdin(monkeypatch) as (master_fd, slave_fd, initial_termios):

            def fake_sleep(_seconds):
                nonlocal sleeps, before_turns_pos, turn_idle_start, turn_idle_end
                nonlocal detail_end, detail_return_end, dashboard_restore_end, active_lflag
                sleeps += 1
                if sleeps == 1:
                    active_lflag = termios.tcgetattr(slave_fd)[3]
                    before_turns_pos = buf.tell()
                    os.write(master_fd, b"t")
                    return
                if sleeps == 2:
                    turn_idle_start = buf.tell()
                    return
                if sleeps < 6:
                    return
                if sleeps == 6:
                    turn_idle_end = buf.tell()
                    os.write(master_fd, b"1\n")
                    return
                if sleeps == 7:
                    # First byte '1' buffered on iteration 6; '\n' consumed on iteration 7
                    return
                if sleeps == 8:
                    detail_end = buf.tell()
                    os.write(master_fd, b"b")
                    return
                if sleeps == 9:
                    detail_return_end = buf.tell()
                    os.write(master_fd, b"q")
                    return
                dashboard_restore_end = buf.tell()
                os.write(master_fd, b"q")

            monkeypatch.setattr(time, "sleep", fake_sleep)
            monitor.start_sqlite_workflow_monitoring(refresh_interval=60, interactive_switch=True)

            self._assert_termios_lifecycle(slave_fd, initial_termios, active_lflag)

        with pytest.raises(OSError):
            os.fstat(master_fd)
        with pytest.raises(OSError):
            os.fstat(slave_fd)

        full_output = buf.getvalue()
        turns_entry_slice = full_output[before_turns_pos:turn_idle_start]
        assert "OpenCode Live Monitor" in turns_entry_slice
        assert "Recent Turns" in turns_entry_slice

        idle_slice = full_output[turn_idle_start:turn_idle_end]
        assert idle_slice == ""
        assert idle_slice.count("\x1b[2K") == 0

        detail_slice = full_output[turn_idle_end:detail_end]
        assert "Turn Details" in detail_slice
        assert "Summary for Alpha Session" in detail_slice

        detail_return_slice = full_output[detail_end:detail_return_end]
        assert "Recent Turns" in detail_return_slice
        assert "OpenCode Live Monitor" in detail_return_slice
        assert "Cache TTL" in detail_return_slice
        assert "Alpha Session" in detail_return_slice
        assert "Turn Details" not in detail_return_slice

        dashboard_restore_slice = full_output[detail_return_end:dashboard_restore_end]
        assert "Alpha Session" in dashboard_restore_slice
        assert "Controls" in dashboard_restore_slice
        assert "Recent Turns" not in dashboard_restore_slice

    def test_sqlite_timer_refresh_uses_alternate_screen_cursor_home_without_line_erase_blanking(
        self, tmp_path, monkeypatch
    ):
        import io
        import json
        import os
        import sqlite3
        import time
        from rich.console import Console
        from ocmonitor.ui.theme import get_theme

        non_tty = Console(file=io.StringIO(), theme=get_theme("dark"), force_terminal=False)
        assert LiveMonitor._use_alternate_screen(non_tty) is False

        db_path = tmp_path / "opencode.db"
        self._write_sqlite_db(db_path)
        monkeypatch.setenv("OCMONITOR_DATABASE_FILE", str(db_path))

        console, buf = self._make_terminal_console()
        assert LiveMonitor._use_alternate_screen(console) is True
        monitor = LiveMonitor(
            pricing_data={},
            console=console,
            paths_config=PathsConfig(database_file=str(db_path)),
            init_from_db=False,
        )

        real_time = time.time
        clock_offset = 0.0
        monkeypatch.setattr(time, "time", lambda: real_time() + clock_offset)

        before_timer_refresh = None
        after_timer_refresh = None
        sleeps = 0

        with self._open_pty_stdin(monkeypatch) as (master_fd, _slave_fd, _initial_termios):

            def fake_sleep(_seconds):
                nonlocal sleeps, clock_offset, before_timer_refresh, after_timer_refresh
                sleeps += 1
                if sleeps == 1:
                    before_timer_refresh = buf.tell()
                    conn = sqlite3.connect(db_path)
                    now_ms = int(real_time() * 1000) + 5_000
                    conn.execute(
                        "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
                        (
                            "msg-ses-alpha-2",
                            "ses-alpha",
                            now_ms,
                            now_ms + 500,
                            json.dumps(
                                {
                                    "role": "assistant",
                                    "agent": "build",
                                    "modelID": "claude-sonnet-4.5",
                                    "tokens": {
                                        "input": 7654,
                                        "output": 50,
                                        "cache": {"read": 0, "write": 0},
                                    },
                                    "time": {"created": now_ms, "completed": now_ms + 500},
                                    "path": {"cwd": "/work/proj-1"},
                                }
                            ),
                        ),
                    )
                    conn.commit()
                    conn.close()
                    clock_offset = 10.0
                    return
                after_timer_refresh = buf.tell()
                os.write(master_fd, b"q")

            monkeypatch.setattr(time, "sleep", fake_sleep)
            monitor.start_sqlite_workflow_monitoring(
                refresh_interval=5, interactive_switch=True
            )

        full_output = buf.getvalue()
        assert "\x1b[?1049h" in full_output[:before_timer_refresh]
        assert "\x1b[?1049l" in full_output[after_timer_refresh:]

        refresh_frame = full_output[before_timer_refresh:after_timer_refresh]
        assert "7,875" in refresh_frame
        assert "\x1b[H" in refresh_frame
        assert refresh_frame.count("\x1b[2K") == 0
        assert refresh_frame.count("\x1b[2J") == 0


class TestWorkflowPickerTableEnhancement:
    """Behavior tests for workflow picker columns, compact formatting, and fallbacks."""

    def test_picker_table_columns_compact_tokens_context_thresholds_and_currency(
        self, monkeypatch
    ):
        from io import StringIO
        from decimal import Decimal
        import time
        from rich.console import Console
        from ocmonitor.utils.currency import CurrencyConverter
        from ocmonitor.ui.theme import get_theme

        monkeypatch.delenv("COLUMNS", raising=False)
        buf = StringIO()
        console = Console(
            file=buf,
            theme=get_theme("dark"),
            force_terminal=False,
            color_system="truecolor",
            record=True,
        )

        converter = CurrencyConverter(code="EUR", symbol="€", rate=Decimal("2.0"))
        monitor = LiveMonitor(
            pricing_data={},
            console=console,
            currency_converter=converter,
            init_from_db=False,
        )

        now = time.time()
        descriptors = [
            {
                "workflow_id": "ses_e17c31cc9ffe1TU2umYbIiJOk5",
                "display_title": "[Dedicated pair] Build Picker",
                "project_name": "ocmonitor",
                "model_id": "anthropic/claude-sonnet-4.5",
                "session_count": 3,
                "sub_agent_count": 2,
                "interaction_count": 1205,
                "total_tokens": 142_350,
                "context_used": 85_000,
                "context_window": 200_000,
                "total_cost": Decimal("1.25"),
                "last_activity_ts": now - 300,
            },
            {
                "workflow_id": "ses_warning_boundary_50pct",
                "display_title": "Warning Session",
                "project_name": "app",
                "model_id": "gpt-5.4",
                "session_count": 1,
                "sub_agent_count": 0,
                "interaction_count": 0,
                "total_tokens": 12_500,
                "context_used": 64_000,
                "context_window": 128_000,
                "total_cost": Decimal("0.00"),
                "last_activity_ts": now - 45,
            },
            {
                "workflow_id": "ses_error_boundary_80pct",
                "display_title": "High Context Session",
                "project_name": "app",
                "model_id": "gemini-2.5-pro",
                "session_count": 2,
                "sub_agent_count": 1,
                "interaction_count": 8,
                "total_tokens": 1_400_000,
                "context_used": 800_000,
                "context_window": 1_000_000,
                "total_cost": Decimal("0.50"),
                "last_activity_ts": 0.0,
            },
            {
                "workflow_id": "ses_stub_unpopulated",
                "display_title": "Stub Row",
                "project_name": "app",
                "session_count": 1,
                "sub_agent_count": 0,
                "last_activity_ts": 0.0,
            },
        ]

        monitor._print_workflow_picker_table(descriptors, "Select Workflow")
        assert console._width is None

        plain = console.export_text(styles=False)
        header_lines = [line for line in plain.splitlines() if line.strip().startswith("┃")]
        assert len(header_lines) == 1
        headers = [col.strip() for col in header_lines[0].split("┃")[1:-1]]
        assert headers == [
            "#",
            "Session",
            "Project",
            "Model",
            "Workflow",
            "Interactions",
            "Tokens",
            "Context",
            "Cost",
            "Last Activity",
            "ID",
        ]

        data_rows = [
            [cell.strip() for cell in line.split("│")[1:-1]]
            for line in plain.splitlines()
            if line.strip().startswith("│")
        ]
        assert len(data_rows) == 4
        assert [row[3] for row in data_rows] == [
            "claude-sonnet-4.5",
            "gpt-5.4",
            "gemini-2.5-pro",
            "-",
        ]
        assert [row[4] for row in data_rows] == ["1+2 sub", "1 main", "1+1 sub", "1 main"]
        assert [row[5] for row in data_rows] == ["1,205", "0", "8", "-"]
        assert [row[6] for row in data_rows] == ["142k", "12.5k", "1.4M", "-"]
        assert [row[7] for row in data_rows] == [
            "85k/200k (42%)",
            "64k/128k (50%)",
            "800k/1M (80%)",
            "-",
        ]
        assert [row[8] for row in data_rows] == ["€2.50", "€0.00", "€1.00", "-"]
        assert [row[10] for row in data_rows] == [
            "ses_e17c31cc9ffe1TU2umYbIiJOk5",
            "ses_warning_boundary_50pct",
            "ses_error_boundary_80pct",
            "ses_stub_unpopulated",
        ]
        assert data_rows[0][1] == "[Dedicated pair] Build Picker"

        ansi_rendered = buf.getvalue()
        ref_buf = StringIO()
        ref_console = Console(
            file=ref_buf,
            theme=get_theme("dark"),
            force_terminal=False,
            color_system="truecolor",
        )
        for markup in (
            "[status.success]85k/200k (42%)[/status.success]",
            "[status.warning]64k/128k (50%)[/status.warning]",
            "[status.error]800k/1M (80%)[/status.error]",
        ):
            ref_buf.seek(0)
            ref_buf.truncate(0)
            ref_console.print(markup, end="", highlight=False)
            assert ref_buf.getvalue() in ansi_rendered

        # Respect Console(_environ={"COLUMNS": ...}) without widening to 200
        env_buf = StringIO()
        env_console = Console(
            file=env_buf,
            theme=get_theme("dark"),
            force_terminal=False,
            _environ={"COLUMNS": "95"},
        )
        env_monitor = LiveMonitor(
            pricing_data={}, console=env_console, init_from_db=False
        )
        env_monitor._print_workflow_picker_table(descriptors[:1], "Narrow Env")
        assert max(len(line) for line in env_buf.getvalue().splitlines()) <= 95

    @pytest.mark.parametrize(
        ("tokens", "expected"),
        [
            (0, "0"),
            (999, "999"),
            (1_000, "1k"),
            (1_020, "1.0k"),
            (12_500, "12.5k"),
            (99_960, "100k"),
            (142_300, "142k"),
            (200_000, "200k"),
            (999_600, "1M"),
            (1_000_000, "1M"),
            (1_048_576, "1.0M"),
            (1_400_000, "1.4M"),
        ],
    )
    def test_format_compact_tokens_boundaries(self, tokens, expected):
        assert LiveMonitor._format_compact_tokens(tokens) == expected

    def test_sqlite_and_file_descriptors_match_on_root_context_model_fallback_and_cost(
        self, tmp_path
    ):
        from decimal import Decimal
        import json
        import sqlite3
        import time
        from ocmonitor.config import ModelPricing

        pricing = {
            "github-copilot/claude-sonnet-4.5": ModelPricing(
                input=Decimal("3.0"),
                output=Decimal("15.0"),
                cacheWrite=Decimal("3.75"),
                cacheRead=Decimal("0.30"),
                contextWindow=200000,
                sessionQuota=Decimal("10.0"),
            ),
            "openai/gpt-5.4": ModelPricing(
                input=Decimal("2.0"),
                output=Decimal("10.0"),
                cacheWrite=Decimal("0.0"),
                cacheRead=Decimal("0.50"),
                contextWindow=128000,
                sessionQuota=Decimal("10.0"),
            ),
        }
        monitor = LiveMonitor(pricing_data=pricing, init_from_db=False)

        # File-mode workflow: main session at t=1000..2000, explore sub-agent at t=5000
        # Sub-agent runs AFTER main session with tiny 2k prompt; root context (85k/200k) must win!
        files_dir = tmp_path / "files"
        files_dir.mkdir()
        main_dir = files_dir / "ses_main"
        main_dir.mkdir()
        (main_dir / "inter_0001.json").write_text(
            json.dumps(
                {
                    "agent": "build",
                    "providerID": "github-copilot",
                    "modelID": "claude-sonnet-4.5",
                    # Non-write subtotal = 10k*3/1M + (500+200)*15/1M + 70k*0.30/1M = 0.03 + 0.0105 + 0.021 = 0.0615
                    # Copilot cache_write recovery adds 5k*3.75/1M = 0.01875 -> 0.08025
                    "cost": 0.0615,
                    "tokens": {
                        "input": 10000,
                        "output": 500,
                        "reasoning": 200,
                        "cache": {"read": 70000, "write": 5000},
                    },
                    "time": {"created": 1700000001000, "completed": 1700000002000},
                    "path": {"cwd": "/work/proj"},
                }
            )
        )
        sub_dir = files_dir / "ses_sub"
        sub_dir.mkdir()
        (sub_dir / "inter_0001.json").write_text(
            json.dumps(
                {
                    "agent": "explore",
                    "providerID": "openai",
                    "modelID": "gpt-5.4",
                    # Fallback token cost: 2k*2/1M + (300+100)*10/1M = 0.004 + 0.004 = 0.008
                    "tokens": {
                        "input": 2000,
                        "output": 300,
                        "reasoning": 100,
                        "cache": {"read": 0, "write": 0},
                    },
                    "time": {"created": 1700000005000, "completed": 1700000006000},
                    "path": {"cwd": "/work/proj"},
                }
            )
        )

        file_workflows = monitor._get_file_workflow_metadata(str(files_dir), limit=5)
        (file_desc,) = monitor._describe_file_workflows(file_workflows)

        # Matching SQLite v2 workflow + orphan workflow (root has no non-zero-token turns yet)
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
            """
        )
        now_ms = int(time.time() * 1000)
        conn.execute("INSERT INTO project VALUES ('p1', '/work/proj', 'proj')")
        conn.execute(
            "INSERT INTO session_v2 VALUES ('ses_main', 'p1', NULL, 'Main', '/work/proj', ?)",
            (now_ms - 10_000,),
        )
        conn.execute(
            "INSERT INTO session_v2 VALUES ('ses_sub', 'p1', 'ses_main', 'Sub', '/work/proj', ?)",
            (now_ms - 5_000,),
        )
        conn.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "m1",
                "ses_main",
                1,
                "assistant",
                now_ms - 9_000,
                now_ms - 8_000,
                (main_dir / "inter_0001.json").read_text(),
            ),
        )
        conn.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "m2",
                "ses_sub",
                1,
                "assistant",
                now_ms - 4_000,
                now_ms - 3_000,
                (sub_dir / "inter_0001.json").read_text(),
            ),
        )
        # Orphan workflow: parent has zero-token message, child has gpt-5.4 turn
        conn.execute(
            "INSERT INTO session_v2 VALUES ('ses_orphan_root', 'p1', NULL, 'Orphan Root', '/work/proj', ?)",
            (now_ms - 2_000,),
        )
        conn.execute(
            "INSERT INTO session_v2 VALUES ('ses_orphan_child', 'p1', 'ses_orphan_root', 'Orphan Child', '/work/proj', ?)",
            (now_ms - 1_000,),
        )
        conn.execute(
            "INSERT INTO session_message VALUES ('m3', 'ses_orphan_root', 1, 'assistant', ?, ?, ?)",
            (now_ms - 2_000, now_ms - 2_000, json.dumps({"tokens": {"input": 0, "output": 0}})),
        )
        conn.execute(
            "INSERT INTO session_message VALUES ('m4', 'ses_orphan_child', 1, 'assistant', ?, ?, ?)",
            (now_ms - 1_000, now_ms - 500, (sub_dir / "inter_0001.json").read_text()),
        )
        conn.commit()
        conn.close()

        sqlite_candidates = monitor._get_sqlite_workflow_metadata(db_path, True, 5)
        sqlite_descs = {
            d["workflow_id"]: d
            for d in monitor._describe_sqlite_workflows(
                sqlite_candidates, enrich_metrics=True, db_path=db_path
            )
        }

        sqlite_main = sqlite_descs["ses_main"]
        for desc in (file_desc, sqlite_main):
            assert desc["model_id"] == "claude-sonnet-4.5"
            assert desc["interaction_count"] == 2
            assert desc["total_tokens"] == 87_800
            assert desc["context_used"] == 85_000
            assert desc["context_window"] == 200_000
            assert desc["total_cost"] == Decimal("0.08825")

        orphan_desc = sqlite_descs["ses_orphan_root"]
        assert orphan_desc["model_id"] == "gpt-5.4"
        assert orphan_desc["interaction_count"] == 1
        assert orphan_desc["total_tokens"] == 2_300
        assert orphan_desc["context_used"] is None
        assert orphan_desc["total_cost"] == Decimal("0.008")

        # Hydrated SQLite orphan parity (both load_workflow_from_metadata and get_workflow_by_id)
        from ocmonitor.utils.sqlite_utils import SQLiteProcessor

        orphan_meta = next(
            c for c in sqlite_candidates if c["workflow_id"] == "ses_orphan_root"
        )
        hydrated_orphan_meta = SQLiteProcessor.load_workflow_from_metadata(
            orphan_meta, db_path
        )
        assert hydrated_orphan_meta is not None
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO session_v2 VALUES ('ses_missing_parent_sub', 'p1', 'ses_deleted_parent', 'Detached Sub', '/work/proj', ?)",
            (now_ms - 800,),
        )
        conn.execute(
            "INSERT INTO session_message VALUES ('m5', 'ses_missing_parent_sub', 1, 'assistant', ?, ?, ?)",
            (now_ms - 800, now_ms - 400, (sub_dir / "inter_0001.json").read_text()),
        )
        conn.commit()
        conn.close()
        hydrated_by_id_orphan = SQLiteProcessor.get_workflow_by_id(
            "ses_missing_parent_sub", db_path
        )
        assert hydrated_by_id_orphan is not None
        assert hydrated_by_id_orphan.get("is_orphan") is True

        # File-mode standalone orphan sub-agent parity (both metadata and hydrated)
        orphan_files_dir = tmp_path / "orphan_files"
        orphan_files_dir.mkdir()
        orphan_sub_dir = orphan_files_dir / "ses_file_orphan"
        orphan_sub_dir.mkdir()
        (orphan_sub_dir / "inter_0001.json").write_text(
            (sub_dir / "inter_0001.json").read_text()
        )
        file_orphan_meta = monitor._get_file_workflow_metadata(
            str(orphan_files_dir), limit=5
        )
        (file_orphan_meta_desc,) = monitor._describe_file_workflows(file_orphan_meta)
        file_orphan_hydrated = monitor._get_file_active_workflows(
            str(orphan_files_dir), allow_fallback=True, limit=5
        )
        (file_orphan_hydrated_desc,) = monitor._describe_file_workflows(
            file_orphan_hydrated
        )

        hydrated_sqlite_orphan_descs = monitor._describe_sqlite_workflows(
            [hydrated_orphan_meta, hydrated_by_id_orphan]
        )
        for cand_desc in (
            file_orphan_meta_desc,
            file_orphan_hydrated_desc,
            *hydrated_sqlite_orphan_descs,
        ):
            assert cand_desc["model_id"] == "gpt-5.4"
            assert cand_desc["interaction_count"] == 1
            assert cand_desc["total_tokens"] == 2_300
            assert cand_desc["context_used"] is None
            assert cand_desc["total_cost"] == Decimal("0.008")

    def test_hydrated_turn_tie_breaking_and_unknown_model_context_window_preservation(
        self, tmp_path
    ):
        from decimal import Decimal
        import json
        import os
        from ocmonitor.config import ModelPricing

        pricing = {
            "google/gemini-2.5-pro": ModelPricing(
                input=Decimal("1.25"),
                output=Decimal("10.0"),
                cacheWrite=Decimal("0.0"),
                cacheRead=Decimal("0.31"),
                contextWindow=1_000_000,
                sessionQuota=Decimal("10.0"),
            )
        }
        monitor = LiveMonitor(pricing_data=pricing, init_from_db=False)

        files_dir = tmp_path / "tie_files"
        files_dir.mkdir()
        ses_dir = files_dir / "ses_tie"
        ses_dir.mkdir()
        f1 = ses_dir / "inter_0001.json"
        f2 = ses_dir / "inter_0002.json"
        f3 = ses_dir / "inter_0003.json"

        # Turn 1 & Turn 2 have non-positive/equal timestamps; f2 has newer mtime and 1M-context model
        f1.write_text(
            json.dumps(
                {
                    "agent": "build",
                    "providerID": "anthropic",
                    "modelID": "claude-sonnet-4.5",
                    "tokens": {"input": 10000, "output": 100, "cache": {"read": 0, "write": 0}},
                    "time": {"created": 0, "completed": 0},
                    "path": {"cwd": "/work/tie"},
                }
            )
        )
        f2.write_text(
            json.dumps(
                {
                    "agent": "build",
                    "providerID": "google",
                    "modelID": "gemini-2.5-pro",
                    "tokens": {"input": 50000, "output": 200, "cache": {"read": 0, "write": 0}},
                    "time": {"created": 0, "completed": 0},
                    "path": {"cwd": "/work/tie"},
                }
            )
        )
        # Turn 3 is latest by mtime withcreated=0 and omits modelID ("unknown" model), e.g. keepalive-like turn
        f3.write_text(
            json.dumps(
                {
                    "agent": "keepalive",
                    "tokens": {"input": 0, "output": 0, "cache": {"read": 50000, "write": 0}},
                    "time": {"created": 0, "completed": 0},
                    "path": {"cwd": "/work/tie"},
                }
            )
        )
        os.utime(f1, (1_700_000_010, 1_700_000_010))
        os.utime(f2, (1_700_000_020, 1_700_000_020))
        os.utime(f3, (1_700_000_030, 1_700_000_030))

        meta_workflows = monitor._get_file_workflow_metadata(str(files_dir), limit=5)
        (meta_desc,) = monitor._describe_file_workflows(meta_workflows)
        hydrated_workflows = monitor._get_file_active_workflows(
            str(files_dir), allow_fallback=True, limit=5
        )
        (hydrated_desc,) = monitor._describe_file_workflows(hydrated_workflows)

        for desc in (meta_desc, hydrated_desc):
            assert desc["model_id"] == "gemini-2.5-pro"
            assert desc["context_used"] == 50_000
            assert desc["context_window"] == 1_000_000

    def test_line_mode_workflow_picker_refreshes_descriptors_on_r_and_selects_newly_discovered_session(
        self, tmp_path, monkeypatch
    ):
        from io import StringIO
        import json
        import sqlite3
        import time
        from rich.console import Console
        from ocmonitor.ui.theme import get_theme
        from ocmonitor.utils.sqlite_utils import SQLiteProcessor

        db_path = tmp_path / "picker_refresh.db"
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
            """
        )
        now_ms = int(time.time() * 1000)
        conn.execute("INSERT INTO project VALUES ('p1', '/work/app', 'app')")
        conn.execute(
            "INSERT INTO session_v2 VALUES ('ses_alpha', 'p1', NULL, 'Alpha Session', '/work/app', ?)",
            (now_ms - 10_000,),
        )
        conn.execute(
            "INSERT INTO session_message VALUES ('m_alpha', 'ses_alpha', 1, 'assistant', ?, ?, ?)",
            (
                now_ms - 9_000,
                now_ms - 8_000,
                json.dumps(
                    {
                        "agent": "build",
                        "model": {"providerID": "anthropic", "modelID": "claude-sonnet-4-5"},
                        "tokens": {"input": 4_000, "output": 200, "cache": {"read": 0, "write": 0}},
                        "time": {"created": now_ms - 9_000, "completed": now_ms - 8_000},
                    }
                ),
            ),
        )
        conn.commit()
        conn.close()

        monkeypatch.setattr(SQLiteProcessor, "find_database_path", lambda: db_path)
        buf = StringIO()
        console = Console(file=buf, theme=get_theme("dark"), force_terminal=False)
        monitor = LiveMonitor(pricing_data={}, console=console, init_from_db=False)

        step = 0

        def fake_input(_prompt):
            nonlocal step
            step += 1
            if step == 1:
                c2 = sqlite3.connect(db_path)
                c2.execute(
                    "INSERT INTO session_v2 VALUES ('ses_beta_new', 'p1', NULL, 'Beta Newly Created', '/work/app', ?)",
                    (now_ms - 1_000,),
                )
                c2.execute(
                    "INSERT INTO session_message VALUES ('m_beta', 'ses_beta_new', 1, 'assistant', ?, ?, ?)",
                    (
                        now_ms - 1_000,
                        now_ms - 500,
                        json.dumps(
                            {
                                "agent": "build",
                                "model": {"providerID": "openai", "modelID": "gpt-5.4"},
                                "tokens": {"input": 9_000, "output": 300, "cache": {"read": 0, "write": 0}},
                                "time": {"created": now_ms - 1_000, "completed": now_ms - 500},
                            }
                        ),
                    ),
                )
                c2.commit()
                c2.close()
                return "r"
            return "1"

        monkeypatch.setattr(console, "input", fake_input)

        selected = monitor.pick_sqlite_workflow(last=10)
        assert selected == "ses_beta_new"
        output = buf.getvalue()
        assert "Refreshed (2 workflows)." in output
        assert "Beta Newly Created" in output

    def test_interactive_workflow_picker_cursor_navigation_number_jump_exclude_filter_refresh_and_cancel(
        self,
    ):
        from io import StringIO
        import os
        from rich.console import Console
        from ocmonitor.ui.theme import get_theme

        # 1. Escape-sequence reader decodes CSI/SS3 arrows, PgUp/PgDn, Enter, Backspace, and bare Esc
        r_fd, w_fd = os.pipe()
        try:
            os.write(w_fd, b"\x1b[A")
            assert LiveMonitor._read_workflow_picker_key(r_fd, timeout=0.05) == "UP"
            os.write(w_fd, b"\x1bOB")
            assert LiveMonitor._read_workflow_picker_key(r_fd, timeout=0.05) == "DOWN"
            os.write(w_fd, b"\x1b[5~")
            assert LiveMonitor._read_workflow_picker_key(r_fd, timeout=0.05) == "PGUP"
            os.write(w_fd, b"\x1b[6~")
            assert LiveMonitor._read_workflow_picker_key(r_fd, timeout=0.05) == "PGDN"
            os.write(w_fd, b"\r\x7f\x1b")
            assert LiveMonitor._read_workflow_picker_key(r_fd, timeout=0.05) == "ENTER"
            assert (
                LiveMonitor._read_workflow_picker_key(r_fd, timeout=0.05)
                == "BACKSPACE"
            )
            assert LiveMonitor._read_workflow_picker_key(r_fd, timeout=0.05) == "ESC"
        finally:
            os.close(r_fd)
            os.close(w_fd)

        def _make_desc(wf_id: str, title: str, project: str = "app") -> dict:
            return {
                "workflow_id": wf_id,
                "display_title": title,
                "project_name": project,
                "model_id": "claude-sonnet-4.5",
                "session_count": 1,
                "sub_agent_count": 0,
                "interaction_count": 3,
                "total_tokens": 12_000,
                "context_used": 12_000,
                "context_window": 200_000,
                "last_activity_ts": 1_700_000_000.0,
            }

        base_descs = [
            _make_desc("wf-1", "First Session"),
            _make_desc("wf-2", "Second Session"),
            _make_desc("wf-scratch", "Scratch Experiment"),
        ]
        console = Console(
            file=StringIO(), theme=get_theme("dark"), width=180, height=16
        )
        monitor = LiveMonitor(pricing_data={}, console=console, init_from_db=False)

        # 2. DOWN + ENTER selects row 2; DOWN + k (UP) + ENTER selects row 1
        keys_down = iter(["DOWN", "ENTER"])
        assert (
            monitor._prompt_for_workflow_selection(
                base_descs, "Pick", key_reader=lambda: next(keys_down)
            )
            == "wf-2"
        )
        keys_up = iter(["DOWN", "k", "ENTER"])
        assert (
            monitor._prompt_for_workflow_selection(
                base_descs, "Pick", key_reader=lambda: next(keys_up)
            )
            == "wf-1"
        )

        # 3. active_workflow_id anchors cursor on wf-2; 'r' prepends wf-0-new while preserving anchor on wf-2;
        # pressing ENTER immediately selects wf-2, whereas 'r' + UP + UP + ENTER selects wf-0-new!
        refreshed_descs = [_make_desc("wf-0-new", "Brand New Session"), *base_descs]
        keys_anchor = iter(["r", "ENTER"])
        assert (
            monitor._prompt_for_workflow_selection(
                base_descs,
                "Pick",
                active_workflow_id="wf-2",
                refresh_descriptors=lambda: refreshed_descs,
                key_reader=lambda: next(keys_anchor),
            )
            == "wf-2"
        )
        keys_pick_new = iter(["r", "UP", "UP", "ENTER"])
        assert (
            monitor._prompt_for_workflow_selection(
                base_descs,
                "Pick",
                active_workflow_id="wf-2",
                refresh_descriptors=lambda: refreshed_descs,
                key_reader=lambda: next(keys_pick_new),
            )
            == "wf-0-new"
        )

        # 4. Multi-digit '1','2' + ENTER jumps to row 12 on a 15-row list with viewport windowing
        many_descs = [_make_desc(f"wf-{i:02d}", f"Session {i:02d}") for i in range(1, 16)]
        live_rec = MagicMock()
        live_rec.console = console
        keys_jump = iter(["END", "1", "2", "ENTER"])
        assert (
            monitor._prompt_for_workflow_selection(
                many_descs,
                "Pick Many",
                live=live_rec,
                key_reader=lambda: next(keys_jump),
            )
            == "wf-12"
        )
        # Viewport height=16 -> max_rows=7 -> END puts cursor on row 15/15 showing rows 9-15
        end_table = live_rec.update.call_args_list[1].args[0]
        assert "[row 15/15, showing 9-15]" in str(end_table.title)
        assert end_table.columns[0]._cells[-1] == "▸ 15"
        assert end_table.rows[-1].style == "reverse"

        # 5. '-scratch' + ENTER excludes matching session, and 'q' / 'ESC' cancels
        keys_filter = iter(
            ["-", "s", "c", "r", "a", "t", "c", "h", "ENTER", "END", "ENTER"]
        )
        assert (
            monitor._prompt_for_workflow_selection(
                base_descs, "Pick", key_reader=lambda: next(keys_filter)
            )
            == "wf-2"
        )
        keys_cancel = iter(["ESC"])
        assert (
            monitor._prompt_for_workflow_selection(
                base_descs, "Pick", key_reader=lambda: next(keys_cancel)
            )
            is None
        )

    def test_live_workflow_switcher_refreshes_via_r_and_switches_to_newly_created_sqlite_session(
        self, tmp_path, monkeypatch
    ):
        from io import StringIO
        import json
        import sqlite3
        import time
        from rich.console import Console
        from ocmonitor.config import PathsConfig
        from ocmonitor.ui.theme import get_theme
        from ocmonitor.utils.sqlite_utils import SQLiteProcessor
        import ocmonitor.services.live_monitor as live_monitor_module

        db_path = tmp_path / "live_switcher_refresh.db"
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
            """
        )
        now_ms = int(time.time() * 1000)
        conn.execute("INSERT INTO project VALUES ('p1', '/work/live', 'live-proj')")
        conn.execute(
            "INSERT INTO session_v2 VALUES ('ses_initial', 'p1', NULL, 'Initial Live Session', '/work/live', ?)",
            (now_ms - 10_000,),
        )
        conn.execute(
            "INSERT INTO session_message VALUES ('m_init', 'ses_initial', 1, 'assistant', ?, ?, ?)",
            (
                now_ms - 9_000,
                now_ms - 8_000,
                json.dumps(
                    {
                        "agent": "build",
                        "model": {"providerID": "anthropic", "modelID": "claude-sonnet-4-5"},
                        "tokens": {"input": 5_000, "output": 200, "cache": {"read": 0, "write": 0}},
                        "time": {"created": now_ms - 9_000, "completed": now_ms - 8_000},
                    }
                ),
            ),
        )
        conn.commit()
        conn.close()

        monkeypatch.setenv("OCMONITOR_DATABASE_FILE", str(db_path))
        monkeypatch.setattr(SQLiteProcessor, "find_database_path", lambda: db_path)

        buf = StringIO()
        console = Console(
            file=buf,
            theme=get_theme("dark"),
            force_terminal=True,
            width=160,
            height=35,
            _environ={"TERM": "xterm-256color"},
        )
        monitor = LiveMonitor(
            pricing_data={},
            paths_config=PathsConfig(database_file=str(db_path)),
            console=console,
            init_from_db=False,
        )

        rendered_frames = []

        class _RecordingLive:
            def __init__(self, renderable=None, console=None, **kwargs):
                self.console = console
                self.stop_calls = 0
                if renderable is not None:
                    self._record(renderable)

            def _record(self, renderable):
                s = StringIO()
                Console(file=s, theme=get_theme("dark"), width=160, height=35).print(
                    renderable
                )
                rendered_frames.append(s.getvalue())

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def update(self, renderable, **_k):
                self._record(renderable)

            def stop(self):
                self.stop_calls += 1

            def start(self, **_k):
                pass

        live_instances = []

        def _make_live(*args, **kwargs):
            inst = _RecordingLive(*args, **kwargs)
            live_instances.append(inst)
            return inst

        monkeypatch.setattr(live_monitor_module, "Live", _make_live)
        monkeypatch.setattr(
            "ocmonitor.services.live_monitor.sys.stdin.isatty", lambda: True
        )
        monkeypatch.setattr(monitor, "_enable_raw_input_mode", lambda: True)
        monkeypatch.setattr(monitor, "_disable_raw_input_mode", lambda: None)

        # Sequence: 'l' opens switcher -> insert ses_brand_new before 'r' -> 'r' refreshes -> 'UP' moves to row 1 -> 'ENTER' switches -> 'q' exits
        live_cmds = iter(["list", "quit"])
        monkeypatch.setattr(
            monitor, "_poll_live_switch_command", lambda: next(live_cmds)
        )

        orig_pick = monitor._pick_workflow_during_live
        inserted_new = False

        def _pick_with_live_keys(live_obj, descs, title, interactive_sw, **kwargs):
            def _key_seq():
                nonlocal inserted_new
                if not inserted_new:
                    inserted_new = True
                    c2 = sqlite3.connect(db_path)
                    c2.execute(
                        "INSERT INTO session_v2 VALUES ('ses_brand_new', 'p1', NULL, 'Brand New Live Session', '/work/live', ?)",
                        (now_ms - 500,),
                    )
                    c2.execute(
                        "INSERT INTO session_message VALUES ('m_new', 'ses_brand_new', 1, 'assistant', ?, ?, ?)",
                        (
                            now_ms - 500,
                            now_ms - 100,
                            json.dumps(
                                {
                                    "agent": "build",
                                    "model": {"providerID": "openai", "modelID": "gpt-5.4"},
                                    "tokens": {"input": 11_000, "output": 400, "cache": {"read": 0, "write": 0}},
                                    "time": {"created": now_ms - 500, "completed": now_ms - 100},
                                }
                            ),
                        ),
                    )
                    c2.commit()
                    c2.close()
                    return "r"
                return next(_rem_keys)

            _rem_keys = iter(["UP", "ENTER"])
            return orig_pick(
                live_obj,
                descs,
                title,
                interactive_sw,
                key_reader=_key_seq,
                **kwargs,
            )

        monkeypatch.setattr(monitor, "_pick_workflow_during_live", _pick_with_live_keys)

        monitor.start_sqlite_workflow_monitoring(
            refresh_interval=60, interactive_switch=True
        )

        assert len(live_instances) == 1
        # In-place TTY switcher never stops/restarts Live
        assert live_instances[0].stop_calls == 0
        # Initial frame showed Initial Live Session; switcher showed Brand New Live Session; final dashboard switched to Brand New Live Session
        assert "Initial Live Session" in rendered_frames[0]
        assert any(
            "Live Workflow Switcher" in f and "Brand New Live Session" in f
            for f in rendered_frames
        )
        assert "Brand New Live Session" in rendered_frames[-1]
        assert "gpt-5.4" in rendered_frames[-1]


class TestRecentTurnsOverviewPanel:
    """Behavior tests for the Session Overview header panel above Recent Turns."""

    @staticmethod
    def _render_panel(panel, width: int = 160, height: int = 30, color_system=None) -> str:
        import io
        from rich.console import Console
        from ocmonitor.ui.theme import get_theme

        buf = io.StringIO()
        console = Console(
            file=buf,
            theme=get_theme("dark"),
            width=width,
            height=height,
            force_terminal=color_system is not None,
            color_system=color_system,
        )
        console.print(panel)
        return buf.getvalue()

    def test_overview_panel_renders_metadata_grid_misses_and_kpi_rollup_across_workflow_shapes(
        self,
    ):
        from datetime import datetime
        from decimal import Decimal
        from pathlib import Path
        from ocmonitor.config import ModelPricing
        from ocmonitor.models.session import InteractionFile, SessionData, TimeData, TokenUsage
        from ocmonitor.models.workflow import SessionWorkflow

        pricing = {
            "anthropic/claude-sonnet-4-5": ModelPricing(
                input=Decimal("3.0"),
                output=Decimal("15.0"),
                cacheWrite=Decimal("3.75"),
                cacheRead=Decimal("0.30"),
                contextWindow=200_000,
                sessionQuota=Decimal("10.0"),
            )
        }
        monitor = LiveMonitor(pricing_data=pricing, init_from_db=False)
        long_workspace = "/Users/developer/workspaces/enterprise-monorepo/packages/ocmonitor-opencode-v2"
        long_title = (
            "Implement full Session Overview panel above Recent Turns with live Cache TTL "
            "and compact viewport scaling"
        )

        t1 = InteractionFile(
            file_path=Path("sqlite/ses_root_abcdef123456/m1"),
            session_id="ses_root_abcdef123456",
            provider_id="anthropic",
            model_id="claude-sonnet-4-5",
            agent="build",
            project_path=long_workspace,
            tokens=TokenUsage(
                input=50_000, output=2_000, cache_read=0, cache_write=100_000, reasoning=500
            ),
            time_data=TimeData(created=1_000_000, completed=1_005_000),
            raw_data={},
        )
        t2 = InteractionFile(
            file_path=Path("sqlite/ses_root_abcdef123456/m2"),
            session_id="ses_root_abcdef123456",
            provider_id="anthropic",
            model_id="claude-sonnet-4-5",
            agent="build",
            project_path=long_workspace,
            tokens=TokenUsage(
                input=19_900,
                output=62_500,
                cache_read=210_000,
                cache_write=20_000,
                reasoning=1_500,
            ),
            time_data=TimeData(created=1_060_000, completed=1_065_000),
            raw_data={"cost": 1.25},
        )
        t3_ka = InteractionFile(
            file_path=Path("sqlite/ses_root_abcdef123456/m2#keepalive:1"),
            session_id="ses_root_abcdef123456",
            provider_id="anthropic",
            model_id="claude-haiku-4-5",
            agent="keepalive",
            project_path=long_workspace,
            tokens=TokenUsage(
                input=100, output=1, cache_read=249_900, cache_write=0, reasoning=0
            ),
            time_data=TimeData(created=1_090_000, completed=1_091_000),
            raw_data={"cost": 0.08},
        )
        t4_sub = InteractionFile(
            file_path=Path("sqlite/ses_sub_active/m1"),
            session_id="ses_sub_active",
            provider_id="anthropic",
            model_id="claude-sonnet-4-5",
            agent="explore",
            project_path=long_workspace,
            tokens=TokenUsage(
                input=10_000, output=1_000, cache_read=40_000, cache_write=5_000, reasoning=200
            ),
            time_data=TimeData(created=1_050_000, completed=1_055_000),
            raw_data={"cost": 0.11},
        )

        main_session = SessionData(
            session_id="ses_root_abcdef123456",
            session_title=long_title,
            files=[t1, t2, t3_ka],
        )
        sub_active = SessionData(
            session_id="ses_sub_active",
            parent_id="ses_root_abcdef123456",
            is_sub_agent=True,
            files=[t4_sub],
        )
        sub_idle = SessionData(
            session_id="ses_sub_idle",
            parent_id="ses_root_abcdef123456",
            is_sub_agent=True,
            files=[],
        )

        obj_workflow = SessionWorkflow(
            workflow_id="ses_root_abcdef123456",
            main_session=main_session,
            sub_agent_sessions=[sub_active, sub_idle],
        )
        dict_workflow = {
            "workflow_id": "ses_root_abcdef123456",
            "main_session": main_session,
            "sub_agents": [sub_active, sub_idle],
            "all_sessions": [main_session, sub_active, sub_idle],
            "project_name": "ocmonitor-opencode-v2",
            "display_title": main_session.display_title,
            "session_count": 3,
            "sub_agent_count": 2,
            "has_sub_agents": True,
        }

        ref_ts = 1_151.0
        expected_clock = datetime.fromtimestamp(ref_ts).strftime("%H:%M:%S")

        for wf in (obj_workflow, dict_workflow):
            descriptors = monitor._describe_recent_turns(wf)
            panel = monitor._build_recent_turns_overview_panel(
                wf,
                descriptors,
                completed_turn_counts=None,
                console_width=200,
                console_height=30,
                now_ts=ref_ts,
            )
            assert panel.title == f"OpenCode Live Monitor  •  updated {expected_clock}"
            assert panel.border_style == "dashboard.border"

            rendered = self._render_panel(panel, width=200, height=30)
            assert "ses_root_abc (ocmonitor-opencode-v2)" in rendered
            # Latest non-sidecar turn is t4_sub / t2 (claude-sonnet-4-5), not t3_ka (claude-haiku-4-5)
            assert "anthropic/claude-sonnet-4-5" in rendered
            assert "claude-haiku-4-5" not in rendered
            assert "…" + long_workspace[-55:] in rendered
            assert "1 active / 2 total" in rendered
            assert long_title[:79].rstrip() + "…" in rendered
            assert "3 interactions" in rendered
            assert "1 / 4 turns" in rendered

            # Full-width KPI headers & exact rollup values
            for header in (
                "Calls",
                "Uncached In",
                "Cache Read",
                "Cache Write",
                "Cache %",
                "Output",
                "Reasoning",
                "Total Tokens",
                "Latest / Peak Ctx",
                "Est. Cost",
            ):
                assert header in rendered
            assert "80,000" in rendered
            assert "499,900" in rendered
            assert "125,000" in rendered
            assert "70.9%" in rendered
            assert "65,501" in rendered
            assert "2,200" in rendered
            assert "770,401" in rendered
            assert "249.9k / 312.4k" in rendered
            assert "$2.00" in rendered

        # Narrow width (<135 compacts model; <140 compacts KPI headers & token numbers) + partial/excess misses
        # t1 (descriptors[3]) is already a cold full miss; mark descriptors[0] as a 2nd full miss and descriptors[2] as partial
        descriptors = monitor._describe_recent_turns(dict_workflow)
        descriptors[0]["is_cache_miss"] = True
        descriptors[1]["is_cache_miss"] = False
        descriptors[2]["is_cache_miss"] = False
        descriptors[2]["is_partial_miss"] = True
        descriptors[2]["miss_excess_cost"] = Decimal("0.42")

        compact_panel = monitor._build_recent_turns_overview_panel(
            dict_workflow,
            descriptors,
            completed_turn_counts={"build": 5, "explore": 2},
            console_width=125,
            console_height=26,
            now_ts=ref_ts,
        )
        compact_rendered = self._render_panel(compact_panel, width=125, height=26)
        assert "claude-sonnet-4-5" in compact_rendered
        assert "anthropic/claude-sonnet-4-5" not in compact_rendered
        assert "build: 5," in compact_rendered
        assert "explore: 2" in compact_rendered
        assert "2 full, 1 partial / 4 turns (+$0.42)" in compact_rendered
        for compact_hdr in ("Calls", "In", "C.Read", "C.Write", "Cache%", "Out", "Think", "Total", "Ctx", "Cost"):
            assert compact_hdr in compact_rendered
        assert "80.0k" in compact_rendered
        assert "499.9k" in compact_rendered
        assert "125.0k" in compact_rendered
        assert "65.5k" in compact_rendered
        assert "770.4k" in compact_rendered

    def test_overview_panel_cache_ttl_warm_expiring_cold_and_keepalive_states(self):
        from pathlib import Path
        from ocmonitor.models.session import InteractionFile, SessionData, TimeData, TokenUsage

        monitor = LiveMonitor(pricing_data={}, init_from_db=False)

        # 1. Empty root session -> no turns yet
        empty_wf = {"main_session": SessionData(session_id="ses_empty", files=[]), "all_sessions": []}
        p_empty = monitor._build_recent_turns_overview_panel(empty_wf, [], now_ts=2_000.0)
        assert "— (no turns yet)" in self._render_panel(p_empty)

        asst_turn = InteractionFile(
            file_path=Path("sqlite/ses_ttl/m1"),
            session_id="ses_ttl",
            provider_id="anthropic",
            model_id="claude-sonnet-4-5",
            agent="build",
            tokens=TokenUsage(input=1_000, output=100, cache_read=50_000, cache_write=0),
            time_data=TimeData(created=1_000_000, completed=1_000_000),
        )
        wf = {
            "workflow_id": "ses_ttl",
            "main_session": SessionData(session_id="ses_ttl", files=[asst_turn]),
            "all_sessions": [SessionData(session_id="ses_ttl", files=[asst_turn])],
        }
        descs = monitor._describe_recent_turns(wf)

        # 2. WARM (300s TTL, idle 60s -> rem_s = 240 > 45)
        p_warm = monitor._build_recent_turns_overview_panel(wf, descs, now_ts=1_060.0)
        txt_warm = self._render_panel(p_warm)
        assert "WARM · idle 1m 00s · ~4m 00s left (~5m TTL)" in txt_warm
        assert "[keepalive]" not in txt_warm

        # 3. EXPIRING exact boundary (idle 255s -> rem_s = 45)
        p_exp = monitor._build_recent_turns_overview_panel(wf, descs, now_ts=1_255.0)
        txt_exp = self._render_panel(p_exp)
        assert "EXPIRING · idle 4m 15s · ~45s left (~5m TTL)" in txt_exp

        # 4. COLD exact boundary & beyond (idle 300s -> rem_s = 0)
        p_cold = monitor._build_recent_turns_overview_panel(wf, descs, now_ts=1_300.0)
        txt_cold = self._render_panel(p_cold)
        assert "COLD · idle 5m 00s (expired >~5m TTL)" in txt_cold

        # 5. Lapsed keepalive (cache_read == 0) does NOT falsely warm an expired session
        cold_ka = InteractionFile(
            file_path=Path("sqlite/ses_ttl/m1#keepalive:1"),
            session_id="ses_ttl",
            provider_id="anthropic",
            model_id="claude-sonnet-4-5",
            agent="keepalive",
            tokens=TokenUsage(input=51_000, output=1, cache_read=0, cache_write=0),
            time_data=TimeData(created=1_280_000, completed=1_280_000),
        )
        wf_cold_ka = {
            "workflow_id": "ses_ttl",
            "main_session": SessionData(session_id="ses_ttl", files=[asst_turn, cold_ka]),
            "all_sessions": [SessionData(session_id="ses_ttl", files=[asst_turn, cold_ka])],
        }
        p_lapsed = monitor._build_recent_turns_overview_panel(
            wf_cold_ka, monitor._describe_recent_turns(wf_cold_ka), now_ts=1_310.0
        )
        assert "COLD · idle 5m 10s (expired >~5m TTL)" in self._render_panel(p_lapsed)

        # 6. Warm keepalive (cache_read > 0) newer than assistant turn resets TTL and tags [keepalive]
        warm_ka = InteractionFile(
            file_path=Path("sqlite/ses_ttl/m1#keepalive:2"),
            session_id="ses_ttl",
            provider_id="anthropic",
            model_id="claude-sonnet-4-5",
            agent="keepalive",
            tokens=TokenUsage(input=10, output=1, cache_read=51_000, cache_write=0),
            time_data=TimeData(created=1_290_000, completed=1_290_000),
        )
        wf_warm_ka = {
            "workflow_id": "ses_ttl",
            "main_session": SessionData(session_id="ses_ttl", files=[asst_turn, warm_ka]),
            "all_sessions": [SessionData(session_id="ses_ttl", files=[asst_turn, warm_ka])],
        }
        p_ka = monitor._build_recent_turns_overview_panel(
            wf_warm_ka, monitor._describe_recent_turns(wf_warm_ka), now_ts=1_320.0
        )
        txt_ka = self._render_panel(p_ka)
        assert "WARM · idle 30s · ~4m 30s left (~5m TTL) [keepalive]" in txt_ka

    def test_overview_panel_escapes_rich_markup_and_renders_in_prompt_selection(
        self, tmp_path
    ):
        import io
        from pathlib import Path
        from unittest.mock import MagicMock
        from rich.console import Console
        from ocmonitor.models.session import InteractionFile, SessionData, TimeData, TokenUsage
        from ocmonitor.ui.theme import get_theme

        turn = InteractionFile(
            file_path=Path(tmp_path / "turn.json"),
            session_id="ses_markup",
            provider_id="anthropic",
            model_id="claude-sonnet-4-5",
            agent="[bold red]agent_x[/bold red]",
            project_path="/work/[red]proj_dir[/red]",
            tokens=TokenUsage(input=1_000, output=100, cache_read=4_000, cache_write=0),
            time_data=TimeData(created=1_000_000, completed=1_001_000),
        )
        main_session = SessionData(
            session_id="ses_markup",
            session_title="[bold red]Injected Title[/bold red] [tag]",
            files=[turn],
        )
        workflow = {
            "workflow_id": "ses_markup",
            "main_session": main_session,
            "all_sessions": [main_session],
            "project_name": "[bold red]proj[/bold red]",
        }

        buf = io.StringIO()
        console = Console(
            file=buf,
            theme=get_theme("dark"),
            force_terminal=True,
            color_system="standard",
            width=160,
            height=28,
        )
        monitor = LiveMonitor(pricing_data={}, console=console, init_from_db=False)
        descs = monitor._describe_recent_turns(workflow)
        panel = monitor._build_recent_turns_overview_panel(
            workflow,
            descs,
            completed_turn_counts={"[bold red]agent_x[/bold red]": 3},
            console_width=160,
            console_height=28,
            now_ts=1_010.0,
        )
        console.print(panel)
        ansi_out = buf.getvalue()
        plain_console = Console(file=io.StringIO(), theme=get_theme("dark"), width=200, height=28)
        plain_console.print(panel)
        plain_out = plain_console.file.getvalue()

        assert "[bold red]Injected Title[/bold red] [tag]" in plain_out
        assert "ses_markup ([bold red]proj[/bold red])" in plain_out
        assert "[bold red]agent_x[/bold red]: 3" in plain_out
        # Zero misses + warm TTL means no red style should appear anywhere even with [bold red] in literals
        assert "\x1b[31m" not in ansi_out
        assert "\x1b[1;31m" not in ansi_out

        # Also verify _prompt_for_recent_turn_selection renders overview panel above picker table
        prompt_buf = io.StringIO()
        prompt_console = Console(
            file=prompt_buf, theme=get_theme("dark"), width=150, height=30
        )
        prompt_monitor = LiveMonitor(
            pricing_data={}, console=prompt_console, init_from_db=False
        )
        prompt_monitor.console.input = MagicMock(return_value="1")
        selected = prompt_monitor._prompt_for_recent_turn_selection(
            workflow, "Recent Turns"
        )
        assert selected is turn
        prompt_rendered = prompt_buf.getvalue()
        assert prompt_rendered.index("OpenCode Live Monitor") < prompt_rendered.index(
            "Recent Turns"
        )

