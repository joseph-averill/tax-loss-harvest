"""Notification formatting and push publishing (Gotify and ntfy.sh)."""

from __future__ import annotations

import os
from datetime import date

import requests

from tlh.models import GotifyConfig, HoldingPeriod, LotEvaluation, PortfolioConfig, WashSaleWarning

PLACEHOLDER_NTFY_TOPICS = {"", "replace-with-unguessable-topic"}
PLACEHOLDER_GOTIFY_TOKENS = {"", "replace-with-gotify-app-token"}
PLACEHOLDER_GOTIFY_URLS = {"", "https://gotify.example.com"}


class NotifyError(RuntimeError):
    """Raised when a push notification cannot be dispatched."""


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
) -> tuple[str, str]:
    """Build a single grouped summary (title, body) for harvestable lots and/or active wash-sale warnings."""
    warnings = wash_warnings or []
    lines: list[str] = []

    if alertable:
        total_loss = sum(ev.loss_dollars for ev in alertable)
        count = len(alertable)
        noun = "lot" if count == 1 else "lots"
        suffix = f" + {len(warnings)} wash-sale warning(s)" if warnings else ""
        title = f"TLH Alert ({as_of_date.isoformat()}): {count} {noun} ready (-${total_loss:,.2f}){suffix}"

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
    if dry_run:
        print("\n--- DRY RUN: ntfy.sh notification (not sent) ---")
        print(f"Target: {server.rstrip('/')}/{topic or '<unset>'}")
        print(f"Title:  {title}")
        print(body)
        print("--- END DRY RUN ---")
        return False

    if topic in PLACEHOLDER_NTFY_TOPICS:
        raise NotifyError(
            "ntfy_topic is not configured. Set a secret topic in portfolio.json or "
            "export TLH_NTFY_TOPIC before running without --dry-run."
        )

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
        raise NotifyError(f"Failed to send ntfy.sh notification to {url}: {exc}") from exc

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
        raise NotifyError(f"Failed to send Gotify notification to {endpoint}: {exc}") from exc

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
            targets.append(f"ntfy.sh ({config.ntfy_server.rstrip('/')}/{resolve_ntfy_topic(config)})")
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
