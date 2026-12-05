"""Tests for hexagonal ports, adapters, and pure in-memory application use cases."""

from __future__ import annotations

from collections.abc import Iterable
from copy import deepcopy
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tlh.app import (
    add_account,
    add_lot,
    log_activity,
    record_harvest,
    remove_lot,
    run_check,
    run_test_notify,
)
from tlh.cli import run_cli
from tlh.models import (
    AccountConfig,
    AccountType,
    ActivityType,
    GotifyConfig,
    LotStatus,
    PortfolioConfig,
    State,
    Thresholds,
    TickerGroup,
)
from tlh.notify import (
    CompositeNotifier,
    GotifyNotifier,
    NotifyError,
    NtfyNotifier,
    build_notifier,
)
from tlh.ports import NotificationMessage
from tlh.storage import JsonPortfolioStore, JsonStateStore


class InMemoryPortfolioStore:
    def __init__(self, config: PortfolioConfig | None = None) -> None:
        self._config = deepcopy(config) if config is not None else None
        self.save_count = 0

    @property
    def location(self) -> str:
        return "memory://portfolio"

    def load(self) -> PortfolioConfig:
        assert self._config is not None
        return deepcopy(self._config)

    def save(self, config: PortfolioConfig) -> None:
        self._config = deepcopy(config)
        self.save_count += 1

    def init(self, force: bool = False) -> str:
        if self._config is not None and not force:
            raise FileExistsError("Already initialized")
        self._config = _starter_config()
        return self.location


class InMemoryStateStore:
    def __init__(self, state: State | None = None) -> None:
        self._state = deepcopy(state) if state is not None else None
        self.save_count = 0

    def load(self) -> State:
        return deepcopy(self._state) if self._state is not None else State()

    def save(self, state: State) -> None:
        self._state = deepcopy(state)
        self.save_count += 1

    def exists(self) -> bool:
        return self._state is not None


class InMemoryPriceProvider:
    def __init__(self, prices: dict[str, float]) -> None:
        self._prices = {k.upper(): v for k, v in prices.items()}

    def get_latest_closes(self, tickers: Iterable[str]) -> dict[str, float]:
        return {t.upper(): self._prices[t.upper()] for t in tickers if t.upper() in self._prices}


class RecordingNotifier:
    def __init__(self, provider_name: str = "fake") -> None:
        self._name = provider_name
        self.sent: list[NotificationMessage] = []

    @property
    def name(self) -> str:
        return self._name

    def targets(self) -> list[str]:
        return [f"Fake ({self._name})"]

    def send(self, message: NotificationMessage) -> list[str]:
        self.sent.append(message)
        return [self._name]


def _starter_config() -> PortfolioConfig:
    return PortfolioConfig(
        ntfy_topic="",
        thresholds=Thresholds(),
        accounts={
            "taxable": AccountConfig(AccountType.TAXABLE),
            "ira": AccountConfig(AccountType.IRA),
        },
        groups={
            "intl_total": TickerGroup(identical=("VXUS", "VTIAX"), partners=("IXUS", "VEU")),
            "us_total": TickerGroup(identical=("VTI", "VTSAX"), partners=("ITOT", "SCHB")),
        },
    )


