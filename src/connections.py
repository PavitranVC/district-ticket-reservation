"""Alert channels, WhatsApp bridge and phone pairing for the desktop app.

Channel secrets are stored encrypted with Windows DPAPI in the git-ignored logs folder and are
never sent back to the page: it only learns which fields are filled in.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Mapping
import contextlib
import dataclasses
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
from typing import Any

import httpx

from src.config import BotConfig, NotificationConfig, validate_config
from src.crypto_auth import generate_auth_key, is_master_key_format, is_strict_https_url, key_fingerprint
from src.local_vault import VaultCodec, get_default_codec, load_vault_credentials, save_vault_credentials
from src.notifier import build_status_payload, close_shared_http_client, send_all_notifications, send_ntfy
from src.picker_server import PickerError

# channel -> (label, enabled flag, [(field, label, is_secret)])
CHANNELS: dict[str, tuple[str, str, list[tuple[str, str, bool]]]] = {
    "telegram": ("Telegram", "telegram_enabled", [
        ("telegram_bot_token", "Bot token", True), ("telegram_chat_id", "Chat ID", False)]),
    "whatsapp_bridge": ("WhatsApp (this PC)", "whatsapp_bridge_enabled", [
        ("whatsapp_bridge_recipients", "Phone numbers, comma separated", False)]),
    "whatsapp": ("WhatsApp (CallMeBot)", "whatsapp_enabled", [
        ("whatsapp_phone", "Phone number", False), ("whatsapp_api_key", "API key", True)]),
    "discord": ("Discord", "discord_enabled", [("discord_webhook_url", "Webhook address", True)]),
    "pushover": ("Pushover", "pushover_enabled", [
        ("pushover_app_token", "App token", True), ("pushover_user_key", "User key", True)]),
    "gmail": ("Gmail", "gmail_webhook_enabled", [
        ("gmail_webhook_url", "Script address", True), ("gmail_webhook_secret", "Script secret", True),
        ("gmail_to", "Send to", False)]),
    "email": ("Email (Resend)", "email_enabled", [
        ("resend_api_key", "API key", True), ("email_to", "Send to", False)]),
    "signal": ("Signal", "signal_enabled", [
        ("signal_phone", "Phone number", False), ("signal_api_key", "API key", True)]),
    "laptop_chime": ("Sound on this PC", "laptop_chime_enabled", []),
}
BRIDGE_DIR = Path(__file__).resolve().parents[1] / "whatsapp-bridge"
_FIELDS = {name for _l, flag, fields in CHANNELS.values() for name in (flag, *(f[0] for f in fields))}


def channel_needs_bridge(spec: tuple[str, str, Any], enabled: bool) -> bool:
    return enabled and spec[1] == "whatsapp_bridge_enabled"


class AlertSettings:
    """Encrypted overrides for the notification settings of the multi-movie tracker."""

    def __init__(self, path: Path, codec: VaultCodec | None = None) -> None:
        self.path = Path(path)
        self._codec = codec

    def load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {}
        raw = json.loads((self._codec or get_default_codec()).decrypt(self.path.read_bytes()).decode("utf-8"))
        return {k: v for k, v in raw.items() if k in _FIELDS} if isinstance(raw, dict) else {}

    def save(self, values: Mapping[str, Any]) -> None:
        data = (self._codec or get_default_codec()).encrypt(json.dumps(dict(values)).encode("utf-8"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(self.path.name + ".tmp")
        temp.write_bytes(data)
        os.replace(temp, self.path)

    def apply(self, notifications: NotificationConfig, values: Mapping[str, Any] | None = None) -> None:
        for name, value in (self.load() if values is None else values).items():
            setattr(notifications, name, value)
        token_file = BRIDGE_DIR / "bridge_token.txt"  # written by the bridge at its first start
        if notifications.whatsapp_bridge_enabled and not notifications.whatsapp_bridge_token and token_file.is_file():
            notifications.whatsapp_bridge_token = token_file.read_text(encoding="utf-8").strip() or None


class BridgeControl:
    """Run the local WhatsApp bridge as a hidden child process."""

    def __init__(self, folder: Path, health_url: str = "http://127.0.0.1:8787/health") -> None:
        self.folder = Path(folder)
        self._health_url = health_url
        self._process: subprocess.Popen[bytes] | None = None
        self.lines: deque[str] = deque(maxlen=80)

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def installed(self) -> bool:
        return (self.folder / "node_modules").is_dir() and shutil.which("node") is not None

    def start(self) -> None:
        if self.running:
            return
        node = shutil.which("node")
        if node is None or not self.installed():
            raise PickerError(409, "The WhatsApp bridge is not installed. Run npm install in whatsapp-bridge first.")
        self.lines.clear()
        self._process = subprocess.Popen(  # noqa: S603
            [node, "server.js"], cwd=self.folder, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        threading.Thread(target=self._read, args=(self._process,), daemon=True).start()

    def _read(self, process: subprocess.Popen[bytes]) -> None:
        with contextlib.suppress(OSError, ValueError):
            for raw in process.stdout or ():
                self.lines.append(raw.decode("utf-8", "replace").rstrip("\r\n"))

    def stop(self) -> None:
        process, self._process = self._process, None
        if process is not None and process.poll() is None:
            process.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(10)

    def status(self) -> dict[str, Any]:
        connected = False
        reachable = False
        with contextlib.suppress(Exception):
            health = httpx.get(self._health_url, timeout=1.0).json()
            reachable = True
            connected = bool(health.get("connected") or health.get("ready"))
        # The bridge draws its QR code with block characters; only those lines are shown.
        qr = [line for line in self.lines if line and set(line) <= set("\u2580\u2584\u2588 ")]
        return {
            "installed": self.installed(), "running": self.running or reachable, "ours": self.running,
            "connected": connected, "qr": "" if connected else "\n".join(qr[-40:]),
        }


class Connections:
    """What the Connections screen can read and change."""

    def __init__(
        self,
        settings: AlertSettings,
        bridge: BridgeControl,
        load_config: Callable[[], BotConfig],
        *,
        vault_path: Path | None = None,
        codec: VaultCodec | None = None,
        on_pairing_change: Callable[[], None] = lambda: None,
        link_status: Callable[[], dict[str, Any]] = dict,
    ) -> None:
        self.settings, self.bridge = settings, bridge
        self._load_config = load_config  # already includes the saved alert settings
        self._vault_path, self._codec = vault_path, codec
        self._on_pairing_change = on_pairing_change
        self._link_status = link_status
        self._mutex = threading.Lock()

    def notifications(self) -> NotificationConfig:
        return self._load_config().notifications

    def status(self) -> dict[str, Any]:
        cfg = self.notifications()
        key = cfg.effective_auth_key
        paired = is_master_key_format(key)
        mark = key_fingerprint(key) if paired else {}
        return {
            "channels": [
                {
                    "id": name, "label": label, "enabled": bool(getattr(cfg, flag)),
                    "fields": [
                        {"name": f, "label": text, "secret": secret, "filled": bool(getattr(cfg, f))}
                        for f, text, secret in fields
                    ],
                }
                for name, (label, flag, fields) in CHANNELS.items()
            ],
            "bridge": self.bridge.status(),
            "phone": {"paired": paired, "mark": mark.get("display") or mark.get("last4") or "", **self._link_status()},
        }

    def save_channel(self, body: Mapping[str, Any]) -> dict[str, Any]:
        spec = CHANNELS.get(str(body.get("channel")))
        fields, enabled = body.get("fields") or {}, body.get("enabled")
        if spec is None or not isinstance(enabled, bool) or not isinstance(fields, Mapping):
            raise PickerError(400, "Unknown alert channel or fields.")
        allowed = {f[0] for f in spec[2]}
        if any(k not in allowed or not isinstance(v, str) or len(v) > 2000 for k, v in fields.items()):
            raise PickerError(400, "Unknown alert channel or fields.")
        with self._mutex:
            old = self.settings.load()
            new = {**old, spec[1]: enabled, **{k: v.strip() for k, v in fields.items() if v.strip()}}
            cfg = self._load_config()
            self.settings.apply(cfg.notifications, new)
            if channel_needs_bridge(spec, enabled) and not cfg.notifications.whatsapp_bridge_token:
                raise PickerError(409, "Start WhatsApp on this PC once, then save this.")
            if any(k.endswith("_url") and v.strip() and not is_strict_https_url(v) for k, v in fields.items()):
                raise PickerError(400, "The address must start with https://.")
            if enabled and any(not getattr(cfg.notifications, f) for f in allowed):
                raise PickerError(400, "Fill in every field before turning this on.")
            try:
                validate_config(cfg)
            except ValueError:
                raise PickerError(400, "These details do not look right. Check them and try again.") from None
            self.settings.save(new)
        return {"state": "saved", "after_restart": True}

    def test(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """Send one real test alert to a single channel, only when the user presses Test."""
        channel = body.get("channel")
        cfg = dataclasses.replace(self.notifications())
        if channel != "phone" and channel not in CHANNELS:
            raise PickerError(400, "Unknown alert channel.")
        if channel == "phone" and not is_master_key_format(cfg.effective_auth_key):
            raise PickerError(409, "Pair the phone first.")
        for name, (_label, flag, _fields) in CHANNELS.items():
            if name != channel:
                setattr(cfg, flag, False)
            elif not getattr(cfg, flag):
                raise PickerError(409, "Turn this alert on and save it first.")
        title, message = "Seat tracker test", "Alerts from the seat tracker work."
        # High priority takes the phone's alarm path; a normal one would only be a silent notification.
        payload = (
            build_status_payload(cfg, title=title, message=message, priority="high", tags="rotating_light")
            if channel == "phone" else None
        )

        async def _send() -> dict[str, bool]:
            try:
                return await send_all_notifications(
                    cfg, payload, title=title, message=message, alert_type="TEST_ALARM", ntfy_sender=send_ntfy
                )
            finally:
                await close_shared_http_client()

        results = asyncio.run(_send())
        if not results or not all(results.values()):
            raise PickerError(502, "The test did not go through. Check the details and your internet.")
        return {"state": "sent"}

    def bridge_action(self, body: Mapping[str, Any]) -> dict[str, Any]:
        action = body.get("action")
        if action not in {"start", "stop"}:
            raise PickerError(400, "Field 'action' must be 'start' or 'stop'.")
        self.bridge.start() if action == "start" else self.bridge.stop()
        return {"state": "done"}

    def pairing(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """The QR text the phone scans. Creating a key is allowed only when there is none."""
        from pair_phone import generate_random_topic  # noqa: PLC0415

        with self._mutex:
            cfg = self.notifications()
            if not is_master_key_format(cfg.effective_auth_key):
                if body.get("create") is not True:
                    raise PickerError(409, "The phone is not paired yet.")
                if load_vault_credentials(path=self._vault_path, codec=self._codec):
                    raise PickerError(409, "A saved pairing exists but could not be used.")
                save_vault_credentials(
                    topic=generate_random_topic(), key=generate_auth_key(), server=cfg.ntfy_server,
                    path=self._vault_path, codec=self._codec,
                )
                self._on_pairing_change()
                cfg = self.notifications()
        data = {"v": 2, "topic": cfg.ntfy_topic, "key": cfg.effective_auth_key}
        if cfg.ntfy_server.rstrip("/") != "https://ntfy.sh":
            data["server"] = cfg.ntfy_server
        if cfg.ntfy_token:
            data["ntfy_token"] = cfg.ntfy_token
        return {"qr": json.dumps(data, separators=(",", ":"))}
