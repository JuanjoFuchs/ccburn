"""Tests for CLI commands."""

from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from ccburn.cli import parse_duration
from ccburn.main import app

runner = CliRunner()


class TestParseDuration:
    """Tests for parse_duration."""

    def test_minutes(self):
        assert parse_duration("30m") == timedelta(minutes=30)
        assert parse_duration("1m") == timedelta(minutes=1)

    def test_hours(self):
        assert parse_duration("2h") == timedelta(hours=2)
        assert parse_duration("24h") == timedelta(hours=24)

    def test_days(self):
        assert parse_duration("1d") == timedelta(days=1)
        assert parse_duration("7d") == timedelta(days=7)

    def test_weeks(self):
        assert parse_duration("1w") == timedelta(weeks=1)

    def test_case_insensitive(self):
        assert parse_duration("2H") == timedelta(hours=2)
        assert parse_duration("1D") == timedelta(days=1)

    def test_invalid_format(self):
        import typer

        with pytest.raises(typer.BadParameter):
            parse_duration("invalid")

        with pytest.raises(typer.BadParameter):
            parse_duration("2x")

        with pytest.raises(typer.BadParameter):
            parse_duration("abc")


class TestCLI:
    """Tests for CLI commands."""

    def test_version(self):
        import re
        result = runner.invoke(app, ["--version"])
        assert result.exit_code == 0
        assert "ccburn" in result.stdout
        # Check for semantic version pattern (e.g., 0.1.7)
        assert re.search(r"\d+\.\d+\.\d+", result.stdout)

    def test_help(self):
        result = runner.invoke(app, ["--help"])
        assert result.exit_code == 0
        assert "session" in result.stdout
        assert "weekly" in result.stdout
        assert "weekly-sonnet" in result.stdout

    def test_session_help(self):
        result = runner.invoke(app, ["session", "--help"])
        assert result.exit_code == 0
        assert "5-hour" in result.stdout

    def test_weekly_help(self):
        result = runner.invoke(app, ["weekly", "--help"])
        assert result.exit_code == 0
        assert "7-day" in result.stdout

    def test_weekly_sonnet_help(self):
        result = runner.invoke(app, ["weekly-sonnet", "--help"])
        assert result.exit_code == 0
        assert "Sonnet" in result.stdout

    def test_clear_history_help(self):
        result = runner.invoke(app, ["clear-history", "--help"])
        assert result.exit_code == 0
        assert "Clear" in result.stdout

    @patch("ccburn.app.CCBurnApp")
    def test_json_output_flag(self, mock_app_class):
        """Test --json flag triggers JSON output mode."""
        mock_app = MagicMock()
        mock_app.run.return_value = 0
        mock_app_class.return_value = mock_app

        _result = runner.invoke(app, ["--json", "--once"])

        mock_app_class.assert_called_once()
        call_kwargs = mock_app_class.call_args.kwargs
        assert call_kwargs["limit_type"] is None  # Auto-detect inside CCBurnApp
        assert call_kwargs["json_output"] is True
        assert call_kwargs["once"] is True

    @patch("ccburn.app.CCBurnApp")
    def test_compact_output_flag(self, mock_app_class):
        """Test --compact flag triggers compact output mode."""
        mock_app = MagicMock()
        mock_app.run.return_value = 0
        mock_app_class.return_value = mock_app

        _result = runner.invoke(app, ["--compact"])

        mock_app_class.assert_called_once()
        call_kwargs = mock_app_class.call_args.kwargs
        assert call_kwargs["compact"] is True

    @patch("ccburn.app.CCBurnApp")
    def test_interval_flag(self, mock_app_class):
        """Test --interval flag sets refresh interval."""
        mock_app = MagicMock()
        mock_app.run.return_value = 0
        mock_app_class.return_value = mock_app

        _result = runner.invoke(app, ["--interval", "60", "--once"])

        mock_app_class.assert_called_once()
        call_kwargs = mock_app_class.call_args.kwargs
        assert call_kwargs["interval"] == 60

    @patch("ccburn.app.CCBurnApp")
    def test_since_flag(self, mock_app_class):
        """Test --since flag sets time window as sliding duration."""
        from datetime import timedelta

        mock_app = MagicMock()
        mock_app.run.return_value = 0
        mock_app_class.return_value = mock_app

        _result = runner.invoke(app, ["--since", "2h", "--once"])

        mock_app_class.assert_called_once()
        call_kwargs = mock_app_class.call_args.kwargs
        assert call_kwargs["since_duration"] == timedelta(hours=2)  # timedelta for sliding window

    @patch("ccburn.app.CCBurnApp")
    def test_since_start(self, mock_app_class):
        """Test --since start uses timedelta(0) sentinel (full window, enables --until)."""
        mock_app = MagicMock()
        mock_app.run.return_value = 0
        mock_app_class.return_value = mock_app

        _result = runner.invoke(app, ["--since", "start", "--once"])

        mock_app_class.assert_called_once()
        call_kwargs = mock_app_class.call_args.kwargs
        assert call_kwargs["since_duration"] == timedelta(0)

    @patch("ccburn.app.CCBurnApp")
    def test_since_start_case_insensitive(self, mock_app_class):
        """Test --since Start and --since START also work."""
        mock_app = MagicMock()
        mock_app.run.return_value = 0
        mock_app_class.return_value = mock_app

        _result = runner.invoke(app, ["--since", "Start", "--once"])

        call_kwargs = mock_app_class.call_args.kwargs
        assert call_kwargs["since_duration"] == timedelta(0)

    @patch("ccburn.app.CCBurnApp")
    def test_since_start_until_depleted(self, mock_app_class):
        """Test --since start --until depleted passes validation."""
        mock_app = MagicMock()
        mock_app.run.return_value = 0
        mock_app_class.return_value = mock_app

        _result = runner.invoke(app, ["--since", "start", "--until", "depleted", "--once"])

        mock_app_class.assert_called_once()
        call_kwargs = mock_app_class.call_args.kwargs
        assert call_kwargs["since_duration"] == timedelta(0)
        assert call_kwargs["until"] == "depleted"

    def test_until_without_since_errors(self):
        """Test --until without --since produces an error."""
        result = runner.invoke(app, ["--until", "depleted", "--once"])
        assert result.exit_code == 1
        # Error may be in stdout or output depending on typer version
        assert "--until requires --since" in (result.stdout + (result.output or ""))


class TestRecentWindow:
    """--recent-window reaches the app as minutes, from the bare command too."""

    @patch("ccburn.app.CCBurnApp")
    def test_bare_command_passes_minutes(self, mock_app_class):
        mock_app_class.return_value = MagicMock(run=MagicMock(return_value=0))
        runner.invoke(app, ["--recent-window", "30m", "--once"])
        assert mock_app_class.call_args.kwargs["recent_window_minutes"] == 30

    @patch("ccburn.app.CCBurnApp")
    def test_subcommand_passes_minutes(self, mock_app_class):
        mock_app_class.return_value = MagicMock(run=MagicMock(return_value=0))
        runner.invoke(app, ["weekly", "--recent-window", "2h", "--once"])
        assert mock_app_class.call_args.kwargs["recent_window_minutes"] == 120

    def test_zero_window_errors(self):
        """A zero-length window would drop every reading and silently hide the projection."""
        result = runner.invoke(app, ["session", "--recent-window", "0m", "--once"])
        assert result.exit_code == 1
        assert "at least 1 minute" in (result.stdout + (result.output or ""))
