"""Tests for storage validation, notifications, and CLI subcommands."""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tlh.cli import run_cli
from tlh.notify import NotifyError, send_ntfy_alert
from tlh.storage import ConfigError, load_portfolio, load_state


class FakePriceProvider:
    def __init__(self, prices: dict[str, float]) -> None:
        self._prices = {k.upper(): v for k, v in prices.items()}

    def get_latest_closes(self, tickers: Iterable[str]) -> dict[str, float]:
        return {t.upper(): self._prices[t.upper()] for t in tickers if t.upper() in self._prices}


def test_example_portfolio_file_is_valid() -> None:
    repo_example = Path(__file__).resolve().parent.parent / "portfolio.example.json"
    cfg = load_portfolio(repo_example)
    assert cfg.thresholds.threshold_mode.value == "both"
    assert len(cfg.lots) == 2
    assert len(cfg.activity_log) == 2


def test_init_creates_empty_lots_and_no_overwrite_without_force(tmp_path: Path) -> None:
    config_path = tmp_path / "portfolio.json"
    assert run_cli(["init", "--config", str(config_path)]) == 0
    assert config_path.exists()
    assert load_portfolio(config_path).lots == []

    # Refuses overwrite without --force
    assert run_cli(["init", "--config", str(config_path)]) == 1

    # Succeeds with --force
    assert run_cli(["init", "--config", str(config_path), "--force"]) == 0


