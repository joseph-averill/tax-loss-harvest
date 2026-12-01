"""Brokerage cost-basis CSV importers and portfolio sync logic (Fidelity, Vanguard, Schwab)."""

from __future__ import annotations

import csv
import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from enum import StrEnum
from pathlib import Path

from tlh.models import ActivityEntry, ActivityType, PortfolioConfig, TaxLot
from tlh.storage import ConfigError, generate_next_lot_id


class BrokerFormat(StrEnum):
    AUTO = "auto"
    FIDELITY = "fidelity"
    VANGUARD = "vanguard"
    SCHWAB = "schwab"


class ImportMode(StrEnum):
    SYNC = "sync"
    APPEND = "append"


class SyncScope(StrEnum):
    AUTO = "auto"
    ACCOUNT = "account"
    TICKERS = "tickers"


# Canonical header aliases (normalized lowercase, collapsed whitespace)
_SYMBOL_HEADERS = {
    "symbol",
    "symbol/cusip",
    "symbol / cusip",
    "cusip/symbol",
    "ticker",
    "ticker symbol",
    "fund",
    "security",
}
_DATE_HEADERS = {
    "acquired",
    "date acquired",
    "acquired date",
    "open date",
    "purchase date",
    "trade date",
    "lot date",
    "date",
}
_SHARES_HEADERS = {
    "quantity",
    "shares",
    "qty",
    "share quantity",
    "remaining shares",
}
_BASIS_PER_SHARE_HEADERS = {
    "cost basis per share",
    "cost/share",
    "cost per share",
    "unit cost",
    "average cost",
    "price paid",
    "basis per share",
    "cost basis/share",
    "avg cost basis",
}
_TOTAL_BASIS_HEADERS = {
    "cost basis total",
    "cost basis",
    "total cost",
    "total cost basis",
    "adjusted cost basis",
    "cost",
}

_DATE_FORMATS = (
    "%Y-%m-%d",
    "%m/%d/%Y",
    "%m/%d/%y",
    "%b-%d-%Y",
    "%d-%b-%Y",
    "%b %d, %Y",
    "%B %d, %Y",
    "%b %d %Y",
    "%Y/%m/%d",
)

_SKIP_ROW_MARKERS = {"total", "totals", "various", "pending", "sub-total", "subtotal"}
_SCHWAB_TITLE_RE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9.\-]{0,9})\s+Lot\s+Details\b", re.IGNORECASE)
_FIDELITY_TITLE_RE = re.compile(r"\bTax\s+Lots\s+(?:for\s+)?([A-Za-z][A-Za-z0-9.\-]{0,9})\b", re.IGNORECASE)

# Transaction history CSV header aliases (for `tlh import-activity`)
_TX_DATE_HEADERS = {
    "trade date",
    "run date",
    "date",
    "transaction date",
    "activity date",
    "settlement date",
}
_TX_ACTION_HEADERS = {
    "transaction type",
    "action",
    "type",
    "activity",
}
_TX_DESC_HEADERS = {
    "transaction description",
    "description",
    "security description",
}

_BUY_ACTION_PATTERNS = (
    re.compile(r"\bbuy\b", re.IGNORECASE),
    re.compile(r"\bbought\b", re.IGNORECASE),
    re.compile(r"\breinvest", re.IGNORECASE),
    re.compile(r"\bpurchase\b", re.IGNORECASE),
    re.compile(r"\bexchange\s+in\b", re.IGNORECASE),
    re.compile(r"\bautomatic\s+investment\b", re.IGNORECASE),
)
_EXCLUDE_ACTION_PATTERNS = (
    re.compile(r"\bsell\b", re.IGNORECASE),
    re.compile(r"\bsold\b", re.IGNORECASE),
    re.compile(r"\bredemption\b", re.IGNORECASE),
    re.compile(r"\bexchange\s+out\b", re.IGNORECASE),
    re.compile(r"\bsweep\b", re.IGNORECASE),
    re.compile(r"\btransfer\b", re.IGNORECASE),
    re.compile(r"\bwithdrawal\b", re.IGNORECASE),
)
_NON_BUY_ACTION_PATTERNS = (
    re.compile(r"\bfee\b", re.IGNORECASE),
    re.compile(r"\binterest\b", re.IGNORECASE),
)


@dataclass(frozen=True)
class ImportedLotRow:
    ticker: str
    purchase_date: date
    shares: float
    cost_basis_per_share: float


