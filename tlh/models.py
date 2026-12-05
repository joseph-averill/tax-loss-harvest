"""Typed data models for the TLH reminder CLI."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum


class ThresholdMode(StrEnum):
    BOTH = "both"
    EITHER = "either"


class ActivityType(StrEnum):
    BUY_OR_DRIP = "buy_or_drip"
    LOSS_SALE = "loss_sale"


class AccountType(StrEnum):
    TAXABLE = "taxable"
    IRA = "ira"
    ROTH_IRA = "roth_ira"
    K401 = "401k"
    ROTH_401K = "roth_401k"
    HSA = "hsa"
    TAX_ADVANTAGED = "tax_advantaged"


@dataclass(frozen=True)
class AccountConfig:
    type: AccountType

    @property
    def is_taxable(self) -> bool:
        return self.type == AccountType.TAXABLE


class HoldingPeriod(StrEnum):
    SHORT_TERM = "short_term"
    LONG_TERM = "long_term"


class LotStatus(StrEnum):
    ALERTABLE = "ALERTABLE"
    COOLDOWN = "COOLDOWN"
    WASH_BLOCKED = "WASH_BLOCKED"
    BELOW_THRESHOLD = "BELOW_THRESHOLD"
    GAIN = "GAIN"
    BLOCKER_ONLY = "BLOCKER_ONLY"
    PRICE_UNAVAILABLE = "PRICE_UNAVAILABLE"


@dataclass(frozen=True)
class Thresholds:
    min_loss_dollars: float = 500.0
    min_loss_percent: float = 5.0
    threshold_mode: ThresholdMode = ThresholdMode.BOTH
    alert_cooldown_days: int = 7
    re_alert_additional_drop_percent: float = 5.0
    wash_sale_reminder_days: int = 1
    aggregate_lots: bool = True


@dataclass(frozen=True)
class TickerGroup:
    identical: tuple[str, ...]
    partners: tuple[str, ...]


@dataclass(frozen=True)
class TaxLot:
    id: str
    account: str
    ticker: str
    group: str
    purchase_date: date
    shares: float
    cost_basis_per_share: float

    @property
    def is_taxable(self) -> bool:
        return self.account.strip().lower() == "taxable"

    @property
    def cost_basis_total(self) -> float:
        return self.shares * self.cost_basis_per_share


@dataclass(frozen=True)
class ActivityEntry:
    type: ActivityType
    group: str
    ticker: str
    account: str
    date: date
    replacement_ticker: str | None = None


@dataclass(frozen=True)
class GotifyConfig:
    url: str = ""
    token: str = ""
    priority: int = 5


@dataclass
class PortfolioConfig:
    ntfy_topic: str
    thresholds: Thresholds
    groups: dict[str, TickerGroup]
    lots: list[TaxLot] = field(default_factory=list)
    activity_log: list[ActivityEntry] = field(default_factory=list)
    ntfy_server: str = "https://ntfy.sh"
    gotify: GotifyConfig = field(default_factory=GotifyConfig)
    accounts: dict[str, AccountConfig] = field(default_factory=dict)

    def get_account_type(self, account_name: str) -> AccountType:
        """Resolve an account name to its AccountType (backward-compatible if `accounts` is empty)."""
        stripped = account_name.strip()
        if stripped in self.accounts:
            return self.accounts[stripped].type
        lower = stripped.lower()
        for name, acct in self.accounts.items():
            if name.lower() == lower:
                return acct.type
        # Backward compatibility when no explicit `accounts` map is configured
        try:
            return AccountType(lower)
        except ValueError:
            return AccountType.TAX_ADVANTAGED

    def is_taxable_account(self, account_name: str) -> bool:
        return self.get_account_type(account_name) == AccountType.TAXABLE


@dataclass(frozen=True)
class AlertRecord:
    last_alert_date: date
    last_alert_loss_percent: float
    last_alert_price: float


@dataclass
class State:
    last_run_date: date | None = None
    alerts: dict[str, AlertRecord] = field(default_factory=dict)
    wash_sale_reminders: dict[str, date] = field(default_factory=dict)


@dataclass(frozen=True)
class WashSaleWarning:
    key: str
    kind: str
    ticker: str
    identical_tickers: tuple[str, ...]
    account: str
    event_date: date
    safe_on_date: date
    days_remaining: int
    message: str


@dataclass(frozen=True)
class LotEvaluation:
    lot: TaxLot
    status: LotStatus
    current_price: float | None = None
    market_value: float | None = None
    unrealized_pnl: float | None = None
    loss_dollars: float = 0.0
    loss_percent: float = 0.0
    holding_period: HoldingPeriod | None = None
    recommended_partner: str | None = None
    reason: str = ""
    safe_on_date: date | None = None
    cooldown_until_date: date | None = None
    quiet_period_end_date: date | None = None
    meets_threshold: bool = False


@dataclass(frozen=True)
class AggregateEvaluation:
    """Combined evaluation of multiple small losing lots for the same (account, ticker)."""

    key: str  # e.g. "agg:vanguard_brokerage:VXUS"
    account: str
    ticker: str
    group: str
    lots: tuple[TaxLot, ...]
    status: LotStatus
    current_price: float
    total_shares: float
    total_cost_basis: float
    total_market_value: float
    loss_dollars: float
    loss_percent: float
    recommended_partner: str | None = None
    reason: str = ""
    safe_on_date: date | None = None
    cooldown_until_date: date | None = None
    quiet_period_end_date: date | None = None
    meets_threshold: bool = False


@dataclass(frozen=True)
class ActiveWashWindow:
    source: str
    ticker: str
    group: str
    account: str
    event_date: date
    safe_on_date: date
    detail: str