def test_storage_validation_errors(tmp_path: Path) -> None:
    bad_path = tmp_path / "bad.json"
    bad_path.write_text(
        json.dumps(
            {
                "ntfy_topic": "abc",
                "groups": {"intl_total": {"identical": ["VXUS"], "partners": ["IXUS"]}},
                "lots": [
                    {
                        "id": "lot_01",
                        "account": "taxable",
                        "ticker": "UNKNOWN",
                        "group": "intl_total",
                        "purchase_date": "2026-01-01",
                        "shares": 10,
                        "cost_basis_per_share": 50,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="not listed in groups.intl_total"):
        load_portfolio(bad_path)


def test_cli_add_lot_log_activity_check_and_harvest_workflow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = tmp_path / "portfolio.json"
    state_path = tmp_path / "state.json"

    assert run_cli(["init", "--config", str(config_path)]) == 0

    # Add two taxable lots (VXUS and VTI)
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
    rc = run_cli(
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
            "2025-05-01",
            "--shares",
            "50",
            "--cost-basis",
            "280.0",
        ]
    )
    assert rc == 0
    cfg = load_portfolio(config_path)
    assert [lot.id for lot in cfg.lots] == ["lot_01", "lot_02"]

    # Dry-run check with big drops on both lots -> prints grouped alert, does not write state.json
    provider = FakePriceProvider({"VXUS": 58.0, "VTI": 250.0})
    rc = run_cli(
        [
            "check",
            "--config",
            str(config_path),
            "--state",
            str(state_path),
            "--dry-run",
            "--date",
            "2026-11-30",
        ],
        price_provider=provider,
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "DRY RUN" in out
    assert "Buy IXUS" in out
    assert "Buy ITOT" in out
    assert not state_path.exists()

    # Real check using TLH_NTFY_TOPIC env var and mocked requests.post
    monkeypatch.setenv("TLH_NTFY_TOPIC", "my-unguessable-secret-topic")
    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    with patch("tlh.notify.requests.post", return_value=mock_resp) as mock_post:
        rc = run_cli(
            [
                "check",
                "--config",
                str(config_path),
                "--state",
                str(state_path),
                "--date",
                "2026-11-30",
            ],
            price_provider=provider,
        )
        assert rc == 0
        assert mock_post.call_count == 1
        called_url = mock_post.call_args.args[0]
        assert called_url == "https://ntfy.sh/my-unguessable-secret-topic"

    assert state_path.exists()
    state = load_state(state_path)
    assert set(state.alerts.keys()) == {"lot_01", "lot_02"}

    # Running check again same day suppresses alerts due to cooldown
    with patch("tlh.notify.requests.post", return_value=mock_resp) as mock_post:
        rc = run_cli(
            [
                "check",
                "--config",
                str(config_path),
                "--state",
                str(state_path),
                "--date",
                "2026-11-30",
            ],
            price_provider=provider,
        )
        assert rc == 0
        assert mock_post.call_count == 0

    # Harvest lot_01 into IXUS -> removes lot_01, appends loss_sale, adds lot_03, clears lot_01 alert
    rc = run_cli(
        [
            "harvest",
            "lot_01",
            "--config",
            str(config_path),
            "--state",
            str(state_path),
            "--date",
            "2026-11-30",
            "--replacement",
            "IXUS",
            "--replacement-shares",
            "140",
            "--replacement-price",
            "62.10",
        ]
    )
    assert rc == 0
    cfg_after = load_portfolio(config_path)
    assert [lot.id for lot in cfg_after.lots] == ["lot_02", "lot_03"]
    assert cfg_after.lots[1].ticker == "IXUS"
    assert len(cfg_after.activity_log) == 1
    assert cfg_after.activity_log[0].type.value == "loss_sale"
    assert cfg_after.activity_log[0].ticker == "VXUS"
    assert cfg_after.activity_log[0].replacement_ticker == "IXUS"

    state_after = load_state(state_path)
    assert "lot_01" not in state_after.alerts
    assert "lot_02" in state_after.alerts

    # Log an IRA DRIP activity and verify status displays active wash-sale windows without mutating state
    rc = run_cli(
        [
            "log-activity",
            "--config",
            str(config_path),
            "--type",
            "buy_or_drip",
            "--group",
            "us_total",
            "--ticker",
            "VTI",
            "--account",
            "ira",
            "--date",
            "2026-11-25",
        ]
    )
    assert rc == 0

    rc = run_cli(
        [
            "status",
            "--config",
            str(config_path),
            "--state",
            str(state_path),
            "--date",
            "2026-11-30",
        ],
        price_provider=FakePriceProvider({"VTI": 250.0, "IXUS": 62.10}),
    )
    assert rc == 0
    status_out = capsys.readouterr().out
    assert "WASH_BLOCKED" in status_out
    assert "Active 30-day wash-sale windows:" in status_out
    assert "loss_sale" in status_out


def test_partial_harvest_reduces_lot_shares(tmp_path: Path) -> None:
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

    rc = run_cli(
        [
            "harvest",
            "lot_01",
            "--config",
            str(config_path),
            "--state",
            str(state_path),
            "--date",
            "2026-11-30",
            "--shares",
            "50",
            "--replacement",
            "IXUS",
        ]
    )
    assert rc == 0
    cfg = load_portfolio(config_path)
    assert len(cfg.lots) == 1
    assert cfg.lots[0].id == "lot_01"
    assert cfg.lots[0].shares == pytest.approx(100.0)


def test_remove_lot_deletes_lot_and_clears_alert_state(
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

    # Trigger an alert so lot_01 is recorded in state.json
    monkeypatch.setenv("TLH_NTFY_TOPIC", "secret-topic")
    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    with patch("tlh.notify.requests.post", return_value=mock_resp):
        assert (
            run_cli(
                ["check", "--config", str(config_path), "--state", str(state_path), "--date", "2026-11-30"],
                price_provider=FakePriceProvider({"VXUS": 58.0}),
            )
            == 0
        )
    assert "lot_01" in load_state(state_path).alerts

    # Remove lot_01 -> gone from portfolio.json AND state.json
    assert run_cli(["remove-lot", "lot_01", "--config", str(config_path), "--state", str(state_path)]) == 0
    assert load_portfolio(config_path).lots == []
    assert "lot_01" not in load_state(state_path).alerts

    # Removing non-existent lot returns error exit code 1
    assert run_cli(["remove-lot", "lot_99", "--config", str(config_path), "--state", str(state_path)]) == 1


def test_notify_rejects_placeholder_topic_when_not_dry_run() -> None:
    with pytest.raises(NotifyError, match="ntfy_topic is not configured"):
        send_ntfy_alert(
            server="https://ntfy.sh",
            topic="replace-with-unguessable-topic",
            title="Test",
            body="Body",
            dry_run=False,
        )


def test_multiple_named_taxable_and_401k_accounts_workflow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = tmp_path / "portfolio.json"
    state_path = tmp_path / "state.json"
    assert run_cli(["init", "--config", str(config_path)]) == 0

    # Register multiple taxable and tax-advantaged accounts
    assert run_cli(["add-account", "fidelity_taxable", "--type", "taxable", "--config", str(config_path)]) == 0
    assert run_cli(["add-account", "schwab_joint", "--type", "taxable", "--config", str(config_path)]) == 0
    assert run_cli(["add-account", "work_401k", "--type", "401k", "--config", str(config_path)]) == 0

    # Unknown account is rejected with helpful message
    assert (
        run_cli(
            [
                "add-lot",
                "--config",
                str(config_path),
                "--account",
                "typo_account",
                "--ticker",
                "VTI",
                "--group",
                "us_total",
                "--date",
                "2025-05-01",
                "--shares",
                "20",
                "--cost-basis",
                "280.0",
            ]
        )
        == 1
    )

    # Add taxable lots in two separate named taxable accounts + a VXUS lot + a 401k blocker lot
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
                "fidelity_taxable",
                "--ticker",
                "VTI",
                "--group",
                "us_total",
                "--date",
                "2025-05-01",
                "--shares",
                "40",
                "--cost-basis",
                "285.0",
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
                "schwab_joint",
                "--ticker",
                "VTI",
                "--group",
                "us_total",
                "--date",
                "2025-04-01",
                "--shares",
                "50",
                "--cost-basis",
                "290.0",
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
                "work_401k",
                "--ticker",
                "VXUS",
                "--group",
                "intl_total",
                "--date",
                "2026-11-20",
                "--shares",
                "20",
                "--cost-basis",
                "60.0",
            ]
        )
        == 0
    )

    # Syncing Fidelity CSV only affects fidelity_taxable, leaving schwab_joint untouched
    csv_path = tmp_path / "fidelity.csv"
    csv_path.write_text(
        "Symbol,Acquired,Quantity,Cost Basis Per Share\n"
        "VTI,2025-05-01,40,$285.00\n",
        encoding="utf-8",
    )
    assert (
        run_cli(
            [
                "import-csv",
                str(csv_path),
                "--config",
                str(config_path),
                "--account",
                "fidelity_taxable",
            ]
        )
        == 0
    )
    cfg = load_portfolio(config_path)
    accounts_present = {lot.account for lot in cfg.lots}
    assert {"fidelity_taxable", "schwab_joint", "work_401k"}.issubset(accounts_present)

    # Both fidelity_taxable and schwab_joint VTI lots are ALERTABLE; lot_01 VXUS is blocked by work_401k!
    provider = FakePriceProvider({"VTI": 260.0, "VXUS": 58.0})
    assert (
        run_cli(
            [
                "check",
                "--dry-run",
                "--config",
                str(config_path),
                "--state",
                str(state_path),
                "--date",
                "2026-11-30",
            ],
            price_provider=provider,
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "fidelity_taxable" in out
    assert "schwab_joint" in out
    assert "work_401k" in out
    assert "WASH_BLOCKED" in out

    # Harvesting a 401k lot is rejected; harvesting a named taxable lot succeeds
    lot_401k = next(lot.id for lot in cfg.lots if lot.account == "work_401k")
    lot_schwab = next(lot.id for lot in cfg.lots if lot.account == "schwab_joint")
    assert run_cli(["harvest", lot_401k, "--config", str(config_path), "--state", str(state_path)]) == 1
    assert (
        run_cli(
            [
                "harvest",
                lot_schwab,
                "--config",
                str(config_path),
                "--state",
                str(state_path),
                "--date",
                "2026-11-30",
                "--replacement",
                "ITOT",
            ]
        )
        == 0
    )

    # Test-notify dispatches to Gotify when configured
    monkeypatch.delenv("TLH_NTFY_TOPIC", raising=False)
    monkeypatch.setenv("TLH_GOTIFY_URL", "https://gotify.internal")
    monkeypatch.setenv("TLH_GOTIFY_TOKEN", "secret-token")
    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    with patch("tlh.notify.requests.post", return_value=mock_resp) as mock_post:
        assert run_cli(["test-notify", "--config", str(config_path)]) == 0
        assert mock_post.call_count == 1
        assert mock_post.call_args.kwargs["json"]["title"] == "TLH Test Notification"


def test_status_hides_below_threshold_gains_by_default_and_shows_with_all(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = tmp_path / "portfolio.json"
    state_path = tmp_path / "state.json"
    assert run_cli(["init", "--config", str(config_path)]) == 0

    # lot_01: VTI gain (hidden by default)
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
                "2023-01-10",
                "--shares",
                "10",
                "--cost-basis",
                "200.0",
            ]
        )
        == 0
    )
    # lot_02: VXUS small loss below threshold (STILL visible by default!)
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
                "2026-08-01",
                "--shares",
                "5",
                "--cost-basis",
                "65.0",
            ]
        )
        == 0
    )
    capsys.readouterr()

    provider = FakePriceProvider({"VTI": 300.0, "VXUS": 62.0})
    assert (
        run_cli(
            ["status", "--config", str(config_path), "--state", str(state_path), "--date", "2026-11-30"],
            price_provider=provider,
        )
        == 0
    )
    default_out = capsys.readouterr().out
    assert "lot_02" in default_out
    assert "lot_01" not in default_out
    assert "1 gain lot hidden (--all)" in default_out

    assert (
        run_cli(
            ["status", "--all", "--config", str(config_path), "--state", str(state_path), "--date", "2026-11-30"],
            price_provider=provider,
        )
        == 0
    )
    all_out = capsys.readouterr().out
    assert "lot_01" in all_out
    assert "lot_02" in all_out
    assert "GAIN" in all_out
    assert "Unrealized gain" in all_out
    assert "hidden" not in all_out


