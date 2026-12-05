"""Outbound port protocols for prices, persistence, and notifications."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol

from tlh.models import PortfolioConfig, State


class PriceProvider(Protocol):
    """Port for fetching latest closing prices for a set of tickers."""

    def get_latest_closes(self, tickers: Iterable[str]) -> dict[str, float]:
        """Return a mapping of UPPERCASE ticker -> latest valid closing price."""
        ...


class PortfolioStore(Protocol):
    """Port for loading, saving, and initializing portfolio configuration."""

    @property
    def location(self) -> str:
        """Human-readable identifier for this store (e.g. file path or URI)."""
        ...

    def load(self) -> PortfolioConfig:
        """Load and validate the portfolio configuration."""
        ...

    def save(self, config: PortfolioConfig) -> None:
        """Persist the portfolio configuration."""
        ...

    def init(self, force: bool = False) -> str:
        """Initialize a starter portfolio store and return its location."""
        ...


class StateStore(Protocol):
    """Port for loading and saving alert/reminder state."""

    def load(self) -> State:
        """Load persisted alert state, or return an empty State if uninitialized."""
        ...

    def save(self, state: State) -> None:
        """Persist alert state."""
        ...

    def exists(self) -> bool:
        """Return True if persisted state already exists."""
        ...


@dataclass(frozen=True)
class NotificationMessage:
    """Transport-agnostic notification payload."""

    title: str
    body: str


class Notifier(Protocol):
    """Port for dispatching push notifications."""

    @property
    def name(self) -> str:
        """Short identifier for this notifier (e.g. 'gotify', 'ntfy')."""
        ...

    def targets(self) -> list[str]:
        """Return human-readable redacted target descriptions for dry-run previews."""
        ...

    def send(self, message: NotificationMessage) -> list[str]:
        """Deliver `message` and return the names of providers that dispatched it."""
        ...