@dataclass
class ParseResult:
    detected_format: BrokerFormat
    has_symbol_column: bool
    rows: list[ImportedLotRow] = field(default_factory=list)
    skipped_rows: int = 0


@dataclass
class SyncReport:
    detected_format: BrokerFormat
    effective_scope: SyncScope
    added: list[TaxLot] = field(default_factory=list)
    kept: list[TaxLot] = field(default_factory=list)
    removed: list[TaxLot] = field(default_factory=list)
    skipped_unconfigured_tickers: dict[str, int] = field(default_factory=dict)
    skipped_non_lot_rows: int = 0


@dataclass(frozen=True)
class ImportedActivityRow:
    ticker: str
    date: date
    action: str


@dataclass
class ActivityParseResult:
    detected_format: BrokerFormat
    rows: list[ImportedActivityRow] = field(default_factory=list)
    skipped_rows: int = 0


@dataclass
class ActivityImportReport:
    detected_format: BrokerFormat
    added: list[ActivityEntry] = field(default_factory=list)
    duplicates: int = 0
    removed: list[ActivityEntry] = field(default_factory=list)
    skipped_unconfigured_tickers: dict[str, int] = field(default_factory=dict)
    skipped_non_buy_rows: int = 0
    filtered_older_rows: int = 0


def _normalize_header(raw: str) -> str:
    return re.sub(r"\s+", " ", raw.strip().lstrip("\ufeff")).lower()


def _parse_number(raw: str) -> float | None:
    cleaned = raw.strip()
    if not cleaned or cleaned in {"--", "-", "n/a", "N/A", "nan"}:
        return None
    cleaned = cleaned.replace("$", "").replace(",", "").replace("+", "").strip()
    if cleaned.startswith("(") and cleaned.endswith(")"):
        cleaned = "-" + cleaned[1:-1].strip()
    try:
        parsed = float(cleaned)
    except ValueError:
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def _parse_date_value(raw: str) -> date | None:
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() in _SKIP_ROW_MARKERS:
        return None
    # Strip trailing time or annotations like "04/15/2026 (Wash)" or "04/15/2026 *"
    token = re.split(r"\s+\(|\s+\*", cleaned, maxsplit=1)[0].strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(token, fmt).date()
        except ValueError:
            continue
    return None


def _extract_title_ticker(preamble_rows: list[list[str]]) -> str | None:
    for row in preamble_rows:
        joined = " ".join(cell.strip() for cell in row if cell.strip())
        if not joined:
            continue
        for pattern in (_SCHWAB_TITLE_RE, _FIDELITY_TITLE_RE):
            match = pattern.search(joined)
            if match:
                return match.group(1).upper()
    return None


def _detect_broker_format(headers: set[str], preamble_rows: list[list[str]], requested: BrokerFormat) -> BrokerFormat:
    if requested != BrokerFormat.AUTO:
        return requested
    joined_preamble = " ".join(" ".join(r) for r in preamble_rows).lower()
    if "open date" in headers or "cost/share" in headers or "lot details" in joined_preamble:
        return BrokerFormat.SCHWAB
    if "acquired date" in headers or "vanguard" in joined_preamble:
        return BrokerFormat.VANGUARD
    if "acquired" in headers or "cost basis total" in headers or "fidelity" in joined_preamble:
        return BrokerFormat.FIDELITY
    return BrokerFormat.AUTO


def _find_col(normalized_headers: list[str], aliases: set[str]) -> int | None:
    for idx, name in enumerate(normalized_headers):
        if name in aliases:
            return idx
    return None