def test_cli_aggregate_bundle_alert_and_multi_lot_harvest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path = tmp_path / "portfolio.json"
    state_path = tmp_path / "state.json"
    assert run_cli(["init", "--config", str(config_path)]) == 0

    # Add 3 small VXUS lots: each -$200 (-8%), below $500 individually, -$600 (-8%) combined!
    for dt in ("2026-07-01", "2026-08-01", "2026-09-01"):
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
                    dt,
                    "--shares",
                    "25",
                    "--cost-basis",
                    "100.0",
                ]
            )
            == 0
        )

    monkeypatch.delenv("TLH_NTFY_TOPIC", raising=False)
    monkeypatch.setenv("TLH_GOTIFY_URL", "https://gotify.internal")
    monkeypatch.setenv("TLH_GOTIFY_TOKEN", "secret-token")

    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    with patch("tlh.notify.requests.post", return_value=mock_resp) as mock_post:
        assert (
            run_cli(
                ["check", "--config", str(config_path), "--state", str(state_path), "--date", "2026-11-30"],
                price_provider=FakePriceProvider({"VXUS": 92.0}),
            )
            == 0
        )
        assert mock_post.call_count == 1
        payload = mock_post.call_args.kwargs["json"]
        assert "3 lots bundled" in payload["message"]
        assert "Buy IXUS" in payload["message"]
        assert "-$600.00" in payload["message"]

    assert "agg:taxable:VXUS" in load_state(state_path).alerts

    # Harvest all 3 bundled lots in a single command
    assert (
        run_cli(
            [
                "harvest",
                "lot_01",
                "lot_02",
                "lot_03",
                "--config",
                str(config_path),
                "--state",
                str(state_path),
                "--date",
                "2026-11-30",
                "--replacement",
                "IXUS",
                "--replacement-shares",
                "75",
                "--replacement-price",
                "92.0",
            ]
        )
        == 0
    )
    cfg = load_portfolio(config_path)
    assert len(cfg.lots) == 1
    assert cfg.lots[0].ticker == "IXUS"
    assert len(cfg.activity_log) == 1
    assert cfg.activity_log[0].type.value == "loss_sale"
    assert "agg:taxable:VXUS" not in load_state(state_path).alerts


