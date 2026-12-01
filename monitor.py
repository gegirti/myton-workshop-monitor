"""Telegram entry point for the MYTON-3000 workshop monitor."""

from __future__ import annotations

import asyncio
import html
import logging
import signal
from datetime import datetime
from decimal import Decimal

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

import bypass
from bypass import BypassTracker
from calibration import CalibrationManager, CalibrationStore
from config import Config
from plotting import generate_plot
from power_controller import (
    CompletedPowerTest,
    PowerController,
    parse_duration,
    parse_powerstart_args,
)
from power_logger import (
    PowerSessionManager,
    SessionAlreadyActiveError,
    format_duration,
)
from settings import SettingsStore, parse_electricity_price
from telegram_calibration import baseline_command as handle_baseline_command
from ups import fmt_runtime, load_to_watts, read_ups, status_text

LOGGER = logging.getLogger(__name__)


def load_text(data: dict[str, str], ups_watts: float) -> str:
    raw_load = data.get("ups.load", "?")
    try:
        watts = round(load_to_watts(float(raw_load), ups_watts))
        return f"{html.escape(raw_load)}% (~{watts} W)"
    except (ValueError, TypeError):
        return f"{html.escape(raw_load)}%"


def ups_message(data: dict[str, str], ups_watts: float) -> str:
    value = lambda key: html.escape(data.get(key, "?"))
    return (
        "<b>MYTON-3000 UPS</b>\n\n"
        f"<b>Status:</b> {html.escape(status_text(data.get('ups.status', '?')))}\n"
        f"<b>Load:</b> {load_text(data, ups_watts)}\n\n"
        "<b>Battery</b>\n"
        f"Charge: {value('battery.charge')}%\n"
        f"Runtime: {fmt_runtime(data.get('battery.runtime'))}\n"
        f"Voltage: {value('battery.voltage')} V\n"
        f"Nominal: {value('battery.voltage.nominal')} V\n"
        f"Type: {value('battery.type')}\n\n"
        "<b>Output</b>\n"
        f"Voltage: {value('output.voltage')} V\n"
        f"Frequency: {value('output.frequency')} Hz\n\n"
        "<b>Device</b>\n"
        f"{value('ups.mfr')} {value('ups.model')}"
    )


def _number(value: object, suffix: str = "", decimals: int = 0) -> str:
    if value is None:
        return "Unknown"
    try:
        return f"{float(value):.{decimals}f}{suffix}"
    except (TypeError, ValueError):
        return "Unknown"


def _cost_summary(completed: CompletedPowerTest) -> str:
    price = completed.electricity_price
    if price is None:
        return "Cost estimate\nNot configured; use /price <amount> <currency>"
    stats = completed.result.statistics
    energy_kwh = Decimal(str(stats["printer_energy_wh"] or 0)) / Decimal("1000")
    average_kw = Decimal(str(stats["avg_printer_watts"] or 0)) / Decimal("1000")
    cost = energy_kwh * price.amount
    hourly_cost = average_kw * price.amount

    def money(value: Decimal) -> str:
        places = (
            Decimal("0.0001")
            if value != 0 and abs(value) < Decimal("0.01")
            else Decimal("0.01")
        )
        return f"{value.quantize(places)} {price.currency}"

    return (
        "Cost estimate\n"
        f"Rate: {price.amount_per_kwh} {price.currency}/kWh\n"
        f"Job: {money(cost)}\n"
        f"At average load: {money(hourly_cost)}/hour"
    )


