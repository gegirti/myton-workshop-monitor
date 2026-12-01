"""Bypass-mode tracking: duration, load peak, overload time, and reminders."""

from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import datetime

from power_logger import format_duration
from ups import load_to_watts, optional_float, status_text

DEFAULT_REMINDER_SECONDS = 600.0
MIN_REMINDER_SECONDS = 60.0
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


@dataclass
class BypassSummary:
    started_at: datetime
    ended_at: datetime
    duration_seconds: float
    seen_at_startup: bool
    peak_load_percent: float | None
    average_load_percent: float | None
    overload_seconds: float
    first_overload_at: datetime | None
    last_overload_at: datetime | None
    min_input_voltage: float | None
    max_input_voltage: float | None


class BypassTracker:
    """Follows one bypass episode from UPS samples.

    ``now`` is a monotonic clock value; ``wall`` is the local wall-clock time.
    Durations come from the monotonic clock so clock adjustments do not skew them.
    """

    def __init__(
        self,
        now: float,
        wall: datetime,
        data: dict[str, str],
        seen_at_startup: bool = False,
    ) -> None:
        self.started_mono = now
        self.started_at = wall
        self.seen_at_startup = seen_at_startup
        self.last_reminder_mono = now
        self.peak_load_percent: float | None = None
        self.overload_seconds = 0.0
        self.first_overload_at: datetime | None = None
        self.last_overload_at: datetime | None = None
        self.min_input_voltage: float | None = None
        self.max_input_voltage: float | None = None
        self._load_seconds = 0.0
        self._load_weighted_sum = 0.0
        self._last_mono = now
        self._last_load: float | None = None
        self._last_over = False
        self._observe(wall, data)

    def elapsed(self, now: float) -> float:
        return max(now - self.started_mono, 0.0)

    def sample(self, now: float, wall: datetime, data: dict[str, str]) -> None:
        self._accumulate(now)
        self._observe(wall, data)

    def reminder_due(self, now: float, interval_seconds: float) -> bool:
        return interval_seconds > 0 and now - self.last_reminder_mono >= interval_seconds

    def mark_reminded(self, now: float) -> None:
        self.last_reminder_mono = now

    def finish(self, now: float, wall: datetime) -> BypassSummary:
        # The interval up to now still belongs to the bypass episode; the first
        # non-bypass sample only supplies the end time, not load statistics.
        self._accumulate(now)
        if self._last_over:
            self.last_overload_at = wall
        average = (
            self._load_weighted_sum / self._load_seconds
            if self._load_seconds > 0
            else self._last_load
        )
        return BypassSummary(
            started_at=self.started_at,
            ended_at=wall,
            duration_seconds=self.elapsed(now),
            seen_at_startup=self.seen_at_startup,
            peak_load_percent=self.peak_load_percent,
            average_load_percent=average,
            overload_seconds=self.overload_seconds,
            first_overload_at=self.first_overload_at,
            last_overload_at=self.last_overload_at,
            min_input_voltage=self.min_input_voltage,
            max_input_voltage=self.max_input_voltage,
        )

    def _accumulate(self, now: float) -> None:
        dt = max(now - self._last_mono, 0.0)
        if self._last_load is not None:
            self._load_seconds += dt
            self._load_weighted_sum += self._last_load * dt
        if self._last_over:
            self.overload_seconds += dt
        self._last_mono = now

    def _observe(self, wall: datetime, data: dict[str, str]) -> None:
        load = optional_float(data, "ups.load")
        self._last_load = load
        if load is not None and (
            self.peak_load_percent is None or load > self.peak_load_percent
        ):
            self.peak_load_percent = load

        over = "OVER" in data.get("ups.status", "").split()
        if over and self.first_overload_at is None:
            self.first_overload_at = wall
        if self._last_over and not over:
            self.last_overload_at = wall
        self._last_over = over

        voltage = optional_float(data, "input.voltage")
        if voltage is not None:
            if self.min_input_voltage is None or voltage < self.min_input_voltage:
                self.min_input_voltage = voltage
            if self.max_input_voltage is None or voltage > self.max_input_voltage:
                self.max_input_voltage = voltage


def interval_text(seconds: float) -> str:
    return "off" if seconds <= 0 else format_duration(seconds)


def _load(percent: float | None, ups_watts: float) -> str:
    if percent is None:
        return "Unknown"
    return f"{percent:g}% (~{round(load_to_watts(percent, ups_watts))} W)"


