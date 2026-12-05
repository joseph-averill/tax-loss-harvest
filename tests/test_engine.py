"""Unit tests for pure TLH engine logic: thresholds, wash-sale windows, partners, cooldowns."""

from __future__ import annotations

from datetime import date

import pytest

from tlh.engine import (
    aggregate_key,
    apply_state_updates,
    calculate_pnl,
    classify_holding_period,
    evaluate_aggregates,
    evaluate_portfolio,
    filter_due_wash_sale_warnings,
    get_active_wash_sale_warnings,
    get_active_wash_windows,
    summarize_losing_positions,
)
from tlh.models import (
    ActivityEntry,
    ActivityType,
    AlertRecord,
    HoldingPeriod,
    LotStatus,
    PortfolioConfig,
    State,
    TaxLot,
    ThresholdMode,
    Thresholds,
    TickerGroup,
)


def _base_config(
    lots: list[TaxLot],
    activity_log: list[ActivityEntry] | None = None,
    thresholds: Thresholds | None = None,
) -> PortfolioConfig:
    return PortfolioConfig(
        ntfy_topic="test-topic-secret",
        thresholds=thresholds or Thresholds(),
        groups={
            "intl_total": TickerGroup(
                identical=("VXUS", "VTIAX"),
                partners=("IXUS", "VEU"),
            ),
            "us_total": TickerGroup(
                identical=("VTI", "VTSAX"),
                partners=("ITOT", "SCHB"),
            ),
        },
        lots=lots,
        activity_log=activity_log or [],
    )


class TestPnLAndThresholds:
    def test_both_thresholds_exact_boundary_triggers(self) -> None:
        # 100 shares @ $100 basis = $10,000; price $95 -> $500 loss (5.0%)
        lot = TaxLot("lot_01", "taxable", "VXUS", "intl_total", date(2025, 1, 1), 100.0, 100.0)
        cfg = _base_config([lot])
        results = evaluate_portfolio(cfg, {"VXUS": 95.0}, State(), date(2026, 11, 30))
        assert len(results) == 1
        ev = results[0]
        assert ev.status == LotStatus.ALERTABLE
        assert ev.loss_dollars == pytest.approx(500.0)
        assert ev.loss_percent == pytest.approx(5.0)
        assert ev.recommended_partner == "IXUS"
        assert ev.quiet_period_end_date == date(2026, 12, 31)

    def test_both_mode_requires_dollar_and_percent(self) -> None:
        # Small lot: $2,000 basis, 10% drop = $200 loss (< $500) -> BELOW_THRESHOLD
        small_lot = TaxLot("lot_small", "taxable", "VXUS", "intl_total", date(2025, 1, 1), 20.0, 100.0)
        # Large lot: $100,000 basis, 1% drop = $1,000 loss (< 5%) -> BELOW_THRESHOLD
        large_lot = TaxLot("lot_large", "taxable", "VTI", "us_total", date(2025, 1, 1), 1000.0, 100.0)
        cfg = _base_config([small_lot, large_lot])
        results = evaluate_portfolio(cfg, {"VXUS": 90.0, "VTI": 99.0}, State(), date(2026, 11, 30))
        assert [r.status for r in results] == [LotStatus.BELOW_THRESHOLD, LotStatus.BELOW_THRESHOLD]

    def test_either_mode_triggers_on_single_threshold(self) -> None:
        small_lot = TaxLot("lot_small", "taxable", "VXUS", "intl_total", date(2025, 1, 1), 20.0, 100.0)
        large_lot = TaxLot("lot_large", "taxable", "VTI", "us_total", date(2025, 1, 1), 1000.0, 100.0)
        thresholds = Thresholds(threshold_mode=ThresholdMode.EITHER)
        cfg = _base_config([small_lot, large_lot], thresholds=thresholds)
        results = evaluate_portfolio(cfg, {"VXUS": 90.0, "VTI": 99.0}, State(), date(2026, 11, 30))
        assert [r.status for r in results] == [LotStatus.ALERTABLE, LotStatus.ALERTABLE]

    def test_gain_never_triggers_even_with_zero_thresholds(self) -> None:
        lot = TaxLot("lot_01", "taxable", "VXUS", "intl_total", date(2025, 1, 1), 100.0, 60.0)
        even_lot = TaxLot("lot_02", "taxable", "VTI", "us_total", date(2025, 1, 1), 10.0, 100.0)
        thresholds = Thresholds(min_loss_dollars=0.0, min_loss_percent=0.0, threshold_mode=ThresholdMode.EITHER)
        cfg = _base_config([lot, even_lot], thresholds=thresholds)
        results = evaluate_portfolio(cfg, {"VXUS": 65.0, "VTI": 100.0}, State(), date(2026, 11, 30))
        assert results[0].status == LotStatus.GAIN
        assert results[0].unrealized_pnl == pytest.approx(500.0)
        assert results[0].loss_dollars == 0.0
        assert results[0].reason == "Unrealized gain"
        assert results[1].status == LotStatus.BELOW_THRESHOLD
        assert results[1].reason == "No unrealized loss"

    def test_holding_period_365_vs_366_days(self) -> None:
        assert classify_holding_period(date(2025, 11, 30), date(2026, 11, 30)) == HoldingPeriod.SHORT_TERM
        assert classify_holding_period(date(2025, 11, 29), date(2026, 11, 30)) == HoldingPeriod.LONG_TERM

    def test_holding_period_leap_year_requires_more_than_one_calendar_year(self) -> None:
        # 2024 is a leap year: 2024-01-15 -> 2025-01-15 is 366 days but exactly 1 year (SHORT_TERM)
        assert classify_holding_period(date(2024, 1, 15), date(2025, 1, 15)) == HoldingPeriod.SHORT_TERM
        assert classify_holding_period(date(2024, 1, 15), date(2025, 1, 16)) == HoldingPeriod.LONG_TERM

        # Purchased on Feb 29: 1-year anniversary is Feb 28 of next year; LONG_TERM starts Mar 1
        assert classify_holding_period(date(2024, 2, 29), date(2025, 2, 28)) == HoldingPeriod.SHORT_TERM
        assert classify_holding_period(date(2024, 2, 29), date(2025, 3, 1)) == HoldingPeriod.LONG_TERM

    def test_missing_price_marks_unavailable_without_affecting_other_lots(self) -> None:
        lot1 = TaxLot("lot_01", "taxable", "VXUS", "intl_total", date(2025, 1, 1), 100.0, 100.0)
        lot2 = TaxLot("lot_02", "taxable", "VTI", "us_total", date(2025, 1, 1), 100.0, 100.0)
        cfg = _base_config([lot1, lot2])
        results = evaluate_portfolio(cfg, {"VTI": 90.0}, State(), date(2026, 11, 30))
        assert results[0].status == LotStatus.PRICE_UNAVAILABLE
        assert results[1].status == LotStatus.ALERTABLE

    def test_calculate_pnl_values(self) -> None:
        lot = TaxLot("lot_01", "taxable", "VXUS", "intl_total", date(2025, 1, 1), 150.0, 64.20)
        mv, pnl, loss_d, loss_p = calculate_pnl(lot, 60.0)
        assert mv == pytest.approx(9000.0)
        assert pnl == pytest.approx(-630.0)
        assert loss_d == pytest.approx(630.0)
        assert loss_p == pytest.approx(630.0 / 9630.0 * 100.0)


