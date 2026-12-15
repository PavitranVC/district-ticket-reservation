"""Async ntfy.sh push notification client using httpx."""

from __future__ import annotations

from dataclasses import dataclass
import logging
from urllib.parse import quote
import httpx

from src.config import NotificationConfig, sanitize_ntfy_topic
from src.crypto_auth import sign_envelope


logger = logging.getLogger("ticket_bot.notifier")


@dataclass(frozen=True, slots=True)
class NtfyPayload:
    """Structured representation of an ntfy HTTP request."""

    url: str
    headers: dict[str, str]
    body: str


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
    url = _build_topic_url(cfg)
    headers = _base_headers(
        cfg,
        title=f"SEAT LOCKED: {movie} ({seat_label})",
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
        title=f"SEAT LOCKED: {movie} ({seat_label})",
        body=plain_body,
        priority="urgent",
        tags="rotating_light,ticket,cinema",
        click_url=checkout_url,
    )
    return NtfyPayload(url=url, headers=headers, body=signed_body)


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
    url = _build_topic_url(cfg)
    headers = _base_headers(
        cfg,
        title=f"BOOKING CONFIRMED: {movie} ({seat_label})",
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
        title=f"BOOKING CONFIRMED: {movie} ({seat_label})",
        body=plain_body,
        priority="high",
        tags="white_check_mark,ticket,cinema",
        click_url=confirmation_url,
    )
    return NtfyPayload(url=url, headers=headers, body=signed_body)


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
    headers = _base_headers(
        cfg,
        title=title,
        priority="urgent" if auto_rebook else "high",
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
        priority="urgent" if auto_rebook else "high",
        tags="warning,rotating_light,ticket",
        click_url=resume_url,
    )
    return NtfyPayload(url=url, headers=headers, body=signed_body)


def build_captcha_payload(
    cfg: NotificationConfig,
    *,
    reason: str,
    page_url: str = "",
    mode: str = "prod",
) -> NtfyPayload:
    """Build a distinct high-priority ntfy.sh alert when manual CAPTCHA/verification is needed."""
    url = _build_topic_url(cfg)
    headers = _base_headers(
        cfg,
        title=f"CAPTCHA / Verification needed ({mode.upper()})",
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
        title=f"CAPTCHA / Verification needed ({mode.upper()})",
        body=plain_body,
        priority="urgent",
        tags="warning,shield,lock",
        click_url=page_url or None,
    )
    return NtfyPayload(url=url, headers=headers, body=signed_body)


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
    return NtfyPayload(url=url, headers=headers, body=signed_body)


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
