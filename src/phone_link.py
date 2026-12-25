"""Light phone control: small encrypted requests over ntfy, answered by the desktop app.

The phone never opens District. It sends ``{"op", "body"}`` to ``<topic>-app`` and reads the
answer from ``<topic>-app-out``. Both directions use the existing v2 envelope unchanged, with
their own channel names, so an alert or a bot command can never be replayed as an app request.
"""

from __future__ import annotations

import base64
from collections import deque
from collections.abc import Callable, Iterator, Mapping
import contextlib
import hashlib
import json
import logging
import threading
import time
from typing import Any
import zlib

import httpx

from src.config import NotificationConfig, sanitize_ntfy_topic
from src.crypto_auth import (
    MAX_CLOCK_SKEW_MS,
    NonceReplayCache,
    is_master_key_format,
    is_strict_https_url,
    sign_envelope,
    verify_envelope,
)
from src.picker_server import PickerError

logger = logging.getLogger("ticket_bot.phone")

REQUEST_SUFFIX, REPLY_SUFFIX = "-app", "-app-out"
REQUEST_CHANNEL, REPLY_CHANNEL = "app-request", "app-reply"
CHUNK_BYTES = 1900  # keeps each encrypted message under ntfy's 4096-byte limit
MAX_PARTS = 8
MAX_REPLIES_PER_DAY = 150  # ntfy.sh allows 250 a day; seat alerts must always have room
DAY_MS = 24 * 3600_000


def short_id(show_key: str) -> str:
    return hashlib.sha256(show_key.encode("utf-8")).hexdigest()[:10]


