"""Command-line interface for the Local Tax-Loss Harvesting (TLH) Reminder CLI."""

from __future__ import annotations

import argparse
import math
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from tlh.display import (
    get_console,
    render_active_wash_windows,
    render_activity_import_report,
    render_aggregate_report,
    render_import_report,
    render_lot_report,
)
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
    BrokerFormat,
    ImportMode,
    SyncScope,
    apply_activity_import,
    apply_csv_import,
    parse_activity_csv,
    parse_brokerage_csv,
)
from tlh.models import (
    AccountConfig,
    AccountType,
    ActivityEntry,
    ActivityType,
    LotStatus,
    PortfolioConfig,
    TaxLot,
)
from tlh.notify import NotifyError, dispatch_alerts, format_alert_message
from tlh.prices import PriceProvider, YFinancePriceProvider
from tlh.storage import (
    ConfigError,
    generate_next_lot_id,
    get_default_config_path,
    get_default_state_path,
    init_portfolio_file,
    load_portfolio,
    load_state,
    save_portfolio,
    save_state,
)


def _parse_cli_date(value: str | None) -> date:
    if value is None:
        return date.today()
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise SystemExit(f"Invalid --date {value!r}; expected YYYY-MM-DD") from exc


def _cmd_init(args: argparse.Namespace) -> int:
    con = get_console()
    config_path = Path(args.config).expanduser() if args.config else get_default_config_path()
    try:
        created = init_portfolio_file(config_path, force=args.force)
    except FileExistsError as exc:
        get_console(stderr=True).print(f"[bold red]Error:[/bold red] {exc}")
        return 1
    con.print(f"[bold green]Created starter portfolio config at[/bold green] {created}")
    con.print(
        "[dim]Next steps:[/dim] configure Gotify (TLH_GOTIFY_URL/TLH_GOTIFY_TOKEN) or ntfy_topic, "
        "edit groups/lots (or run [bold]tlh import-csv[/bold]), then run [bold]tlh check --dry-run[/bold]."
    )
    return 0


def _cmd_check_or_status(
    args: argparse.Namespace,
    is_status_only: bool,
    price_provider: PriceProvider,
) -> int:
    con = get_console()
    config_path = Path(args.config).expanduser() if args.config else get_default_config_path()
    state_path = Path(args.state).expanduser() if args.state else get_default_state_path()
    as_of_date = _parse_cli_date(args.date)

    config = load_portfolio(config_path)
    state = load_state(state_path)

    tickers = sorted({lot.ticker for lot in config.lots})
    prices = price_provider.get_latest_closes(tickers) if tickers else {}

    evaluations = evaluate_portfolio(config, prices, state, as_of_date)
    aggregates = evaluate_aggregates(config, evaluations, state, as_of_date)
    position_summaries = summarize_losing_positions(config, evaluations, aggregates, as_of_date)
    render_lot_report(evaluations, as_of_date, show_all=args.all, console=con)
    render_aggregate_report(position_summaries, console=con)

    if is_status_only:
        windows = get_active_wash_windows(config, as_of_date)
        render_active_wash_windows(windows, console=con)
        return 0

    alertable = [ev for ev in evaluations if ev.status == LotStatus.ALERTABLE]
    alertable_aggregates = [agg for agg in aggregates if agg.status == LotStatus.ALERTABLE]
    active_warnings = get_active_wash_sale_warnings(
        config, evaluations, as_of_date, aggregates=aggregates
    )
    due_warnings = filter_due_wash_sale_warnings(active_warnings, state, config.thresholds, as_of_date)

    has_harvests = bool(alertable or alertable_aggregates)
    reminded_warnings = active_warnings if has_harvests else due_warnings
    if has_harvests or due_warnings:
        title, body = format_alert_message(
            alertable=alertable,
            as_of_date=as_of_date,
            wash_warnings=reminded_warnings,
            alertable_aggregates=alertable_aggregates,
        )
        providers = dispatch_alerts(
            config=config,
            title=title,
            body=body,
            dry_run=args.dry_run,
        )
        if providers:
            parts: list[str] = []
            if alertable:
                parts.append(f"{len(alertable)} harvestable lot(s)")
            if alertable_aggregates:
                parts.append(f"{len(alertable_aggregates)} aggregated bundle(s)")
            if reminded_warnings:
                parts.append(f"{len(reminded_warnings)} wash-sale warning(s)")
            con.print(
                f"[bold green]Sent notification ({', '.join(parts)}) via:[/bold green] {', '.join(providers)}."
            )
    else:
        con.print("[dim]No new harvest alerts or wash-sale warnings triggered.[/dim]")

    if not args.dry_run:
        next_state = apply_state_updates(
            state=state,
            evaluations=evaluations,
            as_of_date=as_of_date,
            reminded_warnings=reminded_warnings,
            active_warnings=active_warnings,
            aggregates=aggregates,
        )
        save_state(next_state, state_path)
    else:
        con.print("[yellow](Dry run: state.json was not modified.)[/yellow]")

    return 0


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


