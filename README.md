# MYTON-3000 Workshop Power Monitor

A lightweight Raspberry Pi service that reads a MYTON-3000 UPS through Network UPS Tools (NUT), reports UPS state through Telegram, sends automatic mains-failure/recovery, low-battery, and overload/bypass alerts with duration and peak-load summaries, and records named power-measurement sessions for workshop equipment such as 3D printers.

## Requirements

- Raspberry Pi OS or another Debian-based Linux distribution
- Python 3.10 or newer
- NUT configured with `usbhid-ups`
- A working `upsc myton@localhost` command
- A Telegram bot token and destination chat ID

The known UPS USB identity is PHOENIXTEC InnovaBasicG2, VID `06DA`, PID `FFFF`. Verify NUT independently before starting the monitor:

```bash
upsc myton@localhost
```

## Installation

```bash
sudo apt update
sudo apt install -y network-ups-tools python3 python3-venv
cd /opt/workshop-monitor
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt
```

Matplotlib is preferred for completed-test graphs. If it is unavailable or fails at runtime, a local Pillow fallback creates the graph using Debian's DejaVu fonts. Both paths work headlessly and do not depend on an external chart service. No database or web framework is required.

## Configuration

Configuration is read directly from environment variables; the application deliberately does not load `.env` files and therefore needs no dotenv dependency. Copy `.env.example` to a protected location outside the repository:

```bash
sudo install -m 600 .env.example /etc/workshop-monitor.env
sudo editor /etc/workshop-monitor.env
```

Set the real `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in that file. Never commit either value.

| Variable | Default | Purpose |
| --- | ---: | --- |
| `TELEGRAM_BOT_TOKEN` | required | Telegram bot token |
| `TELEGRAM_CHAT_ID` | required | Chat receiving automatic UPS alerts |
| `UPS_NAME` | `myton@localhost` | NUT UPS identifier |
| `UPS_WATTS` | `2700` | Rated real output power |
| `BASELINE_WATTS` | `0` | Uncalibrated fallback; run `/baseline` before measuring |
| `POWER_SAMPLE_INTERVAL` | `5` | Active-session sampling seconds |
| `CALIBRATION_DURATION` | `300` | Baseline calibration duration in seconds |
| `CALIBRATION_SAMPLE_INTERVAL` | `5` | Calibration sampling seconds |
| `AUTO_STOP_IDLE_DURATION` | `300` | Continuous calibrated-idle seconds before early stop |
| `AUTO_STOP_IDLE_UNCERTAINTY_MULTIPLIER` | `3` | Idle band as a multiple of calibration uncertainty |
| `AUTO_STOP_ACTIVITY_UNCERTAINTY_MULTIPLIER` | `6` | Activity threshold as a multiple of calibration uncertainty |
| `AUTO_STOP_ACTIVITY_CONFIRM_SAMPLES` | `3` | Consecutive active samples needed to arm early stop |
| `UPS_MONITOR_INTERVAL` | `5` | Outage-monitor polling seconds (existing behavior) |
| `OVERLOAD_LOAD_PERCENT` | `100` | Load above this starts an overload/bypass alert |
| `OVERLOAD_CLEAR_SECONDS` | `30` | Load must stay normal this long before "back to normal" |
| `NUT_TIMEOUT` | `5` | Timeout for each `upsc` call |
| `NUT_FAILURE_WARNING_THRESHOLD` | `3` | Consecutive failures before explicit warning |
| `DATA_DIR` | `data` | CSV and PNG output directory |

Relative `DATA_DIR` paths are relative to the service `WorkingDirectory`.

## Telegram commands

- `/help` — list commands and timer syntax
- `/ups` — current UPS details (existing behavior)
- `/baseline` or `/calibrate` — start calibration; call again for progress
- `/baseline status` — show the active or currently saved calibration
- `/price` — show the saved electricity price
- `/price <amount> <currency>` — save a price per kWh, for example `/price 2.75 TRY`
- `/price clear` — remove the saved price
- `/powerstart <name> [duration]` — start a test, optionally with `4h`, `90m`, or `2h30m`
- `/powerstatus` — latest values, samples, timer, and smart-finish state
- `/powerstop` — stop, calculate statistics/energy, and send a PNG graph
- `/notification` — show the overload/bypass reminder interval and how long it has lasted
- `/notification <duration>` — while overloaded/in bypass, send a reminder every `5m`, `30m`, `1h`, … (default `10m`, minimum `1m`)
- `/notification off` — only the start/back-to-normal alerts

## Overload / bypass alerts

The MYTON-3000 beeps when overloaded and may switch to bypass, but over USB NUT keeps reporting `OL CHRG` with no `OVER` or `BYPASS` flag (seen at 111% load). The alert is therefore triggered by the load reading itself: as soon as a poll sees `ups.load` above `OVERLOAD_LOAD_PERCENT` (default 100%), or NUT reports `OVER` or `BYPASS`, the bot sends **UPS OVERLOAD / BYPASS** with the reason, load, input/output voltage, and battery charge.

While it lasts, a reminder repeats at the `/notification` interval with elapsed time, current load, and peak load so far. Once the load has stayed normal for `OVERLOAD_CLEAR_SECONDS` (default 30 s, so a load hovering around the limit does not spam), the bot sends **UPS BACK TO NORMAL**: duration, start/end time, peak load with time and how far it exceeded the rating, time-weighted average load, whether NUT reported BYPASS, and the input-voltage range. If the condition is already present when the service starts, durations are reported as "at least". `/ups` shows the current duration. Detection runs on the outage-monitor poll (`UPS_MONITOR_INTERVAL`), so the first alert arrives within one polling interval.

## systemd

An example unit is provided. Adjust `User`, `WorkingDirectory`, and `ExecStart` if the repository is installed elsewhere. To install it for the paths shown above:

```bash
sudo cp workshop-monitor.service.example /etc/systemd/system/workshop-monitor.service
sudo systemctl daemon-reload
sudo systemctl enable --now workshop-monitor.service
sudo systemctl status workshop-monitor.service
journalctl -u workshop-monitor.service -f
```

If an existing working unit already runs `monitor.py`, keep it and add `EnvironmentFile=/etc/workshop-monitor.env` plus the correct virtual-environment `ExecStart`. The process handles SIGTERM, cancels its owned background tasks, and closes Telegram cleanly during restart or shutdown.

## Tests

Tests use the Python standard library and do not contact a UPS or Telegram:

```bash
python3 -m unittest discover -v
```

For a syntax check:

```bash
python3 -m compileall -q monitor.py bypass.py config.py ups.py power_logger.py power_controller.py settings.py calibration.py plotting.py telegram_calibration.py tests
```

## Measurement limitations

The UPS reports load as integer percentage points. On a 2700 W UPS, one percentage point represents approximately 27 W, so measurements are approximate and quantized. They are suitable for workshop trends and comparisons, not billing-grade measurement.

There is no universal background-load assumption. A fresh installation starts with a 0 W uncalibrated fallback; every installation should run `/baseline` with its normal background devices on and the measured equipment off. Recalibrate whenever that setup changes. Printer power is estimated as `max(total watts - calibrated baseline watts, 0)`.

An abrupt power loss or forced process kill leaves the already-written CSV intact, but an in-progress session is not automatically resumed after restart. Telegram command access is governed by control of the bot; if the bot is exposed more broadly, add chat/user authorization before treating commands as private.
