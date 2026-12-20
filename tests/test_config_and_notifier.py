"""Unit tests for config loading/validation and ntfy.sh payload formatting & delivery."""

import asyncio
import json
from pathlib import Path
import ssl
import pytest
import httpx

from src.config import (
    BotConfig,
    NotificationConfig,
    SeatSelectionConfig,
    is_loopback_bridge_url,
    is_strict_https_url,
    load_config,
    sanitize_ntfy_topic,
    validate_config,
)
from src.notifier import (
    HttpNotificationRequest,
    build_booking_confirmed_payload,
    build_captcha_payload,
    build_discord_request,
    build_discord_requests,
    build_gmail_webhook_request,
    build_gmail_webhook_requests,
    build_hold_expired_payload,
    build_pushover_request,
    build_pushover_requests,
    build_resend_email_request,
    build_seat_locked_payload,
    build_signal_request,
    build_signal_requests,
    build_status_payload,
    build_telegram_request,
    build_telegram_requests,
    build_whatsapp_bridge_request,
    build_whatsapp_bridge_requests,
    build_whatsapp_request,
    build_whatsapp_requests,
    close_shared_http_client,
    reset_shared_http_client,
    send_all_notifications,
    send_http_request,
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
        assert cfg.notifications.telegram_enabled is False
        assert cfg.notifications.discord_enabled is False
        assert cfg.notifications.pushover_enabled is False
        assert cfg.notifications.email_enabled is False
        assert cfg.notifications.gmail_webhook_enabled is False
        assert cfg.notifications.gmail_webhook_url is None
        assert cfg.notifications.gmail_webhook_secret is None
        assert cfg.notifications.gmail_to is None
        assert cfg.notifications.whatsapp_enabled is False
        assert cfg.notifications.whatsapp_bridge_enabled is False
        assert cfg.notifications.whatsapp_bridge_url == "http://127.0.0.1:8787/send"
        assert cfg.notifications.whatsapp_bridge_token is None
        assert cfg.notifications.whatsapp_bridge_recipients is None
        assert cfg.notifications.signal_enabled is False
        assert cfg.notifications.signal_phone is None
        assert cfg.notifications.signal_api_key is None
        assert cfg.notifications.laptop_chime_enabled is False
        assert cfg.safety.stop_at_checkout is True
        assert cfg.seat_selection.preferred_rows == ["H", "F", "I", "G", "E"]
        assert any("Dune" in name for name in cfg.target.movie_names)
        assert cfg.browser.profile_dir == "./ff_profile"

    def test_load_demo_config_invariants(self) -> None:
        cfg = load_config(mode="demo")
        assert cfg.mode == "demo"
        assert cfg.target.city == "Chennai"
        assert cfg.target.seat_count == 1
        assert cfg.seat_selection.preferred_rows == ["H", "F", "I", "G", "E"]
        assert SeatSelectionConfig().preferred_rows == []
        assert cfg.polling.auto_rebook_on_expire is True
        assert cfg.notifications.seat_hold_minutes == 8
        assert cfg.notifications.telegram_enabled is False
        assert cfg.notifications.discord_enabled is False
        assert cfg.notifications.pushover_enabled is False
        assert cfg.notifications.email_enabled is False
        assert cfg.notifications.gmail_webhook_enabled is False
        assert cfg.notifications.whatsapp_enabled is False
        assert cfg.notifications.whatsapp_bridge_enabled is False
        assert cfg.notifications.whatsapp_bridge_url == "http://127.0.0.1:8787/send"
        assert cfg.notifications.signal_enabled is False
        assert cfg.notifications.signal_phone is None
        assert cfg.notifications.signal_api_key is None
        assert cfg.notifications.laptop_chime_enabled is False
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

    def test_signal_env_overrides_and_validation(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        custom = tmp_path / "signal_env.json"
        custom.write_text(
            json.dumps(
                {
                    "mode": "demo",
                    "target": {"movie_names": ["Dune: Part Three"]},
                    "notifications": {"ntfy_topic": "sig-topic"},
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("SIGNAL_ENABLED", "true")
        monkeypatch.setenv("SIGNAL_PHONE", "  +919876500001  ")
        monkeypatch.setenv("SIGNAL_API_KEY", "  fallback-sig-key  ")
        cfg = load_config(custom)
        assert cfg.notifications.signal_enabled is True
        assert cfg.notifications.signal_phone == "+919876500001"
        assert cfg.notifications.signal_api_key == "fallback-sig-key"

        # DISTRICT_SIGNAL_* takes priority over SIGNAL_*
        monkeypatch.setenv("DISTRICT_SIGNAL_ENABLED", "false")
        monkeypatch.setenv("DISTRICT_SIGNAL_PHONE", "a1b2c3d4-e5f6-47a8-9b0c-1234567890ab")
        monkeypatch.setenv("DISTRICT_SIGNAL_API_KEY", "preferred-sig-key")
        cfg2 = load_config(custom)
        assert cfg2.notifications.signal_enabled is False
        assert cfg2.notifications.signal_phone == "a1b2c3d4-e5f6-47a8-9b0c-1234567890ab"
        assert cfg2.notifications.signal_api_key == "preferred-sig-key"

        # Invalid boolean override raises ValueError
        monkeypatch.setenv("DISTRICT_SIGNAL_ENABLED", "maybe")
        with pytest.raises(ValueError, match="DISTRICT_SIGNAL_ENABLED"):
            load_config(custom)

        # Whitespace-only strings normalize to None in validate_config
        monkeypatch.delenv("DISTRICT_SIGNAL_ENABLED", raising=False)
        monkeypatch.delenv("SIGNAL_ENABLED", raising=False)
        cfg2.notifications.signal_phone = "   "
        cfg2.notifications.signal_api_key = "   "
        validated = validate_config(cfg2)
        assert validated.notifications.signal_phone is None
        assert validated.notifications.signal_api_key is None

    def test_gmail_webhook_and_whatsapp_bridge_env_overrides_and_validation(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        custom = tmp_path / "gmail_bridge_env.json"
        custom.write_text(
            json.dumps(
                {
                    "mode": "demo",
                    "target": {"movie_names": ["Dune: Part Three"]},
                    "notifications": {"ntfy_topic": "gb-topic"},
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("DISTRICT_GMAIL_WEBHOOK_ENABLED", "true")
        monkeypatch.setenv("DISTRICT_GMAIL_WEBHOOK_URL", "https://script.google.com/macros/s/AKfycb1/exec")
        monkeypatch.setenv("DISTRICT_GMAIL_WEBHOOK_SECRET", "gmail-sec")
        monkeypatch.setenv("DISTRICT_GMAIL_TO", "you@gmail.com, friend@gmail.com")
        monkeypatch.setenv("DISTRICT_WHATSAPP_BRIDGE_ENABLED", "true")
        monkeypatch.setenv("DISTRICT_WHATSAPP_BRIDGE_URL", "http://localhost:8787/send/")
        monkeypatch.setenv("DISTRICT_WHATSAPP_BRIDGE_TOKEN", "bridge-tok-hex")
        monkeypatch.setenv("DISTRICT_WHATSAPP_BRIDGE_RECIPIENTS", "+919876543210, +919123456789")

        cfg = load_config(custom)
        assert cfg.notifications.gmail_webhook_enabled is True
        assert cfg.notifications.gmail_webhook_url == "https://script.google.com/macros/s/AKfycb1/exec"
        assert cfg.notifications.gmail_webhook_secret == "gmail-sec"
        assert cfg.notifications.gmail_to == "you@gmail.com, friend@gmail.com"
        assert cfg.notifications.whatsapp_bridge_enabled is True
        assert cfg.notifications.whatsapp_bridge_url == "http://localhost:8787/send"
        assert cfg.notifications.whatsapp_bridge_token == "bridge-tok-hex"
        assert cfg.notifications.whatsapp_bridge_recipients == "+919876543210, +919123456789"

        # Loopback-only HTTP helper verification
        assert is_loopback_bridge_url("http://127.0.0.1:8787/send") is True
        assert is_loopback_bridge_url("http://localhost:8787/send") is True
        assert is_loopback_bridge_url("http://[::1]:8787/send") is True
        assert is_loopback_bridge_url("http://192.168.1.50:8787/send") is False
        assert is_loopback_bridge_url("http://example.com/send") is False
        assert is_loopback_bridge_url("http://127.0.0.1.evil.com/send") is False
        assert is_loopback_bridge_url("http://localhost@evil.com/send") is False

        # Reject insecure http:// for gmail_webhook_url and non-loopback http:// for whatsapp_bridge_url
        monkeypatch.setenv("DISTRICT_GMAIL_WEBHOOK_URL", "http://script.google.com/macros/s/AKfycb1/exec")
        with pytest.raises(ValueError, match="https://"):
            load_config(custom)

        monkeypatch.setenv("DISTRICT_GMAIL_WEBHOOK_URL", "https://script.google.com/macros/s/AKfycb1/exec")
        monkeypatch.setenv("DISTRICT_WHATSAPP_BRIDGE_URL", "http://192.168.1.50:8787/send")
        with pytest.raises(ValueError, match="127.0.0.1"):
            load_config(custom)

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

        cfg = load_config(mode="prod")
        cfg.notifications.ntfy_server = "http://ntfy.sh"
        with pytest.raises(ValueError, match="https://"):
            validate_config(cfg)

        cfg = load_config(mode="prod")
        cfg.seat_selection.preferred_rows = ["h", " f ", "i", "h", ""]
        validated_rows = validate_config(cfg)
        assert validated_rows.seat_selection.preferred_rows == ["H", "F", "I"]

        cfg = load_config(mode="prod")
        cfg.seat_selection.preferred_rows = []
        assert validate_config(cfg).seat_selection.preferred_rows == []

        cfg = load_config(mode="prod")
        cfg.notifications.auth_key = "dtk_" + ("12" * 32)
        cfg.notifications.strict_v2_only = None
        validated = validate_config(cfg)
        assert validated.notifications.effective_strict_v2_only is True
        assert validated.notifications.strict_v2_only is True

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


class TestBackupNotificationChannels:
    def test_builders_for_telegram_discord_pushover_resend_whatsapp(self) -> None:
        ncfg = NotificationConfig(
            ntfy_topic="test-topic",
            telegram_enabled=True,
            telegram_bot_token="123456:ABC-bot",
            telegram_chat_id="999000",
            discord_enabled=True,
            discord_webhook_url="https://discord.com/api/webhooks/111/hooktok",
            pushover_enabled=True,
            pushover_app_token="app-tok",
            pushover_user_key="usr-key",
            pushover_priority=2,
            email_enabled=True,
            resend_api_key="re_12345",
            email_to="buyer@example.com, backup@example.com",
            email_from="onboarding@resend.dev",
            whatsapp_enabled=True,
            whatsapp_phone="+91 98765-43210",
            whatsapp_api_key="wa-secret",
            signal_enabled=True,
            signal_phone="+91 98765-43210",
            signal_api_key="sig-secret",
        )

        tg = build_telegram_request(ncfg, title="SEAT LOCKED", message="H15 locked", click_url="https://district.in/c")
        assert tg is not None
        assert tg.url == "https://api.telegram.org/bot123456:ABC-bot/sendMessage"
        assert tg.json_body["chat_id"] == "999000"
        assert "SEAT LOCKED" in tg.json_body["text"]

        dc = build_discord_request(
            ncfg,
            title="SEAT LOCKED",
            message="H15 locked",
            priority="urgent",
            click_url="https://district.in/c",
            alert_type="SEAT_LOCKED",
        )
        assert dc is not None
        assert dc.url == "https://discord.com/api/webhooks/111/hooktok"
        assert dc.json_body["embeds"][0]["title"] == "SEAT LOCKED"
        assert dc.json_body["embeds"][0]["url"] == "https://district.in/c"

        po = build_pushover_request(ncfg, title="SEAT LOCKED", message="H15 locked", click_url="https://district.in/c")
        assert po is not None
        assert po.url == "https://api.pushover.net/1/messages.json"
        assert po.json_body["priority"] == 2
        assert po.json_body["retry"] == 30
        assert po.json_body["expire"] == 300

        em = build_resend_email_request(ncfg, title="SEAT LOCKED", message="H15 locked")
        assert em is not None
        assert em.url == "https://api.resend.com/emails"
        assert em.headers["Authorization"] == "Bearer re_12345"
        assert em.json_body["from"] == "onboarding@resend.dev"
        assert em.json_body["to"] == ["buyer@example.com", "backup@example.com"]

        wa = build_whatsapp_request(ncfg, title="SEAT LOCKED", message="H15 locked")
        assert wa is not None
        assert wa.method == "GET"
        assert wa.url == "https://api.callmebot.com/whatsapp.php"
        assert wa.params == {
            "phone": "+919876543210",
            "text": "SEAT LOCKED\n\nH15 locked",
            "apikey": "wa-secret",
        }

        sig = build_signal_request(ncfg, title="SEAT LOCKED", message="H15 locked")
        assert sig is not None
        assert sig.channel == "signal"
        assert sig.method == "GET"
        assert sig.url == "https://signal.callmebot.com/signal/send.php"
        assert sig.params == {
            "phone": "+919876543210",
            "text": "SEAT LOCKED\n\nH15 locked",
            "apikey": "sig-secret",
        }

        # Signal also supports CallMeBot UUIDs and rejects invalid/disabled configs
        sig_uuid = build_signal_request(
            NotificationConfig(
                signal_enabled=True,
                signal_phone="  a1b2c3d4-e5f6-47a8-9b0c-1234567890ab  ",
                signal_api_key="sig-uuid-key",
            ),
            title="SEAT LOCKED",
            message="H15 locked",
        )
        assert sig_uuid is not None
        assert sig_uuid.params["phone"] == "a1b2c3d4-e5f6-47a8-9b0c-1234567890ab"
        assert build_signal_request(NotificationConfig(signal_enabled=False), title="T", message="M") is None
        assert (
            build_signal_request(
                NotificationConfig(signal_enabled=True, signal_phone="abc", signal_api_key="k"),
                title="T",
                message="M",
            )
            is None
        )
        assert (
            build_signal_request(
                NotificationConfig(signal_enabled=True, signal_phone="+919876543210", signal_api_key=None),
                title="T",
                message="M",
            )
            is None
        )

    def test_send_all_notifications_parallel_mock_transport_with_encrypted_ntfy_and_error_isolation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured_requests: list[tuple[str, str, dict[str, str], dict[str, str], bytes]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured_requests.append(
                (
                    request.method,
                    str(request.url),
                    dict(request.headers),
                    dict(request.url.params),
                    request.content,
                )
            )
            if "discord.com" in str(request.url):
                return httpx.Response(500, text="discord down")
            return httpx.Response(200, json={"ok": True})

        transport = httpx.MockTransport(handler)
        orig_client = httpx.AsyncClient

        def fake_client(*args, **kwargs):
            kwargs["transport"] = transport
            return orig_client(*args, **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", fake_client)

        ncfg = NotificationConfig(
            ntfy_topic="dune-encrypted-topic",
            auth_key="dtk_" + ("ab" * 32),
            telegram_enabled=True,
            telegram_bot_token="123:tg",
            telegram_chat_id="777",
            discord_enabled=True,
            discord_webhook_url="https://discord.com/api/webhooks/1/tok",
            pushover_enabled=True,
            pushover_app_token="po-app",
            pushover_user_key="po-usr",
            pushover_priority=2,
            email_enabled=True,
            resend_api_key="re_tok",
            email_to="user@example.com",
            email_from="onboarding@resend.dev",
            whatsapp_enabled=True,
            whatsapp_phone="+919876543210",
            whatsapp_api_key="cmb-api-key",
            signal_enabled=True,
            signal_phone="+91 98765-43210",
            signal_api_key="sig-api-key",
            laptop_chime_enabled=False,
        )

        payload = build_seat_locked_payload(
            ncfg,
            movie="Dune: Part Three",
            theatre="PVR Palazzo",
            showtime="01:05 PM",
            seat_label="H15",
            tier_label="ELITE",
            date_label="27 Dec",
            format_label="IMAX 2D",
            checkout_url="https://www.district.in/checkout/1",
        )
        results = asyncio.run(send_all_notifications(ncfg, payload))

        assert results["ntfy"] is True
        assert results["telegram"] is True
        assert results["discord"] is False
        assert results["pushover"] is True
        assert results["email"] is True
        assert results["whatsapp"] is True
        assert results["signal"] is True
        assert "laptop_chime" not in results

        assert len(captured_requests) == 7
        urls = [r[1] for r in captured_requests]
        assert any("https://ntfy.sh/dune-encrypted-topic" == u for u in urls)
        assert any("https://api.telegram.org/bot123:tg/sendMessage" == u for u in urls)
        assert any("https://discord.com/api/webhooks/1/tok" == u for u in urls)
        assert any("https://api.pushover.net/1/messages.json" == u for u in urls)
        assert any("https://api.resend.com/emails" == u for u in urls)
        assert any(u.startswith("https://api.callmebot.com/whatsapp.php?") for u in urls)
        assert any(u.startswith("https://signal.callmebot.com/signal/send.php?") for u in urls)

        # Backup channels receive plaintext movie/seat details even when ntfy is E2E encrypted
        tg_req = next(r for r in captured_requests if "api.telegram.org" in r[1])
        tg_body = json.loads(tg_req[4].decode("utf-8"))
        assert "Dune: Part Three" in tg_body["text"]
        assert "H15" in tg_body["text"]

        ntfy_req = next(r for r in captured_requests if "ntfy.sh" in r[1])
        assert "Dune: Part Three" not in ntfy_req[4].decode("utf-8")

        po_req = next(r for r in captured_requests if "api.pushover.net" in r[1])
        po_body = json.loads(po_req[4].decode("utf-8"))
        assert po_body["priority"] == 2
        assert po_body["retry"] == 30
        assert po_body["expire"] == 300

        em_req = next(r for r in captured_requests if "api.resend.com" in r[1])
        assert em_req[2]["authorization"] == "Bearer re_tok"

        wa_req = next(r for r in captured_requests if "api.callmebot.com" in r[1])
        assert wa_req[0] == "GET"
        assert wa_req[3]["phone"] == "+919876543210"
        assert wa_req[3]["apikey"] == "cmb-api-key"
        assert "Dune: Part Three" in wa_req[3]["text"]

        sig_req = next(r for r in captured_requests if "signal.callmebot.com" in r[1])
        assert sig_req[0] == "GET"
        assert sig_req[3]["phone"] == "+919876543210"
        assert sig_req[3]["apikey"] == "sig-api-key"
        assert "Dune: Part Three" in sig_req[3]["text"]
        assert "https://www.district.in/checkout/1" in sig_req[3]["text"]

    def test_signal_mock_transport_delivery_and_error_isolation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: list[tuple[str, str, dict[str, str]]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append((request.method, str(request.url), dict(request.url.params)))
            if "signal.callmebot.com" in str(request.url) and request.url.params.get("apikey") == "bad-key":
                return httpx.Response(503, text="signal api unavailable")
            return httpx.Response(200, text="Message sent")

        transport = httpx.MockTransport(handler)
        orig_client = httpx.AsyncClient

        def fake_client(*args, **kwargs):
            kwargs["transport"] = transport
            return orig_client(*args, **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", fake_client)

        ok_cfg = NotificationConfig(
            ntfy_topic="test-topic",
            signal_enabled=True,
            signal_phone="a1b2c3d4-e5f6-47a8-9b0c-1234567890ab",
            signal_api_key="good-key",
        )
        ok_res = asyncio.run(
            send_all_notifications(
                ok_cfg,
                title="SEAT LOCKED: Dune (H15)",
                message="PVR Palazzo",
                click_url="https://www.district.in/checkout/99",
            )
        )
        assert ok_res == {"signal": True}
        assert len(captured) == 1
        assert captured[0][0] == "GET"
        assert captured[0][1].startswith("https://signal.callmebot.com/signal/send.php?")
        assert captured[0][2]["phone"] == "a1b2c3d4-e5f6-47a8-9b0c-1234567890ab"
        assert captured[0][2]["apikey"] == "good-key"
        assert "SEAT LOCKED: Dune (H15)" in captured[0][2]["text"]

        fail_cfg = NotificationConfig(
            ntfy_topic="test-topic",
            signal_enabled=True,
            signal_phone="+919876543210",
            signal_api_key="bad-key",
            whatsapp_enabled=True,
            whatsapp_phone="+919876543210",
            whatsapp_api_key="wa-ok",
        )
        fail_res = asyncio.run(send_all_notifications(fail_cfg, title="Ping", message="Body"))
        assert fail_res["signal"] is False
        assert fail_res["whatsapp"] is True

        invalid_cfg = NotificationConfig(
            ntfy_topic="test-topic",
            signal_enabled=True,
            signal_phone="not-a-phone",
            signal_api_key="key",
        )
        invalid_res = asyncio.run(send_all_notifications(invalid_cfg, title="Ping", message="Body"))
        assert invalid_res == {"signal": False}

    def test_optional_smtp_fallback_chime_and_missing_credential_skipping(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        smtp_sent: list[tuple[str, str, str]] = []

        smtp_contexts: list[object] = []

        class FakeSMTP:
            def __init__(self, host: str, port: int, timeout: float = 10.0) -> None:
                self.host = host
                self.port = port

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def starttls(self, context=None) -> None:
                smtp_contexts.append(context)

            def login(self, _u: str, _p: str) -> None:
                pass

            def send_message(self, msg) -> None:
                smtp_sent.append((self.host, msg["Subject"], msg.get_content()))

        chime_calls = {"count": 0}

        async def fake_chime() -> bool:
            chime_calls["count"] += 1
            return True

        monkeypatch.setattr("src.notifier.smtplib.SMTP", FakeSMTP)
        monkeypatch.setattr("src.notifier.play_laptop_chime", fake_chime)

        ncfg = NotificationConfig(
            ntfy_topic="test-topic",
            telegram_enabled=True,
            telegram_bot_token=None,  # missing -> skipped cleanly as False
            email_enabled=True,
            email_to="buyer@example.com",
            smtp_host="smtp.example.com",
            smtp_port=587,
            smtp_username="u",
            smtp_password="p",
            laptop_chime_enabled=True,
        )
        results = asyncio.run(
            send_all_notifications(
                ncfg,
                title="SEAT LOCKED: Dune",
                message="H15 locked",
                alert_type="SEAT_LOCKED",
            )
        )
        assert results["telegram"] is False
        assert results["email"] is True
        assert results["laptop_chime"] is True
        assert chime_calls["count"] == 1
        assert len(smtp_sent) == 1
        assert smtp_sent[0][0] == "smtp.example.com"
        assert smtp_sent[0][1] == "SEAT LOCKED: Dune"
        assert len(smtp_contexts) == 1
        assert isinstance(smtp_contexts[0], ssl.SSLContext)

    def test_smtp_port_465_uses_implicit_ssl_even_when_use_tls_true(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ssl_calls: list[tuple[str, int, object]] = []

        class FakeSMTPSSL:
            def __init__(self, host: str, port: int, timeout: float = 10.0, context=None) -> None:
                ssl_calls.append((host, port, context))

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def login(self, _u: str, _p: str) -> None:
                pass

            def send_message(self, _msg) -> None:
                pass

        class FailPlainSMTP:
            def __init__(self, *_args, **_kwargs) -> None:
                raise AssertionError("Plain smtplib.SMTP must not be used on port 465")

        monkeypatch.setattr("src.notifier.smtplib.SMTP_SSL", FakeSMTPSSL)
        monkeypatch.setattr("src.notifier.smtplib.SMTP", FailPlainSMTP)

        ncfg = NotificationConfig(
            ntfy_topic="test-topic",
            email_enabled=True,
            email_to="buyer@example.com",
            smtp_host="smtp.example.com",
            smtp_port=465,
            smtp_use_tls=True,
            smtp_username="u",
            smtp_password="p",
        )
        results = asyncio.run(
            send_all_notifications(
                ncfg,
                title="SEAT LOCKED: Dune",
                message="H15 locked",
                alert_type="SEAT_LOCKED",
            )
        )
        assert results["email"] is True
        assert len(ssl_calls) == 1
        assert ssl_calls[0][0] == "smtp.example.com"
        assert ssl_calls[0][1] == 465
        assert isinstance(ssl_calls[0][2], ssl.SSLContext)

    def test_multi_recipient_fanout_shared_pool_and_strict_https_enforcement(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reset_shared_http_client()
        captured_requests: list[tuple[str, str, dict[str, str], bytes]] = []
        client_creations = {"count": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            captured_requests.append(
                (request.method, str(request.url), dict(request.url.params), request.content)
            )
            return httpx.Response(200, json={"ok": True})

        transport = httpx.MockTransport(handler)
        orig_client = httpx.AsyncClient

        def fake_client(*args, **kwargs):
            client_creations["count"] += 1
            kwargs["transport"] = transport
            return orig_client(*args, **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", fake_client)

        ncfg = NotificationConfig(
            ntfy_topic="multi-topic",
            auth_key="dtk_" + ("cd" * 32),
            telegram_enabled=True,
            telegram_bot_token="123:tg",
            telegram_chat_id="8089267055, 123456789\n8089267055",
            discord_enabled=True,
            discord_webhook_url=(
                "https://discord.com/api/webhooks/1/a\n"
                "https://discordapp.com/api/webhooks/2/b"
            ),
            pushover_enabled=True,
            pushover_app_token="po-app",
            pushover_user_key="usrA, usrB",
            pushover_priority=2,
            email_enabled=True,
            resend_api_key="re_key",
            email_to="first@example.com\nsecond@example.com, third@example.com",
            email_from="onboarding@resend.dev",
            whatsapp_enabled=True,
            whatsapp_phone="+919876543210:waKey1\n+919123456789:waKey2",
            signal_enabled=True,
            signal_phone="+919876543210:sigKey1, a1b2c3d4-e5f6-47a8-9b0c-1234567890ab:sigKey2",
        )

        assert len(build_telegram_requests(ncfg, title="T", message="M")) == 2
        assert len(build_discord_requests(ncfg, title="T", message="M")) == 2
        assert len(build_pushover_requests(ncfg, title="T", message="M")) == 2
        assert len(build_whatsapp_requests(ncfg, title="T", message="M")) == 2
        assert len(build_signal_requests(ncfg, title="T", message="M")) == 2

        payload = build_seat_locked_payload(
            ncfg,
            movie="Dune: Part Three",
            theatre="PVR Palazzo",
            showtime="01:05 PM",
            seat_label="G10",
        )

        async def _run_twice() -> tuple[dict[str, bool], bool]:
            res1 = await send_all_notifications(ncfg, payload)
            ok2 = await send_ntfy(payload)
            await close_shared_http_client()
            return res1, ok2

        res1, ok2 = asyncio.run(_run_twice())
        assert ok2 is True
        assert all(res1[ch] is True for ch in ("ntfy", "telegram", "discord", "pushover", "email", "whatsapp", "signal"))
        # Pool must be created ONCE and reused across send_all_notifications + subsequent send_ntfy
        assert client_creations["count"] == 1
        # 1 ntfy + 2 tg + 2 dc + 2 po + 1 resend + 2 wa + 2 sig + 1 second ntfy = 13 requests
        assert len(captured_requests) == 13

        tg_chats = [json.loads(r[3].decode("utf-8"))["chat_id"] for r in captured_requests if "api.telegram.org" in r[1]]
        assert tg_chats == ["8089267055", "123456789"]

        po_users = [json.loads(r[3].decode("utf-8"))["user"] for r in captured_requests if "api.pushover.net" in r[1]]
        assert po_users == ["usrA", "usrB"]

        em_req = next(r for r in captured_requests if "api.resend.com" in r[1])
        assert json.loads(em_req[3].decode("utf-8"))["to"] == [
            "first@example.com",
            "second@example.com",
            "third@example.com",
        ]

        wa_pairs = sorted((r[2]["phone"], r[2]["apikey"]) for r in captured_requests if "api.callmebot.com" in r[1])
        assert wa_pairs == [("+919123456789", "waKey2"), ("+919876543210", "waKey1")]

        sig_pairs = sorted((r[2]["phone"], r[2]["apikey"]) for r in captured_requests if "signal.callmebot.com" in r[1])
        assert sig_pairs == [
            ("+919876543210", "sigKey1"),
            ("a1b2c3d4-e5f6-47a8-9b0c-1234567890ab", "sigKey2"),
        ]

        # Strict HTTPS-only enforcement rejects cleartext http:// URLs across Discord, ntfy, and raw send_http_request
        captured_requests.clear()
        mixed_discord = NotificationConfig(
            ntfy_topic="t",
            discord_enabled=True,
            discord_webhook_url="http://discord.com/api/webhooks/1/insecure, https://discord.com/api/webhooks/2/secure",
        )
        mixed_res = asyncio.run(send_all_notifications(mixed_discord, title="T", message="M"))
        assert mixed_res["discord"] is False
        # Valid https:// webhook still fired; http:// webhook was blocked
        assert [r[1] for r in captured_requests] == ["https://discord.com/api/webhooks/2/secure"]

        insecure_http_req = HttpNotificationRequest(channel="discord", method="POST", url="http://discord.com/api/webhooks/1/x")
        assert asyncio.run(send_http_request(insecure_http_req)) is False

        # Loopback http://127.0.0.1 is rejected for remote channels like gmail_webhook and discord
        loopback_gmail_req = HttpNotificationRequest(
            channel="gmail_webhook",
            method="POST",
            url="http://127.0.0.1:8787/exec",
            json_body={"secret": "s", "to": "a@gmail.com", "subject": "T", "body": "B"},
        )
        assert asyncio.run(send_http_request(loopback_gmail_req)) is False

        # Non-loopback http:// is rejected even for whatsapp_bridge
        remote_http_bridge_req = HttpNotificationRequest(
            channel="whatsapp_bridge",
            method="POST",
            url="http://192.168.1.50:8787/send",
            json_body={"recipients": ["+919876543210"], "message": "Hi"},
        )
        assert asyncio.run(send_http_request(remote_http_bridge_req)) is False

    def test_gmail_webhook_and_whatsapp_bridge_builders_and_dispatch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reset_shared_http_client()
        captured: list[tuple[str, str, dict[str, str], bytes]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append((request.method, str(request.url), dict(request.headers), request.content))
            body = json.loads(request.content.decode("utf-8"))
            if "script.google.com" in str(request.url) and body.get("secret") == "bad-secret":
                return httpx.Response(200, json={"ok": False, "error": "Unauthorized"})
            return httpx.Response(200, json={"ok": True})

        transport = httpx.MockTransport(handler)
        orig_client = httpx.AsyncClient

        def fake_client(*args, **kwargs):
            kwargs["transport"] = transport
            return orig_client(*args, **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", fake_client)

        ncfg = NotificationConfig(
            ntfy_topic="test-topic",
            gmail_webhook_enabled=True,
            gmail_webhook_url="https://script.google.com/macros/s/AKfycb123/exec",
            gmail_webhook_secret="my-secret",
            gmail_to="you@gmail.com, friend1@gmail.com\nfriend2@gmail.com, you@gmail.com",
            whatsapp_bridge_enabled=True,
            whatsapp_bridge_url="http://127.0.0.1:8787/send",
            whatsapp_bridge_token="hex-token-32",
            whatsapp_bridge_recipients="+91 98765-43210\n+919876543210, +919123456789",
        )

        gmail_reqs = build_gmail_webhook_requests(
            ncfg,
            title="SEAT LOCKED: Dune (H15)",
            message="PVR Palazzo",
            click_url="https://www.district.in/checkout/1",
        )
        assert len(gmail_reqs) == 3
        first_gmail = build_gmail_webhook_request(ncfg, title="SEAT LOCKED", message="H15")
        assert first_gmail is not None
        assert first_gmail.channel == "gmail_webhook"
        assert first_gmail.json_body["secret"] == "my-secret"
        assert first_gmail.json_body["to"] == "you@gmail.com"
        assert first_gmail.json_body["subject"] == "SEAT LOCKED"
        assert "H15" in first_gmail.json_body["body"]

        bridge_reqs = build_whatsapp_bridge_requests(
            ncfg,
            title="SEAT LOCKED: Dune (H15)",
            message="PVR Palazzo",
            click_url="https://www.district.in/checkout/1",
        )
        assert len(bridge_reqs) == 1
        bridge_req = build_whatsapp_bridge_request(ncfg, title="SEAT LOCKED", message="H15")
        assert bridge_req is not None
        assert bridge_req.channel == "whatsapp_bridge"
        assert bridge_req.headers["X-Bridge-Token"] == "hex-token-32"
        assert bridge_req.json_body == {
            "recipients": ["+919876543210", "+919123456789"],
            "message": "SEAT LOCKED\n\nH15",
        }

        # Reject insecure http:// gmail webhook and non-loopback http:// bridge in builders
        assert (
            build_gmail_webhook_request(
                NotificationConfig(
                    gmail_webhook_enabled=True,
                    gmail_webhook_url="http://script.google.com/macros/s/x/exec",
                    gmail_webhook_secret="s",
                    gmail_to="a@gmail.com",
                ),
                title="T",
                message="M",
            )
            is None
        )
        assert (
            build_whatsapp_bridge_request(
                NotificationConfig(
                    whatsapp_bridge_enabled=True,
                    whatsapp_bridge_url="http://192.168.1.50:8787/send",
                    whatsapp_bridge_token="tok",
                    whatsapp_bridge_recipients="+919876543210",
                ),
                title="T",
                message="M",
            )
            is None
        )

        res = asyncio.run(
            send_all_notifications(
                ncfg,
                title="SEAT LOCKED: Dune (H15)",
                message="PVR Palazzo",
                click_url="https://www.district.in/checkout/1",
            )
        )
        assert res == {"gmail_webhook": True, "whatsapp_bridge": True}
        assert len(captured) == 4
        gmail_tos = [json.loads(r[3].decode("utf-8"))["to"] for r in captured if "script.google.com" in r[1]]
        assert gmail_tos == ["you@gmail.com", "friend1@gmail.com", "friend2@gmail.com"]
        bridge_call = next(r for r in captured if "127.0.0.1:8787" in r[1])
        assert bridge_call[2]["x-bridge-token"] == "hex-token-32"
        assert json.loads(bridge_call[3].decode("utf-8"))["recipients"] == ["+919876543210", "+919123456789"]

        # Apps Script returning HTTP 200 {"ok": false} is treated as failed delivery
        bad_secret_cfg = NotificationConfig(
            ntfy_topic="test-topic",
            gmail_webhook_enabled=True,
            gmail_webhook_url="https://script.google.com/macros/s/AKfycb123/exec",
            gmail_webhook_secret="bad-secret",
            gmail_to="you@gmail.com",
        )
        bad_res = asyncio.run(send_all_notifications(bad_secret_cfg, title="Ping", message="Body"))
        assert bad_res == {"gmail_webhook": False}
        asyncio.run(close_shared_http_client())

        with pytest.raises(ValueError, match="https://"):
            build_status_payload(NotificationConfig(ntfy_server="http://ntfy.sh", ntfy_topic="t"), title="T", message="M")

        bad_payload = build_status_payload(NotificationConfig(ntfy_server="https://ntfy.sh", ntfy_topic="t"), title="T", message="M")
        insecure_ntfy_payload = type(bad_payload)(
            url="http://ntfy.sh/t",
            headers=bad_payload.headers,
            body=bad_payload.body,
        )
        assert asyncio.run(send_ntfy(insecure_ntfy_payload)) is False

    def test_url_userinfo_and_discord_webhook_traversal_rejected(self) -> None:
        for bad_url in (
            "https://user:pass@ntfy.sh/topic",
            "https://user@ntfy.sh/topic",
            "https://@ntfy.sh/topic",
            "https://:@ntfy.sh/topic",
            "https://ntfy.sh:99999/topic",
            "https://ntfy.sh:0/topic",
            "https://ntfy.sh\\@evil.com/topic",
        ):
            assert is_strict_https_url(bad_url) is False, f"Expected reject: {bad_url}"
        assert is_strict_https_url("https://ntfy.sh/topic") is True
        assert is_loopback_bridge_url("http://@127.0.0.1:8787/send") is False
        assert is_loopback_bridge_url("http://127.0.0.1\\@evil.com/send") is False
        assert is_loopback_bridge_url("http://127.0.0.1:0/send") is False

        for bad_webhook in (
            "https://discord.com/api/webhooks/../guilds",
            "https://discord.com/api/webhooks/123/../456",
            "https://discord.com/api/webhooks/%2e%2e/foo",
            "https://discord.com/api/webhooks/123%2f..%2f456",
            "https://discord.com/api/webhooks/123%5cfoo",
            "https://discord.com/api/webhooks/123\\foo",
            "https://user@discord.com/api/webhooks/123/abc",
            "https://@discord.com/api/webhooks/123/abc",
            "https://discord.com/api/webhooks/",
            "https://discord.com/api/webhooks/12345",
            "https://discord.com/api/webhooks//foo",
            "https://discord.com/api/webhooks/123//foo",
            "https://discord.com/api/webhooks/123/abc/",
            "https://discord.com/api/webhooks/notanumber/abc",
            "https://discord.com:0/api/webhooks/123/abc",
        ):
            assert (
                build_discord_request(
                    NotificationConfig(
                        ntfy_topic="t",
                        discord_enabled=True,
                        discord_webhook_url=bad_webhook,
                    ),
                    title="T",
                    message="M",
                )
                is None
            ), f"Expected Discord webhook reject: {bad_webhook}"

    def test_secret_redaction_bridge_ok_false_strict_urls_and_pool_reuse(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from src.notifier import get_shared_http_client

        # P1-6: validate_config enforces C6 strict HTTPS on base_url, direct_movie_url, direct_cinema_url
        for attr in ("base_url", "direct_movie_url", "direct_cinema_url"):
            for bad_url in (
                "http://www.district.in/movies/x",
                "https://user@www.district.in/movies/x",
                "https://www.district.in:0/movies/x",
                "https://www.district.in\\@evil.com/x",
            ):
                c = load_config(mode="prod")
                if attr == "base_url":
                    c.browser.base_url = bad_url
                else:
                    setattr(c.target, attr, bad_url)
                with pytest.raises(ValueError, match="https://"):
                    validate_config(c)

        # P0-4: Telegram / CallMeBot error logs redact secrets; whatsapp_bridge {ok:false} fails
        reset_shared_http_client()
        timeout_seen: list[object] = []

        def handler(request: httpx.Request) -> httpx.Response:
            timeout_seen.append(request.extensions.get("timeout"))
            u = str(request.url)
            if "api.telegram.org" in u:
                return httpx.Response(401, text="Unauthorized")
            if "callmebot.com" in u:
                return httpx.Response(500, text="Server error")
            if "127.0.0.1:8787" in u:
                return httpx.Response(200, json={"ok": False, "error": "bad token=BRIDGE_SECRET_99"})
            return httpx.Response(200, json={"ok": True})

        transport = httpx.MockTransport(handler)
        orig_client = httpx.AsyncClient

        def fake_client(*args, **kwargs):
            kwargs["transport"] = transport
            return orig_client(*args, **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", fake_client)

        tg_req = HttpNotificationRequest(
            channel="telegram",
            method="POST",
            url="https://api.telegram.org/bot999888:SECRET_TG_TOK/sendMessage",
            json_body={"chat_id": "1", "text": "hi"},
        )
        wa_req = HttpNotificationRequest(
            channel="whatsapp",
            method="GET",
            url="https://api.callmebot.com/whatsapp.php",
            params={"phone": "+919876543210", "apikey": "SECRET_CMB_KEY", "text": "hi"},
        )
        br_req = HttpNotificationRequest(
            channel="whatsapp_bridge",
            method="POST",
            url="http://127.0.0.1:8787/send",
            json_body={"recipients": ["+919876543210"], "message": "hi"},
        )

        async def _run() -> tuple[bool, bool, bool, bool]:
            c1 = get_shared_http_client(timeout_seconds=3.0)
            c2 = get_shared_http_client(timeout_seconds=25.0)
            r1 = await send_http_request(tg_req, timeout_seconds=3.0)
            r2 = await send_http_request(wa_req, timeout_seconds=7.0)
            r3 = await send_http_request(br_req, timeout_seconds=5.0)
            await close_shared_http_client()
            return (c1 is c2), r1, r2, r3

        with caplog.at_level("ERROR", logger="ticket_bot.notifier"):
            same_client, ok_tg, ok_wa, ok_br = asyncio.run(_run())

        assert same_client is True
        assert ok_tg is False
        assert ok_wa is False
        assert ok_br is False
        log_text = caplog.text
        assert "SECRET_TG_TOK" not in log_text
        assert "/bot<REDACTED>/" in log_text
        assert "SECRET_CMB_KEY" not in log_text
        assert "apikey=<REDACTED>" in log_text
        assert "BRIDGE_SECRET_99" not in log_text
        assert "token=<REDACTED>" in log_text
        assert timeout_seen[0]["read"] == 3.0
        assert timeout_seen[1]["read"] == 7.0
        assert timeout_seen[2]["read"] == 5.0

    def test_c3_redacts_bearer_and_ntfy_tokens_and_validates_ntfy_token_config(self) -> None:
        from src.notifier import _redact_secrets

        redacted = _redact_secrets(
            "POST failed with Authorization: Bearer re_superSecret99 and token tk_AbC_123-xyz in response"
        )
        assert "re_superSecret99" not in redacted
        assert "Authorization: Bearer <REDACTED>" in redacted
        assert "tk_AbC_123-xyz" not in redacted
        assert "<REDACTED_TOKEN>" in redacted

        redacted_lower = _redact_secrets("authorization:   bearer   tk_lowerSecret42")
        assert "tk_lowerSecret42" not in redacted_lower
        assert redacted_lower == "Authorization: Bearer <REDACTED>"

        cfg_ok = load_config(mode="prod")
        cfg_ok.notifications.ntfy_token = "  tk_valid_123  "
        assert validate_config(cfg_ok).notifications.ntfy_token == "tk_valid_123"

        cfg_blank = load_config(mode="prod")
        cfg_blank.notifications.ntfy_token = "   "
        assert validate_config(cfg_blank).notifications.ntfy_token is None

        cfg_bad = load_config(mode="prod")
        cfg_bad.notifications.ntfy_token = "tk_bad\r\nInject: 1"
        with pytest.raises(ValueError, match="whitespace") as exc_info:
            validate_config(cfg_bad)
        assert "tk_bad" not in str(exc_info.value)
