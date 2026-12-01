"""Pure domain functions for P&L, wash-sale windows, partner selection, and cooldowns."""

from __future__ import annotations

from datetime import date, timedelta

from tlh.models import (
    ActiveWashWindow,
    ActivityEntry,
    ActivityType,
    AggregateEvaluation,
    AlertRecord,
    HoldingPeriod,
    LotEvaluation,
    LotStatus,
    PortfolioConfig,
    State,
    TaxLot,
    ThresholdMode,
    Thresholds,
    TickerGroup,
    WashSaleWarning,
)

WASH_SALE_DAYS = 30
LONG_TERM_HOLDING_DAYS = 365


def calculate_pnl(lot: TaxLot, current_price: float) -> tuple[float, float, float, float]:
    """Return (market_value, unrealized_pnl, loss_dollars, loss_percent)."""
    cost_basis = lot.cost_basis_total
    market_value = lot.shares * current_price
    unrealized_pnl = market_value - cost_basis
    loss_dollars = max(0.0, -unrealized_pnl)
    loss_percent = (loss_dollars / cost_basis) * 100.0 if cost_basis > 0 else 0.0
    return market_value, unrealized_pnl, loss_dollars, loss_percent


def classify_holding_period(purchase_date: date, as_of_date: date) -> HoldingPeriod:
    """Return LONG_TERM if held strictly more than 365 days, otherwise SHORT_TERM."""
    days_held = (as_of_date - purchase_date).days
    if days_held > LONG_TERM_HOLDING_DAYS:
        return HoldingPeriod.LONG_TERM
    return HoldingPeriod.SHORT_TERM


def meets_loss_threshold(
    loss_dollars: float,
    loss_percent: float,
    thresholds: Thresholds,
) -> bool:
    """Check whether unrealized loss meets the configured thresholds."""
    if loss_dollars <= 0.0:
        return False
    dollars_ok = loss_dollars >= thresholds.min_loss_dollars
    percent_ok = loss_percent >= thresholds.min_loss_percent
    if thresholds.threshold_mode == ThresholdMode.BOTH:
        return dollars_ok and percent_ok
    return dollars_ok or percent_ok


def resolve_identical_set(ticker: str, group: TickerGroup) -> set[str]:
    """Return the set of tickers substantially identical to `ticker` within `group`."""
    upper = ticker.upper()
    if upper in group.identical:
        return set(group.identical)
    return {upper}


def resolve_identical_and_partners(
    ticker: str,
    group: TickerGroup,
) -> tuple[set[str], list[str]]:
    """Resolve identical tickers and ordered replacement candidates for `ticker`.

    - If `ticker` is in `group.identical`, candidates are `group.partners`.
    - If `ticker` is in `group.partners` (e.g., after a prior harvest), candidates are
      the other partners in `group.partners` followed by the primary ticker in
      `group.identical` (supporting multi-hop cycling).
    """
    upper = ticker.upper()
    if upper in group.identical:
        identical_set = set(group.identical)
        candidates = [t for t in group.partners if t not in identical_set]
        return identical_set, candidates

    identical_set = {upper}
    candidates = [t for t in group.partners if t != upper]
    if group.identical:
        primary = group.identical[0]
        if primary != upper and primary not in candidates:
            candidates.append(primary)
    return identical_set, candidates


