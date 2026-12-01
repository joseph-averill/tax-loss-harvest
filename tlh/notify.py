"""Notification formatting and push publishing (Gotify and ntfy.sh)."""

from __future__ import annotations

import os
from datetime import date
from urllib.parse import urlparse

import requests

from tlh.models import (
    AggregateEvaluation,
    GotifyConfig,
    HoldingPeriod,
    LotEvaluation,
    PortfolioConfig,
    WashSaleWarning,
)

PLACEHOLDER_NTFY_TOPICS = {"", "replace-with-unguessable-topic"}
PLACEHOLDER_GOTIFY_TOKENS = {"", "replace-with-gotify-app-token"}
PLACEHOLDER_GOTIFY_URLS = {"", "https://gotify.example.com"}


class NotifyError(RuntimeError):
    """Raised when a push notification cannot be dispatched."""


def _validate_http_url(url: str, field_name: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise NotifyError(f"{field_name} must be a valid http:// or https:// URL, got {url!r}")


def _redact_secret(text: str, secret: str) -> str:
    if not secret:
        return text
    return text.replace(secret, "<redacted>")


def resolve_ntfy_topic(config: PortfolioConfig) -> str:
    """Return TLH_NTFY_TOPIC env override if set, else config.ntfy_topic."""
    env_topic = os.environ.get("TLH_NTFY_TOPIC", "").strip()
    if env_topic:
        return env_topic
    return config.ntfy_topic.strip()


def resolve_gotify_config(config: PortfolioConfig) -> GotifyConfig:
    """Return Gotify settings with TLH_GOTIFY_* environment variable overrides."""
    url = os.environ.get("TLH_GOTIFY_URL", "").strip() or config.gotify.url.strip()
    token = os.environ.get("TLH_GOTIFY_TOKEN", "").strip() or config.gotify.token.strip()
    priority_env = os.environ.get("TLH_GOTIFY_PRIORITY", "").strip()
    priority = config.gotify.priority
    if priority_env:
        try:
            priority = int(priority_env)
        except ValueError as exc:
            raise NotifyError(f"TLH_GOTIFY_PRIORITY must be an integer, got {priority_env!r}") from exc
    return GotifyConfig(url=url, token=token, priority=priority)


def is_ntfy_configured(config: PortfolioConfig) -> bool:
    return resolve_ntfy_topic(config) not in PLACEHOLDER_NTFY_TOPICS


def is_gotify_configured(config: PortfolioConfig) -> bool:
    gotify = resolve_gotify_config(config)
    return (
        gotify.url not in PLACEHOLDER_GOTIFY_URLS
        and gotify.token not in PLACEHOLDER_GOTIFY_TOKENS
    )


def format_alert_message(
    alertable: list[LotEvaluation],
    as_of_date: date,
    wash_warnings: list[WashSaleWarning] | None = None,
    alertable_aggregates: list[AggregateEvaluation] | None = None,
) -> tuple[str, str]:
    """Build a single grouped summary (title, body) for harvestable lots, aggregates, and/or wash-sale warnings."""
    warnings = wash_warnings or []
    aggregates = alertable_aggregates or []
    lines: list[str] = []

    if alertable or aggregates:
        total_loss = sum(ev.loss_dollars for ev in alertable) + sum(agg.loss_dollars for agg in aggregates)
        item_count = len(alertable) + len(aggregates)
        noun = "opportunity" if item_count == 1 else "opportunities"
        if alertable and not aggregates:
            noun = "lot" if item_count == 1 else "lots"
        suffix = f" + {len(warnings)} wash-sale warning(s)" if warnings else ""
        title = f"TLH Alert ({as_of_date.isoformat()}): {item_count} {noun} ready (-${total_loss:,.2f}){suffix}"

        for ev in alertable:
            term = "LT" if ev.holding_period == HoldingPeriod.LONG_TERM else "ST"
            price_str = f"${ev.current_price:,.2f}" if ev.current_price is not None else "n/a"
            quiet_str = (
                ev.quiet_period_end_date.isoformat()
                if ev.quiet_period_end_date is not None
                else "31 days"
            )
            lines.append(
                f"- {ev.lot.ticker} ({ev.lot.id}, {ev.lot.account}, {ev.lot.shares:g} sh @ {price_str}, {term}): "
                f"-${ev.loss_dollars:,.2f} (-{ev.loss_percent:.1f}%)"
            )
            lines.append(f"  Swap: Sell {ev.lot.ticker} -> Buy {ev.recommended_partner}")
            lines.append(f"  Avoid buying {ev.lot.ticker}/identicals until: {quiet_str}")

        for agg in aggregates:
            quiet_str = (
                agg.quiet_period_end_date.isoformat()
                if agg.quiet_period_end_date is not None
                else "31 days"
            )
            lot_ids = ", ".join(lot.id for lot in agg.lots[:5])
            if len(agg.lots) > 5:
                lot_ids += f", +{len(agg.lots) - 5} more"
            lines.append(
                f"- {agg.ticker} ({agg.account}, {len(agg.lots)} lots bundled: {lot_ids} | "
                f"{agg.total_shares:g} sh @ ${agg.current_price:,.2f}): "
                f"-${agg.loss_dollars:,.2f} (-{agg.loss_percent:.1f}%)"
            )
            lines.append(f"  Swap: Sell {len(agg.lots)} losing lots of {agg.ticker} -> Buy {agg.recommended_partner}")
            lines.append(f"  Avoid buying {agg.ticker}/identicals until: {quiet_str}")
    else:
        w_count = len(warnings)
        noun = "warning" if w_count == 1 else "warnings"
        title = f"Wash-Sale Warning ({as_of_date.isoformat()}): {w_count} active 30-day {noun}"

    if warnings:
        if lines:
            lines.append("")
        lines.append("ACTIVE 30-DAY WASH-SALE WARNINGS:")
        for warning in warnings:
            lines.append(f"- {warning.message}")

    lines.append("")
    lines.append(
        "Reminder: Verify DRIP and recurring auto-invest are paused for sold tickers "
        "(and identical funds) across ALL accounts (taxable, IRA, 401k) for 31 days."
    )
    return title, "\n".join(lines)


def send_ntfy_alert(
    server: str,
    topic: str,
    title: str,
    body: str,
    dry_run: bool = False,
    timeout: int = 15,
) -> bool:
    """Publish a push notification to ntfy.sh, or print it in dry-run mode."""
    safe_target = f"{server.rstrip('/')}/{'<redacted>' if topic else '<unset>'}"
    if dry_run:
        print("\n--- DRY RUN: ntfy.sh notification (not sent) ---")
        print(f"Target: {safe_target}")
        print(f"Title:  {title}")
        print(body)
        print("--- END DRY RUN ---")
        return False

    if topic in PLACEHOLDER_NTFY_TOPICS:
        raise NotifyError(
            "ntfy_topic is not configured. Set a secret topic in portfolio.json or "
            "export TLH_NTFY_TOPIC before running without --dry-run."
        )

    _validate_http_url(server, "ntfy_server")
    if any(ch.isspace() or ch == "/" for ch in topic):
        raise NotifyError("ntfy_topic must not contain whitespace or '/' characters.")

    url = f"{server.rstrip('/')}/{topic}"
    headers = {
        "Title": title,
        "Priority": "default",
        "Tags": "chart_with_downwards_trend,moneybag",
    }
    try:
        response = requests.post(url, data=body.encode("utf-8"), headers=headers, timeout=timeout)
        response.raise_for_status()
    except requests.RequestException as exc:
        redacted_exc = _redact_secret(str(exc), topic)
        raise NotifyError(f"Failed to send ntfy.sh notification to {safe_target}: {redacted_exc}") from exc

    return True


def send_gotify_alert(
    url: str,
    token: str,
    title: str,
    body: str,
    priority: int = 5,
    dry_run: bool = False,
    timeout: int = 15,
) -> bool:
    """Publish a push notification to a Gotify server, or print it in dry-run mode."""
    endpoint = f"{url.rstrip('/')}/message" if url else "<unset>/message"
    if dry_run:
        print("\n--- DRY RUN: Gotify notification (not sent) ---")
        print(f"Target:   {endpoint}")
        print(f"Priority: {priority}")
        print(f"Title:    {title}")
        print(body)
        print("--- END DRY RUN ---")
        return False

    if url in PLACEHOLDER_GOTIFY_URLS or token in PLACEHOLDER_GOTIFY_TOKENS:
        raise NotifyError(
            "Gotify is not configured. Set gotify.url and gotify.token in portfolio.json "
            "or export TLH_GOTIFY_URL and TLH_GOTIFY_TOKEN."
        )

    _validate_http_url(url, "gotify.url")

    headers = {
        "X-Gotify-Key": token,
        "Content-Type": "application/json",
    }
    payload = {
        "title": title,
        "message": body,
        "priority": priority,
    }
    try:
        response = requests.post(endpoint, json=payload, headers=headers, timeout=timeout)
        response.raise_for_status()
    except requests.RequestException as exc:
        redacted_exc = _redact_secret(str(exc), token)
        raise NotifyError(f"Failed to send Gotify notification to {endpoint}: {redacted_exc}") from exc

    return True


def dispatch_alerts(
    config: PortfolioConfig,
    title: str,
    body: str,
    dry_run: bool = False,
    timeout: int = 15,
) -> list[str]:
    """Send alerts to all configured notification providers (Gotify and/or ntfy.sh).

    Returns the list of provider names that actually dispatched notifications.
    """
    use_gotify = is_gotify_configured(config)
    use_ntfy = is_ntfy_configured(config)

    if dry_run:
        from tlh.display import render_dry_run_notification

        targets: list[str] = []
        if use_gotify:
            gotify = resolve_gotify_config(config)
            targets.append(f"Gotify ({gotify.url.rstrip('/')}/message, priority={gotify.priority})")
        if use_ntfy:
            targets.append(f"ntfy.sh ({config.ntfy_server.rstrip('/')}/<redacted>)")
        if not targets:
            targets.append("<none configured — configure Gotify or ntfy.sh>")

        render_dry_run_notification(targets=targets, title=title, body=body)
        return []

    if not use_gotify and not use_ntfy:
        raise NotifyError(
            "No notification provider is configured. Configure Gotify "
            "(gotify.url + gotify.token or TLH_GOTIFY_URL + TLH_GOTIFY_TOKEN) "
            "or ntfy.sh (ntfy_topic or TLH_NTFY_TOPIC)."
        )

    sent_providers: list[str] = []
    if use_gotify:
        gotify = resolve_gotify_config(config)
        send_gotify_alert(
            url=gotify.url,
            token=gotify.token,
            title=title,
            body=body,
            priority=gotify.priority,
            dry_run=False,
            timeout=timeout,
        )
        sent_providers.append("gotify")

    if use_ntfy:
        send_ntfy_alert(
            server=config.ntfy_server,
            topic=resolve_ntfy_topic(config),
            title=title,
            body=body,
            dry_run=False,
            timeout=timeout,
        )
        sent_providers.append("ntfy")

    return sent_providers