def parse_brokerage_csv(
    csv_path: Path,
    broker_format: BrokerFormat = BrokerFormat.AUTO,
    ticker_override: str | None = None,
) -> ParseResult:
    """Parse a Fidelity, Vanguard, or Schwab cost-basis CSV into normalized lot rows."""
    if not csv_path.exists():
        raise ConfigError(f"CSV file not found: {csv_path}")

    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        all_rows = list(csv.reader(handle))

    if not all_rows:
        raise ConfigError(f"CSV file is empty: {csv_path}")

    header_idx: int | None = None
    col_symbol: int | None = None
    col_date: int | None = None
    col_shares: int | None = None
    col_basis_per_share: int | None = None
    col_total_basis: int | None = None
    normalized_headers: list[str] = []

    for idx, row in enumerate(all_rows):
        norm = [_normalize_header(c) for c in row]
        d_col = _find_col(norm, _DATE_HEADERS)
        q_col = _find_col(norm, _SHARES_HEADERS)
        b_col = _find_col(norm, _BASIS_PER_SHARE_HEADERS)
        t_col = _find_col(norm, _TOTAL_BASIS_HEADERS)
        if d_col is not None and q_col is not None and (b_col is not None or t_col is not None):
            header_idx = idx
            col_symbol = _find_col(norm, _SYMBOL_HEADERS)
            col_date = d_col
            col_shares = q_col
            col_basis_per_share = b_col
            col_total_basis = t_col
            normalized_headers = norm
            break

    if header_idx is None or col_date is None or col_shares is None:
        raise ConfigError(
            f"Could not locate cost-basis header row in {csv_path}. "
            "Expected columns for purchase date (e.g. Acquired / Open Date / Acquired Date), "
            "quantity/shares, and cost basis."
        )

    preamble = all_rows[:header_idx]
    detected = _detect_broker_format(set(normalized_headers), preamble, broker_format)
    inferred_ticker = ticker_override.strip().upper() if ticker_override else _extract_title_ticker(preamble)

    if col_symbol is None and not inferred_ticker:
        raise ConfigError(
            f"CSV {csv_path} has no Symbol/Ticker column and ticker could not be inferred from title rows. "
            "Pass --ticker SYMBOL."
        )

    parsed_rows: list[ImportedLotRow] = []
    skipped = 0

    for row in all_rows[header_idx + 1 :]:
        if not any(cell.strip() for cell in row):
            continue

        first_non_empty = next((c.strip().lower() for c in row if c.strip()), "")
        if first_non_empty in _SKIP_ROW_MARKERS:
            skipped += 1
            continue

        def _cell(index: int | None) -> str:
            if index is None or index >= len(row):
                return ""
            return row[index].strip()

        raw_date = _cell(col_date)
        purchase_date = _parse_date_value(raw_date)
        if purchase_date is None:
            skipped += 1
            continue

        shares = _parse_number(_cell(col_shares))
        if shares is None or shares <= 0.0:
            skipped += 1
            continue

        basis_per_share = _parse_number(_cell(col_basis_per_share)) if col_basis_per_share is not None else None
        if basis_per_share is None or basis_per_share <= 0.0:
            total_basis = _parse_number(_cell(col_total_basis)) if col_total_basis is not None else None
            if total_basis is not None and total_basis > 0.0:
                basis_per_share = total_basis / shares

        if basis_per_share is None or basis_per_share <= 0.0:
            skipped += 1
            continue

        if ticker_override:
            ticker = ticker_override.strip().upper()
        elif col_symbol is not None and _cell(col_symbol):
            # Clean footnotes like "VXUS**" or "VXUS (Cash)"
            raw_sym = _cell(col_symbol)
            ticker = re.split(r"[\s*]+", raw_sym)[0].upper()
        elif inferred_ticker:
            ticker = inferred_ticker
        else:
            skipped += 1
            continue

        if not ticker or ticker.lower() in _SKIP_ROW_MARKERS:
            skipped += 1
            continue

        parsed_rows.append(
            ImportedLotRow(
                ticker=ticker,
                purchase_date=purchase_date,
                shares=round(shares, 8),
                cost_basis_per_share=round(basis_per_share, 6),
            )
        )

    return ParseResult(
        detected_format=detected,
        has_symbol_column=col_symbol is not None,
        rows=parsed_rows,
        skipped_rows=skipped,
    )


def _ticker_to_group_map(config: PortfolioConfig) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for group_name, group in config.groups.items():
        for ticker in (*group.identical, *group.partners):
            mapping.setdefault(ticker.upper(), group_name)
    return mapping


def _lot_fingerprint(account: str, ticker: str, purchase_date: date, shares: float, basis: float) -> tuple[str, str, date, float, float]:
    return (
        account.strip().lower(),
        ticker.strip().upper(),
        purchase_date,
        round(shares, 4),
        round(basis, 4),
    )


