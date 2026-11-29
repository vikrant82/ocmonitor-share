"""Tests for session data models."""

import pytest
from pathlib import Path
from decimal import Decimal
from datetime import datetime, date

from ocmonitor.models.session import TokenUsage, TimeData, InteractionFile, SessionData
from ocmonitor.config import ModelPricing


class TestTokenUsage:
    """Tests for TokenUsage model."""

    def test_default_values(self):
        """Test default token usage values."""
        tokens = TokenUsage()
        assert tokens.input == 0
        assert tokens.output == 0
        assert tokens.cache_write == 0
        assert tokens.cache_read == 0

    def test_total_calculation(self):
        """Test total token calculation."""
        tokens = TokenUsage(input=1000, output=500, cache_write=200, cache_read=100)
        assert tokens.total == 1800

    def test_negative_values_rejected(self):
        """Test that negative token values are rejected."""
        with pytest.raises(ValueError):
            TokenUsage(input=-1)

    def test_zero_values_allowed(self):
        """Test that zero values are allowed."""
        tokens = TokenUsage(input=0, output=0, cache_write=0, cache_read=0)
        assert tokens.total == 0

    def test_prompt_tokens_sums_input_and_cache_excluding_output_and_reasoning(self):
        """Prompt tokens include input, cache_read, and cache_write only."""
        tokens = TokenUsage(
            input=120,
            output=500,
            reasoning=250,
            cache_read=300,
            cache_write=80,
        )
        assert tokens.prompt_tokens == 500

    @pytest.mark.parametrize(
        "usage, expected_pct, expected_text",
        [
            (
                {"input": 20, "cache_read": 60, "cache_write": 20, "output": 900, "reasoning": 300},
                60.0,
                "60.0%",
            ),
            ({"input": 80, "cache_write": 20, "output": 500}, 0.0, "0.0%"),
            ({"cache_read": 250, "output": 500}, 100.0, "100.0%"),
            ({"input": 2, "cache_read": 1}, 100.0 / 3.0, "33.3%"),
            ({"output": 500, "reasoning": 200}, None, "N/A"),
            ({}, None, "N/A"),
        ],
    )
    def test_cache_hit_percentage_and_formatting_across_boundaries(
        self, usage, expected_pct, expected_text
    ):
        """Cache hit helpers distinguish measured rates, 0%, 100%, and zero-prompt N/A."""
        tokens = TokenUsage(**usage)
        if expected_pct is None:
            assert tokens.cache_hit_percentage is None
        else:
            assert tokens.cache_hit_percentage == pytest.approx(expected_pct)
        assert tokens.format_cache_hit() == expected_text

    def test_cache_hit_helpers_are_excluded_from_serialization(self):
        """Non-computed properties must not alter model_dump or JSON serialization."""
        import json

        tokens = TokenUsage(
            input=100, output=50, reasoning=25, cache_write=30, cache_read=70
        )
        expected = {
            "input": 100,
            "output": 50,
            "cache_write": 30,
            "cache_read": 70,
            "total": 250,
        }
        assert tokens.model_dump() == expected
        assert json.loads(tokens.model_dump_json()) == expected


class TestTimeData:
    """Tests for TimeData model."""

    def test_duration_calculation(self):
        """Test duration calculation from timestamps."""
        time_data = TimeData(created=1000, completed=5000)
        assert time_data.duration_ms == 4000

    def test_duration_none_when_missing_created(self):
        """Test that duration is None when created is missing."""
        time_data = TimeData(completed=5000)
        assert time_data.duration_ms is None

    def test_duration_none_when_missing_completed(self):
        """Test that duration is None when completed is missing."""
        time_data = TimeData(created=1000)
        assert time_data.duration_ms is None

    def test_created_datetime_conversion(self):
        """Test created timestamp to datetime conversion."""
        # Unix timestamp for 2024-01-01 00:00:00 UTC
        timestamp_ms = 1704067200000
        time_data = TimeData(created=timestamp_ms)

        dt = time_data.created_datetime
        assert dt is not None
        assert dt.year == 2024
        assert dt.month == 1
        assert dt.day == 1

    def test_datetime_none_when_timestamp_missing(self):
        """Test that datetime is None when timestamp is missing."""
        time_data = TimeData()
        assert time_data.created_datetime is None
        assert time_data.completed_datetime is None


class TestInteractionFile:
    """Tests for InteractionFile model."""

    def test_default_values(self):
        """Test default interaction file values."""
        file_path = Path("/tmp/test.json")
        interaction = InteractionFile(file_path=file_path, session_id="ses_test")

        assert interaction.model_id == "unknown"
        assert interaction.tokens.total == 0
        assert interaction.time_data is None
        assert interaction.project_path is None

    def test_file_path_validation_string(self):
        """Test that string file paths are converted to Path objects."""
        interaction = InteractionFile(file_path="/tmp/test.json", session_id="ses_test")
        assert isinstance(interaction.file_path, Path)

    def test_file_name_computed(self, tmp_path):
        """Test that file name is computed correctly."""
        test_file = tmp_path / "interaction.json"
        test_file.write_text("{}")

        interaction = InteractionFile(file_path=test_file, session_id="ses_test")
        assert interaction.file_name == "interaction.json"

    def test_project_name_with_path(self):
        """Test project name extraction from project path."""
        interaction = InteractionFile(
            file_path=Path("/tmp/test.json"),
            session_id="ses_test",
            project_path="/home/user/myproject",
        )
        assert interaction.project_name == "myproject"

    def test_project_name_unknown(self):
        """Test project name is 'Unknown' when project path is None."""
        interaction = InteractionFile(
            file_path=Path("/tmp/test.json"), session_id="ses_test", project_path=None
        )
        assert interaction.project_name == "Unknown"


class TestCalculateCost:
    """Tests for InteractionFile.calculate_cost."""

    @pytest.fixture
    def pricing_data(self):
        return {
            "known-model": ModelPricing(
                input=Decimal("1.0"),
                output=Decimal("2.0"),
                cacheWrite=Decimal("1.5"),
                cacheRead=Decimal("0.1"),
                contextWindow=128000,
                sessionQuota=Decimal("5.0"),
            )
        }

    def _make_interaction(
        self, tmp_path, raw_data=None, model_id="known-model", **tokens
    ):
        f = tmp_path / "inter_0001.json"
        f.write_text("{}")
        return InteractionFile(
            file_path=f,
            session_id="ses_test",
            model_id=model_id,
            tokens=TokenUsage(**tokens) if tokens else TokenUsage(),
            raw_data=raw_data or {},
        )

    def test_uses_stored_cost_when_present(self, tmp_path, pricing_data):
        """OpenCode's pre-computed cost in raw_data is returned directly."""
        interaction = self._make_interaction(
            tmp_path,
            raw_data={"cost": 0.042},
            input=1000000,
            output=1000000,
        )
        assert interaction.calculate_cost(pricing_data) == Decimal("0.042")

    def test_stored_cost_used_for_model_not_in_local_pricing(
        self, tmp_path, pricing_data
    ):
        """Models not in local pricing (e.g. OpenRouter) use stored cost instead of returning $0.00."""
        interaction = self._make_interaction(
            tmp_path,
            raw_data={"cost": 0.0173},
            model_id="openrouter/anthropic/claude-opus-4.6",
            input=5000,
            output=2000,
        )
        assert interaction.calculate_cost(pricing_data) == Decimal("0.0173")

    def test_zero_stored_cost_falls_back_to_local_pricing(self, tmp_path, pricing_data):
        """A stored cost of 0 is treated as 'not computed' and falls back to local pricing."""
        interaction = self._make_interaction(
            tmp_path,
            raw_data={"cost": 0},
            model_id="known-model",
            input=1000000,
        )
        # 1M input tokens at $1.00/1M = $1.00 (from models.json, not stored cost)
        assert interaction.calculate_cost(pricing_data) == Decimal("1.0")

    def test_falls_back_to_local_pricing_when_no_stored_cost(
        self, tmp_path, pricing_data
    ):
        """When raw_data has no cost, local pricing calculation is used."""
        interaction = self._make_interaction(
            tmp_path,
            model_id="known-model",
            input=1000000,
        )
        # 1M input tokens at $1.00/1M = $1.00
        assert interaction.calculate_cost(pricing_data) == Decimal("1.0")

    def test_force_recalculate_ignores_stored_cost(self, tmp_path, pricing_data):
        """When force_recalculate=True, stored cost is ignored and pricing data is used."""
        interaction = self._make_interaction(
            tmp_path,
            raw_data={"cost": 0.042},
            input=1000000,
            output=1000000,
        )
        # With default behavior, returns stored cost
        assert interaction.calculate_cost(pricing_data) == Decimal("0.042")
        # With force_recalculate=True, returns calculated cost from pricing data
        # 1M input + 1M output at $1.00 + $2.00 per M = $3.00
        assert interaction.calculate_cost(
            pricing_data, force_recalculate=True
        ) == Decimal("3.0")

    def test_force_recalculate_uses_current_pricing_for_historical_session(
        self, tmp_path, pricing_data
    ):
        """force_recalculate=True recomputes costs using current pricing configuration."""
        interaction = self._make_interaction(
            tmp_path,
            raw_data={"cost": 0.042},
            model_id="known-model",
            input=500000,
            output=500000,
        )
        # Default: uses stored cost
        assert interaction.calculate_cost(pricing_data) == Decimal("0.042")
        # Recalculate: 0.5M input at $1.00/M + 0.5M output at $2.00/M = $1.50
        assert interaction.calculate_cost(
            pricing_data, force_recalculate=True
        ) == Decimal("1.5")

    def test_force_recalculate_returns_zero_for_unknown_model_without_pricing(
        self, tmp_path, pricing_data
    ):
        """Unknown models with no pricing return $0.00 when force_recalculate=True."""
        interaction = self._make_interaction(
            tmp_path,
            raw_data={"cost": 0.042},
            model_id="completely-unknown-model-xyz",
            input=1000000,
            output=1000000,
        )
        # Default: uses stored cost
        assert interaction.calculate_cost(pricing_data) == Decimal("0.042")
        # Recalculate: no pricing found, returns $0.00
        assert interaction.calculate_cost(
            pricing_data, force_recalculate=True
        ) == Decimal("0.0")


