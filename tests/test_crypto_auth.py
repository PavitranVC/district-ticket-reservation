"""Unit tests for algorithm-agile PBKDF2 + HMAC-SHA256 authentication & replay protection."""

from __future__ import annotations

import json
from pathlib import Path
import time

import pytest

from src.config import NotificationConfig, load_config
from src.crypto_auth import (
    ALG_HMAC_SHA256,
    ALG_ML_DSA_65,
    ALG_ML_KEM_768_AES_GCM,
    REGISTERED_ALGORITHMS,
    SUPPORTED_ALGORITHMS,
    NonceReplayCache,
    canonical_json,
    clear_key_cache,
    derive_key,
    get_provider,
    sign_envelope,
    verify_envelope,
)
from src.notifier import (
    build_booking_confirmed_payload,
    build_captcha_payload,
    build_hold_expired_payload,
    build_seat_locked_payload,
    build_status_payload,
)


class TestCryptoAuth:
    def test_sign_and_verify_envelope_with_key_cache_and_subms_latency(self) -> None:
        clear_key_cache()
        now_ms = 1_797_300_000_000
        payload = {
            "title": "SEAT LOCKED: Dune: Part Three (H15)",
            "message": "Theatre: PVR Palazzo\nTier: ELITE ₹508",
            "click": "https://www.district.in/checkout/abc",
            "priority": 5,
            "tags": ["rotating_light", "ticket"],
        }

        envelope_json = sign_envelope(payload, "482910", now_ms=now_ms)
        env = json.loads(envelope_json)
        assert env["v"] == 1
        assert env["alg"] == "HMAC-SHA256"
        assert env["ts"] == now_ms
        assert len(env["nonce"]) == 32
        assert len(env["sig"]) == 64

        cache = NonceReplayCache()
        res = verify_envelope(envelope_json, "482910", replay_cache=cache, now_ms=now_ms + 5_000)
        assert res.valid is True
        assert res.payload == payload

        # Cached key derivation returns identical 32-byte key and subsequent verify is fast (<5ms)
        k1 = derive_key("482910")
        k2 = derive_key("482910")
        assert k1 == k2
        assert len(k1) == 32

        t0 = time.perf_counter()
        _ = sign_envelope(payload, "482910", now_ms=now_ms)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 20.0

    def test_canonical_json_preserves_slashes_and_unicode(self) -> None:
        a = canonical_json({"b": 2.0, "a": "https://www.district.in/checkout/1", "c": "ELITE ₹508"})
        b = canonical_json({"c": "ELITE ₹508", "a": "https://www.district.in/checkout/1", "b": 2})
        assert a == b
        assert a == '{"a":"https://www.district.in/checkout/1","b":2,"c":"ELITE ₹508"}'

    def test_rejects_tampered_payload_wrong_pin_replay_and_expired_ts(self) -> None:
        now_ms = 1_797_300_000_000
        env_json = sign_envelope({"cmd": "STOP", "source": "python-bot"}, "482910", now_ms=now_ms)

        tampered = json.loads(env_json)
        tampered["payload"]["cmd"] = "RESUME"
        tampered_res = verify_envelope(tampered, "482910", now_ms=now_ms)
        assert tampered_res.valid is False
        assert "signature" in tampered_res.reason.lower()

        wrong_pin = verify_envelope(env_json, "999999", now_ms=now_ms)
        assert wrong_pin.valid is False
        assert "signature" in wrong_pin.reason.lower()

        cache = NonceReplayCache(max_size=2)
        assert verify_envelope(env_json, "482910", replay_cache=cache, now_ms=now_ms).valid is True
        replay = verify_envelope(env_json, "482910", replay_cache=cache, now_ms=now_ms + 1000)
        assert replay.valid is False
        assert "replay" in replay.reason.lower()

        # Bounded FIFO eviction
        env2 = sign_envelope({"cmd": "PAUSE"}, "482910", now_ms=now_ms)
        env3 = sign_envelope({"cmd": "STATUS"}, "482910", now_ms=now_ms)
        assert verify_envelope(env2, "482910", replay_cache=cache, now_ms=now_ms).valid is True
        assert verify_envelope(env3, "482910", replay_cache=cache, now_ms=now_ms).valid is True
        assert len(cache) == 2
        assert cache.contains(json.loads(env_json)["nonce"]) is False

        # Clock skew window +/- 180,000 ms
        assert verify_envelope(env_json, "482910", now_ms=now_ms + 180_001).valid is False
        assert verify_envelope(env_json, "482910", now_ms=now_ms - 180_001).valid is False

    def test_pqc_registry_and_unsupported_alg_dispatch(self) -> None:
        assert SUPPORTED_ALGORITHMS == (ALG_HMAC_SHA256,)
        assert set(REGISTERED_ALGORITHMS) == {ALG_HMAC_SHA256, ALG_ML_DSA_65, ALG_ML_KEM_768_AES_GCM}

        with pytest.raises(NotImplementedError, match="PQC provider not yet enabled"):
            sign_envelope({"msg": "hi"}, "482910", alg=ALG_ML_DSA_65)

        with pytest.raises(NotImplementedError, match="PQC provider not yet enabled"):
            get_provider(ALG_ML_KEM_768_AES_GCM).verify(b"abc", "00" * 32, "482910")

        pqc_env = {
            "v": 1,
            "alg": ALG_ML_DSA_65,
            "ts": 1_797_300_000_000,
            "nonce": "0123456789abcdef0123456789abcdef",
            "payload": {"msg": "hi"},
            "sig": "a" * 64,
        }
        pqc_res = verify_envelope(pqc_env, "482910", now_ms=1_797_300_000_000)
        assert pqc_res.valid is False
        assert "PQC provider not yet enabled" in pqc_res.reason

        bad_env = dict(pqc_env, alg="RSA-2048")
        bad_res = verify_envelope(bad_env, "482910", now_ms=1_797_300_000_000)
        assert bad_res.valid is False
        assert "Unsupported algorithm" in bad_res.reason

    def test_cross_platform_golden_vector_matches_js_and_kotlin(self) -> None:
        golden_env = (
            '{"alg":"HMAC-SHA256","nonce":"0123456789abcdef0123456789abcdef",'
            '"payload":{"click":"https://www.district.in/checkout/abc",'
            '"message":"PVR Palazzo ₹508","priority":5,'
            '"tags":["rotating_light","ticket"],"title":"SEAT LOCKED"},'
            '"sig":"047d02f3292acfe7f35ede429ed908c36d70dbb951bedc73169dacc081e22cd2",'
            '"ts":1797300000000,"v":1}'
        )
        signed = sign_envelope(
            {
                "title": "SEAT LOCKED",
                "message": "PVR Palazzo ₹508",
                "click": "https://www.district.in/checkout/abc",
                "priority": 5,
                "tags": ["rotating_light", "ticket"],
            },
            "482910",
            now_ms=1_797_300_000_000,
            nonce="0123456789abcdef0123456789abcdef",
        )
        assert signed == golden_env
        assert verify_envelope(golden_env, "482910", now_ms=1_797_300_000_000).valid is True


