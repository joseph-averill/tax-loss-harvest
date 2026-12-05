"""Load, validate, and atomically save portfolio.json and state.json."""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

from tlh.models import (
    AccountConfig,
    AccountType,
    ActivityEntry,
    ActivityType,
    AlertRecord,
    GotifyConfig,
    PortfolioConfig,
    State,
    TaxLot,
    ThresholdMode,
    Thresholds,
    TickerGroup,
)


class ConfigError(ValueError):
    """Raised when portfolio.json or state.json is missing or invalid."""


DEFAULT_EXAMPLE_PORTFOLIO: dict[str, Any] = {
    "ntfy_topic": "replace-with-unguessable-topic",
    "ntfy_server": "https://ntfy.sh",
    "gotify": {
        "url": "",
        "token": "",
        "priority": 5,
    },
    "thresholds": {
        "min_loss_dollars": 500.0,
        "min_loss_percent": 5.0,
        "threshold_mode": "both",
        "alert_cooldown_days": 7,
        "re_alert_additional_drop_percent": 5.0,
        "wash_sale_reminder_days": 1,
        "aggregate_lots": True,
    },
    "accounts": {
        "taxable": {"type": "taxable"},
        "ira": {"type": "ira"},
    },
    "groups": {
        "intl_total": {
            "identical": ["VXUS", "VTIAX"],
            "partners": ["IXUS", "VEU"],
        },
        "us_total": {
            "identical": ["VTI", "VTSAX"],
            "partners": ["ITOT", "SCHB"],
        },
    },
    "lots": [],
    "activity_log": [],
}


