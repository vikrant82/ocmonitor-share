"""Behavioral tests for ReportGenerator daily (-b) and models CLI views."""

import json
from datetime import datetime
from io import StringIO
from pathlib import Path

import pytest
from rich.console import Console

from ocmonitor.config import ConfigManager
from ocmonitor.services.report_generator import ReportGenerator
from ocmonitor.services.session_analyzer import SessionAnalyzer
from ocmonitor.ui.theme import get_theme


@pytest.fixture
def isolated_storage(tmp_path, monkeypatch):
    """Isolate OpenCode storage and config environment in a temporary directory."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(
        "ocmonitor.config.config_manager",
        ConfigManager(config_path=str(tmp_path / "nonexistent.toml")),
    )
    return tmp_path


def _make_console_and_generator(pricing_data=None):
    buf = StringIO()
    console = Console(file=buf, width=260, theme=get_theme(), color_system=None)
    analyzer = SessionAnalyzer(pricing_data=pricing_data or {})
    generator = ReportGenerator(analyzer=analyzer, console=console)
    return generator, buf


def _parse_rich_table_rows(rendered: str) -> list[list[str]]:
    rows = []
    for raw_line in rendered.splitlines():
        normalized = raw_line.replace("┃", "│")
        if "│" in normalized:
            rows.append([cell.strip() for cell in normalized.strip("│").split("│")])
    return rows


def _write_xdg_sessions(tmp_path: Path, sessions_spec: dict[str, list[dict]]) -> Path:
    messages_dir = tmp_path / "opencode" / "storage" / "message"
    messages_dir.mkdir(parents=True)
    for session_id, interactions in sessions_spec.items():
        ses_dir = messages_dir / session_id
        ses_dir.mkdir()
        for idx, payload in enumerate(interactions, 1):
            (ses_dir / f"msg_{idx:04d}.json").write_text(json.dumps(payload))
    return messages_dir


class TestDailyBreakdownTableDisplay:
    """Tests for ReportGenerator.generate_daily_report with and without breakdown."""

    def test_daily_breakdown_renders_day_and_subrow_cache_hits_and_deduplicated_totals(
        self, isolated_storage
    ):
        """Daily -b shows Cache Hit on date and model rows plus deduplicated, token-weighted TOTALS."""
        day1_ms = int(datetime(2026, 6, 1, 10, 0, 0).timestamp() * 1000)
        day2_ms = int(datetime(2026, 6, 2, 11, 0, 0).timestamp() * 1000)

        messages_dir = _write_xdg_sessions(
            isolated_storage,
            {
                "ses_shared": [
                    {
                        "providerID": "anthropic",
                        "modelID": "claude-sonnet-4.5",
                        "cost": 0.60,
                        "tokens": {
                            "input": 100,
                            "output": 200,
                            "cache": {"read": 900, "write": 0},
                        },
                        "time": {"created": day1_ms, "completed": day1_ms + 2000},
                    },
                    {
                        "providerID": "google",
                        "modelID": "gemini-2.5-pro",
                        "cost": 0.10,
                        "tokens": {
                            "input": 0,
                            "output": 150,
                            "cache": {"read": 0, "write": 0},
                        },
                        "time": {
                            "created": day1_ms + 3000,
                            "completed": day1_ms + 5000,
                        },
                    },
                    {
                        "providerID": "anthropic",
                        "modelID": "claude-sonnet-4.5",
                        "cost": 0.50,
                        "tokens": {
                            "input": 300,
                            "output": 100,
                            "cache": {"read": 100, "write": 100},
                        },
                        "time": {"created": day2_ms, "completed": day2_ms + 2000},
                    },
                ],
                "ses_day1_only": [
                    {
                        "providerID": "openai",
                        "modelID": "gpt-4o",
                        "cost": 0.30,
                        "tokens": {
                            "input": 100,
                            "output": 50,
                            "cache": {"read": 0, "write": 0},
                        },
                        "time": {
                            "created": day1_ms + 6000,
                            "completed": day1_ms + 8000,
                        },
                    }
                ],
            },
        )

        generator, buf = _make_console_and_generator()
        generator.generate_daily_report(
            str(messages_dir), output_format="table", breakdown=True
        )
        rows = _parse_rich_table_rows(buf.getvalue())

        # Day 1: prompt = 100 + 900 + 100 = 1,100; cache_read = 900 -> 81.8%; 1,500 / $1.00 = 1,500
        # Day 2: prompt = 300 + 100 + 100 = 500; cache_read = 100 -> 20.0%; 600 / $0.50 = 1,200
        # TOTALS: deduplicated sessions = 2 (not 2+1=3), weighted hit = 1000 / 1600 = 62.5%, 2,100 / $1.50 = 1,400
        assert rows == [
            [
                "Date / Model",
                "Sessions",
                "Interactions",
                "Input",
                "Output",
                "Cache Read",
                "Cache Write",
                "Total Tokens",
                "Cache Hit",
                "Cost",
                "Avg Tokens/$",
            ],
            [
                "2026-06-01",
                "2",
                "3",
                "200",
                "400",
                "900",
                "0",
                "1,500",
                "81.8%",
                "$1.00",
                "1,500",
            ],
            [
                "↳ anthropic/claude-sonnet-4.5",
                "1",
                "1",
                "100",
                "200",
                "900",
                "0",
                "1,200",
                "90.0%",
                "$0.60",
                "2,000",
            ],
            [
                "↳ openai/gpt-4o",
                "1",
                "1",
                "100",
                "50",
                "0",
                "0",
                "150",
                "0.0%",
                "$0.30",
                "500",
            ],
            [
                "↳ google/gemini-2.5-pro",
                "1",
                "1",
                "0",
                "150",
                "0",
                "0",
                "150",
                "N/A",
                "$0.10",
                "1,500",
            ],
            [
                "2026-06-02",
                "1",
                "1",
                "300",
                "100",
                "100",
                "100",
                "600",
                "20.0%",
                "$0.50",
                "1,200",
            ],
            [
                "↳ anthropic/claude-sonnet-4.5",
                "1",
                "1",
                "300",
                "100",
                "100",
                "100",
                "600",
                "20.0%",
                "$0.50",
                "1,200",
            ],
            [
                "TOTALS",
                "2",
                "4",
                "500",
                "500",
                "1,000",
                "100",
                "2,100",
                "62.5%",
                "$1.50",
                "1,400",
            ],
        ]

    def test_daily_breakdown_zero_cost_rows_and_totals_render_na_for_avg_tokens_per_dollar(
        self, isolated_storage
    ):
        """Zero-cost rows and all-free TOTALS render N/A in Avg Tokens/$ without division errors."""
        day1_ms = int(datetime(2026, 6, 1, 10, 0, 0).timestamp() * 1000)
        messages_dir = _write_xdg_sessions(
            isolated_storage,
            {
                "ses_free": [
                    {
                        "providerID": "ollama",
                        "modelID": "qwen3-coder",
                        "cost": 0.0,
                        "tokens": {
                            "input": 400,
                            "output": 600,
                            "cache": {"read": 0, "write": 0},
                        },
                        "time": {"created": day1_ms, "completed": day1_ms + 2000},
                    }
                ]
            },
        )

        generator, buf = _make_console_and_generator()
        generator.generate_daily_report(
            str(messages_dir), output_format="table", breakdown=True
        )
        rows = _parse_rich_table_rows(buf.getvalue())

        assert rows[1][-2:] == ["$0.00", "N/A"]
        assert rows[2][-2:] == ["$0.00", "N/A"]
        assert rows[3][0] == "TOTALS"
        assert rows[3][-2:] == ["$0.00", "N/A"]

    def test_daily_breakdown_avg_tokens_per_dollar_uses_usd_cost_and_half_up_rounding(
        self, isolated_storage
    ):
        """Avg Tokens/$ divides by USD cost (not converted display currency) and rounds half-up."""
        from decimal import Decimal

        from ocmonitor.utils.currency import CurrencyConverter

        day1_ms = int(datetime(2026, 6, 1, 10, 0, 0).timestamp() * 1000)
        messages_dir = _write_xdg_sessions(
            isolated_storage,
            {
                "ses_gbp": [
                    {
                        "providerID": "openai",
                        "modelID": "gpt-4o",
                        "cost": 2.00,
                        "tokens": {
                            "input": 2000,
                            "output": 1001,
                            "cache": {"read": 0, "write": 0},
                        },
                        "time": {"created": day1_ms, "completed": day1_ms + 2000},
                    }
                ]
            },
        )

        buf = StringIO()
        console = Console(file=buf, width=260, theme=get_theme(), color_system=None)
        analyzer = SessionAnalyzer(pricing_data={})
        converter = CurrencyConverter(
            code="GBP", symbol="£", rate=Decimal("0.80")
        )
        generator = ReportGenerator(
            analyzer=analyzer, console=console, currency_converter=converter
        )

        generator.generate_daily_report(
            str(messages_dir), output_format="table", breakdown=True
        )
        rows = _parse_rich_table_rows(buf.getvalue())

        # 3,001 tokens / $2.00 USD = 1,500.5 -> 1,501 (half-up; GBP display is £1.60)
        assert rows[1][-2:] == ["£1.60", "1,501"]
        assert rows[2][-2:] == ["£1.60", "1,501"]
        assert rows[3][-2:] == ["£1.60", "1,501"]

    def test_daily_default_without_breakdown_leaves_table_untouched(
        self, isolated_storage
    ):
        """Calling generate_daily_report with breakdown=False does not add Cache Hit or Avg Tokens/$."""
        day1_ms = int(datetime(2026, 6, 1, 10, 0, 0).timestamp() * 1000)
        messages_dir = _write_xdg_sessions(
            isolated_storage,
            {
                "ses_1": [
                    {
                        "providerID": "anthropic",
                        "modelID": "claude-sonnet-4.5",
                        "cost": 0.50,
                        "tokens": {
                            "input": 100,
                            "output": 50,
                            "cache": {"read": 300, "write": 0},
                        },
                        "time": {"created": day1_ms, "completed": day1_ms + 2000},
                    }
                ]
            },
        )
        generator, buf = _make_console_and_generator()

        generator.generate_daily_report(
            str(messages_dir), output_format="table", breakdown=False
        )
        rendered = buf.getvalue()

        assert "Cache Hit" not in rendered
        assert "Avg Tokens/$" not in rendered
        assert "TOTALS" in rendered


class TestModelsBreakdownDisplayAndExportSchemas:
    """Tests for ReportGenerator models table display and JSON/CSV export contracts."""

    def _seed_models_sessions(self, tmp_path: Path) -> Path:
        return _write_xdg_sessions(
            tmp_path,
            {
                "ses_1": [
                    {
                        "providerID": "anthropic",
                        "modelID": "claude-sonnet-4.5",
                        "cost": 3.00,
                        "tokens": {
                            "input": 100,
                            "output": 400,
                            "cache": {"read": 900, "write": 0},
                        },
                        "time": {
                            "created": 1748772000000,
                            "completed": 1748772004000,
                        },
                    },
                    {
                        "providerID": "openai",
                        "modelID": "gpt-4o",
                        "cost": 1.00,
                        "tokens": {
                            "input": 100,
                            "output": 200,
                            "cache": {"read": 0, "write": 0},
                        },
                        "time": {
                            "created": 1748772010000,
                            "completed": 1748772015000,
                        },
                    },
                ],
                "ses_2": [
                    {
                        "providerID": "anthropic",
                        "modelID": "claude-sonnet-4.5",
                        "cost": 1.00,
                        "tokens": {
                            "input": 0,
                            "output": 100,
                            "cache": {"read": 100, "write": 0},
                        },
                        "time": {
                            "created": 1748858400000,
                            "completed": 1748858405000,
                        },
                    }
                ],
            },
        )

    def test_generate_models_report_table_shows_deduplicated_sessions_and_weighted_cache_hit(
        self, isolated_storage
    ):
        """Models table shows per-model Cache Hit and deduplicated session count in TOTALS."""
        messages_dir = self._seed_models_sessions(isolated_storage)
        generator, buf = _make_console_and_generator()

        generator.generate_models_report(str(messages_dir), output_format="table")
        rows = _parse_rich_table_rows(buf.getvalue())

        # anthropic/claude-sonnet-4.5: cache_read=1000, input=100 -> 90.9%, cost=$4.00 (80.0%), speed=100.0 t/s & 20.0 t/s -> p50=60.0 t/s
        # openai/gpt-4o: cache_read=0, input=100 -> 0.0%, cost=$1.00 (20.0%), speed=40.0 t/s
        # TOTALS: distinct sessions = 2 (not 2+1=3), cache_read=1000 / prompt=1200 -> 83.3%
        assert rows == [
            [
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
            ],
            [
                "anthropic",
                "claude-sonnet-4.5",
                "2",
                "2",
                "100",
                "500",
                "0",
                "1,000",
                "1,600",
                "90.9%",
                "$4.00",
                "80.0%",
                "60.0 t/s",
            ],
            [
                "openai",
                "gpt-4o",
                "1",
                "1",
                "100",
                "200",
                "0",
                "0",
                "300",
                "0.0%",
                "$1.00",
                "20.0%",
                "40.0 t/s",
            ],
            [
                "TOTALS",
                "",
                "2",
                "3",
                "200",
                "700",
                "0",
                "1,000",
                "1,900",
                "83.3%",
                "$5.00",
                "100.0%",
                "",
            ],
        ]

    def test_models_and_daily_json_csv_exports_remain_unchanged(
        self, isolated_storage
    ):
        """JSON and CSV report outputs do not leak non-serialized cache_hit or total_sessions fields."""
        messages_dir = self._seed_models_sessions(isolated_storage)
        generator, _ = _make_console_and_generator()

        daily_json = generator.generate_daily_report(
            str(messages_dir), output_format="json"
        )
        assert set(daily_json["daily_breakdown"][0]["tokens"].keys()) == {
            "input",
            "output",
            "cache_write",
            "cache_read",
            "total",
        }
        daily_csv = generator.generate_daily_report(
            str(messages_dir), output_format="csv"
        )
        assert set(daily_csv[0].keys()) == {
            "date",
            "sessions",
            "interactions",
            "input_tokens",
            "output_tokens",
            "cache_write_tokens",
            "cache_read_tokens",
            "total_tokens",
            "cost",
            "models_used",
        }

        monthly_json = generator.generate_monthly_report(
            str(messages_dir), output_format="json"
        )
        assert set(monthly_json["monthly_breakdown"][0]["tokens"].keys()) == {
            "input",
            "output",
            "cache_write",
            "cache_read",
            "total",
        }
        monthly_csv = generator.generate_monthly_report(
            str(messages_dir), output_format="csv"
        )
        assert set(monthly_csv[0].keys()) == {
            "year",
            "month",
            "sessions",
            "interactions",
            "input_tokens",
            "output_tokens",
            "cache_write_tokens",
            "cache_read_tokens",
            "total_tokens",
            "cost",
        }

        models_json = generator.generate_models_report(
            str(messages_dir), output_format="json"
        )
        assert set(models_json.keys()) == {
            "timeframe",
            "start_date",
            "end_date",
            "total_cost",
            "total_tokens",
            "recalculated",
            "models",
        }
        assert set(models_json["total_tokens"].keys()) == {
            "input",
            "output",
            "cache_write",
            "cache_read",
            "total",
        }
        models_csv = generator.generate_models_report(
            str(messages_dir), output_format="csv"
        )
        assert set(models_csv[0].keys()) == {
            "model_name",
            "sessions",
            "interactions",
            "input_tokens",
            "output_tokens",
            "cache_write_tokens",
            "cache_read_tokens",
            "total_tokens",
            "cost",
            "p50_output_rate",
            "first_used",
            "last_used",
            "recalculated",
        }

    def test_daily_cli_accepts_short_b_flag_for_per_model_breakdown(
        self, isolated_storage
    ):
        """`ocmonitor daily -b` invokes the per-model breakdown view with Cache Hit and TOTALS."""
        from click.testing import CliRunner

        from ocmonitor.cli import cli

        ts = int(datetime(2026, 11, 10, 12, 0).timestamp() * 1000)
        messages_dir = _write_xdg_sessions(
            isolated_storage,
            {
                "ses_cli": [
                    {
                        "id": "m1",
                        "role": "assistant",
                        "providerID": "anthropic",
                        "modelID": "claude-sonnet-4",
                        "tokens": {
                            "input": 200,
                            "output": 50,
                            "cache": {"read": 750, "write": 50},
                        },
                        "cost": 0.15,
                        "time": {"created": ts, "completed": ts + 1000},
                    }
                ]
            },
        )

        runner = CliRunner(env={"COLUMNS": "260"})
        result = runner.invoke(cli, ["daily", "-b", str(messages_dir)])

        assert result.exit_code == 0, result.output
        assert "Date / Model" in result.output
        assert "Cache Hit" in result.output
        assert "75.0%" in result.output
        assert "Avg Tokens/$" in result.output
        assert "7,000" in result.output
        assert "TOTALS" in result.output

    def test_monthly_cli_accepts_short_b_flag_for_per_model_breakdown(
        self, isolated_storage
    ):
        """`ocmonitor monthly -b` invokes the full per-model breakdown view with Cache Hit, Avg Tokens/$, and TOTALS."""
        from click.testing import CliRunner

        from ocmonitor.cli import cli

        ts = int(datetime(2026, 11, 10, 12, 0).timestamp() * 1000)
        messages_dir = _write_xdg_sessions(
            isolated_storage,
            {
                "ses_cli_monthly": [
                    {
                        "id": "m1",
                        "role": "assistant",
                        "providerID": "anthropic",
                        "modelID": "claude-sonnet-4",
                        "tokens": {
                            "input": 200,
                            "output": 50,
                            "cache": {"read": 750, "write": 50},
                        },
                        "cost": 0.15,
                        "time": {"created": ts, "completed": ts + 1000},
                    }
                ]
            },
        )

        runner = CliRunner(env={"COLUMNS": "260"})
        result = runner.invoke(cli, ["monthly", "-b", str(messages_dir)])

        assert result.exit_code == 0, result.output
        assert "Month / Model" in result.output
        assert "Cache Hit" in result.output
        assert "75.0%" in result.output
        assert "Avg Tokens/$" in result.output
        assert "7,000" in result.output
        assert "TOTALS" in result.output


class TestMonthlyBreakdownTableDisplay:
    """Tests for ReportGenerator.generate_monthly_report with and without breakdown."""

    def test_monthly_breakdown_renders_month_and_subrow_metrics_and_deduplicated_totals(
        self, isolated_storage
    ):
        """Monthly -b matches daily -b columns, Cache Hit, Avg Tokens/$, and deduplicated TOTALS."""
        june_ms = int(datetime(2026, 6, 8, 10, 0, 0).timestamp() * 1000)
        july_ms = int(datetime(2026, 7, 6, 11, 0, 0).timestamp() * 1000)

        messages_dir = _write_xdg_sessions(
            isolated_storage,
            {
                "ses_shared": [
                    {
                        "providerID": "anthropic",
                        "modelID": "claude-sonnet-4.5",
                        "cost": 0.60,
                        "tokens": {
                            "input": 100,
                            "output": 200,
                            "cache": {"read": 900, "write": 0},
                        },
                        "time": {"created": june_ms, "completed": june_ms + 2000},
                    },
                    {
                        "providerID": "google",
                        "modelID": "gemini-2.5-pro",
                        "cost": 0.0,
                        "tokens": {
                            "input": 0,
                            "output": 150,
                            "cache": {"read": 0, "write": 0},
                        },
                        "time": {
                            "created": june_ms + 3000,
                            "completed": june_ms + 5000,
                        },
                    },
                    {
                        "providerID": "anthropic",
                        "modelID": "claude-sonnet-4.5",
                        "cost": 0.50,
                        "tokens": {
                            "input": 300,
                            "output": 101,
                            "cache": {"read": 100, "write": 100},
                        },
                        "time": {"created": july_ms, "completed": july_ms + 2000},
                    },
                ],
                "ses_june_only": [
                    {
                        "providerID": "openai",
                        "modelID": "gpt-4o",
                        "cost": 0.40,
                        "tokens": {
                            "input": 100,
                            "output": 50,
                            "cache": {"read": 0, "write": 0},
                        },
                        "time": {
                            "created": june_ms + 6000,
                            "completed": june_ms + 8000,
                        },
                    }
                ],
            },
        )

        generator, buf = _make_console_and_generator()
        generator.generate_monthly_report(
            str(messages_dir), output_format="table", breakdown=True
        )
        rows = _parse_rich_table_rows(buf.getvalue())

        # 2026-06: prompt = 1,100; cache_read = 900 -> 81.8%; 1,500 / $1.00 = 1,500
        # 2026-07: prompt = 500; cache_read = 100 -> 20.0%; 601 / $0.50 = 1,202
        # TOTALS: deduplicated sessions = 2 (not 2+1=3), weighted hit = 1000 / 1600 = 62.5%,
        #         2,101 / $1.50 = 1,400.666... -> 1,401
        assert rows == [
            [
                "Month / Model",
                "Sessions",
                "Interactions",
                "Input",
                "Output",
                "Cache Read",
                "Cache Write",
                "Total Tokens",
                "Cache Hit",
                "Cost",
                "Avg Tokens/$",
            ],
            [
                "2026-06",
                "2",
                "3",
                "200",
                "400",
                "900",
                "0",
                "1,500",
                "81.8%",
                "$1.00",
                "1,500",
            ],
            [
                "↳ anthropic/claude-sonnet-4.5",
                "1",
                "1",
                "100",
                "200",
                "900",
                "0",
                "1,200",
                "90.0%",
                "$0.60",
                "2,000",
            ],
            [
                "↳ openai/gpt-4o",
                "1",
                "1",
                "100",
                "50",
                "0",
                "0",
                "150",
                "0.0%",
                "$0.40",
                "375",
            ],
            [
                "↳ google/gemini-2.5-pro",
                "1",
                "1",
                "0",
                "150",
                "0",
                "0",
                "150",
                "N/A",
                "$0.00",
                "N/A",
            ],
            [
                "2026-07",
                "1",
                "1",
                "300",
                "101",
                "100",
                "100",
                "601",
                "20.0%",
                "$0.50",
                "1,202",
            ],
            [
                "↳ anthropic/claude-sonnet-4.5",
                "1",
                "1",
                "300",
                "101",
                "100",
                "100",
                "601",
                "20.0%",
                "$0.50",
                "1,202",
            ],
            [
                "TOTALS",
                "2",
                "4",
                "500",
                "501",
                "1,000",
                "100",
                "2,101",
                "62.5%",
                "$1.50",
                "1,401",
            ],
        ]

    def test_monthly_default_without_breakdown_preserves_compact_columns(
        self, isolated_storage
    ):
        """Calling generate_monthly_report with breakdown=False keeps the compact 5-column table."""
        june_ms = int(datetime(2026, 6, 8, 10, 0, 0).timestamp() * 1000)
        messages_dir = _write_xdg_sessions(
            isolated_storage,
            {
                "ses_1": [
                    {
                        "providerID": "anthropic",
                        "modelID": "claude-sonnet-4.5",
                        "cost": 0.50,
                        "tokens": {
                            "input": 100,
                            "output": 50,
                            "cache": {"read": 300, "write": 0},
                        },
                        "time": {"created": june_ms, "completed": june_ms + 2000},
                    }
                ]
            },
        )
        generator, buf = _make_console_and_generator()

        generator.generate_monthly_report(
            str(messages_dir), output_format="table", breakdown=False
        )
        rows = _parse_rich_table_rows(buf.getvalue())

        assert rows == [
            ["Month / Model", "Sessions", "Interactions", "Total Tokens", "Cost"],
            ["2026-06", "1", "1", "450", "$0.50"],
        ]

