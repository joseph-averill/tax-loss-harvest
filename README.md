# Local Tax-Loss Harvesting (TLH) Reminder CLI

A lightweight, local-first Python CLI tool (`tlh`) that monitors ETF tax lots (maintained manually or synced from local Fidelity, Vanguard, or Charles Schwab cost-basis CSV exports), checks daily closing prices via Yahoo Finance (`yfinance`), and sends push notifications via **Gotify** and/or [`ntfy.sh`](https://ntfy.sh) when a lot meets both your loss thresholds and IRS ±30-day wash-sale safety rules.

> **Disclaimer:** This tool is an informational reminder utility, not tax or financial advice. Your brokerage remains the source of truth for cost basis and IRS Form 8949 reporting.

## Features
- **Local-first & privacy-safe:** No brokerage APIs, web servers, or cloud databases. Personal files default to `~/.config/tlh/` outside the repository, and `.gitignore` blocks `portfolio.json`, `state.json`, and `*.csv`.
- **Brokerage CSV import & sync:** Sync downloaded cost-basis CSV files from **Fidelity**, **Vanguard**, and **Charles Schwab** (`tlh import-csv`) with `--dry-run` diffs and lot-ID preservation.
- **Gotify + `ntfy.sh` push alerts:** Dispatch grouped summary notifications to Gotify (`TLH_GOTIFY_URL` + `TLH_GOTIFY_TOKEN`), `ntfy.sh` (`TLH_NTFY_TOPIC`), or both.
- **Cross-account wash-sale protection & ongoing 30-day warnings:** Blocks harvesting if any identical ticker was purchased or DRIP'd within ±30 calendar days across **any** account (taxable, IRA, Roth IRA, 401(k), HSA) via either `lots` or `activity_log`, and continues sending countdown wash-sale warning notifications throughout active 30-day post-harvest windows (configurable via `wash_sale_reminder_days`, default `1` day).
- **Smart partner selection:** Picks the first safe replacement ETF partner, skipping tickers sold at a loss within the past 30 days, and supports multi-hop partner cycling (e.g., `VXUS → IXUS → VEU / VXUS`).
- **Noise-free notifications:** Requires both dollar and percentage loss thresholds by default (`threshold_mode: "both"`), enforces alert cooldowns, and re-alerts immediately on deeper drops.
- **Clean terminal output:** Styled [`rich`](https://github.com/Textualize/rich) tables, color-coded status badges, wash-sale panels, and CSV diffs interactively — automatically falling back to plain text in `cron`/`launchd` logs.

## Installation

Requires Python 3.11+.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

## Quick Start

1. **Initialize your private config directory (`~/.config/tlh/`):**
   ```bash
   tlh init
   ```
2. **Configure push notifications and ETF groups in `~/.config/tlh/portfolio.json`** (or via environment variables):
   - **Gotify:** Set `gotify.url` + `gotify.token` in `portfolio.json`, or export `TLH_GOTIFY_URL` and `TLH_GOTIFY_TOKEN` (optional `TLH_GOTIFY_PRIORITY`).
   - **`ntfy.sh`:** Set `ntfy_topic` in `portfolio.json`, or export `TLH_NTFY_TOPIC`.
   - Override the data directory anytime with `TLH_DATA_DIR` or `--config` / `--state`.
3. **Import lots from a brokerage cost-basis CSV (optional):**
   ```bash
   tlh import-csv ~/Downloads/fidelity-tax-lots.csv --account taxable --dry-run
   tlh import-csv ~/Downloads/fidelity-tax-lots.csv --account taxable
   ```
4. **Preview alerts without sending (`--dry-run`):**
   ```bash
   tlh check --dry-run
   ```
5. **View full portfolio & wash-sale status (read-only):**
   ```bash
   tlh status
   ```

## CLI Commands

| Command | Description |
| --- | --- |
| `tlh init [--force]` | Create `~/.config/tlh/portfolio.json` from the example template |
| `tlh import-csv <file.csv> [--format auto\|fidelity\|vanguard\|schwab] [--account taxable] [--mode sync\|append] [--dry-run]` | Import & sync tax lots from a downloaded brokerage cost-basis CSV |
| `tlh check [--dry-run] [--date YYYY-MM-DD]` | Fetch closing prices, evaluate lots, send grouped Gotify / `ntfy.sh` alert, update `state.json` |
| `tlh status [--date YYYY-MM-DD]` | Print read-only status of all lots and active 30-day wash-sale windows |
| `tlh add-lot --account ... --ticker ... --group ... --date ... --shares ... --cost-basis ...` | Validate and append a tax lot (taxable or non-taxable blocker) |
| `tlh log-activity --type buy_or_drip\|loss_sale --group ... --ticker ... --account ...` | Log a DRIP, IRA buy, or external loss sale in `activity_log` |
| `tlh harvest <lot_id> [--shares N] [--replacement TICKER ...]` | Record a loss sale in `activity_log`, update/remove the lot, clear cooldown, and optionally add the replacement lot |

## Daily Scheduling

### Cron (Linux / macOS)
Run Monday–Friday at 4:45 PM local time (after US market close):

```cron
45 16 * * 1-5 /path/to/tax-loss-harvest/.venv/bin/tlh check >> ~/.config/tlh/cron.log 2>&1
```

### macOS `launchd`
Create `~/Library/LaunchAgents/com.local.tlh.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.local.tlh</string>
  <key>ProgramArguments</key>
  <array>
    <string>/path/to/tax-loss-harvest/.venv/bin/tlh</string>
    <string>check</string>
  </array>
  <key>StartCalendarInterval</key>
  <array>
    <dict><key>Weekday</key><integer>1</integer><key>Hour</key><integer>16</integer><key>Minute</key><integer>45</integer></dict>
    <dict><key>Weekday</key><integer>2</integer><key>Hour</key><integer>16</integer><key>Minute</key><integer>45</integer></dict>
    <dict><key>Weekday</key><integer>3</integer><key>Hour</key><integer>16</integer><key>Minute</key><integer>45</integer></dict>
    <dict><key>Weekday</key><integer>4</integer><key>Hour</key><integer>16</integer><key>Minute</key><integer>45</integer></dict>
    <dict><key>Weekday</key><integer>5</integer><key>Hour</key><integer>16</integer><key>Minute</key><integer>45</integer></dict>
  </array>
  <key>StandardOutPath</key>
  <string>/tmp/tlh.out.log</string>
  <key>StandardErrorPath</key>
  <string>/tmp/tlh.err.log</string>
</dict>
</plist>
```

Load it with:
```bash
launchctl load ~/Library/LaunchAgents/com.local.tlh.plist
```

## Development & Tests

```bash
pytest -v
```

## License

MIT License — see [LICENSE](LICENSE).
