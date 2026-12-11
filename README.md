# Atomberg Control

Desktop and CLI controller for Atomberg smart fans, built with Python and PyQt6.

This project uses the Atomberg developer API for account/device discovery and local UDP for low-latency fan commands on your LAN.

## What This Project Does

- Uses the Atomberg Home Public API v2 (`https://api.developer.atomberg-iot.com/v2`)
- Caches the 24-hour JWT access token locally and automatically refreshes it on expiry/401
- Lists fans, water purifiers, and smart locks linked to your Atomberg account
- Launches a desktop GUI tailored to each device type and its `supported_commands` (power, speed, LED, sleep mode, timer, brightness, light colour, reverse/buzzer, purifier modes, lock guest PINs, and usage analytics)
- Sends fan control commands locally over UDP for fast response, with Cloud API (`POST /send_command`) support for off-LAN fans and water purifiers
- Supports scriptable terminal usage through CLI commands
- Supports encrypted credential packaging for distributable builds

## Project Layout

- `main.py`: GUI, CLI, API client, UDP discovery, and command sender
- `encrypt_credentials.py`: encrypts `credentials.json` into `encrypted_credentials.txt`
- `credentials.json`: local credentials source (do not commit real secrets)
- `requirements.txt`: Python dependencies

## Requirements

- Python 3.8+
- macOS, Linux, or Windows
- Same local network as your Atomberg fans
- Atomberg developer credentials:
    - `ATOMBERG_API_KEY`
    - `ATOMBERG_REFRESH_TOKEN`
    - optional `ATOMBERG_BASE_URL` (defaults to `https://api.developer.atomberg-iot.com/v2`; legacy `/v1` or bare host URLs are automatically normalized to `/v2`)

Install dependencies:

```bash
pip install -r requirements.txt
```

## Credentials Setup

The app loads credentials in this order:

1. `encrypted_credentials.txt` (preferred, if present)
2. fallback credentials file (`.env` or `credentials.json`)

Accepted file formats:

- JSON object, for example:

```json
{
    "ATOMBERG_API_KEY": "your_api_key",
    "ATOMBERG_REFRESH_TOKEN": "your_refresh_token",
    "ATOMBERG_BASE_URL": "https://api.developer.atomberg-iot.com/v2"
}
```

- `KEY=VALUE` style entries

### Encrypt Credentials (recommended for builds)

```bash
python encrypt_credentials.py
```

This creates `encrypted_credentials.txt`, which is what packaged builds should ship with.

## Run The App

Launch GUI (default):

```bash
python main.py
```

Equivalent explicit command:

```bash
python main.py gui
```

## CLI Usage

General format:

```bash
python main.py <command> [args]
```

Available commands:

- `devices`
- `state <device_id|all>`
- `analytics <device_id|all>`
- `on <device_id> [--cloud]`
- `off <device_id> [--cloud]`
- `speed <device_id> <1-6> [--cloud]`
- `speed-delta <device_id> <-5..-1|1..5> [--cloud]` (alias: `speedDelta`)
- `sleep <device_id> <on|off> [--cloud]`
- `led <device_id> <on|off> [--cloud]`
- `timer <device_id> <0|1|2|3|4> [--cloud]`
- `brightness <device_id> <10-100> [--cloud]`
- `color <device_id> <warm|cool|daylight> [--cloud]`
- `pin <device_id> [--hours N | --start EPOCH --end EPOCH]`
- `raw <device_id> '<json_object>' [--cloud]`

Examples:

```bash
python main.py devices
python main.py state all
python main.py analytics all
python main.py speed YOUR_DEVICE_ID 5
python main.py speed YOUR_DEVICE_ID 5 --cloud
python main.py speed-delta YOUR_DEVICE_ID -1
python main.py speed-delta YOUR_DEVICE_ID +2 --cloud
python main.py sleep YOUR_DEVICE_ID on
python main.py brightness YOUR_DEVICE_ID 80 --cloud
python main.py color YOUR_DEVICE_ID warm --cloud
python main.py pin YOUR_LOCK_ID --hours 4
python main.py raw YOUR_DEVICE_ID '{"power": true, "speed": 3}'
```

## GUI Overview

The desktop app has two screens:

- Device selection screen: loads your account devices (`fan`, `water_purifier`, `lock`) and shows online/offline status
- Control screen: adapts to the selected device type and its `supported_commands`, with on-demand usage analytics

Controls available in GUI:

- Fans: Power, Speed (1 to 6), Relative Speed (`speedDelta` -5..+5 and `-1`/`+1`), Sleep, LED, Timer (0 to 4), plus Brightness (10-100%), Light Colour, Reverse Mode, and Buzzer when supported by the fan series; local UDP by default with optional Cloud API toggle
- Water Purifiers: Mode, Fallback Mode, TDS Threshold, Idle Sleep, plus TDS/fault telemetry via Cloud API
- Smart Locks: Read-only lock telemetry and temporary Guest PIN generation

## Networking Notes

- Outbound command UDP port: `5600`
- Inbound beacon listener UDP port: `5625`
- Device IPs are discovered from fan beacons on the local network

If local IP discovery fails, commands cannot be sent locally until a beacon is received.

## Build macOS App (PyInstaller)

Install build tools:

```bash
pip install pyinstaller
```

Build:

```bash
pyinstaller --windowed \
    --name="Atomberg Control" \
    --add-data="encrypted_credentials.txt:." \
    main.py
```

Optional DMG creation (macOS):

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

## Troubleshooting

### "Local fan IP not discovered yet"

- Ensure laptop and fan are on the same LAN
- Wait a few seconds for UDP beacons
- Check firewall rules for UDP `5600` and `5625`

### API/Auth Errors

- Verify `ATOMBERG_API_KEY` and `ATOMBERG_REFRESH_TOKEN`
- Confirm credentials file format is valid JSON or `KEY=VALUE`

### GUI Does Not Start

- Confirm PyQt6 is installed: `pip install -r requirements.txt`
- Run from terminal to inspect startup errors: `python main.py`

## Security Notes

- Treat API key and refresh token as secrets
- Do not commit real credentials to source control
- Prefer encrypted credentials in packaged artifacts

## Disclaimer

Unofficial third-party tool for Atomberg-compatible devices. Not affiliated with or endorsed by Atomberg Technologies.

## License

Licensed under the terms in [LICENSE](LICENSE).