class TestSessionData:
    """Tests for SessionData model."""

    @pytest.fixture
    def pricing_data(self):
        return {
            "known-model": ModelPricing(
                input=Decimal("1.0"),
                output=Decimal("2.0"),
                cacheWrite=Decimal("1.5"),
                cacheRead=Decimal("0.1"),
                contextWindow=128000,
                sessionQuota=Decimal("5.0"),
            )
        }

    def test_session_data_creation(self, tmp_path):
        """Test basic session data creation."""
        session_path = tmp_path / "ses_test"
        session_path.mkdir()

        interaction = InteractionFile(
            file_path=session_path / "inter_0001.json",
            session_id="ses_test",
            model_id="test-model",
            tokens=TokenUsage(input=1000, output=500),
        )

        session = SessionData(
            session_id="ses_test",
            session_path=session_path,
            files=[interaction],
            session_title="Test Session",
        )

        assert session.session_id == "ses_test"
        assert session.session_title == "Test Session"
        assert len(session.files) == 1

    def test_total_tokens_aggregation(self, tmp_path):
        """Test that total tokens are aggregated across all interactions."""
        session_path = tmp_path / "ses_test"
        session_path.mkdir()

        interaction1 = InteractionFile(
            file_path=session_path / "inter_0001.json",
            session_id="ses_test",
            tokens=TokenUsage(input=1000, output=500, cache_write=200, cache_read=100),
        )

        interaction2 = InteractionFile(
            file_path=session_path / "inter_0002.json",
            session_id="ses_test",
            tokens=TokenUsage(input=500, output=300, cache_write=100, cache_read=50),
        )

        session = SessionData(
            session_id="ses_test",
            session_path=session_path,
            files=[interaction1, interaction2],
        )

        assert session.total_tokens.input == 1500
        assert session.total_tokens.output == 800
        assert session.total_tokens.cache_write == 300
        assert session.total_tokens.cache_read == 150
        assert session.total_tokens.total == 2750

    def test_session_path_validation_string(self, tmp_path):
        """Test that string session paths are converted to Path objects."""
        session_path = tmp_path / "ses_test"
        session_path.mkdir()

        session = SessionData(
            session_id="ses_test", session_path=str(session_path), files=[]
        )

        assert isinstance(session.session_path, Path)

    def test_models_used_computed(self, tmp_path):
        """Test that models_used returns unique model IDs."""
        session_path = tmp_path / "ses_test"
        session_path.mkdir()

        interaction1 = InteractionFile(
            file_path=session_path / "inter_0001.json",
            session_id="ses_test",
            model_id="model-a",
        )

        interaction2 = InteractionFile(
            file_path=session_path / "inter_0002.json",
            session_id="ses_test",
            model_id="model-b",
        )

        interaction3 = InteractionFile(
            file_path=session_path / "inter_0003.json",
            session_id="ses_test",
            model_id="model-a",  # Duplicate
        )

        session = SessionData(
            session_id="ses_test",
            session_path=session_path,
            files=[interaction1, interaction2, interaction3],
        )

        models = session.models_used
        assert "model-a" in models
        assert "model-b" in models
        assert len(models) == 2  # Should only have 2 unique models

    def test_session_total_cost_respects_force_recalculate(
        self, tmp_path, pricing_data
    ):
        """Session total cost changes when force_recalculate=True for stored cost."""
        session_path = tmp_path / "ses_test"
        session_path.mkdir()

        interaction1 = InteractionFile(
            file_path=session_path / "inter_0001.json",
            session_id="ses_test",
            model_id="known-model",
            tokens=TokenUsage(input=1000000, output=0),
            raw_data={"cost": 0.05},  # Stored cost different from calculated
        )

        interaction2 = InteractionFile(
            file_path=session_path / "inter_0002.json",
            session_id="ses_test",
            model_id="known-model",
            tokens=TokenUsage(input=0, output=1000000),
            raw_data={"cost": 0.10},  # Stored cost different from calculated
        )

        session = SessionData(
            session_id="ses_test",
            session_path=session_path,
            files=[interaction1, interaction2],
        )

        # Default: uses stored costs (0.05 + 0.10 = 0.15)
        assert session.calculate_total_cost(pricing_data) == Decimal("0.15")
        # Recalculate: uses pricing data (1M input at $1/M + 1M output at $2/M = 3.0)
        assert session.calculate_total_cost(
            pricing_data, force_recalculate=True
        ) == Decimal("3.0")

    def test_session_model_breakdown_respects_force_recalculate(
        self, tmp_path, pricing_data
    ):
        """Per-model cost totals in session model breakdown change with force_recalculate=True."""
        session_path = tmp_path / "ses_test"
        session_path.mkdir()

        interaction1 = InteractionFile(
            file_path=session_path / "inter_0001.json",
            session_id="ses_test",
            model_id="known-model",
            tokens=TokenUsage(input=1000000, output=0),
            raw_data={"cost": 0.05},  # Stored cost
        )

        interaction2 = InteractionFile(
            file_path=session_path / "inter_0002.json",
            session_id="ses_test",
            model_id="known-model",
            tokens=TokenUsage(input=0, output=1000000),
            raw_data={"cost": 0.10},  # Stored cost
        )

        session = SessionData(
            session_id="ses_test",
            session_path=session_path,
            files=[interaction1, interaction2],
        )

        # Default: uses stored costs
        breakdown = session.get_model_breakdown(pricing_data)
        assert breakdown["known-model"]["cost"] == Decimal("0.15")

        # Recalculate: uses pricing data
        breakdown_recalc = session.get_model_breakdown(
            pricing_data, force_recalculate=True
        )
        assert breakdown_recalc["known-model"]["cost"] == Decimal("3.0")

    def test_agent_model_breakdown_splits_same_model_by_agent(self, tmp_path):
        """Live dashboard helper splits one shared model into agent-specific groups."""
        session_path = tmp_path / "ses_test"
        session_path.mkdir()

        build_file = InteractionFile(
            file_path=session_path / "inter_build.json",
            session_id="ses_test",
            model_id="shared-model",
            agent="build",
            tokens=TokenUsage(input=100, output=50, cache_read=200, cache_write=25),
            raw_data={"cost": 0.10},
        )
        lite_file = InteractionFile(
            file_path=session_path / "inter_lite.json",
            session_id="ses_test",
            model_id="shared-model",
            agent="lite-worker",
            tokens=TokenUsage(input=300, output=75, cache_read=400, cache_write=10),
            raw_data={"cost": 0.20},
        )
        session = SessionData(
            session_id="ses_test",
            session_path=session_path,
            files=[build_file, lite_file],
        )

        regular_breakdown = session.get_model_breakdown({})
        assert list(regular_breakdown) == ["shared-model"]
        assert regular_breakdown["shared-model"]["tokens"].total == 1160

        agent_breakdown = session.get_agent_model_breakdown({})
        assert set(agent_breakdown) == {
            "build::shared-model",
            "lite-worker::shared-model",
        }
        assert agent_breakdown["build::shared-model"]["agent"] == "build"
        assert agent_breakdown["build::shared-model"]["tokens"].total == 375
        assert agent_breakdown["lite-worker::shared-model"]["agent"] == "lite-worker"
        assert agent_breakdown["lite-worker::shared-model"]["tokens"].total == 785


