"""Async multi-channel notification client (ntfy.sh + Telegram, Discord, Pushover, Email, WhatsApp, Signal, chime)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from email.message import EmailMessage
import importlib.util
import logging
import re
import smtplib
import ssl
import sys
import threading
from typing import Any
from urllib.parse import quote, urlparse
import httpx

from src.config import NotificationConfig, is_loopback_bridge_url, is_strict_https_url, sanitize_ntfy_topic
from src.crypto_auth import sign_envelope


logger = logging.getLogger("ticket_bot.notifier")

_DISCORD_WEBHOOK_HOSTS = {"discord.com", "discordapp.com"}


def _is_discord_webhook_url(url: str) -> bool:
    clean = (url or "").strip()
    if not clean or "\\" in clean or not _is_https_url(clean):
        return False
    parsed = urlparse(clean)
    if (parsed.hostname or "").lower() not in _DISCORD_WEBHOOK_HOSTS:
        return False
    if not parsed.path.startswith("/api/webhooks/"):
        return False
    lower_path = parsed.path.lower()
    if ".." in lower_path or "%2e" in lower_path or "%2f" in lower_path or "%5c" in lower_path:
        return False
    tail = parsed.path[len("/api/webhooks/"):]
    segments = tail.split("/")
    if len(segments) < 2 or len(segments) > 3 or any(not seg for seg in segments):
        return False
    return segments[0].isdigit()
_CALLMEBOT_PHONE_CLEAN_RE = re.compile(r"[\s()-]+")
_CALLMEBOT_PHONE_VALID_RE = re.compile(r"^\+?\d{7,18}$")
_CALLMEBOT_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_MULTI_SPLIT_RE = re.compile(r"[,\r\n]+")
_BOT_TOKEN_REDACT_RE = re.compile(r"/bot[^/\s?#]+/")
_DISCORD_WEBHOOK_REDACT_RE = re.compile(r"(/api/webhooks/[^/\s?#]+/)[^/\s?#]+", re.IGNORECASE)
_QUERY_SECRET_REDACT_RE = re.compile(r"((?:[?&]|\b)(?:apikey|token|key|secret)=)[^&\s]+", re.IGNORECASE)
_AUTH_BEARER_REDACT_RE = re.compile(r"Authorization:\s*Bearer\s+\S+", re.IGNORECASE)
_NTFY_TOKEN_REDACT_RE = re.compile(r"tk_[A-Za-z0-9_-]+")


def _redact_secrets(value: Any) -> str:
    """Redact bot tokens, Discord webhook tokens, bearer headers, ntfy tk_ tokens, and query-string API secrets."""
    s = str(value or "")
    s = _BOT_TOKEN_REDACT_RE.sub("/bot<REDACTED>/", s)
    s = _DISCORD_WEBHOOK_REDACT_RE.sub(r"\1<REDACTED>", s)
    s = _QUERY_SECRET_REDACT_RE.sub(r"\1<REDACTED>", s)
    s = _AUTH_BEARER_REDACT_RE.sub("Authorization: Bearer <REDACTED>", s)
    return _NTFY_TOKEN_REDACT_RE.sub("<REDACTED_TOKEN>", s)


_HTTP2_AVAILABLE = importlib.util.find_spec("h2") is not None
_DEFAULT_HTTP_LIMITS = httpx.Limits(max_connections=32, max_keepalive_connections=16, keepalive_expiry=60.0)
_HTTP_POOL_LOCK = threading.Lock()
_SHARED_HTTP_CLIENT: httpx.AsyncClient | None = None
_SHARED_HTTP_LOOP: asyncio.AbstractEventLoop | None = None
_SHARED_HTTP_FACTORY: Any = None


def get_shared_http_client(timeout_seconds: float = 10.0) -> httpx.AsyncClient:
    """Return a pooled ``httpx.AsyncClient`` keyed by ``(loop, factory)``."""
    global _SHARED_HTTP_CLIENT, _SHARED_HTTP_LOOP, _SHARED_HTTP_FACTORY

    loop = asyncio.get_running_loop()
    factory = httpx.AsyncClient
    eff_timeout = float(timeout_seconds)

    with _HTTP_POOL_LOCK:
        if (
            _SHARED_HTTP_CLIENT is not None
            and not _SHARED_HTTP_CLIENT.is_closed
            and _SHARED_HTTP_LOOP is loop
            and not loop.is_closed()
            and _SHARED_HTTP_FACTORY is factory
        ):
            return _SHARED_HTTP_CLIENT

        kwargs: dict[str, Any] = {
            "timeout": eff_timeout,
            "limits": _DEFAULT_HTTP_LIMITS,
        }
        if _HTTP2_AVAILABLE:
            kwargs["http2"] = True

        client = factory(**kwargs)
        _SHARED_HTTP_CLIENT = client
        _SHARED_HTTP_LOOP = loop
        _SHARED_HTTP_FACTORY = factory
        return client


async def close_shared_http_client() -> None:
    """Close and clear the shared ``httpx.AsyncClient`` pool if open."""
    global _SHARED_HTTP_CLIENT, _SHARED_HTTP_LOOP, _SHARED_HTTP_FACTORY
    with _HTTP_POOL_LOCK:
        client = _SHARED_HTTP_CLIENT
        loop = _SHARED_HTTP_LOOP
        _SHARED_HTTP_CLIENT = None
        _SHARED_HTTP_LOOP = None
        _SHARED_HTTP_FACTORY = None
    if client is not None and not client.is_closed and (loop is None or not loop.is_closed()):
        try:
            await client.aclose()
        except Exception as exc:  # noqa: BLE001
            logger.debug("Ignoring shared AsyncClient close error: %s", _redact_secrets(exc))


def reset_shared_http_client() -> None:
    """Drop cached shared ``httpx.AsyncClient`` metadata synchronously (primarily for unit tests)."""
    global _SHARED_HTTP_CLIENT, _SHARED_HTTP_LOOP, _SHARED_HTTP_FACTORY
    with _HTTP_POOL_LOCK:
        _SHARED_HTTP_CLIENT = None
        _SHARED_HTTP_LOOP = None
        _SHARED_HTTP_FACTORY = None


@dataclass(frozen=True, slots=True)
class NtfyPayload:
    """Structured representation of an ntfy HTTP request (with plaintext metadata for backup channels)."""

    url: str
    headers: dict[str, str]
    body: str
    plain_title: str = ""
    plain_body: str = ""
    priority: str = "default"
    click_url: str = ""
    alert_type: str = "ALERT"


@dataclass(frozen=True, slots=True)
class HttpNotificationRequest:
    """Structured HTTP request for an optional backup notification channel."""

    channel: str
    method: str
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    params: dict[str, str] | None = None
    json_body: dict[str, Any] | None = None


def _ascii_header(value: str) -> str:
    """Strip non-ASCII characters so HTTP header values never fail latin-1 encoding."""
    return value.encode("ascii", errors="ignore").decode("ascii").strip()


def _build_topic_url(cfg: NotificationConfig) -> str:
    topic = sanitize_ntfy_topic(cfg.ntfy_topic)
    if not topic:
        raise ValueError("notifications.ntfy_topic cannot be empty after sanitization.")
    server = (cfg.ntfy_server or "https://ntfy.sh").strip().rstrip("/")
    if not is_strict_https_url(server):
        raise ValueError("notifications.ntfy_server must use https:// (insecure http:// is rejected).")
    return f"{server}/{quote(topic, safe='_-')}"


def _effective_auth_key(cfg: NotificationConfig) -> str:
    return (cfg.effective_auth_key or "").strip()


def _base_headers(
    cfg: NotificationConfig,
    *,
    title: str,
    priority: str,
    tags: str,
    click_url: str | None = None,
) -> dict[str, str]:
    auth_key = _effective_auth_key(cfg)
    if auth_key:
        headers: dict[str, str] = {
            "Title": "Encrypted Ticket Alert",
            "Priority": priority,
            "Tags": "lock",
            "Content-Type": "text/plain; charset=utf-8",
        }
        clean_tok = (cfg.ntfy_token or "").strip()
        if clean_tok:
            if any(ch.isspace() for ch in clean_tok):
                raise ValueError("notifications.ntfy_token cannot contain whitespace.")
            headers["Authorization"] = f"Bearer {clean_tok}"
        return headers

    headers = {
        "Title": _ascii_header(title),
        "Priority": priority,
        "Tags": _ascii_header(tags),
    }
    if click_url:
        ascii_click = _ascii_header(click_url)
        if ascii_click:
            headers["Click"] = ascii_click
    clean_tok = (cfg.ntfy_token or "").strip()
    if clean_tok:
        if any(ch.isspace() for ch in clean_tok):
            raise ValueError("notifications.ntfy_token cannot contain whitespace.")
        headers["Authorization"] = f"Bearer {clean_tok}"
    return headers


def _finalize_body(
    cfg: NotificationConfig,
    *,
    alert_type: str,
    title: str,
    body: str,
    priority: str,
    tags: str,
    click_url: str | None = None,
) -> str:
    """Encrypt & sign alert body in a v2 AES-256-GCM+HMAC-SHA256 envelope when an auth key is configured."""
    auth_key = _effective_auth_key(cfg)
    if not auth_key:
        return body
    payload = {
        "type": alert_type,
        "title": title,
        "message": body,
        "priority": priority,
        "tags": [t.strip() for t in tags.split(",") if t.strip()],
        "click": click_url or "",
        "source": "python-bot",
    }
    return sign_envelope(
        payload,
        auth_key,
        topic=sanitize_ntfy_topic(cfg.ntfy_topic) or None,
        channel="ntfy-alert",
    )


def build_seat_locked_payload(
    cfg: NotificationConfig,
    *,
    movie: str,
    theatre: str,
    showtime: str,
    seat_label: str,
    tier_label: str = "",
    date_label: str = "",
    format_label: str = "",
    checkout_url: str | None = None,
    hold_minutes: int | None = None,
) -> NtfyPayload:
    """Build an urgent ntfy.sh payload when a seat is locked at checkout."""
    plain_title = f"SEAT LOCKED: {movie} ({seat_label})"
    url = _build_topic_url(cfg)
    headers = _base_headers(
        cfg,
        title=plain_title,
        priority="urgent",
        tags="rotating_light,ticket,cinema",
        click_url=checkout_url,
    )

    effective_hold_minutes = cfg.seat_hold_minutes if hold_minutes is None else max(1, int(hold_minutes))
    lines = [
        f"Movie: {movie}" + (f" ({format_label})" if format_label else ""),
        f"Theatre: {theatre}",
        f"Date/Showtime: {date_label} {showtime}".strip(),
        f"Seat: {seat_label}" + (f" [{tier_label}]" if tier_label else ""),
        f"HOLD TIMER: Complete payment within ~{effective_hold_minutes} minutes before seat lock expires!",
    ]
    if checkout_url:
        lines.append(f"Checkout URL: {checkout_url}")

    plain_body = "\n".join(lines)
    signed_body = _finalize_body(
        cfg,
        alert_type="SEAT_LOCKED",
        title=plain_title,
        body=plain_body,
        priority="urgent",
        tags="rotating_light,ticket,cinema",
        click_url=checkout_url,
    )
    return NtfyPayload(
        url=url,
        headers=headers,
        body=signed_body,
        plain_title=plain_title,
        plain_body=plain_body,
        priority="urgent",
        click_url=checkout_url or "",
        alert_type="SEAT_LOCKED",
    )


def build_booking_confirmed_payload(
    cfg: NotificationConfig,
    *,
    movie: str,
    theatre: str,
    showtime: str,
    seat_label: str,
    tier_label: str = "",
    date_label: str = "",
    format_label: str = "",
    confirmation_url: str | None = None,
) -> NtfyPayload:
    """Build a high-priority ntfy.sh notification when booking payment succeeds."""
    plain_title = f"BOOKING CONFIRMED: {movie} ({seat_label})"
    url = _build_topic_url(cfg)
    headers = _base_headers(
        cfg,
        title=plain_title,
        priority="high",
        tags="white_check_mark,ticket,cinema",
        click_url=confirmation_url,
    )

    lines = [
        f"Movie: {movie}" + (f" ({format_label})" if format_label else ""),
        f"Theatre: {theatre}",
        f"Date/Showtime: {date_label} {showtime}".strip(),
        f"Seat: {seat_label}" + (f" [{tier_label}]" if tier_label else ""),
        "Payment confirmed on District.in — monitoring complete.",
    ]
    if confirmation_url:
        lines.append(f"Confirmation URL: {confirmation_url}")

    plain_body = "\n".join(lines)
    signed_body = _finalize_body(
        cfg,
        alert_type="BOOKING_CONFIRMED",
        title=plain_title,
        body=plain_body,
        priority="high",
        tags="white_check_mark,ticket,cinema",
        click_url=confirmation_url,
    )
    return NtfyPayload(
        url=url,
        headers=headers,
        body=signed_body,
        plain_title=plain_title,
        plain_body=plain_body,
        priority="high",
        click_url=confirmation_url or "",
        alert_type="BOOKING_CONFIRMED",
    )


def build_hold_expired_payload(
    cfg: NotificationConfig,
    *,
    movie: str,
    theatre: str,
    showtime: str,
    seat_label: str,
    reason: str,
    auto_rebook: bool = True,
    cooldown_seconds: float | None = None,
    resume_url: str | None = None,
) -> NtfyPayload:
    """Build an ntfy.sh alert when a locked seat hold expires or payment fails."""
    url = _build_topic_url(cfg)
    title = "HOLD EXPIRED — Re-booking..." if auto_rebook else "HOLD EXPIRED — Stopped"
    priority = "urgent" if auto_rebook else "high"
    headers = _base_headers(
        cfg,
        title=title,
        priority=priority,
        tags="warning,rotating_light,ticket",
        click_url=resume_url,
    )

    lines = [
        f"Movie: {movie}",
        f"Theatre: {theatre}",
        f"Showtime: {showtime}",
        f"Seat: {seat_label}",
        f"Reason: {reason}",
    ]
    if auto_rebook:
        cooldown_note = f" (~{round(cooldown_seconds)}s cooldown)" if cooldown_seconds is not None else ""
        lines.append(f"Auto-rebook enabled: resuming watcher automatically{cooldown_note}.")
    else:
        lines.append("Auto-rebook disabled: watcher stopped cleanly.")

    plain_body = "\n".join(lines)
    signed_body = _finalize_body(
        cfg,
        alert_type="HOLD_EXPIRED",
        title=title,
        body=plain_body,
        priority=priority,
        tags="warning,rotating_light,ticket",
        click_url=resume_url,
    )
    return NtfyPayload(
        url=url,
        headers=headers,
        body=signed_body,
        plain_title=title,
        plain_body=plain_body,
        priority=priority,
        click_url=resume_url or "",
        alert_type="HOLD_EXPIRED",
    )


def build_captcha_payload(
    cfg: NotificationConfig,
    *,
    reason: str,
    page_url: str = "",
    mode: str = "prod",
) -> NtfyPayload:
    """Build a distinct high-priority ntfy.sh alert when manual CAPTCHA/verification is needed."""
    plain_title = f"CAPTCHA / Verification needed ({mode.upper()})"
    url = _build_topic_url(cfg)
    headers = _base_headers(
        cfg,
        title=plain_title,
        priority="urgent",
        tags="warning,shield,lock",
        click_url=page_url or None,
    )

    lines = [
        "Manual intervention required: CAPTCHA / anti-bot verification detected.",
        f"Details: {reason}",
    ]
    if page_url:
        lines.append(f"Page: {page_url}")
    lines.append("Please solve the verification directly in the open Firefox window.")

    plain_body = "\n".join(lines)
    signed_body = _finalize_body(
        cfg,
        alert_type="CAPTCHA",
        title=plain_title,
        body=plain_body,
        priority="urgent",
        tags="warning,shield,lock",
        click_url=page_url or None,
    )
    return NtfyPayload(
        url=url,
        headers=headers,
        body=signed_body,
        plain_title=plain_title,
        plain_body=plain_body,
        priority="urgent",
        click_url=page_url or "",
        alert_type="CAPTCHA",
    )


def build_status_payload(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    priority: str = "default",
    tags: str = "information_source",
) -> NtfyPayload:
    """Build a general status/error ntfy.sh notification payload."""
    url = _build_topic_url(cfg)
    headers = _base_headers(
        cfg,
        title=title,
        priority=priority,
        tags=tags,
    )
    signed_body = _finalize_body(
        cfg,
        alert_type="STATUS",
        title=title,
        body=message,
        priority=priority,
        tags=tags,
    )
    return NtfyPayload(
        url=url,
        headers=headers,
        body=signed_body,
        plain_title=title,
        plain_body=message,
        priority=priority,
        alert_type="STATUS",
    )


def build_encrypted_data_payload(
    cfg: NotificationConfig,
    *,
    data: dict[str, Any],
    alert_type: str = "STATUS",
    priority: str = "default",
) -> NtfyPayload:
    """Build a silent generic-header ntfy payload carrying a v2 AES-256-GCM encrypted JSON object."""
    auth_key = _effective_auth_key(cfg)
    if not auth_key:
        raise ValueError("Refusing to send unencrypted relay payload without auth_key/remote_pin configured.")
    url = _build_topic_url(cfg)
    headers = _base_headers(
        cfg,
        title="Encrypted Ticket Alert",
        priority=priority,
        tags="lock",
    )
    envelope = sign_envelope(
        data,
        auth_key,
        topic=sanitize_ntfy_topic(cfg.ntfy_topic) or None,
        channel="ntfy-alert",
    )
    return NtfyPayload(
        url=url,
        headers=headers,
        body=envelope,
        plain_title="",
        plain_body="",
        priority=priority,
        click_url="",
        alert_type=alert_type,
    )


def _format_alert_text(title: str, message: str, click_url: str = "") -> str:
    clean_title = (title or "").strip() or "District Ticket Alert"
    clean_msg = (message or "").strip()
    clean_url = (click_url or "").strip()
    parts = [clean_title]
    if clean_msg:
        parts.extend(["", clean_msg])
    if clean_url and clean_url not in clean_msg:
        parts.extend(["", f"Link: {clean_url}"])
    return "\n".join(parts)


def _is_https_url(url: str) -> bool:
    return is_strict_https_url(url)


def _is_allowed_channel_url(channel: str, url: str) -> bool:
    if channel == "whatsapp_bridge":
        return is_loopback_bridge_url(url) or is_strict_https_url(url)
    return _is_https_url(url)


def _split_multi_values(raw: str | None) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for part in _MULTI_SPLIT_RE.split(raw or ""):
        clean = part.strip()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


def _resolve_discord_color(alert_type: str, priority: str) -> int:
    kind = (alert_type or "").strip().upper()
    prio = (priority or "").strip().lower()
    if kind == "BOOKING_CONFIRMED":
        return 0x10B981
    if kind in {"CAPTCHA", "HOLD_EXPIRED", "LOGIN_REQUIRED"}:
        return 0xEF4444
    if kind in {"SEAT_LOCKED", "TEST_ALARM"} or prio == "urgent":
        return 0xFF9800
    return 0x3B82F6


def _build_telegram_requests_with_errors(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    click_url: str = "",
) -> tuple[list[HttpNotificationRequest], int]:
    if not cfg.telegram_enabled:
        return [], 0
    token = (cfg.telegram_bot_token or "").strip()
    chat_ids = _split_multi_values(cfg.telegram_chat_id)
    if not token or not chat_ids or any(ch in token for ch in (" ", "\t", "\n", "/", "?", "#")):
        logger.warning("Telegram enabled but bot token or chat ID is missing/invalid; skipping.")
        return [], 1
    text_body = _format_alert_text(title, message, click_url)[:4096]
    endpoint = f"https://api.telegram.org/bot{token}/sendMessage"
    requests: list[HttpNotificationRequest] = []
    invalid_count = 0
    for chat_id in chat_ids:
        if any(ch.isspace() for ch in chat_id):
            logger.warning("Telegram chat ID %r contains whitespace; skipping.", chat_id)
            invalid_count += 1
            continue
        requests.append(
            HttpNotificationRequest(
                channel="telegram",
                method="POST",
                url=endpoint,
                headers={"Content-Type": "application/json"},
                json_body={
                    "chat_id": chat_id,
                    "text": text_body,
                    "disable_web_page_preview": True,
                },
            )
        )
    if not requests and invalid_count == 0:
        invalid_count = 1
    return requests, invalid_count


def build_telegram_requests(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    click_url: str = "",
) -> list[HttpNotificationRequest]:
    """Build parallel Telegram Bot API sendMessage requests for all configured chat IDs."""
    requests, _ = _build_telegram_requests_with_errors(cfg, title=title, message=message, click_url=click_url)
    return requests


def build_telegram_request(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    click_url: str = "",
) -> HttpNotificationRequest | None:
    """Build the first Telegram Bot API sendMessage request when enabled and configured."""
    requests = build_telegram_requests(cfg, title=title, message=message, click_url=click_url)
    return requests[0] if requests else None


def _build_discord_requests_with_errors(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    priority: str = "default",
    click_url: str = "",
    alert_type: str = "ALERT",
) -> tuple[list[HttpNotificationRequest], int]:
    if not cfg.discord_enabled:
        return [], 0
    webhook_urls = _split_multi_values(cfg.discord_webhook_url)
    if not webhook_urls:
        logger.warning("Discord enabled but webhook URL is missing; skipping.")
        return [], 1

    clean_title = (title or "").strip() or "District Ticket Alert"
    clean_msg = (message or "").strip() or clean_title
    embed: dict[str, Any] = {
        "title": clean_title[:256],
        "description": clean_msg[:4000],
        "color": _resolve_discord_color(alert_type, priority),
    }
    if _is_https_url(click_url):
        embed["url"] = click_url.strip()

    content = f"**{clean_title}**" if priority.strip().lower() == "urgent" else clean_title
    payload_body = {
        "username": "District Ticket Watcher",
        "content": content,
        "embeds": [embed],
    }

    requests: list[HttpNotificationRequest] = []
    invalid_count = 0
    for webhook_url in webhook_urls:
        if not _is_discord_webhook_url(webhook_url):
            logger.warning("Discord webhook URL rejected (must be valid https://discord.com/api/webhooks/...): %s", webhook_url)
            invalid_count += 1
            continue
        requests.append(
            HttpNotificationRequest(
                channel="discord",
                method="POST",
                url=webhook_url,
                headers={"Content-Type": "application/json"},
                json_body=payload_body,
            )
        )
    return requests, invalid_count


def build_discord_requests(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    priority: str = "default",
    click_url: str = "",
    alert_type: str = "ALERT",
) -> list[HttpNotificationRequest]:
    """Build parallel Discord webhook JSON embed requests for all valid HTTPS webhook URLs."""
    requests, _ = _build_discord_requests_with_errors(
        cfg,
        title=title,
        message=message,
        priority=priority,
        click_url=click_url,
        alert_type=alert_type,
    )
    return requests


def build_discord_request(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    priority: str = "default",
    click_url: str = "",
    alert_type: str = "ALERT",
) -> HttpNotificationRequest | None:
    """Build the first Discord webhook JSON embed request when enabled and configured."""
    requests = build_discord_requests(
        cfg,
        title=title,
        message=message,
        priority=priority,
        click_url=click_url,
        alert_type=alert_type,
    )
    return requests[0] if requests else None


def _build_pushover_requests_with_errors(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    click_url: str = "",
) -> tuple[list[HttpNotificationRequest], int]:
    if not cfg.pushover_enabled:
        return [], 0
    app_token = (cfg.pushover_app_token or "").strip()
    user_keys = _split_multi_values(cfg.pushover_user_key)
    if not app_token or not user_keys:
        logger.warning("Pushover enabled but app_token or user_key is missing; skipping.")
        return [], 1

    priority = max(-2, min(2, int(cfg.pushover_priority)))
    clean_title = (title or "").strip() or "District Ticket Alert"
    clean_msg = (message or "").strip() or clean_title

    requests: list[HttpNotificationRequest] = []
    invalid_count = 0
    for user_key in user_keys:
        if any(ch.isspace() for ch in user_key):
            invalid_count += 1
            continue
        body: dict[str, Any] = {
            "token": app_token,
            "user": user_key,
            "title": clean_title[:250],
            "message": clean_msg[:1024],
            "priority": priority,
        }
        if priority == 2:
            body["retry"] = 30
            body["expire"] = 300
        if _is_https_url(click_url):
            body["url"] = click_url.strip()
            body["url_title"] = "Open District Checkout"

        requests.append(
            HttpNotificationRequest(
                channel="pushover",
                method="POST",
                url="https://api.pushover.net/1/messages.json",
                headers={"Content-Type": "application/json"},
                json_body=body,
            )
        )
    if not requests and invalid_count == 0:
        invalid_count = 1
    return requests, invalid_count


def build_pushover_requests(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    click_url: str = "",
) -> list[HttpNotificationRequest]:
    """Build parallel Pushover messages.json requests for all configured user keys."""
    requests, _ = _build_pushover_requests_with_errors(cfg, title=title, message=message, click_url=click_url)
    return requests


def build_pushover_request(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    click_url: str = "",
) -> HttpNotificationRequest | None:
    """Build the first Pushover messages.json request when enabled and configured."""
    requests = build_pushover_requests(cfg, title=title, message=message, click_url=click_url)
    return requests[0] if requests else None


def _parse_email_recipients(raw_to: str | None) -> list[str]:
    recipients: list[str] = []
    for addr in _split_multi_values(raw_to):
        parts = addr.split("@")
        if len(parts) == 2 and parts[0] and parts[1] and not any(ch.isspace() for ch in addr):
            recipients.append(addr)
    return recipients


def build_resend_email_requests(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    click_url: str = "",
) -> list[HttpNotificationRequest]:
    """Build Resend HTTP email requests (splitting into batches of 50 recipients if needed)."""
    if not cfg.email_enabled:
        return []
    api_key = (cfg.resend_api_key or "").strip()
    recipients = _parse_email_recipients(cfg.email_to)
    from_addr = (cfg.email_from or "").strip() or "onboarding@resend.dev"
    if not api_key or not recipients:
        return []
    if "@" not in from_addr or any(ch.isspace() for ch in from_addr):
        logger.warning("Email enabled but email_from is invalid; skipping Resend.")
        return []

    clean_title = (title or "").strip() or "District Ticket Alert"
    text_body = _format_alert_text(clean_title, message, click_url)
    requests: list[HttpNotificationRequest] = []
    for idx in range(0, len(recipients), 50):
        batch = recipients[idx : idx + 50]
        requests.append(
            HttpNotificationRequest(
                channel="email",
                method="POST",
                url="https://api.resend.com/emails",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json_body={
                    "from": from_addr,
                    "to": batch,
                    "subject": clean_title[:250],
                    "text": text_body,
                },
            )
        )
    return requests


def build_resend_email_request(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    click_url: str = "",
) -> HttpNotificationRequest | None:
    """Build a Resend HTTP email request when enabled and configured."""
    requests = build_resend_email_requests(cfg, title=title, message=message, click_url=click_url)
    return requests[0] if requests else None


def _build_gmail_webhook_requests_with_errors(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    click_url: str = "",
) -> tuple[list[HttpNotificationRequest], int]:
    if not cfg.gmail_webhook_enabled:
        return [], 0
    webhook_url = (cfg.gmail_webhook_url or "").strip()
    secret = (cfg.gmail_webhook_secret or "").strip()
    raw_recipients = _split_multi_values(cfg.gmail_to)
    if not webhook_url or not _is_https_url(webhook_url):
        logger.warning("Gmail Webhook enabled but URL is missing or non-HTTPS; skipping.")
        return [], 1
    if not secret:
        logger.warning("Gmail Webhook enabled but secret is missing; skipping.")
        return [], 1
    if not raw_recipients:
        logger.warning("Gmail Webhook enabled but gmail_to is empty; skipping.")
        return [], 1

    recipients: list[str] = []
    invalid_count = 0
    for addr in raw_recipients:
        parts = addr.split("@")
        if len(parts) == 2 and parts[0] and parts[1] and not any(ch.isspace() for ch in addr):
            recipients.append(addr)
        else:
            logger.warning("Gmail Webhook recipient %r is invalid; skipping.", addr)
            invalid_count += 1

    if not recipients:
        return [], max(1, invalid_count)

    clean_title = (title or "").strip() or "District Ticket Alert"
    text_body = _format_alert_text(clean_title, message, click_url)
    requests = [
        HttpNotificationRequest(
            channel="gmail_webhook",
            method="POST",
            url=webhook_url,
            headers={"Content-Type": "application/json"},
            json_body={
                "secret": secret,
                "to": recipient,
                "subject": clean_title[:250],
                "body": text_body,
            },
        )
        for recipient in recipients
    ]
    return requests, invalid_count


def build_gmail_webhook_requests(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    click_url: str = "",
) -> list[HttpNotificationRequest]:
    """Build parallel Google Apps Script Gmail webhook POST requests for all recipients."""
    requests, _ = _build_gmail_webhook_requests_with_errors(
        cfg, title=title, message=message, click_url=click_url
    )
    return requests


def build_gmail_webhook_request(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    click_url: str = "",
) -> HttpNotificationRequest | None:
    """Build the first Google Apps Script Gmail webhook POST request when enabled and configured."""
    requests = build_gmail_webhook_requests(cfg, title=title, message=message, click_url=click_url)
    return requests[0] if requests else None


def _normalize_callmebot_recipient(raw_recipient: str | None, *, allow_uuid: bool = False) -> str:
    cleaned = (raw_recipient or "").strip()
    if allow_uuid and _CALLMEBOT_UUID_RE.match(cleaned):
        return cleaned
    return _CALLMEBOT_PHONE_CLEAN_RE.sub("", cleaned)


def _is_valid_callmebot_recipient(recipient: str, *, allow_uuid: bool = False) -> bool:
    if _CALLMEBOT_PHONE_VALID_RE.match(recipient):
        return True
    return bool(allow_uuid and _CALLMEBOT_UUID_RE.match(recipient))


def _parse_callmebot_targets(
    raw_phone: str | None,
    raw_api_key: str | None,
    *,
    allow_uuid: bool = False,
    display_name: str = "CallMeBot",
) -> tuple[list[tuple[str, str]], int]:
    """Parse single `phone` + `apikey` OR comma/newline-separated `phone:apikey` pairs."""
    phone_entries = _split_multi_values(raw_phone)
    key_entries = _split_multi_values(raw_api_key)
    if not phone_entries:
        logger.warning("%s enabled but phone/recipient is missing; skipping.", display_name)
        return [], 1

    targets: list[tuple[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()
    invalid_count = 0

    for idx, entry in enumerate(phone_entries):
        if ":" in entry:
            raw_recip, inline_key = entry.split(":", 1)
            api_key = inline_key.strip()
        else:
            raw_recip = entry
            if len(key_entries) == len(phone_entries):
                api_key = key_entries[idx]
            elif len(key_entries) == 1:
                api_key = key_entries[0]
            else:
                api_key = ""

        phone = _normalize_callmebot_recipient(raw_recip, allow_uuid=allow_uuid)
        if not phone or not api_key or not _is_valid_callmebot_recipient(phone, allow_uuid=allow_uuid):
            logger.warning("%s entry %r is missing/invalid phone or CallMeBot API key; skipping.", display_name, entry)
            invalid_count += 1
            continue

        pair = (phone, api_key)
        if pair not in seen_pairs:
            seen_pairs.add(pair)
            targets.append(pair)

    if not targets and invalid_count == 0:
        invalid_count = 1
    return targets, invalid_count


def _build_callmebot_requests(
    *,
    channel: str,
    display_name: str,
    enabled: bool,
    raw_phone: str | None,
    raw_api_key: str | None,
    endpoint_url: str,
    title: str,
    message: str,
    click_url: str = "",
    allow_uuid: bool = False,
) -> tuple[list[HttpNotificationRequest], int]:
    """Build parallel CallMeBot GET notification requests shared by WhatsApp and Signal."""
    if not enabled:
        return [], 0
    if not _is_https_url(endpoint_url):
        logger.warning("%s endpoint %r is not HTTPS; skipping.", display_name, endpoint_url)
        return [], 1

    targets, invalid_count = _parse_callmebot_targets(
        raw_phone,
        raw_api_key,
        allow_uuid=allow_uuid,
        display_name=display_name,
    )
    if not targets:
        return [], max(1, invalid_count)

    text_payload = _format_alert_text(title, message, click_url)[:2000]
    requests = [
        HttpNotificationRequest(
            channel=channel,
            method="GET",
            url=endpoint_url,
            params={
                "phone": phone,
                "text": text_payload,
                "apikey": api_key,
            },
        )
        for phone, api_key in targets
    ]
    return requests, invalid_count


def build_whatsapp_requests(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    click_url: str = "",
) -> list[HttpNotificationRequest]:
    """Build parallel CallMeBot WhatsApp GET requests for all configured recipients."""
    requests, _ = _build_callmebot_requests(
        channel="whatsapp",
        display_name="WhatsApp",
        enabled=cfg.whatsapp_enabled,
        raw_phone=cfg.whatsapp_phone,
        raw_api_key=cfg.whatsapp_api_key,
        endpoint_url="https://api.callmebot.com/whatsapp.php",
        title=title,
        message=message,
        click_url=click_url,
        allow_uuid=False,
    )
    return requests


def build_whatsapp_request(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    click_url: str = "",
) -> HttpNotificationRequest | None:
    """Build the first CallMeBot WhatsApp GET request when enabled and configured."""
    requests = build_whatsapp_requests(cfg, title=title, message=message, click_url=click_url)
    return requests[0] if requests else None


def _build_whatsapp_bridge_requests_with_errors(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    click_url: str = "",
) -> tuple[list[HttpNotificationRequest], int]:
    if not cfg.whatsapp_bridge_enabled:
        return [], 0
    bridge_url = (cfg.whatsapp_bridge_url or "").strip().rstrip("/")
    token = (cfg.whatsapp_bridge_token or "").strip()
    raw_recipients = _split_multi_values(cfg.whatsapp_bridge_recipients)
    if not bridge_url or not (is_loopback_bridge_url(bridge_url) or _is_https_url(bridge_url)):
        logger.warning(
            "WhatsApp Bridge enabled but URL %r is invalid (must be loopback http://127.0.0.1|localhost or https://).",
            bridge_url,
        )
        return [], 1
    if not token:
        logger.warning("WhatsApp Bridge enabled but token is missing; skipping.")
        return [], 1
    if not raw_recipients:
        logger.warning("WhatsApp Bridge enabled but recipients are missing; skipping.")
        return [], 1

    recipients: list[str] = []
    seen_digits: set[str] = set()
    invalid_count = 0
    for entry in raw_recipients:
        cleaned_phone = _CALLMEBOT_PHONE_CLEAN_RE.sub("", entry)
        if not _CALLMEBOT_PHONE_VALID_RE.match(cleaned_phone):
            logger.warning("WhatsApp Bridge recipient %r is not a valid phone number; skipping.", entry)
            invalid_count += 1
            continue
        digits = cleaned_phone.lstrip("+")
        if digits not in seen_digits:
            seen_digits.add(digits)
            recipients.append(cleaned_phone)

    if not recipients:
        return [], max(1, invalid_count)

    text_body = _format_alert_text(title, message, click_url)
    return (
        [
            HttpNotificationRequest(
                channel="whatsapp_bridge",
                method="POST",
                url=bridge_url,
                headers={
                    "Content-Type": "application/json",
                    "X-Bridge-Token": token,
                },
                json_body={
                    "recipients": recipients,
                    "message": text_body,
                },
            )
        ],
        invalid_count,
    )


def build_whatsapp_bridge_requests(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    click_url: str = "",
) -> list[HttpNotificationRequest]:
    """Build local Baileys WhatsApp Bridge POST request for all configured phone numbers."""
    requests, _ = _build_whatsapp_bridge_requests_with_errors(
        cfg, title=title, message=message, click_url=click_url
    )
    return requests


def build_whatsapp_bridge_request(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    click_url: str = "",
) -> HttpNotificationRequest | None:
    """Build the local Baileys WhatsApp Bridge POST request when enabled and configured."""
    requests = build_whatsapp_bridge_requests(cfg, title=title, message=message, click_url=click_url)
    return requests[0] if requests else None


def build_signal_requests(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    click_url: str = "",
) -> list[HttpNotificationRequest]:
    """Build parallel CallMeBot Signal GET requests for all configured recipients."""
    requests, _ = _build_callmebot_requests(
        channel="signal",
        display_name="Signal",
        enabled=cfg.signal_enabled,
        raw_phone=cfg.signal_phone,
        raw_api_key=cfg.signal_api_key,
        endpoint_url="https://signal.callmebot.com/signal/send.php",
        title=title,
        message=message,
        click_url=click_url,
        allow_uuid=True,
    )
    return requests


def build_signal_request(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    click_url: str = "",
) -> HttpNotificationRequest | None:
    """Build the first CallMeBot Signal GET request when enabled and configured."""
    requests = build_signal_requests(cfg, title=title, message=message, click_url=click_url)
    return requests[0] if requests else None


async def send_smtp_email(
    cfg: NotificationConfig,
    *,
    subject: str,
    body: str,
    timeout_seconds: float = 10.0,
) -> bool:
    """Send an optional SMTP fallback email in a worker thread."""
    host = (cfg.smtp_host or "").strip()
    recipients = _parse_email_recipients(cfg.email_to)
    if not host or not recipients:
        return False

    from_addr = (cfg.smtp_from or cfg.email_from or cfg.smtp_username or "onboarding@resend.dev").strip()
    msg = EmailMessage()
    msg["Subject"] = (subject or "District Ticket Alert")[:250]
    msg["From"] = from_addr
    msg["To"] = ", ".join(recipients)
    msg.set_content(body)

    port = max(1, min(65535, int(cfg.smtp_port)))
    username = (cfg.smtp_username or "").strip()
    password = cfg.smtp_password or ""
    use_tls = bool(cfg.smtp_use_tls)

    def _send_sync() -> None:
        tls_context = ssl.create_default_context()
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=timeout_seconds, context=tls_context) as server:
                if username and password:
                    server.login(username, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=timeout_seconds) as server:
                if use_tls:
                    server.starttls(context=tls_context)
                if username and password:
                    server.login(username, password)
                server.send_message(msg)

    try:
        await asyncio.to_thread(_send_sync)
        logger.info("Backup SMTP email delivered via %s:%d", host, port)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to send SMTP backup email via %s:%d: %s", host, port, _redact_secrets(exc))
        return False


async def play_laptop_chime() -> bool:
    """Play a brief non-blocking multi-tone chime on the local machine when enabled."""

    def _play_sync() -> bool:
        if sys.platform == "win32":
            try:
                import winsound

                for freq, dur_ms in ((523, 120), (659, 120), (784, 140), (1047, 220)):
                    winsound.Beep(freq, dur_ms)
                return True
            except Exception:  # noqa: BLE001
                pass
        try:
            sys.stdout.write("\a")
            sys.stdout.flush()
            return True
        except Exception:  # noqa: BLE001
            return False

    try:
        return await asyncio.to_thread(_play_sync)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Laptop chime failed: %s", exc)
        return False


async def send_http_request(
    req: HttpNotificationRequest,
    *,
    client: httpx.AsyncClient | None = None,
    timeout_seconds: float = 10.0,
) -> bool:
    """Execute one backup channel HTTP request safely and return True on 2xx."""
    if not _is_allowed_channel_url(req.channel, req.url):
        logger.error("Refusing insecure URL for channel %s: %s", req.channel, _redact_secrets(req.url))
        return False

    try:
        http_client = client or get_shared_http_client(timeout_seconds=timeout_seconds)
        if req.method.upper() == "GET":
            resp = await http_client.get(
                req.url,
                headers=req.headers or None,
                params=req.params,
                timeout=timeout_seconds,
            )
        else:
            resp = await http_client.post(
                req.url,
                headers=req.headers or None,
                params=req.params,
                json=req.json_body,
                timeout=timeout_seconds,
            )
        resp.raise_for_status()
        if req.channel in {"gmail_webhook", "whatsapp_bridge"}:
            try:
                resp_data = resp.json()
            except ValueError:
                resp_data = None
            if isinstance(resp_data, dict) and resp_data.get("ok") is False:
                err_detail = _redact_secrets(resp_data.get("error") or "ok=false")
                logger.error("%s rejected alert: %s", req.channel, err_detail)
                return False
        logger.info("Backup alert delivered via %s (%s)", req.channel, resp.status_code)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.error("Backup alert failed via %s: %s", req.channel, _redact_secrets(exc))
        return False


async def _send_email_channel(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    click_url: str = "",
    client: httpx.AsyncClient | None = None,
    timeout_seconds: float = 10.0,
) -> bool:
    resend_reqs = build_resend_email_requests(cfg, title=title, message=message, click_url=click_url)
    if resend_reqs:
        outcomes = await asyncio.gather(
            *(send_http_request(req, client=client, timeout_seconds=timeout_seconds) for req in resend_reqs),
            return_exceptions=True,
        )
        ok = all(not isinstance(out, BaseException) and bool(out) for out in outcomes)
        if ok or not (cfg.smtp_host or "").strip():
            return ok
    if (cfg.smtp_host or "").strip() and _parse_email_recipients(cfg.email_to):
        return await send_smtp_email(
            cfg,
            subject=title,
            body=_format_alert_text(title, message, click_url),
            timeout_seconds=timeout_seconds,
        )
    logger.warning("Email enabled but neither Resend API key nor SMTP host + recipient is configured; skipping.")
    return False


async def send_all_notifications(
    cfg: NotificationConfig,
    ntfy_payload: NtfyPayload | None = None,
    *,
    title: str = "",
    message: str = "",
    priority: str = "default",
    click_url: str = "",
    alert_type: str = "ALERT",
    timeout_seconds: float = 10.0,
    ntfy_sender: Callable[[NtfyPayload], Awaitable[bool]] | None = None,
) -> dict[str, bool]:
    """Dispatch ntfy and all enabled backup channels (and all recipients) concurrently via a shared pool."""
    eff_title = title or (ntfy_payload.plain_title if ntfy_payload else "") or (
        ntfy_payload.headers.get("Title", "District Ticket Alert") if ntfy_payload else "District Ticket Alert"
    )
    eff_message = message or (ntfy_payload.plain_body if ntfy_payload else "") or (
        ntfy_payload.body if ntfy_payload else ""
    )
    eff_priority = priority if priority != "default" else (ntfy_payload.priority if ntfy_payload else "default")
    eff_click = click_url or (ntfy_payload.click_url if ntfy_payload else "")
    eff_type = alert_type if alert_type != "ALERT" else (ntfy_payload.alert_type if ntfy_payload else "ALERT")

    http_requests: list[HttpNotificationRequest] = []
    channel_invalid_counts: dict[str, int] = {}
    results: dict[str, bool] = {}

    optional_http_channels: list[
        tuple[str, bool, Callable[[], tuple[list[HttpNotificationRequest], int]]]
    ] = [
        (
            "telegram",
            bool(cfg.telegram_enabled),
            lambda: _build_telegram_requests_with_errors(
                cfg, title=eff_title, message=eff_message, click_url=eff_click
            ),
        ),
        (
            "discord",
            bool(cfg.discord_enabled),
            lambda: _build_discord_requests_with_errors(
                cfg,
                title=eff_title,
                message=eff_message,
                priority=eff_priority,
                click_url=eff_click,
                alert_type=eff_type,
            ),
        ),
        (
            "pushover",
            bool(cfg.pushover_enabled),
            lambda: _build_pushover_requests_with_errors(
                cfg, title=eff_title, message=eff_message, click_url=eff_click
            ),
        ),
        (
            "gmail_webhook",
            bool(cfg.gmail_webhook_enabled),
            lambda: _build_gmail_webhook_requests_with_errors(
                cfg, title=eff_title, message=eff_message, click_url=eff_click
            ),
        ),
        (
            "whatsapp",
            bool(cfg.whatsapp_enabled),
            lambda: _build_callmebot_requests(
                channel="whatsapp",
                display_name="WhatsApp",
                enabled=cfg.whatsapp_enabled,
                raw_phone=cfg.whatsapp_phone,
                raw_api_key=cfg.whatsapp_api_key,
                endpoint_url="https://api.callmebot.com/whatsapp.php",
                title=eff_title,
                message=eff_message,
                click_url=eff_click,
                allow_uuid=False,
            ),
        ),
        (
            "whatsapp_bridge",
            bool(cfg.whatsapp_bridge_enabled),
            lambda: _build_whatsapp_bridge_requests_with_errors(
                cfg, title=eff_title, message=eff_message, click_url=eff_click
            ),
        ),
        (
            "signal",
            bool(cfg.signal_enabled),
            lambda: _build_callmebot_requests(
                channel="signal",
                display_name="Signal",
                enabled=cfg.signal_enabled,
                raw_phone=cfg.signal_phone,
                raw_api_key=cfg.signal_api_key,
                endpoint_url="https://signal.callmebot.com/signal/send.php",
                title=eff_title,
                message=eff_message,
                click_url=eff_click,
                allow_uuid=True,
            ),
        ),
    ]
    for channel_name, is_enabled, build_fn in optional_http_channels:
        if is_enabled:
            reqs, invalid_count = build_fn()
            channel_invalid_counts[channel_name] = invalid_count
            if reqs:
                http_requests.extend(reqs)
            else:
                results[channel_name] = False

    needs_client = bool(
        (ntfy_payload is not None and ntfy_sender is None)
        or http_requests
        or (cfg.email_enabled and (cfg.resend_api_key or "").strip() and _parse_email_recipients(cfg.email_to))
    )
    shared_client = get_shared_http_client(timeout_seconds=timeout_seconds) if needs_client else None

    task_names: list[str] = []
    coros: list[Awaitable[bool]] = []

    if ntfy_payload is not None:
        task_names.append("ntfy")
        if ntfy_sender is not None:
            coros.append(ntfy_sender(ntfy_payload))
        else:
            coros.append(send_ntfy(ntfy_payload, timeout_seconds=timeout_seconds, client=shared_client))

    for req in http_requests:
        task_names.append(req.channel)
        coros.append(send_http_request(req, client=shared_client, timeout_seconds=timeout_seconds))

    if cfg.email_enabled:
        task_names.append("email")
        coros.append(
            _send_email_channel(
                cfg,
                title=eff_title,
                message=eff_message,
                click_url=eff_click,
                client=shared_client,
                timeout_seconds=timeout_seconds,
            )
        )

    if cfg.laptop_chime_enabled and eff_type.upper() in {"SEAT_LOCKED", "TEST_ALARM"}:
        task_names.append("laptop_chime")
        coros.append(play_laptop_chime())

    if not coros:
        return results

    outcomes = await asyncio.gather(*coros, return_exceptions=True)
    grouped_outcomes: dict[str, list[bool]] = {}
    for name, outcome in zip(task_names, outcomes):
        if isinstance(outcome, BaseException):
            logger.error("Notification channel %s raised unexpected error: %s", name, _redact_secrets(outcome))
            ok = False
        else:
            ok = bool(outcome)
        grouped_outcomes.setdefault(name, []).append(ok)

    for name, ch_outcomes in grouped_outcomes.items():
        has_invalid = channel_invalid_counts.get(name, 0) > 0
        results[name] = (not has_invalid) and all(ch_outcomes)

    return results


async def send_ntfy(
    payload: NtfyPayload,
    timeout_seconds: float = 10.0,
    *,
    client: httpx.AsyncClient | None = None,
    max_attempts: int = 3,
) -> bool:
    """Send an ntfy notification asynchronously via the shared ``httpx.AsyncClient`` pool.

    Retries up to ``max_attempts`` times on network errors, 5xx, and 429 (honoring a
    short ``Retry-After`` header), resending the identical encoded body so the client
    can deduplicate. Non-429 4xx responses are never retried.
    """
    if not _is_https_url(payload.url):
        logger.error("Refusing insecure non-HTTPS ntfy URL: %s", _redact_secrets(payload.url))
        return False

    attempts = max(1, int(max_attempts))
    body_bytes = payload.body.encode("utf-8")
    http_client = client or get_shared_http_client(timeout_seconds=timeout_seconds)

    for attempt in range(1, attempts + 1):
        try:
            resp = await http_client.post(
                payload.url,
                headers=payload.headers,
                content=body_bytes,
                timeout=timeout_seconds,
            )
            status = resp.status_code
            if status == 429 or status >= 500:
                if attempt < attempts:
                    delay = 0.25 * (2 ** (attempt - 1))
                    retry_after_raw = resp.headers.get("Retry-After") if hasattr(resp, "headers") else None
                    if retry_after_raw is not None:
                        try:
                            delay = max(0.0, min(float(retry_after_raw.strip()), 5.0))
                        except (TypeError, ValueError):
                            pass
                    logger.warning(
                        "ntfy temporary failure (%s) attempt %d/%d -> %s; retrying in %.2fs",
                        status,
                        attempt,
                        attempts,
                        _redact_secrets(payload.url),
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                resp.raise_for_status()
            elif 400 <= status < 500:
                resp.raise_for_status()
            else:
                resp.raise_for_status()
                logger.info("ntfy alert delivered (%s) -> %s", status, _redact_secrets(payload.url))
                return True
        except httpx.RequestError as exc:
            if attempt < attempts:
                delay = 0.25 * (2 ** (attempt - 1))
                logger.warning(
                    "ntfy network error attempt %d/%d -> %s (%s); retrying in %.2fs",
                    attempt,
                    attempts,
                    _redact_secrets(payload.url),
                    _redact_secrets(exc),
                    delay,
                )
                await asyncio.sleep(delay)
                continue
            logger.error("Failed to send ntfy notification to %s: %s", _redact_secrets(payload.url), _redact_secrets(exc))
            return False
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to send ntfy notification to %s: %s", _redact_secrets(payload.url), _redact_secrets(exc))
            return False

    return False
