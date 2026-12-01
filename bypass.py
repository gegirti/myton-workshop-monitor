"""Overload/bypass episode tracking: duration, load peak, and reminders.

The MYTON-3000 (PHOENIXTEC, usbhid-ups) beeps and may switch to bypass when
overloaded, but NUT keeps reporting ``OL CHRG`` without OVER or BYPASS flags.
An episode therefore starts on any of: load above the configured limit, an
OVER flag, or a BYPASS flag. It ends after the condition has been clear for a
short hold time, so a load hovering around the limit does not spam messages.
"""

from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import datetime

from power_logger import format_duration
from ups import load_to_watts, optional_float, status_text

DEFAULT_REMINDER_SECONDS = 600.0
MIN_REMINDER_SECONDS = 60.0
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


def alert_reasons(data: dict[str, str], load_limit_percent: float) -> list[str]:
    """Why this reading counts as overload/bypass; empty when it is normal."""
    flags = set(data.get("ups.status", "").split())
    reasons: list[str] = []
    load = optional_float(data, "ups.load")
    if load is not None and load > load_limit_percent:
        reasons.append(f"load {load:g}% is above {load_limit_percent:g}%")
    if "OVER" in flags:
        reasons.append("UPS reports OVERLOAD")
    if "BYPASS" in flags:
        reasons.append("UPS reports BYPASS")
    return reasons


@dataclass
class EpisodeSummary:
    started_at: datetime
    ended_at: datetime
    duration_seconds: float
    seen_at_startup: bool
    peak_load_percent: float | None
    peak_at: datetime | None
    average_load_percent: float | None
    bypass_reported: bool
    min_input_voltage: float | None
    max_input_voltage: float | None


class BypassTracker:
    """Follows one overload/bypass episode from UPS samples.

    ``now`` is a monotonic clock value; ``wall`` is the local wall-clock time.
    Durations come from the monotonic clock so clock adjustments do not skew them.
    """

    def __init__(
        self,
        now: float,
        wall: datetime,
        data: dict[str, str],
        reasons: list[str],
        seen_at_startup: bool = False,
    ) -> None:
        self.started_mono = now
        self.started_at = wall
        self.reasons = reasons
        self.seen_at_startup = seen_at_startup
        self.last_reminder_mono = now
        self.peak_load_percent: float | None = None
        self.peak_at: datetime | None = None
        self.bypass_reported = False
        self.min_input_voltage: float | None = None
        self.max_input_voltage: float | None = None
        self.clear_since: tuple[float, datetime] | None = None
        self._load_seconds = 0.0
        self._load_weighted_sum = 0.0
        self._last_mono = now
        self._last_load: float | None = None
        self._observe(wall, data)

    def elapsed(self, now: float) -> float:
        end = self.clear_since[0] if self.clear_since is not None else now
        return max(end - self.started_mono, 0.0)

    def sample(
        self, now: float, wall: datetime, data: dict[str, str], active: bool
    ) -> None:
        self._accumulate(now)
        if active:
            self.clear_since = None
            self._observe(wall, data)
        elif self.clear_since is None:
            self.clear_since = (now, wall)
            # Normal readings after the condition cleared are not part of the
            # episode's load statistics.
            self._last_load = None

    def cleared(self, now: float, hold_seconds: float) -> bool:
        return self.clear_since is not None and now - self.clear_since[0] >= hold_seconds

    def reminder_due(self, now: float, interval_seconds: float) -> bool:
        return (
            interval_seconds > 0
            and self.clear_since is None
            and now - self.last_reminder_mono >= interval_seconds
        )

    def mark_reminded(self, now: float) -> None:
        self.last_reminder_mono = now

    def finish(self, now: float, wall: datetime) -> EpisodeSummary:
        self._accumulate(now)
        end_mono, end_wall = self.clear_since or (now, wall)
        average = (
            self._load_weighted_sum / self._load_seconds
            if self._load_seconds > 0
            else self.peak_load_percent
        )
        return EpisodeSummary(
            started_at=self.started_at,
            ended_at=end_wall,
            duration_seconds=max(end_mono - self.started_mono, 0.0),
            seen_at_startup=self.seen_at_startup,
            peak_load_percent=self.peak_load_percent,
            peak_at=self.peak_at,
            average_load_percent=average,
            bypass_reported=self.bypass_reported,
            min_input_voltage=self.min_input_voltage,
            max_input_voltage=self.max_input_voltage,
        )

    def _accumulate(self, now: float) -> None:
        dt = max(now - self._last_mono, 0.0)
        if self._last_load is not None:
            self._load_seconds += dt
            self._load_weighted_sum += self._last_load * dt
        self._last_mono = now

    def _observe(self, wall: datetime, data: dict[str, str]) -> None:
        load = optional_float(data, "ups.load")
        self._last_load = load
        if load is not None and (
            self.peak_load_percent is None or load > self.peak_load_percent
        ):
            self.peak_load_percent = load
            self.peak_at = wall

        if "BYPASS" in data.get("ups.status", "").split():
            self.bypass_reported = True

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
        return f"at least {text} (already active when the monitor started)"
    return text