def test_harvest_rejects_identical_replacement_ticker(tmp_path: Path) -> None:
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
                "2026-01-01",
                "--shares",
                "100",
                "--cost-basis",
                "100.0",
            ]
        )
        == 0
    )

    # Harvesting VXUS into substantially identical VTIAX or VXUS itself must be rejected
    for bad_replacement in ("VTIAX", "VXUS"):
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
                    "2026-11-30",
                    "--replacement",
                    bad_replacement,
                ]
            )
            == 1
        )

    # Partner harvest (VXUS -> IXUS) succeeds, and cycling back (IXUS -> VXUS) also succeeds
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
                "2026-10-01",
                "--replacement",
                "IXUS",
                "--replacement-shares",
                "100",
                "--replacement-price",
                "90.0",
            ]
        )
        == 0
    )
    rep_lot_id = load_portfolio(config_path).lots[0].id
    assert (
        run_cli(
            [
                "harvest",
                rep_lot_id,
                "--config",
                str(config_path),
                "--state",
                str(state_path),
                "--date",
                "2026-11-30",
                "--replacement",
                "VXUS",
            ]
        )
        == 0
    )


def test_storage_and_cli_reject_non_finite_numbers(tmp_path: Path) -> None:
    nan_path = tmp_path / "nan.json"
    nan_path.write_text(
        '{"ntfy_topic":"abc","groups":{"intl_total":{"identical":["VXUS"],"partners":["IXUS"]}},'
        '"lots":[{"id":"lot_01","account":"taxable","ticker":"VXUS","group":"intl_total",'
        '"purchase_date":"2026-01-01","shares":NaN,"cost_basis_per_share":50}]}',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="finite"):
        load_portfolio(nan_path)

    inf_path = tmp_path / "inf.json"
    inf_path.write_text(
        '{"ntfy_topic":"abc","groups":{"intl_total":{"identical":["VXUS"],"partners":["IXUS"]}},'
        '"thresholds":{"min_loss_dollars":Infinity}}',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="finite"):
        load_portfolio(inf_path)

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
                "2026-01-01",
                "--shares",
                "nan",
                "--cost-basis",
                "60.0",
            ]
        )
        == 1
    )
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
                "2026-01-01",
                "--shares",
                "10",
                "--cost-basis",
                "inf",
            ]
        )
        == 1
    )