class TestAnalyticsForceRecalculate:
    """Tests for force_recalculate in analytics models (DailyUsage, WeeklyUsage, MonthlyUsage)."""

    @pytest.fixture
    def pricing_data(self):
        return {
            "known-model": ModelPricing(
                input=Decimal("1.0"),
                output=Decimal("2.0"),
                cacheWrite=Decimal("1.5"),
                cacheRead=Decimal("0.1"),
                contextWindow=128000,
                sessionQuota=Decimal("5.0"),
            )
        }

    def _make_interaction(
        self,
        tmp_path,
        session_id="ses_test",
        raw_data=None,
        model_id="known-model",
        **tokens,
    ):
        f = tmp_path / f"{session_id}_inter.json"
        f.write_text("{}")
        return InteractionFile(
            file_path=f,
            session_id=session_id,
            model_id=model_id,
            tokens=TokenUsage(**tokens) if tokens else TokenUsage(),
            raw_data=raw_data or {},
        )

    def _make_session(
        self,
        tmp_path,
        session_id="ses_test",
        raw_data=None,
        model_id="known-model",
        **tokens,
    ):
        session_path = tmp_path / session_id
        session_path.mkdir(exist_ok=True)
        interaction = self._make_interaction(
            tmp_path, session_id, raw_data, model_id, **tokens
        )
        return SessionData(
            session_id=session_id,
            session_path=session_path,
            files=[interaction],
        )

    def test_daily_usage_total_cost_respects_force_recalculate(
        self, tmp_path, pricing_data
    ):
        """DailyUsage.calculate_total_cost changes with force_recalculate=True."""
        from ocmonitor.models.analytics import DailyUsage
        from datetime import date

        session = self._make_session(
            tmp_path,
            session_id="ses_1",
            raw_data={"cost": 0.50},
            input=1000000,
            output=1000000,
        )

        daily = DailyUsage(date=date(2026, 4, 7), sessions=[session])

        # Default: uses stored cost
        assert daily.calculate_total_cost(pricing_data) == Decimal("0.50")
        # Recalculate: 1M input at $1/M + 1M output at $2/M = $3.00
        assert daily.calculate_total_cost(
            pricing_data, force_recalculate=True
        ) == Decimal("3.0")

    def test_weekly_usage_total_cost_respects_force_recalculate(
        self, tmp_path, pricing_data
    ):
        """WeeklyUsage.calculate_total_cost changes with force_recalculate=True."""
        from ocmonitor.models.analytics import DailyUsage, WeeklyUsage
        from datetime import date

        session = self._make_session(
            tmp_path,
            session_id="ses_1",
            raw_data={"cost": 0.50},
            input=1000000,
            output=1000000,
        )

        daily = DailyUsage(date=date(2026, 4, 7), sessions=[session])
        weekly = WeeklyUsage(
            year=2026,
            week=15,
            start_date=date(2026, 4, 6),
            end_date=date(2026, 4, 12),
            daily_usage=[daily],
        )

        # Default: uses stored cost
        assert weekly.calculate_total_cost(pricing_data) == Decimal("0.50")
        # Recalculate: $3.00
        assert weekly.calculate_total_cost(
            pricing_data, force_recalculate=True
        ) == Decimal("3.0")

    def test_monthly_usage_total_cost_respects_force_recalculate(
        self, tmp_path, pricing_data
    ):
        """MonthlyUsage.calculate_total_cost changes with force_recalculate=True."""
        from ocmonitor.models.analytics import DailyUsage, WeeklyUsage, MonthlyUsage
        from datetime import date

        session = self._make_session(
            tmp_path,
            session_id="ses_1",
            raw_data={"cost": 0.50},
            input=1000000,
            output=1000000,
        )

        daily = DailyUsage(date=date(2026, 4, 7), sessions=[session])
        weekly = WeeklyUsage(
            year=2026,
            week=15,
            start_date=date(2026, 4, 6),
            end_date=date(2026, 4, 12),
            daily_usage=[daily],
        )
        monthly = MonthlyUsage(year=2026, month=4, weekly_usage=[weekly])

        # Default: uses stored cost
        assert monthly.calculate_total_cost(pricing_data) == Decimal("0.50")
        # Recalculate: $3.00
        assert monthly.calculate_total_cost(
            pricing_data, force_recalculate=True
        ) == Decimal("3.0")

    def test_create_model_breakdown_respects_force_recalculate(
        self, tmp_path, pricing_data
    ):
        """TimeframeAnalyzer.create_model_breakdown changes with force_recalculate=True."""
        from ocmonitor.models.analytics import TimeframeAnalyzer

        session = self._make_session(
            tmp_path,
            session_id="ses_1",
            raw_data={"cost": 0.50},
            input=1000000,
            output=1000000,
        )

        # Default: uses stored cost
        report = TimeframeAnalyzer.create_model_breakdown([session], pricing_data)
        assert report.total_cost == Decimal("0.50")

        # Recalculate: $3.00
        report_recalc = TimeframeAnalyzer.create_model_breakdown(
            [session], pricing_data, force_recalculate=True
        )
        assert report_recalc.total_cost == Decimal("3.0")

    def test_create_project_breakdown_respects_force_recalculate(
        self, tmp_path, pricing_data
    ):
        """TimeframeAnalyzer.create_project_breakdown changes with force_recalculate=True."""
        from ocmonitor.models.analytics import TimeframeAnalyzer

        session = self._make_session(
            tmp_path,
            session_id="ses_1",
            raw_data={"cost": 0.50},
            input=1000000,
            output=1000000,
        )

        # Default: uses stored cost
        report = TimeframeAnalyzer.create_project_breakdown([session], pricing_data)
        assert report.total_cost == Decimal("0.50")

        # Recalculate: $3.00
        report_recalc = TimeframeAnalyzer.create_project_breakdown(
            [session], pricing_data, force_recalculate=True
        )
        assert report_recalc.total_cost == Decimal("3.0")


class TestWorkflowForceRecalculate:
    """Tests for force_recalculate in SessionWorkflow model."""

    @pytest.fixture
    def pricing_data(self):
        return {
            "known-model": ModelPricing(
                input=Decimal("1.0"),
                output=Decimal("2.0"),
                cacheWrite=Decimal("1.5"),
                cacheRead=Decimal("0.1"),
                contextWindow=128000,
                sessionQuota=Decimal("5.0"),
            )
        }

    def _make_session(
        self,
        tmp_path,
        session_id="ses_test",
        raw_data=None,
        model_id="known-model",
        **tokens,
    ):
        session_path = tmp_path / session_id
        session_path.mkdir(exist_ok=True)
        f = tmp_path / f"{session_id}_inter.json"
        f.write_text("{}")
        interaction = InteractionFile(
            file_path=f,
            session_id=session_id,
            model_id=model_id,
            tokens=TokenUsage(**tokens) if tokens else TokenUsage(),
            raw_data=raw_data or {},
        )
        return SessionData(
            session_id=session_id,
            session_path=session_path,
            files=[interaction],
        )

    def test_workflow_total_cost_respects_force_recalculate(
        self, tmp_path, pricing_data
    ):
        """SessionWorkflow.calculate_total_cost changes with force_recalculate=True."""
        from ocmonitor.models.workflow import SessionWorkflow

        main_session = self._make_session(
            tmp_path,
            session_id="ses_main",
            raw_data={"cost": 0.50},
            input=1000000,
            output=1000000,
        )

        sub_session = self._make_session(
            tmp_path,
            session_id="ses_sub",
            raw_data={"cost": 0.25},
            input=500000,
            output=500000,
        )

        workflow = SessionWorkflow(
            workflow_id="ses_main",
            main_session=main_session,
            sub_agent_sessions=[sub_session],
        )

        # Default: uses stored costs (0.50 + 0.25 = 0.75)
        assert workflow.calculate_total_cost(pricing_data) == Decimal("0.75")

        # Recalculate: (1M input + 1M output at $3/M) + (0.5M input + 0.5M output at $3/M)
        # = $3.00 + $1.50 = $4.50
        assert workflow.calculate_total_cost(
            pricing_data, force_recalculate=True
        ) == Decimal("4.5")


class TestReportGeneratorModelBreakdown:
    """Tests for ReportGenerator._get_model_breakdown_for_sessions provider-aware grouping."""

    def _make_file(
        self, tmp_path, session_id, name, model_id, provider_id=None, **tokens
    ):
        f = tmp_path / f"{name}.json"
        f.write_text("{}")
        return InteractionFile(
            file_path=f,
            session_id=session_id,
            model_id=model_id,
            provider_id=provider_id,
            tokens=TokenUsage(**tokens) if tokens else TokenUsage(),
            raw_data={},
        )

    def test_same_model_id_different_providers_are_not_merged(self, tmp_path):
        """Two providers using the same model_id must produce two separate breakdown rows."""
        from unittest.mock import MagicMock
        from ocmonitor.services.report_generator import ReportGenerator

        file_a = self._make_file(
            tmp_path,
            "ses1",
            "file_a",
            model_id="claude-sonnet",
            provider_id="prov-a",
            input=100,
            output=50,
        )
        file_b = self._make_file(
            tmp_path,
            "ses1",
            "file_b",
            model_id="claude-sonnet",
            provider_id="prov-b",
            input=200,
            output=80,
        )

        session = SessionData(
            session_id="ses1",
            session_path=tmp_path / "ses1",
            files=[file_a, file_b],
        )

        analyzer = MagicMock()
        analyzer.pricing_data = {}
        rg = ReportGenerator(analyzer=analyzer)

        results = rg._get_model_breakdown_for_sessions([session])

        models_in_results = {r["model"] for r in results}
        assert "prov-a/claude-sonnet" in models_in_results, "prov-a entry missing"
        assert "prov-b/claude-sonnet" in models_in_results, "prov-b entry missing"
        assert len(results) == 2, (
            f"Expected 2 rows, got {len(results)}: {models_in_results}"
        )

    def test_same_provider_same_model_id_are_merged(self, tmp_path):
        """Two files with the same provider+model_id must be aggregated into one row."""
        from unittest.mock import MagicMock
        from ocmonitor.services.report_generator import ReportGenerator

        file_a = self._make_file(
            tmp_path,
            "ses1",
            "file_c",
            model_id="gpt-4o",
            provider_id="openai",
            input=100,
            output=50,
        )
        file_b = self._make_file(
            tmp_path,
            "ses1",
            "file_d",
            model_id="gpt-4o",
            provider_id="openai",
            input=200,
            output=80,
        )

        session = SessionData(
            session_id="ses1",
            session_path=tmp_path / "ses1",
            files=[file_a, file_b],
        )

        analyzer = MagicMock()
        analyzer.pricing_data = {}
        rg = ReportGenerator(analyzer=analyzer)

        results = rg._get_model_breakdown_for_sessions([session])

        assert len(results) == 1
        assert results[0]["model"] == "openai/gpt-4o"
        assert results[0]["interactions"] == 2
        assert results[0]["input_tokens"] == 300
        assert results[0]["output_tokens"] == 130


