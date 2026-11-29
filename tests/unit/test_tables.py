from decimal import Decimal
from unittest.mock import MagicMock

from ocmonitor.utils.file_utils import FileProcessor
from ocmonitor.ui.tables import TableFormatter


def test_live_dashboard_parent_row_uses_session_total_tokens():
    """Parent row totals include main session and all sub-agent values."""
    formatter = TableFormatter()

    parent = MagicMock()
    parent.display_title = "Parent Session"
    parent.duration_percentage = 20.0
    parent.total_tokens.total = 150
    parent.calculate_total_cost.return_value = Decimal("1.00")

    sub_agent_a = MagicMock()
    sub_agent_a.display_title = "Sub A"
    sub_agent_a.total_tokens.total = 300
    sub_agent_a.calculate_total_cost.return_value = Decimal("2.00")

    sub_agent_b = MagicMock()
    sub_agent_b.display_title = "Sub B"
    sub_agent_b.total_tokens.total = 50
    sub_agent_b.calculate_total_cost.return_value = Decimal("0.50")

    hierarchy = {
        "root_sessions": [
            {
                "session": parent,
                "sub_agents": [sub_agent_a, sub_agent_b],
            }
        ]
    }

    table = formatter.create_live_dashboard_table(hierarchy, pricing_data={})

    # Token column (index 1) should show parent + all sub-agent tokens.
    assert table.columns[1]._cells[0] == "500"
    # Cost column (index 2) should show parent + all sub-agent cost.
    assert str(table.columns[2]._cells[0]) == "$3.50"


def test_live_dashboard_parent_row_with_no_sub_agents():
    """Parent row totals fall back to main session when no sub-agents exist."""
    formatter = TableFormatter()

    parent = MagicMock()
    parent.display_title = "Solo Parent"
    parent.duration_percentage = 20.0
    parent.total_tokens.total = 150
    parent.calculate_total_cost.return_value = Decimal("1.00")

    hierarchy = {
        "root_sessions": [
            {
                "session": parent,
                "sub_agents": [],
            }
        ]
    }

    table = formatter.create_live_dashboard_table(hierarchy, pricing_data={})

    assert table.columns[1]._cells[0] == "150"
    assert str(table.columns[2]._cells[0]) == "$1.00"


def test_live_dashboard_parent_row_with_null_sub_agents():
    """Parent row handles null sub-agent lists without changing totals."""
    formatter = TableFormatter()

    parent = MagicMock()
    parent.display_title = "Null Sub Parent"
    parent.duration_percentage = 20.0
    parent.total_tokens.total = 200
    parent.calculate_total_cost.return_value = Decimal("2.50")

    hierarchy = {
        "root_sessions": [
            {
                "session": parent,
                "sub_agents": None,
            }
        ]
    }

    table = formatter.create_live_dashboard_table(hierarchy, pricing_data={})

    assert table.columns[1]._cells[0] == "200"
    assert str(table.columns[2]._cells[0]) == "$2.50"


class TestCompactModelsDisplay:
    """Tests for TableFormatter._compact_models_display determinism and formatting."""

    def _fmt(self, models, max_groups=3):
        """Format compact model list using TableFormatter helper."""
        return TableFormatter._compact_models_display(models, max_groups=max_groups)

    def test_single_provider_single_model(self):
        """Single provider-qualified model renders unchanged."""
        assert self._fmt(["github-copilot/claude-sonnet-4.5"]) == "github-copilot/claude-sonnet-4.5"

    def test_single_bare_model(self):
        """Single bare model renders unchanged."""
        assert self._fmt(["unknown-model"]) == "unknown-model"

    def test_multi_model_same_provider(self):
        """Multiple models from one provider render in grouped brace form."""
        result = self._fmt(["prov/model-b", "prov/model-a"])
        assert result == "prov/{model-a, model-b}"

    def test_multi_provider_sorted_alphabetically(self):
        """Provider groups are sorted alphabetically for deterministic output."""
        # Input order is z-first; output must be sorted by provider name.
        result = self._fmt(["z-prov/model-x", "a-prov/model-y"])
        assert result == "a-prov/model-y, z-prov/model-x"

    def test_bare_models_sorted_alphabetically(self):
        """Bare model names are sorted alphabetically."""
        result = self._fmt(["zzz-bare", "aaa-bare"])
        assert result == "aaa-bare, zzz-bare"

    def test_mixed_provider_and_bare_sorted(self):
        """Provider groups sort first, followed by sorted bare model names."""
        # Provider entries come first (sorted), then bare entries (sorted).
        result = self._fmt(["bare-b", "z-prov/m1", "bare-a", "a-prov/m2"], max_groups=4)
        assert result == "a-prov/m2, z-prov/m1, bare-a, bare-b"

    def test_deterministic_regardless_of_input_order(self):
        """Output remains stable across different input orders."""
        models = ["prov-b/m2", "prov-a/m1", "prov-b/m1", "prov-a/m2"]
        import random
        shuffled = models[:]
        random.shuffle(shuffled)
        assert self._fmt(models) == self._fmt(shuffled) == "prov-a/{m1, m2}, prov-b/{m1, m2}"

    def test_truncation_with_plus_n_more(self):
        """Long model lists truncate with a '+N more' suffix."""
        result = self._fmt(["a-prov/m1", "b-prov/m2", "c-prov/m3", "d-prov/m4"], max_groups=3)
        assert result == "a-prov/m1, b-prov/m2, c-prov/m3 (+1 more)"

    def test_deduplication(self):
        """Duplicate provider/model entries are rendered once."""
        result = self._fmt(["prov/model-a", "prov/model-a", "prov/model-b"])
        assert result == "prov/{model-a, model-b}"

    def test_empty_list(self):
        """Empty model list renders as empty string."""
        assert self._fmt([]) == ""