class TestWashSaleRules:
    def test_single_lot_bought_within_30_days_is_not_blocked_by_itself(self) -> None:
        lot = TaxLot("lot_01", "taxable", "VXUS", "intl_total", date(2026, 11, 20), 100.0, 100.0)
        cfg = _base_config([lot])
        results = evaluate_portfolio(cfg, {"VXUS": 90.0}, State(), date(2026, 11, 30))
        assert results[0].status == LotStatus.ALERTABLE

    def test_other_taxable_lot_at_day_30_blocks_and_day_31_allows(self) -> None:
        target = TaxLot("lot_01", "taxable", "VXUS", "intl_total", date(2025, 1, 1), 100.0, 100.0)
        recent = TaxLot("lot_02", "taxable", "VXUS", "intl_total", date(2026, 10, 31), 10.0, 95.0)
        cfg = _base_config([target, recent])

        # Day 30 (2026-11-30 - 2026-10-31 == 30) -> BLOCKED, safe on 2026-12-01
        res_day30 = evaluate_portfolio(cfg, {"VXUS": 90.0}, State(), date(2026, 11, 30))
        assert res_day30[0].status == LotStatus.WASH_BLOCKED
        assert res_day30[0].safe_on_date == date(2026, 12, 1)

        # Day 31 (2026-12-01) -> ALERTABLE
        res_day31 = evaluate_portfolio(cfg, {"VXUS": 90.0}, State(), date(2026, 12, 1))
        assert res_day31[0].status == LotStatus.ALERTABLE

    def test_ira_lot_of_identical_ticker_blocks_taxable_harvest(self) -> None:
        taxable = TaxLot("lot_01", "taxable", "VXUS", "intl_total", date(2025, 1, 1), 100.0, 100.0)
        ira = TaxLot("lot_ira", "ira", "VTIAX", "intl_total", date(2026, 11, 15), 25.0, 34.0)
        cfg = _base_config([taxable, ira])
        results = evaluate_portfolio(cfg, {"VXUS": 90.0, "VTIAX": 30.0}, State(), date(2026, 11, 30))

        assert results[0].status == LotStatus.WASH_BLOCKED
        assert results[0].safe_on_date == date(2026, 12, 16)
        assert "VTIAX" in results[0].reason
        assert results[1].status == LotStatus.BLOCKER_ONLY

    def test_activity_log_buy_or_drip_in_ira_blocks_at_day_30_and_clears_at_day_31(self) -> None:
        taxable = TaxLot("lot_01", "taxable", "VXUS", "intl_total", date(2025, 1, 1), 100.0, 100.0)
        activity = [
            ActivityEntry(
                type=ActivityType.BUY_OR_DRIP,
                group="intl_total",
                ticker="VTIAX",
                account="ira",
                date=date(2026, 10, 31),
            )
        ]
        cfg = _base_config([taxable], activity_log=activity)

        blocked = evaluate_portfolio(cfg, {"VXUS": 90.0}, State(), date(2026, 11, 30))
        assert blocked[0].status == LotStatus.WASH_BLOCKED
        assert blocked[0].safe_on_date == date(2026, 12, 1)

        clear = evaluate_portfolio(cfg, {"VXUS": 90.0}, State(), date(2026, 12, 1))
        assert clear[0].status == LotStatus.ALERTABLE

    def test_recent_partner_purchase_does_not_block_selling_primary(self) -> None:
        vxus = TaxLot("lot_01", "taxable", "VXUS", "intl_total", date(2025, 1, 1), 100.0, 100.0)
        ixus = TaxLot("lot_02", "taxable", "IXUS", "intl_total", date(2026, 11, 25), 50.0, 65.0)
        cfg = _base_config([vxus, ixus])
        results = evaluate_portfolio(cfg, {"VXUS": 90.0, "IXUS": 65.0}, State(), date(2026, 11, 30))
        assert results[0].status == LotStatus.ALERTABLE
        assert results[0].recommended_partner == "IXUS"

    def test_below_threshold_losing_lot_still_reports_wash_blocked(self) -> None:
        # Small losing lot: -$20 (-4%), below both $500 and 5%
        lot = TaxLot("lot_01", "taxable", "VXUS", "intl_total", date(2026, 8, 1), 5.0, 100.0)
        activity = [
            ActivityEntry(ActivityType.BUY_OR_DRIP, "intl_total", "VTIAX", "ira", date(2026, 11, 15))
        ]
        cfg = _base_config([lot], activity_log=activity)
        results = evaluate_portfolio(cfg, {"VXUS": 96.0}, State(), date(2026, 11, 30))

        ev = results[0]
        assert ev.status == LotStatus.WASH_BLOCKED
        assert ev.meets_threshold is False
        assert ev.safe_on_date == date(2026, 12, 16)
        assert "VTIAX" in ev.reason
        assert "below threshold" in ev.reason.lower()

        # Does NOT spam standalone wash-sale push notifications when below threshold
        warnings = get_active_wash_sale_warnings(cfg, results, date(2026, 11, 30))
        assert warnings == []

    def test_below_threshold_losing_lot_reports_partner_wash_block(self) -> None:
        lot = TaxLot("lot_01", "taxable", "VXUS", "intl_total", date(2026, 8, 1), 5.0, 100.0)
        activity = [
            ActivityEntry(ActivityType.LOSS_SALE, "intl_total", "IXUS", "taxable", date(2026, 11, 15)),
            ActivityEntry(ActivityType.LOSS_SALE, "intl_total", "VEU", "taxable", date(2026, 11, 10)),
        ]
        cfg = _base_config([lot], activity_log=activity)
        results = evaluate_portfolio(cfg, {"VXUS": 96.0}, State(), date(2026, 11, 30))

        ev = results[0]
        assert ev.status == LotStatus.WASH_BLOCKED
        assert ev.meets_threshold is False
        assert ev.safe_on_date == date(2026, 12, 11)
        assert "below threshold" in ev.reason.lower()

    def test_gain_lot_is_never_wash_blocked_even_with_recent_buy(self) -> None:
        gain_lot = TaxLot("lot_01", "taxable", "VXUS", "intl_total", date(2025, 1, 1), 50.0, 80.0)
        activity = [
            ActivityEntry(ActivityType.BUY_OR_DRIP, "intl_total", "VTIAX", "ira", date(2026, 11, 20))
        ]
        cfg = _base_config([gain_lot], activity_log=activity)
        results = evaluate_portfolio(cfg, {"VXUS": 95.0}, State(), date(2026, 11, 30))

        assert results[0].status == LotStatus.GAIN
        assert results[0].meets_threshold is False
        assert results[0].safe_on_date is None


