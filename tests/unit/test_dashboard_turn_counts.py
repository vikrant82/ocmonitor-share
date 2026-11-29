"""Completed stored prompt counts stay separate from interaction counts."""

from io import StringIO
from pathlib import Path
from typing import Optional

import pytest
from rich.console import Console

from ocmonitor.models.session import InteractionFile, SessionData, TokenUsage
from ocmonitor.models.tool_usage import ModelToolUsage, ToolUsageStats
from ocmonitor.models.workflow import SessionWorkflow
from ocmonitor.ui.dashboard import DashboardUI
from ocmonitor.ui.theme import get_theme


def _session(agent: Optional[str] = "build"):
    return SessionData(
        session_id="main",
        session_title="Prompt counts",
        files=[InteractionFile(
            file_path=Path(f"/nonexistent/{index}.json"),
            session_id="main", model_id="model-a", agent=agent,
            tokens=TokenUsage(input=10, output=5), raw_data={"cost": 0.25},
        ) for index in range(3)],
    )


def _render(renderable, width=220, height=60):
    output = StringIO()
    Console(file=output, width=width, height=height, theme=get_theme(), color_system=None).print(renderable)
    return output.getvalue()


@pytest.mark.parametrize("workflow", [False, True])
@pytest.mark.parametrize("counts, expected", [
    (None, "N/A"), ({}, "0"), ({"other": 12}, "0"), ({"build": 12}, "12"),
])
def test_model_rows_use_validated_counts_not_interactions(workflow, counts, expected):
    session = _session()
    ui = DashboardUI()
    if workflow:
        panel = ui.create_workflow_model_panel(
            SessionWorkflow(workflow_id="main", main_session=session), {},
            completed_turn_counts=counts,
        )
    else:
        panel = ui.create_model_panel(session, {}, completed_turn_counts=counts)

    text = _render(panel)

    assert f"Completed prompts: {expected} | Cache Hit: 0.0%" in text
    assert text.count("Completed prompts:") == 1
    assert "Tokens: 45 tok" in text
    assert "Cost: $0.75" in text
    if workflow:
        assert "Interactions: 3" in text


@pytest.mark.parametrize("counts, expected", [
    (None, "N/A"), ({}, "0"), ({"other": 12}, "0"), ({"main": 7}, "7"),
])
def test_grid_missing_agent_uses_main_counts_without_tool_activity(counts, expected):
    session = _session(agent=None)
    text = _render(DashboardUI().create_dashboard_layout(
        session, None, {},
        tool_stats_by_model=[ModelToolUsage(model_name="model-a"), ModelToolUsage(model_name="model-b")],
        completed_turn_counts=counts,
    ))

    assert text.count(f"Completed prompts: {expected} | Cache Hit: 0.0%") == 2
    assert text.count("No tool activity") == 2
    assert "Tokens: 45 total" in text
    assert "Cost $0.75" in text


@pytest.mark.parametrize("workflow", [False, True])
def test_counts_without_model_data_do_not_invent_agent_sections(workflow):
    session = SessionData(session_id="main", files=[])
    ui = DashboardUI()
    if workflow:
        panel = ui.create_workflow_model_panel(
            SessionWorkflow(workflow_id="main", main_session=session), {},
            completed_turn_counts={"build": 12},
        )
    else:
        panel = ui.create_model_panel(session, {}, completed_turn_counts={"build": 12})

    text = _render(panel)

    assert "No model data available" in text
    assert "Completed prompts:" not in text
    assert "build" not in text
    assert "Completed stored prompts by agent:" not in text


@pytest.mark.parametrize("grid", [False, True])
def test_dashboard_renders_agent_markup_as_literal_text(grid):
    agent = "[red]injected[/red]"
    session = _session(agent)
    model_stats = [ModelToolUsage(model_name="model-a", agent_name=agent),
                   ModelToolUsage(model_name="model-b", agent_name=agent)] if grid else []
    text = _render(DashboardUI().create_dashboard_layout(
        session, None, {}, tool_stats_by_model=model_stats,
        completed_turn_counts={agent: 7},
    ))

    assert agent in text
    assert "Completed prompts: 7 | Cache Hit: 0.0%" in text
    assert "\x1b[31m" not in text


