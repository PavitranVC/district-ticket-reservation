"""Typed configuration models and JSON loader for Production and Demo modes."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import re
from typing import Any, Optional
from urllib.parse import urlparse

from src.crypto_auth import is_master_key_format, is_strict_https_url, normalize_auth_key
from src.local_vault import apply_vault_to_notifications, load_vault_credentials


logger = logging.getLogger("ticket_bot.config")


PROJECT_ROOT = Path(__file__).resolve().parent.parent

_WHITESPACE_RE = re.compile(r"\s+")
_INVALID_NTFY_CHAR_KEEP_SPACE_RE = re.compile(r"[^A-Za-z0-9_\s-]+")


def sanitize_ntfy_topic(raw: str | None) -> str:
    """Normalize an ntfy.sh topic consistently with Android and Firefox components."""
    cleaned = (raw or "").strip().lstrip("/")
    cleaned = _INVALID_NTFY_CHAR_KEEP_SPACE_RE.sub("", cleaned).strip()
    cleaned = _WHITESPACE_RE.sub("-", cleaned)
    return cleaned.strip("-")


def normalize_preferred_rows(raw: Any) -> list[str]:
    """Parse and normalize preferred row labels into ordered uppercase tokens."""
    if raw is None:
        return []
    if isinstance(raw, str):
        items: list[Any] = [raw]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        raise ValueError(f"seat_selection.preferred_rows must be a list or string, got {raw!r}.")

    seen: set[str] = set()
    normalized: list[str] = []
    for item in items:
        for part in re.split(r"[\s,;]+", str(item or "")):
            cleaned = part.strip().upper()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                normalized.append(cleaned)
    return normalized


_LOOPBACK_BRIDGE_HOSTS = {"127.0.0.1", "localhost", "::1"}


def is_district_https_url(url: str | None) -> bool:
    """Return True only for strict https:// District.in URLs on default port."""
    clean = (url or "").strip()
    if not is_strict_https_url(clean):
        return False
    try:
        parsed = urlparse(clean)
        port = parsed.port
    except ValueError:
        return False
    if port is not None and port != 443:
        return False
    host = (parsed.hostname or "").lower()
    return host == "district.in" or host.endswith(".district.in")


def is_loopback_bridge_url(url: str | None) -> bool:
    """Return True only if ``url`` uses http(s):// on a loopback host without credentials."""
    clean = (url or "").strip()
    if not clean or any(ch.isspace() for ch in clean) or "\\" in clean:
        return False
    try:
        parsed = urlparse(clean)
        port = parsed.port
    except ValueError:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        return False
    host = (parsed.hostname or "").lower()
    return host in _LOOPBACK_BRIDGE_HOSTS


@dataclass(slots=True)
class TargetConfig:
    """Movie, theatre, format, date, and showtime matching target."""

    movie_names: list[str]
    city: str = "Chennai"
    theatre_required_all: list[str] = field(default_factory=lambda: ["palazzo"])
    theatre_required_any: list[str] = field(default_factory=lambda: ["pvr", "nexus", "vijaya"])
    theatre_exclude: list[str] = field(
        default_factory=lambda: [
            "vr mall",
            "anna nagar",
            "grand galada",
            "aerohub",
            "ampa",
            "heritage",
            "velachery",
            "phoenix",
            "inox",
            "cinepolis",
            "ags",
            "sathyam",
            "escape",
            "luxe",
            "sangam",
        ]
    )
    format_strict: str | None = "IMAX 2D"
    target_date: str = "27"
    target_month_hint: str | None = "Dec"
    preferred_time: str = "1:05 PM"
    time_window_minutes_before: int = 15
    time_window_minutes_after: int = 15
    seat_count: int = 1
    direct_movie_url: str | None = None
    direct_cinema_url: str | None = None
    movie_exclude_keywords: list[str] = field(default_factory=list)


@dataclass(slots=True)
class PollingConfig:
    """Polling cadence and timeout configuration."""

    min_interval_seconds: float = 45.0
    max_interval_seconds: float = 60.0
    max_attempts: int | None = None
    navigation_timeout_ms: int = 25000
    action_timeout_ms: int = 8000
    zero_sleep_on_match: bool = True
    auto_rebook_on_expire: bool = True