def _common_now(data: dict[str, str], ups_watts: float) -> str:
    value = lambda key: html.escape(data.get(key, "?"))
    raw_load = optional_float(data, "ups.load")
    return (
        f"<b>Status:</b> {html.escape(status_text(data.get('ups.status', '?')))}\n"
        f"<b>Load now:</b> {_load(raw_load, ups_watts)}\n"
        f"<b>Input voltage:</b> {value('input.voltage')} V\n"
        f"<b>Output voltage:</b> {value('output.voltage')} V\n"
        f"<b>Battery:</b> {value('battery.charge')}%"
    )


def entered_message(
    tracker: BypassTracker,
    data: dict[str, str],
    ups_watts: float,
    reminder_seconds: float,
) -> str:
    note = (
        "\nIt was already active when the monitor started."
        if tracker.seen_at_startup
        else ""
    )
    reminder = (
        f"Reminders every {interval_text(reminder_seconds)} until it is back to normal."
        if reminder_seconds > 0
        else "Reminders are off (/notification 10m to enable)."
    )
    return (
        "<b>UPS OVERLOAD / BYPASS</b>\n\n"
        "The UPS is overloaded and beeping. It may switch to bypass, where "
        "equipment is NOT protected by the battery. Reduce the load."
        f"{note}\n\n"
        f"<b>Reason:</b> {html.escape('; '.join(tracker.reasons))}\n"
        f"<b>Since:</b> {tracker.started_at.strftime(TIME_FORMAT)}\n"
        f"{_common_now(data, ups_watts)}\n\n"
        f"{reminder}"
    )


def reminder_message(
    tracker: BypassTracker, now: float, data: dict[str, str], ups_watts: float
) -> str:
    return (
        "<b>UPS STILL OVERLOADED / IN BYPASS</b>\n\n"
        f"<b>For:</b> {_duration(tracker.elapsed(now), tracker.seen_at_startup)}\n"
        f"<b>Since:</b> {tracker.started_at.strftime(TIME_FORMAT)}\n"
        f"{_common_now(data, ups_watts)}\n"
        f"<b>Peak load so far:</b> {_peak_line(tracker.peak_load_percent, ups_watts)}"
    )


def left_message(
    summary: EpisodeSummary, data: dict[str, str], ups_watts: float
) -> str:
    if summary.min_input_voltage is None or summary.max_input_voltage is None:
        voltage = "Unknown"
    elif summary.min_input_voltage == summary.max_input_voltage:
        voltage = f"{summary.min_input_voltage:g} V"
    else:
        voltage = f"{summary.min_input_voltage:g}–{summary.max_input_voltage:g} V"
    peak_time = (
        f" at {summary.peak_at.strftime('%H:%M:%S')}" if summary.peak_at else ""
    )
    bypass_line = (
        "<b>UPS reported BYPASS:</b> yes\n" if summary.bypass_reported else ""
    )
    return (
        "<b>UPS BACK TO NORMAL</b>\n\n"
        f"<b>Overload/bypass duration:</b> {_duration(summary.duration_seconds, summary.seen_at_startup)}\n"
        f"<b>From:</b> {summary.started_at.strftime(TIME_FORMAT)}\n"
        f"<b>To:</b> {summary.ended_at.strftime(TIME_FORMAT)}\n\n"
        f"<b>Peak load:</b> {_peak_line(summary.peak_load_percent, ups_watts)}{peak_time}\n"
        f"<b>Average load:</b> {_load(summary.average_load_percent, ups_watts)}\n"
        f"{bypass_line}"
        f"<b>Input voltage range:</b> {voltage}\n\n"
        f"{_common_now(data, ups_watts)}"
    )