def test_harvest_does_not_reuse_removed_lot_id_and_import_csv_prunes_state(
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
                "2026-01-01",
                "--shares",
                "100",
                "--cost-basis",
                "100.0",
            ]
        )
        == 0
    )

    # Harvest the only lot (lot_01) into IXUS -> replacement lot must get fresh ID lot_02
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
                "2026-10-01",
                "--replacement",
                "IXUS",
                "--replacement-shares",
                "100",
                "--replacement-price",
                "90.0",
            ]
        )
        == 0
    )
    assert [lot.id for lot in load_portfolio(config_path).lots] == ["lot_02"]

    # Alert lot_02 so it is recorded in state.json
    monkeypatch.setenv("TLH_NTFY_TOPIC", "secret-topic")
    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    with patch("tlh.notify.requests.post", return_value=mock_resp):
        assert (
            run_cli(
                ["check", "--config", str(config_path), "--state", str(state_path), "--date", "2026-11-30"],
                price_provider=FakePriceProvider({"IXUS": 80.0}),
            )
            == 0
        )
    assert "lot_02" in load_state(state_path).alerts

    # Sync CSV replacing IXUS with VTI removes lot_02 from both portfolio.json and state.json
    csv_path = tmp_path / "lots.csv"
    csv_path.write_text(
        "Symbol,Acquired,Quantity,Cost Basis Per Share\n"
        "VTI,2025-01-01,50,$300.00\n",
        encoding="utf-8",
    )
    assert (
        run_cli(
            [
                "import-csv",
                str(csv_path),
                "--config",
                str(config_path),
                "--state",
                str(state_path),
            ]
        )
        == 0
    )
    assert "lot_02" not in load_state(state_path).alerts