def session_summary(completed: CompletedPowerTest) -> str:
    result = completed.result
    stats = result.statistics
    return (
        "POWER TEST COMPLETE\n\n"
        f"{result.session.name}\n"
        f"Session ID: {result.session.session_id}\n"
        f"Start: {result.session.started_at.astimezone():%Y-%m-%d %H:%M:%S %Z}\n"
        f"Finish: {result.finished_at.astimezone():%Y-%m-%d %H:%M:%S %Z}\n"
        f"Duration: {format_duration(float(stats['duration_seconds'] or 0))}\n"
        f"Samples: {stats['sample_count']}\n"
        f"Stopped: {completed.stop_reason}\n\n"
        "UPS total\n"
        f"Average: {_number(stats['avg_total_watts'], ' W')}\n"
        f"Minimum: {_number(stats['min_total_watts'], ' W')}\n"
        f"Maximum: {_number(stats['max_total_watts'], ' W')}\n"
        f"Average load: {_number(stats['avg_load_percent'], '%', 1)}\n"
        f"Energy: {_number(stats['total_energy_wh'], ' Wh', 1)}\n\n"
        "Printer contribution\n"
        f"Baseline: {result.baseline_watts:.1f} W"
        f" ± {result.baseline_uncertainty_watts:.1f} W\n"
        f"Calibration: {result.baseline_source}\n"
        f"Average: {_number(stats['avg_printer_watts'], ' W')}\n"
        f"Minimum: {_number(stats['min_printer_watts'], ' W')}\n"
        f"Maximum: {_number(stats['max_printer_watts'], ' W')}\n"
        f"Energy: {_number(stats['printer_energy_wh'], ' Wh', 1)}\n\n"
        "Battery\n"
        f"Start: {_number(stats['starting_battery_charge'], '%')}\n"
        f"End: {_number(stats['ending_battery_charge'], '%')}\n"
        f"Start voltage: {_number(stats['starting_battery_voltage'], ' V', 1)}\n"
        f"End voltage: {_number(stats['ending_battery_voltage'], ' V', 1)}\n\n"
        f"{_cost_summary(completed)}"
    )


