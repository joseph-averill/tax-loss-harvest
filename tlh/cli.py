"""Command-line interface (driving adapter & composition root) for TLH."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from tlh.app import (
    NotifierInput,
    add_account,
    add_lot,
    import_activity,
    import_lots,
    log_activity,
    record_harvest,
    remove_lot,
    run_check,
    run_test_notify,
)
from tlh.display import (
    get_console,
    render_active_wash_windows,
    render_activity_import_report,
    render_aggregate_report,
    render_dry_run_notification,
    render_import_report,
    render_lot_report,
)
from tlh.importers import (
    BrokerFormat,
    ImportMode,
    SyncScope,
    parse_activity_csv,
    parse_brokerage_csv,
)
from tlh.models import AccountType, ActivityType
from tlh.notify import NotifyError, build_notifier
from tlh.ports import Notifier, PortfolioStore, PriceProvider, StateStore
from tlh.prices import YFinancePriceProvider
from tlh.storage import (
    ConfigError,
    JsonPortfolioStore,
    JsonStateStore,
    get_default_config_path,
    get_default_state_path,
)


def _parse_cli_date(value: str | None) -> date:
    if value is None:
        return date.today()
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise SystemExit(f"Invalid --date {value!r}; expected YYYY-MM-DD") from exc


def _resolve_portfolio_store(
    args: argparse.Namespace,
    injected: PortfolioStore | None,
) -> PortfolioStore:
    if injected is not None:
        return injected
    config_arg = getattr(args, "config", None)
    path = Path(config_arg).expanduser() if config_arg else get_default_config_path()
    return JsonPortfolioStore(path)


def _resolve_state_store(
    args: argparse.Namespace,
    injected: StateStore | None,
) -> StateStore:
    if injected is not None:
        return injected
    state_arg = getattr(args, "state", None)
    path = Path(state_arg).expanduser() if state_arg else get_default_state_path()
    return JsonStateStore(path)


def _cmd_init(args: argparse.Namespace, portfolio_store: PortfolioStore) -> int:
    con = get_console()
    try:
        created = portfolio_store.init(force=args.force)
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
    *,
    is_status_only: bool,
    portfolio_store: PortfolioStore,
    state_store: StateStore,
    price_provider: PriceProvider,
    notifier: NotifierInput,
) -> int:
    con = get_console()
    as_of_date = _parse_cli_date(args.date)
    dry_run = False if is_status_only else bool(args.dry_run)

    result = run_check(
        portfolio_store=portfolio_store,
        state_store=state_store,
        price_provider=price_provider,
        as_of_date=as_of_date,
        notifier=notifier,
        is_status_only=is_status_only,
        dry_run=dry_run,
    )

    render_lot_report(result.evaluations, as_of_date, show_all=args.all, console=con)
    render_aggregate_report(result.position_summaries, console=con)

    if is_status_only:
        render_active_wash_windows(result.active_wash_windows, console=con)
        return 0

    if result.notification is not None:
        if dry_run:
            targets = result.notification_targets or [
                "<none configured — configure Gotify or ntfy.sh>"
            ]
            render_dry_run_notification(
                targets=targets,
                title=result.notification.title,
                body=result.notification.body,
                console=con,
            )
        elif result.sent_providers:
            parts: list[str] = []
            if result.alertable:
                parts.append(f"{len(result.alertable)} harvestable lot(s)")
            if result.alertable_aggregates:
                parts.append(f"{len(result.alertable_aggregates)} aggregated bundle(s)")
            if result.reminded_warnings:
                parts.append(f"{len(result.reminded_warnings)} wash-sale warning(s)")
            con.print(
                f"[bold green]Sent notification ({', '.join(parts)}) via:[/bold green] "
                f"{', '.join(result.sent_providers)}."
            )
    else:
        con.print("[dim]No new harvest alerts or wash-sale warnings triggered.[/dim]")

    if dry_run:
        con.print("[yellow](Dry run: state.json was not modified.)[/yellow]")

    return 0


def _cmd_add_account(args: argparse.Namespace, portfolio_store: PortfolioStore) -> int:
    con = get_console()
    name, acct_type = add_account(
        portfolio_store=portfolio_store,
        name=args.name,
        account_type=AccountType(args.type),
        force=args.force,
    )
    con.print(
        f"[bold green]Saved account {name!r}[/bold green] (type={acct_type.value}) "
        f"in {portfolio_store.location}."
    )
    return 0


def _cmd_test_notify(
    args: argparse.Namespace,
    portfolio_store: PortfolioStore,
    notifier: NotifierInput,
) -> int:
    con = get_console()
    result = run_test_notify(
        portfolio_store=portfolio_store,
        notifier=notifier,
        dry_run=args.dry_run,
    )
    if args.dry_run:
        targets = result.targets or ["<none configured — configure Gotify or ntfy.sh>"]
        render_dry_run_notification(
            targets=targets,
            title=result.message.title,
            body=result.message.body,
            console=con,
        )
    elif result.sent_providers:
        con.print(
            f"[bold green]Test notification sent via:[/bold green] "
            f"{', '.join(result.sent_providers)}."
        )
    return 0


def _cmd_add_lot(args: argparse.Namespace, portfolio_store: PortfolioStore) -> int:
    new_lot = add_lot(
        portfolio_store=portfolio_store,
        account=args.account,
        ticker=args.ticker,
        group_name=args.group,
        purchase_date=_parse_cli_date(args.date),
        shares=args.shares,
        cost_basis=args.cost_basis,
        lot_id=args.id,
    )
    print(
        f"Added lot {new_lot.id}: {new_lot.shares:g} {new_lot.ticker} "
        f"({new_lot.account}) @ ${new_lot.cost_basis_per_share:,.2f}"
    )
    return 0


def _cmd_remove_lot(
    args: argparse.Namespace,
    portfolio_store: PortfolioStore,
    state_store: StateStore,
) -> int:
    con = get_console()
    removed = remove_lot(
        portfolio_store=portfolio_store,
        state_store=state_store,
        lot_id=args.lot_id,
    )
    con.print(
        f"[bold green]Removed lot {removed.id}:[/bold green] "
        f"{removed.shares:g} {removed.ticker} ({removed.account})"
    )
    return 0


def _cmd_log_activity(args: argparse.Namespace, portfolio_store: PortfolioStore) -> int:
    entry = log_activity(
        portfolio_store=portfolio_store,
        activity_type=ActivityType(args.type),
        group_name=args.group,
        ticker=args.ticker,
        account=args.account,
        event_date=_parse_cli_date(args.date),
        replacement=args.replacement,
    )
    print(f"Logged {entry.type.value}: {entry.ticker} ({entry.account}) on {entry.date.isoformat()}")
    return 0


def _cmd_harvest(
    args: argparse.Namespace,
    portfolio_store: PortfolioStore,
    state_store: StateStore,
) -> int:
    result = record_harvest(
        portfolio_store=portfolio_store,
        state_store=state_store,
        lot_ids=args.lot_ids,
        sale_date=_parse_cli_date(args.date),
        shares=args.shares,
        replacement=args.replacement,
        replacement_shares=args.replacement_shares,
        replacement_price=args.replacement_price,
    )
    print(f"Harvest recorded on {result.sale_date.isoformat()}: {result.lot_action}.{result.added_lot_msg}")
    return 0


def _cmd_import_csv(
    args: argparse.Namespace,
    portfolio_store: PortfolioStore,
    state_store: StateStore,
) -> int:
    con = get_console()
    csv_path = Path(args.csv_file).expanduser()
    parsed = parse_brokerage_csv(
        csv_path=csv_path,
        broker_format=BrokerFormat(args.format),
        ticker_override=args.ticker,
    )
    account, report, total_lots = import_lots(
        portfolio_store=portfolio_store,
        state_store=state_store,
        parse_result=parsed,
        account=args.account,
        mode=ImportMode(args.mode),
        scope=SyncScope(args.scope),
        ticker_override=args.ticker,
        strict=args.strict,
        dry_run=args.dry_run,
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

    con.print(f"[bold green]Saved {total_lots} total lot(s)[/bold green] to {portfolio_store.location}.")
    return 0


def _cmd_import_activity(args: argparse.Namespace, portfolio_store: PortfolioStore) -> int:
    con = get_console()
    csv_path = Path(args.csv_file).expanduser()
    parsed = parse_activity_csv(
        csv_path=csv_path,
        broker_format=BrokerFormat(args.format),
    )
    account, report, total_entries = import_activity(
        portfolio_store=portfolio_store,
        parse_result=parsed,
        account=args.account,
        mode=ImportMode(args.mode),
        as_of_date=_parse_cli_date(args.date),
        days=args.days,
        strict=args.strict,
        dry_run=args.dry_run,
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

    con.print(
        f"[bold green]Saved {total_entries} total activity entry/entries[/bold green] "
        f"to {portfolio_store.location}."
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
    p_check.add_argument("--all", action="store_true", help="Show all lots including GAIN and break-even lots")

    # status
    p_status = subparsers.add_parser("status", help="Show read-only status of all lots and wash-sale windows")
    p_status.add_argument("--config", help="Path to portfolio.json")
    p_status.add_argument("--state", help="Path to state.json")
    p_status.add_argument("--date", help="Override evaluation date (YYYY-MM-DD)")
    p_status.add_argument("--all", action="store_true", help="Show all lots including GAIN and break-even lots")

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
    portfolio_store: PortfolioStore | None = None,
    state_store: StateStore | None = None,
    notifier: Notifier | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    provider = price_provider if price_provider is not None else YFinancePriceProvider()
    p_store = _resolve_portfolio_store(args, portfolio_store)
    s_store = _resolve_state_store(args, state_store)
    resolved_notifier: NotifierInput = notifier if notifier is not None else build_notifier

    try:
        if args.command == "init":
            return _cmd_init(args, p_store)
        if args.command == "check":
            return _cmd_check_or_status(
                args,
                is_status_only=False,
                portfolio_store=p_store,
                state_store=s_store,
                price_provider=provider,
                notifier=resolved_notifier,
            )
        if args.command == "status":
            return _cmd_check_or_status(
                args,
                is_status_only=True,
                portfolio_store=p_store,
                state_store=s_store,
                price_provider=provider,
                notifier=resolved_notifier,
            )
        if args.command == "add-lot":
            return _cmd_add_lot(args, p_store)
        if args.command == "remove-lot":
            return _cmd_remove_lot(args, p_store, s_store)
        if args.command == "log-activity":
            return _cmd_log_activity(args, p_store)
        if args.command == "harvest":
            return _cmd_harvest(args, p_store, s_store)
        if args.command == "import-csv":
            return _cmd_import_csv(args, p_store, s_store)
        if args.command == "import-activity":
            return _cmd_import_activity(args, p_store)
        if args.command == "add-account":
            return _cmd_add_account(args, p_store)
        if args.command == "test-notify":
            return _cmd_test_notify(args, p_store, resolved_notifier)
        parser.error(f"Unknown command: {args.command}")
        return 2
    except (ConfigError, NotifyError) as exc:
        get_console(stderr=True).print(f"[bold red]Error:[/bold red] {exc}")
        return 1


def main() -> None:
    raise SystemExit(run_cli())


if __name__ == "__main__":
    main()