def check_purchase_wash_sale(
    lot: TaxLot,
    identical_tickers: set[str],
    all_lots: list[TaxLot],
    activity_log: list[ActivityEntry],
    as_of_date: date,
) -> tuple[bool, date | None, str]:
    """Check whether selling `lot` on `as_of_date` is blocked by an identical buy/DRIP within ±30 days.

    Selling the entire `lot` itself within 30 days of purchasing `lot` is not a wash sale
    with itself, so `lot.id` is excluded from lot blockers. Any *other* lot in any account
    or any `buy_or_drip` activity entry within ±30 calendar days blocks the harvest.
    """
    blockers: list[tuple[date, str]] = []

    for other in all_lots:
        if other.id == lot.id:
            continue
        if other.ticker.upper() not in identical_tickers:
            continue
        if abs((as_of_date - other.purchase_date).days) <= WASH_SALE_DAYS:
            blockers.append(
                (
                    other.purchase_date,
                    f"lot {other.id} ({other.ticker}, {other.account}) bought {other.purchase_date.isoformat()}",
                )
            )

    for entry in activity_log:
        if entry.type != ActivityType.BUY_OR_DRIP:
            continue
        if entry.ticker.upper() not in identical_tickers:
            continue
        if abs((as_of_date - entry.date).days) <= WASH_SALE_DAYS:
            blockers.append(
                (
                    entry.date,
                    f"buy/DRIP of {entry.ticker} ({entry.account}) on {entry.date.isoformat()}",
                )
            )

    if not blockers:
        return False, None, ""

    latest_date, latest_desc = max(blockers, key=lambda item: item[0])
    safe_on = latest_date + timedelta(days=WASH_SALE_DAYS + 1)
    return True, safe_on, f"Blocked by {latest_desc}; safe on {safe_on.isoformat()}"


def select_safe_partner(
    candidate_partners: list[str],
    group: TickerGroup,
    activity_log: list[ActivityEntry],
    as_of_date: date,
) -> tuple[str | None, date | None, str]:
    """Select the first candidate partner not blocked by a loss sale within ±30 days."""
    if not candidate_partners:
        return None, None, "No replacement partners configured in group"

    partner_safe_dates: list[date] = []

    for partner in candidate_partners:
        partner_identicals = resolve_identical_set(partner, group)
        blocking_sales = [
            entry.date
            for entry in activity_log
            if entry.type == ActivityType.LOSS_SALE
            and entry.ticker.upper() in partner_identicals
            and abs((as_of_date - entry.date).days) <= WASH_SALE_DAYS
        ]
        if not blocking_sales:
            return partner, None, ""
        partner_safe_dates.append(max(blocking_sales) + timedelta(days=WASH_SALE_DAYS + 1))

    earliest_safe = min(partner_safe_dates)
    return (
        None,
        earliest_safe,
        f"All replacement partners blocked by recent loss sales; earliest safe on {earliest_safe.isoformat()}",
    )


def check_cooldown(
    lot_id: str,
    loss_percent: float,
    state: State,
    thresholds: Thresholds,
    as_of_date: date,
) -> tuple[bool, date | None, str]:
    """Determine whether an eligible lot should alert or is suppressed by cooldown."""
    record = state.alerts.get(lot_id)
    if record is None:
        return True, None, "Meets loss threshold and wash-sale checks"

    additional_drop = loss_percent - record.last_alert_loss_percent
    if additional_drop >= thresholds.re_alert_additional_drop_percent:
        return (
            True,
            None,
            f"Re-alert: loss deepened by +{additional_drop:.1f}% since {record.last_alert_date.isoformat()}",
        )

    days_since = (as_of_date - record.last_alert_date).days
    if days_since >= thresholds.alert_cooldown_days:
        return (
            True,
            None,
            f"Cooldown elapsed ({days_since}d >= {thresholds.alert_cooldown_days}d)",
        )

    cooldown_until = record.last_alert_date + timedelta(days=thresholds.alert_cooldown_days)
    return (
        False,
        cooldown_until,
        f"Alerted {record.last_alert_date.isoformat()} at -{record.last_alert_loss_percent:.1f}%; "
        f"cooldown until {cooldown_until.isoformat()}",
    )


