"""Command-line interface for the Local Tax-Loss Harvesting (TLH) Reminder CLI."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from tlh.engine import (
    apply_state_updates,
    evaluate_portfolio,
    get_active_wash_windows,
)
from tlh.importers import (
    BrokerFormat,
    ImportMode,
    SyncScope,
    apply_csv_import,
    parse_brokerage_csv,
)
from tlh.models import (
    ActivityEntry,
    ActivityType,
    HoldingPeriod,
    LotEvaluation,
    LotStatus,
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


def _render_table(evaluations: list[LotEvaluation]) -> str:
    if not evaluations:
        return "No lots configured."

    headers = ["ID", "Acct", "Ticker", "Shares", "Basis", "Price", "Unrealized P&L", "Term", "Status", "Details"]
    rows: list[list[str]] = []

    for ev in evaluations:
        lot = ev.lot
        price_str = f"${ev.current_price:,.2f}" if ev.current_price is not None else "n/a"
        if ev.unrealized_pnl is not None:
            sign = "+" if ev.unrealized_pnl >= 0 else "-"
            pct = (ev.unrealized_pnl / lot.cost_basis_total) * 100.0
            pnl_str = f"{sign}${abs(ev.unrealized_pnl):,.2f} ({pct:+.1f}%)"
        else:
            pnl_str = "n/a"

        term_str = (
            "LT"
            if ev.holding_period == HoldingPeriod.LONG_TERM
            else ("ST" if ev.holding_period == HoldingPeriod.SHORT_TERM else "-")
        )

        if ev.status == LotStatus.ALERTABLE:
            detail = f"Buy {ev.recommended_partner} (avoid {lot.ticker} until {ev.quiet_period_end_date})"
        elif ev.status == LotStatus.COOLDOWN:
            detail = f"Partner {ev.recommended_partner}; {ev.reason}"
        else:
            detail = ev.reason

        rows.append(
            [
                lot.id,
                lot.account,
                lot.ticker,
                f"{lot.shares:g}",
                f"${lot.cost_basis_per_share:,.2f}",
                price_str,
                pnl_str,
                term_str,
                ev.status.value,
                detail,
            ]
        )

    widths = [max(len(headers[i]), *(len(row[i]) for row in rows)) for i in range(len(headers))]
    sep = "  "
    header_line = sep.join(headers[i].ljust(widths[i]) for i in range(len(headers)))
    rule_line = sep.join("-" * widths[i] for i in range(len(headers)))
    body_lines = [
        sep.join(row[i].ljust(widths[i]) for i in range(len(headers)))
        for row in rows
    ]
    return "\n".join([header_line, rule_line, *body_lines])


def _cmd_init(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser() if args.config else get_default_config_path()
    try:
        created = init_portfolio_file(config_path, force=args.force)
    except FileExistsError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"Created starter portfolio config at {created}")
    print(
        "Next steps: configure Gotify (TLH_GOTIFY_URL/TLH_GOTIFY_TOKEN) or ntfy_topic, "
        "edit groups/lots (or run `tlh import-csv`), then run `tlh check --dry-run`."
    )
    return 0


def _cmd_check_or_status(
    args: argparse.Namespace,
    is_status_only: bool,
    price_provider: PriceProvider,
) -> int:
    config_path = Path(args.config).expanduser() if args.config else get_default_config_path()
    state_path = Path(args.state).expanduser() if args.state else get_default_state_path()
    as_of_date = _parse_cli_date(args.date)

    config = load_portfolio(config_path)
    state = load_state(state_path)

    tickers = sorted({lot.ticker for lot in config.lots})
    prices = price_provider.get_latest_closes(tickers) if tickers else {}

    evaluations = evaluate_portfolio(config, prices, state, as_of_date)
    print(f"TLH Report ({as_of_date.isoformat()})\n")
    print(_render_table(evaluations))

    if is_status_only:
        windows = get_active_wash_windows(config, as_of_date)
        print("\nActive 30-day wash-sale windows:")
        if not windows:
            print("  None")
        else:
            for w in windows:
                print(f"  - [{w.source}] {w.ticker} ({w.account}) on {w.event_date.isoformat()}: {w.detail}")
        return 0

    alertable = [ev for ev in evaluations if ev.status == LotStatus.ALERTABLE]
    if alertable:
        title, body = format_alert_message(alertable, as_of_date)
        providers = dispatch_alerts(
            config=config,
            title=title,
            body=body,
            dry_run=args.dry_run,
        )
        if providers:
            print(f"\nSent alert for {len(alertable)} lot(s) via: {', '.join(providers)}.")
    else:
        print("\nNo new harvest alerts triggered.")

    if not args.dry_run:
        next_state = apply_state_updates(state, evaluations, as_of_date)
        save_state(next_state, state_path)
    else:
        print("(Dry run: state.json was not modified.)")

    return 0


def _cmd_add_lot(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser() if args.config else get_default_config_path()
    config = load_portfolio(config_path)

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

    if args.shares <= 0:
        raise ConfigError("--shares must be > 0")
    if args.cost_basis <= 0:
        raise ConfigError("--cost-basis must be > 0")

    lot_id = args.id.strip() if args.id else generate_next_lot_id(config.lots)
    if any(existing.id == lot_id for existing in config.lots):
        raise ConfigError(f"Lot ID {lot_id!r} already exists")

    new_lot = TaxLot(
        id=lot_id,
        account=args.account.strip(),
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


def _cmd_log_activity(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser() if args.config else get_default_config_path()
    config = load_portfolio(config_path)

    group_name = args.group
    if group_name not in config.groups:
        raise ConfigError(f"Group {group_name!r} not found in portfolio.json")

    act_type = ActivityType(args.type)
    entry = ActivityEntry(
        type=act_type,
        group=group_name,
        ticker=args.ticker.strip().upper(),
        account=args.account.strip(),
        date=_parse_cli_date(args.date),
        replacement_ticker=args.replacement.strip().upper() if args.replacement else None,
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

    target_idx = next((i for i, lot in enumerate(config.lots) if lot.id == args.lot_id), None)
    if target_idx is None:
        raise ConfigError(f"Lot {args.lot_id!r} not found in {config_path}")

    lot = config.lots[target_idx]
    if not lot.is_taxable:
        raise ConfigError(f"Lot {lot.id!r} is in non-taxable account {lot.account!r} and cannot be harvested")

    sold_shares = lot.shares if args.shares is None else float(args.shares)
    if sold_shares <= 0 or sold_shares > lot.shares:
        raise ConfigError(f"--shares must be > 0 and <= {lot.shares:g}")

    replacement_ticker = args.replacement.strip().upper() if args.replacement else None
    if replacement_ticker is not None:
        group = config.groups[lot.group]
        if replacement_ticker not in group.identical and replacement_ticker not in group.partners:
            raise ConfigError(
                f"Replacement ticker {replacement_ticker!r} is not in group {lot.group!r}"
            )

    # Update or remove sold lot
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

    # Record loss_sale in activity_log for 30-day wash-sale tracking
    config.activity_log.append(
        ActivityEntry(
            type=ActivityType.LOSS_SALE,
            group=lot.group,
            ticker=lot.ticker,
            account=lot.account,
            date=sale_date,
            replacement_ticker=replacement_ticker,
        )
    )

    # Optionally add the replacement lot
    added_lot_msg = ""
    if args.replacement_shares is not None or args.replacement_price is not None:
        if not replacement_ticker:
            raise ConfigError("--replacement is required when --replacement-shares or --replacement-price is provided")
        if args.replacement_shares is None or args.replacement_price is None:
            raise ConfigError("Both --replacement-shares and --replacement-price are required to add a replacement lot")
        if args.replacement_shares <= 0 or args.replacement_price <= 0:
            raise ConfigError("--replacement-shares and --replacement-price must be > 0")
        rep_id = generate_next_lot_id(config.lots)
        config.lots.append(
            TaxLot(
                id=rep_id,
                account=lot.account,
                ticker=replacement_ticker,
                group=lot.group,
                purchase_date=sale_date,
                shares=float(args.replacement_shares),
                cost_basis_per_share=float(args.replacement_price),
            )
        )
        added_lot_msg = f" Added replacement lot {rep_id} ({args.replacement_shares:g} {replacement_ticker} @ ${args.replacement_price:,.2f})."

    save_portfolio(config, config_path)

    if lot.id in state.alerts:
        state.alerts.pop(lot.id, None)
        save_state(state, state_path)

    print(f"Harvest recorded on {sale_date.isoformat()}: {lot_action}.{added_lot_msg}")
    return 0


def _cmd_import_csv(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser() if args.config else get_default_config_path()
    csv_path = Path(args.csv_file).expanduser()

    config = load_portfolio(config_path)
    parsed = parse_brokerage_csv(
        csv_path=csv_path,
        broker_format=BrokerFormat(args.format),
        ticker_override=args.ticker,
    )
    new_lots, report = apply_csv_import(
        config=config,
        parse_result=parsed,
        account=args.account,
        mode=ImportMode(args.mode),
        scope=SyncScope(args.scope),
        ticker_override=args.ticker,
        strict=args.strict,
    )

    print(
        f"CSV Import ({report.detected_format.value}, mode={args.mode}, "
        f"scope={report.effective_scope.value}, account={args.account}):"
    )
    print(f"  Added:     {len(report.added)}")
    print(f"  Unchanged: {len(report.kept)}")
    print(f"  Removed:   {len(report.removed)}")
    if report.skipped_non_lot_rows:
        print(f"  Skipped non-lot/summary rows: {report.skipped_non_lot_rows}")
    if report.skipped_unconfigured_tickers:
        summary = ", ".join(
            f"{t} ({count})" for t, count in sorted(report.skipped_unconfigured_tickers.items())
        )
        print(f"  Skipped unconfigured tickers: {summary}")

    for lot in report.added:
        print(
            f"  + {lot.id}: {lot.shares:g} {lot.ticker} ({lot.purchase_date.isoformat()}) "
            f"@ ${lot.cost_basis_per_share:,.4f}"
        )
    for lot in report.removed:
        print(
            f"  - {lot.id}: {lot.shares:g} {lot.ticker} ({lot.purchase_date.isoformat()}) "
            f"@ ${lot.cost_basis_per_share:,.4f}"
        )

    if args.dry_run:
        print("\n(Dry run: portfolio.json was not modified.)")
        return 0

    config.lots = new_lots
    save_portfolio(config, config_path)
    print(f"\nSaved {len(config.lots)} total lot(s) to {config_path}.")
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

    # status
    p_status = subparsers.add_parser("status", help="Show read-only status of all lots and wash-sale windows")
    p_status.add_argument("--config", help="Path to portfolio.json")
    p_status.add_argument("--state", help="Path to state.json")
    p_status.add_argument("--date", help="Override evaluation date (YYYY-MM-DD)")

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
    p_harvest = subparsers.add_parser("harvest", help="Record a completed harvest, update lots, and log 30-day window")
    p_harvest.add_argument("lot_id", help="ID of the taxable lot harvested")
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
        if args.command == "log-activity":
            return _cmd_log_activity(args)
        if args.command == "harvest":
            return _cmd_harvest(args)
        if args.command == "import-csv":
            return _cmd_import_csv(args)
        parser.error(f"Unknown command: {args.command}")
        return 2
    except (ConfigError, NotifyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


def main() -> None:
    raise SystemExit(run_cli())


if __name__ == "__main__":
    main()