class WorkshopBot:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.reader = lambda: read_ups(config.ups_name, config.nut_timeout)
        self.calibration_store = CalibrationStore(config.data_dir / "baseline.json")
        saved_calibration = self.calibration_store.load(config.ups_watts)
        baseline_watts = (
            saved_calibration.baseline_watts
            if saved_calibration is not None
            else config.baseline_watts
        )
        baseline_uncertainty = (
            saved_calibration.uncertainty_watts
            if saved_calibration is not None
            else 0.0
        )
        baseline_source = (
            f"calibration {saved_calibration.calibration_id}"
            if saved_calibration is not None
            else "configured fallback"
        )
        self.manager = PowerSessionManager(
            reader=self.reader,
            data_dir=config.data_dir,
            ups_watts=config.ups_watts,
            baseline_watts=baseline_watts,
            sample_interval=config.power_sample_interval,
            baseline_uncertainty_watts=baseline_uncertainty,
            baseline_source=baseline_source,
            failure_warning_threshold=config.nut_failure_warning_threshold,
        )
        self.settings_store = SettingsStore(config.data_dir / "settings.json")
        self.electricity_price = self.settings_store.load_price()
        self.bypass_reminder_seconds = self.settings_store.load_bypass_reminder_seconds(
            bypass.DEFAULT_REMINDER_SECONDS
        )
        self.bypass_tracker: BypassTracker | None = None
        self.power = PowerController(
            manager=self.manager,
            idle_duration_seconds=config.auto_stop_idle_duration,
            idle_uncertainty_multiplier=config.auto_stop_idle_uncertainty_multiplier,
            activity_uncertainty_multiplier=config.auto_stop_activity_uncertainty_multiplier,
            activity_confirm_samples=config.auto_stop_activity_confirm_samples,
        )
        self.calibration = CalibrationManager(
            reader=self.reader,
            store=self.calibration_store,
            data_dir=config.data_dir,
            ups_watts=config.ups_watts,
            sample_interval=config.calibration_sample_interval,
            duration=config.calibration_duration,
            failure_warning_threshold=config.nut_failure_warning_threshold,
        )

    async def ups_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        if update.effective_message is None:
            return
        try:
            data = await asyncio.to_thread(
                read_ups, self.config.ups_name, self.config.nut_timeout
            )
            text = ups_message(data, self.config.ups_watts)
            tracker = self.bypass_tracker
            if tracker is not None:
                elapsed = tracker.elapsed(asyncio.get_running_loop().time())
                text += f"\n\n<b>In bypass for:</b> {format_duration(elapsed)}"
            await update.effective_message.reply_text(text, parse_mode="HTML")
        except Exception as exc:
            LOGGER.exception("UPS command failed")
            await update.effective_message.reply_text(f"UPS error:\n{exc}")

    async def baseline_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        await handle_baseline_command(self, update, context)

    async def help_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        del context
        if update.effective_message is None:
            return
        await update.effective_message.reply_text(
            "WORKSHOP POWER MONITOR\n\n"
            "/ups — current UPS state\n"
            "/baseline — run or view baseline calibration\n"
            "/baseline status — calibration progress/current value\n"
            "/price — show electricity price\n"
            "/price <amount> <currency> — save price per kWh\n"
            "/price clear — remove saved price\n"
            "/powerstart <name> [duration] — start a test\n"
            "/powerstatus — current test and timer state\n"
            "/powerstop — stop manually and send results\n"
            "/notification — bypass reminder interval\n"
            "/notification <duration> — remind every N while in bypass\n"
            "/notification off — only enter/leave bypass alerts\n\n"
            "Durations: 4h, 90m, or 2h30m. Example:\n"
            "/powerstart hi_benchy 4h\n\n"
            "For timed tests, the duration is a hard maximum. After printer "
            "activity is detected above calibrated noise, five continuous "
            "minutes back at calibrated idle ends the test early."
        )

    async def notification_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        message = update.effective_message
        if message is None:
            return
        args = list(context.args or [])
        if len(args) > 1:
            await message.reply_text(
                "Usage: /notification, /notification 10m, or /notification off"
            )
            return
        if args:
            raw = args[0].strip().lower()
            if raw in {"off", "0", "stop", "none"}:
                seconds = 0.0
            else:
                try:
                    seconds = parse_duration(raw)
                except ValueError as exc:
                    await message.reply_text(f"{exc}. Example: /notification 30m")
                    return
                if seconds < bypass.MIN_REMINDER_SECONDS:
                    await message.reply_text("Minimum reminder interval is 1m.")
                    return
            try:
                await asyncio.to_thread(
                    self.settings_store.save_bypass_reminder_seconds, seconds
                )
            except OSError as exc:
                LOGGER.exception("Could not save bypass reminder interval")
                await message.reply_text(f"Could not save setting: {exc}")
                return
            self.bypass_reminder_seconds = seconds
            tracker = self.bypass_tracker
            if tracker is not None:
                # Count the new interval from now rather than firing at once.
                tracker.mark_reminded(asyncio.get_running_loop().time())

        interval = bypass.interval_text(self.bypass_reminder_seconds)
        lines = [
            "<b>Bypass notifications</b>\n",
            f"<b>Reminder interval:</b> {interval}",
        ]
        tracker = self.bypass_tracker
        if tracker is None:
            lines.append("<b>UPS:</b> not in bypass")
        else:
            elapsed = tracker.elapsed(asyncio.get_running_loop().time())
            lines.append(
                f"<b>UPS:</b> in bypass for {format_duration(elapsed)} "
                f"(since {tracker.started_at.strftime(bypass.TIME_FORMAT)})"
            )
        lines.append(
            "\nEnter/leave bypass alerts are always sent. "
            "Set with /notification 5m, 30m, 1h, or off."
        )
        await message.reply_text("\n".join(lines), parse_mode="HTML")

    async def price_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if update.effective_message is None:
            return
        if not context.args:
            if self.electricity_price is None:
                await update.effective_message.reply_text(
                    "No electricity price is configured.\n"
                    "Use /price <amount_per_kWh> <currency>, for example "
                    "/price 2.75 TRY"
                )
            else:
                price = self.electricity_price
                await update.effective_message.reply_text(
                    "ELECTRICITY PRICE\n\n"
                    f"{price.amount_per_kwh} {price.currency}/kWh\n\n"
                    "Use /price clear to remove it."
                )
            return

        if len(context.args) == 1 and context.args[0].lower() == "clear":
            await asyncio.to_thread(self.settings_store.save_price, None)
            self.electricity_price = None
            await update.effective_message.reply_text("Electricity price cleared.")
            return

        if len(context.args) != 2:
            await update.effective_message.reply_text(
                "Usage: /price <amount_per_kWh> <currency>\n"
                "Example: /price 2.75 TRY"
            )
            return
        try:
            price = parse_electricity_price(context.args[0], context.args[1])
            await asyncio.to_thread(self.settings_store.save_price, price)
        except (OSError, ValueError) as exc:
            LOGGER.exception("Could not save electricity price")
            await update.effective_message.reply_text(
                f"Could not set electricity price: {exc}"
            )
            return
        self.electricity_price = price
        await update.effective_message.reply_text(
            "ELECTRICITY PRICE SAVED\n\n"
            f"{price.amount_per_kwh} {price.currency}/kWh\n"
            "It will be included in future power-test results."
        )

    async def power_start_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if update.effective_message is None:
            return
        if self.calibration.active is not None:
            await update.effective_message.reply_text(
                "A baseline calibration is active. Wait for it to finish before starting a power test."
            )
            return
        try:
            name, max_duration = parse_powerstart_args(context.args)
        except ValueError as exc:
            await update.effective_message.reply_text(str(exc))
            return

        chat_id = update.effective_message.chat_id

        async def automatic_complete(completed: CompletedPowerTest) -> None:
            await self.send_completed_test(context.bot, chat_id, completed)

        try:
            state = await self.power.start(
                name,
                max_duration,
                self.electricity_price,
                automatic_complete,
            )
        except SessionAlreadyActiveError as exc:
            await update.effective_message.reply_text(str(exc))
            return
        except Exception as exc:
            LOGGER.exception("Could not start power session")
            await update.effective_message.reply_text(f"Could not start power test: {exc}")
            return

        session = state.session
        timer_text = (
            f"Maximum duration: {format_duration(max_duration)}\n"
            if max_duration is not None
            else "Maximum duration: none (use /powerstop)\n"
        )
        if state.idle_threshold_watts is not None:
            smart_text = (
                "Smart finish: enabled\n"
                f"Activity threshold: >{state.activity_threshold_watts:.1f} W "
                "printer contribution\n"
                f"Idle threshold: ≤{state.idle_threshold_watts:.1f} W for "
                f"{format_duration(state.idle_duration_seconds)}\n"
            )
        elif max_duration is not None:
            smart_text = (
                "Smart finish: unavailable until /baseline provides a "
                "non-zero uncertainty; maximum timer remains active.\n"
            )
        else:
            smart_text = "Smart finish: only used with a timed test.\n"

        await update.effective_message.reply_text(
            "POWER TEST STARTED\n\n"
            f"{session.name}\n"
            f"Session ID: {session.session_id}\n"
            f"UPS state: {status_text(session.starting_ups_state) or 'Unknown'}\n"
            f"Battery: {_number(session.starting_battery_charge, '%')}\n"
            f"Battery voltage: {_number(session.starting_battery_voltage, ' V', 1)}\n"
            f"Baseline: {self.manager.baseline_watts:.1f} W"
            f" ± {self.manager.baseline_uncertainty_watts:.1f} W\n"
            f"{timer_text}"
            f"{smart_text}"
            f"Sampling every {self.config.power_sample_interval:g} seconds."
        )

    async def power_status_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        del context
        if update.effective_message is None:
            return
        status = self.power.status()
        if status is None:
            await update.effective_message.reply_text("No power test is active.")
            return
        latest = status["latest"]
        if not isinstance(latest, dict):
            await update.effective_message.reply_text(
                f"Power test '{status['name']}' is active but has no samples yet."
            )
            return

        remaining = status["remaining_seconds"]
        if remaining is None:
            timer_text = "Timer: manual stop"
        else:
            timer_text = f"Maximum timer remaining: {format_duration(float(remaining))}"

        if status["smart_stop_enabled"]:
            if not status["activity_detected"]:
                smart_text = (
                    "Smart finish: waiting for sustained printer activity "
                    f"(>{float(status['activity_threshold_watts']):.1f} W)"
                )
            elif status["idle_remaining_seconds"] is not None:
                smart_text = (
                    "Smart finish: calibrated idle; finishes in "
                    f"{format_duration(float(status['idle_remaining_seconds']))} "
                    "if idle continues"
                )
            else:
                smart_text = (
                    "Smart finish: activity detected; watching for calibrated idle "
                    f"(≤{float(status['idle_threshold_watts']):.1f} W)"
                )
        else:
            smart_text = "Smart finish: not active"

        await update.effective_message.reply_text(
            "POWER TEST ACTIVE\n\n"
            f"{status['name']}\n"
            f"Session ID: {status['session_id']}\n"
            f"Elapsed: {format_duration(float(status['elapsed_seconds']))}\n"
            f"{timer_text}\n"
            f"{smart_text}\n"
            f"Load: {_number(latest.get('ups.load'), '%')}\n"
            f"UPS total: {_number(latest.get('total_watts'), ' W')}\n"
            f"Printer estimate: {_number(latest.get('printer_watts'), ' W')}\n"
            f"Battery: {_number(latest.get('battery.charge'), '%')}\n"
            f"Runtime: {fmt_runtime(latest.get('battery.runtime'))}\n"
            f"Samples: {status['sample_count']}"
        )

    async def send_completed_test(
        self, telegram_bot: object, chat_id: int, completed: CompletedPowerTest
    ) -> None:
        result = completed.result
        try:
            await telegram_bot.send_message(
                chat_id=chat_id, text=session_summary(completed)
            )
        except Exception:
            LOGGER.exception("Could not send completed-test summary to Telegram")

        try:
            plot_path = await asyncio.to_thread(
                generate_plot, result, result.baseline_watts
            )
            with plot_path.open("rb") as plot:
                await telegram_bot.send_photo(
                    chat_id=chat_id,
                    photo=plot,
                    caption=f"Power graph · {result.session.name}",
                )
        except Exception:
            LOGGER.exception("Could not generate or send power plot")
            try:
                await telegram_bot.send_message(
                    chat_id=chat_id,
                    text="The test data was saved, but the graph could not be sent.",
                )
            except Exception:
                LOGGER.exception("Could not report plot failure to Telegram")

    async def power_stop_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if update.effective_message is None:
            return
        try:
            completed = await self.power.stop("manual stop")
        except Exception as exc:
            LOGGER.exception("Could not stop power session")
            await update.effective_message.reply_text(f"Could not stop power test: {exc}")
            return
        if completed is None:
            await update.effective_message.reply_text("No power test is active.")
            return
        await self.send_completed_test(
            context.bot, update.effective_message.chat_id, completed
        )


