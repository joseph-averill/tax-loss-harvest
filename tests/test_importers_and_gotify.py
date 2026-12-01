"""Tests for Gotify notifications and Fidelity/Vanguard/Schwab cost-basis CSV imports."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tlh.cli import run_cli
from tlh.importers import (
    BrokerFormat,
    ImportMode,
    SyncScope,
    parse_activity_csv,
    parse_brokerage_csv,
)
from tlh.notify import NotifyError, dispatch_alerts, send_gotify_alert
from tlh.storage import ConfigError, load_portfolio


class FakePriceProvider:
    def __init__(self, prices: dict[str, float]) -> None:
        self._prices = {k.upper(): v for k, v in prices.items()}

    def get_latest_closes(self, tickers: list[str]) -> dict[str, float]:
        return {t.upper(): self._prices[t.upper()] for t in tickers if t.upper() in self._prices}


class TestGotifyNotifications:
    def test_gotify_sends_json_payload_with_x_gotify_key_header(self) -> None:
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        with patch("tlh.notify.requests.post", return_value=mock_resp) as mock_post:
            sent = send_gotify_alert(
                url="https://push.myhome.lan/",
                token="AppToken123",
                title="TLH Alert",
                body="Sell VXUS -> Buy IXUS",
                priority=7,
                dry_run=False,
            )
            assert sent is True
            assert mock_post.call_count == 1
            assert mock_post.call_args.args[0] == "https://push.myhome.lan/message"
            assert mock_post.call_args.kwargs["headers"]["X-Gotify-Key"] == "AppToken123"
            assert mock_post.call_args.kwargs["json"] == {
                "title": "TLH Alert",
                "message": "Sell VXUS -> Buy IXUS",
                "priority": 7,
            }

    def test_dispatch_alerts_via_gotify_env_vars_only(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config_path = tmp_path / "portfolio.json"
        assert run_cli(["init", "--config", str(config_path)]) == 0
        cfg = load_portfolio(config_path)

        monkeypatch.delenv("TLH_NTFY_TOPIC", raising=False)
        monkeypatch.setenv("TLH_GOTIFY_URL", "https://gotify.internal")
        monkeypatch.setenv("TLH_GOTIFY_TOKEN", "secret-gotify-token")
        monkeypatch.setenv("TLH_GOTIFY_PRIORITY", "8")

        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        with patch("tlh.notify.requests.post", return_value=mock_resp) as mock_post:
            providers = dispatch_alerts(cfg, "Title", "Body", dry_run=False)
            assert providers == ["gotify"]
            assert mock_post.call_count == 1
            assert mock_post.call_args.args[0] == "https://gotify.internal/message"
            assert mock_post.call_args.kwargs["json"]["priority"] == 8

    def test_dispatch_alerts_sends_to_both_gotify_and_ntfy_when_both_configured(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config_path = tmp_path / "portfolio.json"
        assert run_cli(["init", "--config", str(config_path)]) == 0
        cfg = load_portfolio(config_path)

        monkeypatch.setenv("TLH_NTFY_TOPIC", "my-ntfy-secret")
        monkeypatch.setenv("TLH_GOTIFY_URL", "https://gotify.internal")
        monkeypatch.setenv("TLH_GOTIFY_TOKEN", "secret-gotify-token")

        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        with patch("tlh.notify.requests.post", return_value=mock_resp) as mock_post:
            providers = dispatch_alerts(cfg, "Title", "Body", dry_run=False)
            assert providers == ["gotify", "ntfy"]
            assert mock_post.call_count == 2

    def test_dispatch_alerts_fails_when_neither_provider_configured(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config_path = tmp_path / "portfolio.json"
        assert run_cli(["init", "--config", str(config_path)]) == 0
        cfg = load_portfolio(config_path)

        monkeypatch.delenv("TLH_NTFY_TOPIC", raising=False)
        monkeypatch.delenv("TLH_GOTIFY_URL", raising=False)
        monkeypatch.delenv("TLH_GOTIFY_TOKEN", raising=False)

        with pytest.raises(NotifyError, match="No notification provider is configured"):
            dispatch_alerts(cfg, "Title", "Body", dry_run=False)

    def test_cli_check_continues_sending_wash_sale_warnings_during_30_day_window(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config_path = tmp_path / "portfolio.json"
        state_path = tmp_path / "state.json"
        assert run_cli(["init", "--config", str(config_path)]) == 0
        assert (
            run_cli(
                [
                    "add-lot",
                    "--config",
                    str(config_path),
                    "--account",
                    "taxable",
                    "--ticker",
                    "VXUS",
                    "--group",
                    "intl_total",
                    "--date",
                    "2026-04-15",
                    "--shares",
                    "150",
                    "--cost-basis",
                    "64.20",
                ]
            )
            == 0
        )

        # Harvest lot_01 on 2026-11-01 into IXUS -> active 30-day wash-sale window until 2026-12-02
        assert (
            run_cli(
                [
                    "harvest",
                    "lot_01",
                    "--config",
                    str(config_path),
                    "--state",
                    str(state_path),
                    "--date",
                    "2026-11-01",
                    "--replacement",
                    "IXUS",
                    "--replacement-shares",
                    "140",
                    "--replacement-price",
                    "62.0",
                ]
            )
            == 0
        )

        monkeypatch.delenv("TLH_NTFY_TOPIC", raising=False)
        monkeypatch.setenv("TLH_GOTIFY_URL", "https://gotify.internal")
        monkeypatch.setenv("TLH_GOTIFY_TOKEN", "secret-gotify-token")

        # IXUS is up (no harvestable lots!), yet wash-sale warning MUST keep firing during the 30-day window
        provider = FakePriceProvider({"IXUS": 64.0})
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None

        with patch("tlh.notify.requests.post", return_value=mock_resp) as mock_post:
            # Day 5: sends standalone Wash-Sale Warning via Gotify
            assert (
                run_cli(
                    ["check", "--config", str(config_path), "--state", str(state_path), "--date", "2026-11-06"],
                    price_provider=provider,
                )
                == 0
            )
            assert mock_post.call_count == 1
            payload = mock_post.call_args.kwargs["json"]
            assert "Wash-Sale Warning" in payload["title"]
            assert "Do NOT buy VTIAX, VXUS" in payload["message"]
            assert "2026-12-02" in payload["message"]

            # Same day again: deduplicated (no second push)
            assert (
                run_cli(
                    ["check", "--config", str(config_path), "--state", str(state_path), "--date", "2026-11-06"],
                    price_provider=provider,
                )
                == 0
            )
            assert mock_post.call_count == 1

            # Next day (Day 6): continues warning!
            assert (
                run_cli(
                    ["check", "--config", str(config_path), "--state", str(state_path), "--date", "2026-11-07"],
                    price_provider=provider,
                )
                == 0
            )
            assert mock_post.call_count == 2
            assert "25 days remaining" in mock_post.call_args.kwargs["json"]["message"]

            # Day 31 (2026-12-02): window expired -> stops sending warnings
            assert (
                run_cli(
                    ["check", "--config", str(config_path), "--state", str(state_path), "--date", "2026-12-02"],
                    price_provider=provider,
                )
                == 0
            )
            assert mock_post.call_count == 2


class TestBrokerageCsvImporters:
    def test_fidelity_csv_auto_parse_and_sync_preserves_unchanged_lot_ids(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        config_path = tmp_path / "portfolio.json"
        assert run_cli(["init", "--config", str(config_path)]) == 0

        # Add an existing taxable VXUS lot (lot_01) and an IRA lot (lot_02) that MUST stay untouched
        assert (
            run_cli(
                [
                    "add-lot",
                    "--config",
                    str(config_path),
                    "--account",
                    "taxable",
                    "--ticker",
                    "VXUS",
                    "--group",
                    "intl_total",
                    "--date",
                    "2026-04-15",
                    "--shares",
                    "150",
                    "--cost-basis",
                    "64.20",
                ]
            )
            == 0
        )
        assert (
            run_cli(
                [
                    "add-lot",
                    "--config",
                    str(config_path),
                    "--account",
                    "ira",
                    "--ticker",
                    "VTIAX",
                    "--group",
                    "intl_total",
                    "--date",
                    "2026-11-15",
                    "--shares",
                    "25",
                    "--cost-basis",
                    "34.50",
                ]
            )
            == 0
        )

        # Fidelity-style CSV: keeps lot_01 (150 VXUS @ $64.20 on 2026-04-15), adds VTI lot,
        # includes cash sweep SPAXX (unconfigured -> skipped) and footer disclaimer
        csv_path = tmp_path / "fidelity_lots.csv"
        csv_path.write_text(
            "\ufeffAccount Name,Symbol,Acquired,Quantity,Cost Basis Per Share,Cost Basis Total\n"
            "Individual,VXUS,Apr-15-2026,150.000,$64.20,\"$9,630.00\"\n"
            "Individual,VTI,05/01/2025,40.500,$280.00,\"$11,340.00\"\n"
            "Individual,SPAXX**,01/10/2026,1000.000,$1.00,\"$1,000.00\"\n"
            "Individual,VXUS,Total,150.000,--,\"$9,630.00\"\n"
            "\n"
            "\"The data and information in this spreadsheet is provided for informational purposes only.\"\n",
            encoding="utf-8",
        )

        # Dry run first does not modify portfolio.json
        rc = run_cli(["import-csv", str(csv_path), "--config", str(config_path), "--dry-run"])
        assert rc == 0
        dry_out = capsys.readouterr().out
        assert "Added:     1" in dry_out
        assert "Unchanged: 1" in dry_out
        assert "SPAXX (1)" in dry_out
        assert len(load_portfolio(config_path).lots) == 2

        # Real sync
        rc = run_cli(["import-csv", str(csv_path), "--config", str(config_path)])
        assert rc == 0
        cfg = load_portfolio(config_path)
        by_id = {lot.id: lot for lot in cfg.lots}
        # Original lot_01 preserved with same ID! IRA lot_02 untouched! New VTI lot added as lot_03!
        assert set(by_id.keys()) == {"lot_01", "lot_02", "lot_03"}
        assert by_id["lot_01"].ticker == "VXUS"
        assert by_id["lot_02"].account == "ira"
        assert by_id["lot_03"].ticker == "VTI"
        assert by_id["lot_03"].shares == pytest.approx(40.5)
        assert by_id["lot_03"].cost_basis_per_share == pytest.approx(280.0)

    def test_vanguard_csv_with_preamble_and_total_cost_fallback(self, tmp_path: Path) -> None:
        csv_path = tmp_path / "vanguard.csv"
        csv_path.write_text(
            "Account Number,Account Name,Total Value\n"
            "12345678,Vanguard Brokerage,\"$25,000.00\"\n"
            "\n"
            "Account Number,Symbol,Acquired Date,Shares,Total Cost\n"
            "12345678,VXUS,04/15/2026,150,\"$9,630.00\"\n"
            "12345678,ITOT,11/01/2025,80,\"$9,600.00\"\n"
            "12345678,VMFXX,Various,500,$500.00\n",
            encoding="utf-8",
        )
        parsed = parse_brokerage_csv(csv_path, broker_format=BrokerFormat.AUTO)
        assert parsed.detected_format == BrokerFormat.VANGUARD
        assert parsed.has_symbol_column is True
        assert len(parsed.rows) == 2
        assert parsed.rows[0].ticker == "VXUS"
        assert parsed.rows[0].cost_basis_per_share == pytest.approx(64.20)
        assert parsed.rows[1].ticker == "ITOT"
        assert parsed.rows[1].cost_basis_per_share == pytest.approx(120.0)

    def test_vanguard_real_costbasisdownload_symbol_cusip_headers(self, tmp_path: Path) -> None:
        # Synthetic data matching Vanguard's real costbasisdownload CSV header structure
        csv_path = tmp_path / "costbasisdownload_sample.csv"
        csv_path.write_text(
            "Any changes to your lot relief method or transactions will not be reflected for a few business days.\n"
            "This report is generated for informational purposes only. Refer to your Vanguard tax forms when filing your tax returns.\n"
            "\"Account\",\"Symbol/CUSIP\",\"Description\",\"Acquired date\",\"Cost basis method\",\"Quantity\",\"Cost per share\",\"Total cost\",\"Market value\",\"Short term gain loss\",\"Long term gain loss\",\"Total gain loss\",\"Covered/Non-covered\",\"Percent gain loss\"\n"
            "\"99999999\",\"ITOT\",\"ISHARES CORE S&P TOTAL U S STOCK MARKET ETF\",\"04/03/2025\",\"MinTax\",\"10.0000\",\"118.14\",\"1181.40\",\"1300.00\",\" - \",\"118.60\",\"118.60\",\"Covered\",\"10.04%\"\n"
            "\"99999999\",\"VXUS\",\"Vanguard Total International Stock ETF\",\"11/05/2026\",\"MinTax\",\"15.5000\",\"64.20\",\"995.10\",\"930.00\",\"-65.10\",\" - \",\"-65.10\",\"Covered\",\"-6.54%\"\n",
            encoding="utf-8",
        )
        parsed = parse_brokerage_csv(csv_path, broker_format=BrokerFormat.AUTO)
        assert parsed.detected_format == BrokerFormat.VANGUARD
        assert parsed.has_symbol_column is True
        assert parsed.skipped_rows == 0
        assert len(parsed.rows) == 2
        assert parsed.rows[0].ticker == "ITOT"
        assert parsed.rows[0].shares == pytest.approx(10.0)
        assert parsed.rows[0].cost_basis_per_share == pytest.approx(118.14)
        assert parsed.rows[1].ticker == "VXUS"
        assert parsed.rows[1].shares == pytest.approx(15.5)
        assert parsed.rows[1].cost_basis_per_share == pytest.approx(64.20)

    def test_schwab_single_ticker_lot_details_infers_symbol_and_scopes_to_ticker(
        self,
        tmp_path: Path,
    ) -> None:
        config_path = tmp_path / "portfolio.json"
        assert run_cli(["init", "--config", str(config_path)]) == 0
        # Existing taxable VTI lot should NOT be removed when syncing a single-ticker VXUS Schwab CSV
        assert (
            run_cli(
                [
                    "add-lot",
                    "--config",
                    str(config_path),
                    "--account",
                    "taxable",
                    "--ticker",
                    "VTI",
                    "--group",
                    "us_total",
                    "--date",
                    "2025-03-10",
                    "--shares",
                    "30",
                    "--cost-basis",
                    "275.0",
                ]
            )
            == 0
        )

        # Schwab Lot Details CSV: ticker is in the header title line, no Symbol column
        csv_path = tmp_path / "VXUS_Lot_Details.csv"
        csv_path.write_text(
            "\"VXUS Lot Details for Individual ...1234 as of 11/30/2026\"\n"
            "\n"
            "\"Open Date\",\"Quantity\",\"Price\",\"Cost/Share\",\"Market Value\",\"Cost Basis\",\"Gain/Loss ($)\"\n"
            "\"06/15/2026\",\"200\",\"$59.00\",\"$65.50\",\"$11,800.00\",\"$13,100.00\",\"-$1,300.00\"\n"
            "\"Total\",\"200\",\"\",\"$65.50\",\"$11,800.00\",\"$13,100.00\",\"-$1,300.00\"\n",
            encoding="utf-8",
        )

        parsed = parse_brokerage_csv(csv_path, broker_format=BrokerFormat.AUTO)
        assert parsed.detected_format == BrokerFormat.SCHWAB
        assert parsed.has_symbol_column is False
        assert len(parsed.rows) == 1
        assert parsed.rows[0].ticker == "VXUS"

        rc = run_cli(["import-csv", str(csv_path), "--config", str(config_path)])
        assert rc == 0
        cfg = load_portfolio(config_path)
        tickers = sorted(lot.ticker for lot in cfg.lots)
        # Old VXUS lot replaced by new 200-share VXUS lot; taxable VTI lot preserved!
        assert tickers == ["VTI", "VXUS"]
        vxus_lot = next(lot for lot in cfg.lots if lot.ticker == "VXUS")
        assert vxus_lot.shares == pytest.approx(200.0)
        assert vxus_lot.cost_basis_per_share == pytest.approx(65.50)

    def test_append_mode_deduplicates_without_removing_existing_lots(self, tmp_path: Path) -> None:
        config_path = tmp_path / "portfolio.json"
        assert run_cli(["init", "--config", str(config_path)]) == 0
        assert (
            run_cli(
                [
                    "add-lot",
                    "--config",
                    str(config_path),
                    "--account",
                    "taxable",
                    "--ticker",
                    "VXUS",
                    "--group",
                    "intl_total",
                    "--date",
                    "2026-04-15",
                    "--shares",
                    "150",
                    "--cost-basis",
                    "64.20",
                ]
            )
            == 0
        )

        csv_path = tmp_path / "lots.csv"
        csv_path.write_text(
            "Symbol,Acquired,Quantity,Cost Basis Per Share\n"
            "VXUS,2026-04-15,150.0,$64.20\n"
            "IXUS,2026-06-01,100.0,$66.00\n",
            encoding="utf-8",
        )
        rc = run_cli(
            [
                "import-csv",
                str(csv_path),
                "--config",
                str(config_path),
                "--mode",
                ImportMode.APPEND.value,
            ]
        )
        assert rc == 0
        cfg = load_portfolio(config_path)
        assert len(cfg.lots) == 2
        assert {lot.ticker for lot in cfg.lots} == {"VXUS", "IXUS"}

    def test_strict_mode_errors_on_unconfigured_tickers(self, tmp_path: Path) -> None:
        config_path = tmp_path / "portfolio.json"
        assert run_cli(["init", "--config", str(config_path)]) == 0

        csv_path = tmp_path / "unknown.csv"
        csv_path.write_text(
            "Symbol,Acquired,Quantity,Cost Basis Per Share\n"
            "AAPL,2026-04-15,10,$200.00\n",
            encoding="utf-8",
        )
        rc = run_cli(["import-csv", str(csv_path), "--config", str(config_path), "--strict"])
        assert rc == 1


class TestActivityHistoryImporters:
    def test_vanguard_ofx_two_section_ira_import_blocks_taxable_harvest(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        config_path = tmp_path / "portfolio.json"
        state_path = tmp_path / "state.json"
        assert run_cli(["init", "--config", str(config_path)]) == 0
        assert run_cli(["add-account", "vanguard_ira", "--type", "ira", "--config", str(config_path)]) == 0
        # Taxable VXUS lot at a harvestable loss
        assert (
            run_cli(
                [
                    "add-lot",
                    "--config",
                    str(config_path),
                    "--account",
                    "taxable",
                    "--ticker",
                    "VXUS",
                    "--group",
                    "intl_total",
                    "--date",
                    "2026-04-15",
                    "--shares",
                    "150",
                    "--cost-basis",
                    "64.20",
                ]
            )
            == 0
        )

        # Vanguard OfxDownload.csv format: Holdings table on top, Transactions table below
        csv_path = tmp_path / "OfxDownload.csv"
        csv_path.write_text(
            "Account Number,Investment Name,Symbol,Shares,Share Price,Total Value\n"
            "99999999,Vanguard Total Intl Stock Index Admiral,VTIAX,500.00,34.00,17000.00\n"
            "\n"
            "Account Number,Trade Date,Settlement Date,Transaction Type,Transaction Description,Investment Name,Symbol,Shares,Share Price,Principal Amount,Commissions and Fees,Net Amount,Accrued Interest,Account Type\n"
            "99999999,2026-11-20,2026-11-20,Reinvestment,Dividend Reinvestment,Vanguard Total Intl Stock Index Admiral,VTIAX,3.2500,33.50,108.88,0.00,-108.88,0.00,IRA\n"
            "99999999,2026-11-18,2026-11-18,Buy,Buy,Vanguard Total Stock Market Index Admiral,VTSAX,5.0000,140.00,700.00,0.00,-700.00,0.00,IRA\n"
            "99999999,2026-11-15,2026-11-15,Dividend,Dividend,Vanguard Total Intl Stock Index Admiral,VTIAX,0.0000,0.00,108.88,0.00,108.88,0.00,IRA\n"
            "99999999,2026-11-10,2026-11-10,Sell,Sell,Vanguard Total Intl Stock Index Admiral,VTIAX,-10.0000,34.00,-340.00,0.00,340.00,0.00,IRA\n"
            "99999999,2026-11-05,2026-11-05,Sweep in,Sweep in,Vanguard Federal Money Market,VMFXX,100.0000,1.00,100.00,0.00,-100.00,0.00,IRA\n",
            encoding="utf-8",
        )

        # Dry run first does not modify portfolio.json
        assert (
            run_cli(
                [
                    "import-activity",
                    str(csv_path),
                    "--account",
                    "vanguard_ira",
                    "--config",
                    str(config_path),
                    "--dry-run",
                ]
            )
            == 0
        )
        assert load_portfolio(config_path).activity_log == []

        # Real import
        assert (
            run_cli(
                [
                    "import-activity",
                    str(csv_path),
                    "--account",
                    "vanguard_ira",
                    "--config",
                    str(config_path),
                ]
            )
            == 0
        )
        cfg = load_portfolio(config_path)
        assert len(cfg.activity_log) == 2
        assert {(e.ticker, e.account, e.date.isoformat()) for e in cfg.activity_log} == {
            ("VTIAX", "vanguard_ira", "2026-11-20"),
            ("VTSAX", "vanguard_ira", "2026-11-18"),
        }

        # Re-importing the same CSV is idempotent (0 new entries added)
        assert (
            run_cli(
                [
                    "import-activity",
                    str(csv_path),
                    "--account",
                    "vanguard_ira",
                    "--config",
                    str(config_path),
                ]
            )
            == 0
        )
        assert len(load_portfolio(config_path).activity_log) == 2

        # Now `tlh status` on 2026-11-30 blocks taxable VXUS because of the IRA VTIAX DRIP on 2026-11-20!
        capsys.readouterr()
        assert (
            run_cli(
                ["status", "--config", str(config_path), "--state", str(state_path), "--date", "2026-11-30"],
                price_provider=FakePriceProvider({"VXUS": 58.0}),
            )
            == 0
        )
        status_out = capsys.readouterr().out
        assert "WASH_BLOCKED" in status_out
        assert "2026-12-21" in status_out

    def test_fidelity_and_schwab_activity_parsers_and_days_filter(self, tmp_path: Path) -> None:
        # Fidelity Accounts_History.csv
        fid_csv = tmp_path / "Accounts_History.csv"
        fid_csv.write_text(
            "\ufeffRun Date,Account,Action,Symbol,Security Description,Quantity,Price ($),Amount ($)\n"
            "11/22/2026,ROTH IRA,REINVESTMENT VANGUARD TOTAL INTL,VXUS,VANGUARD TOTAL INTL,1.5,60.00,-90.00\n"
            "11/22/2026,ROTH IRA,DIVIDEND RECEIVED VANGUARD TOTAL INTL,VXUS,VANGUARD TOTAL INTL,,0.00,90.00\n"
            "11/10/2026,ROTH IRA,YOU BOUGHT VTI,VTI,VANGUARD TOTAL STOCK,2.0,280.00,-560.00\n"
            "11/01/2026,ROTH IRA,YOU SOLD VTI,VTI,VANGUARD TOTAL STOCK,-2.0,285.00,570.00\n",
            encoding="utf-8",
        )
        fid_parsed = parse_activity_csv(fid_csv)
        assert fid_parsed.detected_format == BrokerFormat.FIDELITY
        assert [(r.ticker, r.date.isoformat()) for r in fid_parsed.rows] == [
            ("VXUS", "2026-11-22"),
            ("VTI", "2026-11-10"),
        ]

        # Schwab Transactions CSV with "as of" dates & paired Reinvest Dividend + Reinvest Shares
        schwab_csv = tmp_path / "Schwab_Transactions.csv"
        schwab_csv.write_text(
            "\"Transactions for account IRA ...1234\"\n"
            "\"Date\",\"Action\",\"Symbol\",\"Description\",\"Quantity\",\"Price\",\"Fees & Comm\",\"Amount\"\n"
            "\"11/15/2026 as of 11/14/2026\",\"Reinvest Shares\",\"IXUS\",\"ISHARES CORE MSCI\",\"2\",\"$62.00\",\"\",\"-$124.00\"\n"
            "\"11/15/2026 as of 11/14/2026\",\"Reinvest Dividend\",\"IXUS\",\"ISHARES CORE MSCI\",\"\",\"\",\"\",\"$124.00\"\n"
            "\"06/01/2026\",\"Buy\",\"VTI\",\"VANGUARD TOTAL STOCK\",\"3\",\"$275.00\",\"\",\"-$825.00\"\n",
            encoding="utf-8",
        )
        schwab_parsed = parse_activity_csv(schwab_csv)
        assert schwab_parsed.detected_format == BrokerFormat.SCHWAB
        assert len(schwab_parsed.rows) == 3

        # Import with --days 45 keeps only 2026-11-15 IXUS (deduplicated to 1 entry) and drops 2026-06-01 VTI
        config_path = tmp_path / "portfolio.json"
        assert run_cli(["init", "--config", str(config_path)]) == 0
        assert (
            run_cli(
                [
                    "import-activity",
                    str(schwab_csv),
                    "--account",
                    "ira",
                    "--config",
                    str(config_path),
                    "--days",
                    "45",
                    "--date",
                    "2026-11-30",
                ]
            )
            == 0
        )
        cfg = load_portfolio(config_path)
        assert len(cfg.activity_log) == 1
        assert cfg.activity_log[0].ticker == "IXUS"
        assert cfg.activity_log[0].date.isoformat() == "2026-11-15"

    def test_activity_sync_mode_preserves_loss_sales_and_other_accounts(self, tmp_path: Path) -> None:
        config_path = tmp_path / "portfolio.json"
        assert run_cli(["init", "--config", str(config_path)]) == 0
        # Seed a taxable loss_sale and an old IRA buy_or_drip
        assert (
            run_cli(
                [
                    "log-activity",
                    "--config",
                    str(config_path),
                    "--type",
                    "loss_sale",
                    "--group",
                    "intl_total",
                    "--ticker",
                    "VXUS",
                    "--account",
                    "taxable",
                    "--date",
                    "2026-11-10",
                ]
            )
            == 0
        )
        assert (
            run_cli(
                [
                    "log-activity",
                    "--config",
                    str(config_path),
                    "--type",
                    "buy_or_drip",
                    "--group",
                    "intl_total",
                    "--ticker",
                    "VTIAX",
                    "--account",
                    "ira",
                    "--date",
                    "2026-08-01",
                ]
            )
            == 0
        )

        # Sync IRA with a new CSV containing only a 2026-11-25 VTI buy
        csv_path = tmp_path / "ira_tx.csv"
        csv_path.write_text(
            "Trade Date,Transaction Type,Symbol,Shares\n"
            "2026-11-25,Buy,VTI,4\n",
            encoding="utf-8",
        )
        assert (
            run_cli(
                [
                    "import-activity",
                    str(csv_path),
                    "--account",
                    "ira",
                    "--mode",
                    "sync",
                    "--config",
                    str(config_path),
                ]
            )
            == 0
        )
        cfg = load_portfolio(config_path)
        # Old IRA buy_or_drip removed, new IRA buy added, taxable loss_sale preserved!
        assert [(e.type.value, e.account, e.ticker, e.date.isoformat()) for e in cfg.activity_log] == [
            ("loss_sale", "taxable", "VXUS", "2026-11-10"),
            ("buy_or_drip", "ira", "VTI", "2026-11-25"),
        ]

    def test_activity_parser_captures_interest_reinvestments_and_no_fee_purchases(
        self,
        tmp_path: Path,
    ) -> None:
        csv_path = tmp_path / "bond_and_etf_tx.csv"
        csv_path.write_text(
            "Trade Date,Action,Description,Symbol,Shares\n"
            "2026-11-20,Reinvest Interest,Bond Interest Reinvestment,VXUS,1.25\n"
            "2026-11-18,Purchase - No Fee,Commission Free Buy,VTI,2.0\n"
            "2026-11-15,Interest,Cash Interest Payment,VXUS,0\n"
            "2026-11-12,Account Fee,Annual Maintenance Fee,VXUS,\n"
            "2026-11-10,Sell,Sell Shares,VXUS,-5.0\n",
            encoding="utf-8",
        )
        parsed = parse_activity_csv(csv_path)
        assert [(r.ticker, r.date.isoformat()) for r in parsed.rows] == [
            ("VXUS", "2026-11-20"),
            ("VTI", "2026-11-18"),
        ]

    def test_brokerage_csv_skips_nan_and_infinity_values(self, tmp_path: Path) -> None:
        csv_path = tmp_path / "bad_nums.csv"
        csv_path.write_text(
            "Symbol,Acquired,Quantity,Cost Basis Per Share\n"
            "VXUS,2026-04-15,NaN,$64.20\n"
            "VTI,2026-04-15,10,Infinity\n"
            "IXUS,2026-04-15,25,$65.00\n",
            encoding="utf-8",
        )
        parsed = parse_brokerage_csv(csv_path)
        assert [r.ticker for r in parsed.rows] == ["IXUS"]
        assert parsed.skipped_rows == 2


class TestNotificationSecurity:
    def test_ntfy_redacts_secret_topic_in_errors_and_dry_run_and_validates_scheme(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        import requests

        from tlh.notify import send_ntfy_alert

        secret = "super-secret-ntfy-topic-98765"
        with patch(
            "tlh.notify.requests.post",
            side_effect=requests.ConnectionError(f"Failed connecting to https://ntfy.sh/{secret}"),
        ):
            with pytest.raises(NotifyError) as exc_info:
                send_ntfy_alert(
                    server="https://ntfy.sh",
                    topic=secret,
                    title="Alert",
                    body="Body",
                    dry_run=False,
                )
        assert secret not in str(exc_info.value)
        assert "<redacted>" in str(exc_info.value)

        # Dry-run dispatch should not print the raw secret topic
        config_path = tmp_path / "portfolio.json"
        assert run_cli(["init", "--config", str(config_path)]) == 0
        cfg = load_portfolio(config_path)
        monkeypatch.setenv("TLH_NTFY_TOPIC", secret)
        capsys.readouterr()
        dispatch_alerts(cfg, "Title", "Body", dry_run=True)
        dry_out = capsys.readouterr().out
        assert secret not in dry_out
        assert "<redacted>" in dry_out

        # Non-http(s) server schemes and malformed topics are rejected
        with pytest.raises(NotifyError, match="http:// or https://"):
            send_ntfy_alert(
                server="file:///etc/passwd",
                topic=secret,
                title="Alert",
                body="Body",
                dry_run=False,
            )
        with pytest.raises(NotifyError, match="http:// or https://"):
            send_gotify_alert(
                url="ftp://gotify.internal",
                token="AppToken123",
                title="Alert",
                body="Body",
                dry_run=False,
            )
        with pytest.raises(NotifyError, match="whitespace or '/'"):
            send_ntfy_alert(
                server="https://ntfy.sh",
                topic="bad/topic",
                title="Alert",
                body="Body",
                dry_run=False,
            )
