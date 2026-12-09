"""Main application class for ccburn."""

import logging
import os
import signal
import threading
import time as _time
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from typing import Any

from rich.console import Console
from rich.live import Live
from rich.text import Text

try:
    from .data.credentials import CredentialsNotFoundError, TokenExpiredError, get_ccburn_data_dir
    from .data.history import HistoryDB
    from .data.models import LimitType, UsageSnapshot
    from .data.usage_client import APIError, NetworkError, UsageClient
    from .display.gauges import create_compact_output, get_pace_emoji
    from .display.layout import BurnupLayout
    from .utils.calculator import calculate_budget_pace, calculate_burn_metrics
except ImportError:
    from ccburn.data.credentials import (
        CredentialsNotFoundError,
        TokenExpiredError,
        get_ccburn_data_dir,
    )
    from ccburn.data.history import HistoryDB
    from ccburn.data.models import LimitType, UsageSnapshot
    from ccburn.data.usage_client import APIError, NetworkError, UsageClient
    from ccburn.display.gauges import create_compact_output, get_pace_emoji
    from ccburn.display.layout import BurnupLayout
    from ccburn.utils.calculator import calculate_budget_pace, calculate_burn_metrics


class CCBurnApp:
    """Main application class for ccburn."""

    def __init__(
        self,
        limit_type: LimitType | None = LimitType.SESSION,
        interval: int = 5,
        poll_interval: int = 60,
        since_duration: timedelta | None = None,
        until: str = "now",
        json_output: bool = False,
        once: bool = False,
        compact: bool = False,
        debug: bool = False,
        recent_window_minutes: int | None = None,
        show_legend: bool = True,
    ):
        """Initialize the application.

        Args:
            limit_type: Which limit to display
            interval: Render interval in seconds
            poll_interval: API poll interval in seconds
            since_duration: Time window duration for zoom view (sliding window)
            until: Display end: 'now' or 'end' (window end)
            json_output: Output JSON instead of TUI
            once: Print once and exit
            compact: Single-line output for status bars
            debug: Show debug information
            show_legend: Draw the chart's series legend
        """
        self.limit_type = limit_type
        self.interval = interval
        self.poll_interval = poll_interval
        self.since_duration = since_duration
        self.until = until
        self.json_output = json_output
        self.once = once
        self.compact = compact
        self.debug = debug
        self.recent_window_minutes = recent_window_minutes

        # Disable legacy_windows mode for modern terminals to prevent Unicode issues
        # Rich may incorrectly detect legacy mode even in Windows Terminal
        use_legacy = None  # Auto-detect by default
        if os.environ.get("WT_SESSION"):  # Windows Terminal
            use_legacy = False
        self.console = Console(legacy_windows=use_legacy)
        self._setup_logging()
        self.client = UsageClient()
        self.history: HistoryDB | None = None
        self.layout = BurnupLayout(self.console, show_legend=show_legend)

        # State
        self.running = True
        self._stop_event = threading.Event()  # For interruptible sleep
        self.last_snapshot: UsageSnapshot | None = None
        self.last_fetch_time: datetime | None = None
        self.last_error: str | None = None
        self._using_stale_data: bool = False
        self.snapshots: list[UsageSnapshot] = []

    def _setup_logging(self) -> None:
        """Configure file logging for troubleshooting.

        Logs to the profile-specific data dir (e.g., ~/.ccburn/ccburn.log).
        """
        log_dir = get_ccburn_data_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "ccburn.log"

        handler = RotatingFileHandler(
            log_path, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s")
        )

        # Configure the ccburn logger hierarchy
        root_logger = logging.getLogger("ccburn")
        root_logger.addHandler(handler)
        root_logger.setLevel(logging.DEBUG)

        self._log = logging.getLogger("ccburn.app")
        self._log.info(
            "ccburn started (limit=%s, render=%ds, poll=%ds)",
            self.limit_type, self.interval, self.poll_interval,
        )

    def _get_since_datetime(self) -> datetime | None:
        """Calculate the since datetime based on current time and duration.

        Returns:
            datetime for filtering, or None if no duration set.
            timedelta(0) means --since start (full window), treated as None.
        """
        if self.since_duration is None or self.since_duration == timedelta(0):
            return None
        return datetime.now(timezone.utc) - self.since_duration

    def _setup_signal_handlers(self) -> None:
        """Setup signal handlers for graceful shutdown."""

        def signal_handler(signum: int, frame: Any) -> None:
            self.stop()

        signal.signal(signal.SIGINT, signal_handler)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, signal_handler)

    def _initialize(self) -> bool:
        """Initialize resources.

        Returns:
            True if initialization succeeded
        """
        try:
            # Initialize history database
            try:
                self.history = HistoryDB()
                # Load existing snapshots (use current since datetime)
                if self.limit_type is not None:
                    self.snapshots = self.history.get_snapshots_for_limit(
                        self.limit_type,
                        since=self._get_since_datetime(),
                    )
                else:
                    # Auto-detect mode: load all snapshots, filter after detection
                    self.snapshots = self.history.get_snapshots(
                        since=self._get_since_datetime(),
                    )
            except Exception as e:
                # Fall back to in-memory if SQLite fails
                self.console.print(
                    f"[yellow]Warning: Using in-memory storage ({e})[/yellow]"
                )
                self.history = HistoryDB(in_memory=True)
                self.snapshots = []

            return True

        except Exception as e:
            self.console.print(f"[red]Initialization failed: {e}[/red]")
            return False

    def _normalize_monthly_utilization(self) -> None:
        """Recalculate monthly utilization using the current limit.

        When the monthly limit changes, historical snapshots have utilization
        based on the old limit. Recalculate against current limit so burn rate
        regression and chart display are correct.
        """
        if self.limit_type != LimitType.MONTHLY or not self.last_snapshot:
            return
        current_monthly = self.last_snapshot.monthly
        if not current_monthly or current_monthly.monthly_limit_cents <= 0:
            return
        current_limit = current_monthly.monthly_limit_cents
        for s in self.snapshots:
            if s.monthly and s.monthly.monthly_limit_cents != current_limit:
                s.monthly.utilization = min(
                    s.monthly.used_credits_cents / current_limit, 1.0
                )

    def _fetch_and_update(self) -> bool:
        """Fetch new data and update state.

        Uses shared database as cache - if another instance recently fetched,
        use that data instead of hitting the API again.

        Returns:
            True if fetch succeeded
        """
        _ft0 = _time.perf_counter()
        try:
            snapshot = None

            # Check if fresh data exists in database (from another instance
            # or from `ccburn collect` feeding statusline data).
            # Use a generous window: data from `collect` arrives in bursts
            # (on each statusline update) so there can be minutes between writes.
            if self.history:
                age = self.history.get_latest_snapshot_age_seconds()
                db_max_age = max(self.interval, 120)  # At least 2 minutes
                if age is not None and age < db_max_age:
                    snapshot = self.history.get_latest_snapshot()
                    if snapshot:
                        self.last_snapshot = snapshot
                        self.last_fetch_time = snapshot.timestamp
                        self.last_error = None
                        self._using_stale_data = False
                        # Reload snapshots from database (use current since datetime)
                        self.snapshots = self.history.get_snapshots_for_limit(
                            self.limit_type,
                            since=self._get_since_datetime(),
                        )
                        self._normalize_monthly_utilization()
                        if self.debug:
                            self.console.print(f"[dim]  fetch: used cache (age={age:.1f}s) in {_time.perf_counter()-_ft0:.3f}s[/dim]")
                        return True

            _ft1 = _time.perf_counter()
            # No fresh cached data, fetch from API
            snapshot = self.client.fetch_usage()
            _ft2 = _time.perf_counter()
            strategy = self.client.get_last_strategy()
            self._log.info(
                "fetch ok via %s in %.3fs", strategy, _ft2 - _ft1,
            )
            if self.debug:
                self.console.print(f"[dim]  fetch: API call took {_ft2-_ft1:.3f}s via {strategy}[/dim]")
            self.last_snapshot = snapshot
            self.last_fetch_time = datetime.now(timezone.utc)
            self.last_error = None
            self._using_stale_data = False

            # Save to history
            if self.history:
                self.history.save_snapshot(snapshot)

            # Add to local list
            self.snapshots.append(snapshot)

            # Keep only relevant snapshots (based on since_duration or window)
            since_dt = self._get_since_datetime()
            if since_dt:
                self.snapshots = [s for s in self.snapshots if s.timestamp >= since_dt]
            else:
                # Keep snapshots within the current window
                # For session (5h) this keeps ~5h, for monthly keeps the full month
                limit_data = snapshot.get_limit(self.limit_type)
                if limit_data:
                    cutoff = limit_data.window_start
                else:
                    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
                self.snapshots = [s for s in self.snapshots if s.timestamp >= cutoff]

            self._normalize_monthly_utilization()
            return True

        except CredentialsNotFoundError as e:
            self.console.print(f"[red]{e}[/red]")
            return False

        except TokenExpiredError as e:
            self.console.print(f"[red]{e}[/red]")
            return False

        except (APIError, NetworkError) as e:
            self.last_error = str(e)
            self._log.warning("fetch failed: %s | %s", e, self.client.get_debug_info())
            if self.debug:
                self.console.print(f"[dim]  fetch failed: {self.client.get_debug_info()}[/dim]")
            return False

        except Exception as e:
            self.last_error = f"Unexpected error: {e}"
            self._log.error("fetch error: %s | %s", e, self.client.get_debug_info(), exc_info=True)
            if self.debug:
                self.console.print(f"[dim]  fetch failed: {self.client.get_debug_info()}[/dim]")
            return False

    def _fetch_with_loading(self) -> bool:
        """Fetch data while showing a loading message with elapsed time.

        Returns:
            True if fetch succeeded
        """
        result_holder = {"result": False, "done": False}

        def fetch_thread():
            result_holder["result"] = self._fetch_and_update()
            result_holder["done"] = True

        thread = threading.Thread(target=fetch_thread, daemon=True)
        thread.start()

        start_time = _time.perf_counter()
        with Live(console=self.console, refresh_per_second=10, transient=True) as live:
            while not result_holder["done"]:
                elapsed = _time.perf_counter() - start_time
                text = Text()
                text.append("🔥 ", style="yellow")
                text.append("Fetching data from Anthropic API... ", style="dim")
                text.append(f"{elapsed:.1f}s", style="cyan")
                live.update(text)
                _time.sleep(0.1)

        thread.join(timeout=1.0)
        return result_holder["result"]

    def _check_limit_available(self) -> bool:
        """Check if the requested limit type is available in the fetched data.

        Returns:
            True if limit data is available
        """
        if self.last_snapshot is None:
            return False
        return self.last_snapshot.get_limit(self.limit_type) is not None

    def _show_unavailable_error(self) -> None:
        """Show helpful error when requested limit type is not available."""
        self.console.print(
            f"[red]{self.limit_type.display_name} data not available.[/red]"
        )

        # List what IS available
        available = []
        if self.last_snapshot:
            if self.last_snapshot.session:
                session = self.last_snapshot.session
                available.append(
                    f"  - [cyan]session[/cyan] - 5-hour limit "
                    f"({session.utilization_percent:.0f}% used)"
                )
            if self.last_snapshot.monthly:
                monthly = self.last_snapshot.monthly
                available.append(
                    f"  - [cyan]monthly[/cyan] - Credits usage "
                    f"(${monthly.used_credits_dollars:.2f} / ${monthly.monthly_limit_dollars:.2f})"
                )
            if self.last_snapshot.weekly:
                weekly = self.last_snapshot.weekly
                available.append(
                    f"  - [cyan]weekly[/cyan] - 7-day limit "
                    f"({weekly.utilization_percent:.0f}% used)"
                )
            if self.last_snapshot.weekly_sonnet:
                sonnet = self.last_snapshot.weekly_sonnet
                available.append(
                    f"  - [cyan]weekly-sonnet[/cyan] - 7-day Sonnet limit "
                    f"({sonnet.utilization_percent:.0f}% used)"
                )

        if available:
            self.console.print("\n[dim]Available:[/dim]")
            for item in available:
                self.console.print(item)
            self.console.print("\n[dim]Tip: Run 'ccburn' to auto-detect.[/dim]")
        else:
            self.console.print(
                "\n[dim]No usage data available. Check Claude Code authentication.[/dim]"
            )

    def run(self) -> int:
        """Run the application.

        Returns:
            Exit code (0 for success, 1 for error)
        """
        _t0 = _time.perf_counter()
        show_loading = not self.json_output and not self.compact

        _t1 = _time.perf_counter()
        if not self._initialize():
            return 1
        _t2 = _time.perf_counter()

        # Initial fetch - show loading timer for interactive modes
        if show_loading:
            fetch_success = self._fetch_with_loading()
        else:
            fetch_success = self._fetch_and_update()

        if not fetch_success:
            if self.last_snapshot is None:
                # API failed — try loading from DB cache
                if self.history:
                    cached = self.history.get_latest_snapshot()
                    if cached:
                        self.last_snapshot = cached
                        self.last_fetch_time = cached.timestamp
                        self.last_error = None
                        self._using_stale_data = True
                        self.snapshots = self.history.get_snapshots_for_limit(
                            self.limit_type,
                            since=self._get_since_datetime(),
                        ) if self.limit_type else self.history.get_snapshots(
                            since=self._get_since_datetime(),
                        )
                        self._normalize_monthly_utilization()

                # No data anywhere — exit with error
                if self.last_snapshot is None:
                    self.console.print("[red]Failed to fetch usage data.[/red]")
                    if self.last_error and "429" in self.last_error:
                        self.console.print(
                            "\n[dim]Rate limited by the API. "
                            "Try again in a few seconds.[/dim]"
                        )
                    else:
                        self.console.print(
                            "\n[dim]Check that Claude Code is running and authenticated.[/dim]"
                        )
                    return 1

        # Auto-detect limit type from fetched data if not specified
        if self.limit_type is None and self.last_snapshot:
            if self.last_snapshot.session is not None:
                self.limit_type = LimitType.SESSION
            elif self.last_snapshot.monthly is not None:
                self.limit_type = LimitType.MONTHLY
            elif self.last_snapshot.weekly is not None:
                self.limit_type = LimitType.WEEKLY
            else:
                self.console.print("[red]No usage data available.[/red]")
                self.console.print("\n[dim]Check that Claude Code is running and authenticated.[/dim]")
                return 1

        # Reload snapshots now that limit_type is resolved
        if self.history and self.limit_type:
            self.snapshots = self.history.get_snapshots_for_limit(
                self.limit_type,
                since=self._get_since_datetime(),
            )

        # Check if requested limit type is available. The live TUI keeps polling instead:
        # a session limit has no data between windows, and comes back when a new one opens.
        one_shot = self.json_output or self.compact or self.once
        if not self._check_limit_available() and one_shot:
            self._show_unavailable_error()
            return 1

        _t3 = _time.perf_counter()
        if self.debug:
            self.console.print(f"[dim]Timing: init={_t2-_t1:.3f}s fetch={_t3-_t2:.3f}s total={_t3-_t0:.3f}s[/dim]")

        # Handle different output modes
        if self.json_output:
            return self._run_json()
        elif self.compact:
            return self._run_compact()
        elif self.once:
            return self._run_once()
        else:
            return self._run_tui()

    def _run_json(self) -> int:
        """Run in JSON output mode.

        Returns:
            Exit code
        """
        output = self._create_json_output()
        self.console.print_json(data=output)
        return 0

    def _run_compact(self) -> int:
        """Run in compact single-line mode.

        Returns:
            Exit code
        """
        if self.last_snapshot is None:
            self.console.print("No data available")
            return 1

        budget_pace = 0.0
        if self.last_snapshot.session:
            budget_pace = calculate_budget_pace(
                self.last_snapshot.session.resets_at,
                self.last_snapshot.session.window_hours,
            )

        output = create_compact_output(
            self.last_snapshot.session,
            self.last_snapshot.weekly,
            self.last_snapshot.weekly_sonnet,
            self.last_snapshot.monthly,
            budget_pace,
        )
        self.console.print(output)
        return 0

    def _run_once(self) -> int:
        """Run once and exit (no live updates).

        Returns:
            Exit code
        """
        if self.last_snapshot is None:
            self.console.print("[red]No data available[/red]")
            return 1

        limit_data = self.last_snapshot.get_limit(self.limit_type)

        # Show staleness indicator if using cached data
        stale_since = None
        if (self.last_error or self._using_stale_data) and self.last_fetch_time:
            stale_since = self.last_fetch_time

        # Create and print the layout
        layout = self.layout.update(
            self.limit_type,
            limit_data,
            self.snapshots,
            error=self.last_error,
            stale_since=stale_since,
            since_duration=self.since_duration,
            until=self.until,
            recent_window_minutes=self.recent_window_minutes,
        )
        self.console.print(layout)

        # Show debug info if requested
        if self.debug and self.client.get_last_response():
            self.console.print("\n[dim]Raw API Response:[/dim]")
            self.console.print_json(data=self.client.get_last_response())

        return 0

    def _run_tui(self) -> int:
        """Run the live TUI.

        Returns:
            Exit code
        """
        self._setup_signal_handlers()
        self.running = True

        try:
            # Create initial display
            limit_data = None
            if self.last_snapshot:
                limit_data = self.last_snapshot.get_limit(self.limit_type)

            initial_layout = self.layout.update(
                self.limit_type,
                limit_data,
                self.snapshots,
                error=self.last_error,
                since_duration=self.since_duration,
                until=self.until,
                recent_window_minutes=self.recent_window_minutes,
            )

            # Set initial window title
            self._update_window_title()

            with Live(
                initial_layout,
                console=self.console,
                auto_refresh=False,  # Manual refresh only - saves CPU
                transient=False,
                screen=True,
                vertical_overflow="visible",
            ) as live:
                self._main_loop(live)

            return 0

        except KeyboardInterrupt:
            return 0

        except Exception as e:
            self.console.print(f"[red]Error: {e}[/red]")
            return 1

        finally:
            self._cleanup()

    def _main_loop(self, live: Live) -> None:
        """Main TUI loop.

        Renders every `interval` seconds (default 5s) so timers, budget
        pace, and chart "Now" line stay live. Polls the API on a slower
        cadence (every 60s or `interval` if larger) to avoid rate limits.
        See: https://github.com/JuanjoFuchs/ccburn/issues/6
        """
        poll_interval = max(self.interval, self.poll_interval)
        last_poll_time = 0.0  # Force immediate first poll

        while self.running:
            try:
                # Poll API only when poll interval has elapsed
                now_mono = _time.monotonic()
                if now_mono - last_poll_time >= poll_interval:
                    self._fetch_and_update()
                    last_poll_time = now_mono

                # Always re-render — timers, pace, and chart update from
                # the local clock even without new API data
                limit_data = None
                if self.last_snapshot:
                    limit_data = self.last_snapshot.get_limit(self.limit_type)

                stale_since = None
                if (self.last_error or self._using_stale_data) and self.last_fetch_time:
                    stale_since = self.last_fetch_time

                updated_layout = self.layout.update(
                    self.limit_type,
                    limit_data,
                    self.snapshots,
                    error=self.last_error,
                    stale_since=stale_since,
                    since_duration=self.since_duration,
                    until=self.until,
                    recent_window_minutes=self.recent_window_minutes,
                )
                live.update(updated_layout)
                live.refresh()
                self._update_window_title()

                # Sleep until next render tick
                self._stop_event.wait(timeout=self.interval)

            except Exception:
                self._stop_event.wait(timeout=self.interval)

    def _create_json_output(self) -> dict:
        """Create JSON output structure.

        Returns:
            Dictionary matching the spec JSON format
        """
        output: dict = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "limits": {},
            "burn_rate": None,
            "recommendation": None,
        }

        if self.last_snapshot is None:
            return output

        # Add all limits
        for lt in [LimitType.SESSION, LimitType.WEEKLY, LimitType.WEEKLY_SONNET]:
            limit_data = self.last_snapshot.get_limit(lt)
            if limit_data:
                metrics = calculate_burn_metrics(limit_data, self.snapshots, self.recent_window_minutes)
                minutes_left = int(
                    (limit_data.resets_at - datetime.now(timezone.utc)).total_seconds() / 60
                )
                hours_left = minutes_left / 60

                # Use effective_utilization to return 0 when window has expired
                # (API may return stale data during window rollover)
                utilization = limit_data.effective_utilization

                output["limits"][lt.value] = {
                    "utilization": utilization,
                    "budget_pace": metrics.budget_pace,
                    "resets_at": limit_data.resets_at.isoformat(),
                    "resets_in_minutes": minutes_left if lt == LimitType.SESSION else None,
                    "resets_in_hours": hours_left if lt != LimitType.SESSION else None,
                    "window_hours": limit_data.window_hours,
                    "status": "behind_pace" if limit_data.is_expired else metrics.status,
                    "icon": get_pace_emoji(utilization, metrics.budget_pace),
                }

        # Add monthly credits if available
        monthly_data = self.last_snapshot.monthly
        if monthly_data:
            metrics = calculate_burn_metrics(monthly_data, self.snapshots, self.recent_window_minutes)
            days_left = int(
                (monthly_data.resets_at - datetime.now(timezone.utc)).total_seconds() / 86400
            )
            output["limits"]["monthly"] = {
                "utilization": monthly_data.effective_utilization,
                "budget_pace": metrics.budget_pace,
                "resets_at": monthly_data.resets_at.isoformat(),
                "resets_in_days": days_left,
                "window_hours": monthly_data.window_hours,
                "status": "behind_pace" if monthly_data.is_expired else metrics.status,
                "icon": get_pace_emoji(monthly_data.effective_utilization, metrics.budget_pace),
                "used_credits_dollars": monthly_data.used_credits_dollars,
                "monthly_limit_dollars": monthly_data.monthly_limit_dollars,
                "remaining_dollars": monthly_data.remaining_dollars,
            }

        # Add burn rate and projection for selected limit
        limit_data = self.last_snapshot.get_limit(self.limit_type)
        if limit_data:
            metrics = calculate_burn_metrics(limit_data, self.snapshots, self.recent_window_minutes)
            output["burn_rate"] = {
                "limit": self.limit_type.value,
                "percent_per_hour": round(metrics.percent_per_hour, 2),
                "trend": metrics.trend,
                "estimated_minutes_to_100": metrics.estimated_minutes_to_100,
            }
            output["recommendation"] = metrics.recommendation

            # Add projection data
            if metrics.percent_per_hour > 0:
                current_pct = limit_data.effective_utilization * 100
                remaining_pct = 100.0 - current_pct
                hours_to_100 = remaining_pct / metrics.percent_per_hour

                now = datetime.now(timezone.utc)
                remaining_window_hours = (limit_data.resets_at - now).total_seconds() / 3600

                if hours_to_100 <= remaining_window_hours:
                    # Will hit 100% before window ends
                    projected_end_pct = 100.0
                    hits_100 = True
                    status = "warning"
                else:
                    # Won't hit 100%
                    projected_end_pct = current_pct + (metrics.percent_per_hour * remaining_window_hours)
                    hits_100 = False
                    status = "safe"

                output["projection"] = {
                    "available": True,
                    "projected_end_pct": round(min(projected_end_pct, 100.0), 1),
                    "hits_100": hits_100,
                    "hours_to_100": round(hours_to_100, 1) if hits_100 else None,
                    "status": status,
                }
            else:
                output["projection"] = {
                    "available": False,
                    "reason": "insufficient_data" if metrics.percent_per_hour == 0 else "usage_decreasing",
                }

        return output

    def stop(self) -> None:
        """Stop the application."""
        self.running = False
        self._stop_event.set()  # Wake up from sleep immediately

    def _update_window_title(self) -> None:
        """Update terminal window title with current status."""
        if self.last_snapshot is None:
            self.console.set_window_title("ccburn")
            return

        limit_data = self.last_snapshot.get_limit(self.limit_type)
        if limit_data is None:
            self.console.set_window_title("ccburn")
            return

        # Calculate pace and get emoji
        budget_pace = calculate_budget_pace(
            limit_data.resets_at,
            limit_data.window_hours,
        )
        emoji = get_pace_emoji(limit_data.effective_utilization, budget_pace)
        percent = int(limit_data.effective_utilization * 100)

        # Format: 🔥 45% - ccburn Session
        title = f"{emoji} {percent}% - ccburn {self.limit_type.display_name}"
        self.console.set_window_title(title)

    def _cleanup(self) -> None:
        """Clean up resources."""
        # Reset window title
        self.console.set_window_title("")
        if self.history:
            self.history.close()
