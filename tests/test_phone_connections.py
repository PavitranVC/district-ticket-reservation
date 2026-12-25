"""Phone link, alert settings, pairing, tray and options, with fake servers and temp files."""

from __future__ import annotations

import base64
import json
import threading
import time
import zlib
from pathlib import Path
from typing import Any

import httpx
import pytest

import src.connections as connections_module
import track_movies as tm
from src.app_server import load_app_options
from src.config import BotConfig, NotificationConfig
from src.connections import AlertSettings, BridgeControl, Connections
from src.crypto_auth import generate_auth_key, sign_envelope, verify_envelope
from src.local_vault import load_vault_credentials
from src.phone_link import (
    MAX_REPLIES_PER_DAY,
    REPLY_CHANNEL,
    REQUEST_CHANNEL,
    PhoneApi,
    PhoneLink,
    encode_reply,
    short_id,
)
from src.picker_server import PickerError
from src.tray import WM_CLOSE, WM_COMMAND, Tray, _user32
from src.watchlist import load_watchlist
from tests.test_multi_sweep import _make_cfg
from tests.test_picker_server import PALAZZO, SUN
from tests.test_seat_app import AppRig, browser, expect, page, rig, server  # noqa: F401 - fixtures

TOPIC, KEY = "test-topic-123", generate_auth_key()


def _bot_config() -> BotConfig:
    return BotConfig(mode="demo", target=_make_cfg().target)


class PlainCodec:
    def encrypt(self, plaintext: bytes) -> bytes:
        return b"x" + plaintext[::-1]

    def decrypt(self, ciphertext: bytes) -> bytes:
        return ciphertext[1:][::-1]


def _decode(bodies: list[str]) -> tuple[int, dict[str, Any]]:
    parts = []
    for body in bodies:
        result = verify_envelope(
            body, KEY, expected_topic=TOPIC + "-app-out", expected_channel=REPLY_CHANNEL,
            require_context_binding=True,
        )
        assert result.valid, result.reason
        parts.append(result.payload)
    parts.sort(key=lambda p: p["part"])
    assert [p["part"] for p in parts] == list(range(parts[0]["parts"]))
    return parts[0]["status"], json.loads(zlib.decompress(b"".join(base64.b64decode(p["data"]) for p in parts)))