def evaluate_lot(
    lot: TaxLot,
    config: PortfolioConfig,
    prices: dict[str, float],
    state: State,
    as_of_date: date,
) -> LotEvaluation:
    """Evaluate a single tax lot against prices, thresholds, wash-sale rules, and cooldown."""
    price = prices.get(lot.ticker.upper())
    market_value: float | None = None
    unrealized_pnl: float | None = None
    loss_dollars = 0.0
    loss_percent = 0.0
    holding_period = classify_holding_period(lot.purchase_date, as_of_date)

    if price is not None:
        market_value, unrealized_pnl, loss_dollars, loss_percent = calculate_pnl(lot, price)

    if not config.is_taxable_account(lot.account):
        acct_type = config.get_account_type(lot.account).value
        return LotEvaluation(
            lot=lot,
            status=LotStatus.BLOCKER_ONLY,
            current_price=price,
            market_value=market_value,
            unrealized_pnl=unrealized_pnl,
            loss_dollars=loss_dollars,
            loss_percent=loss_percent,
            holding_period=holding_period,
            reason=f"Non-taxable account ({lot.account}, {acct_type}); tracked for wash-sale blocking only",
        )

    if price is None:
        return LotEvaluation(
            lot=lot,
            status=LotStatus.PRICE_UNAVAILABLE,
            holding_period=holding_period,
            reason=f"No closing price available for {lot.ticker}",
        )

    if not meets_loss_threshold(loss_dollars, loss_percent, config.thresholds):
        return LotEvaluation(
            lot=lot,
            status=LotStatus.BELOW_THRESHOLD,
            current_price=price,
            market_value=market_value,
            unrealized_pnl=unrealized_pnl,
            loss_dollars=loss_dollars,
            loss_percent=loss_percent,
            holding_period=holding_period,
            reason="Below configured loss threshold",
        )

    group = config.groups[lot.group]
    identical_tickers, candidate_partners = resolve_identical_and_partners(lot.ticker, group)

    is_blocked, safe_on, block_reason = check_purchase_wash_sale(
        lot=lot,
        identical_tickers=identical_tickers,
        all_lots=config.lots,
        activity_log=config.activity_log,
        as_of_date=as_of_date,
    )
    if is_blocked:
        return LotEvaluation(
            lot=lot,
            status=LotStatus.WASH_BLOCKED,
            current_price=price,
            market_value=market_value,
            unrealized_pnl=unrealized_pnl,
            loss_dollars=loss_dollars,
            loss_percent=loss_percent,
            holding_period=holding_period,
            reason=block_reason,
            safe_on_date=safe_on,
        )

    partner, partner_safe_on, partner_reason = select_safe_partner(
        candidate_partners=candidate_partners,
        group=group,
        activity_log=config.activity_log,
        as_of_date=as_of_date,
    )
    if partner is None:
        return LotEvaluation(
            lot=lot,
            status=LotStatus.WASH_BLOCKED,
            current_price=price,
            market_value=market_value,
            unrealized_pnl=unrealized_pnl,
            loss_dollars=loss_dollars,
            loss_percent=loss_percent,
            holding_period=holding_period,
            reason=partner_reason,
            safe_on_date=partner_safe_on,
        )

    should_alert, cooldown_until, cooldown_reason = check_cooldown(
        lot_id=lot.id,
        loss_percent=loss_percent,
        state=state,
        thresholds=config.thresholds,
        as_of_date=as_of_date,
    )
    if not should_alert:
        return LotEvaluation(
            lot=lot,
            status=LotStatus.COOLDOWN,
            current_price=price,
            market_value=market_value,
            unrealized_pnl=unrealized_pnl,
            loss_dollars=loss_dollars,
            loss_percent=loss_percent,
            holding_period=holding_period,
            recommended_partner=partner,
            reason=cooldown_reason,
            cooldown_until_date=cooldown_until,
        )

    return LotEvaluation(
        lot=lot,
        status=LotStatus.ALERTABLE,
        current_price=price,
        market_value=market_value,
        unrealized_pnl=unrealized_pnl,
        loss_dollars=loss_dollars,
        loss_percent=loss_percent,
        holding_period=holding_period,
        recommended_partner=partner,
        reason=cooldown_reason,
        quiet_period_end_date=as_of_date + timedelta(days=WASH_SALE_DAYS + 1),
    )