@dataclass(slots=True)
class SeatSelectionConfig:
    """Anti-parallelogram single-seat geometric scoring configuration."""

    excluded_tiers: list[str] = field(default_factory=lambda: ["Box", "VIP", "Recliner"])
    preferred_rows: list[str] = field(default_factory=list)
    middle_row_min_ratio: float = 0.40
    middle_row_max_ratio: float = 0.70
    ideal_row_ratio: float = 0.55
    center_col_min_ratio: float = 0.30
    center_col_max_ratio: float = 0.70
    adjacent_row_min_ratio: float = 0.25
    adjacent_row_max_ratio: float = 0.85
    non_wing_min_ratio: float = 0.25
    non_wing_max_ratio: float = 0.75
    outer_wall_exclude_ratio: float = 0.15
    allow_extreme_wall_fallback: bool = False


@dataclass(slots=True)
class BrowserConfig:
    """Firefox persistent context browser settings."""

    profile_dir: str = "./ff_profile"
    headless: bool = False
    base_url: str = "https://www.district.in"
    slow_mo_ms: int = 0
    viewport_width: int = 1440
    viewport_height: int = 920


@dataclass(slots=True)
class NotificationConfig:
    """ntfy.sh and optional backup notification channel settings."""

    ntfy_server: str = "https://ntfy.sh"
    ntfy_topic: str = "district-palazzo-ticket-alert"
    ntfy_token: str | None = None
    auth_key: Optional[str] = None
    remote_pin: Optional[str] = None
    strict_v2_only: bool | None = None
    seat_hold_minutes: int = 8
    notify_on_captcha: bool = True
    notify_on_start: bool = False

    # Backup notification channels (all optional, default False / None)
    telegram_enabled: bool = False
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None

    discord_enabled: bool = False
    discord_webhook_url: str | None = None

    pushover_enabled: bool = False
    pushover_app_token: str | None = None
    pushover_user_key: str | None = None
    pushover_priority: int = 2

    email_enabled: bool = False
    resend_api_key: str | None = None
    email_to: str | None = None
    email_from: str = "onboarding@resend.dev"
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_use_tls: bool = True
    smtp_from: str | None = None

    gmail_webhook_enabled: bool = False
    gmail_webhook_url: str | None = None
    gmail_webhook_secret: str | None = None
    gmail_to: str | None = None

    whatsapp_enabled: bool = False
    whatsapp_phone: str | None = None
    whatsapp_api_key: str | None = None

    whatsapp_bridge_enabled: bool = False
    whatsapp_bridge_url: str = "http://127.0.0.1:8787/send"
    whatsapp_bridge_token: str | None = None
    whatsapp_bridge_recipients: str | None = None

    signal_enabled: bool = False
    signal_phone: Optional[str] = None
    signal_api_key: Optional[str] = None

    laptop_chime_enabled: bool = False

    @property
    def effective_auth_key(self) -> Optional[str]:
        raw = self.auth_key or self.remote_pin
        if raw is None:
            return None
        cleaned = normalize_auth_key(raw)
        return cleaned or None

    @property
    def effective_strict_v2_only(self) -> bool:
        if self.strict_v2_only is not None:
            return bool(self.strict_v2_only)
        return is_master_key_format(self.effective_auth_key)


@dataclass(slots=True)
class SafetyConfig:
    """Hard safety guardrails (never submit payment automatically)."""

    stop_at_checkout: bool = True
    save_screenshots: bool = True
    screenshot_dir: str = "./screenshots"


@dataclass(slots=True)
class BotConfig:
    """Top-level configuration for District ticket reservation & monitoring."""

    mode: str
    target: TargetConfig
    polling: PollingConfig = field(default_factory=PollingConfig)
    seat_selection: SeatSelectionConfig = field(default_factory=SeatSelectionConfig)
    browser: BrowserConfig = field(default_factory=BrowserConfig)
    notifications: NotificationConfig = field(default_factory=NotificationConfig)
    safety: SafetyConfig = field(default_factory=SafetyConfig)

    def resolve_path(self, raw_path: str | Path, base_dir: Path | None = None) -> Path:
        """Resolve relative paths against ``PROJECT_ROOT`` (or ``base_dir``)."""
        path = Path(raw_path)
        if path.is_absolute():
            return path
        anchor = base_dir if base_dir is not None else PROJECT_ROOT
        return (anchor / path).resolve()


