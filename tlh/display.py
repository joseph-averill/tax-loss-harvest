"""Rich terminal rendering for TLH tables, wash-sale panels, import diffs, and dry-run alerts."""

from __future__ import annotations

import sys
from datetime import date

from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from tlh.importers import ActivityImportReport, SyncReport
from tlh.models import ActiveWashWindow, AggregateEvaluation, HoldingPeriod, LotEvaluation, LotStatus

_STATUS_STYLES: dict[LotStatus, str] = {
    LotStatus.ALERTABLE: "bold green",
    LotStatus.WASH_BLOCKED: "bold red",
    LotStatus.COOLDOWN: "yellow",
    LotStatus.BELOW_THRESHOLD: "dim",
    LotStatus.GAIN: "dim green",
    LotStatus.BLOCKER_ONLY: "cyan",
    LotStatus.PRICE_UNAVAILABLE: "magenta",
}


def _status_style(status: LotStatus, meets_threshold: bool = True) -> str:
    """Return the Rich style for a status badge, dimming below-threshold wash blocks."""
    if status == LotStatus.WASH_BLOCKED and not meets_threshold:
        return "dim red"
    return _STATUS_STYLES.get(status, "")

_WIDE_THRESHOLD = 115


def get_console(stderr: bool = False) -> Console:
    """Create a Rich Console that uses clean wide output in non-TTY/cron environments."""
    stream = sys.stderr if stderr else sys.stdout
    width = None if stream.isatty() else 160
    return Console(stderr=stderr, width=width)


def _pnl_style(ev: LotEvaluation) -> str:
    if ev.unrealized_pnl is None:
        return "dim"
    if ev.unrealized_pnl >= 0:
        return "green"
    if ev.status == LotStatus.ALERTABLE:
        return "bold red"
    return "red"


def _format_pnl_text(ev: LotEvaluation, multiline: bool = False) -> Text:
    if ev.unrealized_pnl is None:
        return Text("n/a", style="dim")
    sign = "+" if ev.unrealized_pnl >= 0 else "-"
    pct = (ev.unrealized_pnl / ev.lot.cost_basis_total) * 100.0
    sep = "\n" if multiline else " "
    label = f"{sign}${abs(ev.unrealized_pnl):,.2f}{sep}({pct:+.1f}%)"
    return Text(label, style=_pnl_style(ev))


def _format_details(ev: LotEvaluation) -> str:
    if ev.status == LotStatus.ALERTABLE:
        return f"Buy {ev.recommended_partner} (avoid {ev.lot.ticker} until {ev.quiet_period_end_date})"
    if ev.status == LotStatus.COOLDOWN:
        return f"Partner {ev.recommended_partner}; {ev.reason}"
    return ev.reason


def _format_term(ev: LotEvaluation) -> str:
    if ev.holding_period == HoldingPeriod.LONG_TERM:
        return "LT"
    if ev.holding_period == HoldingPeriod.SHORT_TERM:
        return "ST"
    return "-"