def evaluate_portfolio(
    config: PortfolioConfig,
    prices: dict[str, float],
    state: State,
    as_of_date: date,
) -> list[LotEvaluation]:
    """Evaluate all lots in `config`."""
    normalized_prices = {ticker.upper(): price for ticker, price in prices.items()}
    return [
        evaluate_lot(lot, config, normalized_prices, state, as_of_date)
        for lot in config.lots
    ]


def aggregate_key(account: str, ticker: str) -> str:
    """Stable state key for an aggregated (account, ticker) lot bundle."""
    return f"agg:{account.strip()}:{ticker.strip().upper()}"


def _select_aggregate_subset(
    losing_evals: list[LotEvaluation],
    thresholds: Thresholds,
) -> tuple[list[LotEvaluation], float, float, float, float, float]:
    """Choose the best subset of small losing lots for aggregation.

    Tries all losing lots first; if `threshold_mode == BOTH` and tiny-% losing lots
    dilute the combined percentage below `min_loss_percent`, tries the largest prefix
    sorted by descending `loss_percent` whose combined loss % meets `min_loss_percent`.
    """

    def _summarize(items: list[LotEvaluation]) -> tuple[float, float, float, float, float]:
        shares = sum(ev.lot.shares for ev in items)
        basis = sum(ev.lot.cost_basis_total for ev in items)
        mv = sum(ev.market_value or 0.0 for ev in items)
        loss_d = sum(ev.loss_dollars for ev in items)
        loss_p = (loss_d / basis) * 100.0 if basis > 0 else 0.0
        return shares, basis, mv, loss_d, loss_p

    all_stats = _summarize(losing_evals)
    if meets_loss_threshold(all_stats[3], all_stats[4], thresholds):
        return losing_evals, *all_stats

    if thresholds.threshold_mode == ThresholdMode.BOTH:
        ordered = sorted(losing_evals, key=lambda ev: ev.loss_percent, reverse=True)
        best_prefix: list[LotEvaluation] = []
        best_stats: tuple[float, float, float, float, float] | None = None
        for idx in range(2, len(ordered) + 1):
            prefix = ordered[:idx]
            stats = _summarize(prefix)
            if meets_loss_threshold(stats[3], stats[4], thresholds):
                best_prefix = prefix
                best_stats = stats
        if best_prefix and best_stats is not None:
            return best_prefix, *best_stats

    return losing_evals, *all_stats


def _check_aggregate_wash_sale(
    identical_tickers: set[str],
    all_lots: list[TaxLot],
    activity_log: list[ActivityEntry],
    as_of_date: date,
) -> tuple[bool, date | None, str]:
    """Conservative wash-sale check for multi-lot aggregate harvests.

    Blocks if ANY lot (across any account, including lots in the bundle) or any
    `buy_or_drip` entry for an identical ticker occurred within ±30 calendar days,
    preventing Form 1099-B wash-sale adjustments between bundled lots.
    """
    blockers: list[tuple[date, str]] = []

    for lot in all_lots:
        if lot.ticker.upper() not in identical_tickers:
            continue
        if abs((as_of_date - lot.purchase_date).days) <= WASH_SALE_DAYS:
            blockers.append(
                (
                    lot.purchase_date,
                    f"lot {lot.id} ({lot.ticker}, {lot.account}) bought {lot.purchase_date.isoformat()}",
                )
            )

    for entry in activity_log:
        if entry.type != ActivityType.BUY_OR_DRIP:
            continue
        if entry.ticker.upper() not in identical_tickers:
            continue
        if abs((as_of_date - entry.date).days) <= WASH_SALE_DAYS:
            blockers.append(
                (
                    entry.date,
                    f"buy/DRIP of {entry.ticker} ({entry.account}) on {entry.date.isoformat()}",
                )
            )

    if not blockers:
        return False, None, ""

    latest_date, latest_desc = max(blockers, key=lambda item: item[0])
    safe_on = latest_date + timedelta(days=WASH_SALE_DAYS + 1)
    return True, safe_on, f"Blocked by {latest_desc}; safe on {safe_on.isoformat()}"