def apply_csv_import(
    config: PortfolioConfig,
    parse_result: ParseResult,
    account: str,
    mode: ImportMode = ImportMode.SYNC,
    scope: SyncScope = SyncScope.AUTO,
    ticker_override: str | None = None,
    strict: bool = False,
) -> tuple[list[TaxLot], SyncReport]:
    """Reconcile parsed brokerage lot rows against `config.lots` (pure; returns new lots + report)."""
    group_map = _ticker_to_group_map(config)
    normalized_account = account.strip()
    account_key = normalized_account.lower()

    if scope == SyncScope.AUTO:
        effective_scope = (
            SyncScope.TICKERS
            if (ticker_override is not None or not parse_result.has_symbol_column)
            else SyncScope.ACCOUNT
        )
    else:
        effective_scope = scope

    mapped_rows: list[tuple[ImportedLotRow, str]] = []
    unconfigured: dict[str, int] = {}

    for row in parse_result.rows:
        group_name = group_map.get(row.ticker)
        if group_name is None:
            unconfigured[row.ticker] = unconfigured.get(row.ticker, 0) + 1
            continue
        mapped_rows.append((row, group_name))

    if strict and unconfigured:
        missing = ", ".join(sorted(unconfigured))
        raise ConfigError(
            f"Unconfigured ticker(s) in CSV: {missing}. Add them to `groups` in portfolio.json or omit --strict."
        )

    imported_tickers = {row.ticker for row, _ in mapped_rows}
    if ticker_override:
        imported_tickers.add(ticker_override.strip().upper())

    # Partition existing lots into untouched vs in-scope for sync/deduplication
    untouched: list[TaxLot] = []
    in_scope_existing: list[TaxLot] = []

    for lot in config.lots:
        same_account = lot.account.strip().lower() == account_key
        if not same_account:
            untouched.append(lot)
            continue
        if effective_scope == SyncScope.TICKERS and lot.ticker.upper() not in imported_tickers:
            untouched.append(lot)
            continue
        in_scope_existing.append(lot)

    # Match imported rows to existing lots by fingerprint to preserve lot IDs (and cooldown state)
    existing_buckets: dict[tuple[str, str, date, float, float], list[TaxLot]] = {}
    for lot in in_scope_existing:
        fp = _lot_fingerprint(lot.account, lot.ticker, lot.purchase_date, lot.shares, lot.cost_basis_per_share)
        existing_buckets.setdefault(fp, []).append(lot)

    kept_lots: list[TaxLot] = []
    added_lots: list[TaxLot] = []
    all_working_lots = list(config.lots)

    for row, group_name in mapped_rows:
        fp = _lot_fingerprint(normalized_account, row.ticker, row.purchase_date, row.shares, row.cost_basis_per_share)
        bucket = existing_buckets.get(fp)
        if bucket:
            matched = bucket.pop(0)
            kept_lots.append(matched)
        else:
            new_id = generate_next_lot_id(all_working_lots)
            new_lot = TaxLot(
                id=new_id,
                account=normalized_account,
                ticker=row.ticker,
                group=group_name,
                purchase_date=row.purchase_date,
                shares=row.shares,
                cost_basis_per_share=row.cost_basis_per_share,
            )
            added_lots.append(new_lot)
            all_working_lots.append(new_lot)

    unmatched_existing = [lot for bucket in existing_buckets.values() for lot in bucket]

    if mode == ImportMode.SYNC:
        new_lots = [*untouched, *kept_lots, *added_lots]
        removed_lots = unmatched_existing
    else:
        # Append mode preserves all existing lots and only adds non-duplicate rows
        new_lots = [*config.lots, *added_lots]
        removed_lots = []

    report = SyncReport(
        detected_format=parse_result.detected_format,
        effective_scope=effective_scope,
        added=added_lots,
        kept=kept_lots,
        removed=removed_lots,
        skipped_unconfigured_tickers=unconfigured,
        skipped_non_lot_rows=parse_result.skipped_rows,
    )
    return new_lots, report


def _is_buy_or_drip_action(action_text: str, desc_text: str = "") -> bool:
    """Return True if a brokerage transaction action represents a buy or dividend/interest reinvestment."""
    action_clean = action_text.strip()
    if not action_clean:
        return False
    for excl in _EXCLUDE_ACTION_PATTERNS:
        if excl.search(action_clean):
            return False
    for pat in _BUY_ACTION_PATTERNS:
        if pat.search(action_clean):
            return True
    # Standalone fee/interest payouts without a buy/reinvest keyword are not acquisitions
    for non_buy in _NON_BUY_ACTION_PATTERNS:
        if non_buy.search(action_clean):
            return False
    # Some exports put "Reinvestment" or "Buy" only in Transaction Description
    if desc_text:
        for excl in _EXCLUDE_ACTION_PATTERNS:
            if excl.search(desc_text):
                return False
        for pat in _BUY_ACTION_PATTERNS:
            if pat.search(desc_text):
                return True
    return False