class TestInMemoryUseCases:
    def test_full_lifecycle_runs_without_disk_or_network(self) -> None:
        p_store = InMemoryPortfolioStore(_starter_config())
        s_store = InMemoryStateStore()
        prices = InMemoryPriceProvider({"VXUS": 58.0, "IXUS": 62.0})
        notifier = RecordingNotifier("slack-fake")

        add_account(portfolio_store=p_store, name="roth", account_type=AccountType.ROTH_IRA)
        lot = add_lot(
            portfolio_store=p_store,
            account="taxable",
            ticker="VXUS",
            group_name="intl_total",
            purchase_date=date(2026, 4, 15),
            shares=150.0,
            cost_basis=64.20,
        )
        assert lot.id == "lot_01"

        # Dry run prepares notification + targets without sending or saving state
        dry = run_check(
            portfolio_store=p_store,
            state_store=s_store,
            price_provider=prices,
            as_of_date=date(2026, 11, 30),
            notifier=notifier,
            dry_run=True,
        )
        assert dry.notification is not None
        assert dry.notification_targets == ["Fake (slack-fake)"]
        assert dry.sent_providers == []
        assert notifier.sent == []
        assert s_store.save_count == 0

        # Real run sends notification via port and persists cooldown state
        live = run_check(
            portfolio_store=p_store,
            state_store=s_store,
            price_provider=prices,
            as_of_date=date(2026, 11, 30),
            notifier=notifier,
            dry_run=False,
        )
        assert live.sent_providers == ["slack-fake"]
        assert len(notifier.sent) == 1
        assert "Buy IXUS" in notifier.sent[0].body
        assert "lot_01" in s_store.load().alerts

        # Harvest updates portfolio store and clears alert from state store
        harvest = record_harvest(
            portfolio_store=p_store,
            state_store=s_store,
            lot_ids=["lot_01"],
            sale_date=date(2026, 11, 30),
            replacement="IXUS",
            replacement_shares=140.0,
            replacement_price=62.0,
        )
        assert "Removed lot lot_01" in harvest.lot_action
        assert [item.ticker for item in p_store.load().lots] == ["IXUS"]
        assert "lot_01" not in s_store.load().alerts

        # Log activity and remove replacement lot
        entry = log_activity(
            portfolio_store=p_store,
            activity_type=ActivityType.BUY_OR_DRIP,
            group_name="intl_total",
            ticker="VTIAX",
            account="roth",
            event_date=date(2026, 12, 1),
        )
        assert entry.account == "roth"

        removed = remove_lot(portfolio_store=p_store, state_store=s_store, lot_id="lot_02")
        assert removed.id == "lot_02"
        assert p_store.load().lots == []

    def test_run_test_notify_uses_injected_notifier(self) -> None:
        p_store = InMemoryPortfolioStore(_starter_config())
        notifier = RecordingNotifier("custom")

        dry = run_test_notify(portfolio_store=p_store, notifier=notifier, dry_run=True)
        assert dry.targets == ["Fake (custom)"]
        assert notifier.sent == []

        live = run_test_notify(portfolio_store=p_store, notifier=notifier, dry_run=False)
        assert live.sent_providers == ["custom"]
        assert len(notifier.sent) == 1
        assert live.message.title == "TLH Test Notification"

    def test_run_cli_accepts_all_injected_ports(self, capsys: pytest.CaptureFixture[str]) -> None:
        p_store = InMemoryPortfolioStore(_starter_config())
        s_store = InMemoryStateStore()
        prices = InMemoryPriceProvider({"VXUS": 58.0})
        notifier = RecordingNotifier("custom-port")

        add_lot(
            portfolio_store=p_store,
            account="taxable",
            ticker="VXUS",
            group_name="intl_total",
            purchase_date=date(2026, 4, 15),
            shares=150.0,
            cost_basis=64.20,
        )

        rc = run_cli(
            ["check", "--date", "2026-11-30"],
            price_provider=prices,
            portfolio_store=p_store,
            state_store=s_store,
            notifier=notifier,
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert "custom-port" in out
        assert len(notifier.sent) == 1
        assert "lot_01" in s_store.load().alerts

        # Status via injected ports is read-only
        rc_status = run_cli(
            ["status", "--date", "2026-11-30"],
            price_provider=prices,
            portfolio_store=p_store,
            state_store=s_store,
            notifier=notifier,
        )
        assert rc_status == 0
        assert len(notifier.sent) == 1


class TestAdapters:
    def test_json_storage_adapters_round_trip(self, tmp_path: Path) -> None:
        p_store = JsonPortfolioStore(tmp_path / "portfolio.json")
        s_store = JsonStateStore(tmp_path / "state.json")

        created = p_store.init()
        assert created == str(tmp_path / "portfolio.json")
        with pytest.raises(FileExistsError):
            p_store.init(force=False)

        cfg = p_store.load()
        assert cfg.lots == []

        assert s_store.exists() is False
        assert s_store.load().alerts == {}
        s_store.save(State(last_run_date=date(2026, 12, 5)))
        assert s_store.exists() is True
        assert s_store.load().last_run_date == date(2026, 12, 5)

    def test_composite_notifier_fans_out_and_rejects_empty(self) -> None:
        empty = CompositeNotifier([])
        assert empty.targets() == []
        with pytest.raises(NotifyError, match="No notification provider"):
            empty.send(NotificationMessage("Title", "Body"))

        n1 = RecordingNotifier("gotify")
        n2 = RecordingNotifier("ntfy")
        composite = CompositeNotifier([n1, n2])
        assert composite.targets() == ["Fake (gotify)", "Fake (ntfy)"]
        sent = composite.send(NotificationMessage("Hello", "World"))
        assert sent == ["gotify", "ntfy"]
        assert len(n1.sent) == 1 and len(n2.sent) == 1

    def test_build_notifier_constructs_gotify_and_ntfy_adapters(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("TLH_GOTIFY_URL", raising=False)
        monkeypatch.delenv("TLH_GOTIFY_TOKEN", raising=False)
        monkeypatch.delenv("TLH_NTFY_TOPIC", raising=False)

        cfg = _starter_config()
        cfg.ntfy_topic = "secret-topic-xyz"
        cfg.gotify = GotifyConfig(url="https://gotify.internal", token="app-token-xyz", priority=7)

        notifier = build_notifier(cfg)
        targets = notifier.targets()
        assert len(targets) == 2
        assert "https://gotify.internal/message" in targets[0]
        assert "app-token-xyz" not in targets[0]
        assert "secret-topic-xyz" not in targets[1]

        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        with patch("tlh.notify.requests.post", return_value=mock_resp) as mock_post:
            providers = notifier.send(NotificationMessage("Alert", "Details"))
            assert providers == ["gotify", "ntfy"]
            assert mock_post.call_count == 2

        # Direct adapter checks
        assert isinstance(GotifyNotifier("https://g.local", "tok"), object)
        assert NtfyNotifier("https://ntfy.sh", "my-secret").targets() == ["ntfy.sh (https://ntfy.sh/<redacted>)"]