def test_dashboard_shows_approximate_agent_counts_and_separate_workflow_total():
    main = _session("build")
    child = _session("explore").model_copy(update={"session_id": "child"})
    workflow = SessionWorkflow(
        workflow_id="main", main_session=main, sub_agent_sessions=[child]
    )

    text = _render(DashboardUI().create_dashboard_layout(
        main,
        None,
        {},
        workflow=workflow,
        completed_turn_counts={"build": 3, "explore": 4},
        input_counts={
            "by_agent": {"build": 17, "explore": 29},
            "unattributed": 9,
            "total": 55,
        },
    ))

    assert "Completed prompts: 3 | Cache Hit: 0.0% | Inputs (approx): 17" in text
    assert "Completed prompts: 4 | Cache Hit: 0.0% | Inputs (approx): 29" in text
    assert "Workflow inputs (approx): 55 total" in text
    assert "Unattributed: 9" in text


@pytest.mark.parametrize(
    "input_counts, expected_agent, expected_total, expected_unattributed",
    [
        ({"by_agent": {}, "unattributed": 0, "total": 0}, "0", "0", "0"),
        (None, "N/A", "N/A", "N/A"),
    ],
)
def test_dashboard_shows_zero_and_unavailable_approximate_input_counts(
    input_counts, expected_agent, expected_total, expected_unattributed
):
    session = _session("build")
    text = _render(DashboardUI().create_dashboard_layout(
        session,
        None,
        {},
        completed_turn_counts={"build": 6},
        input_counts=input_counts,
    ))

    assert f"Completed prompts: 6 | Cache Hit: 0.0% | Inputs (approx): {expected_agent}" in text
    assert f"Workflow inputs (approx): {expected_total} total" in text
    assert f"Unattributed: {expected_unattributed}" in text


@pytest.mark.parametrize("grid", [False, True])
def test_full_dashboard_summarizes_counted_agents_without_model_or_tool_cards(grid):
    main = _session("build")
    explore = _session("explore").model_copy(update={"session_id": "explore"})
    pending = SessionData(session_id="pending", files=[])
    workflow = SessionWorkflow(
        workflow_id="main", main_session=main,
        sub_agent_sessions=[explore, pending],
    )
    tool_rows = (
        [
            ModelToolUsage(model_name="model-a", agent_name="build"),
            ModelToolUsage(model_name="model-b", agent_name="build"),
        ]
        if grid else []
    )

    text = _render(DashboardUI().create_dashboard_layout(
        main, None, {}, workflow=workflow, tool_stats_by_model=tool_rows,
        input_counts={
            "by_agent": {"build": 17, "explore": 43, "pending": 61},
            "unattributed": 25,
            "total": 146,
        },
    ))

    assert "Workflow inputs (approx)" in text
    assert "build: 17" in text
    assert "explore: 43" in text
    assert "pending: 61" in text
    assert "146 total" in text
    assert "Unattributed: 25" in text


@pytest.mark.parametrize("width,height", [(80, 24), (100, 24), (80, 60), (100, 60)])
def test_full_dashboard_keeps_workflow_input_summary_visible_at_terminal_sizes(
    width, height,
):
    main = _session("build").model_copy(update={
        "files": [InteractionFile(
            file_path=Path("/nonexistent/recent.json"),
            session_id="main", model_id="model-a", agent="build",
            tokens=TokenUsage(input=98_765_432, output=12_345_678),
            raw_data={"cost": 0.25},
        )],
    })
    child = _session("explore").model_copy(update={
        "session_id": "child",
        "files": [InteractionFile(
            file_path=Path("/nonexistent/child.json"),
            session_id="child", model_id="model-a", agent="explore",
            tokens=TokenUsage(input=87_654_321, output=23_456_789),
            raw_data={"cost": 0.25},
        )],
    })
    workflow = SessionWorkflow(
        workflow_id="main", main_session=main, sub_agent_sessions=[child]
    )
    recent = InteractionFile(
        file_path=Path("/nonexistent/recent.json"),
        session_id="main", model_id="model-a", agent="build",
        tokens=TokenUsage(input=98_765_432, output=12_345_678),
        raw_data={"cost": 0.25},
    )

    text = _render(DashboardUI().create_dashboard_layout(
        main, recent, {}, workflow=workflow,
        input_counts={
            "by_agent": {"build": 123_456_789, "explore": 234_567_890},
            "unattributed": 9_876_543,
            "total": 368_901_222,
        },
    ), width=width, height=height)

    assert "Recent Interaction" in text
    assert "Workflow inputs (approx)" in text
    assert "build: 123,456,789" in text
    assert "explore: 234,567,890" in text
    assert "368,901,222 total" in text
    assert "Unattributed: 9,876,543" in text