def evaluate_aggregates(
    config: PortfolioConfig,
    evaluations: list[LotEvaluation],
    state: State,
    as_of_date: date,
) -> list[AggregateEvaluation]:
    """Aggregate small `BELOW_THRESHOLD` losing lots per (account, ticker).

    Only considers taxable lots that are at an unrealized loss (`loss_dollars > 0`)
    and did not already individually cross thresholds, preventing double-counting.
    Returns an `AggregateEvaluation` for every (account, ticker) with 2+ such lots
    whose combined loss meets configured thresholds (or that is below threshold if
    tracking state recovery).
    """
    if not config.thresholds.aggregate_lots:
        return []

    grouped: dict[tuple[str, str], list[LotEvaluation]] = {}
    for ev in evaluations:
        if not config.is_taxable_account(ev.lot.account):
            continue
        if ev.status != LotStatus.BELOW_THRESHOLD:
            continue
        if ev.current_price is None or ev.loss_dollars <= 0.0:
            continue
        key_tuple = (ev.lot.account, ev.lot.ticker.upper())
        grouped.setdefault(key_tuple, []).append(ev)

    results: list[AggregateEvaluation] = []
    for (account, ticker), losing_evals in sorted(grouped.items()):
        if len(losing_evals) < 2:
            continue

        selected, total_shares, total_basis, total_mv, loss_dollars, loss_percent = (
            _select_aggregate_subset(losing_evals, config.thresholds)
        )
        first_lot = selected[0].lot
        current_price = selected[0].current_price
        assert current_price is not None
        agg_key = aggregate_key(account, ticker)
        lots_tuple = tuple(ev.lot for ev in selected)

        if not meets_loss_threshold(loss_dollars, loss_percent, config.thresholds):
            results.append(
                AggregateEvaluation(
                    key=agg_key,
                    account=account,
                    ticker=ticker,
                    group=first_lot.group,
                    lots=lots_tuple,
                    status=LotStatus.BELOW_THRESHOLD,
                    current_price=current_price,
                    total_shares=total_shares,
                    total_cost_basis=total_basis,
                    total_market_value=total_mv,
                    loss_dollars=loss_dollars,
                    loss_percent=loss_percent,
                    reason="Combined losing lots below configured threshold",
                )
            )
            continue

        group = config.groups[first_lot.group]
        identical_tickers, candidate_partners = resolve_identical_and_partners(ticker, group)

        is_blocked, safe_on, block_reason = _check_aggregate_wash_sale(
            identical_tickers=identical_tickers,
            all_lots=config.lots,
            activity_log=config.activity_log,
            as_of_date=as_of_date,
        )
        if is_blocked:
            results.append(
                AggregateEvaluation(
                    key=agg_key,
                    account=account,
                    ticker=ticker,
                    group=first_lot.group,
                    lots=lots_tuple,
                    status=LotStatus.WASH_BLOCKED,
                    current_price=current_price,
                    total_shares=total_shares,
                    total_cost_basis=total_basis,
                    total_market_value=total_mv,
                    loss_dollars=loss_dollars,
                    loss_percent=loss_percent,
                    reason=block_reason,
                    safe_on_date=safe_on,
                )
            )
            continue

        partner, partner_safe_on, partner_reason = select_safe_partner(
            candidate_partners=candidate_partners,
            group=group,
            activity_log=config.activity_log,
            as_of_date=as_of_date,
        )
        if partner is None:
            results.append(
                AggregateEvaluation(
                    key=agg_key,
                    account=account,
                    ticker=ticker,
                    group=first_lot.group,
                    lots=lots_tuple,
                    status=LotStatus.WASH_BLOCKED,
                    current_price=current_price,
                    total_shares=total_shares,
                    total_cost_basis=total_basis,
                    total_market_value=total_mv,
                    loss_dollars=loss_dollars,
                    loss_percent=loss_percent,
                    reason=partner_reason,
                    safe_on_date=partner_safe_on,
                )
            )
            continue

        should_alert, cooldown_until, cooldown_reason = check_cooldown(
            lot_id=agg_key,
            loss_percent=loss_percent,
            state=state,
            thresholds=config.thresholds,
            as_of_date=as_of_date,
        )
        if not should_alert:
            results.append(
                AggregateEvaluation(
                    key=agg_key,
                    account=account,
                    ticker=ticker,
                    group=first_lot.group,
                    lots=lots_tuple,
                    status=LotStatus.COOLDOWN,
                    current_price=current_price,
                    total_shares=total_shares,
                    total_cost_basis=total_basis,
                    total_market_value=total_mv,
                    loss_dollars=loss_dollars,
                    loss_percent=loss_percent,
                    recommended_partner=partner,
                    reason=cooldown_reason,
                    cooldown_until_date=cooldown_until,
                )
            )
            continue

        results.append(
            AggregateEvaluation(
                key=agg_key,
                account=account,
                ticker=ticker,
                group=first_lot.group,
                lots=lots_tuple,
                status=LotStatus.ALERTABLE,
                current_price=current_price,
                total_shares=total_shares,
                total_cost_basis=total_basis,
                total_market_value=total_mv,
                loss_dollars=loss_dollars,
                loss_percent=loss_percent,
                recommended_partner=partner,
                reason=cooldown_reason,
                quiet_period_end_date=as_of_date + timedelta(days=WASH_SALE_DAYS + 1),
            )
        )

    return results


