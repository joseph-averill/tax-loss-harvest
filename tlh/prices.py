"""Market closing price fetching via yfinance with a mockable interface."""

from __future__ import annotations

import math
import sys
from collections.abc import Iterable
from typing import Protocol


class PriceProvider(Protocol):
    """Protocol for fetching latest closing prices for a set of tickers."""

    def get_latest_closes(self, tickers: Iterable[str]) -> dict[str, float]:
        """Return a mapping of UPPERCASE ticker -> latest valid closing price."""
        ...


class YFinancePriceProvider:
    """Fetches the latest available daily closing prices from Yahoo Finance."""

    def __init__(self, history_period: str = "5d") -> None:
        self.history_period = history_period

    def get_latest_closes(self, tickers: Iterable[str]) -> dict[str, float]:
        import yfinance as yf

        unique_tickers = sorted({t.strip().upper() for t in tickers if t.strip()})
        prices: dict[str, float] = {}

        for ticker in unique_tickers:
            try:
                hist = yf.Ticker(ticker).history(period=self.history_period, auto_adjust=False)
                if hist is None or hist.empty or "Close" not in hist.columns:
                    print(f"Warning: No price history returned for {ticker}", file=sys.stderr)
                    continue
                valid_closes = [
                    float(val)
                    for val in hist["Close"].tolist()
                    if val is not None and not math.isnan(float(val)) and float(val) > 0.0
                ]
                if not valid_closes:
                    print(f"Warning: No valid closing price found for {ticker}", file=sys.stderr)
                    continue
                prices[ticker] = valid_closes[-1]
            except Exception as exc:  # pragma: no cover - network/yfinance failure path
                print(f"Warning: Failed to fetch closing price for {ticker}: {exc}", file=sys.stderr)

        return prices
