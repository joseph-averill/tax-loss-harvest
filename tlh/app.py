"""Application use cases orchestrating domain logic and outbound ports.

This layer depends only on domain models/engine and port protocols — it performs no
direct file I/O, HTTP calls, or terminal rendering.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date

from tlh.engine import (
    aggregate_key,
    apply_state_updates,
    evaluate_aggregates,
    evaluate_portfolio,
    filter_due_wash_sale_warnings,
    get_active_wash_sale_warnings,
    get_active_wash_windows,
    resolve_identical_set,
    summarize_losing_positions,
)
from tlh.importers import (
    ActivityImportReport,
    ActivityParseResult,
    ImportMode,
    ParseResult,
    SyncReport,
    SyncScope,
    apply_activity_import,
    apply_csv_import,
)
from tlh.models import (
    AccountConfig,
    AccountType,
    ActivityEntry,
    ActivityType,
    ActiveWashWindow,
    AggregateEvaluation,
    LotEvaluation,
    LotStatus,
    PortfolioConfig,
    TaxLot,
    WashSaleWarning,
)
from tlh.notify import NotifyError, format_alert_message
from tlh.ports import NotificationMessage, Notifier, PortfolioStore, PriceProvider, StateStore
from tlh.storage import ConfigError, generate_next_lot_id

NotifierInput = Notifier | Callable[[PortfolioConfig], Notifier] | None


def _resolve_notifier(notifier: NotifierInput, config: PortfolioConfig) -> Notifier | None:
    if callable(notifier):
        return notifier(config)
    return notifier


def _validate_account_name(config: PortfolioConfig, account_name: str) -> str:
    cleaned = account_name.strip()
    if not cleaned:
        raise ConfigError("--account must be a non-empty string")
    if config.accounts and cleaned not in config.accounts:
        raise ConfigError(
            f"Account {cleaned!r} is not defined in accounts "
            f"(available: {', '.join(sorted(config.accounts))}). "
            f"Add it first with: tlh add-account {cleaned} --type taxable|ira|roth_ira|401k|roth_401k|hsa|tax_advantaged"
        )
    return cleaned


@dataclass(frozen=True)
class CheckResult:
    evaluations: list[LotEvaluation]
    aggregates: list[AggregateEvaluation]
    position_summaries: list[AggregateEvaluation]
    active_wash_windows: list[ActiveWashWindow]
    alertable: list[LotEvaluation]
    alertable_aggregates: list[AggregateEvaluation]
    reminded_warnings: list[WashSaleWarning]
    notification: NotificationMessage | None
    notification_targets: list[str]
    sent_providers: list[str]


def run_check(
    *,
    portfolio_store: PortfolioStore,
    state_store: StateStore,
    price_provider: PriceProvider,
    as_of_date: date,
    notifier: NotifierInput = None,
    is_status_only: bool = False,
    dry_run: bool = False,
) -> CheckResult:
    """Evaluate portfolio lots against market prices, optionally dispatch alerts and persist state."""
    config = portfolio_store.load()
    state = state_store.load()

    tickers = sorted({lot.ticker for lot in config.lots})
    prices = price_provider.get_latest_closes(tickers) if tickers else {}

    evaluations = evaluate_portfolio(config, prices, state, as_of_date)
    aggregates = evaluate_aggregates(config, evaluations, state, as_of_date)
    position_summaries = summarize_losing_positions(config, evaluations, aggregates, as_of_date)

    if is_status_only:
        return CheckResult(
            evaluations=evaluations,
            aggregates=aggregates,
            position_summaries=position_summaries,
            active_wash_windows=get_active_wash_windows(config, as_of_date),
            alertable=[],
            alertable_aggregates=[],
            reminded_warnings=[],
            notification=None,
            notification_targets=[],
            sent_providers=[],
        )

    alertable = [ev for ev in evaluations if ev.status == LotStatus.ALERTABLE]
    alertable_aggregates = [agg for agg in aggregates if agg.status == LotStatus.ALERTABLE]
    active_warnings = get_active_wash_sale_warnings(
        config, evaluations, as_of_date, aggregates=aggregates
    )
    due_warnings = filter_due_wash_sale_warnings(active_warnings, state, config.thresholds, as_of_date)

    has_harvests = bool(alertable or alertable_aggregates)
    reminded_warnings = active_warnings if has_harvests else due_warnings

    notification: NotificationMessage | None = None
    notification_targets: list[str] = []
    sent_providers: list[str] = []

    if has_harvests or due_warnings:
        title, body = format_alert_message(
            alertable=alertable,
            as_of_date=as_of_date,
            wash_warnings=reminded_warnings,
            alertable_aggregates=alertable_aggregates,
        )
        notification = NotificationMessage(title=title, body=body)
        active_notifier = _resolve_notifier(notifier, config)
        if active_notifier is not None:
            notification_targets = active_notifier.targets()
        if not dry_run:
            if active_notifier is None:
                raise NotifyError("No notification provider is configured.")
            sent_providers = active_notifier.send(notification)

    if not dry_run:
        next_state = apply_state_updates(
            state=state,
            evaluations=evaluations,
            as_of_date=as_of_date,
            reminded_warnings=reminded_warnings,
            active_warnings=active_warnings,
            aggregates=aggregates,
        )
        state_store.save(next_state)

    return CheckResult(
        evaluations=evaluations,
        aggregates=aggregates,
        position_summaries=position_summaries,
        active_wash_windows=[],
        alertable=alertable,
        alertable_aggregates=alertable_aggregates,
        reminded_warnings=reminded_warnings,
        notification=notification,
        notification_targets=notification_targets,
        sent_providers=sent_providers,
    )


@dataclass(frozen=True)
class TestNotifyResult:
    message: NotificationMessage
    targets: list[str]
    sent_providers: list[str]


def run_test_notify(
    *,
    portfolio_store: PortfolioStore,
    notifier: NotifierInput,
    dry_run: bool = False,
) -> TestNotifyResult:
    """Build and optionally send a test notification through the configured notifier port."""
    config = portfolio_store.load()
    active_notifier = _resolve_notifier(notifier, config)
    message = NotificationMessage(
        title="TLH Test Notification",
        body="Push notifications are configured and working for tax-loss-harvest.",
    )
    targets = active_notifier.targets() if active_notifier is not None else []
    sent_providers: list[str] = []
    if not dry_run:
        if active_notifier is None:
            raise NotifyError("No notification provider is configured.")
        sent_providers = active_notifier.send(message)
    return TestNotifyResult(message=message, targets=targets, sent_providers=sent_providers)


def add_account(
    *,
    portfolio_store: PortfolioStore,
    name: str,
    account_type: AccountType,
    force: bool = False,
) -> tuple[str, AccountType]:
    """Register or update a named account in the portfolio store."""
    config = portfolio_store.load()
    cleaned = name.strip()
    if not cleaned:
        raise ConfigError("Account name must be non-empty")
    if cleaned in config.accounts and not force:
        raise ConfigError(
            f"Account {cleaned!r} already exists (type={config.accounts[cleaned].type.value}). "
            f"Use --force to update."
        )
    config.accounts[cleaned] = AccountConfig(type=account_type)
    portfolio_store.save(config)
    return cleaned, account_type


def add_lot(
    *,
    portfolio_store: PortfolioStore,
    account: str,
    ticker: str,
    group_name: str,
    purchase_date: date,
    shares: float,
    cost_basis: float,
    lot_id: str | None = None,
) -> TaxLot:
    """Validate and append a new tax lot to the portfolio store."""
    config = portfolio_store.load()
    validated_account = _validate_account_name(config, account)
    if group_name not in config.groups:
        raise ConfigError(
            f"Group {group_name!r} not found in portfolio.json "
            f"(available: {', '.join(sorted(config.groups))})"
        )

    cleaned_ticker = ticker.strip().upper()
    group = config.groups[group_name]
    if cleaned_ticker not in group.identical and cleaned_ticker not in group.partners:
        raise ConfigError(
            f"Ticker {cleaned_ticker!r} is not in group {group_name!r} "
            f"(identical={list(group.identical)}, partners={list(group.partners)})"
        )

    if not math.isfinite(shares) or shares <= 0:
        raise ConfigError("--shares must be a finite number > 0")
    if not math.isfinite(cost_basis) or cost_basis <= 0:
        raise ConfigError("--cost-basis must be a finite number > 0")

    resolved_id = lot_id.strip() if lot_id else generate_next_lot_id(config.lots)
    if any(existing.id == resolved_id for existing in config.lots):
        raise ConfigError(f"Lot ID {resolved_id!r} already exists")

    new_lot = TaxLot(
        id=resolved_id,
        account=validated_account,
        ticker=cleaned_ticker,
        group=group_name,
        purchase_date=purchase_date,
        shares=float(shares),
        cost_basis_per_share=float(cost_basis),
    )
    config.lots.append(new_lot)
    portfolio_store.save(config)
    return new_lot


def remove_lot(
    *,
    portfolio_store: PortfolioStore,
    state_store: StateStore,
    lot_id: str,
) -> TaxLot:
    """Remove a lot by ID and clear its alert record from state."""
    config = portfolio_store.load()
    target_idx = next((i for i, lot in enumerate(config.lots) if lot.id == lot_id), None)
    if target_idx is None:
        raise ConfigError(f"Lot {lot_id!r} not found in {portfolio_store.location}")

    removed = config.lots.pop(target_idx)
    portfolio_store.save(config)

    state = state_store.load()
    if removed.id in state.alerts:
        state.alerts.pop(removed.id, None)
        state_store.save(state)

    return removed


def log_activity(
    *,
    portfolio_store: PortfolioStore,
    activity_type: ActivityType,
    group_name: str,
    ticker: str,
    account: str,
    event_date: date,
    replacement: str | None = None,
) -> ActivityEntry:
    """Validate and append an activity entry (buy/DRIP or loss sale) to the portfolio store."""
    config = portfolio_store.load()
    validated_account = _validate_account_name(config, account)
    if group_name not in config.groups:
        raise ConfigError(f"Group {group_name!r} not found in portfolio.json")

    group = config.groups[group_name]
    cleaned_ticker = ticker.strip().upper()
    if cleaned_ticker not in group.identical and cleaned_ticker not in group.partners:
        raise ConfigError(
            f"Ticker {cleaned_ticker!r} is not in group {group_name!r} "
            f"(identical={list(group.identical)}, partners={list(group.partners)})"
        )

    replacement_ticker = replacement.strip().upper() if replacement else None
    if replacement_ticker is not None and (
        replacement_ticker not in group.identical and replacement_ticker not in group.partners
    ):
        raise ConfigError(
            f"Replacement ticker {replacement_ticker!r} is not in group {group_name!r}"
        )

    entry = ActivityEntry(
        type=activity_type,
        group=group_name,
        ticker=cleaned_ticker,
        account=validated_account,
        date=event_date,
        replacement_ticker=replacement_ticker,
    )
    config.activity_log.append(entry)
    portfolio_store.save(config)
    return entry


@dataclass(frozen=True)
class HarvestResult:
    sale_date: date
    lot_action: str
    added_lot_msg: str


def record_harvest(
    *,
    portfolio_store: PortfolioStore,
    state_store: StateStore,
    lot_ids: Sequence[str],
    sale_date: date,
    shares: float | None = None,
    replacement: str | None = None,
    replacement_shares: float | None = None,
    replacement_price: float | None = None,
) -> HarvestResult:
    """Record a single- or multi-lot harvest, log the 30-day window, and update alert state."""
    config = portfolio_store.load()
    state = state_store.load()

    requested_ids: list[str] = list(dict.fromkeys(lot_ids))
    if len(requested_ids) > 1 and shares is not None:
        raise ConfigError("--shares (partial harvest) can only be used with a single lot_id")

    lot_by_id = {lot.id: lot for lot in config.lots}
    target_lots: list[TaxLot] = []
    for lot_id in requested_ids:
        lot = lot_by_id.get(lot_id)
        if lot is None:
            raise ConfigError(f"Lot {lot_id!r} not found in {portfolio_store.location}")
        if not config.is_taxable_account(lot.account):
            acct_type = config.get_account_type(lot.account).value
            raise ConfigError(
                f"Lot {lot.id!r} is in non-taxable account {lot.account!r} (type={acct_type}) and cannot be harvested"
            )
        target_lots.append(lot)

    first_lot = target_lots[0]
    for lot in target_lots[1:]:
        if lot.account != first_lot.account or lot.ticker != first_lot.ticker:
            raise ConfigError(
                "All lots in a single harvest command must belong to the same account and ticker "
                f"(got {first_lot.account}/{first_lot.ticker} and {lot.account}/{lot.ticker})"
            )

    replacement_ticker = replacement.strip().upper() if replacement else None
    if replacement_ticker is not None:
        group = config.groups[first_lot.group]
        if replacement_ticker not in group.identical and replacement_ticker not in group.partners:
            raise ConfigError(
                f"Replacement ticker {replacement_ticker!r} is not in group {first_lot.group!r}"
            )
        identical_set = resolve_identical_set(first_lot.ticker, group)
        if replacement_ticker in identical_set:
            raise ConfigError(
                f"Replacement ticker {replacement_ticker!r} is substantially identical to "
                f"sold ticker {first_lot.ticker!r} and would trigger a wash sale"
            )

    add_replacement_lot = replacement_shares is not None or replacement_price is not None
    if add_replacement_lot:
        if not replacement_ticker:
            raise ConfigError(
                "--replacement is required when --replacement-shares or --replacement-price is provided"
            )
        if replacement_shares is None or replacement_price is None:
            raise ConfigError(
                "Both --replacement-shares and --replacement-price are required to add a replacement lot"
            )
        if (
            not math.isfinite(replacement_shares)
            or not math.isfinite(replacement_price)
            or replacement_shares <= 0
            or replacement_price <= 0
        ):
            raise ConfigError("--replacement-shares and --replacement-price must be finite numbers > 0")

    rep_id = generate_next_lot_id(config.lots) if add_replacement_lot else None

    if len(target_lots) == 1:
        lot = first_lot
        target_idx = next(i for i, existing in enumerate(config.lots) if existing.id == lot.id)
        sold_shares = lot.shares if shares is None else float(shares)
        if not math.isfinite(sold_shares) or sold_shares <= 0 or sold_shares > lot.shares:
            raise ConfigError(f"--shares must be a finite number > 0 and <= {lot.shares:g}")

        if abs(sold_shares - lot.shares) < 1e-9:
            config.lots.pop(target_idx)
            lot_action = f"Removed lot {lot.id} ({lot.shares:g} {lot.ticker})"
        else:
            remaining = round(lot.shares - sold_shares, 8)
            config.lots[target_idx] = TaxLot(
                id=lot.id,
                account=lot.account,
                ticker=lot.ticker,
                group=lot.group,
                purchase_date=lot.purchase_date,
                shares=remaining,
                cost_basis_per_share=lot.cost_basis_per_share,
            )
            lot_action = f"Reduced lot {lot.id} by {sold_shares:g} shares ({remaining:g} remaining)"
    else:
        remove_set = set(requested_ids)
        total_sold = sum(lot.shares for lot in target_lots)
        config.lots = [lot for lot in config.lots if lot.id not in remove_set]
        lot_action = (
            f"Removed {len(target_lots)} lots ({', '.join(requested_ids)}; "
            f"{total_sold:g} {first_lot.ticker})"
        )

    config.activity_log.append(
        ActivityEntry(
            type=ActivityType.LOSS_SALE,
            group=first_lot.group,
            ticker=first_lot.ticker,
            account=first_lot.account,
            date=sale_date,
            replacement_ticker=replacement_ticker,
        )
    )

    added_lot_msg = ""
    if add_replacement_lot:
        assert rep_id is not None and replacement_ticker is not None
        assert replacement_shares is not None and replacement_price is not None
        config.lots.append(
            TaxLot(
                id=rep_id,
                account=first_lot.account,
                ticker=replacement_ticker,
                group=first_lot.group,
                purchase_date=sale_date,
                shares=float(replacement_shares),
                cost_basis_per_share=float(replacement_price),
            )
        )
        added_lot_msg = (
            f" Added replacement lot {rep_id} ({replacement_shares:g} {replacement_ticker} "
            f"@ ${replacement_price:,.2f})."
        )

    portfolio_store.save(config)

    state_dirty = False
    for lot_id in requested_ids:
        if lot_id in state.alerts:
            state.alerts.pop(lot_id, None)
            state_dirty = True
    agg_k = aggregate_key(first_lot.account, first_lot.ticker)
    if agg_k in state.alerts:
        state.alerts.pop(agg_k, None)
        state_dirty = True
    if state_dirty:
        state_store.save(state)

    return HarvestResult(sale_date=sale_date, lot_action=lot_action, added_lot_msg=added_lot_msg)


def import_lots(
    *,
    portfolio_store: PortfolioStore,
    state_store: StateStore,
    parse_result: ParseResult,
    account: str,
    mode: ImportMode,
    scope: SyncScope,
    ticker_override: str | None = None,
    strict: bool = False,
    dry_run: bool = False,
) -> tuple[str, SyncReport, int]:
    """Reconcile parsed brokerage CSV lots against the portfolio store and prune removed alerts."""
    config = portfolio_store.load()
    validated_account = _validate_account_name(config, account)
    new_lots, report = apply_csv_import(
        config=config,
        parse_result=parse_result,
        account=validated_account,
        mode=mode,
        scope=scope,
        ticker_override=ticker_override,
        strict=strict,
    )
    if dry_run:
        return validated_account, report, len(config.lots)

    config.lots = new_lots
    portfolio_store.save(config)

    if report.removed and state_store.exists():
        state = state_store.load()
        state_dirty = False
        for removed_lot in report.removed:
            if removed_lot.id in state.alerts:
                state.alerts.pop(removed_lot.id, None)
                state_dirty = True
            agg_k = aggregate_key(removed_lot.account, removed_lot.ticker)
            if agg_k in state.alerts:
                state.alerts.pop(agg_k, None)
                state_dirty = True
        if state_dirty:
            state_store.save(state)

    return validated_account, report, len(config.lots)


def import_activity(
    *,
    portfolio_store: PortfolioStore,
    parse_result: ActivityParseResult,
    account: str,
    mode: ImportMode,
    as_of_date: date,
    days: int | None = None,
    strict: bool = False,
    dry_run: bool = False,
) -> tuple[str, ActivityImportReport, int]:
    """Reconcile parsed brokerage activity CSV entries against the portfolio store."""
    if days is not None and days < 0:
        raise ConfigError("--days must be >= 0")

    config = portfolio_store.load()
    validated_account = _validate_account_name(config, account)
    new_log, report = apply_activity_import(
        config=config,
        parse_result=parse_result,
        account=validated_account,
        mode=mode,
        days=days,
        as_of_date=as_of_date,
        strict=strict,
    )
    if dry_run:
        return validated_account, report, len(config.activity_log)

    config.activity_log = new_log
    portfolio_store.save(config)
    return validated_account, report, len(config.activity_log)