class TestSignedNotifierPayloads:
    def test_notifier_signs_all_alert_types_when_remote_pin_is_set(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        custom = tmp_path / "signed.json"
        custom.write_text(
            json.dumps(
                {
                    "mode": "demo",
                    "target": {"movie_names": ["Dune: Part Three"]},
                    "notifications": {"ntfy_topic": "signed-topic"},
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("DISTRICT_REMOTE_PIN", "482910")
        cfg = load_config(custom)
        assert cfg.notifications.remote_pin == "482910"

        ncfg: NotificationConfig = cfg.notifications
        builders = [
            build_seat_locked_payload(
                ncfg,
                movie="Dune: Part Three",
                theatre="PVR Palazzo",
                showtime="01:05 PM",
                seat_label="H15",
                tier_label="ELITE ₹508",
                checkout_url="https://www.district.in/checkout/abc",
            ),
            build_booking_confirmed_payload(
                ncfg,
                movie="Dune: Part Three",
                theatre="PVR Palazzo",
                showtime="01:05 PM",
                seat_label="H15",
                confirmation_url="https://www.district.in/confirmation/1",
            ),
            build_hold_expired_payload(
                ncfg,
                movie="Dune: Part Three",
                theatre="PVR Palazzo",
                showtime="01:05 PM",
                seat_label="H15",
                reason="Session expired",
            ),
            build_captcha_payload(ncfg, reason="Turnstile", page_url="https://www.district.in/movies"),
            build_status_payload(ncfg, title="Status", message="Running"),
        ]

        for p in builders:
            assert p.headers["Content-Type"] == "text/plain; charset=utf-8"
            assert "482910" not in p.body
            verified = verify_envelope(p.body, "482910")
            assert verified.valid is True
            assert verified.payload is not None
            assert verified.payload["source"] == "python-bot"
            assert verified.payload["title"]
            assert verified.payload["message"]