def test_activity_log_rejects_ticker_outside_configured_group(tmp_path: Path) -> None:
    bad_act_path = tmp_path / "bad_act.json"
    bad_act_path.write_text(
        json.dumps(
            {
                "ntfy_topic": "abc",
                "groups": {"intl_total": {"identical": ["VXUS"], "partners": ["IXUS"]}},
                "activity_log": [
                    {
                        "type": "buy_or_drip",
                        "group": "intl_total",
                        "ticker": "VXSU",
                        "account": "ira",
                        "date": "2026-11-20",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="not listed in groups.intl_total"):
        load_portfolio(bad_act_path)

    bad_rep_path = tmp_path / "bad_rep.json"
    bad_rep_path.write_text(
        json.dumps(
            {
                "ntfy_topic": "abc",
                "groups": {"intl_total": {"identical": ["VXUS"], "partners": ["IXUS"]}},
                "activity_log": [
                    {
                        "type": "loss_sale",
                        "group": "intl_total",
                        "ticker": "VXUS",
                        "replacement_ticker": "VTI",
                        "account": "taxable",
                        "date": "2026-11-20",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="replacement_ticker"):
        load_portfolio(bad_rep_path)

    config_path = tmp_path / "portfolio.json"
    assert run_cli(["init", "--config", str(config_path)]) == 0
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
                "VTI",
                "--account",
                "ira",
                "--date",
                "2026-11-20",
            ]
        )
        == 1
    )


def test_check_displays_wash_blocked_below_threshold_without_sending_alert(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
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
                "2026-08-01",
                "--shares",
                "5",
                "--cost-basis",
                "100.0",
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
                "2026-11-15",
            ]
        )
        == 0
    )
    capsys.readouterr()

    # Without any notification provider configured, check succeeds without triggering alerts,
    # while still displaying the lot as WASH_BLOCKED with the below-threshold note.
    rc = run_cli(
        [
            "check",
            "--config",
            str(config_path),
            "--state",
            str(state_path),
            "--date",
            "2026-11-30",
        ],
        price_provider=FakePriceProvider({"VXUS": 96.0}),
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "WASH_BLOCKED" in out
    assert "VTIAX" in out
    assert "below threshold" in out
    assert "1 wash-blocked" in out
    assert "No new harvest alerts or wash-sale warnings triggered." in out
    assert "Aggregated Losing Positions (Account + Ticker)" in out
    assert "(lot_01)" in out


def test_wash_blocked_below_threshold_uses_dim_status_style() -> None:
    from datetime import date

    from rich.console import Console

    from tlh.display import _status_style, render_aggregate_report, render_lot_report
    from tlh.models import AggregateEvaluation, LotEvaluation, LotStatus, TaxLot

    assert _status_style(LotStatus.WASH_BLOCKED, meets_threshold=True) == "bold red"
    assert _status_style(LotStatus.WASH_BLOCKED, meets_threshold=False) == "dim red"
    assert _status_style(LotStatus.BELOW_THRESHOLD, meets_threshold=False) == "dim"
    assert _status_style(LotStatus.GAIN, meets_threshold=False) == "dim green"

    lot = TaxLot("lot_01", "taxable", "VXUS", "intl_total", date(2026, 8, 1), 5.0, 100.0)
    ev_below = LotEvaluation(
        lot=lot,
        status=LotStatus.WASH_BLOCKED,
        current_price=96.0,
        market_value=480.0,
        unrealized_pnl=-20.0,
        loss_dollars=20.0,
        loss_percent=4.0,
        reason="Blocked by VTIAX; safe on 2026-12-16; below threshold",
        safe_on_date=date(2026, 12, 16),
        meets_threshold=False,
    )
    agg_below = AggregateEvaluation(
        key="agg:taxable:VXUS",
        account="taxable",
        ticker="VXUS",
        group="intl_total",
        lots=(lot,),
        status=LotStatus.WASH_BLOCKED,
        current_price=96.0,
        total_shares=5.0,
        total_cost_basis=500.0,
        total_market_value=480.0,
        loss_dollars=20.0,
        loss_percent=4.0,
        reason="Blocked by VTIAX; safe on 2026-12-16; below threshold",
        safe_on_date=date(2026, 12, 16),
        meets_threshold=False,
    )

    con = Console(force_terminal=True, color_system="truecolor", width=160, record=True)
    render_lot_report([ev_below], date(2026, 11, 30), console=con)
    render_aggregate_report([agg_below], console=con)
    ansi = con.export_text(styles=True)
    # ANSI dim red (\x1b[2;31m) used rather than bold red (\x1b[1;31m) for below-threshold wash-blocked
    assert "\x1b[2;31mWASH_BLOCKED" in ansi
    assert "\x1b[2;31m1 wash-blocked" in ansi
    assert "\x1b[1;31mWASH_BLOCKED" not in ansi
    assert "\x1b[1;31m1 wash-blocked" not in ansi