class TestSessionAnalyzerProviderAwareRegressions:
    """Regression tests for maintainer-reported provider-aware issues."""

    def _make_file(self, tmp_path, name, model_id, provider_id=None, **tokens):
        f = tmp_path / f"{name}.json"
        f.write_text("{}")
        return InteractionFile(
            file_path=f,
            session_id="ses_test",
            model_id=model_id,
            provider_id=provider_id,
            tokens=TokenUsage(**tokens) if tokens else TokenUsage(),
            raw_data={},
        )

    def test_filter_sessions_by_model_matches_bare_name_against_provider_model(
        self, tmp_path
    ):
        """Bare model filter should match provider/model display values for backward compatibility."""
        from ocmonitor.services.session_analyzer import SessionAnalyzer

        interaction = self._make_file(
            tmp_path,
            "inter_provider",
            model_id="claude-sonnet-4.5",
            provider_id="github-copilot",
            input=10,
            output=5,
        )
        session = SessionData(
            session_id="ses_test",
            session_path=tmp_path / "ses_test",
            files=[interaction],
        )

        analyzer = SessionAnalyzer(pricing_data={})
        result = analyzer.filter_sessions_by_model([session], ["claude-sonnet-4.5"])

        assert len(result) == 1

    def test_validate_session_health_no_false_unknown_warning_for_bare_model(
        self, tmp_path
    ):
        """Bare model should not be flagged unknown when pricing exists under provider/model key."""
        from ocmonitor.services.session_analyzer import SessionAnalyzer

        interaction = self._make_file(
            tmp_path,
            "inter_bare",
            model_id="claude-sonnet-4.5",
            provider_id=None,
            input=10,
            output=5,
        )
        session = SessionData(
            session_id="ses_test",
            session_path=tmp_path / "ses_test",
            files=[interaction],
        )

        pricing_data = {
            "github-copilot/claude-sonnet-4.5": ModelPricing(
                input=Decimal("1.0"),
                output=Decimal("2.0"),
                cacheWrite=Decimal("0.0"),
                cacheRead=Decimal("0.0"),
                contextWindow=200000,
                sessionQuota=Decimal("10.0"),
            )
        }
        analyzer = SessionAnalyzer(pricing_data=pricing_data)

        result = analyzer.validate_session_health(session)

        unknown_warnings = [
            w
            for w in result.get("warnings", [])
            if "Unknown models with no pricing" in w
        ]
        assert unknown_warnings == []


class TestPricingLookupHelperRegression:
    """Regression test to enforce shared provider-aware pricing lookup helper."""

    def test_file_processor_exposes_shared_lookup_pricing_helper(self):
        """Shared helper should exist and resolve bare model via provider/model keys."""
        from ocmonitor.utils.file_utils import FileProcessor

        pricing_data = {
            "github-copilot/claude-sonnet-4.5": ModelPricing(
                input=Decimal("1.0"),
                output=Decimal("2.0"),
                cacheWrite=Decimal("0.0"),
                cacheRead=Decimal("0.0"),
                contextWindow=200000,
                sessionQuota=Decimal("10.0"),
            )
        }

        pricing = FileProcessor.lookup_pricing(
            pricing_data,
            model_id="claude-sonnet-4.5",
            provider_id=None,
        )

        assert pricing is not None
        assert pricing.input == Decimal("1.0")


class TestInteractionFileDisplayModel:
    """Tests for InteractionFile.display_model provider-aware output."""

    def test_display_model_with_provider_returns_qualified_name(self, tmp_path):
        """Display model includes provider when provider_id is present."""
        f = tmp_path / "inter_0001.json"
        f.write_text("{}")

        interaction = InteractionFile(
            file_path=f,
            session_id="ses_test",
            model_id="claude-sonnet-4.5",
            provider_id="github-copilot",
        )

        assert interaction.display_model == "github-copilot/claude-sonnet-4.5"

    def test_display_model_without_provider_returns_bare_model(self, tmp_path):
        """Display model falls back to bare model when provider_id is missing."""
        f = tmp_path / "inter_0002.json"
        f.write_text("{}")

        interaction = InteractionFile(
            file_path=f,
            session_id="ses_test",
            model_id="claude-sonnet-4.5",
            provider_id=None,
        )

        assert interaction.display_model == "claude-sonnet-4.5"


class TestSessionDataProviderAwareModelFields:
    """Tests for provider-aware SessionData models_used and model breakdown."""

    def _make_file(self, tmp_path, name, model_id, provider_id=None, **tokens):
        """Create an interaction file fixture with optional token overrides."""
        f = tmp_path / f"{name}.json"
        f.write_text("{}")
        return InteractionFile(
            file_path=f,
            session_id="ses_test",
            model_id=model_id,
            provider_id=provider_id,
            tokens=TokenUsage(**tokens) if tokens else TokenUsage(),
            raw_data={},
        )

    def _make_session(self, tmp_path, files):
        """Create a session fixture with the provided interaction files."""
        session_path = tmp_path / "ses_test"
        session_path.mkdir(exist_ok=True)
        return SessionData(
            session_id="ses_test",
            session_path=session_path,
            files=files,
        )

    def test_models_used_returns_provider_qualified_names(self, tmp_path):
        """Session models_used returns provider-qualified model identifiers."""
        file_a = self._make_file(
            tmp_path, "a", model_id="model-a", provider_id="prov-a"
        )
        file_b = self._make_file(
            tmp_path, "b", model_id="model-b", provider_id="prov-a"
        )

        session = self._make_session(tmp_path, [file_a, file_b])

        assert sorted(session.models_used) == ["prov-a/model-a", "prov-a/model-b"]

    def test_models_used_deduplicates_same_provider_and_model(self, tmp_path):
        """Duplicate provider/model pairs are deduplicated in models_used."""
        file_a = self._make_file(
            tmp_path, "a", model_id="model-x", provider_id="prov-a"
        )
        file_b = self._make_file(
            tmp_path, "b", model_id="model-x", provider_id="prov-a"
        )

        session = self._make_session(tmp_path, [file_a, file_b])

        assert session.models_used == ["prov-a/model-x"]

    def test_models_used_keeps_same_model_under_different_providers_distinct(
        self, tmp_path
    ):
        """Same bare model under different providers remains distinct."""
        file_a = self._make_file(
            tmp_path, "a", model_id="model-x", provider_id="prov-a"
        )
        file_b = self._make_file(
            tmp_path, "b", model_id="model-x", provider_id="prov-b"
        )

        session = self._make_session(tmp_path, [file_a, file_b])

        assert sorted(session.models_used) == ["prov-a/model-x", "prov-b/model-x"]

    def test_model_breakdown_aggregates_same_provider_and_model(self, tmp_path):
        """Model breakdown aggregates token totals per provider/model key."""
        file_a = self._make_file(
            tmp_path,
            "a",
            model_id="gpt-4o",
            provider_id="openai",
            input=100,
            output=50,
        )
        file_b = self._make_file(
            tmp_path,
            "b",
            model_id="gpt-4o",
            provider_id="openai",
            input=200,
            output=80,
        )

        session = self._make_session(tmp_path, [file_a, file_b])
        breakdown = session.get_model_breakdown({})

        assert len(breakdown) == 1
        assert "openai/gpt-4o" in breakdown
        assert breakdown["openai/gpt-4o"]["tokens"].input == 300
        assert breakdown["openai/gpt-4o"]["tokens"].output == 130

    def test_model_breakdown_separates_same_model_across_providers(self, tmp_path):
        """Model breakdown keeps identical model IDs separate by provider."""
        file_a = self._make_file(
            tmp_path, "a", model_id="gpt-4o", provider_id="prov-a", input=100
        )
        file_b = self._make_file(
            tmp_path, "b", model_id="gpt-4o", provider_id="prov-b", input=200
        )

        session = self._make_session(tmp_path, [file_a, file_b])
        breakdown = session.get_model_breakdown({})

        assert sorted(breakdown.keys()) == ["prov-a/gpt-4o", "prov-b/gpt-4o"]
        assert breakdown["prov-a/gpt-4o"]["tokens"].input == 100
        assert breakdown["prov-b/gpt-4o"]["tokens"].input == 200