class TestSplitProviderModel:
    """Tests for provider/model splitting helper in file processor."""

    def test_qualified_name_splits_provider_and_model(self):
        """Qualified model name splits into provider and model parts."""
        provider, model = FileProcessor.split_provider_model(
            "github-copilot/claude-sonnet-4.5"
        )
        assert provider == "github-copilot"
        assert model == "claude-sonnet-4.5"

    def test_bare_model_returns_empty_provider(self):
        """Bare model names return empty provider and unchanged model name."""
        provider, model = FileProcessor.split_provider_model("claude-sonnet-4.5")
        assert provider == ""
        assert model == "claude-sonnet-4.5"

    def test_multiple_slashes_split_on_first_only(self):
        """Only the first slash is used when splitting provider/model."""
        provider, model = FileProcessor.split_provider_model(
            "openrouter/anthropic/claude-opus"
        )
        assert provider == "openrouter"
        assert model == "anthropic/claude-opus"


class TestModelViewsCacheHitAndTotals:
    """Behavior tests for Cache Hit and TOTALS rows in TableFormatter model views."""

    def _render(self, renderable) -> str:
        from io import StringIO
        from rich.console import Console
        from ocmonitor.ui.theme import get_theme

        buf = StringIO()
        console = Console(file=buf, width=240, theme=get_theme(), color_system=None)
        console.print(renderable)
        return buf.getvalue()

    def test_format_cache_hit_delegates_to_token_usage(self):
        """TableFormatter.format_cache_hit formats measured rates and zero-prompt N/A."""
        from ocmonitor.models.session import TokenUsage

        formatter = TableFormatter()
        assert (
            formatter.format_cache_hit(
                TokenUsage(input=25, cache_read=75, cache_write=0, output=400)
            )
            == "75.0%"
        )
        assert formatter.format_cache_hit(TokenUsage(output=400)) == "N/A"

    def test_create_daily_table_preserves_columns_without_cache_hit(self, tmp_path):
        """Default daily table (without -b/--breakdown) keeps its original 8 columns."""
        from datetime import date
        from ocmonitor.models.analytics import DailyUsage
        from ocmonitor.models.session import InteractionFile, SessionData, TokenUsage

        f = tmp_path / "inter.json"
        f.write_text("{}")
        session = SessionData(
            session_id="ses_1",
            session_path=tmp_path,
            files=[
                InteractionFile(
                    file_path=f,
                    session_id="ses_1",
                    model_id="claude-sonnet-4.5",
                    tokens=TokenUsage(input=100, output=50, cache_read=300),
                    raw_data={"cost": 0.12},
                )
            ],
        )
        table = TableFormatter().create_daily_table(
            [DailyUsage(date=date(2026, 6, 1), sessions=[session])],
            pricing_data={},
        )

        headers = [col.header for col in table.columns]
        assert headers == [
            "Date",
            "Sessions",
            "Interactions",
            "Input Tokens",
            "Output Tokens",
            "Total Tokens",
            "Cost",
            "Models",
        ]

    def test_create_model_breakdown_table_renders_cache_hit_and_weighted_totals(self):
        """Model table renders per-row Cache Hit and token-weighted TOTALS with deduplicated sessions."""
        from ocmonitor.models.analytics import ModelUsageStats
        from ocmonitor.models.session import TokenUsage

        stats = [
            ModelUsageStats(
                display_model="anthropic/claude-sonnet-4.5",
                total_sessions=2,
                total_interactions=3,
                total_tokens=TokenUsage(
                    input=100, output=400, cache_write=0, cache_read=900
                ),
                total_cost=Decimal("3.00"),
                interaction_rates=[45.0],
            ),
            ModelUsageStats(
                display_model="openai/gpt-4o",
                total_sessions=1,
                total_interactions=2,
                total_tokens=TokenUsage(
                    input=100, output=200, cache_write=0, cache_read=0
                ),
                total_cost=Decimal("1.00"),
                interaction_rates=[],
            ),
            ModelUsageStats(
                display_model="local/output-only",
                total_sessions=1,
                total_interactions=1,
                total_tokens=TokenUsage(
                    input=0, output=50, cache_write=0, cache_read=0
                ),
                total_cost=Decimal("0.00"),
                interaction_rates=[],
            ),
        ]

        table = TableFormatter().create_model_breakdown_table(stats, total_sessions=2)

        headers = [col.header for col in table.columns]
        assert headers == [
            "Provider",
            "Model",
            "Sessions",
            "Interactions",
            "Input Tokens",
            "Output Tokens",
            "Cache Write",
            "Cache Read",
            "Total Tokens",
            "Cache Hit",
            "Cost",
            "Cost %",
            "Speed",
        ]
        assert table.columns[9].justify == "right"

        # Row 0: 900 / 1000 = 90.0%; Row 1: 0 / 100 = 0.0%; Row 2: 0 prompt -> N/A
        # TOTALS (Row 3): 900 / (200 + 900 + 0) = 81.8% (token-weighted, not mean of row rates)
        assert [str(c) for c in table.columns[9]._cells] == [
            "90.0%",
            "0.0%",
            "N/A",
            "81.8%",
        ]
        totals_row = [str(col._cells[3]) for col in table.columns]
        assert totals_row == [
            "TOTALS",
            "",
            "2",
            "6",
            "200",
            "650",
            "0",
            "900",
            "1,750",
            "81.8%",
            "$4.00",
            "100.0%",
            "",
        ]
        assert table.rows[-1].end_section is False
        assert table.rows[-2].end_section is True

    def test_create_model_breakdown_table_renders_blank_sessions_when_total_sessions_omitted(
        self,
    ):
        """When total_sessions is None, the TOTALS Sessions cell renders blank instead of summing per-model counts."""
        from ocmonitor.models.analytics import ModelUsageStats
        from ocmonitor.models.session import TokenUsage

        stats = [
            ModelUsageStats(
                display_model="anthropic/claude-sonnet-4.5",
                total_sessions=2,
                total_interactions=1,
                total_tokens=TokenUsage(input=50, cache_read=50),
                total_cost=Decimal("0.50"),
            )
        ]

        table = TableFormatter().create_model_breakdown_table(stats)

        assert str(table.columns[0]._cells[1]) == "TOTALS"
        assert str(table.columns[2]._cells[1]) == ""
        assert str(table.columns[9]._cells[1]) == "50.0%"

    def test_create_model_breakdown_table_handles_empty_stats_list(self):
        """Empty model breakdown still renders a zeroed TOTALS row with N/A Cache Hit and 0.0% Cost %."""
        table = TableFormatter().create_model_breakdown_table([], total_sessions=0)

        totals_row = [str(col._cells[0]) for col in table.columns]
        assert totals_row == [
            "TOTALS",
            "",
            "0",
            "0",
            "0",
            "0",
            "0",
            "0",
            "0",
            "N/A",
            "$0.00",
            "0.0%",
            "",
        ]

    def test_create_model_detail_panel_places_aligned_cache_hit_after_cache_write(self):
        """Model detail panel shows Cache Hit aligned to 16 chars immediately below Cache Write."""
        from datetime import datetime
        from ocmonitor.models.analytics import ModelDetailStats
        from ocmonitor.models.session import TokenUsage

        stats = ModelDetailStats(
            model_name="anthropic/claude-sonnet-4.5",
            first_used=datetime(2026, 6, 1, 9, 0),
            last_used=datetime(2026, 6, 2, 18, 0),
            total_sessions=3,
            total_days_used=2,
            total_interactions=5,
            total_tokens=TokenUsage(
                input=100, output=400, cache_read=300, cache_write=100
            ),
            total_cost=Decimal("1.25"),
            avg_cost_per_day=Decimal("0.625"),
            avg_cost_per_session=Decimal("0.416"),
            interaction_rates=[52.4],
        )

        rendered = self._render(TableFormatter().create_model_detail_panel(stats))
        content_lines = [
            line.strip("│ ") for line in rendered.splitlines() if line.startswith("│")
        ]

        cache_write_idx = content_lines.index("Cache Write     100")
        assert content_lines[cache_write_idx + 1] == "Cache Hit       60.0%"
        assert content_lines[cache_write_idx + 2] == ""

    def test_create_model_detail_panel_renders_na_cache_hit_for_zero_prompt_tokens(self):
        """Model detail panel renders N/A Cache Hit when prompt tokens equal zero."""
        from ocmonitor.models.analytics import ModelDetailStats
        from ocmonitor.models.session import TokenUsage

        stats = ModelDetailStats(
            model_name="local/output-only",
            total_tokens=TokenUsage(output=250),
        )

        rendered = self._render(TableFormatter().create_model_detail_panel(stats))
        content_lines = [
            line.strip("│ ") for line in rendered.splitlines() if line.startswith("│")
        ]

        assert "Cache Hit       N/A" in content_lines

