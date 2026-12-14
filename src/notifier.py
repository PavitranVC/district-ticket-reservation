"""Async ntfy.sh push notification client using httpx."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import httpx

from src.config import NotificationConfig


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
) -> NtfyPayload:
    """Build an urgent ntfy.sh payload when a seat is locked at checkout."""
    topic = cfg.ntfy_topic.strip().lstrip("/")
    url = f"{cfg.ntfy_server.rstrip('/')}/{topic}"

    title = _ascii_header(f"SEAT LOCKED: {movie} ({seat_label})")
    headers: dict[str, str] = {
        "Title": title,
        "Priority": "urgent",
        "Tags": "rotating_light,ticket,cinema",
    }
    if checkout_url:
        headers["Click"] = checkout_url
    if cfg.ntfy_token:
        headers["Authorization"] = f"Bearer {cfg.ntfy_token}"

    lines = [
        f"Movie: {movie}" + (f" ({format_label})" if format_label else ""),
        f"Theatre: {theatre}",
        f"Date/Showtime: {date_label} {showtime}".strip(),
        f"Seat: {seat_label}" + (f" [{tier_label}]" if tier_label else ""),
        f"HOLD TIMER: Complete payment within ~{cfg.seat_hold_minutes} minutes before seat lock expires!",
    ]
    if checkout_url:
        lines.append(f"Checkout URL: {checkout_url}")

    return NtfyPayload(url=url, headers=headers, body="\n".join(lines))


def build_captcha_payload(
    cfg: NotificationConfig,
    *,
    reason: str,
    page_url: str = "",
    mode: str = "prod",
) -> NtfyPayload:
    """Build a distinct high-priority ntfy.sh alert when manual CAPTCHA/verification is needed."""
    topic = cfg.ntfy_topic.strip().lstrip("/")
    url = f"{cfg.ntfy_server.rstrip('/')}/{topic}"

    headers: dict[str, str] = {
        "Title": _ascii_header(f"CAPTCHA / Verification needed ({mode.upper()})"),
        "Priority": "urgent",
        "Tags": "warning,shield,lock",
    }
    if cfg.ntfy_token:
        headers["Authorization"] = f"Bearer {cfg.ntfy_token}"

    lines = [
        "Manual intervention required: CAPTCHA / anti-bot verification detected.",
        f"Details: {reason}",
    ]
    if page_url:
        lines.append(f"Page: {page_url}")
    lines.append("Please solve the verification directly in the open Firefox window.")

    return NtfyPayload(url=url, headers=headers, body="\n".join(lines))


def build_status_payload(
    cfg: NotificationConfig,
    *,
    title: str,
    message: str,
    priority: str = "default",
    tags: str = "information_source",
) -> NtfyPayload:
    """Build a general status/error ntfy.sh notification payload."""
    topic = cfg.ntfy_topic.strip().lstrip("/")
    url = f"{cfg.ntfy_server.rstrip('/')}/{topic}"
    headers: dict[str, str] = {
        "Title": _ascii_header(title),
        "Priority": priority,
        "Tags": tags,
    }
    if cfg.ntfy_token:
        headers["Authorization"] = f"Bearer {cfg.ntfy_token}"
    return NtfyPayload(url=url, headers=headers, body=message)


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