class TestInteractionDateAttribution:
    """Tests interaction-date-based aggregation and filtering behavior."""

    @pytest.fixture
    def pricing_data(self):
        """Provide simple pricing for aggregation tests."""
        return {
            "known-model": ModelPricing(
                input=Decimal("1.0"),
                output=Decimal("2.0"),
                cacheWrite=Decimal("0.0"),
                cacheRead=Decimal("0.0"),
                contextWindow=128000,
                sessionQuota=Decimal("0.0"),
            )
        }

    def _make_file(self, tmp_path, name, created_dt, input_tokens, output_tokens=0):
        """Create an interaction file with timestamp and token usage."""
        f = tmp_path / f"{name}.json"
        f.write_text("{}")
        return InteractionFile(
            file_path=f,
            session_id="ses_multi",
            model_id="known-model",
            tokens=TokenUsage(input=input_tokens, output=output_tokens),
            time_data=TimeData(created=int(created_dt.timestamp() * 1000)),
        )

    def test_daily_breakdown_splits_one_session_across_interaction_dates(
        self, tmp_path
    ):
        """Daily usage should split a multi-day session by interaction date."""
        from ocmonitor.models.analytics import TimeframeAnalyzer

        day_one = datetime(2026, 5, 1, 9, 0, 0)
        day_two = datetime(2026, 5, 2, 10, 30, 0)

        session = SessionData(
            session_id="ses_multi",
            session_path=tmp_path / "ses_multi",
            files=[
                self._make_file(tmp_path, "inter_day1", day_one, 100),
                self._make_file(tmp_path, "inter_day2", day_two, 200),
            ],
        )

        daily = TimeframeAnalyzer.create_daily_breakdown([session])

        assert [d.date for d in daily] == [date(2026, 5, 1), date(2026, 5, 2)]
        assert [d.total_interactions for d in daily] == [1, 1]
        assert [d.total_tokens.input for d in daily] == [100, 200]

    def test_weekly_and_monthly_total_sessions_are_unique_across_split_days(
        self, tmp_path
    ):
        """Weekly and monthly session totals should not double count a split session."""
        from ocmonitor.models.analytics import TimeframeAnalyzer

        day_one = datetime(2026, 5, 1, 9, 0, 0)
        day_two = datetime(2026, 5, 2, 10, 30, 0)

        session = SessionData(
            session_id="ses_multi",
            session_path=tmp_path / "ses_multi",
            files=[
                self._make_file(tmp_path, "inter_week_day1", day_one, 100),
                self._make_file(tmp_path, "inter_week_day2", day_two, 200),
            ],
        )

        daily = TimeframeAnalyzer.create_daily_breakdown([session])
        weekly = TimeframeAnalyzer.create_weekly_breakdown(daily)
        monthly = TimeframeAnalyzer.create_monthly_breakdown(weekly)

        assert len(weekly) == 1
        assert weekly[0].total_sessions == 1
        assert len(monthly) == 1
        assert monthly[0].total_sessions == 1

    def test_model_breakdown_filters_by_interaction_date_not_session_start(
        self, tmp_path, pricing_data
    ):
        """Model breakdown should include only interactions in the date window."""
        from ocmonitor.models.analytics import TimeframeAnalyzer

        old_day = datetime(2026, 5, 30, 8, 0, 0)
        in_window_day = datetime(2026, 6, 2, 14, 0, 0)

        session = SessionData(
            session_id="ses_multi",
            session_path=tmp_path / "ses_multi",
            files=[
                self._make_file(tmp_path, "inter_old", old_day, 300),
                self._make_file(tmp_path, "inter_in_window", in_window_day, 700),
            ],
        )

        report = TimeframeAnalyzer.create_model_breakdown(
            [session],
            pricing_data,
            start_date=date(2026, 6, 1),
            end_date=date(2026, 6, 7),
        )

        assert len(report.model_stats) == 1
        assert report.model_stats[0].total_interactions == 1
        assert report.model_stats[0].total_tokens.input == 700

    def test_project_breakdown_filters_by_interaction_date_not_session_start(
        self, tmp_path, pricing_data
    ):
        """Project breakdown should count only in-window interactions and cost."""
        from ocmonitor.models.analytics import TimeframeAnalyzer

        old_day = datetime(2026, 5, 30, 8, 0, 0)
        in_window_day = datetime(2026, 6, 2, 14, 0, 0)

        session = SessionData(
            session_id="ses_multi",
            session_path=tmp_path / "ses_multi",
            files=[
                self._make_file(tmp_path, "project_old", old_day, 300),
                self._make_file(tmp_path, "project_in_window", in_window_day, 700),
            ],
        )

        report = TimeframeAnalyzer.create_project_breakdown(
            [session],
            pricing_data,
            start_date=date(2026, 6, 1),
            end_date=date(2026, 6, 7),
        )

        assert len(report.project_stats) == 1
        assert report.project_stats[0].total_interactions == 1
        assert report.project_stats[0].total_tokens.input == 700
        assert report.project_stats[0].total_cost == Decimal("0.0007")

    def test_project_breakdown_buckets_filtered_files_by_file_project(
        self, tmp_path, pricing_data
    ):
        """Project breakdown should bucket filtered interactions by each file's project path."""
        from ocmonitor.models.analytics import TimeframeAnalyzer

        in_window_day = datetime(2026, 6, 2, 14, 0, 0)

        a_file = self._make_file(tmp_path, "project_a", in_window_day, 300)
        b_file = self._make_file(tmp_path, "project_b", in_window_day, 700)
        a_file.project_path = "/workspace/project-a"
        b_file.project_path = "/workspace/project-b"

        session = SessionData(
            session_id="ses_multi_project",
            session_path=tmp_path / "ses_multi_project",
            files=[a_file, b_file],
        )

        report = TimeframeAnalyzer.create_project_breakdown(
            [session],
            pricing_data,
            start_date=date(2026, 6, 1),
            end_date=date(2026, 6, 7),
        )

        assert len(report.project_stats) == 2
        by_project = {p.project_name: p for p in report.project_stats}
        assert by_project["project-a"].total_tokens.input == 300
        assert by_project["project-a"].total_interactions == 1
        assert by_project["project-a"].total_sessions == 1
        assert by_project["project-b"].total_tokens.input == 700
        assert by_project["project-b"].total_interactions == 1
        assert by_project["project-b"].total_sessions == 1

    def test_model_last_used_does_not_fall_back_to_unfiltered_session_end(
        self, tmp_path, pricing_data
    ):
        """Model last_used should not leak end time from unrelated filtered files."""
        from ocmonitor.models.analytics import TimeframeAnalyzer

        model_a_created = datetime(2026, 6, 2, 10, 0, 0)
        model_b_created = datetime(2026, 6, 2, 23, 0, 0)
        model_b_completed = datetime(2026, 6, 2, 23, 5, 0)

        file_a = self._make_file(tmp_path, "model_a", model_a_created, 100)
        file_b = self._make_file(tmp_path, "model_b", model_b_created, 200)
        file_b.model_id = "other-model"
        file_b.time_data = TimeData(
            created=int(model_b_created.timestamp() * 1000),
            completed=int(model_b_completed.timestamp() * 1000),
        )

        session = SessionData(
            session_id="ses_model_last_used",
            session_path=tmp_path / "ses_model_last_used",
            files=[file_a, file_b],
        )

        report = TimeframeAnalyzer.create_model_breakdown(
            [session],
            pricing_data,
            start_date=date(2026, 6, 1),
            end_date=date(2026, 6, 7),
        )

        by_model = {m.display_model: m for m in report.model_stats}
        assert by_model["known-model"].last_used == session.start_time
        assert by_model["known-model"].last_used != session.end_time

    def test_model_times_fall_back_to_session_start_when_file_timestamps_missing(
        self, tmp_path, pricing_data
    ):
        """Model first/last used should fall back to session start for timestamp-less files."""
        from ocmonitor.models.analytics import TimeframeAnalyzer

        anchor_created = datetime(2026, 6, 2, 9, 0, 0)
        anchor_completed = datetime(2026, 6, 2, 9, 5, 0)

        missing = tmp_path / "model_missing_time.json"
        missing.write_text("{}")
        file_missing = InteractionFile(
            file_path=missing,
            session_id="ses_model_fallback",
            model_id="known-model",
            tokens=TokenUsage(input=100),
            time_data=None,
        )

        file_anchor = self._make_file(tmp_path, "model_anchor", anchor_created, 1)
        file_anchor.model_id = "other-model"
        file_anchor.time_data = TimeData(
            created=int(anchor_created.timestamp() * 1000),
            completed=int(anchor_completed.timestamp() * 1000),
        )

        session = SessionData(
            session_id="ses_model_fallback",
            session_path=tmp_path / "ses_model_fallback",
            files=[file_missing, file_anchor],
        )

        report = TimeframeAnalyzer.create_model_breakdown(
            [session],
            pricing_data,
            start_date=date(2026, 6, 1),
            end_date=date(2026, 6, 7),
        )

        by_model = {m.display_model: m for m in report.model_stats}
        assert by_model["known-model"].first_used == session.start_time
        assert by_model["known-model"].last_used == session.start_time

    def test_project_last_activity_does_not_fall_back_to_unfiltered_session_end(
        self, tmp_path, pricing_data
    ):
        """Project last_activity should not leak end time from other project files."""
        from ocmonitor.models.analytics import TimeframeAnalyzer

        project_a_created = datetime(2026, 6, 2, 10, 0, 0)
        project_b_created = datetime(2026, 6, 2, 23, 0, 0)
        project_b_completed = datetime(2026, 6, 2, 23, 5, 0)

        file_a = self._make_file(tmp_path, "project_last_a", project_a_created, 100)
        file_b = self._make_file(tmp_path, "project_last_b", project_b_created, 200)
        file_a.project_path = "/workspace/project-a"
        file_b.project_path = "/workspace/project-b"
        file_b.time_data = TimeData(
            created=int(project_b_created.timestamp() * 1000),
            completed=int(project_b_completed.timestamp() * 1000),
        )

        session = SessionData(
            session_id="ses_project_last",
            session_path=tmp_path / "ses_project_last",
            files=[file_a, file_b],
        )

        report = TimeframeAnalyzer.create_project_breakdown(
            [session],
            pricing_data,
            start_date=date(2026, 6, 1),
            end_date=date(2026, 6, 7),
        )

        by_project = {p.project_name: p for p in report.project_stats}
        assert by_project["project-a"].last_activity == session.start_time
        assert by_project["project-a"].last_activity != session.end_time

    def test_project_times_fall_back_to_session_start_when_file_timestamps_missing(
        self, tmp_path, pricing_data
    ):
        """Project first/last activity should fall back to session start for timestamp-less files."""
        from ocmonitor.models.analytics import TimeframeAnalyzer

        anchor_created = datetime(2026, 6, 2, 9, 0, 0)
        anchor_completed = datetime(2026, 6, 2, 9, 5, 0)

        missing = tmp_path / "project_missing_time.json"
        missing.write_text("{}")
        file_missing = InteractionFile(
            file_path=missing,
            session_id="ses_project_fallback",
            model_id="known-model",
            tokens=TokenUsage(input=100),
            project_path="/workspace/project-a",
            time_data=None,
        )

        file_anchor = self._make_file(tmp_path, "project_anchor", anchor_created, 1)
        file_anchor.project_path = "/workspace/project-b"
        file_anchor.time_data = TimeData(
            created=int(anchor_created.timestamp() * 1000),
            completed=int(anchor_completed.timestamp() * 1000),
        )

        session = SessionData(
            session_id="ses_project_fallback",
            session_path=tmp_path / "ses_project_fallback",
            files=[file_missing, file_anchor],
        )

        report = TimeframeAnalyzer.create_project_breakdown(
            [session],
            pricing_data,
            start_date=date(2026, 6, 1),
            end_date=date(2026, 6, 7),
        )

        by_project = {p.project_name: p for p in report.project_stats}
        assert by_project["project-a"].first_activity == session.start_time
        assert by_project["project-a"].last_activity == session.start_time

    def test_filter_sessions_by_date_keeps_only_in_window_interactions(self, tmp_path):
        """Session date filter should retain only interactions that match the date range."""
        from ocmonitor.services.session_analyzer import SessionAnalyzer

        old_day = datetime(2026, 5, 30, 8, 0, 0)
        in_window_day = datetime(2026, 6, 2, 14, 0, 0)

        session = SessionData(
            session_id="ses_multi",
            session_path=tmp_path / "ses_multi",
            files=[
                self._make_file(tmp_path, "filter_old", old_day, 300),
                self._make_file(tmp_path, "filter_in_window", in_window_day, 700),
            ],
        )

        analyzer = SessionAnalyzer(pricing_data={})
        filtered = analyzer.filter_sessions_by_date(
            [session],
            start_date=date(2026, 6, 1),
            end_date=date(2026, 6, 7),
        )

        assert len(filtered) == 1
        assert len(filtered[0].files) == 1
        assert filtered[0].files[0].tokens.input == 700

    def test_filter_sessions_by_date_falls_back_to_session_start_for_missing_timestamps(
        self, tmp_path
    ):
        """Date filtering should fall back to session start when interaction timestamp is missing."""
        from ocmonitor.services.session_analyzer import SessionAnalyzer

        in_window_day = datetime(2026, 6, 2, 14, 0, 0)
        session_start = int(in_window_day.timestamp() * 1000)

        f1 = tmp_path / "missing_time.json"
        f2 = tmp_path / "session_anchor.json"
        f1.write_text("{}")
        f2.write_text("{}")

        session = SessionData(
            session_id="ses_missing",
            session_path=tmp_path / "ses_missing",
            files=[
                InteractionFile(
                    file_path=f1,
                    session_id="ses_missing",
                    model_id="known-model",
                    tokens=TokenUsage(input=10),
                    time_data=None,
                ),
                InteractionFile(
                    file_path=f2,
                    session_id="ses_missing",
                    model_id="known-model",
                    tokens=TokenUsage(input=1),
                    time_data=TimeData(created=session_start),
                ),
            ],
        )

        analyzer = SessionAnalyzer(pricing_data={})
        filtered = analyzer.filter_sessions_by_date(
            [session],
            start_date=date(2026, 6, 1),
            end_date=date(2026, 6, 7),
        )

        assert len(filtered) == 1
        assert len(filtered[0].files) == 2