def get_active_wash_sale_warnings(
    config: PortfolioConfig,
    evaluations: list[LotEvaluation],
    as_of_date: date,
    aggregates: list[AggregateEvaluation] | None = None,
) -> list[WashSaleWarning]:
    """Return active 30-day wash-sale warnings that notifications should keep surfacing.

    Includes:
    1. Post-harvest `loss_sale` windows (0..30 days after a loss sale) warning not to
       repurchase the sold ticker or any substantially identical security in any account.
    2. Threshold-meeting taxable lots (or aggregated lot bundles) currently `WASH_BLOCKED`.
    """
    warnings: list[WashSaleWarning] = []
    seen_keys: set[str] = set()

    for entry in config.activity_log:
        if entry.type != ActivityType.LOSS_SALE:
            continue
        days_since = (as_of_date - entry.date).days
        if not (0 <= days_since <= WASH_SALE_DAYS):
            continue

        group = config.groups.get(entry.group)
        identicals = (
            tuple(sorted(resolve_identical_set(entry.ticker, group)))
            if group is not None
            else (entry.ticker.upper(),)
        )
        safe_on = entry.date + timedelta(days=WASH_SALE_DAYS + 1)
        days_remaining = (safe_on - as_of_date).days
        key = f"loss_sale:{entry.ticker.upper()}:{entry.date.isoformat()}"
        if key in seen_keys:
            continue
        seen_keys.add(key)

        avoid_list = ", ".join(identicals)
        day_noun = "day" if days_remaining == 1 else "days"
        warnings.append(
            WashSaleWarning(
                key=key,
                kind="loss_sale",
                ticker=entry.ticker.upper(),
                identical_tickers=identicals,
                account=entry.account,
                event_date=entry.date,
                safe_on_date=safe_on,
                days_remaining=days_remaining,
                message=(
                    f"Do NOT buy {avoid_list} in ANY account until {safe_on.isoformat()} "
                    f"({days_remaining} {day_noun} remaining; {entry.ticker.upper()} sold at a loss on {entry.date.isoformat()})"
                ),
            )
        )

    for ev in evaluations:
        if ev.status != LotStatus.WASH_BLOCKED or ev.safe_on_date is None:
            continue
        days_remaining = (ev.safe_on_date - as_of_date).days
        if days_remaining <= 0:
            continue
        group = config.groups.get(ev.lot.group)
        identicals = (
            tuple(sorted(resolve_identical_set(ev.lot.ticker, group)))
            if group is not None
            else (ev.lot.ticker.upper(),)
        )
        key = f"wash_blocked:{ev.lot.id}:{ev.safe_on_date.isoformat()}"
        if key in seen_keys:
            continue
        seen_keys.add(key)

        day_noun = "day" if days_remaining == 1 else "days"
        warnings.append(
            WashSaleWarning(
                key=key,
                kind="wash_blocked_lot",
                ticker=ev.lot.ticker.upper(),
                identical_tickers=identicals,
                account=ev.lot.account,
                event_date=as_of_date,
                safe_on_date=ev.safe_on_date,
                days_remaining=days_remaining,
                message=(
                    f"{ev.lot.ticker} ({ev.lot.id}) down -${ev.loss_dollars:,.2f} (-{ev.loss_percent:.1f}%) "
                    f"but WASH-BLOCKED for {days_remaining} more {day_noun}: {ev.reason}"
                ),
            )
        )

    for agg in aggregates or []:
        if agg.status != LotStatus.WASH_BLOCKED or agg.safe_on_date is None:
            continue
        days_remaining = (agg.safe_on_date - as_of_date).days
        if days_remaining <= 0:
            continue
        group = config.groups.get(agg.group)
        identicals = (
            tuple(sorted(resolve_identical_set(agg.ticker, group)))
            if group is not None
            else (agg.ticker.upper(),)
        )
        key = f"wash_blocked:{agg.key}:{agg.safe_on_date.isoformat()}"
        if key in seen_keys:
            continue
        seen_keys.add(key)

        day_noun = "day" if days_remaining == 1 else "days"
        warnings.append(
            WashSaleWarning(
                key=key,
                kind="wash_blocked_aggregate",
                ticker=agg.ticker.upper(),
                identical_tickers=identicals,
                account=agg.account,
                event_date=as_of_date,
                safe_on_date=agg.safe_on_date,
                days_remaining=days_remaining,
                message=(
                    f"{agg.ticker} ({agg.account}, {len(agg.lots)} lots combined) down "
                    f"-${agg.loss_dollars:,.2f} (-{agg.loss_percent:.1f}%) "
                    f"but WASH-BLOCKED for {days_remaining} more {day_noun}: {agg.reason}"
                ),
            )
        )

    warnings.sort(key=lambda w: (w.safe_on_date, w.kind, w.ticker))
    return warnings