def _detect_tx_broker_format(
    headers: set[str],
    preamble_rows: list[list[str]],
    requested: BrokerFormat,
) -> BrokerFormat:
    if requested != BrokerFormat.AUTO:
        return requested
    joined_preamble = " ".join(" ".join(r) for r in preamble_rows).lower()
    if "transaction type" in headers or "principal amount" in headers or "vanguard" in joined_preamble:
        return BrokerFormat.VANGUARD
    if "run date" in headers or "security description" in headers or "fidelity" in joined_preamble:
        return BrokerFormat.FIDELITY
    if "fees & comm" in headers or "schwab" in joined_preamble:
        return BrokerFormat.SCHWAB
    return BrokerFormat.AUTO


def parse_activity_csv(
    csv_path: Path,
    broker_format: BrokerFormat = BrokerFormat.AUTO,
) -> ActivityParseResult:
    """Parse a Vanguard, Fidelity, or Schwab transaction history CSV for buy/DRIP events.

    Automatically skips holdings summary sections (e.g., the top half of Vanguard's
    `OfxDownload.csv`) and locates the transaction table containing Trade/Run Date,
    Transaction Type/Action, and Symbol.
    """
    if not csv_path.exists():
        raise ConfigError(f"CSV file not found: {csv_path}")

    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        all_rows = list(csv.reader(handle))

    if not all_rows:
        raise ConfigError(f"CSV file is empty: {csv_path}")

    header_idx: int | None = None
    col_date: int | None = None
    col_action: int | None = None
    col_desc: int | None = None
    col_symbol: int | None = None
    col_shares: int | None = None
    normalized_headers: list[str] = []

    for idx, row in enumerate(all_rows):
        norm = [_normalize_header(c) for c in row]
        d_col = _find_col(norm, _TX_DATE_HEADERS)
        a_col = _find_col(norm, _TX_ACTION_HEADERS)
        s_col = _find_col(norm, _SYMBOL_HEADERS)
        if d_col is not None and a_col is not None and s_col is not None:
            header_idx = idx
            col_date = d_col
            col_action = a_col
            col_desc = _find_col(norm, _TX_DESC_HEADERS)
            col_symbol = s_col
            col_shares = _find_col(norm, _SHARES_HEADERS)
            normalized_headers = norm
            break

    if header_idx is None or col_date is None or col_action is None or col_symbol is None:
        raise ConfigError(
            f"Could not locate transaction history header row in {csv_path}. "
            "Expected columns for Date (e.g. Trade Date / Run Date / Date), "
            "Action (e.g. Transaction Type / Action), and Symbol."
        )

    preamble = all_rows[:header_idx]
    detected = _detect_tx_broker_format(set(normalized_headers), preamble, broker_format)

    parsed_rows: list[ImportedActivityRow] = []
    skipped = 0

    for row in all_rows[header_idx + 1 :]:
        if not any(cell.strip() for cell in row):
            continue

        def _cell(index: int | None) -> str:
            if index is None or index >= len(row):
                return ""
            return row[index].strip()

        raw_date = _cell(col_date)
        # Handle Schwab dates like "11/15/2026 as of 11/14/2026"
        raw_date = re.split(r"\s+as\s+of\s+", raw_date, maxsplit=1, flags=re.IGNORECASE)[0].strip()
        event_date = _parse_date_value(raw_date)
        if event_date is None:
            skipped += 1
            continue

        action_text = _cell(col_action)
        desc_text = _cell(col_desc)
        if not _is_buy_or_drip_action(action_text, desc_text):
            skipped += 1
            continue

        if col_shares is not None:
            raw_shares = _cell(col_shares)
            if raw_shares:
                shares_num = _parse_number(raw_shares)
                if shares_num is not None and shares_num <= 0.0:
                    skipped += 1
                    continue

        raw_sym = _cell(col_symbol)
        if not raw_sym:
            skipped += 1
            continue
        ticker = re.split(r"[\s*]+", raw_sym)[0].upper()
        if not ticker or ticker.lower() in _SKIP_ROW_MARKERS:
            skipped += 1
            continue

        parsed_rows.append(
            ImportedActivityRow(
                ticker=ticker,
                date=event_date,
                action=action_text,
            )
        )

    return ActivityParseResult(
        detected_format=detected,
        rows=parsed_rows,
        skipped_rows=skipped,
    )