def update_bypass(
    bot: WorkshopBot, data: dict[str, str], now: float, first_reading: bool
) -> list[str]:
    """Advance bypass tracking with one UPS reading; return messages to send."""
    in_bypass = "BYPASS" in data.get("ups.status", "").split()
    tracker = bot.bypass_tracker
    wall = datetime.now()
    watts = bot.config.ups_watts

    if in_bypass and tracker is None:
        tracker = BypassTracker(now, wall, data, seen_at_startup=first_reading)
        bot.bypass_tracker = tracker
        return [
            bypass.entered_message(tracker, data, watts, bot.bypass_reminder_seconds)
        ]
    if in_bypass and tracker is not None:
        tracker.sample(now, wall, data)
        if tracker.reminder_due(now, bot.bypass_reminder_seconds):
            tracker.mark_reminded(now)
            return [bypass.reminder_message(tracker, now, data, watts)]
        return []
    if tracker is not None:
        bot.bypass_tracker = None
        return [bypass.left_message(tracker.finish(now, wall), data, watts)]
    return []


async def monitor_ups(app: Application, bot: WorkshopBot) -> None:
    last_status: str | None = None
    outage_started: float | None = None
    consecutive_failures = 0
    loop = asyncio.get_running_loop()
    # Bypass messages are queued and retried, because the tracker has already
    # moved on and the transition will not be detected a second time.
    bypass_outbox: list[str] = []
    first_reading = True

    while True:
        try:
            data = await asyncio.to_thread(
                read_ups, bot.config.ups_name, bot.config.nut_timeout
            )
            status = data.get("ups.status", "")
            previous = set(last_status.split()) if last_status is not None else set()
            current = set(status.split())
            notifications: list[str] = []

            if last_status is not None and "OB" in current and "OB" not in previous:
                outage_started = loop.time()
                notifications.append(
                    "<b>POWER FAILURE</b>\n\nUPS switched to battery.\n\n"
                    f"<b>Status:</b> {html.escape(status_text(status))}\n"
                    f"<b>Load:</b> {load_text(data, bot.config.ups_watts)}\n"
                    f"<b>Battery:</b> {html.escape(data.get('battery.charge', '?'))}%\n"
                    f"<b>Runtime:</b> {fmt_runtime(data.get('battery.runtime'))}\n"
                    f"<b>Battery voltage:</b> {html.escape(data.get('battery.voltage', '?'))} V"
                )
            if last_status is not None and "OL" in current and "OB" in previous:
                duration = (
                    format_duration(loop.time() - outage_started)
                    if outage_started is not None
                    else "Unknown"
                )
                notifications.append(
                    "<b>POWER RESTORED</b>\n\nUPS is back on mains power.\n\n"
                    f"<b>Outage duration:</b> {duration}\n"
                    f"<b>Status:</b> {html.escape(status_text(status))}\n"
                    f"<b>Load:</b> {load_text(data, bot.config.ups_watts)}\n"
                    f"<b>Battery:</b> {html.escape(data.get('battery.charge', '?'))}%"
                )
                outage_started = None
            if last_status is not None and "LB" in current and "LB" not in previous:
                notifications.append(
                    "<b>UPS LOW BATTERY</b>\n\n"
                    f"<b>Battery:</b> {html.escape(data.get('battery.charge', '?'))}%\n"
                    f"<b>Runtime:</b> {fmt_runtime(data.get('battery.runtime'))}\n"
                    f"<b>Load:</b> {load_text(data, bot.config.ups_watts)}"
                )
            if last_status is not None and "OVER" in current and "OVER" not in previous:
                notifications.append(
                    "<b>UPS OVERLOAD</b>\n\n"
                    f"<b>Load:</b> {load_text(data, bot.config.ups_watts)}"
                )

            bypass_outbox.extend(
                update_bypass(bot, data, loop.time(), first_reading)
            )
            first_reading = False

            all_sent = True
            for message in notifications:
                try:
                    await app.bot.send_message(
                        chat_id=bot.config.telegram_chat_id,
                        text=message,
                        parse_mode="HTML",
                    )
                except Exception:
                    all_sent = False
                    LOGGER.exception("Could not send UPS state notification")
            if all_sent:
                last_status = status
            while bypass_outbox:
                try:
                    await app.bot.send_message(
                        chat_id=bot.config.telegram_chat_id,
                        text=bypass_outbox[0],
                        parse_mode="HTML",
                    )
                except Exception:
                    LOGGER.exception("Could not send bypass notification; will retry")
                    break
                bypass_outbox.pop(0)
            del bypass_outbox[:-10]
            if consecutive_failures:
                LOGGER.info("NUT outage monitoring recovered")
            consecutive_failures = 0
        except asyncio.CancelledError:
            raise
        except Exception:
            consecutive_failures += 1
            LOGGER.exception("UPS monitoring cycle failed")
            if consecutive_failures >= bot.config.nut_failure_warning_threshold:
                LOGGER.warning(
                    "NUT outage monitoring has failed %d consecutive times",
                    consecutive_failures,
                )
        await asyncio.sleep(bot.config.monitor_interval)