def encode_reply(request_id: str, status: int, data: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Split one answer into encrypted-message-sized parts."""
    packed = zlib.compress(json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8"), 9)
    chunks = [packed[i:i + CHUNK_BYTES] for i in range(0, len(packed), CHUNK_BYTES)]
    if len(chunks) > MAX_PARTS:
        return encode_reply(request_id, 413, {"error": "Too much to show on the phone. Use the PC for this one."})
    return [
        {
            "type": "APP_REPLY", "re": request_id, "status": status, "part": i, "parts": len(chunks),
            "data": base64.b64encode(chunk).decode("ascii"),
        }
        for i, chunk in enumerate(chunks)
    ]


class PhoneApi:
    """The few operations the phone may use, all answered by the app service."""

    def __init__(self, service: Any) -> None:
        self._service = service
        self._ops: dict[str, Callable[[Mapping[str, Any]], dict[str, Any]]] = {
            "home": lambda _b: self.home(),
            "tracker": lambda b: self._then_home(service.tracker_action, b),
            "run": lambda b: self._then_home(service.run_action, b),
            "mode": lambda b: self._then_home(service.set_mode, b),
            "refresh": lambda b: dict(service.refresh({"run_id": b.get("run_id")})),
            "shows": self.shows,
            "track": self.track,
        }

    def handle(self, op: Any, body: Any) -> tuple[int, dict[str, Any]]:
        action = self._ops.get(op) if isinstance(op, str) else None
        if action is None or not isinstance(body, Mapping):
            return 400, {"error": "Update the phone app; the PC does not know this request."}
        try:
            return 200, action(body)
        except PickerError as exc:
            return exc.status, {"error": exc.message}
        except Exception as exc:  # noqa: BLE001
            logger.warning("[PHONE] Request failed (%s).", type(exc).__name__)
            return 500, {"error": "The PC could not do that."}

    def _then_home(self, action: Callable[[Mapping[str, Any]], Any], body: Mapping[str, Any]) -> dict[str, Any]:
        action(body)
        return self.home()

    def home(self) -> dict[str, Any]:
        full = self._service.home()
        names = ("tracker", "plan", "mode", "modes", "loads", "blocked_until_ms", "paused_until_ms", "live")
        return {**{name: full[name] for name in names}, "archived": full["archived"][:15]}

    def shows(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """One date of one movie, with repeated names sent once."""
        full = self._service.listing(str(body.get("run_id") or ""))
        rows = [r for r in full["shows"] if r["date"]]
        days = sorted({r["date"] for r in rows} | set(full["dates"]))
        open_days = [d for d in days if any(r["date"] == d and r["listed_now"] and not r["started"] for r in rows)]
        day = body.get("date")
        if day not in days:
            day = (open_days or days or [""])[0]
        shown = sorted((r for r in rows if r["date"] == day), key=lambda r: (r["theatre"], r["format"], r["time"]))
        theatres = list(dict.fromkeys(r["theatre"] for r in shown))
        formats = list(dict.fromkeys(r["format"] for r in shown))
        flag = lambda r: (  # noqa: E731 - bit order is shared with ShowRow in the Android app
            r["tracked"] | r["must_have"] << 1 | r["started"] << 2 | (not r["availability"]) << 3
            | (not r["listed_now"]) << 4 | r["followed"] << 5
        )
        return {
            "run_id": full["run_id"], "title": full["title"], "date": day,
            "dates": [[d, sum(r["date"] == d and r["tracked"] and not r["started"] for r in rows)] for d in days],
            "theatres": theatres, "formats": formats,
            "shows": [
                [short_id(r["show_key"]), theatres.index(r["theatre"]), formats.index(r["format"]), r["time"], flag(r)]
                for r in shown
            ],
            "refresh": (full["refresh"] or {}).get("state"),
        }

    def track(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """Apply taps made on the phone with the same rules as tapping in the picker."""
        on, off = body.get("on") or [], body.get("off") or []
        star, unstar = body.get("star") or [], body.get("unstar") or []
        if isinstance(star, str):  # phone app 2.11.0 sends its single star as text
            star = [star]
        if not all(isinstance(v, list) and len(v) <= 200 for v in (on, off, star, unstar)):
            raise PickerError(400, "Too many changes at once.")
        full = self._service.listing(str(body.get("run_id") or ""))
        rows = {short_id(r["show_key"]): r for r in full["shows"]}
        if any(not isinstance(i, str) or i not in rows for i in [*on, *off, *star, *unstar]):
            raise PickerError(409, "The show list changed. Pull it again on the phone.")
        choices = dict(full["choices"])
        picks, skips, stars = list(choices["picks"]), list(choices["skips"]), list(choices["starred"])
        for item in [*on, *star]:
            row, key = rows[item], rows[item]["show_key"]
            if key in skips:
                skips.remove(key)
            if not row["followed"] and key not in picks:
                picks.append(key)
        for item in off:
            row, key = rows[item], rows[item]["show_key"]
            if key in picks:
                picks.remove(key)
            if row["followed"] and key not in skips:
                skips.append(key)
        if "star" in body and body["star"] is None:  # ...and null to remove it
            stars = []
        gone = {rows[item]["show_key"] for item in [*off, *unstar]}
        stars = [key for key in stars if key not in gone]
        stars.extend(key for item in star if (key := rows[item]["show_key"]) not in stars)
        self._service.save({
            **choices, "picks": picks, "skips": skips,
            "must_have_show": stars[0] if stars else None, "starred": stars,
            "run_id": full["run_id"], "version": full["version"],
        })
        return self.shows({"run_id": full["run_id"], "date": body.get("date")})


class PhoneLink:
    """Background listener that answers the paired phone. Nothing runs until it is paired."""

    def __init__(
        self,
        api: PhoneApi,
        load_notifications: Callable[[], NotificationConfig],
        *,
        client_factory: Callable[[], httpx.Client] | None = None,
        clock_ms: Callable[[], int] = lambda: int(time.time() * 1000),
    ) -> None:
        self._api = api
        self._load = load_notifications
        self._client_factory = client_factory or (
            lambda: httpx.Client(timeout=httpx.Timeout(15.0, read=75.0), follow_redirects=False)
        )
        self._clock_ms = clock_ms
        self._stop = threading.Event()
        self._reload = threading.Event()
        self._nonces = NonceReplayCache()
        self._sent: deque[int] = deque()
        self._started_ms = clock_ms()
        self.state = "off"
        self.last_request_ms: int | None = None

    def start(self) -> None:
        threading.Thread(target=self._loop, name="phone-link", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def reload(self) -> None:
        """Pick up a new pairing at the next chance."""
        self._reload.set()

    @staticmethod
    def usable(cfg: NotificationConfig) -> bool:
        return (
            bool(sanitize_ntfy_topic(cfg.ntfy_topic))
            and is_master_key_format(cfg.effective_auth_key)
            and is_strict_https_url(cfg.ntfy_server)
        )

    def _loop(self) -> None:
        delay = 2.0
        while not self._stop.is_set():
            self._reload.clear()
            try:
                cfg = self._load()
                if not self.usable(cfg):
                    self.state = "not_paired"
                    self._reload.wait(30)
                    continue
                with self._client_factory() as client:
                    for event in self._events(client, cfg):
                        delay = 2.0
                        self.answer(client, cfg, event)
                        if self._stop.is_set() or self._reload.is_set():
                            break
            except Exception as exc:  # noqa: BLE001 - never let the link die with the app running
                logger.info("[PHONE] Connection ended (%s).", type(exc).__name__)
            self.state = "reconnecting"
            self._stop.wait(delay)
            delay = min(60.0, delay * 2)

    @staticmethod
    def _headers(cfg: NotificationConfig) -> dict[str, str]:
        return {"Authorization": f"Bearer {cfg.ntfy_token}"} if cfg.ntfy_token else {}

    def _url(self, cfg: NotificationConfig, suffix: str) -> str:
        return f"{cfg.ntfy_server.rstrip('/')}/{sanitize_ntfy_topic(cfg.ntfy_topic)}{suffix}"

    def _events(self, client: httpx.Client, cfg: NotificationConfig) -> Iterator[Mapping[str, Any]]:
        with client.stream("GET", self._url(cfg, REQUEST_SUFFIX) + "/json", headers=self._headers(cfg)) as response:
            response.raise_for_status()
            self.state = "connected"
            for line in response.iter_lines():
                event = None
                with contextlib.suppress(ValueError):
                    event = json.loads(line)
                yield event if isinstance(event, Mapping) else {}

    def answer(self, client: httpx.Client, cfg: NotificationConfig, event: Mapping[str, Any]) -> bool:
        """Verify and answer one ntfy event; False when it was not a valid request."""
        message = event.get("message")
        if event.get("event") != "message" or not isinstance(message, str) or len(message) > 8192:
            return False
        topic = sanitize_ntfy_topic(cfg.ntfy_topic)
        key = cfg.effective_auth_key or ""
        result = verify_envelope(
            message, key, replay_cache=self._nonces, now_ms=self._clock_ms(), strict_v2_only=True,
            max_clock_skew_ms=MAX_CLOCK_SKEW_MS, expected_topic=topic + REQUEST_SUFFIX,
            expected_channel=REQUEST_CHANNEL, require_context_binding=True,
        )
        payload = result.payload or {}
        request_id = payload.get("id")
        if not result.valid or payload.get("type") != "APP_REQUEST" or not isinstance(request_id, str):
            return False
        if result.ts < self._started_ms:  # the nonce memory starts empty, so refuse anything older
            return False
        self.last_request_ms = self._clock_ms()
        status, data = self._api.handle(payload.get("op"), payload.get("body") or {})
        parts = encode_reply(request_id[:40], status, data)
        now = self._clock_ms()
        while self._sent and now - self._sent[0] >= DAY_MS:
            self._sent.popleft()
        if len(self._sent) + len(parts) > MAX_REPLIES_PER_DAY:
            logger.warning("[PHONE] Daily reply limit reached; keeping the rest for seat alerts.")
            return False
        for part in parts:
            self._sent.append(now)
            client.post(
                self._url(cfg, REPLY_SUFFIX),
                headers={**self._headers(cfg), "Title": "Encrypted App Reply", "Tags": "lock",
                         "Priority": "min", "Firebase": "no"},
                content=sign_envelope(
                    part, key, now_ms=self._clock_ms(), topic=topic + REPLY_SUFFIX, channel=REPLY_CHANNEL
                ).encode("utf-8"),
            ).raise_for_status()
        return True