def filter_due_wash_sale_warnings(
    warnings: list[WashSaleWarning],
    state: State,
    thresholds: Thresholds,
    as_of_date: date,
) -> list[WashSaleWarning]:
    """Return wash-sale warnings due for notification based on `wash_sale_reminder_days`."""
    if thresholds.wash_sale_reminder_days <= 0:
        return []
    due: list[WashSaleWarning] = []
    for warning in warnings:
        last_reminded = state.wash_sale_reminders.get(warning.key)
        if last_reminded is None:
            due.append(warning)
        elif (as_of_date - last_reminded).days >= thresholds.wash_sale_reminder_days:
            due.append(warning)
    return due


def apply_state_updates(
    state: State,
    evaluations: list[LotEvaluation],
    as_of_date: date,
    reminded_warnings: list[WashSaleWarning] | None = None,
    active_warnings: list[WashSaleWarning] | None = None,
    aggregates: list[AggregateEvaluation] | None = None,
) -> State:
    """Return updated State reflecting sent alerts, recovered lots, aggregates, and wash-sale reminders."""
    next_alerts = dict(state.alerts)
    current_lot_ids = {ev.lot.id for ev in evaluations}
    for existing_key in list(next_alerts):
        if not existing_key.startswith("agg:") and existing_key not in current_lot_ids:
            next_alerts.pop(existing_key, None)

    for ev in evaluations:
        if ev.status == LotStatus.ALERTABLE and ev.current_price is not None:
            next_alerts[ev.lot.id] = AlertRecord(
                last_alert_date=as_of_date,
                last_alert_loss_percent=round(ev.loss_percent, 4),
                last_alert_price=round(ev.current_price, 4),
            )
        elif ev.status == LotStatus.BELOW_THRESHOLD:
            # Recovery reset: allow immediate alert if the lot later drops again.
            next_alerts.pop(ev.lot.id, None)

    if aggregates is not None:
        current_agg_keys = {agg.key for agg in aggregates}
        # Remove stale aggregate alert keys that no longer have 2+ losing lots
        for existing_key in list(next_alerts):
            if existing_key.startswith("agg:") and existing_key not in current_agg_keys:
                next_alerts.pop(existing_key, None)

        for agg in aggregates:
            if agg.status == LotStatus.ALERTABLE:
                next_alerts[agg.key] = AlertRecord(
                    last_alert_date=as_of_date,
                    last_alert_loss_percent=round(agg.loss_percent, 4),
                    last_alert_price=round(agg.current_price, 4),
                )
            elif agg.status == LotStatus.BELOW_THRESHOLD:
                next_alerts.pop(agg.key, None)

    if active_warnings is not None:
        active_keys = {w.key for w in active_warnings}
        next_reminders = {
            key: dt for key, dt in state.wash_sale_reminders.items() if key in active_keys
        }
    else:
        next_reminders = dict(state.wash_sale_reminders)

    if reminded_warnings:
        for warning in reminded_warnings:
            next_reminders[warning.key] = as_of_date

    return State(
        last_run_date=as_of_date,
        alerts=next_alerts,
        wash_sale_reminders=next_reminders,
    )