def get_default_data_dir() -> Path:
    env_dir = os.environ.get("TLH_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".config" / "tlh"


def get_default_config_path() -> Path:
    return get_default_data_dir() / "portfolio.json"


def get_default_state_path() -> Path:
    return get_default_data_dir() / "state.json"


def _parse_iso_date(value: Any, field_name: str) -> date:
    if not isinstance(value, str):
        raise ConfigError(f"{field_name} must be an ISO date string (YYYY-MM-DD), got {type(value).__name__}")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ConfigError(f"Invalid ISO date for {field_name}: {value!r}") from exc


def _parse_positive_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{field_name} must be a number, got {type(value).__name__}")
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ConfigError(f"{field_name} must be a finite number, got {parsed}")
    if parsed <= 0.0:
        raise ConfigError(f"{field_name} must be > 0, got {parsed}")
    return parsed


def _parse_non_negative_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{field_name} must be a number, got {type(value).__name__}")
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ConfigError(f"{field_name} must be a finite number, got {parsed}")
    if parsed < 0.0:
        raise ConfigError(f"{field_name} must be >= 0, got {parsed}")
    return parsed


def _parse_non_negative_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{field_name} must be an integer, got {type(value).__name__}")
    if value < 0:
        raise ConfigError(f"{field_name} must be >= 0, got {value}")
    return value


def _raise_bool_error(field_name: str) -> bool:
    raise ConfigError(f"{field_name} must be a boolean")


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def init_portfolio_file(path: Path, force: bool = False) -> Path:
    """Create a starter portfolio.json at `path`."""
    if path.exists() and not force:
        raise FileExistsError(f"Config already exists at {path}. Use --force to overwrite.")
    _write_json_atomic(path, DEFAULT_EXAMPLE_PORTFOLIO)
    return path


def load_portfolio(path: Path) -> PortfolioConfig:
    """Load and validate portfolio.json."""
    if not path.exists():
        raise ConfigError(
            f"Portfolio config not found at {path}. Run `tlh init` or pass --config PATH."
        )
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Invalid JSON in {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError("portfolio.json root must be a JSON object")

    ntfy_topic = raw.get("ntfy_topic", "")
    if not isinstance(ntfy_topic, str):
        raise ConfigError("ntfy_topic must be a string")

    ntfy_server = raw.get("ntfy_server", "https://ntfy.sh")
    if not isinstance(ntfy_server, str) or not ntfy_server.strip():
        raise ConfigError("ntfy_server must be a non-empty URL string")

    raw_gotify = raw.get("gotify", {})
    if not isinstance(raw_gotify, dict):
        raise ConfigError("gotify must be a JSON object")
    gotify_url = raw_gotify.get("url", "")
    gotify_token = raw_gotify.get("token", "")
    if not isinstance(gotify_url, str):
        raise ConfigError("gotify.url must be a string")
    if not isinstance(gotify_token, str):
        raise ConfigError("gotify.token must be a string")
    gotify_priority = _parse_non_negative_int(raw_gotify.get("priority", 5), "gotify.priority")
    gotify = GotifyConfig(
        url=gotify_url.strip(),
        token=gotify_token.strip(),
        priority=gotify_priority,
    )

    raw_thresholds = raw.get("thresholds", {})
    if not isinstance(raw_thresholds, dict):
        raise ConfigError("thresholds must be a JSON object")

    mode_str = raw_thresholds.get("threshold_mode", ThresholdMode.BOTH.value)
    try:
        threshold_mode = ThresholdMode(mode_str)
    except ValueError as exc:
        raise ConfigError(
            f"thresholds.threshold_mode must be 'both' or 'either', got {mode_str!r}"
        ) from exc

    thresholds = Thresholds(
        min_loss_dollars=_parse_non_negative_float(
            raw_thresholds.get("min_loss_dollars", 500.0), "thresholds.min_loss_dollars"
        ),
        min_loss_percent=_parse_non_negative_float(
            raw_thresholds.get("min_loss_percent", 5.0), "thresholds.min_loss_percent"
        ),
        threshold_mode=threshold_mode,
        alert_cooldown_days=_parse_non_negative_int(
            raw_thresholds.get("alert_cooldown_days", 7), "thresholds.alert_cooldown_days"
        ),
        re_alert_additional_drop_percent=_parse_non_negative_float(
            raw_thresholds.get("re_alert_additional_drop_percent", 5.0),
            "thresholds.re_alert_additional_drop_percent",
        ),
        wash_sale_reminder_days=_parse_non_negative_int(
            raw_thresholds.get("wash_sale_reminder_days", 1),
            "thresholds.wash_sale_reminder_days",
        ),
        aggregate_lots=raw_thresholds.get("aggregate_lots", True)
        if isinstance(raw_thresholds.get("aggregate_lots", True), bool)
        else _raise_bool_error("thresholds.aggregate_lots"),
    )

    raw_accounts = raw.get("accounts", {})
    if not isinstance(raw_accounts, dict):
        raise ConfigError("accounts must be a JSON object")

    accounts: dict[str, AccountConfig] = {}
    for acct_name, acct_val in raw_accounts.items():
        if not isinstance(acct_name, str) or not acct_name.strip():
            raise ConfigError("accounts keys must be non-empty strings")
        if not isinstance(acct_val, dict):
            raise ConfigError(f"accounts.{acct_name} must be a JSON object")
        type_raw = acct_val.get("type")
        try:
            acct_type = AccountType(type_raw)
        except ValueError as exc:
            valid_types = ", ".join(t.value for t in AccountType)
            raise ConfigError(
                f"accounts.{acct_name}.type must be one of ({valid_types}), got {type_raw!r}"
            ) from exc
        accounts[acct_name.strip()] = AccountConfig(type=acct_type)

    raw_groups = raw.get("groups", {})
    if not isinstance(raw_groups, dict) or not raw_groups:
        raise ConfigError("groups must be a non-empty JSON object")

    groups: dict[str, TickerGroup] = {}
    for group_name, group_val in raw_groups.items():
        if not isinstance(group_val, dict):
            raise ConfigError(f"groups.{group_name} must be a JSON object")
        identical_raw = group_val.get("identical", [])
        partners_raw = group_val.get("partners", [])
        if not isinstance(identical_raw, list) or not all(isinstance(t, str) and t.strip() for t in identical_raw):
            raise ConfigError(f"groups.{group_name}.identical must be a list of ticker strings")
        if not isinstance(partners_raw, list) or not all(isinstance(t, str) and t.strip() for t in partners_raw):
            raise ConfigError(f"groups.{group_name}.partners must be a list of ticker strings")
        if not identical_raw:
            raise ConfigError(f"groups.{group_name}.identical must contain at least one ticker")
        groups[group_name] = TickerGroup(
            identical=tuple(t.strip().upper() for t in identical_raw),
            partners=tuple(t.strip().upper() for t in partners_raw),
        )

    raw_lots = raw.get("lots", [])
    if not isinstance(raw_lots, list):
        raise ConfigError("lots must be a JSON array")

    lots: list[TaxLot] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_lots):
        if not isinstance(item, dict):
            raise ConfigError(f"lots[{idx}] must be a JSON object")
        lot_id = item.get("id")
        if not isinstance(lot_id, str) or not lot_id.strip():
            raise ConfigError(f"lots[{idx}].id must be a non-empty string")
        lot_id = lot_id.strip()
        if lot_id in seen_ids:
            raise ConfigError(f"Duplicate lot id: {lot_id!r}")
        seen_ids.add(lot_id)

        account = item.get("account")
        if not isinstance(account, str) or not account.strip():
            raise ConfigError(f"lots[{idx}].account must be a non-empty string")
        account = account.strip()
        if accounts and account not in accounts:
            raise ConfigError(
                f"lots[{idx}].account {account!r} is not defined in accounts "
                f"(available: {', '.join(sorted(accounts))})"
            )

        ticker = item.get("ticker")
        if not isinstance(ticker, str) or not ticker.strip():
            raise ConfigError(f"lots[{idx}].ticker must be a non-empty string")
        ticker = ticker.strip().upper()

        group_name = item.get("group")
        if not isinstance(group_name, str) or group_name not in groups:
            raise ConfigError(f"lots[{idx}].group {group_name!r} not found in groups")

        group_obj = groups[group_name]
        if ticker not in group_obj.identical and ticker not in group_obj.partners:
            raise ConfigError(
                f"lots[{idx}].ticker {ticker!r} is not listed in groups.{group_name} "
                f"(identical or partners)"
            )

        lots.append(
            TaxLot(
                id=lot_id,
                account=account.strip(),
                ticker=ticker,
                group=group_name,
                purchase_date=_parse_iso_date(item.get("purchase_date"), f"lots[{idx}].purchase_date"),
                shares=_parse_positive_float(item.get("shares"), f"lots[{idx}].shares"),
                cost_basis_per_share=_parse_positive_float(
                    item.get("cost_basis_per_share"), f"lots[{idx}].cost_basis_per_share"
                ),
            )
        )

    raw_activity = raw.get("activity_log", [])
    if not isinstance(raw_activity, list):
        raise ConfigError("activity_log must be a JSON array")

    activity_log: list[ActivityEntry] = []
    for idx, item in enumerate(raw_activity):
        if not isinstance(item, dict):
            raise ConfigError(f"activity_log[{idx}] must be a JSON object")
        type_str = item.get("type")
        try:
            act_type = ActivityType(type_str)
        except ValueError as exc:
            raise ConfigError(
                f"activity_log[{idx}].type must be 'buy_or_drip' or 'loss_sale', got {type_str!r}"
            ) from exc

        group_name = item.get("group")
        if not isinstance(group_name, str) or group_name not in groups:
            raise ConfigError(f"activity_log[{idx}].group {group_name!r} not found in groups")

        ticker = item.get("ticker")
        if not isinstance(ticker, str) or not ticker.strip():
            raise ConfigError(f"activity_log[{idx}].ticker must be a non-empty string")
        ticker = ticker.strip().upper()
        group_obj = groups[group_name]
        if ticker not in group_obj.identical and ticker not in group_obj.partners:
            raise ConfigError(
                f"activity_log[{idx}].ticker {ticker!r} is not listed in groups.{group_name} "
                f"(identical or partners)"
            )

        account = item.get("account")
        if not isinstance(account, str) or not account.strip():
            raise ConfigError(f"activity_log[{idx}].account must be a non-empty string")
        account = account.strip()
        if accounts and account not in accounts:
            raise ConfigError(
                f"activity_log[{idx}].account {account!r} is not defined in accounts "
                f"(available: {', '.join(sorted(accounts))})"
            )

        replacement_raw = item.get("replacement_ticker")
        replacement_ticker: str | None = None
        if replacement_raw is not None:
            if not isinstance(replacement_raw, str) or not replacement_raw.strip():
                raise ConfigError(f"activity_log[{idx}].replacement_ticker must be a non-empty string")
            replacement_ticker = replacement_raw.strip().upper()
            if replacement_ticker not in group_obj.identical and replacement_ticker not in group_obj.partners:
                raise ConfigError(
                    f"activity_log[{idx}].replacement_ticker {replacement_ticker!r} is not listed in "
                    f"groups.{group_name} (identical or partners)"
                )

        activity_log.append(
            ActivityEntry(
                type=act_type,
                group=group_name,
                ticker=ticker,
                account=account.strip(),
                date=_parse_iso_date(item.get("date"), f"activity_log[{idx}].date"),
                replacement_ticker=replacement_ticker,
            )
        )

    return PortfolioConfig(
        ntfy_topic=ntfy_topic,
        ntfy_server=ntfy_server.strip(),
        gotify=gotify,
        accounts=accounts,
        thresholds=thresholds,
        groups=groups,
        lots=lots,
        activity_log=activity_log,
    )


def save_portfolio(config: PortfolioConfig, path: Path) -> None:
    """Serialize and atomically save portfolio.json."""
    payload: dict[str, Any] = {
        "ntfy_topic": config.ntfy_topic,
        "ntfy_server": config.ntfy_server,
        "gotify": {
            "url": config.gotify.url,
            "token": config.gotify.token,
            "priority": config.gotify.priority,
        },
        "thresholds": {
            "min_loss_dollars": config.thresholds.min_loss_dollars,
            "min_loss_percent": config.thresholds.min_loss_percent,
            "threshold_mode": config.thresholds.threshold_mode.value,
            "alert_cooldown_days": config.thresholds.alert_cooldown_days,
            "re_alert_additional_drop_percent": config.thresholds.re_alert_additional_drop_percent,
            "wash_sale_reminder_days": config.thresholds.wash_sale_reminder_days,
            "aggregate_lots": config.thresholds.aggregate_lots,
        },
        **(
            {
                "accounts": {
                    name: {"type": acct.type.value}
                    for name, acct in config.accounts.items()
                }
            }
            if config.accounts
            else {}
        ),
        "groups": {
            name: {
                "identical": list(group.identical),
                "partners": list(group.partners),
            }
            for name, group in config.groups.items()
        },
        "lots": [
            {
                "id": lot.id,
                "account": lot.account,
                "ticker": lot.ticker,
                "group": lot.group,
                "purchase_date": lot.purchase_date.isoformat(),
                "shares": lot.shares,
                "cost_basis_per_share": lot.cost_basis_per_share,
            }
            for lot in config.lots
        ],
        "activity_log": [
            {
                "type": entry.type.value,
                "group": entry.group,
                "ticker": entry.ticker,
                **(
                    {"replacement_ticker": entry.replacement_ticker}
                    if entry.replacement_ticker is not None
                    else {}
                ),
                "account": entry.account,
                "date": entry.date.isoformat(),
            }
            for entry in config.activity_log
        ],
    }
    _write_json_atomic(path, payload)


def load_state(path: Path) -> State:
    """Load state.json, returning an empty State if the file does not exist."""
    if not path.exists():
        return State()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Invalid JSON in {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError("state.json root must be a JSON object")

    last_run_raw = raw.get("last_run_date")
    last_run_date = _parse_iso_date(last_run_raw, "last_run_date") if last_run_raw is not None else None

    raw_alerts = raw.get("alerts", {})
    if not isinstance(raw_alerts, dict):
        raise ConfigError("state.json alerts must be a JSON object")

    alerts: dict[str, AlertRecord] = {}
    for lot_id, item in raw_alerts.items():
        if not isinstance(item, dict):
            raise ConfigError(f"state.json alerts.{lot_id} must be a JSON object")
        alerts[lot_id] = AlertRecord(
            last_alert_date=_parse_iso_date(item.get("last_alert_date"), f"alerts.{lot_id}.last_alert_date"),
            last_alert_loss_percent=_parse_non_negative_float(
                item.get("last_alert_loss_percent"), f"alerts.{lot_id}.last_alert_loss_percent"
            ),
            last_alert_price=_parse_positive_float(
                item.get("last_alert_price"), f"alerts.{lot_id}.last_alert_price"
            ),
        )

    raw_reminders = raw.get("wash_sale_reminders", {})
    if not isinstance(raw_reminders, dict):
        raise ConfigError("state.json wash_sale_reminders must be a JSON object")

    wash_sale_reminders: dict[str, date] = {}
    for key, val in raw_reminders.items():
        if not isinstance(key, str) or not key.strip():
            raise ConfigError("state.json wash_sale_reminders keys must be non-empty strings")
        wash_sale_reminders[key] = _parse_iso_date(val, f"wash_sale_reminders.{key}")

    return State(
        last_run_date=last_run_date,
        alerts=alerts,
        wash_sale_reminders=wash_sale_reminders,
    )


def save_state(state: State, path: Path) -> None:
    """Serialize and atomically save state.json."""
    payload: dict[str, Any] = {
        "last_run_date": state.last_run_date.isoformat() if state.last_run_date else None,
        "alerts": {
            lot_id: {
                "last_alert_date": rec.last_alert_date.isoformat(),
                "last_alert_loss_percent": rec.last_alert_loss_percent,
                "last_alert_price": rec.last_alert_price,
            }
            for lot_id, rec in sorted(state.alerts.items())
        },
        "wash_sale_reminders": {
            key: reminded_date.isoformat()
            for key, reminded_date in sorted(state.wash_sale_reminders.items())
        },
    }
    _write_json_atomic(path, payload)


def generate_next_lot_id(lots: list[TaxLot]) -> str:
    """Generate the next sequential lot ID (e.g. lot_01, lot_02)."""
    existing = {lot.id for lot in lots}
    max_num = 0
    for lot_id in existing:
        match = re.fullmatch(r"lot_(\d+)", lot_id)
        if match:
            max_num = max(max_num, int(match.group(1)))
    candidate_num = max_num + 1
    while f"lot_{candidate_num:02d}" in existing:
        candidate_num += 1
    return f"lot_{candidate_num:02d}"


class JsonPortfolioStore:
    """JSON file adapter implementing the `PortfolioStore` port."""

    def __init__(self, path: Path) -> None:
        self.path = path

    @property
    def location(self) -> str:
        return str(self.path)

    def load(self) -> PortfolioConfig:
        return load_portfolio(self.path)

    def save(self, config: PortfolioConfig) -> None:
        save_portfolio(config, self.path)

    def init(self, force: bool = False) -> str:
        return str(init_portfolio_file(self.path, force=force))


class JsonStateStore:
    """JSON file adapter implementing the `StateStore` port."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> State:
        return load_state(self.path)

    def save(self, state: State) -> None:
        save_state(state, self.path)

    def exists(self) -> bool:
        return self.path.exists()