class TestPartnerSelection:
    def test_skips_partner_sold_at_loss_within_30_days(self) -> None:
        lot = TaxLot("lot_01", "taxable", "VXUS", "intl_total", date(2025, 1, 1), 100.0, 100.0)
        activity = [
            ActivityEntry(
                type=ActivityType.LOSS_SALE,
                group="intl_total",
                ticker="IXUS",
                account="taxable",
                date=date(2026, 11, 10),
            )
        ]
        cfg = _base_config([lot], activity_log=activity)

        # IXUS blocked until 2026-12-11 -> falls back to VEU
        res = evaluate_portfolio(cfg, {"VXUS": 90.0}, State(), date(2026, 11, 30))
        assert res[0].status == LotStatus.ALERTABLE
        assert res[0].recommended_partner == "VEU"

        # On 2026-12-11, IXUS is safe again
        res_later = evaluate_portfolio(cfg, {"VXUS": 90.0}, State(), date(2026, 12, 11))
        assert res_later[0].recommended_partner == "IXUS"

    def test_all_partners_blocked_marks_lot_wash_blocked_with_earliest_safe_date(self) -> None:
        lot = TaxLot("lot_01", "taxable", "VXUS", "intl_total", date(2025, 1, 1), 100.0, 100.0)
        activity = [
            ActivityEntry(ActivityType.LOSS_SALE, "intl_total", "IXUS", "taxable", date(2026, 11, 15)),
            ActivityEntry(ActivityType.LOSS_SALE, "intl_total", "VEU", "taxable", date(2026, 11, 5)),
        ]
        cfg = _base_config([lot], activity_log=activity)
        res = evaluate_portfolio(cfg, {"VXUS": 90.0}, State(), date(2026, 11, 30))
        assert res[0].status == LotStatus.WASH_BLOCKED
        # VEU clears first: 2026-11-05 + 31 days = 2026-12-06
        assert res[0].safe_on_date == date(2026, 12, 6)

    def test_multi_hop_partner_cycling_and_identical_loss_sale_protection(self) -> None:
        # User previously harvested VXUS -> IXUS, and now IXUS drops too!
        lot = TaxLot("lot_ixus", "taxable", "IXUS", "intl_total", date(2026, 10, 1), 100.0, 100.0)

        # Case 1: No recent loss sales -> prefers next partner VEU
        cfg1 = _base_config([lot])
        res1 = evaluate_portfolio(cfg1, {"IXUS": 90.0}, State(), date(2026, 11, 30))
        assert res1[0].status == LotStatus.ALERTABLE
        assert res1[0].recommended_partner == "VEU"

        # Case 2: VEU recently sold at a loss, VXUS was sold > 30 days ago -> cycles back to VXUS
        cfg2 = _base_config(
            [lot],
            activity_log=[
                ActivityEntry(ActivityType.LOSS_SALE, "intl_total", "VEU", "taxable", date(2026, 11, 20)),
                ActivityEntry(ActivityType.LOSS_SALE, "intl_total", "VXUS", "taxable", date(2026, 10, 1)),
            ],
        )
        res2 = evaluate_portfolio(cfg2, {"IXUS": 90.0}, State(), date(2026, 11, 30))
        assert res2[0].status == LotStatus.ALERTABLE
        assert res2[0].recommended_partner == "VXUS"

        # Case 3: VEU AND VTIAX (identical to VXUS!) sold within 30d -> VXUS is also unsafe -> blocked
        cfg3 = _base_config(
            [lot],
            activity_log=[
                ActivityEntry(ActivityType.LOSS_SALE, "intl_total", "VEU", "taxable", date(2026, 11, 20)),
                ActivityEntry(ActivityType.LOSS_SALE, "intl_total", "VTIAX", "taxable", date(2026, 11, 10)),
            ],
        )
        res3 = evaluate_portfolio(cfg3, {"IXUS": 90.0}, State(), date(2026, 11, 30))
        assert res3[0].status == LotStatus.WASH_BLOCKED
        assert res3[0].safe_on_date == date(2026, 12, 11)