class TestReasoningTokensAndCostRecalculation:
    """Behavior tests for V2 reasoning token ingestion, cost recalculation, and serialization guard."""

    def _pricing(self):
        return {
            "anthropic/claude-sonnet-4-5": ModelPricing(
                input=Decimal("3.0"),
                output=Decimal("15.0"),
                cacheWrite=Decimal("3.75"),
                cacheRead=Decimal("0.30"),
                contextWindow=200000,
                sessionQuota=Decimal("10.0"),
            )
        }

    def test_file_ingestion_and_recalculation_charges_reasoning_at_output_rate_without_serializing_reasoning(
        self, tmp_path
    ):
        import json
        from ocmonitor.utils.file_utils import FileProcessor

        msg_file = tmp_path / "msg_v2.json"
        msg_file.write_text(
            json.dumps(
                {
                    "role": "assistant",
                    "model": {"providerID": "anthropic", "id": "claude-sonnet-4-5"},
                    "cost": 0.025,
                    "tokens": {
                        "input": 1000,
                        "output": 300,
                        "reasoning": 200,
                        "cache": {"read": 500, "write": 100},
                    },
                    "time": {"created": 1000, "completed": 2000},
                    "finish": "stop",
                }
            )
        )

        interaction = FileProcessor.parse_interaction_file(msg_file, "ses_1")
        assert interaction is not None
        assert interaction.tokens.input == 1000
        assert interaction.tokens.output == 300
        assert interaction.tokens.reasoning == 200
        assert interaction.tokens.cache_read == 500
        assert interaction.tokens.cache_write == 100
        assert interaction.tokens.total == 1900
        assert interaction.tokens.model_dump() == {
            "input": 1000,
            "output": 300,
            "cache_write": 100,
            "cache_read": 500,
            "total": 1900,
        }

        pricing = self._pricing()
        # Positive stored cost is used when force_recalculate=False
        assert interaction.calculate_cost(pricing, force_recalculate=False) == Decimal("0.025")
        # Recalculated cost bills (output 300 + reasoning 200) at $15/1M:
        # (1000*3 + 500*15 + 500*0.30 + 100*3.75) / 1_000_000 = 0.011025
        assert interaction.calculate_cost(pricing, force_recalculate=True) == Decimal("0.011025")

        session = SessionData(session_id="ses_1", session_path=tmp_path, files=[interaction])
        assert session.total_tokens.reasoning == 200
        assert session.total_tokens.model_dump() == {
            "input": 1000,
            "output": 300,
            "cache_write": 100,
            "cache_read": 500,
            "total": 1900,
        }
        assert (interaction.tokens + TokenUsage(input=10, output=5, reasoning=30)).reasoning == 230

    def test_legacy_message_without_reasoning_keeps_four_bucket_cost(self, tmp_path):
        import json
        from ocmonitor.utils.file_utils import FileProcessor

        msg_file = tmp_path / "msg_v1.json"
        msg_file.write_text(
            json.dumps(
                {
                    "role": "assistant",
                    "modelID": "claude-sonnet-4-5",
                    "providerID": "anthropic",
                    "tokens": {
                        "input": 1000,
                        "output": 300,
                        "cache": {"read": 500, "write": 100},
                    },
                }
            )
        )

        interaction = FileProcessor.parse_interaction_file(msg_file, "ses_legacy")
        assert interaction is not None
        assert interaction.tokens.reasoning == 0
        # (1000*3 + 300*15 + 500*0.30 + 100*3.75) / 1_000_000 = 0.008025
        assert interaction.calculate_cost(self._pricing(), force_recalculate=False) == Decimal("0.008025")