def render_lot_report(
    evaluations: list[LotEvaluation],
    as_of_date: date,
    show_all: bool = False,
    console: Console | None = None,
) -> None:
    """Render the evaluated portfolio lots as a responsive Rich table."""
    con = console or get_console()
    title = f"TLH Report ({as_of_date.isoformat()})"
    if not evaluations:
        con.print(Panel("No lots configured.", title=title, box=box.ROUNDED))
        return

    def _is_hidden_non_loss(ev: LotEvaluation) -> bool:
        return ev.status == LotStatus.GAIN or (
            ev.status == LotStatus.BELOW_THRESHOLD
            and ev.unrealized_pnl is not None
            and ev.unrealized_pnl >= 0.0
        )

    if show_all:
        visible = evaluations
        hidden_gains = 0
    else:
        visible = [ev for ev in evaluations if not _is_hidden_non_loss(ev)]
        hidden_gains = len(evaluations) - len(visible)

    if not visible:
        noun = "lot" if hidden_gains == 1 else "lots"
        con.print(
            Panel(
                Text(
                    f"No losing or actionable lots ({hidden_gains} gain {noun} hidden — pass --all to show).",
                    style="dim",
                ),
                title=title,
                box=box.ROUNDED,
            )
        )
        return

    if con.width >= _WIDE_THRESHOLD:
        table = Table(
            title=title,
            title_style="bold",
            box=box.ROUNDED,
            header_style="bold cyan",
            expand=False,
        )
        table.add_column("ID", style="bold", no_wrap=True)
        table.add_column("Acct", no_wrap=True)
        table.add_column("Ticker", style="bold", no_wrap=True)
        table.add_column("Shares", justify="right", no_wrap=True)
        table.add_column("Basis", justify="right", no_wrap=True)
        table.add_column("Price", justify="right", no_wrap=True)
        table.add_column("Unrealized P&L", justify="right", no_wrap=True)
        table.add_column("Term", justify="center", no_wrap=True)
        table.add_column("Status", no_wrap=True)
        table.add_column("Details", overflow="fold")

        for ev in visible:
            lot = ev.lot
            price_str = f"${ev.current_price:,.2f}" if ev.current_price is not None else "n/a"
            status_text = Text(ev.status.value, style=_status_style(ev.status, ev.meets_threshold))
            table.add_row(
                lot.id,
                lot.account,
                lot.ticker,
                f"{lot.shares:g}",
                f"${lot.cost_basis_per_share:,.2f}",
                price_str,
                _format_pnl_text(ev, multiline=False),
                _format_term(ev),
                status_text,
                _format_details(ev),
            )
    else:
        # Compact multi-line layout for narrow (~80-col) terminals so nothing is truncated
        table = Table(
            title=title,
            title_style="bold",
            box=box.ROUNDED,
            header_style="bold cyan",
            show_lines=True,
            expand=True,
        )
        table.add_column("Lot", no_wrap=True)
        table.add_column("Position", justify="right", no_wrap=True)
        table.add_column("P&L", justify="right", no_wrap=True)
        table.add_column("Status", no_wrap=True)
        table.add_column("Details", overflow="fold")

        for ev in visible:
            lot = ev.lot
            lot_cell = Text()
            lot_cell.append(f"{lot.ticker}", style="bold")
            lot_cell.append(f" ({_format_term(ev)})\n", style="dim")
            lot_cell.append(f"{lot.id} · {lot.account}", style="dim")

            price_str = f"${ev.current_price:,.2f}" if ev.current_price is not None else "n/a"
            pos_cell = f"{lot.shares:g} sh\n${lot.cost_basis_per_share:,.2f}→{price_str}"

            status_text = Text(ev.status.value, style=_status_style(ev.status, ev.meets_threshold))
            table.add_row(
                lot_cell,
                pos_cell,
                _format_pnl_text(ev, multiline=True),
                status_text,
                _format_details(ev),
            )

    con.print(table)

    alertable = [ev for ev in evaluations if ev.status == LotStatus.ALERTABLE]
    blocked = [ev for ev in evaluations if ev.status == LotStatus.WASH_BLOCKED]
    actionable_blocked = [ev for ev in blocked if ev.meets_threshold]
    cooldown = [ev for ev in evaluations if ev.status == LotStatus.COOLDOWN]

    summary = Text()
    summary.append("Summary: ", style="bold")
    summary.append(f"{len(alertable)} alertable", style="bold green" if alertable else "dim")
    if alertable:
        total_loss = sum(ev.loss_dollars for ev in alertable)
        summary.append(f" (-${total_loss:,.2f})", style="bold red")
    summary.append("  |  ", style="dim")
    blocked_style = "bold red" if actionable_blocked else ("dim red" if blocked else "dim")
    summary.append(f"{len(blocked)} wash-blocked", style=blocked_style)
    summary.append("  |  ", style="dim")
    summary.append(f"{len(cooldown)} cooldown", style="yellow" if cooldown else "dim")
    if hidden_gains > 0:
        noun = "lot" if hidden_gains == 1 else "lots"
        summary.append("  |  ", style="dim")
        summary.append(f"{hidden_gains} gain {noun} hidden (--all)", style="dim")
    con.print(summary)