class TestCooldownAndState:
    def test_cooldown_suppresses_until_day_7_and_realerts_on_additional_drop(self) -> None:
        lot = TaxLot("lot_01", "taxable", "VXUS", "intl_total", date(2025, 1, 1), 100.0, 100.0)
        cfg = _base_config([lot])

        # Day 0: -6.0% -> ALERTABLE
        ev0 = evaluate_portfolio(cfg, {"VXUS": 94.0}, State(), date(2026, 11, 1))
        assert ev0[0].status == LotStatus.ALERTABLE
        state = apply_state_updates(State(), ev0, date(2026, 11, 1))
        assert "lot_01" in state.alerts
        assert state.alerts["lot_01"].last_alert_loss_percent == pytest.approx(6.0)

        # Day 6: -10.9% (+4.9% additional drop, < 5.0% and < 7 days) -> COOLDOWN
        ev6 = evaluate_portfolio(cfg, {"VXUS": 89.1}, state, date(2026, 11, 7))
        assert ev6[0].status == LotStatus.COOLDOWN
        assert ev6[0].cooldown_until_date == date(2026, 11, 8)

        # Day 2: -11.0% (+5.0% additional drop) -> RE-ALERT bypasses cooldown
        ev_drop = evaluate_portfolio(cfg, {"VXUS": 89.0}, state, date(2026, 11, 3))
        assert ev_drop[0].status == LotStatus.ALERTABLE
        assert "deepened" in ev_drop[0].reason.lower()

        # Day 7: -6.0% (cooldown elapsed) -> ALERTABLE
        ev7 = evaluate_portfolio(cfg, {"VXUS": 94.0}, state, date(2026, 11, 8))
        assert ev7[0].status == LotStatus.ALERTABLE

    def test_zero_re_alert_additional_drop_percent_disables_deepened_drop_bypass(self) -> None:
        lot = TaxLot("lot_01", "taxable", "VXUS", "intl_total", date(2025, 1, 1), 100.0, 100.0)
        cfg = _base_config(
            [lot],
            thresholds=Thresholds(re_alert_additional_drop_percent=0.0, alert_cooldown_days=7),
        )

        # Day 0: alerts at -6%
        ev0 = evaluate_portfolio(cfg, {"VXUS": 94.0}, State(), date(2026, 11, 1))
        assert ev0[0].status == LotStatus.ALERTABLE
        state = apply_state_updates(State(), ev0, date(2026, 11, 1))

        # Day 1: flat price (-6%) and even steeper drop (-20%) stay in COOLDOWN
        ev_flat = evaluate_portfolio(cfg, {"VXUS": 94.0}, state, date(2026, 11, 2))
        assert ev_flat[0].status == LotStatus.COOLDOWN
        ev_steep = evaluate_portfolio(cfg, {"VXUS": 80.0}, state, date(2026, 11, 2))
        assert ev_steep[0].status == LotStatus.COOLDOWN

        # Day 7: cooldown elapsed -> ALERTABLE
        ev7 = evaluate_portfolio(cfg, {"VXUS": 80.0}, state, date(2026, 11, 8))
        assert ev7[0].status == LotStatus.ALERTABLE

    def test_recovery_resets_cooldown_state(self) -> None:
        lot = TaxLot("lot_01", "taxable", "VXUS", "intl_total", date(2025, 1, 1), 100.0, 100.0)
        cfg = _base_config([lot])
        state = State(
            last_run_date=date(2026, 11, 1),
            alerts={"lot_01": AlertRecord(date(2026, 11, 1), 6.0, 94.0)},
        )

        # Recovers to -2% on Day 2 -> BELOW_THRESHOLD -> clears alert record
        ev_recover = evaluate_portfolio(cfg, {"VXUS": 98.0}, state, date(2026, 11, 3))
        assert ev_recover[0].status == LotStatus.BELOW_THRESHOLD
        state = apply_state_updates(state, ev_recover, date(2026, 11, 3))
        assert "lot_01" not in state.alerts

        # Drops back to -6% on Day 4 -> alerts immediately!
        ev_redrop = evaluate_portfolio(cfg, {"VXUS": 94.0}, state, date(2026, 11, 5))
        assert ev_redrop[0].status == LotStatus.ALERTABLE

    def test_recovery_resets_cooldown_even_when_wash_blocked(self) -> None:
        lot = TaxLot("lot_01", "taxable", "VXUS", "intl_total", date(2025, 1, 1), 100.0, 100.0)
        activity = [
            ActivityEntry(ActivityType.BUY_OR_DRIP, "intl_total", "VTIAX", "ira", date(2026, 11, 2))
        ]
        cfg = _base_config([lot], activity_log=activity)
        state = State(
            last_run_date=date(2026, 11, 1),
            alerts={"lot_01": AlertRecord(date(2026, 11, 1), 6.0, 94.0)},
        )

        # Recovers to -2% on Day 3 (below threshold AND wash-blocked) -> clears cooldown record
        ev_recover = evaluate_portfolio(cfg, {"VXUS": 98.0}, state, date(2026, 11, 4))
        assert ev_recover[0].status == LotStatus.WASH_BLOCKED
        assert ev_recover[0].meets_threshold is False
        state = apply_state_updates(state, ev_recover, date(2026, 11, 4))
        assert "lot_01" not in state.alerts

    def test_recovery_into_gain_resets_cooldown_state(self) -> None:
        lot = TaxLot("lot_01", "taxable", "VXUS", "intl_total", date(2025, 1, 1), 100.0, 100.0)
        cfg = _base_config([lot])
        state = State(
            last_run_date=date(2026, 11, 1),
            alerts={"lot_01": AlertRecord(date(2026, 11, 1), 6.0, 94.0)},
        )

        ev_gain = evaluate_portfolio(cfg, {"VXUS": 105.0}, state, date(2026, 11, 3))
        assert ev_gain[0].status == LotStatus.GAIN
        state = apply_state_updates(state, ev_gain, date(2026, 11, 3))
        assert "lot_01" not in state.alerts

    def test_active_wash_windows_helper(self) -> None:
        lot = TaxLot("lot_01", "ira", "VTIAX", "intl_total", date(2026, 11, 20), 10.0, 35.0)
        activity = [
            ActivityEntry(ActivityType.LOSS_SALE, "intl_total", "VXUS", "taxable", date(2026, 11, 10)),
            ActivityEntry(ActivityType.BUY_OR_DRIP, "intl_total", "VXUS", "ira", date(2026, 9, 1)),  # expired
        ]
        cfg = _base_config([lot], activity_log=activity)
        windows = get_active_wash_windows(cfg, date(2026, 11, 30))
        assert len(windows) == 2
        assert windows[0].source == "loss_sale"
        assert windows[0].safe_on_date == date(2026, 12, 11)
        assert windows[1].source == "lot:lot_01"
        assert windows[1].safe_on_date == date(2026, 12, 21)

    def test_ongoing_wash_sale_warnings_continue_through_day_30_and_stop_on_day_31(self) -> None:
        # User harvested VXUS on 2026-11-01; now holds IXUS (no current loss)
        lot = TaxLot("lot_ixus", "taxable", "IXUS", "intl_total", date(2026, 11, 1), 100.0, 62.0)
        activity = [
            ActivityEntry(ActivityType.LOSS_SALE, "intl_total", "VXUS", "taxable", date(2026, 11, 1), "IXUS")
        ]
        cfg = _base_config([lot], activity_log=activity)
        state = State()

        # Day 5 (2026-11-06): active warning with 26 days remaining (safe on 2026-12-02)
        evals5 = evaluate_portfolio(cfg, {"IXUS": 63.0}, state, date(2026, 11, 6))
        active5 = get_active_wash_sale_warnings(cfg, evals5, date(2026, 11, 6))
        assert len(active5) == 1
        assert active5[0].safe_on_date == date(2026, 12, 2)
        assert active5[0].days_remaining == 26
        assert "VTIAX, VXUS" in active5[0].message

        due5 = filter_due_wash_sale_warnings(active5, state, cfg.thresholds, date(2026, 11, 6))
        assert len(due5) == 1
        state = apply_state_updates(state, evals5, date(2026, 11, 6), reminded_warnings=due5, active_warnings=active5)

        # Same day again -> deduplicated (not due)
        assert filter_due_wash_sale_warnings(active5, state, cfg.thresholds, date(2026, 11, 6)) == []

        # Next day (Day 6) -> continues warning!
        active6 = get_active_wash_sale_warnings(cfg, evals5, date(2026, 11, 7))
        due6 = filter_due_wash_sale_warnings(active6, state, cfg.thresholds, date(2026, 11, 7))
        assert len(due6) == 1
        assert due6[0].days_remaining == 25

        # Day 30 (2026-12-01) -> final day of 30-day window still warns (1 day remaining)
        active30 = get_active_wash_sale_warnings(cfg, evals5, date(2026, 12, 1))
        assert len(active30) == 1
        assert active30[0].days_remaining == 1

        # Day 31 (2026-12-02) -> window expired -> no warnings and state key pruned
        active31 = get_active_wash_sale_warnings(cfg, evals5, date(2026, 12, 2))
        assert active31 == []
        state = apply_state_updates(state, evals5, date(2026, 12, 2), reminded_warnings=[], active_warnings=active31)
        assert state.wash_sale_reminders == {}

    def test_wash_sale_reminder_interval_and_disable_option(self) -> None:
        activity = [
            ActivityEntry(ActivityType.LOSS_SALE, "intl_total", "VXUS", "taxable", date(2026, 11, 1), "IXUS")
        ]
        cfg = _base_config([], activity_log=activity, thresholds=Thresholds(wash_sale_reminder_days=3))
        active = get_active_wash_sale_warnings(cfg, [], date(2026, 11, 2))
        state = State(wash_sale_reminders={active[0].key: date(2026, 11, 2)})

        # Day +2 (< 3) -> suppressed; Day +3 (>= 3) -> due
        assert filter_due_wash_sale_warnings(active, state, cfg.thresholds, date(2026, 11, 4)) == []
        assert len(filter_due_wash_sale_warnings(active, state, cfg.thresholds, date(2026, 11, 5))) == 1

        # wash_sale_reminder_days == 0 disables standalone reminders
        disabled = Thresholds(wash_sale_reminder_days=0)
        assert filter_due_wash_sale_warnings(active, State(), disabled, date(2026, 11, 2)) == []


