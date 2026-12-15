"""Async multi-channel notification client (ntfy.sh + Telegram, Discord, Pushover, Email, WhatsApp, Signal, chime)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from email.message import EmailMessage
import logging
import re
import smtplib
import sys
from typing import Any
from urllib.parse import quote
import httpx

from src.config import NotificationConfig, sanitize_ntfy_topic
from src.crypto_auth import sign_envelope


logger = logging.getLogger("ticket_bot.notifier")

_DISCORD_WEBHOOK_RE = re.compile(r"^https://(?:discord|discordapp)\.com/api\/webhooks/\S+$", re.IGNORECASE)
_CALLMEBOT_PHONE_CLEAN_RE = re.compile(r"[\s()-]+")
_CALLMEBOT_PHONE_VALID_RE = re.compile(r"^\+?\d{7,18}$")
_CALLMEBOT_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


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
        if cfg.ntfy_token:
            headers["Authorization"] = f"Bearer {cfg.ntfy_token}"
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
    if cfg.ntfy_token:
        headers["Authorization"] = f"Bearer {cfg.ntfy_token}"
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
    return sign_envelope(payload, auth_key)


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


def _is_http_url(url: str) -> bool:
    return bool(re.match(r"^https?://\S+$", (url or "").strip(), re.IGNORECASE))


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


def build_telegram_request(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    click_url: str = "",
) -> HttpNotificationRequest | None:
    """Build a Telegram Bot API sendMessage request when enabled and configured."""
    if not cfg.telegram_enabled:
        return None
    token = (cfg.telegram_bot_token or "").strip()
    chat_id = (cfg.telegram_chat_id or "").strip()
    if not token or not chat_id or any(ch in token for ch in (" ", "\t", "\n", "/", "?", "#")):
        logger.warning("Telegram enabled but bot token or chat ID is missing/invalid; skipping.")
        return None
    return HttpNotificationRequest(
        channel="telegram",
        method="POST",
        url=f"https://api.telegram.org/bot{token}/sendMessage",
        headers={"Content-Type": "application/json"},
        json_body={
            "chat_id": chat_id,
            "text": _format_alert_text(title, message, click_url)[:4096],
            "disable_web_page_preview": True,
        },
    )


def build_discord_request(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    priority: str = "default",
    click_url: str = "",
    alert_type: str = "ALERT",
) -> HttpNotificationRequest | None:
    """Build a Discord webhook JSON embed request when enabled and configured."""
    if not cfg.discord_enabled:
        return None
    webhook_url = (cfg.discord_webhook_url or "").strip()
    if not webhook_url or not _DISCORD_WEBHOOK_RE.match(webhook_url):
        logger.warning("Discord enabled but webhook URL is missing or invalid; skipping.")
        return None

    clean_title = (title or "").strip() or "District Ticket Alert"
    clean_msg = (message or "").strip() or clean_title
    embed: dict[str, Any] = {
        "title": clean_title[:256],
        "description": clean_msg[:4000],
        "color": _resolve_discord_color(alert_type, priority),
    }
    if _is_http_url(click_url):
        embed["url"] = click_url.strip()

    content = f"**{clean_title}**" if priority.strip().lower() == "urgent" else clean_title
    return HttpNotificationRequest(
        channel="discord",
        method="POST",
        url=webhook_url,
        headers={"Content-Type": "application/json"},
        json_body={
            "username": "District Ticket Watcher",
            "content": content,
            "embeds": [embed],
        },
    )


def build_pushover_request(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    click_url: str = "",
) -> HttpNotificationRequest | None:
    """Build a Pushover messages.json request (including retry=30, expire=300 for priority=2)."""
    if not cfg.pushover_enabled:
        return None
    app_token = (cfg.pushover_app_token or "").strip()
    user_key = (cfg.pushover_user_key or "").strip()
    if not app_token or not user_key:
        logger.warning("Pushover enabled but app_token or user_key is missing; skipping.")
        return None

    priority = max(-2, min(2, int(cfg.pushover_priority)))
    clean_title = (title or "").strip() or "District Ticket Alert"
    clean_msg = (message or "").strip() or clean_title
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
    if _is_http_url(click_url):
        body["url"] = click_url.strip()
        body["url_title"] = "Open District Checkout"

    return HttpNotificationRequest(
        channel="pushover",
        method="POST",
        url="https://api.pushover.net/1/messages.json",
        headers={"Content-Type": "application/json"},
        json_body=body,
    )


def _parse_email_recipients(raw_to: str | None) -> list[str]:
    return [
        addr.strip()
        for addr in (raw_to or "").split(",")
        if "@" in addr and not any(ch.isspace() for ch in addr.strip())
    ]


def build_resend_email_request(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    click_url: str = "",
) -> HttpNotificationRequest | None:
    """Build a Resend HTTP email request when enabled and configured."""
    if not cfg.email_enabled:
        return None
    api_key = (cfg.resend_api_key or "").strip()
    recipients = _parse_email_recipients(cfg.email_to)
    from_addr = (cfg.email_from or "").strip() or "onboarding@resend.dev"
    if not api_key or not recipients:
        return None
    if "@" not in from_addr or any(ch.isspace() for ch in from_addr):
        logger.warning("Email enabled but email_from is invalid; skipping Resend.")
        return None

    clean_title = (title or "").strip() or "District Ticket Alert"
    return HttpNotificationRequest(
        channel="email",
        method="POST",
        url="https://api.resend.com/emails",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json_body={
            "from": from_addr,
            "to": recipients,
            "subject": clean_title[:250],
            "text": _format_alert_text(clean_title, message, click_url),
        },
    )


def _normalize_callmebot_recipient(raw_recipient: str | None, *, allow_uuid: bool = False) -> str:
    cleaned = (raw_recipient or "").strip()
    if allow_uuid and _CALLMEBOT_UUID_RE.match(cleaned):
        return cleaned
    return _CALLMEBOT_PHONE_CLEAN_RE.sub("", cleaned)


def _is_valid_callmebot_recipient(recipient: str, *, allow_uuid: bool = False) -> bool:
    if _CALLMEBOT_PHONE_VALID_RE.match(recipient):
        return True
    return bool(allow_uuid and _CALLMEBOT_UUID_RE.match(recipient))


def _build_callmebot_request(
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
) -> HttpNotificationRequest | None:
    """Build a CallMeBot GET notification request shared by WhatsApp and Signal."""
    if not enabled:
        return None
    phone = _normalize_callmebot_recipient(raw_phone, allow_uuid=allow_uuid)
    api_key = (raw_api_key or "").strip()
    if not phone or not api_key or not _is_valid_callmebot_recipient(phone, allow_uuid=allow_uuid):
        logger.warning("%s enabled but phone or CallMeBot API key is missing/invalid; skipping.", display_name)
        return None
    return HttpNotificationRequest(
        channel=channel,
        method="GET",
        url=endpoint_url,
        params={
            "phone": phone,
            "text": _format_alert_text(title, message, click_url)[:2000],
            "apikey": api_key,
        },
    )


def build_whatsapp_request(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    click_url: str = "",
) -> HttpNotificationRequest | None:
    """Build a CallMeBot WhatsApp GET request when enabled and configured."""
    return _build_callmebot_request(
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


def build_signal_request(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    click_url: str = "",
) -> HttpNotificationRequest | None:
    """Build a CallMeBot Signal GET request when enabled and configured."""
    return _build_callmebot_request(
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
        if port == 465 and not use_tls:
            with smtplib.SMTP_SSL(host, port, timeout=timeout_seconds) as server:
                if username and password:
                    server.login(username, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=timeout_seconds) as server:
                if use_tls:
                    server.starttls()
                if username and password:
                    server.login(username, password)
                server.send_message(msg)

    try:
        await asyncio.to_thread(_send_sync)
        logger.info("Backup SMTP email delivered via %s:%d", host, port)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to send SMTP backup email via %s:%d: %s", host, port, exc)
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

    async def _do_send(http_client: httpx.AsyncClient) -> bool:
        if req.method.upper() == "GET":
            resp = await http_client.get(req.url, headers=req.headers or None, params=req.params)
        else:
            resp = await http_client.post(
                req.url,
                headers=req.headers or None,
                params=req.params,
                json=req.json_body,
            )
        resp.raise_for_status()
        logger.info("Backup alert delivered via %s (%s)", req.channel, resp.status_code)
        return True

    try:
        if client is not None:
            return await _do_send(client)
        async with httpx.AsyncClient(timeout=timeout_seconds) as local_client:
            return await _do_send(local_client)
    except Exception as exc:  # noqa: BLE001
        logger.error("Backup alert failed via %s: %s", req.channel, exc)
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
    resend_req = build_resend_email_request(cfg, title=title, message=message, click_url=click_url)
    if resend_req is not None:
        ok = await send_http_request(resend_req, client=client, timeout_seconds=timeout_seconds)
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
    """Dispatch ntfy and all enabled backup channels in parallel without mutual blocking."""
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
    results: dict[str, bool] = {}

    optional_http_channels: list[tuple[str, bool, Callable[[], HttpNotificationRequest | None]]] = [
        (
            "telegram",
            bool(cfg.telegram_enabled),
            lambda: build_telegram_request(cfg, title=eff_title, message=eff_message, click_url=eff_click),
        ),
        (
            "discord",
            bool(cfg.discord_enabled),
            lambda: build_discord_request(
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
            lambda: build_pushover_request(cfg, title=eff_title, message=eff_message, click_url=eff_click),
        ),
        (
            "whatsapp",
            bool(cfg.whatsapp_enabled),
            lambda: build_whatsapp_request(cfg, title=eff_title, message=eff_message, click_url=eff_click),
        ),
        (
            "signal",
            bool(cfg.signal_enabled),
            lambda: build_signal_request(cfg, title=eff_title, message=eff_message, click_url=eff_click),
        ),
    ]
    for channel_name, is_enabled, build_fn in optional_http_channels:
        if is_enabled:
            req = build_fn()
            if req is not None:
                http_requests.append(req)
            else:
                results[channel_name] = False

    needs_client = bool(
        http_requests
        or (cfg.email_enabled and (cfg.resend_api_key or "").strip() and _parse_email_recipients(cfg.email_to))
    )

    async def _run_with_client(shared_client: httpx.AsyncClient | None) -> None:
        task_names: list[str] = []
        coros: list[Awaitable[bool]] = []

        if ntfy_payload is not None:
            task_names.append("ntfy")
            coros.append((ntfy_sender or send_ntfy)(ntfy_payload))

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
            return

        outcomes = await asyncio.gather(*coros, return_exceptions=True)
        for name, outcome in zip(task_names, outcomes):
            if isinstance(outcome, BaseException):
                logger.error("Notification channel %s raised unexpected error: %s", name, outcome)
                results[name] = False
            else:
                results[name] = bool(outcome)

    if needs_client:
        async with httpx.AsyncClient(timeout=timeout_seconds) as shared_client:
            await _run_with_client(shared_client)
    else:
        await _run_with_client(None)

    return results


async def send_ntfy(payload: NtfyPayload, timeout_seconds: float = 10.0) -> bool:
    """Send an ntfy notification asynchronously via ``httpx.AsyncClient``."""
    try:
        async with httpx.AsyncClient(timeout=timeout_seconds) as client:
            resp = await client.post(
                payload.url,
                headers=payload.headers,
                content=payload.body.encode("utf-8"),
            )
            resp.raise_for_status()
            logger.info("ntfy alert delivered (%s) -> %s", resp.status_code, payload.url)
            return True
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to send ntfy notification to %s: %s", payload.url, exc)
        return False