class TestCopilotWriteOmissionAndContextTierPricing:
    """Tests for Copilot cache_write omission correction and context-tier rate selection."""

    def test_sampled_copilot_opus_5_5_write_omission_is_corrected_without_mutating_raw_data(
        self, tmp_path
    ):
        from ocmonitor.config import ConfigManager

        pricing = ConfigManager().load_pricing_data(no_remote=True)
        f = tmp_path / "copilot_opus.json"
        f.write_text("{}")

        raw_payload = {"cost": 0.010636}
        interaction = InteractionFile(
            file_path=f,
            session_id="ses_copilot",
            model_id="claude-opus-5.5",
            provider_id="github-copilot",
            tokens=TokenUsage(
                input=4,
                output=427,
                reasoning=104,
                cache_read=0,
                cache_write=125978,
            ),
            raw_data=raw_payload,
        )

        # Subtotal without write = (4*4 + (427+104)*20 + 0*0.20) / 1M = 0.010636
        # Write fee = 125978 * 5 / 1M = 0.629890 -> corrected = 0.640526
        first = interaction.calculate_cost(pricing, force_recalculate=False)
        second = interaction.calculate_cost(pricing, force_recalculate=False)
        recalculated = interaction.calculate_cost(pricing, force_recalculate=True)

        assert first == Decimal("0.640526")
        assert second == Decimal("0.640526")
        assert recalculated == Decimal("0.640526")
        assert interaction.raw_data["cost"] == 0.010636

    def test_full_or_unmatched_or_invalid_costs_are_never_heuristically_adjusted(
        self, tmp_path
    ):
        from ocmonitor.config import ConfigManager

        pricing = ConfigManager().load_pricing_data(no_remote=True)
        f = tmp_path / "copilot_cases.json"
        f.write_text("{}")
        tokens = TokenUsage(
            input=4,
            output=427,
            reasoning=104,
            cache_read=0,
            cache_write=125978,
        )

        # Already full stored cost (.640526) stays .640526
        full_inter = InteractionFile(
            file_path=f,
            session_id="ses_copilot",
            model_id="claude-opus-5.5",
            provider_id="github-copilot",
            tokens=tokens,
            raw_data={"cost": 0.640526},
        )
        assert full_inter.calculate_cost(pricing) == Decimal("0.640526")

        # Unmatched / discounted positive stored cost (< full, != subtotal) stays unchanged
        discounted_inter = InteractionFile(
            file_path=f,
            session_id="ses_copilot",
            model_id="claude-opus-5.5",
            provider_id="github-copilot",
            tokens=tokens,
            raw_data={"cost": 0.005},
        )
        assert discounted_inter.calculate_cost(pricing) == Decimal("0.005")

        # Unknown Copilot model positive stored cost stays unchanged
        unknown_inter = InteractionFile(
            file_path=f,
            session_id="ses_copilot",
            model_id="unknown-copilot-model",
            provider_id="github-copilot",
            tokens=tokens,
            raw_data={"cost": 0.010636},
        )
        assert unknown_inter.calculate_cost(pricing) == Decimal("0.010636")

        # Negative / invalid / boolean stored costs do not crash or apply heuristic write addition
        for bad_cost in (-0.010636, "not-a-number", True, float("nan")):
            bad_inter = InteractionFile(
                file_path=f,
                session_id="ses_copilot",
                model_id="unknown-copilot-model",
                provider_id="github-copilot",
                tokens=tokens,
                raw_data={"cost": bad_cost},
            )
            assert bad_inter.calculate_cost(pricing) == Decimal("0.0")

    def test_cross_provider_fallback_cannot_trigger_copilot_write_correction(
        self, tmp_path
    ):
        f = tmp_path / "cross_prov.json"
        f.write_text("{}")
        tokens = TokenUsage(
            input=4,
            output=427,
            reasoning=104,
            cache_read=0,
            cache_write=125978,
        )

        # Only anthropic and bare pricing exist; no github-copilot/claude-opus-5.5 entry
        non_copilot_pricing = {
            "anthropic/claude-opus-5.5": ModelPricing(
                input=Decimal("4.0"),
                output=Decimal("20.0"),
                cacheWrite=Decimal("5.0"),
                cacheRead=Decimal("0.20"),
                contextWindow=1000000,
                sessionQuota=Decimal("5.0"),
            ),
            "claude-opus-5.5": ModelPricing(
                input=Decimal("4.0"),
                output=Decimal("20.0"),
                cacheWrite=Decimal("5.0"),
                cacheRead=Decimal("0.20"),
                contextWindow=1000000,
                sessionQuota=Decimal("5.0"),
            ),
        }
        copilot_inter = InteractionFile(
            file_path=f,
            session_id="ses_1",
            model_id="claude-opus-5.5",
            provider_id="github-copilot",
            tokens=tokens,
            raw_data={"cost": 0.010636},
        )
        assert copilot_inter.calculate_cost(non_copilot_pricing) == Decimal("0.010636")

        # Non-copilot provider with github-copilot pricing present must not trigger correction
        copilot_only_pricing = {
            "github-copilot/claude-opus-5.5": non_copilot_pricing[
                "anthropic/claude-opus-5.5"
            ]
        }
        for prov in ("anthropic", None):
            other_inter = InteractionFile(
                file_path=f,
                session_id="ses_1",
                model_id="claude-opus-5.5",
                provider_id=prov,
                tokens=tokens,
                raw_data={"cost": 0.010636},
            )
            assert other_inter.calculate_cost(copilot_only_pricing) == Decimal(
                "0.010636"
            )

    def test_context_tier_exact_threshold_and_plus_one_across_providers_and_free_models(
        self, tmp_path
    ):
        from ocmonitor.config import ConfigManager

        pricing = ConfigManager().load_pricing_data(no_remote=True)
        f = tmp_path / "tier_test.json"
        f.write_text("{}")

        # 1. github-copilot/claude-haiku-5.5: threshold 100,000
        # Base: .1 / .5 / read .01 / write .125; >100k: .5 / 2.5 / read .05 / write .625
        # Output + reasoning (50,000) must NOT push context_tokens (100,000) over threshold
        haiku_at_threshold = InteractionFile(
            file_path=f,
            session_id="ses_t",
            model_id="claude-haiku-5.5",
            provider_id="github-copilot",
            tokens=TokenUsage(
                input=50000,
                cache_read=30000,
                cache_write=20000,
                output=40000,
                reasoning=10000,
            ),
            raw_data={"cost": 0},
        )
        # (50000*0.1 + 50000*0.5 + 30000*0.01 + 20000*0.125) / 1M = (5000 + 25000 + 300 + 2500)/1M = 0.0328
        assert haiku_at_threshold.calculate_cost(pricing) == Decimal("0.0328")

        haiku_over_threshold = InteractionFile(
            file_path=f,
            session_id="ses_t",
            model_id="claude-haiku-5.5",
            provider_id="github-copilot",
            tokens=TokenUsage(
                input=50001,
                cache_read=30000,
                cache_write=20000,
                output=40000,
                reasoning=10000,
            ),
            raw_data={"cost": 0},
        )
        # (50001*0.5 + 50000*2.5 + 30000*0.05 + 20000*0.625) / 1M = (25000.5 + 125000 + 1500 + 12500)/1M = 0.1640005
        assert haiku_over_threshold.calculate_cost(pricing) == Decimal("0.1640005")

        # 2. github-copilot/gpt-6.1-sol: threshold 272,000
        # Base: 2 / 10 / read 0.1 / write 2.5; >272k: 4 / 15 / read 0.2 / write 5
        sol_at_272k = InteractionFile(
            file_path=f,
            session_id="ses_t",
            model_id="gpt-6.1-sol",
            provider_id="github-copilot",
            tokens=TokenUsage(
                input=200000, cache_read=72000, cache_write=0, output=1000
            ),
            raw_data={"cost": 0},
        )
        # (200000*2 + 1000*10 + 72000*0.1) / 1M = (400000 + 10000 + 7200)/1M = 0.4172
        assert sol_at_272k.calculate_cost(pricing) == Decimal("0.4172")

        sol_over_272k = InteractionFile(
            file_path=f,
            session_id="ses_t",
            model_id="gpt-6.1-sol",
            provider_id="github-copilot",
            tokens=TokenUsage(
                input=200001, cache_read=72000, cache_write=0, output=1000
            ),
            raw_data={"cost": 0},
        )
        # (200001*4 + 1000*15 + 72000*0.2) / 1M = (800004 + 15000 + 14400)/1M = 0.829404
        assert sol_over_272k.calculate_cost(pricing) == Decimal("0.829404")

        # 3. Provider-specific threshold: gpt-5.6-luna at 250,000 context tokens
        # github-copilot threshold is 200,000 (tier: 0.4/1.8/0.04/0.5) vs openai threshold 272,000 (base: 0.2/1.2/0.02/0)
        copilot_luna = InteractionFile(
            file_path=f,
            session_id="ses_t",
            model_id="gpt-5.6-luna",
            provider_id="github-copilot",
            tokens=TokenUsage(input=250000, output=1000),
            raw_data={"cost": 0},
        )
        openai_luna = InteractionFile(
            file_path=f,
            session_id="ses_t",
            model_id="gpt-5.6-luna",
            provider_id="openai",
            tokens=TokenUsage(input=250000, output=1000),
            raw_data={"cost": 0},
        )
        assert copilot_luna.calculate_cost(pricing) == Decimal("0.1018")
        assert openai_luna.calculate_cost(pricing) == Decimal("0.0512")

        # 4. Known free models remain 0
        for free_prov, free_mod in (
            ("opencode", "big-pickle"),
            ("xai", "grok-code-fast-1"),
            ("openai", "gpt-5-nano"),
        ):
            free_inter = InteractionFile(
                file_path=f,
                session_id="ses_free",
                model_id=free_mod,
                provider_id=free_prov,
                tokens=TokenUsage(input=50000, output=10000, cache_write=5000),
                raw_data={"cost": 0},
            )
            assert free_inter.calculate_cost(pricing) == Decimal("0.0")