class Phone:
    """A phone and an ntfy server, both in memory."""

    def __init__(self, rig: AppRig) -> None:  # noqa: F811
        self.posts: list[httpx.Request] = []
        self.link = PhoneLink(PhoneApi(rig.service), lambda: self.cfg)
        self.cfg = NotificationConfig(ntfy_topic=TOPIC, auth_key=KEY)
        self.client = httpx.Client(transport=httpx.MockTransport(self._receive))

    def _receive(self, request: httpx.Request) -> httpx.Response:
        self.posts.append(request)
        return httpx.Response(200)

    def event(self, op: str, body: dict[str, Any] | None = None, **sign: Any) -> dict[str, Any]:
        payload = {"type": "APP_REQUEST", "id": "r1", "op": op, "body": body or {}}
        sign = {"topic": TOPIC + "-app", "channel": REQUEST_CHANNEL, **sign}
        return {"event": "message", "message": sign_envelope(payload, sign.pop("key", KEY), **sign)}

    def ask(self, op: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        self.posts.clear()
        assert self.link.answer(self.client, self.cfg, self.event(op, body))
        assert all(r.url.path == f"/{TOPIC}-app-out" and len(r.content) < 4096 for r in self.posts)
        return _decode([r.content.decode("utf-8") for r in self.posts])


@pytest.fixture
def phone(rig: AppRig) -> Phone:  # noqa: F811
    return Phone(rig)


def test_phone_sees_and_controls_the_same_movies(rig: AppRig, phone: Phone) -> None:  # noqa: F811
    status, home = phone.ask("home")
    assert status == 200 and home["live"][0]["title"] == "Picker Movie" and "log" not in home
    assert phone.ask("run", {"run_id": rig.run.run_id, "action": "pause"})[1]["live"][0]["choice"] == "PAUSED"
    status, error = phone.ask("tracker", {"action": "start"})
    assert status == 409 and "No active movies" in error["error"]
    phone.ask("run", {"run_id": rig.run.run_id, "action": "resume"})
    assert phone.ask("tracker", {"action": "start"})[1]["tracker"]["state"] == "running"
    phone.ask("tracker", {"action": "stop"})
    assert rig.control.wait(20)
    assert phone.ask("mode", {"mode": "more_movies"})[1]["mode"] == "more_movies"
    for op, body in (("close", {}), ("save", {}), ("add", {"link": "x"}), ("home", [1])):
        assert phone.link._api.handle(op, body)[0] == 400  # not offered to the phone


def test_phone_taps_follow_the_picker_rules(rig: AppRig, phone: Phone) -> None:  # noqa: F811
    run_id = rig.run.run_id
    _status, shows = phone.ask("shows", {"run_id": run_id, "date": SUN})
    assert shows["date"] == SUN and len(shows["theatres"]) == 9 and len(shows["shows"]) == 19
    target = short_id("k1-2-0")
    _status, after = phone.ask("track", {"run_id": run_id, "date": SUN, "on": [target], "star": target})
    assert next(s for s in after["shows"] if s[0] == target)[4] & 3 == 3
    saved = load_watchlist(rig.paths.watchlist_path)[0]
    assert "k1-2-0" in saved.picks and saved.must_have_show == "k1-2-0"
    phone.ask("track", {"run_id": run_id, "off": [target]})
    saved = load_watchlist(rig.paths.watchlist_path)[0]
    assert "k1-2-0" not in saved.picks and saved.must_have_show is None

    assert phone.ask("track", {"run_id": run_id, "on": [short_id("started")]})[0] == 400
    first, second = target, short_id("k1-3-0")
    after = phone.ask("track", {"run_id": run_id, "date": SUN, "on": [], "star": [first, second], "unstar": []})[1]
    assert {s[0] for s in after["shows"] if s[4] & 2} == {first, second}
    assert load_watchlist(rig.paths.watchlist_path)[0].stars == ("k1-2-0", "k1-3-0")
    phone.ask("track", {"run_id": run_id, "star": [], "unstar": [first]})
    assert load_watchlist(rig.paths.watchlist_path)[0].stars == ("k1-3-0",)
    phone.ask("track", {"run_id": run_id, "star": None})  # phone app 2.11.0 removes its star like this
    assert load_watchlist(rig.paths.watchlist_path)[0].stars == ()

    body = rig.body(follows=[{"theatres": [PALAZZO]}])
    rig.service.save(body)
    followed = short_id("k1-0-0")
    phone.ask("track", {"run_id": run_id, "off": [followed]})
    assert load_watchlist(rig.paths.watchlist_path)[0].skips == ("k1-0-0",)
    phone.ask("track", {"run_id": run_id, "on": [followed]})
    saved = load_watchlist(rig.paths.watchlist_path)[0]
    assert saved.skips == () and "k1-0-0" not in saved.picks
    before = rig.paths.watchlist_path.read_bytes()
    assert phone.ask("track", {"run_id": run_id, "on": ["unknown"]})[0] == 409
    assert rig.paths.watchlist_path.read_bytes() == before


def test_only_fresh_messages_from_the_paired_phone_are_answered(rig: AppRig, phone: Phone) -> None:  # noqa: F811
    good = phone.event("home")
    assert phone.link.answer(phone.client, phone.cfg, good)
    now = int(time.time() * 1000)
    bad = [
        good,  # replayed
        phone.event("home", key=generate_auth_key()),
        phone.event("home", channel="remote-cmd"),
        phone.event("home", topic=TOPIC),
        phone.event("home", now_ms=now - 60_000),  # sent before the app started
        {"event": "message", "message": '{"op":"home"}'},
        {"event": "keepalive"}, {},
    ]
    phone.posts.clear()
    assert not any(phone.link.answer(phone.client, phone.cfg, event) for event in bad)
    assert phone.posts == []


def test_long_answers_are_split_and_the_daily_limit_protects_alerts(rig: AppRig, phone: Phone) -> None:  # noqa: F811
    import random

    noise = "".join(random.Random(1).choices("abcdefghijklmnopqrstuvwxyz0123456789", k=6000))
    parts = encode_reply("r", 200, {"noise": noise})
    assert len(parts) > 1
    sealed = [sign_envelope(p, KEY, topic=TOPIC + "-app-out", channel=REPLY_CHANNEL) for p in parts]
    assert max(map(len, sealed)) < 4096 and _decode(sealed) == (200, {"noise": noise})
    assert encode_reply("r", 200, {"noise": noise * 9 + "".join(random.Random(2).choices("abcdef0123456789", k=60000))})[0]["status"] == 413
    phone.link._sent.extend([int(time.time() * 1000)] * MAX_REPLIES_PER_DAY)
    phone.posts.clear()
    assert not phone.link.answer(phone.client, phone.cfg, phone.event("home")) and phone.posts == []


def test_link_connects_answers_and_waits_for_pairing(rig: AppRig, phone: Phone) -> None:  # noqa: F811
    line = json.dumps(phone.event("home", now_ms=int(time.time() * 1000) + 500))
    seen: list[str] = []

    def _serve(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url.path}")
        return httpx.Response(200, text="not json\n" + line + "\n" if request.method == "GET" else "")

    phone.cfg = NotificationConfig(ntfy_topic=TOPIC)
    link = PhoneLink(PhoneApi(rig.service), lambda: phone.cfg,
                     client_factory=lambda: httpx.Client(transport=httpx.MockTransport(_serve)))
    link.start()
    end = time.monotonic() + 5
    while link.state != "not_paired" and time.monotonic() < end:
        time.sleep(0.01)
    assert link.state == "not_paired" and seen == []
    phone.cfg = NotificationConfig(ntfy_topic=TOPIC, auth_key=KEY)
    link.reload()
    while len(seen) < 2 and time.monotonic() < end:
        time.sleep(0.01)
    link.stop()
    assert seen[:2] == [f"GET /{TOPIC}-app/json", f"POST /{TOPIC}-app-out"] and link.last_request_ms


def test_phone_gets_every_field_its_screens_read(rig: AppRig, phone: Phone) -> None:  # noqa: F811
    """Keep in step with ControlActivity.kt, which cannot be run in these tests."""
    _status, home = phone.ask("home")
    assert {"tracker", "plan", "loads", "live", "archived", "modes", "mode"} <= home.keys()
    assert {"blocked_until_ms", "paused_until_ms"} <= home.keys()
    assert "state" in home["tracker"] and {"status", "show_count"} <= home["plan"].keys()
    assert {"seat_reads", "seat_cap", "total", "total_cap"} <= home["loads"].keys()
    assert {"run_id", "title", "city", "choice", "last_scan_ms"} <= home["live"][0].keys()
    assert {"slug", "name", "shows"} <= home["modes"][0].keys()
    archived = phone.ask("run", {"run_id": rig.run.run_id, "action": "archive"})[1]["archived"]
    assert {"run_id", "title"} <= archived[0].keys()
    phone.ask("run", {"run_id": rig.run.run_id, "action": "continue"})
    _status, shows = phone.ask("shows", {"run_id": rig.run.run_id})
    assert {"run_id", "title", "date", "dates", "theatres", "formats", "shows"} <= shows.keys()
    assert len(shows["dates"][0]) == 2 and [type(v) for v in shows["shows"][0]] == [str, int, int, str, int]


# -- alerts and pairing --------------------------------------------------


@pytest.fixture
def links(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Connections:
    monkeypatch.setattr(connections_module, "BRIDGE_DIR", tmp_path / "bridge")
    settings = AlertSettings(tmp_path / "alerts.vault", PlainCodec())
    vault = tmp_path / "vault.enc"

    def _config() -> BotConfig:
        from src.local_vault import apply_vault_to_notifications

        cfg = _bot_config()
        creds = load_vault_credentials(path=vault, codec=PlainCodec())
        if creds:
            apply_vault_to_notifications(cfg.notifications, creds)
        settings.apply(cfg.notifications)
        return cfg

    return Connections(settings, BridgeControl(tmp_path / "bridge", "http://127.0.0.1:9/health"), _config,
                       vault_path=vault, codec=PlainCodec())


def test_alert_details_are_saved_encrypted_and_never_returned(links: Connections, tmp_path: Path) -> None:
    fields = {"telegram_bot_token": "123456:" + "A" * 35, "telegram_chat_id": "987654321"}
    with pytest.raises(PickerError, match="every field"):
        links.save_channel({"channel": "telegram", "enabled": True, "fields": {}})
    links.save_channel({"channel": "telegram", "enabled": True, "fields": fields})
    links.save_channel({"channel": "telegram", "enabled": True, "fields": {"telegram_bot_token": ""}})  # kept
    text = json.dumps(links.status())
    channel = links.status()["channels"][0]
    assert channel["enabled"] and all(f["filled"] for f in channel["fields"])
    assert not any(value in text for value in fields.values())
    assert fields["telegram_bot_token"].encode() not in (tmp_path / "alerts.vault").read_bytes()
    assert links.notifications().telegram_bot_token == fields["telegram_bot_token"]
    for bad in (
        {"channel": "nope", "enabled": True}, {"channel": "telegram", "enabled": "yes"},
        {"channel": "telegram", "enabled": True, "fields": {"ntfy_server": "http://x"}},
        {"channel": "discord", "enabled": True, "fields": {"discord_webhook_url": "http://insecure.example"}},
    ):
        with pytest.raises(PickerError):
            links.save_channel(bad)
    with pytest.raises(PickerError, match="Start WhatsApp"):
        links.save_channel({"channel": "whatsapp_bridge", "enabled": True, "fields": {"whatsapp_bridge_recipients": "1"}})
    links.save_channel({"channel": "telegram", "enabled": False})
    assert not links.status()["channels"][0]["enabled"]


def test_a_test_alert_goes_to_one_channel_only(links: Connections, monkeypatch: pytest.MonkeyPatch) -> None:
    links.save_channel({"channel": "laptop_chime", "enabled": True})
    links.save_channel({"channel": "pushover", "enabled": True, "fields": {
        "pushover_app_token": "a" * 30, "pushover_user_key": "u" * 30}})
    sent: list[Any] = []

    async def _fake(cfg: Any, payload: Any, **kw: Any) -> dict[str, bool]:
        sent.append((cfg.pushover_enabled, cfg.laptop_chime_enabled, payload, kw["alert_type"]))
        return {"pushover": True}

    monkeypatch.setattr(connections_module, "send_all_notifications", _fake)
    links.test({"channel": "pushover"})
    assert sent == [(True, False, None, "TEST_ALARM")]
    with pytest.raises(PickerError, match="Turn this alert on"):
        links.test({"channel": "discord"})
    with pytest.raises(PickerError, match="Pair the phone"):
        links.test({"channel": "phone"})


def test_the_phone_test_takes_the_alarm_path(links: Connections, monkeypatch: pytest.MonkeyPatch) -> None:
    """The phone only shows its alarm for priority 4 and up; anything lower is a silent notification."""
    links.pairing({"create": True})
    sent: list[Any] = []

    async def _fake(cfg: Any, payload: Any, **_kw: Any) -> dict[str, bool]:
        sent.append((cfg, payload))
        return {"ntfy": True}

    monkeypatch.setattr(connections_module, "send_all_notifications", _fake)
    links.test({"channel": "phone"})
    cfg, payload = sent[0]
    opened = verify_envelope(payload.body, cfg.auth_key, expected_topic=cfg.ntfy_topic, expected_channel="ntfy-alert")
    assert opened.valid and opened.payload["priority"] in ("high", 4, "4") and opened.payload["title"] == "Seat tracker test"


def test_pairing_is_created_once_and_then_only_shown(links: Connections) -> None:
    with pytest.raises(PickerError, match="not paired"):
        links.pairing({})
    first = json.loads(links.pairing({"create": True})["qr"])
    assert first["v"] == 2 and first["key"].startswith("dtk_") and "server" not in first
    assert json.loads(links.pairing({"create": True})["qr"]) == first
    status = links.status()
    assert status["phone"]["paired"] and first["key"] not in json.dumps(status)


def test_broken_alert_settings_do_not_stop_the_tracker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    path = tmp_path / "alerts.vault"
    path.write_bytes(b"garbage")
    monkeypatch.setattr(tm, "ALERT_SETTINGS_PATH", path)
    monkeypatch.setattr(tm, "load_config", lambda *_a, **_k: _bot_config())
    assert tm._load_multi_bot_config().notifications.telegram_enabled is False
    assert "could not be read" in capsys.readouterr().out


def test_picture_blocking_is_off_until_chosen(rig: AppRig) -> None:  # noqa: F811
    assert "permissions.default.image" not in tm._tracker_browser_prefs(rig.paths)
    rig.service.set_options({"block_images": True})
    assert tm._tracker_browser_prefs(rig.paths)["permissions.default.image"] == 2
    with pytest.raises(PickerError):
        rig.service.set_options({"other": True})
    rig.service.options_path.write_text("broken", encoding="utf-8")
    assert load_app_options(rig.service.options_path) == {"block_images": False}


# -- tray ----------------------------------------------------------------


def test_tray_icon_runs_its_commands_and_goes_away() -> None:
    calls: list[str] = []
    done = threading.Event()
    tray = Tray(
        Path("src/app_page/app.ico"), on_open=lambda: calls.append("open"),
        on_toggle=lambda: (_ for _ in ()).throw(RuntimeError("x")), on_quit=done.set,
        is_tracking=lambda: False, window_class="SeatTrackerTrayTest",
    )
    if not tray.start():
        pytest.skip("No taskbar in this session")
    user32 = _user32()
    for command in (1, 2, 3):
        user32.PostMessageW(tray.hwnd, WM_COMMAND, command, 0)
    assert done.wait(5)
    end = time.monotonic() + 5
    while calls != ["open"] and time.monotonic() < end:
        time.sleep(0.01)
    assert calls == ["open"]
    user32.PostMessageW(tray.hwnd, WM_CLOSE, 0, 0)
    tray.stop()
    assert tray.hwnd is None and not user32.FindWindowW("SeatTrackerTrayTest", None)


def test_with_a_tray_the_window_can_close_and_reopen(rig: AppRig) -> None:  # noqa: F811
    from src.app_server import run_app

    class Window:
        closed = False

        def poll(self) -> int | None:
            return 0 if self.closed else None

    class FakeTray:
        def __init__(self, **callbacks: Any) -> None:
            self.callbacks, self.notes, self.stopped = callbacks, [], False

        def start(self) -> bool:
            return True

        def notify(self, *note: str) -> None:
            self.notes.append(note)

        def stop(self) -> None:
            self.stopped = True

    windows: list[Window] = []
    trays: list[FakeTray] = []
    app = threading.Thread(target=run_app, args=(rig.service, lambda _u: windows.append(Window()) or windows[-1]), kwargs={
        "make_tray": lambda **k: trays.append(FakeTray(**k)) or trays[-1], "poll_s": 0.02, "window_gone_s": 0.05})
    app.start()
    rig.start()
    windows[0].closed = True
    end = time.monotonic() + 5
    while not trays[0].notes and time.monotonic() < end:
        time.sleep(0.01)
    assert app.is_alive() and rig.control.state == "running" and rig.service.tracker()["background"]
    trays[0].callbacks["on_open"]()
    trays[0].callbacks["on_open"]()  # already open
    assert len(windows) == 2
    trays[0].callbacks["on_quit"]()
    app.join(20)
    assert not app.is_alive() and trays[0].stopped and rig.logged("worker cleaned up")


# -- screen --------------------------------------------------------------


def test_connections_screen(page, rig: AppRig, links: Connections) -> None:  # noqa: F811
    class District:
        opened: list[Any] = []

        def status(self) -> dict[str, Any]:
            return {"open": bool(self.opened), "extension": "on" if self.opened else "off"}

        def open(self, *, ublock: bool = False) -> dict[str, Any]:
            self.opened.append(ublock)
            return self.status()

    rig.service.connections, rig.service.district = links, District()
    page.on("dialog", lambda d: d.accept())
    page.click('#app-nav a[href="/connections"]')
    expect(page.locator("#phone-state")).to_have_text("Not paired")
    page.click("#qr-show")
    expect(page.locator("#qr-box")).to_be_visible()
    assert page.evaluate("document.getElementById('qr').width") > 100
    expect(page.locator("#phone-state")).to_contain_text("Paired")
    card = page.locator("#ch-pushover")
    card.locator('[name="pushover_app_token"]').fill("a" * 30)
    card.locator('[name="pushover_user_key"]').fill("u" * 30)
    card.locator('input[type="checkbox"]').check()
    card.get_by_role("button", name="Save").click()
    expect(page.locator("#notice")).to_contain_text("Pushover saved")
    expect(card.locator('[name="pushover_app_token"]')).to_have_value("")
    page.click("#ublock-open")
    page.click("#district-open")
    expect(page.locator("#district-state")).to_contain_text("booking helper loaded")
    assert District.opened == [True, False]
    page.check("#block-images")
    expect(page.locator("#notice")).to_contain_text("next time tracking starts")
    page.set_viewport_size({"width": 380, "height": 760})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    import os

    if os.environ.get("SEAT_APP_SHOTS"):
        page.set_viewport_size({"width": 1180, "height": 1100})
        page.screenshot(path=os.path.join(os.environ["SEAT_APP_SHOTS"], "connections.png"))