def _parse_bool_flag(raw_val: Any, *, field_name: str) -> bool:
    if isinstance(raw_val, bool):
        return raw_val
    if isinstance(raw_val, int) and raw_val in (0, 1):
        return bool(raw_val)
    if isinstance(raw_val, str):
        cleaned = raw_val.strip().lower()
        if cleaned in {"true", "1", "yes", "on"}:
            return True
        if cleaned in {"false", "0", "no", "off"}:
            return False
    raise ValueError(f"{field_name} must be a boolean value, got {raw_val!r}.")


def _first_nonempty_env(*names: str) -> str | None:
    for name in names:
        val = os.environ.get(name)
        if val is not None and val.strip():
            return val.strip()
    return None


def _merge_dataclass(cls: type[Any], data: dict[str, Any] | None) -> Any:
    if not data:
        return cls()
    valid_keys = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
    filtered = {k: v for k, v in data.items() if k in valid_keys}
    return cls(**filtered)


def validate_config(cfg: BotConfig) -> BotConfig:
    """Validate critical invariants across Production and Demo configurations."""
    if cfg.mode not in {"prod", "demo"}:
        raise ValueError(f"Unsupported mode {cfg.mode!r}; expected 'prod' or 'demo'.")
    if not cfg.target.movie_names:
        raise ValueError("target.movie_names must contain at least one movie name or alias.")
    if cfg.target.seat_count != 1:
        raise ValueError(f"target.seat_count must be 1 for single-seat lock mode, got {cfg.target.seat_count}.")
    if cfg.polling.min_interval_seconds <= 0 or cfg.polling.max_interval_seconds < cfg.polling.min_interval_seconds:
        raise ValueError("polling interval bounds must satisfy 0 < min_interval_seconds <= max_interval_seconds.")
    if cfg.target.time_window_minutes_before < 0 or cfg.target.time_window_minutes_after < 0:
        raise ValueError("Showtime window minutes must be non-negative.")
    if not (0.0 <= cfg.seat_selection.outer_wall_exclude_ratio < 0.40):
        raise ValueError("outer_wall_exclude_ratio must be in [0.0, 0.40).")
    cfg.seat_selection.preferred_rows = normalize_preferred_rows(cfg.seat_selection.preferred_rows)
    if not cfg.safety.stop_at_checkout:
        raise ValueError("safety.stop_at_checkout must remain True; automated payment submission is prohibited.")
    if cfg.notifications.seat_hold_minutes < 1:
        raise ValueError("notifications.seat_hold_minutes must be >= 1.")

    cfg.browser.base_url = cfg.browser.base_url.strip().rstrip("/")
    if not is_strict_https_url(cfg.browser.base_url):
        raise ValueError("browser.base_url must use https:// (insecure http:// is rejected).")

    if cfg.target.direct_movie_url is not None:
        cleaned_movie_url = str(cfg.target.direct_movie_url).strip()
        cfg.target.direct_movie_url = cleaned_movie_url or None
        if cfg.target.direct_movie_url is not None and not is_strict_https_url(cfg.target.direct_movie_url):
            raise ValueError("target.direct_movie_url must use https:// (insecure http:// is rejected).")

    if cfg.target.direct_cinema_url is not None:
        cleaned_cinema_url = str(cfg.target.direct_cinema_url).strip()
        cfg.target.direct_cinema_url = cleaned_cinema_url or None
        if cfg.target.direct_cinema_url is not None and not is_strict_https_url(cfg.target.direct_cinema_url):
            raise ValueError("target.direct_cinema_url must use https:// (insecure http:// is rejected).")

    cfg.notifications.ntfy_server = cfg.notifications.ntfy_server.strip().rstrip("/")
    if not is_strict_https_url(cfg.notifications.ntfy_server):
        raise ValueError("notifications.ntfy_server must use https:// (insecure http:// is rejected).")

    cfg.notifications.ntfy_topic = sanitize_ntfy_topic(cfg.notifications.ntfy_topic)
    if not cfg.notifications.ntfy_topic:
        raise ValueError("notifications.ntfy_topic cannot be empty.")
    if cfg.notifications.auth_key is not None:
        cleaned_auth = normalize_auth_key(cfg.notifications.auth_key)
        cfg.notifications.auth_key = cleaned_auth or None
    if cfg.notifications.remote_pin is not None:
        cleaned_pin = normalize_auth_key(cfg.notifications.remote_pin)
        cfg.notifications.remote_pin = cleaned_pin or None
    eff_key = cfg.notifications.auth_key or cfg.notifications.remote_pin
    if eff_key:
        cfg.notifications.auth_key = eff_key
        cfg.notifications.remote_pin = eff_key
    if cfg.notifications.strict_v2_only is not None:
        cfg.notifications.strict_v2_only = _parse_bool_flag(
            cfg.notifications.strict_v2_only,
            field_name="notifications.strict_v2_only",
        )
    elif is_master_key_format(eff_key):
        cfg.notifications.strict_v2_only = True

    for attr in (
        "ntfy_token",
        "telegram_bot_token",
        "telegram_chat_id",
        "discord_webhook_url",
        "pushover_app_token",
        "pushover_user_key",
        "resend_api_key",
        "email_to",
        "smtp_host",
        "smtp_username",
        "smtp_password",
        "smtp_from",
        "gmail_webhook_url",
        "gmail_webhook_secret",
        "gmail_to",
        "whatsapp_phone",
        "whatsapp_api_key",
        "whatsapp_bridge_token",
        "whatsapp_bridge_recipients",
        "signal_phone",
        "signal_api_key",
    ):
        val = getattr(cfg.notifications, attr)
        if val is not None:
            cleaned = str(val).strip()
            setattr(cfg.notifications, attr, cleaned or None)

    if cfg.notifications.ntfy_token is not None and any(ch.isspace() for ch in cfg.notifications.ntfy_token):
        raise ValueError("notifications.ntfy_token cannot contain whitespace.")

    cfg.notifications.gmail_webhook_enabled = _parse_bool_flag(
        cfg.notifications.gmail_webhook_enabled,
        field_name="notifications.gmail_webhook_enabled",
    )
    if cfg.notifications.gmail_webhook_url is not None and not is_strict_https_url(cfg.notifications.gmail_webhook_url):
        raise ValueError("notifications.gmail_webhook_url must use https:// (insecure http:// is rejected).")

    cfg.notifications.whatsapp_bridge_enabled = _parse_bool_flag(
        cfg.notifications.whatsapp_bridge_enabled,
        field_name="notifications.whatsapp_bridge_enabled",
    )
    raw_bridge_url = (cfg.notifications.whatsapp_bridge_url or "").strip().rstrip("/")
    cfg.notifications.whatsapp_bridge_url = raw_bridge_url or "http://127.0.0.1:8787/send"
    if not (
        is_loopback_bridge_url(cfg.notifications.whatsapp_bridge_url)
        or is_strict_https_url(cfg.notifications.whatsapp_bridge_url)
    ):
        raise ValueError(
            "notifications.whatsapp_bridge_url must use http://127.0.0.1, http://localhost, or https:// "
            "(insecure non-loopback http:// is rejected)."
        )

    cfg.notifications.signal_enabled = _parse_bool_flag(
        cfg.notifications.signal_enabled,
        field_name="notifications.signal_enabled",
    )
    cfg.notifications.email_from = (cfg.notifications.email_from or "").strip() or "onboarding@resend.dev"
    cfg.notifications.pushover_priority = max(-2, min(2, int(cfg.notifications.pushover_priority)))
    cfg.notifications.smtp_port = max(1, min(65535, int(cfg.notifications.smtp_port)))
    return cfg