class TestAggregateSmallLots:
    def test_small_fractional_lots_aggregate_to_cross_threshold(self) -> None:
        # 4 fractional VXUS lots bought > 30 days ago; each down ~$150 (-7.5%), below $500 individually
        lots = [
            TaxLot("lot_01", "taxable", "VXUS", "intl_total", date(2026, 8, 1), 20.0, 100.0),
            TaxLot("lot_02", "taxable", "VXUS", "intl_total", date(2026, 8, 15), 20.0, 100.0),
            TaxLot("lot_03", "taxable", "VXUS", "intl_total", date(2026, 9, 1), 20.0, 100.0),
            TaxLot("lot_04", "taxable", "VXUS", "intl_total", date(2026, 9, 15), 20.0, 100.0),
        ]
        cfg = _base_config(lots)
        evals = evaluate_portfolio(cfg, {"VXUS": 92.5}, State(), date(2026, 11, 30))
        assert all(ev.status == LotStatus.BELOW_THRESHOLD for ev in evals)

        aggs = evaluate_aggregates(cfg, evals, State(), date(2026, 11, 30))
        assert len(aggs) == 1
        agg = aggs[0]
        assert agg.status == LotStatus.ALERTABLE
        assert agg.total_shares == pytest.approx(80.0)
        assert agg.loss_dollars == pytest.approx(600.0)
        assert agg.loss_percent == pytest.approx(7.5)
        assert agg.recommended_partner == "IXUS"
        assert [lot.id for lot in agg.lots] == ["lot_01", "lot_02", "lot_03", "lot_04"]

    def test_greedy_subset_avoids_dilution_from_tiny_percent_losing_lot(self) -> None:
        # lot_big: $50,000 basis, -1% (-$500 -> below 5% in 'both' mode)
        # lot_a..c: 3 small lots, $3,000 each @ -7% (-$210 each = -$630 total @ -7%)
        lots = [
            TaxLot("lot_big", "taxable", "VXUS", "intl_total", date(2026, 7, 1), 500.0, 100.0),
            TaxLot("lot_a", "taxable", "VXUS", "intl_total", date(2026, 8, 1), 30.0, 106.45),
            TaxLot("lot_b", "taxable", "VXUS", "intl_total", date(2026, 8, 15), 30.0, 106.45),
            TaxLot("lot_c", "taxable", "VXUS", "intl_total", date(2026, 9, 1), 30.0, 106.45),
        ]
        cfg = _base_config(lots)
        # Price $99.00: lot_big is -1% (-$500); each small lot is ~-7.0% (-$223.50 each = -$670.50 total)
        evals = evaluate_portfolio(cfg, {"VXUS": 99.0}, State(), date(2026, 11, 30))
        assert all(ev.status == LotStatus.BELOW_THRESHOLD for ev in evals)

        aggs = evaluate_aggregates(cfg, evals, State(), date(2026, 11, 30))
        assert len(aggs) == 1
        agg = aggs[0]
        assert agg.status == LotStatus.ALERTABLE
        assert {lot.id for lot in agg.lots} == {"lot_a", "lot_b", "lot_c"}
        assert agg.loss_dollars > 500.0
        assert agg.loss_percent >= 5.0

    def test_aggregate_blocked_when_any_identical_lot_bought_within_30_days(self) -> None:
        lots = [
            TaxLot("lot_01", "taxable", "VXUS", "intl_total", date(2026, 8, 1), 40.0, 100.0),
            TaxLot("lot_02", "taxable", "VXUS", "intl_total", date(2026, 11, 15), 40.0, 100.0),
        ]
        cfg = _base_config(lots)
        evals = evaluate_portfolio(cfg, {"VXUS": 90.0}, State(), date(2026, 11, 30))
        aggs = evaluate_aggregates(cfg, evals, State(), date(2026, 11, 30))
        assert len(aggs) == 1
        assert aggs[0].status == LotStatus.WASH_BLOCKED
        assert aggs[0].safe_on_date == date(2026, 12, 16)

        # Also feeds into wash-sale warnings
        warnings = get_active_wash_sale_warnings(cfg, evals, date(2026, 11, 30), aggregates=aggs)
        assert any(w.kind == "wash_blocked_aggregate" for w in warnings)

    def test_aggregate_cooldown_and_disabled_flag(self) -> None:
        lots = [
            TaxLot("lot_01", "taxable", "VXUS", "intl_total", date(2026, 8, 1), 40.0, 100.0),
            TaxLot("lot_02", "taxable", "VXUS", "intl_total", date(2026, 9, 1), 40.0, 100.0),
        ]
        cfg = _base_config(lots)
        evals = evaluate_portfolio(cfg, {"VXUS": 90.0}, State(), date(2026, 11, 30))
        aggs = evaluate_aggregates(cfg, evals, State(), date(2026, 11, 30))
        assert aggs[0].status == LotStatus.ALERTABLE

        state = apply_state_updates(State(), evals, date(2026, 11, 30), aggregates=aggs)
        assert aggregate_key("taxable", "VXUS") in state.alerts

        # Next day -> COOLDOWN
        aggs_next = evaluate_aggregates(cfg, evals, state, date(2026, 12, 1))
        assert aggs_next[0].status == LotStatus.COOLDOWN

        # Disabled via thresholds.aggregate_lots=False
        cfg_off = _base_config(lots, thresholds=Thresholds(aggregate_lots=False))
        assert evaluate_aggregates(cfg_off, evals, State(), date(2026, 11, 30)) == []

    def test_aggregate_cooldown_preserved_when_price_temporarily_unavailable(self) -> None:
        lots = [
            TaxLot("lot_01", "taxable", "VXUS", "intl_total", date(2026, 8, 1), 40.0, 100.0),
            TaxLot("lot_02", "taxable", "VXUS", "intl_total", date(2026, 9, 1), 40.0, 100.0),
        ]
        cfg = _base_config(lots)

        # Day 0: aggregate alerts and records cooldown in state
        evals0 = evaluate_portfolio(cfg, {"VXUS": 90.0}, State(), date(2026, 11, 1))
        aggs0 = evaluate_aggregates(cfg, evals0, State(), date(2026, 11, 1))
        assert aggs0[0].status == LotStatus.ALERTABLE
        state = apply_state_updates(State(), evals0, date(2026, 11, 1), aggregates=aggs0)
        assert aggregate_key("taxable", "VXUS") in state.alerts

        # Day 1: transient price outage -> VXUS price missing -> cooldown must NOT be pruned
        evals1 = evaluate_portfolio(cfg, {}, state, date(2026, 11, 2))
        aggs1 = evaluate_aggregates(cfg, evals1, state, date(2026, 11, 2))
        assert aggs1 == []
        state = apply_state_updates(state, evals1, date(2026, 11, 2), aggregates=aggs1)
        assert aggregate_key("taxable", "VXUS") in state.alerts

        # Day 2: price returns -> still suppressed by COOLDOWN
        evals2 = evaluate_portfolio(cfg, {"VXUS": 90.0}, state, date(2026, 11, 3))
        aggs2 = evaluate_aggregates(cfg, evals2, state, date(2026, 11, 3))
        assert aggs2[0].status == LotStatus.COOLDOWN

    def test_apply_state_updates_prunes_orphaned_lot_alerts(self) -> None:
        lot = TaxLot("lot_02", "taxable", "VXUS", "intl_total", date(2025, 1, 1), 100.0, 100.0)
        cfg = _base_config([lot])
        state = State(
            last_run_date=date(2026, 11, 1),
            alerts={
                "lot_01": AlertRecord(date(2026, 11, 1), 10.0, 90.0),
                "lot_02": AlertRecord(date(2026, 11, 1), 10.0, 90.0),
            },
        )
        evals = evaluate_portfolio(cfg, {"VXUS": 90.0}, state, date(2026, 11, 2))
        next_state = apply_state_updates(state, evals, date(2026, 11, 2))
        assert "lot_01" not in next_state.alerts
        assert "lot_02" in next_state.alerts

    def test_aggregate_excludes_gain_and_breakeven_lots(self) -> None:
        lots = [
            TaxLot("lot_loss_1", "taxable", "VXUS", "intl_total", date(2026, 8, 1), 30.0, 100.0),
            TaxLot("lot_loss_2", "taxable", "VXUS", "intl_total", date(2026, 8, 15), 30.0, 100.0),
            TaxLot("lot_even", "taxable", "VXUS", "intl_total", date(2026, 7, 1), 20.0, 90.0),
            TaxLot("lot_gain", "taxable", "VXUS", "intl_total", date(2026, 6, 1), 50.0, 80.0),
        ]
        cfg = _base_config(lots)
        evals = evaluate_portfolio(cfg, {"VXUS": 90.0}, State(), date(2026, 11, 30))
        aggs = evaluate_aggregates(cfg, evals, State(), date(2026, 11, 30))
        assert len(aggs) == 1
        assert [lot.id for lot in aggs[0].lots] == ["lot_loss_1", "lot_loss_2"]
        assert aggs[0].total_shares == pytest.approx(60.0)
        assert aggs[0].loss_dollars == pytest.approx(600.0)

    def test_below_threshold_aggregate_reports_wash_blocked_without_push_warning(self) -> None:
        # Two small VXUS lots totaling -$60 (-3%), below both $500 and 5%, plus recent IRA VTIAX buy
        lots = [
            TaxLot("lot_01", "taxable", "VXUS", "intl_total", date(2026, 8, 1), 10.0, 100.0),
            TaxLot("lot_02", "taxable", "VXUS", "intl_total", date(2026, 9, 1), 10.0, 100.0),
        ]
        activity = [
            ActivityEntry(ActivityType.BUY_OR_DRIP, "intl_total", "VTIAX", "ira", date(2026, 11, 15))
        ]
        cfg = _base_config(lots, activity_log=activity)
        evals = evaluate_portfolio(cfg, {"VXUS": 97.0}, State(), date(2026, 11, 30))
        assert all(ev.status == LotStatus.WASH_BLOCKED and not ev.meets_threshold for ev in evals)

        aggs = evaluate_aggregates(cfg, evals, State(), date(2026, 11, 30))
        assert len(aggs) == 1
        agg = aggs[0]
        assert agg.status == LotStatus.WASH_BLOCKED
        assert agg.meets_threshold is False
        assert agg.safe_on_date == date(2026, 12, 16)
        assert "VTIAX" in agg.reason
        assert "below threshold" in agg.reason.lower()

        # No push notification warnings since neither individual lots nor bundle meet threshold
        warnings = get_active_wash_sale_warnings(cfg, evals, date(2026, 11, 30), aggregates=aggs)
        assert warnings == []

    def test_summarize_losing_positions_includes_single_lot_tickers_without_double_alerting(self) -> None:
        # 2 small VXUS lots + 1 small IXUS lot (wash-blocked) + 1 large ALERTABLE VTI lot + 1 gain lot
        lots = [
            TaxLot("lot_vx1", "taxable", "VXUS", "intl_total", date(2026, 8, 1), 10.0, 100.0),
            TaxLot("lot_vx2", "taxable", "VXUS", "intl_total", date(2026, 9, 1), 10.0, 100.0),
            TaxLot("lot_ix1", "taxable", "IXUS", "intl_total", date(2026, 12, 4), 12.0, 90.29),
            TaxLot("lot_vti", "taxable", "VTI", "us_total", date(2025, 1, 1), 100.0, 100.0),
            TaxLot("lot_gain", "taxable", "ITOT", "us_total", date(2025, 1, 1), 50.0, 80.0),
        ]
        activity = [
            ActivityEntry(ActivityType.BUY_OR_DRIP, "intl_total", "IXUS", "ira", date(2026, 12, 4)),
        ]
        cfg = _base_config(lots, activity_log=activity)
        prices = {"VXUS": 97.0, "IXUS": 90.14, "VTI": 90.0, "ITOT": 100.0}
        as_of = date(2026, 12, 5)

        evals = evaluate_portfolio(cfg, prices, State(), as_of)
        aggs = evaluate_aggregates(cfg, evals, State(), as_of)
        summaries = summarize_losing_positions(cfg, evals, aggs, as_of)

        # All 3 losing tickers appear in summaries; gain-only ITOT does not
        assert [s.ticker for s in summaries] == ["IXUS", "VTI", "VXUS"]

        by_ticker = {s.ticker: s for s in summaries}
        assert len(by_ticker["IXUS"].lots) == 1
        assert by_ticker["IXUS"].status == LotStatus.WASH_BLOCKED
        assert by_ticker["IXUS"].safe_on_date == date(2027, 1, 4)
        assert "below threshold" in by_ticker["IXUS"].reason.lower()

        assert len(by_ticker["VTI"].lots) == 1
        assert by_ticker["VTI"].status == LotStatus.ALERTABLE
        assert by_ticker["VTI"].recommended_partner == "ITOT"

        assert len(by_ticker["VXUS"].lots) == 2
        assert by_ticker["VXUS"].status == LotStatus.BELOW_THRESHOLD

        # Alerting aggregates still only include multi-lot below-threshold bundles (no duplicate VTI/IXUS alerts)
        assert [a.ticker for a in aggs] == ["VXUS"]

    def test_summarize_losing_positions_rolls_up_mixed_alertable_and_small_lots(self) -> None:
        # 1 big ALERTABLE VXUS lot (-$600) + 1 small below-threshold VXUS lot (-$60) bought > 30d ago
        lots = [
            TaxLot("lot_big", "taxable", "VXUS", "intl_total", date(2025, 1, 1), 100.0, 100.0),
            TaxLot("lot_small", "taxable", "VXUS", "intl_total", date(2026, 8, 1), 10.0, 100.0),
        ]
        cfg = _base_config(lots)
        as_of = date(2026, 11, 30)
        evals = evaluate_portfolio(cfg, {"VXUS": 94.0}, State(), as_of)
        aggs = evaluate_aggregates(cfg, evals, State(), as_of)
        summaries = summarize_losing_positions(cfg, evals, aggs, as_of)

        assert len(summaries) == 1
        summary = summaries[0]
        assert len(summary.lots) == 2
        assert summary.total_shares == pytest.approx(110.0)
        assert summary.loss_dollars == pytest.approx(660.0)
        assert summary.status == LotStatus.ALERTABLE
        assert summary.recommended_partner == "IXUS"
