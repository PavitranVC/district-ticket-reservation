"""Regression tests for Task 2 — Alert delivery."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.config import BotConfig, BrowserConfig, NotificationConfig, TargetConfig
from src.district_bot import _handle_captcha_if_present
from src.notifier import NtfyPayload, _redact_secrets, send_ntfy
from src.pattern_tracker import ReleaseEvent, build_pattern_drop_payload
from src.seat_timeline import (
    PRIME_REOPEN_COOLDOWN_MS,
    SeatTimelineStore,
    SnapshotIngestResult,
    build_prime_reopen_payload,
    send_prime_reopen_alert_if_eligible,
)


def _make_ntfy_payload(body: str = "hello world") -> NtfyPayload:
    return NtfyPayload(
        url="https://ntfy.example.com/test-topic",
        headers={"Title": "Test", "Priority": "default"},
        body=body,
    )


class TestRedactDiscordWebhook:
    def test_hides_discord_webhook_token(self) -> None:
        url = "https://discord.com/api/webhooks/123456789012345678/FakeSecretToken_XYZ-999"
        redacted = _redact_secrets(url)
        assert "FakeSecretToken_XYZ-999" not in redacted
        assert "/api/webhooks/123456789012345678/<REDACTED>" in redacted

    def test_hides_discord_webhook_token_in_exception_text(self) -> None:
        msg = "POST https://discord.com/api/webhooks/42/mySecretTok?wait=true failed"
        redacted = _redact_secrets(msg)
        assert "mySecretTok" not in redacted
        assert "/api/webhooks/42/<REDACTED>" in redacted


class TestSendNtfyRetries:
    def test_retries_on_500_with_identical_body(self) -> None:
        calls: list[bytes] = []

        class FakeClient:
            async def post(self, url, headers=None, content=None, timeout=None):
                calls.append(content)
                status = 502 if len(calls) == 1 else 200
                req = httpx.Request("POST", url)
                return httpx.Response(status, request=req)

        payload = _make_ntfy_payload("same-body-123")
        with patch("src.notifier.asyncio.sleep", new_callable=AsyncMock):
            ok = asyncio.run(send_ntfy(payload, client=FakeClient()))
        assert ok is True
        assert len(calls) == 2
        assert calls[0] == calls[1] == b"same-body-123"

    def test_retries_on_429_respects_short_retry_after(self) -> None:
        sleeps: list[float] = []
        calls = 0

        class FakeClient:
            async def post(self, url, headers=None, content=None, timeout=None):
                nonlocal calls
                calls += 1
                req = httpx.Request("POST", url)
                if calls == 1:
                    return httpx.Response(429, headers={"Retry-After": "1"}, request=req)
                return httpx.Response(200, request=req)

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        with patch("src.notifier.asyncio.sleep", side_effect=fake_sleep):
            ok = asyncio.run(send_ntfy(_make_ntfy_payload(), client=FakeClient()))
        assert ok is True
        assert calls == 2
        assert sleeps == [1.0]

    def test_retries_on_network_error_up_to_3_attempts(self) -> None:
        calls = 0

        class FakeClient:
            async def post(self, url, headers=None, content=None, timeout=None):
                nonlocal calls
                calls += 1
                raise httpx.ConnectError("connection reset")

        with patch("src.notifier.asyncio.sleep", new_callable=AsyncMock):
            ok = asyncio.run(send_ntfy(_make_ntfy_payload(), client=FakeClient()))
        assert ok is False
        assert calls == 3

    def test_does_not_retry_non_429_4xx(self) -> None:
        calls = 0

        class FakeClient:
            async def post(self, url, headers=None, content=None, timeout=None):
                nonlocal calls
                calls += 1
                req = httpx.Request("POST", url)
                return httpx.Response(400, request=req)

        with patch("src.notifier.asyncio.sleep", new_callable=AsyncMock):
            ok = asyncio.run(send_ntfy(_make_ntfy_payload(), client=FakeClient()))
        assert ok is False
        assert calls == 1


class TestPatternDropPriority:
    def test_pattern_drop_is_high_and_prime_reopen_is_default(self) -> None:
        cfg = NotificationConfig(ntfy_topic="synthetic-topic-123")
        ev = ReleaseEvent(
            event_type="NEW_DATE",
            date_iso="2026-12-27",
            date_label="27 Dec",
            observed_at_iso="2026-12-23T10:00:00Z",
            local_time_hhmm="15:30",
            lead_days=4,
            palazzo_showtimes=(),
        )
        drop_payload = build_pattern_drop_payload(
            cfg,
            events=[ev],
            snapshot={"movie_title": "Test Movie"},
            prediction={"message": "watch"},
            target_date="2026-12-27",
        )
        assert drop_payload.headers.get("Priority") == "high"

        prime_payload = build_prime_reopen_payload(
            cfg,
            movie_name="Test Movie",
            theatre_name="Palazzo",
            show_date="2026-12-27",
            show_time="13:05",
            format_label="IMAX 2D",
            seat_ids=["H10"],
        )
        assert prime_payload.headers.get("Priority") == "default"


class TestPendingPrimeAlerts:
    def _make_ingest(self, show_key: str, captured_at_ms: int, prime_seats: list[str]) -> SnapshotIngestResult:
        return SnapshotIngestResult(
            show_key=show_key,
            keyframe_id=1,
            layout_hash="hash1",
            layout_created=False,
            captured_at_ms=captured_at_ms,
            seat_count=1,
            open_count=1,
            booked_count=0,
            blocked_count=0,
            transitions=[],
            prime_alert_seats=prime_seats,
            wave_tags=[],
        )

    def test_failed_prime_alert_arrives_once_on_later_poll(self, tmp_path: Path) -> None:
        db = tmp_path / "timeline.db"
        store = SeatTimelineStore(db)
        cfg = NotificationConfig(ntfy_topic="synthetic-topic-123")
        show_key = "show-1"
        t0 = 1_700_000_000_000

        # Persist a snapshot where H10 is open (state=0)
        store.upsert_layout(
            "hash1",
            [{"seat_id": "H10", "row": "H", "col": 10}],
            ["H"],
            t0,
        )
        ingest1 = self._make_ingest(show_key, t0, ["H10"])
        with store._conn:
            store._conn.execute(
                """
                INSERT INTO show_meta(
                    show_key, theatre_name, movie_name, format_label,
                    show_date, show_time, status, first_seen_ms, last_seen_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (show_key, "Palazzo", "Test Movie", "IMAX 2D", "2027-12-27", "13:05", "OPEN", t0, t0),
            )
            store._conn.execute(
                """
                INSERT INTO seat_keyframes(
                    show_key, layout_hash, captured_at_ms, occupancy_blob,
                    open_count, booked_count, blocked_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (show_key, "hash1", t0, b"\x00", 1, 0, 0),
            )

        # Poll 1: send fails -> queued in SQLite
        fail_sender = AsyncMock(return_value=False)
        sent1 = asyncio.run(
            send_prime_reopen_alert_if_eligible(
                store,
                cfg,
                ingest1,
                movie_name="Test Movie",
                theatre_name="Palazzo",
                show_date="2027-12-27",
                show_time="13:05",
                format_label="IMAX 2D",
                sender=fail_sender,
            )
        )
        assert sent1 is False
        assert store.get_pending_prime_alert(show_key) == ["H10"]

        # Poll 2: no fresh prime_alert_seats, H10 still open -> delivered once and cleared
        ok_sender = AsyncMock(return_value=True)
        ingest2 = self._make_ingest(show_key, t0 + 60_000, [])
        sent2 = asyncio.run(
            send_prime_reopen_alert_if_eligible(
                store,
                cfg,
                ingest2,
                movie_name="Test Movie",
                theatre_name="Palazzo",
                show_date="2027-12-27",
                show_time="13:05",
                format_label="IMAX 2D",
                sender=ok_sender,
            )
        )
        assert sent2 is True
        assert ok_sender.await_count == 1
        assert store.get_pending_prime_alert(show_key) == []

        # Poll 3: nothing pending -> not sent again
        sent3 = asyncio.run(
            send_prime_reopen_alert_if_eligible(
                store,
                cfg,
                self._make_ingest(show_key, t0 + 120_000, []),
                movie_name="Test Movie",
                theatre_name="Palazzo",
                show_date="2027-12-27",
                show_time="13:05",
                format_label="IMAX 2D",
                sender=ok_sender,
            )
        )
        assert sent3 is False
        assert ok_sender.await_count == 1


class TestHeadless403Backoff:
    def test_bare_403_in_headless_returns_false_instead_of_raising(self) -> None:
        cfg = BotConfig(
            mode="notify",
            target=TargetConfig(movie_names=["Test Movie"]),
            browser=BrowserConfig(headless=True),
            notifications=NotificationConfig(ntfy_topic="synthetic-topic-123"),
        )
        page = MagicMock()
        page.url = "https://www.district.in/movies/test"
        with patch("src.district_bot.detect_captcha_or_block", new=AsyncMock(return_value=None)):
            res = asyncio.run(_handle_captcha_if_present(page, cfg, http_status=403))
        assert res is False

    def test_real_captcha_in_headless_still_raises(self) -> None:
        cfg = BotConfig(
            mode="notify",
            target=TargetConfig(movie_names=["Test Movie"]),
            browser=BrowserConfig(headless=True),
            notifications=NotificationConfig(ntfy_topic="synthetic-topic-123", notify_on_captcha=False),
        )
        page = MagicMock()
        page.url = "https://www.district.in/movies/test"
        with (
            patch("src.district_bot.detect_captcha_or_block", new=AsyncMock(return_value="Turnstile detected")),
            patch("src.district_bot._save_screenshot", new=AsyncMock()),
        ):
            with pytest.raises(RuntimeError, match="CAPTCHA / verification detected in headless mode"):
                asyncio.run(_handle_captcha_if_present(page, cfg, http_status=403))