class TestAggregateReasoningPreservation:
    """Tests that workflow, daily/weekly/monthly, model/project breakdown, and session summary aggregates preserve internal reasoning without altering serialized token keys."""

    def test_workflow_and_analytics_aggregates_preserve_reasoning_and_serialized_token_schema(
        self, tmp_path
    ):
        from ocmonitor.models.analytics import TimeframeAnalyzer
        from ocmonitor.models.workflow import SessionWorkflow
        from ocmonitor.services.session_analyzer import SessionAnalyzer

        f1 = tmp_path / "m1.json"
        f2 = tmp_path / "m2.json"
        f1.write_text("{}")
        f2.write_text("{}")

        day_ts = int(datetime(2026, 6, 10, 12, 0, 0).timestamp() * 1000)

        inter_main = InteractionFile(
            file_path=f1,
            session_id="ses_main",
            model_id="claude-sonnet-4.5",
            provider_id="anthropic",
            tokens=TokenUsage(
                input=1000, output=300, reasoning=150, cache_read=200, cache_write=50
            ),
            time_data=TimeData(created=day_ts, completed=day_ts + 1000),
            project_path="/workspace/proj_a",
            raw_data={"cost": 0},
        )
        inter_sub = InteractionFile(
            file_path=f2,
            session_id="ses_sub",
            model_id="claude-sonnet-4.5",
            provider_id="anthropic",
            tokens=TokenUsage(
                input=500, output=100, reasoning=75, cache_read=100, cache_write=25
            ),
            time_data=TimeData(created=day_ts + 2000, completed=day_ts + 3000),
            project_path="/workspace/proj_a",
            raw_data={"cost": 0},
        )

        main_session = SessionData(
            session_id="ses_main",
            session_path=tmp_path,
            files=[inter_main],
        )
        sub_session = SessionData(
            session_id="ses_sub",
            session_path=tmp_path,
            parent_id="ses_main",
            is_sub_agent=True,
            files=[inter_sub],
        )
        sessions = [main_session, sub_session]

        expected_dump = {
            "input": 1500,
            "output": 400,
            "cache_write": 75,
            "cache_read": 300,
            "total": 2275,
        }

        # 1. SessionWorkflow.total_tokens
        workflow = SessionWorkflow(
            workflow_id="ses_main",
            main_session=main_session,
            sub_agent_sessions=[sub_session],
        )
        assert workflow.total_tokens.reasoning == 225
        assert workflow.total_tokens.model_dump() == expected_dump

        # 2. DailyUsage / WeeklyUsage / MonthlyUsage
        daily = TimeframeAnalyzer.create_daily_breakdown(sessions)
        assert len(daily) == 1
        assert daily[0].total_tokens.reasoning == 225
        assert daily[0].total_tokens.model_dump() == expected_dump

        weekly = TimeframeAnalyzer.create_weekly_breakdown(daily)
        assert len(weekly) == 1
        assert weekly[0].total_tokens.reasoning == 225
        assert weekly[0].total_tokens.model_dump() == expected_dump

        monthly = TimeframeAnalyzer.create_monthly_breakdown(weekly)
        assert len(monthly) == 1
        assert monthly[0].total_tokens.reasoning == 225
        assert monthly[0].total_tokens.model_dump() == expected_dump

        # 3. ModelBreakdownReport (per-model and report total_tokens) & ProjectBreakdownReport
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
        model_report = TimeframeAnalyzer.create_model_breakdown(sessions, pricing)
        assert len(model_report.model_stats) == 1
        assert model_report.model_stats[0].total_tokens.reasoning == 225
        assert model_report.model_stats[0].total_tokens.model_dump() == expected_dump
        assert model_report.total_tokens.reasoning == 225
        assert model_report.total_tokens.model_dump() == expected_dump

        project_report = TimeframeAnalyzer.create_project_breakdown(sessions, pricing)
        assert len(project_report.project_stats) == 1
        assert project_report.project_stats[0].total_tokens.reasoning == 225
        assert project_report.total_tokens.reasoning == 225
        assert project_report.total_tokens.model_dump() == expected_dump

        # 4. SessionAnalyzer.get_sessions_summary
        analyzer = SessionAnalyzer(pricing_data=pricing)
        summary = analyzer.get_sessions_summary(sessions)
        assert summary["total_tokens"].reasoning == 225
        assert summary["total_tokens"].model_dump() == expected_dump


class TestModelBreakdownTotalSessions:
    """Tests for deduplicated total_sessions on ModelBreakdownReport."""

    def test_create_model_breakdown_deduplicates_multi_model_sessions(self, tmp_path):
        """A session using two models increments each model row but counts once in report.total_sessions."""
        from ocmonitor.models.analytics import TimeframeAnalyzer

        f1 = tmp_path / "s1_a.json"
        f2 = tmp_path / "s1_b.json"
        f3 = tmp_path / "s2_a.json"
        for f in (f1, f2, f3):
            f.write_text("{}")

        ses_1 = SessionData(
            session_id="ses_1",
            session_path=tmp_path,
            files=[
                InteractionFile(
                    file_path=f1,
                    session_id="ses_1",
                    provider_id="anthropic",
                    model_id="claude-sonnet-4.5",
                    tokens=TokenUsage(input=100, cache_read=300),
                    raw_data={"cost": 0.50},
                ),
                InteractionFile(
                    file_path=f2,
                    session_id="ses_1",
                    provider_id="openai",
                    model_id="gpt-4o",
                    tokens=TokenUsage(input=200),
                    raw_data={"cost": 0.25},
                ),
            ],
        )
        ses_2 = SessionData(
            session_id="ses_2",
            session_path=tmp_path,
            files=[
                InteractionFile(
                    file_path=f3,
                    session_id="ses_2",
                    provider_id="anthropic",
                    model_id="claude-sonnet-4.5",
                    tokens=TokenUsage(input=50, cache_read=50),
                    raw_data={"cost": 0.30},
                )
            ],
        )

        report = TimeframeAnalyzer.create_model_breakdown([ses_1, ses_2], pricing_data={})

        by_model = {m.display_model: m.total_sessions for m in report.model_stats}
        assert by_model == {"anthropic/claude-sonnet-4.5": 2, "openai/gpt-4o": 1}
        assert report.total_sessions == 2

    def test_create_model_breakdown_counts_only_date_matched_sessions(self, tmp_path):
        """Out-of-window and empty sessions are excluded from report.total_sessions."""
        from ocmonitor.models.analytics import TimeframeAnalyzer

        in_ts = int(datetime(2026, 6, 5, 10, 0, 0).timestamp() * 1000)
        out_ts = int(datetime(2026, 5, 1, 10, 0, 0).timestamp() * 1000)
        f_in = tmp_path / "in.json"
        f_out = tmp_path / "out.json"
        f_in.write_text("{}")
        f_out.write_text("{}")

        ses_in = SessionData(
            session_id="ses_in",
            session_path=tmp_path,
            files=[
                InteractionFile(
                    file_path=f_in,
                    session_id="ses_in",
                    model_id="model-a",
                    tokens=TokenUsage(input=100),
                    time_data=TimeData(created=in_ts),
                )
            ],
        )
        ses_out = SessionData(
            session_id="ses_out",
            session_path=tmp_path,
            files=[
                InteractionFile(
                    file_path=f_out,
                    session_id="ses_out",
                    model_id="model-a",
                    tokens=TokenUsage(input=100),
                    time_data=TimeData(created=out_ts),
                )
            ],
        )
        ses_empty = SessionData(session_id="ses_empty", session_path=tmp_path, files=[])

        report = TimeframeAnalyzer.create_model_breakdown(
            [ses_in, ses_out, ses_empty],
            pricing_data={},
            start_date=date(2026, 6, 1),
            end_date=date(2026, 6, 10),
        )
        assert report.total_sessions == 1

        empty_report = TimeframeAnalyzer.create_model_breakdown(
            [ses_out, ses_empty],
            pricing_data={},
            start_date=date(2026, 6, 1),
            end_date=date(2026, 6, 10),
        )
        assert empty_report.total_sessions == 0

    def test_model_breakdown_report_defaults_total_sessions_to_none(self):
        """Direct ModelBreakdownReport construction keeps total_sessions optional."""
        from ocmonitor.models.analytics import ModelBreakdownReport

        report = ModelBreakdownReport(timeframe="all")
        assert report.total_sessions is None




