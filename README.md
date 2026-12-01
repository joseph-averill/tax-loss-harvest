# Local Tax-Loss Harvesting (TLH) Reminder CLI

A lightweight, local-first Python CLI tool (`tlh`) that monitors ETF tax lots (maintained manually or synced from local Fidelity, Vanguard, or Charles Schwab cost-basis CSV exports), checks daily closing prices via Yahoo Finance (`yfinance`), and sends push notifications via **Gotify** and/or [`ntfy.sh`](https://ntfy.sh) when a lot meets both your loss thresholds and IRS ±30-day wash-sale safety rules.

> **Disclaimer:** This tool is an informational reminder utility, not tax or financial advice. Your brokerage remains the source of truth for cost basis and IRS Form 8949 reporting.

## Features
- **Local-first & privacy-safe:** No brokerage APIs, web servers, or cloud databases. Personal files default to `~/.config/tlh/` outside the repository, and `.gitignore` blocks `portfolio.json`, `state.json`, and `*.csv`.
- **Brokerage CSV import & sync:** Sync downloaded cost-basis CSV files from **Fidelity**, **Vanguard**, and **Charles Schwab** (`tlh import-csv`), and import IRA/401(k) Transaction History CSVs (`tlh import-activity`) to feed `buy_or_drip` dates into `activity_log` for cross-account wash-sale protection.
- **Gotify + `ntfy.sh` push alerts:** Dispatch grouped summary notifications to Gotify (`TLH_GOTIFY_URL` + `TLH_GOTIFY_TOKEN`), `ntfy.sh` (`TLH_NTFY_TOPIC`), or both.
- **Multi-account support:** Separate account names from tax types (`accounts` map supporting multiple `taxable`, `ira`, `roth_ira`, `401k`, `roth_401k`, `hsa`, and `tax_advantaged` accounts) so each account syncs independently via CSV while wash-sale checks span all accounts globally.
- **Cross-account wash-sale protection & ongoing 30-day warnings:** Blocks harvesting if any identical ticker was purchased or DRIP'd within ±30 calendar days across **any** account via either `lots` or `activity_log`, and continues sending countdown wash-sale warning notifications throughout active 30-day post-harvest windows (configurable via `wash_sale_reminder_days`, default `1` day).
- **Smart partner selection:** Picks the first safe replacement ETF partner, skipping tickers sold at a loss within the past 30 days, and supports multi-hop partner cycling (e.g., `VXUS → IXUS → VEU / VXUS`).
- **Small fractional lot aggregation:** Combines small losing lots per `(account, ticker)` (e.g., recurring auto-invest fractional lots) to catch harvest opportunities that cross thresholds together (`thresholds.aggregate_lots: true`), and `tlh harvest` accepts multiple lot IDs in one command.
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
| `tlh add-account <name> --type taxable\|ira\|roth_ira\|401k\|roth_401k\|hsa\|tax_advantaged` | Register a named account (e.g. `fidelity_taxable`, `work_401k`) with its tax type |
| `tlh test-notify [--dry-run]` | Send a test push notification to verify Gotify / `ntfy.sh` setup |
| `tlh import-csv <file.csv> [--format auto\|fidelity\|vanguard\|schwab] [--account NAME] [--mode sync\|append] [--dry-run]` | Import & sync tax lots from a downloaded brokerage cost-basis CSV |
| `tlh import-activity <file.csv> --account NAME [--format auto\|vanguard\|fidelity\|schwab] [--mode append\|sync] [--days N] [--dry-run]` | Import buy/DRIP dates from an IRA/401(k)/brokerage Transaction History CSV into `activity_log` |
| `tlh check [--dry-run] [--date YYYY-MM-DD] [--all]` | Fetch closing prices, evaluate lots (hiding gain lots unless `--all`), send grouped Gotify / `ntfy.sh` alert, update `state.json` |
| `tlh status [--date YYYY-MM-DD] [--all]` | Print read-only status of losing/actionable lots (or all lots with `--all`) and active 30-day wash-sale windows |
| `tlh add-lot --account ... --ticker ... --group ... --date ... --shares ... --cost-basis ...` | Validate and append a tax lot (taxable or non-taxable blocker) |
| `tlh remove-lot <lot_id>` | Remove a lot by ID from `portfolio.json` (and clear its alert state) |
| `tlh log-activity --type buy_or_drip\|loss_sale --group ... --ticker ... --account ...` | Log a DRIP, IRA buy, or external loss sale in `activity_log` |
| `tlh harvest <lot_id...> [--shares N] [--replacement TICKER ...]` | Record a loss sale (one or multiple bundled lots) in `activity_log`, update/remove lots, clear cooldown, and optionally add the replacement lot |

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
  <string>/path/to/home/.config/tlh/tlh.out.log</string>
  <key>StandardErrorPath</key>
  <string>/path/to/home/.config/tlh/tlh.err.log</string>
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
