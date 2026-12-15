"""Unit tests for config loading/validation and ntfy.sh payload formatting & delivery."""

import asyncio
import json
from pathlib import Path
import pytest
import httpx

from src.config import BotConfig, NotificationConfig, load_config, sanitize_ntfy_topic, validate_config
from src.notifier import (
    build_booking_confirmed_payload,
    build_captcha_payload,
    build_hold_expired_payload,
    build_seat_locked_payload,
    build_status_payload,
    send_ntfy,
)


class TestConfigLoading:
    def test_load_prod_config_invariants(self) -> None:
        cfg = load_config(mode="prod")
        assert cfg.mode == "prod"
        assert cfg.target.city == "Chennai"
        assert cfg.target.format_strict == "IMAX 2D"
        assert cfg.target.target_date == "27"
        assert cfg.target.preferred_time == "1:05 PM"
        assert cfg.target.seat_count == 1
        assert cfg.polling.min_interval_seconds == 45.0
        assert cfg.polling.max_interval_seconds == 60.0
        assert cfg.polling.zero_sleep_on_match is True
        assert cfg.polling.auto_rebook_on_expire is True
        assert cfg.notifications.seat_hold_minutes == 8
        assert cfg.safety.stop_at_checkout is True
        assert any("Dune" in name for name in cfg.target.movie_names)
        assert cfg.browser.profile_dir == "./ff_profile"

    def test_load_demo_config_invariants(self) -> None:
        cfg = load_config(mode="demo")
        assert cfg.mode == "demo"
        assert cfg.target.city == "Chennai"
        assert cfg.target.seat_count == 1
        assert cfg.polling.auto_rebook_on_expire is True
        assert cfg.notifications.seat_hold_minutes == 8
        assert cfg.safety.stop_at_checkout is True
        assert cfg.browser.profile_dir == "./ff_profile"

    def test_env_and_cli_overrides(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        custom = tmp_path / "custom.json"
        custom.write_text(
            json.dumps(
                {
                    "mode": "demo",
                    "target": {"movie_names": ["Dune: Part Three"]},
                    "notifications": {"ntfy_topic": "original-topic"},
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("DISTRICT_NTFY_TOPIC", "env-override-topic")
        cfg = load_config(custom, headless_override=True)
        assert cfg.notifications.ntfy_topic == "env-override-topic"
        assert cfg.browser.headless is True

        cfg2 = load_config(custom, ntfy_topic_override="cli-topic")
        assert cfg2.notifications.ntfy_topic == "cli-topic"

    def test_rejects_unsafe_or_invalid_configs(self) -> None:
        cfg = load_config(mode="prod")
        cfg.safety.stop_at_checkout = False
        with pytest.raises(ValueError, match="stop_at_checkout"):
            validate_config(cfg)

        cfg = load_config(mode="prod")
        cfg.target.seat_count = 2
        with pytest.raises(ValueError, match="seat_count"):
            validate_config(cfg)

        cfg = load_config(mode="prod")
        cfg.polling.max_interval_seconds = 10.0
        with pytest.raises(ValueError, match="polling interval"):
            validate_config(cfg)

        cfg = BotConfig(mode="staging", target=cfg.target)
        with pytest.raises(ValueError, match="Unsupported mode"):
            validate_config(cfg)

        cfg = load_config(mode="prod")
        cfg.notifications.ntfy_topic = "   /// !!!   "
        with pytest.raises(ValueError, match="ntfy_topic"):
            validate_config(cfg)

        cfg = load_config(mode="prod")
        cfg.notifications.seat_hold_minutes = 0
        with pytest.raises(ValueError, match="seat_hold_minutes"):
            validate_config(cfg)

    def test_auto_rebook_can_be_configured_under_notifications_or_polling(self, tmp_path: Path) -> None:
        custom = tmp_path / "custom_rebook.json"
        custom.write_text(
            json.dumps(
                {
                    "mode": "demo",
                    "target": {"movie_names": ["Dune 3"]},
                    "notifications": {"ntfy_topic": "my-topic", "seat_hold_minutes": 7, "auto_rebook_on_expire": False},
                }
            ),
            encoding="utf-8",
        )
        cfg = load_config(custom)
        assert cfg.notifications.seat_hold_minutes == 7
        assert cfg.polling.auto_rebook_on_expire is False

    def test_sanitizes_ntfy_topic_across_config_and_notifier(self) -> None:
        assert sanitize_ntfy_topic("  ///my private topic!!  ") == "my-private-topic"
        ncfg = NotificationConfig(ntfy_server="https://ntfy.sh/", ntfy_topic="  /palazzo alert!  ")
        assert ncfg.remote_pin is None
        payload = build_status_payload(ncfg, title="Ping", message="Hi")
        assert payload.url == "https://ntfy.sh/palazzo-alert"
        assert payload.body == "Hi"


class TestNtfyPayloads:
    def test_seat_locked_payload_formatting(self) -> None:
        ncfg = NotificationConfig(
            ntfy_server="https://ntfy.sh/",
            ntfy_topic="my-private-topic",
            ntfy_token="secret-tok",
            seat_hold_minutes=10,
        )
        payload = build_seat_locked_payload(
            ncfg,
            movie="Dune: Part Three",
            theatre="PVR Palazzo, The Nexus Vijaya Mall, Chennai",
            showtime="01:05 PM",
            seat_label="H15",
            tier_label="ELITE ₹508",
            date_label="27 Dec",
            format_label="IMAX 2D",
            checkout_url="https://www.district.in/checkout/abc",
        )
        assert payload.url == "https://ntfy.sh/my-private-topic"
        assert payload.headers["Priority"] == "urgent"
        assert "SEAT LOCKED" in payload.headers["Title"]
        assert payload.headers["Authorization"] == "Bearer secret-tok"
        assert payload.headers["Click"] == "https://www.district.in/checkout/abc"
        # Header must be pure ASCII so httpx never raises UnicodeEncodeError
        payload.headers["Title"].encode("ascii")
        assert "Dune: Part Three (IMAX 2D)" in payload.body
        assert "PVR Palazzo" in payload.body
        assert "H15 [ELITE ₹508]" in payload.body
        assert "10 minutes" in payload.body

    def test_captcha_payload_is_distinct_and_urgent(self) -> None:
        ncfg = NotificationConfig(ntfy_topic="my-topic")
        payload = build_captcha_payload(
            ncfg,
            reason="Cloudflare Turnstile challenge detected",
            page_url="https://www.district.in/movies",
            mode="prod",
        )
        assert payload.headers["Priority"] == "urgent"
        assert "CAPTCHA / Verification needed" in payload.headers["Title"]
        assert "Cloudflare Turnstile" in payload.body
        assert "https://www.district.in/movies" in payload.body

    def test_booking_confirmed_and_hold_expired_payloads(self) -> None:
        ncfg = NotificationConfig(ntfy_topic="my-topic", seat_hold_minutes=8)

        confirmed = build_booking_confirmed_payload(
            ncfg,
            movie="Dune: Part Three",
            theatre="PVR Palazzo",
            showtime="01:05 PM",
            seat_label="H15",
            tier_label="ELITE",
            date_label="27 Dec",
            format_label="IMAX 2D",
            confirmation_url="https://www.district.in/confirmation/ORD-1",
        )
        assert confirmed.headers["Priority"] == "high"
        assert "BOOKING CONFIRMED" in confirmed.headers["Title"]
        assert confirmed.headers["Click"] == "https://www.district.in/confirmation/ORD-1"
        assert "Payment confirmed" in confirmed.body

        expired = build_hold_expired_payload(
            ncfg,
            movie="Dune: Part Three",
            theatre="PVR Palazzo",
            showtime="01:05 PM",
            seat_label="H15",
            reason="Session expired",
            auto_rebook=True,
            cooldown_seconds=24.0,
        )
        assert expired.headers["Priority"] == "urgent"
        assert "HOLD EXPIRED" in expired.headers["Title"]
        assert "Re-booking" in expired.headers["Title"]
        assert "24s cooldown" in expired.body

        expired_stopped = build_hold_expired_payload(
            ncfg,
            movie="Dune: Part Three",
            theatre="PVR Palazzo",
            showtime="01:05 PM",
            seat_label="H15",
            reason="Payment failed",
            auto_rebook=False,
        )
        assert "Stopped" in expired_stopped.headers["Title"]
        assert "Auto-rebook disabled" in expired_stopped.body

    def test_send_ntfy_with_mock_transport(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: list[tuple[str, dict[str, str], bytes]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append((str(request.url), dict(request.headers), request.content))
            return httpx.Response(200, json={"id": "ok"})

        transport = httpx.MockTransport(handler)
        orig_client = httpx.AsyncClient

        def fake_client(*args, **kwargs):
            kwargs["transport"] = transport
            return orig_client(*args, **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", fake_client)
        payload = build_status_payload(
            NotificationConfig(ntfy_topic="test-topic"),
            title="Test",
            message="Hello",
        )
        ok = asyncio.run(send_ntfy(payload))
        assert ok is True
        assert len(captured) == 1
        assert captured[0][0] == "https://ntfy.sh/test-topic"
        assert captured[0][2] == b"Hello"

    def test_send_ntfy_handles_http_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text="server error")

        transport = httpx.MockTransport(handler)
        orig_client = httpx.AsyncClient

        def fake_client(*args, **kwargs):
            kwargs["transport"] = transport
            return orig_client(*args, **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", fake_client)
        payload = build_status_payload(
            NotificationConfig(ntfy_topic="test-topic"),
            title="Test",
            message="Fail",
        )
        ok = asyncio.run(send_ntfy(payload))
        assert ok is False