def _cmd_add_account(args: argparse.Namespace) -> int:
    con = get_console()
    config_path = Path(args.config).expanduser() if args.config else get_default_config_path()
    config = load_portfolio(config_path)

    name = args.name.strip()
    if not name:
        raise ConfigError("Account name must be non-empty")
    if name in config.accounts and not args.force:
        raise ConfigError(f"Account {name!r} already exists (type={config.accounts[name].type.value}). Use --force to update.")

    acct_type = AccountType(args.type)
    config.accounts[name] = AccountConfig(type=acct_type)
    save_portfolio(config, config_path)
    con.print(f"[bold green]Saved account {name!r}[/bold green] (type={acct_type.value}) in {config_path}.")
    return 0


def _cmd_test_notify(args: argparse.Namespace) -> int:
    con = get_console()
    config_path = Path(args.config).expanduser() if args.config else get_default_config_path()
    config = load_portfolio(config_path)

    title = "TLH Test Notification"
    body = "Push notifications are configured and working for tax-loss-harvest."
    providers = dispatch_alerts(
        config=config,
        title=title,
        body=body,
        dry_run=args.dry_run,
    )
    if providers:
        con.print(f"[bold green]Test notification sent via:[/bold green] {', '.join(providers)}.")
    return 0


def _cmd_add_lot(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser() if args.config else get_default_config_path()
    config = load_portfolio(config_path)

    account = _validate_account_name(config, args.account)
    group_name = args.group
    if group_name not in config.groups:
        raise ConfigError(f"Group {group_name!r} not found in portfolio.json (available: {', '.join(sorted(config.groups))})")

    ticker = args.ticker.strip().upper()
    group = config.groups[group_name]
    if ticker not in group.identical and ticker not in group.partners:
        raise ConfigError(
            f"Ticker {ticker!r} is not in group {group_name!r} "
            f"(identical={list(group.identical)}, partners={list(group.partners)})"
        )

    if not math.isfinite(args.shares) or args.shares <= 0:
        raise ConfigError("--shares must be a finite number > 0")
    if not math.isfinite(args.cost_basis) or args.cost_basis <= 0:
        raise ConfigError("--cost-basis must be a finite number > 0")

    lot_id = args.id.strip() if args.id else generate_next_lot_id(config.lots)
    if any(existing.id == lot_id for existing in config.lots):
        raise ConfigError(f"Lot ID {lot_id!r} already exists")

    new_lot = TaxLot(
        id=lot_id,
        account=account,
        ticker=ticker,
        group=group_name,
        purchase_date=_parse_cli_date(args.date),
        shares=float(args.shares),
        cost_basis_per_share=float(args.cost_basis),
    )
    config.lots.append(new_lot)
    save_portfolio(config, config_path)
    print(f"Added lot {new_lot.id}: {new_lot.shares:g} {new_lot.ticker} ({new_lot.account}) @ ${new_lot.cost_basis_per_share:,.2f}")
    return 0


def _cmd_remove_lot(args: argparse.Namespace) -> int:
    con = get_console()
    config_path = Path(args.config).expanduser() if args.config else get_default_config_path()
    state_path = Path(args.state).expanduser() if args.state else get_default_state_path()

    config = load_portfolio(config_path)
    target_idx = next((i for i, lot in enumerate(config.lots) if lot.id == args.lot_id), None)
    if target_idx is None:
        raise ConfigError(f"Lot {args.lot_id!r} not found in {config_path}")

    removed = config.lots.pop(target_idx)
    save_portfolio(config, config_path)

    state = load_state(state_path)
    if removed.id in state.alerts:
        state.alerts.pop(removed.id, None)
        save_state(state, state_path)

    con.print(
        f"[bold green]Removed lot {removed.id}:[/bold green] "
        f"{removed.shares:g} {removed.ticker} ({removed.account})"
    )
    return 0


def _cmd_log_activity(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser() if args.config else get_default_config_path()
    config = load_portfolio(config_path)

    account = _validate_account_name(config, args.account)
    group_name = args.group
    if group_name not in config.groups:
        raise ConfigError(f"Group {group_name!r} not found in portfolio.json")

    group = config.groups[group_name]
    ticker = args.ticker.strip().upper()
    if ticker not in group.identical and ticker not in group.partners:
        raise ConfigError(
            f"Ticker {ticker!r} is not in group {group_name!r} "
            f"(identical={list(group.identical)}, partners={list(group.partners)})"
        )

    replacement_ticker = args.replacement.strip().upper() if args.replacement else None
    if replacement_ticker is not None and (
        replacement_ticker not in group.identical and replacement_ticker not in group.partners
    ):
        raise ConfigError(
            f"Replacement ticker {replacement_ticker!r} is not in group {group_name!r}"
        )

    act_type = ActivityType(args.type)
    entry = ActivityEntry(
        type=act_type,
        group=group_name,
        ticker=ticker,
        account=account,
        date=_parse_cli_date(args.date),
        replacement_ticker=replacement_ticker,
    )
    config.activity_log.append(entry)
    save_portfolio(config, config_path)
    print(f"Logged {entry.type.value}: {entry.ticker} ({entry.account}) on {entry.date.isoformat()}")
    return 0


def _cmd_harvest(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser() if args.config else get_default_config_path()
    state_path = Path(args.state).expanduser() if args.state else get_default_state_path()
    sale_date = _parse_cli_date(args.date)

    config = load_portfolio(config_path)
    state = load_state(state_path)

    requested_ids: list[str] = list(dict.fromkeys(args.lot_ids))
    if len(requested_ids) > 1 and args.shares is not None:
        raise ConfigError("--shares (partial harvest) can only be used with a single lot_id")

    lot_by_id = {lot.id: lot for lot in config.lots}
    target_lots: list[TaxLot] = []
    for lot_id in requested_ids:
        lot = lot_by_id.get(lot_id)
        if lot is None:
            raise ConfigError(f"Lot {lot_id!r} not found in {config_path}")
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

    replacement_ticker = args.replacement.strip().upper() if args.replacement else None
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

    # Validate optional replacement lot arguments before mutating lots
    add_replacement_lot = args.replacement_shares is not None or args.replacement_price is not None
    if add_replacement_lot:
        if not replacement_ticker:
            raise ConfigError("--replacement is required when --replacement-shares or --replacement-price is provided")
        if args.replacement_shares is None or args.replacement_price is None:
            raise ConfigError("Both --replacement-shares and --replacement-price are required to add a replacement lot")
        if (
            not math.isfinite(args.replacement_shares)
            or not math.isfinite(args.replacement_price)
            or args.replacement_shares <= 0
            or args.replacement_price <= 0
        ):
            raise ConfigError("--replacement-shares and --replacement-price must be finite numbers > 0")

    # Reserve replacement lot ID before removing sold lots so removed IDs are never reused
    rep_id = generate_next_lot_id(config.lots) if add_replacement_lot else None

    # Update or remove sold lot(s)
    if len(target_lots) == 1:
        lot = first_lot
        target_idx = next(i for i, existing in enumerate(config.lots) if existing.id == lot.id)
        sold_shares = lot.shares if args.shares is None else float(args.shares)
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

    # Record loss_sale in activity_log for 30-day wash-sale tracking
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

    # Optionally add the replacement lot
    added_lot_msg = ""
    if add_replacement_lot:
        assert rep_id is not None and replacement_ticker is not None
        config.lots.append(
            TaxLot(
                id=rep_id,
                account=first_lot.account,
                ticker=replacement_ticker,
                group=first_lot.group,
                purchase_date=sale_date,
                shares=float(args.replacement_shares),
                cost_basis_per_share=float(args.replacement_price),
            )
        )
        added_lot_msg = f" Added replacement lot {rep_id} ({args.replacement_shares:g} {replacement_ticker} @ ${args.replacement_price:,.2f})."

    save_portfolio(config, config_path)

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
        save_state(state, state_path)

    print(f"Harvest recorded on {sale_date.isoformat()}: {lot_action}.{added_lot_msg}")
    return 0


def _cmd_import_csv(args: argparse.Namespace) -> int:
    con = get_console()
    config_path = Path(args.config).expanduser() if args.config else get_default_config_path()
    state_path = Path(args.state).expanduser() if args.state else get_default_state_path()
    csv_path = Path(args.csv_file).expanduser()

    config = load_portfolio(config_path)
    account = _validate_account_name(config, args.account)
    parsed = parse_brokerage_csv(
        csv_path=csv_path,
        broker_format=BrokerFormat(args.format),
        ticker_override=args.ticker,
    )
    new_lots, report = apply_csv_import(
        config=config,
        parse_result=parsed,
        account=account,
        mode=ImportMode(args.mode),
        scope=SyncScope(args.scope),
        ticker_override=args.ticker,
        strict=args.strict,
    )

    render_import_report(
        report=report,
        mode=args.mode,
        account=account,
        dry_run=args.dry_run,
        console=con,
    )

    if args.dry_run:
        con.print("[yellow](Dry run: portfolio.json was not modified.)[/yellow]")
        return 0

    config.lots = new_lots
    save_portfolio(config, config_path)

    if report.removed and state_path.exists():
        state = load_state(state_path)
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
            save_state(state, state_path)

    con.print(f"[bold green]Saved {len(config.lots)} total lot(s)[/bold green] to {config_path}.")
    return 0


def _cmd_import_activity(args: argparse.Namespace) -> int:
    con = get_console()
    config_path = Path(args.config).expanduser() if args.config else get_default_config_path()
    csv_path = Path(args.csv_file).expanduser()

    if args.days is not None and args.days < 0:
        raise ConfigError("--days must be >= 0")

    config = load_portfolio(config_path)
    account = _validate_account_name(config, args.account)
    as_of_date = _parse_cli_date(args.date)
    parsed = parse_activity_csv(
        csv_path=csv_path,
        broker_format=BrokerFormat(args.format),
    )
    new_log, report = apply_activity_import(
        config=config,
        parse_result=parsed,
        account=account,
        mode=ImportMode(args.mode),
        days=args.days,
        as_of_date=as_of_date,
        strict=args.strict,
    )

    render_activity_import_report(
        report=report,
        mode=args.mode,
        account=account,
        dry_run=args.dry_run,
        console=con,
    )

    if args.dry_run:
        con.print("[yellow](Dry run: portfolio.json was not modified.)[/yellow]")
        return 0

    config.activity_log = new_log
    save_portfolio(config, config_path)
    con.print(
        f"[bold green]Saved {len(config.activity_log)} total activity entry/entries[/bold green] to {config_path}."
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tlh",
        description="Local Tax-Loss Harvesting (TLH) Reminder CLI",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # init
    p_init = subparsers.add_parser("init", help="Create a starter portfolio.json in ~/.config/tlh/")
    p_init.add_argument("--config", help="Path to portfolio.json (default: ~/.config/tlh/portfolio.json)")
    p_init.add_argument("--force", action="store_true", help="Overwrite an existing portfolio.json")

    # check
    p_check = subparsers.add_parser("check", help="Check closing prices, evaluate lots, and send Gotify / ntfy.sh alert")
    p_check.add_argument("--config", help="Path to portfolio.json")
    p_check.add_argument("--state", help="Path to state.json")
    p_check.add_argument("--dry-run", action="store_true", help="Print alerts without sending or updating state.json")
    p_check.add_argument("--date", help="Override evaluation date (YYYY-MM-DD)")
    p_check.add_argument("--all", action="store_true", help="Show all lots including BELOW_THRESHOLD gain lots")

    # status
    p_status = subparsers.add_parser("status", help="Show read-only status of all lots and wash-sale windows")
    p_status.add_argument("--config", help="Path to portfolio.json")
    p_status.add_argument("--state", help="Path to state.json")
    p_status.add_argument("--date", help="Override evaluation date (YYYY-MM-DD)")
    p_status.add_argument("--all", action="store_true", help="Show all lots including BELOW_THRESHOLD gain lots")

    # add-lot
    p_add = subparsers.add_parser("add-lot", help="Add a tax lot (taxable or non-taxable wash-sale blocker)")
    p_add.add_argument("--config", help="Path to portfolio.json")
    p_add.add_argument("--id", help="Optional lot ID (auto-generated if omitted)")
    p_add.add_argument("--account", required=True, help="Account name (e.g. taxable, ira, roth_ira, 401k)")
    p_add.add_argument("--ticker", required=True, help="ETF or mutual fund ticker")
    p_add.add_argument("--group", required=True, help="Group name defined in portfolio.json")
    p_add.add_argument("--date", required=True, help="Purchase date (YYYY-MM-DD)")
    p_add.add_argument("--shares", required=True, type=float, help="Number of shares")
    p_add.add_argument("--cost-basis", required=True, type=float, help="Cost basis per share in USD")

    # remove-lot
    p_rm = subparsers.add_parser("remove-lot", help="Remove a tax lot by ID from portfolio.json (without logging a loss sale)")
    p_rm.add_argument("lot_id", help="ID of the lot to remove (e.g. lot_01)")
    p_rm.add_argument("--config", help="Path to portfolio.json")
    p_rm.add_argument("--state", help="Path to state.json")

    # log-activity
    p_act = subparsers.add_parser("log-activity", help="Log a buy/DRIP or loss sale in activity_log")
    p_act.add_argument("--config", help="Path to portfolio.json")
    p_act.add_argument("--type", required=True, choices=[t.value for t in ActivityType], help="Activity type")
    p_act.add_argument("--group", required=True, help="Group name defined in portfolio.json")
    p_act.add_argument("--ticker", required=True, help="Ticker symbol")
    p_act.add_argument("--account", required=True, help="Account name (e.g. taxable, ira)")
    p_act.add_argument("--date", help="Event date YYYY-MM-DD (default: today)")
    p_act.add_argument("--replacement", help="Optional replacement ticker (for loss_sale)")

    # harvest
    p_harvest = subparsers.add_parser("harvest", help="Record a completed harvest (one or more lots), update lots, and log 30-day window")
    p_harvest.add_argument("lot_ids", nargs="+", help="One or more taxable lot IDs harvested (same account & ticker)")
    p_harvest.add_argument("--config", help="Path to portfolio.json")
    p_harvest.add_argument("--state", help="Path to state.json")
    p_harvest.add_argument("--date", help="Sale date YYYY-MM-DD (default: today)")
    p_harvest.add_argument("--shares", type=float, help="Shares sold (omit for full lot)")
    p_harvest.add_argument("--replacement", help="Replacement partner ticker purchased")
    p_harvest.add_argument("--replacement-shares", type=float, help="Shares of replacement ticker purchased")
    p_harvest.add_argument("--replacement-price", type=float, help="Cost basis per share of replacement ticker")

    # import-csv
    p_import = subparsers.add_parser(
        "import-csv",
        help="Import and sync tax lots from a Fidelity, Vanguard, or Schwab cost-basis CSV",
    )
    p_import.add_argument("csv_file", help="Path to downloaded brokerage cost-basis CSV file")
    p_import.add_argument("--config", help="Path to portfolio.json")
    p_import.add_argument("--state", help="Path to state.json")
    p_import.add_argument(
        "--format",
        default=BrokerFormat.AUTO.value,
        choices=[f.value for f in BrokerFormat],
        help="Brokerage CSV format (default: auto)",
    )
    p_import.add_argument(
        "--account",
        default="taxable",
        help="Account label for imported lots (default: taxable; e.g. ira, roth_ira)",
    )
    p_import.add_argument(
        "--mode",
        default=ImportMode.SYNC.value,
        choices=[m.value for m in ImportMode],
        help="sync replaces in-scope lots (preserving unchanged IDs); append only adds new lots",
    )
    p_import.add_argument(
        "--scope",
        default=SyncScope.AUTO.value,
        choices=[s.value for s in SyncScope],
        help="Reconciliation scope for sync mode (auto uses tickers for single-symbol CSVs, account otherwise)",
    )
    p_import.add_argument("--ticker", help="Ticker override (required for single-ticker CSVs without a Symbol column)")
    p_import.add_argument("--strict", action="store_true", help="Fail if CSV contains tickers not in portfolio groups")
    p_import.add_argument("--dry-run", action="store_true", help="Preview lot diff without modifying portfolio.json")

    # import-activity
    p_imp_act = subparsers.add_parser(
        "import-activity",
        help="Import buy/DRIP transactions from an IRA/401k/brokerage Transaction History CSV into activity_log",
    )
    p_imp_act.add_argument("csv_file", help="Path to downloaded brokerage Transaction History CSV")
    p_imp_act.add_argument("--account", required=True, help="Account name defined in portfolio.json (e.g. vanguard_ira)")
    p_imp_act.add_argument("--config", help="Path to portfolio.json")
    p_imp_act.add_argument(
        "--format",
        default=BrokerFormat.AUTO.value,
        choices=[f.value for f in BrokerFormat],
        help="Brokerage CSV format (default: auto)",
    )
    p_imp_act.add_argument(
        "--mode",
        default=ImportMode.APPEND.value,
        choices=[m.value for m in ImportMode],
        help="append adds new deduplicated buy/DRIP dates (default); sync replaces buy_or_drip entries for this account",
    )
    p_imp_act.add_argument("--days", type=int, help="Only import transactions within the last N days")
    p_imp_act.add_argument("--date", help="Reference date YYYY-MM-DD for --days filter (default: today)")
    p_imp_act.add_argument("--strict", action="store_true", help="Fail if CSV contains tickers not in portfolio groups")
    p_imp_act.add_argument("--dry-run", action="store_true", help="Preview imported buy/DRIP dates without modifying portfolio.json")

    # add-account
    p_acct = subparsers.add_parser("add-account", help="Register a named account with its tax type in portfolio.json")
    p_acct.add_argument("name", help="Account name (e.g. fidelity_taxable, schwab_joint, work_401k, vanguard_ira)")
    p_acct.add_argument(
        "--type",
        required=True,
        choices=[t.value for t in AccountType],
        help="Account tax type (taxable accounts are harvestable; all others are wash-sale blockers only)",
    )
    p_acct.add_argument("--config", help="Path to portfolio.json")
    p_acct.add_argument("--force", action="store_true", help="Update an existing account's type")

    # test-notify
    p_test = subparsers.add_parser("test-notify", help="Send a test push notification to configured Gotify / ntfy.sh")
    p_test.add_argument("--config", help="Path to portfolio.json")
    p_test.add_argument("--dry-run", action="store_true", help="Preview test notification without sending")

    return parser


def run_cli(
    argv: Sequence[str] | None = None,
    price_provider: PriceProvider | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    provider = price_provider if price_provider is not None else YFinancePriceProvider()

    try:
        if args.command == "init":
            return _cmd_init(args)
        if args.command == "check":
            return _cmd_check_or_status(args, is_status_only=False, price_provider=provider)
        if args.command == "status":
            return _cmd_check_or_status(args, is_status_only=True, price_provider=provider)
        if args.command == "add-lot":
            return _cmd_add_lot(args)
        if args.command == "remove-lot":
            return _cmd_remove_lot(args)
        if args.command == "log-activity":
            return _cmd_log_activity(args)
        if args.command == "harvest":
            return _cmd_harvest(args)
        if args.command == "import-csv":
            return _cmd_import_csv(args)
        if args.command == "import-activity":
            return _cmd_import_activity(args)
        if args.command == "add-account":
            return _cmd_add_account(args)
        if args.command == "test-notify":
            return _cmd_test_notify(args)
        parser.error(f"Unknown command: {args.command}")
        return 2
    except (ConfigError, NotifyError) as exc:
        get_console(stderr=True).print(f"[bold red]Error:[/bold red] {exc}")
        return 1


def main() -> None:
    raise SystemExit(run_cli())


if __name__ == "__main__":
    main()