def _format_lot_ids_preview(agg: AggregateEvaluation, max_show: int = 4) -> str:
    ids = [lot.id for lot in agg.lots]
    if len(ids) <= max_show:
        return ", ".join(ids)
    return f"{', '.join(ids[:max_show])}, +{len(ids) - max_show} more"


def render_aggregate_report(
    aggregates: list[AggregateEvaluation],
    console: Console | None = None,
) -> None:
    """Render aggregated small-lot losing bundles grouped by (account, ticker)."""
    if not aggregates:
        return

    con = console or get_console()
    table = Table(
        box=box.SIMPLE,
        show_header=True,
        header_style="bold cyan",
        pad_edge=False,
    )
    table.add_column("Account", no_wrap=True)
    table.add_column("Ticker", style="bold", no_wrap=True)
    table.add_column("Lots", no_wrap=True)
    table.add_column("Shares", justify="right", no_wrap=True)
    table.add_column("Combined Loss", justify="right", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("Details", overflow="fold")

    for agg in aggregates:
        loss_style = "bold red" if agg.status == LotStatus.ALERTABLE else "red"
        loss_text = Text(f"-${agg.loss_dollars:,.2f} (-{agg.loss_percent:.1f}%)", style=loss_style)
        status_text = Text(agg.status.value, style=_status_style(agg.status, agg.meets_threshold))

        if agg.status == LotStatus.ALERTABLE:
            lot_noun = "lot" if len(agg.lots) == 1 else "lots"
            detail = (
                f"Buy {agg.recommended_partner} "
                f"(sell {len(agg.lots)} {lot_noun}: {_format_lot_ids_preview(agg)}; "
                f"avoid {agg.ticker} until {agg.quiet_period_end_date})"
            )
        elif agg.status == LotStatus.COOLDOWN:
            detail = f"Partner {agg.recommended_partner}; {agg.reason}"
        else:
            detail = f"{agg.reason} ({_format_lot_ids_preview(agg)})"

        table.add_row(
            agg.account,
            agg.ticker,
            str(len(agg.lots)),
            f"{agg.total_shares:g}",
            loss_text,
            status_text,
            detail,
        )

    has_actionable = any(agg.status == LotStatus.ALERTABLE for agg in aggregates)
    border = "green" if has_actionable else "cyan"
    con.print(
        Panel(
            table,
            title="Aggregated Losing Positions (Account + Ticker)",
            title_align="left",
            border_style=border,
            box=box.ROUNDED,
        )
    )


def render_active_wash_windows(
    windows: list[ActiveWashWindow],
    console: Console | None = None,
) -> None:
    """Render active ±30-day wash-sale windows inside a styled Rich panel."""
    con = console or get_console()
    title = "Active 30-day wash-sale windows:"
    if not windows:
        con.print(Panel(Text("None", style="dim"), title=title, title_align="left", box=box.ROUNDED))
        return

    table = Table(box=box.SIMPLE, show_header=True, header_style="bold yellow", pad_edge=False)
    table.add_column("Source", style="yellow", no_wrap=True)
    table.add_column("Ticker", style="bold", no_wrap=True)
    table.add_column("Account", no_wrap=True)
    table.add_column("Date", no_wrap=True)
    table.add_column("Safe On", style="green", no_wrap=True)
    table.add_column("Rule", overflow="fold")

    for w in windows:
        table.add_row(
            w.source,
            w.ticker,
            w.account,
            w.event_date.isoformat(),
            w.safe_on_date.isoformat(),
            w.detail,
        )

    con.print(Panel(table, title=title, title_align="left", border_style="yellow", box=box.ROUNDED))


def render_dry_run_notification(
    targets: list[str],
    title: str,
    body: str,
    console: Console | None = None,
) -> None:
    """Render a dry-run push notification preview in a styled panel."""
    con = console or get_console()
    content = Text()
    content.append("Targets: ", style="bold")
    content.append(", ".join(targets) + "\n", style="cyan")
    content.append("Title:   ", style="bold")
    content.append(title + "\n\n", style="bold white")
    content.append(body)

    con.print(
        Panel(
            content,
            title="DRY RUN: Push notification (not sent)",
            title_align="left",
            border_style="yellow",
            box=box.ROUNDED,
        )
    )


def render_import_report(
    report: SyncReport,
    mode: str,
    account: str,
    dry_run: bool,
    console: Console | None = None,
) -> None:
    """Render a brokerage CSV import summary and lot diff."""
    con = console or get_console()
    header = (
        f"CSV Import ({report.detected_format.value}, mode={mode}, "
        f"scope={report.effective_scope.value}, account={account})"
    )

    body = Text()
    body.append(f"Added:     {len(report.added)}\n", style="bold green" if report.added else "dim")
    body.append(f"Unchanged: {len(report.kept)}\n", style="cyan" if report.kept else "dim")
    body.append(f"Removed:   {len(report.removed)}", style="bold red" if report.removed else "dim")

    if report.skipped_non_lot_rows:
        body.append(f"\nSkipped non-lot/summary rows: {report.skipped_non_lot_rows}", style="dim")
    if report.skipped_unconfigured_tickers:
        summary = ", ".join(
            f"{t} ({count})" for t, count in sorted(report.skipped_unconfigured_tickers.items())
        )
        body.append(f"\nSkipped unconfigured tickers: {summary}", style="yellow")

    if report.added or report.removed:
        body.append("\n")
        for lot in report.added:
            body.append(
                f"\n+ {lot.id}: {lot.shares:g} {lot.ticker} ({lot.purchase_date.isoformat()}) "
                f"@ ${lot.cost_basis_per_share:,.4f}",
                style="green",
            )
        for lot in report.removed:
            body.append(
                f"\n- {lot.id}: {lot.shares:g} {lot.ticker} ({lot.purchase_date.isoformat()}) "
                f"@ ${lot.cost_basis_per_share:,.4f}",
                style="red",
            )

    border = "yellow" if dry_run else "green"
    con.print(Panel(body, title=header, title_align="left", border_style=border, box=box.ROUNDED))


def render_activity_import_report(
    report: ActivityImportReport,
    mode: str,
    account: str,
    dry_run: bool,
    console: Console | None = None,
) -> None:
    """Render a brokerage transaction history CSV import summary for activity_log."""
    con = console or get_console()
    header = (
        f"Activity CSV Import ({report.detected_format.value}, mode={mode}, account={account})"
    )

    body = Text()
    body.append(f"Added:      {len(report.added)}\n", style="bold green" if report.added else "dim")
    body.append(f"Duplicates: {report.duplicates}\n", style="cyan" if report.duplicates else "dim")
    body.append(f"Removed:    {len(report.removed)}", style="bold red" if report.removed else "dim")

    if report.skipped_non_buy_rows:
        body.append(f"\nSkipped non-buy rows: {report.skipped_non_buy_rows}", style="dim")
    if report.filtered_older_rows:
        body.append(f"\nFiltered older rows (--days): {report.filtered_older_rows}", style="dim")
    if report.skipped_unconfigured_tickers:
        summary = ", ".join(
            f"{t} ({count})" for t, count in sorted(report.skipped_unconfigured_tickers.items())
        )
        body.append(f"\nSkipped unconfigured tickers: {summary}", style="yellow")

    if report.added or report.removed:
        body.append("\n")
        for entry in sorted(report.added, key=lambda e: (e.date, e.ticker)):
            body.append(
                f"\n+ {entry.date.isoformat()}  {entry.ticker}  ({entry.account}, {entry.group})",
                style="green",
            )
        for entry in sorted(report.removed, key=lambda e: (e.date, e.ticker)):
            body.append(
                f"\n- {entry.date.isoformat()}  {entry.ticker}  ({entry.account}, {entry.group})",
                style="red",
            )

    border = "yellow" if dry_run else "green"
    con.print(Panel(body, title=header, title_align="left", border_style=border, box=box.ROUNDED))