def _peak_line(percent: float | None, ups_watts: float) -> str:
    text = _load(percent, ups_watts)
    if percent is not None and percent > 100:
        over_watts = round(load_to_watts(percent - 100, ups_watts))
        text += f", {percent - 100:g}% / ~{over_watts} W over rating"
    return text


def _duration(seconds: float, seen_at_startup: bool) -> str:
    text = format_duration(seconds)
    if seen_at_startup:
        return f"at least {text} (already in bypass when the monitor started)"
    return text


def _common_now(data: dict[str, str], ups_watts: float) -> str:
    value = lambda key: html.escape(data.get(key, "?"))
    raw_load = optional_float(data, "ups.load")
    return (
        f"<b>Status:</b> {html.escape(status_text(data.get('ups.status', '?')))}\n"
        f"<b>Load now:</b> {_load(raw_load, ups_watts)}\n"
        f"<b>Input voltage:</b> {value('input.voltage')} V\n"
        f"<b>Battery:</b> {value('battery.charge')}%"
    )


def entered_message(
    tracker: BypassTracker,
    data: dict[str, str],
    ups_watts: float,
    reminder_seconds: float,
) -> str:
    note = (
        "\n\nThe UPS was already in bypass when the monitor started."
        if tracker.seen_at_startup
        else ""
    )
    reminder = (
        f"Reminders every {interval_text(reminder_seconds)} until it leaves bypass."
        if reminder_seconds > 0
        else "Reminders are off (/notification 10m to enable)."
    )
    return (
        "<b>UPS IN BYPASS MODE</b>\n\n"
        "Mains is passing straight to the outputs. "
        "Equipment is NOT protected by the battery."
        f"{note}\n\n"
        f"<b>Since:</b> {tracker.started_at.strftime(TIME_FORMAT)}\n"
        f"{_common_now(data, ups_watts)}\n\n"
        f"{reminder}"
    )


def reminder_message(
    tracker: BypassTracker, now: float, data: dict[str, str], ups_watts: float
) -> str:
    overload = (
        format_duration(tracker.overload_seconds)
        if tracker.first_overload_at is not None
        else "none"
    )
    return (
        "<b>UPS STILL IN BYPASS</b>\n\n"
        f"<b>In bypass for:</b> {_duration(tracker.elapsed(now), tracker.seen_at_startup)}\n"
        f"<b>Since:</b> {tracker.started_at.strftime(TIME_FORMAT)}\n"
        f"{_common_now(data, ups_watts)}\n"
        f"<b>Peak load so far:</b> {_peak_line(tracker.peak_load_percent, ups_watts)}\n"
        f"<b>Overload time so far:</b> {overload}"
    )


def left_message(
    summary: BypassSummary, data: dict[str, str], ups_watts: float
) -> str:
    first, last = summary.first_overload_at, summary.last_overload_at
    if first is None or last is None:
        overload = "<b>Overload:</b> none reported during bypass"
    else:
        overload = (
            f"<b>Overload time:</b> {format_duration(summary.overload_seconds)}\n"
            f"<b>Overload started:</b> {first.strftime(TIME_FORMAT)}\n"
            f"<b>Overload ended:</b> {last.strftime(TIME_FORMAT)}"
        )
    if summary.min_input_voltage is None or summary.max_input_voltage is None:
        voltage = "Unknown"
    elif summary.min_input_voltage == summary.max_input_voltage:
        voltage = f"{summary.min_input_voltage:g} V"
    else:
        voltage = f"{summary.min_input_voltage:g}–{summary.max_input_voltage:g} V"
    return (
        "<b>UPS LEFT BYPASS MODE</b>\n\n"
        f"<b>Bypass duration:</b> {_duration(summary.duration_seconds, summary.seen_at_startup)}\n"
        f"<b>From:</b> {summary.started_at.strftime(TIME_FORMAT)}\n"
        f"<b>To:</b> {summary.ended_at.strftime(TIME_FORMAT)}\n\n"
        f"<b>Peak load:</b> {_peak_line(summary.peak_load_percent, ups_watts)}\n"
        f"<b>Average load:</b> {_load(summary.average_load_percent, ups_watts)}\n"
        f"{overload}\n"
        f"<b>Input voltage range:</b> {voltage}\n\n"
        f"{_common_now(data, ups_watts)}"
    )
