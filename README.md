# Atomberg Control

Desktop and command-line controller for Atomberg smart home devices, built with Python and PyQt6 against the [Atomberg Home Public API v2](https://developer.atomberg-iot.com).

The application combines cloud device discovery, state inspection, analytics, and remote control with low-latency local UDP control and live state synchronization for fans on the same LAN.

---

## Key Features

- **Atomberg v2 API Integration**: Full support for `https://api.developer.atomberg-iot.com/v2`, with automatic URL normalization for legacy `/v1` or bare host configurations.
- **Quota-Efficient Token Caching**: Caches the 24-hour JWT access token locally (`~/.cache/atomberg_control/` with `0600` permissions) using its `exp` claim and automatically refreshes on expiry or HTTP `401`.
- **Multi-Device Support**: Reads `device_type` and `supported_commands` dynamically to support smart fans, water purifiers, and smart locks.
- **Responsive Desktop GUI**: Single-window sidebar and live control workspace with search filtering, non-blocking background workers, inline error reporting, and one-click controls.
- **Hybrid LAN + Cloud Routing**: Routes fan commands over local UDP (port `5600`) when a LAN beacon is detected, falling back to Cloud `POST /send_command` when off-LAN or when Cloud mode is selected.
- **Live UDP State Sync**: Listens on UDP port `5625` for fan discovery beacons and hex-encoded state broadcasts to keep the UI synchronized without spending API quota.
- **Scriptable CLI**: Complete command-line interface for automation and terminal control, including relative speed adjustments, analytics, and smart lock guest PIN generation.

---

## Supported Devices

| Device Type | Capabilities in GUI & CLI | Transport |
| --- | --- | --- |
| **Smart Fans** (`fan`) | Power, speed (`1`–`6`), relative speed (`speedDelta`: `-5..-1`, `+1..+5`), sleep mode, LED light, timer (`Off`, `1h`, `2h`, `3h`, `6h`), plus brightness (`10`–`100%`), colour temperature (`warm`, `cool`, `daylight`), reverse mode, and buzzer where supported | Auto (LAN UDP or Cloud API) |
| **Water Purifiers** (`water_purifier`) | Purification mode, fallback mode, TDS threshold (`100`–`300` ppm), idle sleep, inlet/tank TDS telemetry, choking & system fault diagnostics, water-saved & UV analytics | Cloud API |
| **Smart Locks** (`lock`) | Read-only battery, unlock count, firmware, settings inspection, and temporary guest PIN generation (`G1` and `smart_lock_black`) | Cloud API |

---

## Project Layout

- `main.py` — PyQt6 desktop application, CLI parser/runner, Atomberg v2 API client, token cache, and UDP beacon/state listener
- `encrypt_credentials.py` — Encrypts `credentials.json` into `encrypted_credentials.txt` using Fernet for packaged builds
- `requirements.txt` — Python runtime dependencies (`requests`, `cryptography`, `PyQt6`)
- `icon.png` / `icon.icns` — Application icons for desktop and macOS bundle builds
- `.github/workflows/build-atomberg.yml` — GitHub Actions workflow for building the macOS `.dmg`

---

## Installation

### Prerequisites

- Python 3.9+
- macOS, Linux, or Windows
- Atomberg Developer Mode enabled in the Atomberg Home app (**Settings -> Developer Options**) to obtain an API key and refresh token

### Install Dependencies

```bash
pip install -r requirements.txt
```

---

## Credentials Setup

At startup, credentials are loaded in the following order:

1. `encrypted_credentials.txt` (preferred for packaged builds)
2. `.env` or `credentials.json` in the project directory

Both JSON and `KEY=VALUE` formats are supported:

```json
{
    "ATOMBERG_API_KEY": "your_api_key",
    "ATOMBERG_REFRESH_TOKEN": "your_refresh_token",
    "ATOMBERG_BASE_URL": "https://api.developer.atomberg-iot.com/v2"
}
```

- `ATOMBERG_BASE_URL` is optional and defaults to `https://api.developer.atomberg-iot.com/v2`.
- Existing configurations pointing to `https://api.developer.atomberg-iot.com` or `https://api.developer.atomberg-iot.com/v1` are automatically normalized to `/v2`.

### Encrypting Credentials for Builds

```bash
python encrypt_credentials.py
```

This validates `credentials.json` and writes `encrypted_credentials.txt` for PyInstaller packaging. Do not commit `credentials.json`, `.env`, or `encrypted_credentials.txt` to version control.

---

## Desktop GUI

Launch the desktop application:

```bash
python main.py
```

Or explicitly:

```bash
python main.py gui
```

### Interface Overview

- **Sidebar**: Displays all account devices with real-time search filtering, online/offline indicators, `LAN` discovery badges, and current state summaries. Switching between devices uses the cached `device_id=all` state snapshot without consuming extra API quota.
- **Hero Header**: Shows device metadata, online status, active transport route (`LAN · <ip>` or `Cloud API`), usage analytics (`Load Usage`), a route selector (`Auto (LAN -> Cloud)`, `LAN UDP Only`, `Cloud API`), and a primary power toggle for fans.
- **Fan Controls**:
  - One-click `1`–`6` speed selector and a one-click `speedDelta` step bar (`-5..-1` and `+1..+5`)
  - Toggle chips for Sleep Mode, LED Light, and series-specific Reverse Mode / Buzzer
  - One-click Timer bar (`Off`, `1h`, `2h`, `3h`, `6h`)
  - Brightness slider/presets (`25%`, `50%`, `75%`, `100%`) and colour temperature selector (`Warm`, `Cool`, `Daylight`) when reported in `supported_commands`
- **Purifier & Lock Views**: Dedicated telemetry and controls for water purifiers and read-only lock status with one-click guest PIN generation and clipboard copy.

---

## CLI Reference

General syntax:

```bash
python main.py <command> [arguments]
```

Pass `--cloud` on control commands to send via `POST /send_command` instead of local UDP (required for water purifiers or remote/off-LAN control).

| Command | Arguments | Description |
| --- | --- | --- |
| `gui` | — | Launch the desktop GUI (default when no command is given) |
| `devices` | — | List all devices and their `supported_commands` |
| `state` | `<device_id\|all>` | Fetch the last reported state for one device or all devices |
| `analytics` | `<device_id\|all>` | Fetch usage analytics (`kWh`/runtime or water saved/UV hours) |
| `on` | `<device_id> [--cloud]` | Turn a fan on |
| `off` | `<device_id> [--cloud]` | Turn a fan off |
| `speed` | `<device_id> <1-6> [--cloud]` | Set absolute fan speed (`1` to `6`) |
| `speed-delta` | `<device_id> <-5..-1\|1..5> [--cloud]` | Adjust fan speed relatively (alias: `speedDelta`) |
| `sleep` | `<device_id> <on\|off> [--cloud]` | Enable or disable sleep mode |
| `led` | `<device_id> <on\|off> [--cloud]` | Turn fan LED on or off |
| `timer` | `<device_id> <0\|1\|2\|3\|4> [--cloud]` | Set timer (`0` = off, `1` = 1h, `2` = 2h, `3` = 3h, `4` = 6h) |
| `brightness` | `<device_id> <10-100> [--cloud]` | Set light brightness percentage (supported models) |
| `color` | `<device_id> <warm\|cool\|daylight> [--cloud]` | Set light colour mode (supported models) |
| `pin` | `<device_id> [--hours N \| --start EPOCH --end EPOCH]` | Generate a temporary guest PIN for a smart lock |
| `raw` | `<device_id> '<json_object>' [--cloud]` | Send a raw JSON command object |

### Examples

```bash
python main.py devices
python main.py state all
python main.py analytics all
python main.py speed YOUR_DEVICE_ID 4
python main.py speed-delta YOUR_DEVICE_ID -1
python main.py speed-delta YOUR_DEVICE_ID +2 --cloud
python main.py brightness YOUR_DEVICE_ID 80 --cloud
python main.py color YOUR_DEVICE_ID daylight --cloud
python main.py pin YOUR_LOCK_ID --hours 4
python main.py raw YOUR_DEVICE_ID '{"power": true, "speed": 3}'
```

---

## Networking Notes

- **Outbound Command Port**: UDP `5600` (local fan commands)
- **Inbound Discovery & State Port**: UDP `5625` (fan beacons every second and hex-encoded state broadcasts after state changes)
- Local UDP control applies to fans only; water purifiers and smart locks always communicate through the Atomberg Cloud API.
- In `Auto (LAN -> Cloud)` mode, fan commands use local UDP whenever a LAN beacon is present and automatically fall back to Cloud API otherwise.

---

## Building a macOS App (PyInstaller)

```bash
pip install pyinstaller
python encrypt_credentials.py
pyinstaller --windowed \
    --icon=icon.icns \
    --name="Atomberg Control" \
    --add-data="encrypted_credentials.txt:." \
    --add-data="icon.png:." \
    main.py
```

Optional `.dmg` packaging:

```bash
brew install create-dmg
cd dist
create-dmg \
    --volname "Atomberg Control" \
    --window-pos 200 120 \
    --window-size 400 400 \
    --icon-size 128 \
    --icon "Atomberg Control.app" 100 150 \
    --app-drop-link 300 150 \
    --no-internet-enable \
    "Atomberg Control.dmg" \
    "Atomberg Control.app"
```

---

## Troubleshooting

- **"Local fan IP not discovered yet"** (`LAN UDP Only` mode): Confirm your computer and fan are on the same subnet, allow a few seconds for UDP beacons on port `5625`, check local firewall rules for UDP `5600`/`5625`, or switch the route selector to `Auto (LAN -> Cloud)` / `Cloud API`.
- **HTTP `401` / `403` Auth Errors**: Verify `ATOMBERG_API_KEY` and `ATOMBERG_REFRESH_TOKEN` and ensure Developer Mode is enabled in the Atomberg Home app. If needed, clear `~/.cache/atomberg_control/` to force a fresh token exchange.
- **HTTP `429` Quota Limit**: Atomberg Developer accounts allow 100 API calls/day and 5 calls/second. Use `Auto` or `LAN UDP Only` for fan commands and `state all` / `analytics all` to minimize cloud requests.
- **GUI Startup Issues**: Verify dependencies in your active environment with `pip install -r requirements.txt` and run `python main.py` from a terminal to inspect output.

---

## Disclaimer

This is an unofficial third-party tool for Atomberg-compatible devices and is not affiliated with or endorsed by Atomberg Technologies.

## License

Licensed under the terms in [LICENSE](LICENSE).