async def telegram_error_handler(
    update: object, context: ContextTypes.DEFAULT_TYPE
) -> None:
    del update
    LOGGER.error("Telegram update failed", exc_info=context.error)


async def main() -> None:
    config = Config.from_env()
    config.data_dir.mkdir(parents=True, exist_ok=True)
    bot = WorkshopBot(config)
    app = Application.builder().token(config.telegram_bot_token).build()
    app.add_handler(CommandHandler("help", bot.help_command))
    app.add_handler(CommandHandler("price", bot.price_command))
    app.add_handler(CommandHandler("notification", bot.notification_command))
    app.add_handler(CommandHandler("ups", bot.ups_command))
    app.add_handler(CommandHandler("powerstart", bot.power_start_command))
    app.add_handler(CommandHandler("powerstop", bot.power_stop_command))
    app.add_handler(CommandHandler("powerstatus", bot.power_status_command))
    app.add_handler(CommandHandler("baseline", bot.baseline_command))
    app.add_handler(CommandHandler("calibrate", bot.baseline_command))
    app.add_error_handler(telegram_error_handler)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stop_event.set)

    monitor_task: asyncio.Task[None] | None = None
    try:
        await app.initialize()
        await app.start()
        if app.updater is None:
            raise RuntimeError("Telegram updater is unavailable")
        await app.updater.start_polling()
        monitor_task = asyncio.create_task(
            monitor_ups(app, bot), name="ups-outage-monitor"
        )
        LOGGER.info("Workshop monitor started")
        await stop_event.wait()
    finally:
        await bot.calibration.shutdown()
        await bot.power.shutdown()
        if monitor_task is not None:
            monitor_task.cancel()
            try:
                await monitor_task
            except asyncio.CancelledError:
                pass
        if app.updater is not None and app.updater.running:
            await app.updater.stop()
        if app.running:
            await app.stop()
        await app.shutdown()
        LOGGER.info("Workshop monitor stopped")


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