def get_active_wash_windows(
    config: PortfolioConfig,
    as_of_date: date,
) -> list[ActiveWashWindow]:
    """Return active ±30-day wash-sale windows from activity_log and recent lots."""
    windows: list[ActiveWashWindow] = []

    for entry in config.activity_log:
        if abs((as_of_date - entry.date).days) <= WASH_SALE_DAYS:
            safe_on = entry.date + timedelta(days=WASH_SALE_DAYS + 1)
            if entry.type == ActivityType.LOSS_SALE:
                detail = f"Avoid buying {entry.ticker} (or identicals) until {safe_on.isoformat()}"
            else:
                detail = f"Blocks harvesting {entry.ticker} (or identicals) until {safe_on.isoformat()}"
            windows.append(
                ActiveWashWindow(
                    source=entry.type.value,
                    ticker=entry.ticker,
                    group=entry.group,
                    account=entry.account,
                    event_date=entry.date,
                    safe_on_date=safe_on,
                    detail=detail,
                )
            )

    for lot in config.lots:
        if abs((as_of_date - lot.purchase_date).days) <= WASH_SALE_DAYS:
            safe_on = lot.purchase_date + timedelta(days=WASH_SALE_DAYS + 1)
            windows.append(
                ActiveWashWindow(
                    source=f"lot:{lot.id}",
                    ticker=lot.ticker,
                    group=lot.group,
                    account=lot.account,
                    event_date=lot.purchase_date,
                    safe_on_date=safe_on,
                    detail=f"Blocks harvesting other {lot.ticker} lots until {safe_on.isoformat()}",
                )
            )

    windows.sort(key=lambda w: (w.safe_on_date, w.ticker))
    return windows