def _activity_fingerprint(entry: ActivityEntry) -> tuple[ActivityType, str, str, str, date]:
    return (
        entry.type,
        entry.group,
        entry.ticker.strip().upper(),
        entry.account.strip().lower(),
        entry.date,
    )


def apply_activity_import(
    config: PortfolioConfig,
    parse_result: ActivityParseResult,
    account: str,
    mode: ImportMode = ImportMode.APPEND,
    days: int | None = None,
    as_of_date: date | None = None,
    strict: bool = False,
) -> tuple[list[ActivityEntry], ActivityImportReport]:
    """Import parsed buy/DRIP transactions into `config.activity_log` (pure; deduplicated)."""
    group_map = _ticker_to_group_map(config)
    normalized_account = account.strip()
    account_key = normalized_account.lower()
    cutoff_date: date | None = None
    if days is not None:
        ref_date = as_of_date or date.today()
        cutoff_date = ref_date - timedelta(days=days)

    mapped_entries: list[ActivityEntry] = []
    unconfigured: dict[str, int] = {}
    filtered_older = 0

    for row in parse_result.rows:
        if cutoff_date is not None and row.date < cutoff_date:
            filtered_older += 1
            continue
        group_name = group_map.get(row.ticker)
        if group_name is None:
            unconfigured[row.ticker] = unconfigured.get(row.ticker, 0) + 1
            continue
        mapped_entries.append(
            ActivityEntry(
                type=ActivityType.BUY_OR_DRIP,
                group=group_name,
                ticker=row.ticker,
                account=normalized_account,
                date=row.date,
            )
        )

    if strict and unconfigured:
        missing = ", ".join(sorted(unconfigured))
        raise ConfigError(
            f"Unconfigured ticker(s) in CSV: {missing}. Add them to `groups` in portfolio.json or omit --strict."
        )

    # Deduplicate incoming rows within the CSV itself (e.g. Schwab Reinvest Dividend + Reinvest Shares on same date)
    unique_incoming: list[ActivityEntry] = []
    seen_incoming: set[tuple[ActivityType, str, str, str, date]] = set()
    duplicates = 0
    for entry in mapped_entries:
        fp = _activity_fingerprint(entry)
        if fp in seen_incoming:
            duplicates += 1
            continue
        seen_incoming.add(fp)
        unique_incoming.append(entry)

    if mode == ImportMode.SYNC:
        # Replace only `buy_or_drip` entries for this account; preserve all `loss_sale` and other accounts
        untouched: list[ActivityEntry] = []
        existing_in_scope: dict[tuple[ActivityType, str, str, str, date], ActivityEntry] = {}
        for existing in config.activity_log:
            if (
                existing.type == ActivityType.BUY_OR_DRIP
                and existing.account.strip().lower() == account_key
            ):
                existing_in_scope[_activity_fingerprint(existing)] = existing
            else:
                untouched.append(existing)

        added: list[ActivityEntry] = []
        kept: list[ActivityEntry] = []
        for entry in unique_incoming:
            fp = _activity_fingerprint(entry)
            if fp in existing_in_scope:
                kept.append(existing_in_scope.pop(fp))
                duplicates += 1
            else:
                added.append(entry)
        removed = list(existing_in_scope.values())
        new_log = [*untouched, *kept, *added]
    else:
        existing_fps = {_activity_fingerprint(e) for e in config.activity_log}
        added = []
        for entry in unique_incoming:
            fp = _activity_fingerprint(entry)
            if fp in existing_fps:
                duplicates += 1
            else:
                existing_fps.add(fp)
                added.append(entry)
        removed = []
        new_log = [*config.activity_log, *added]

    report = ActivityImportReport(
        detected_format=parse_result.detected_format,
        added=added,
        duplicates=duplicates,
        removed=removed,
        skipped_unconfigured_tickers=unconfigured,
        skipped_non_buy_rows=parse_result.skipped_rows,
        filtered_older_rows=filtered_older,
    )
    return new_log, report