def default_config_path(mode: str) -> Path:
    """Return the default config JSON path for ``prod`` or ``demo`` mode."""
    normalized = mode.strip().lower()
    if normalized == "prod":
        return PROJECT_ROOT / "config.prod.json"
    if normalized == "demo":
        return PROJECT_ROOT / "config.demo.json"
    raise ValueError(f"Unknown mode {mode!r}; expected 'prod' or 'demo'.")


def load_config(
    path: str | Path | None = None,
    *,
    mode: str | None = None,
    headless_override: bool | None = None,
    ntfy_topic_override: str | None = None,
) -> BotConfig:
    """Load, apply env/CLI overrides, and validate a ``BotConfig`` from JSON."""
    if path is None:
        selected_mode = mode or "demo"
        config_path = default_config_path(selected_mode)
    else:
        config_path = Path(path)
        if not config_path.is_absolute():
            config_path = (PROJECT_ROOT / config_path).resolve()

    if not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")

    raw: dict[str, Any] = json.loads(config_path.read_text(encoding="utf-8"))

    target = _merge_dataclass(TargetConfig, raw.get("target"))
    polling = _merge_dataclass(PollingConfig, raw.get("polling"))
    seat_selection = _merge_dataclass(SeatSelectionConfig, raw.get("seat_selection"))
    browser = _merge_dataclass(BrowserConfig, raw.get("browser"))
    notifications = _merge_dataclass(NotificationConfig, raw.get("notifications"))
    safety = _merge_dataclass(SafetyConfig, raw.get("safety"))

    raw_polling = raw.get("polling") or {}
    raw_notifications = raw.get("notifications") or {}
    if "auto_rebook_on_expire" not in raw_polling and "auto_rebook_on_expire" in raw_notifications:
        polling.auto_rebook_on_expire = bool(raw_notifications["auto_rebook_on_expire"])
    if notifications.strict_v2_only is None and "reject_legacy_v1" in raw_notifications:
        notifications.strict_v2_only = raw_notifications["reject_legacy_v1"]

    resolved_mode = (mode or raw.get("mode") or "demo").strip().lower()

    # Encrypted local vault load (precedence: CLI > Env > Vault > config.*.json)
    env_key = _first_nonempty_env("DISTRICT_AUTH_KEY", "AUTH_KEY", "DISTRICT_REMOTE_PIN", "REMOTE_PIN")
    try:
        vault_creds = load_vault_credentials()
    except Exception as exc:  # noqa: BLE001
        if env_key:
            logger.warning("Skipping unreadable local vault (%s); using key from environment.", type(exc).__name__)
            vault_creds = None
        else:
            raise RuntimeError(
                f"Encrypted local vault exists but could not be read ({type(exc).__name__}). "
                "Fix or remove the vault file, or set DISTRICT_AUTH_KEY to override."
            ) from exc
    if vault_creds:
        apply_vault_to_notifications(notifications, vault_creds, clear_missing_token=False)

    # Optional environment overrides for secrets / topic
    env_topic = _first_nonempty_env("DISTRICT_NTFY_TOPIC", "NTFY_TOPIC")
    if env_topic:
        notifications.ntfy_topic = env_topic
    env_token = _first_nonempty_env("DISTRICT_NTFY_TOKEN", "NTFY_TOKEN")
    if env_token:
        notifications.ntfy_token = env_token
    env_server = _first_nonempty_env("NTFY_SERVER")
    if env_server:
        notifications.ntfy_server = env_server
    env_key = _first_nonempty_env("DISTRICT_AUTH_KEY", "AUTH_KEY", "DISTRICT_REMOTE_PIN", "REMOTE_PIN")
    if env_key:
        cleaned_env_key = normalize_auth_key(env_key)
        notifications.auth_key = cleaned_env_key
        notifications.remote_pin = cleaned_env_key

    env_strict_v2 = _first_nonempty_env("DISTRICT_STRICT_V2_ONLY", "STRICT_V2_ONLY")
    if env_strict_v2 is not None:
        notifications.strict_v2_only = _parse_bool_flag(
            env_strict_v2,
            field_name="DISTRICT_STRICT_V2_ONLY/STRICT_V2_ONLY",
        )

    env_gmail_enabled = _first_nonempty_env("DISTRICT_GMAIL_WEBHOOK_ENABLED", "DISTRICT_GMAIL_ENABLED")
    if env_gmail_enabled is not None:
        notifications.gmail_webhook_enabled = _parse_bool_flag(
            env_gmail_enabled,
            field_name="DISTRICT_GMAIL_WEBHOOK_ENABLED/DISTRICT_GMAIL_ENABLED",
        )

    env_bridge_enabled = _first_nonempty_env("DISTRICT_WHATSAPP_BRIDGE_ENABLED", "WHATSAPP_BRIDGE_ENABLED")
    if env_bridge_enabled is not None:
        notifications.whatsapp_bridge_enabled = _parse_bool_flag(
            env_bridge_enabled,
            field_name="DISTRICT_WHATSAPP_BRIDGE_ENABLED/WHATSAPP_BRIDGE_ENABLED",
        )

    env_signal_enabled = _first_nonempty_env("DISTRICT_SIGNAL_ENABLED", "SIGNAL_ENABLED")
    if env_signal_enabled is not None:
        notifications.signal_enabled = _parse_bool_flag(
            env_signal_enabled,
            field_name="DISTRICT_SIGNAL_ENABLED/SIGNAL_ENABLED",
        )

    env_str_overrides: dict[str, tuple[str, ...]] = {
        "telegram_bot_token": ("DISTRICT_TELEGRAM_BOT_TOKEN",),
        "telegram_chat_id": ("DISTRICT_TELEGRAM_CHAT_ID",),
        "discord_webhook_url": ("DISTRICT_DISCORD_WEBHOOK_URL",),
        "pushover_app_token": ("DISTRICT_PUSHOVER_APP_TOKEN",),
        "pushover_user_key": ("DISTRICT_PUSHOVER_USER_KEY",),
        "resend_api_key": ("DISTRICT_RESEND_API_KEY",),
        "email_to": ("DISTRICT_EMAIL_TO",),
        "email_from": ("DISTRICT_EMAIL_FROM",),
        "smtp_host": ("DISTRICT_SMTP_HOST",),
        "smtp_username": ("DISTRICT_SMTP_USERNAME",),
        "smtp_password": ("DISTRICT_SMTP_PASSWORD",),
        "gmail_webhook_url": ("DISTRICT_GMAIL_WEBHOOK_URL", "DISTRICT_GMAIL_URL"),
        "gmail_webhook_secret": ("DISTRICT_GMAIL_WEBHOOK_SECRET", "DISTRICT_GMAIL_SECRET"),
        "gmail_to": ("DISTRICT_GMAIL_TO",),
        "whatsapp_phone": ("DISTRICT_WHATSAPP_PHONE",),
        "whatsapp_api_key": ("DISTRICT_WHATSAPP_API_KEY",),
        "whatsapp_bridge_url": ("DISTRICT_WHATSAPP_BRIDGE_URL", "WHATSAPP_BRIDGE_URL"),
        "whatsapp_bridge_token": ("DISTRICT_WHATSAPP_BRIDGE_TOKEN", "WHATSAPP_BRIDGE_TOKEN"),
        "whatsapp_bridge_recipients": ("DISTRICT_WHATSAPP_BRIDGE_RECIPIENTS", "WHATSAPP_BRIDGE_RECIPIENTS"),
        "signal_phone": ("DISTRICT_SIGNAL_PHONE", "SIGNAL_PHONE"),
        "signal_api_key": ("DISTRICT_SIGNAL_API_KEY", "SIGNAL_API_KEY"),
    }
    for attr, env_names in env_str_overrides.items():
        env_val = _first_nonempty_env(*env_names)
        if env_val is not None:
            setattr(notifications, attr, env_val)

    if ntfy_topic_override:
        notifications.ntfy_topic = ntfy_topic_override.strip()
    if headless_override is not None:
        browser.headless = headless_override

    cfg = BotConfig(
        mode=resolved_mode,
        target=target,
        polling=polling,
        seat_selection=seat_selection,
        browser=browser,
        notifications=notifications,
        safety=safety,
    )
    return validate_config(cfg)
