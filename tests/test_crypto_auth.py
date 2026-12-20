"""Unit tests for v2 AES-256-GCM+HMAC-SHA256 E2E crypto, legacy v1 support, and pairing."""

from __future__ import annotations

import json
from pathlib import Path
import time

import pytest

from src.config import NotificationConfig, load_config
from src.crypto_auth import (
    ALG_AES_GCM_HMAC_SHA256,
    ALG_HMAC_SHA256,
    ALG_ML_DSA_65,
    ALG_ML_KEM_768_AES_GCM,
    ENVELOPE_VERSION_V1,
    ENVELOPE_VERSION_V2,
    REGISTERED_ALGORITHMS,
    SUPPORTED_ALGORITHMS,
    NonceReplayCache,
    canonical_json,
    clear_key_cache,
    derive_key,
    derive_subkeys_v2,
    generate_auth_key,
    get_provider,
    is_master_key_format,
    key_fingerprint,
    parse_pairing_payload,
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


TEST_MASTER_KEY = "dtk_0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
GOLDEN_V2_ENV = (
    '{"alg":"AES-256-GCM+HMAC-SHA256",'
    '"ct":"osHBYTixLcvSe8X9i817zeLdnkvwQ+yemq3da/9/3OlaNKN/Tn179cy7KL5rofuTx8SlfCeIVB0Acf67at5aZWg5kqruFKfu5sqDXqUfR7xr7AHqfrNJR4x2jO3h514ABFOdrIUIl7lRGf4esbGBpDgefJiSRXDPtfPON4WH3OZnbFUD2+pS5N7UBQOBcnn9s5quhhiA1pgnQwsStT67hcaPnEJA",'
    '"iv":"aabbccddeeff001122334455",'
    '"nonce":"0123456789abcdef0123456789abcdef",'
    '"sig":"d3b06402dd0704f046a018f4d9feb72cf9b54e0d0fdfaa7b8be8f6cd2093793e",'
    '"ts":1797300000000,"v":2}'
)


class TestCryptoAuth:
    def test_generate_master_key_fingerprint_and_pairing_payload(self) -> None:
        key = generate_auth_key()
        assert is_master_key_format(key) is True
        assert key.startswith("dtk_")
        assert len(key) == 68
        assert is_master_key_format("482910") is False

        fp = key_fingerprint(TEST_MASTER_KEY)
        assert fp["last4"] == "cdef"
        assert fp["sha256_prefix"] == "4884fdaa"
        assert fp["masked"] == "••••cdef"
        assert "Paired Key: ••••cdef" in fp["display"]

        parsed_json = parse_pairing_payload(
            json.dumps({"v": 2, "topic": "my-dune-topic", "key": TEST_MASTER_KEY.upper()})
        )
        assert parsed_json["v"] == 2
        assert parsed_json["topic"] == "my-dune-topic"
        assert parsed_json["key"] == TEST_MASTER_KEY

        parsed_bare = parse_pairing_payload(TEST_MASTER_KEY.upper())
        assert parsed_bare["topic"] is None
        assert parsed_bare["key"] == TEST_MASTER_KEY

        with pytest.raises(ValueError):
            parse_pairing_payload('{"v":2,"topic":"abc","key":"123456"}')
        with pytest.raises(ValueError, match="https://"):
            parse_pairing_payload(
                json.dumps({"v": 2, "topic": "abc", "key": TEST_MASTER_KEY, "server": "http://ntfy.sh"})
            )

    def test_sign_and_verify_v2_encrypted_envelope_with_master_key_and_legacy_pin(self) -> None:
        clear_key_cache()
        now_ms = 1_797_300_000_000
        payload = {
            "title": "SEAT LOCKED: Dune: Part Three (H15)",
            "message": "Theatre: PVR Palazzo\nTier: ELITE ₹508",
            "click": "https://www.district.in/checkout/abc",
            "priority": 5,
            "tags": ["rotating_light", "ticket"],
        }

        envelope_json = sign_envelope(payload, TEST_MASTER_KEY, now_ms=now_ms)
        env = json.loads(envelope_json)
        assert env["v"] == ENVELOPE_VERSION_V2
        assert env["alg"] == ALG_AES_GCM_HMAC_SHA256
        assert env["ts"] == now_ms
        assert len(env["nonce"]) == 32
        assert len(env["iv"]) == 24
        assert len(env["sig"]) == 64
        assert "payload" not in env
        assert "Dune" not in envelope_json
        assert "Palazzo" not in envelope_json
        assert "H15" not in envelope_json
        assert "district.in" not in envelope_json

        cache = NonceReplayCache()
        res = verify_envelope(envelope_json, TEST_MASTER_KEY, replay_cache=cache, now_ms=now_ms + 5_000)
        assert res.valid is True
        assert res.version == 2
        assert res.payload == payload

        # Subkeys enc_key and mac_key must be independent 32-byte keys
        enc_k, mac_k = derive_subkeys_v2(TEST_MASTER_KEY)
        assert len(enc_k) == 32
        assert len(mac_k) == 32
        assert enc_k != mac_k

        # Legacy short passphrase / PIN derivation also works cleanly with v2 AES-GCM
        legacy_env = sign_envelope({"cmd": "STOP"}, "482910", now_ms=now_ms)
        legacy_res = verify_envelope(legacy_env, "482910", now_ms=now_ms)
        assert legacy_res.valid is True
        assert legacy_res.payload == {"cmd": "STOP"}

        k1 = derive_key("482910")
        k2 = derive_key("482910")
        assert k1 == k2
        assert len(k1) == 32

        t0 = time.perf_counter()
        _ = sign_envelope(payload, TEST_MASTER_KEY, now_ms=now_ms)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 20.0

    def test_canonical_json_preserves_slashes_and_unicode(self) -> None:
        a = canonical_json({"b": 2.0, "a": "https://www.district.in/checkout/1", "c": "ELITE ₹508"})
        b = canonical_json({"c": "ELITE ₹508", "a": "https://www.district.in/checkout/1", "b": 2})
        assert a == b
        assert a == '{"a":"https://www.district.in/checkout/1","b":2,"c":"ELITE ₹508"}'

    def test_rejects_tampered_ciphertext_iv_wrong_key_replay_and_expired_ts(self) -> None:
        now_ms = 1_797_300_000_000
        other_key = "dtk_" + ("ff" * 32)
        env_json = sign_envelope({"cmd": "STOP", "source": "python-bot"}, TEST_MASTER_KEY, now_ms=now_ms)

        tampered_ct = json.loads(env_json)
        ct_chars = list(tampered_ct["ct"])
        ct_chars[4] = "A" if ct_chars[4] != "A" else "B"
        tampered_ct["ct"] = "".join(ct_chars)
        tampered_res = verify_envelope(tampered_ct, TEST_MASTER_KEY, now_ms=now_ms)
        assert tampered_res.valid is False
        assert "signature" in tampered_res.reason.lower()

        tampered_iv = json.loads(env_json)
        tampered_iv["iv"] = "00" * 12
        assert verify_envelope(tampered_iv, TEST_MASTER_KEY, now_ms=now_ms).valid is False

        wrong_key = verify_envelope(env_json, other_key, now_ms=now_ms)
        assert wrong_key.valid is False
        assert "signature" in wrong_key.reason.lower()

        cache = NonceReplayCache(max_size=2)
        assert verify_envelope(env_json, TEST_MASTER_KEY, replay_cache=cache, now_ms=now_ms).valid is True
        replay = verify_envelope(env_json, TEST_MASTER_KEY, replay_cache=cache, now_ms=now_ms + 1000)
        assert replay.valid is False
        assert "replay" in replay.reason.lower()

        # Bounded FIFO eviction
        env2 = sign_envelope({"cmd": "PAUSE"}, TEST_MASTER_KEY, now_ms=now_ms)
        env3 = sign_envelope({"cmd": "STATUS"}, TEST_MASTER_KEY, now_ms=now_ms)
        assert verify_envelope(env2, TEST_MASTER_KEY, replay_cache=cache, now_ms=now_ms).valid is True
        assert verify_envelope(env3, TEST_MASTER_KEY, replay_cache=cache, now_ms=now_ms).valid is True
        assert len(cache) == 2
        assert cache.contains(json.loads(env_json)["nonce"]) is False

        # Clock skew window +/- 180,000 ms
        assert verify_envelope(env_json, TEST_MASTER_KEY, now_ms=now_ms + 180_001).valid is False
        assert verify_envelope(env_json, TEST_MASTER_KEY, now_ms=now_ms - 180_001).valid is False

    def test_pqc_registry_and_unsupported_alg_dispatch(self) -> None:
        assert SUPPORTED_ALGORITHMS == (ALG_AES_GCM_HMAC_SHA256, ALG_HMAC_SHA256)
        assert set(REGISTERED_ALGORITHMS) == {
            ALG_AES_GCM_HMAC_SHA256,
            ALG_HMAC_SHA256,
            ALG_ML_DSA_65,
            ALG_ML_KEM_768_AES_GCM,
        }

        with pytest.raises(NotImplementedError, match="PQC provider not yet enabled"):
            sign_envelope({"msg": "hi"}, TEST_MASTER_KEY, alg=ALG_ML_DSA_65)

        with pytest.raises(NotImplementedError, match="PQC provider not yet enabled"):
            get_provider(ALG_ML_KEM_768_AES_GCM).verify(b"abc", "00" * 32, TEST_MASTER_KEY)

        pqc_env = {
            "v": 2,
            "alg": ALG_ML_DSA_65,
            "ts": 1_797_300_000_000,
            "nonce": "0123456789abcdef0123456789abcdef",
            "iv": "aabbccddeeff001122334455",
            "ct": "AAAA",
            "sig": "a" * 64,
        }
        pqc_res = verify_envelope(pqc_env, TEST_MASTER_KEY, now_ms=1_797_300_000_000)
        assert pqc_res.valid is False
        assert "PQC provider not yet enabled" in pqc_res.reason

        bad_env = dict(pqc_env, alg="RSA-2048")
        bad_res = verify_envelope(bad_env, TEST_MASTER_KEY, now_ms=1_797_300_000_000)
        assert bad_res.valid is False
        assert "Unsupported algorithm" in bad_res.reason

        none_env = dict(pqc_env, alg="none")
        none_res = verify_envelope(none_env, TEST_MASTER_KEY, now_ms=1_797_300_000_000)
        assert none_res.valid is False
        assert "forbidden" in none_res.reason.lower()

    def test_strict_v2_only_rejects_v1_with_master_key_and_context_binding_prevents_cross_topic_replay(self) -> None:
        now_ms = 1_797_300_000_000
        payload = {"cmd": "STOP", "source": "android"}

        # v1 envelope signed with dtk_ master key must be rejected by default (strict_v2_only defaults True for dtk_)
        v1_with_master = sign_envelope(payload, TEST_MASTER_KEY, version=ENVELOPE_VERSION_V1, now_ms=now_ms)
        strict_res = verify_envelope(v1_with_master, TEST_MASTER_KEY, now_ms=now_ms)
        assert strict_res.valid is False
        assert "strict v2" in strict_res.reason.lower()

        # Explicitly disabling strict_v2_only allows legacy verification if ever needed
        relaxed_res = verify_envelope(v1_with_master, TEST_MASTER_KEY, now_ms=now_ms, strict_v2_only=False)
        assert relaxed_res.valid is True

        # Explicitly enabling strict_v2_only also rejects v1 even for a short legacy PIN
        v1_with_pin = sign_envelope(payload, "482910", version=ENVELOPE_VERSION_V1, now_ms=now_ms)
        assert verify_envelope(v1_with_pin, "482910", now_ms=now_ms, strict_v2_only=True).valid is False

        # Topic + channel context binding without plaintext topic leak
        bound_env = sign_envelope(
            {"title": "SEAT LOCKED", "message": "G10"},
            TEST_MASTER_KEY,
            now_ms=now_ms,
            topic="Secret-Dune-Topic",
            channel="ntfy-alert",
        )
        assert "Secret-Dune-Topic" not in bound_env
        assert "ntfy-alert" not in bound_env

        assert (
            verify_envelope(
                bound_env,
                TEST_MASTER_KEY,
                now_ms=now_ms,
                expected_topic="Secret-Dune-Topic",
                expected_channel="ntfy-alert",
                require_context_binding=True,
            ).valid
            is True
        )
        assert (
            verify_envelope(
                bound_env,
                TEST_MASTER_KEY,
                now_ms=now_ms,
                expected_topic="Wrong-Topic",
                expected_channel="ntfy-alert",
            ).valid
            is False
        )
        assert (
            verify_envelope(
                bound_env,
                TEST_MASTER_KEY,
                now_ms=now_ms,
                expected_topic="Secret-Dune-Topic",
                expected_channel="remote-cmd",
            ).valid
            is False
        )

        # Tampering ctx fails MAC/AAD
        tampered_ctx = json.loads(bound_env)
        tampered_ctx["ctx"] = "0" * 16
        assert verify_envelope(tampered_ctx, TEST_MASTER_KEY, now_ms=now_ms).valid is False

        # Golden v2 vector without ctx still verifies unless require_context_binding=True
        assert verify_envelope(GOLDEN_V2_ENV, TEST_MASTER_KEY, now_ms=1_797_300_000_000, expected_topic="t").valid is True
        assert (
            verify_envelope(
                GOLDEN_V2_ENV,
                TEST_MASTER_KEY,
                now_ms=1_797_300_000_000,
                expected_topic="t",
                require_context_binding=True,
            ).valid
            is False
        )

    def test_cross_platform_golden_v2_and_legacy_v1_vectors_match_js_and_kotlin(self) -> None:
        payload = {
            "title": "SEAT LOCKED",
            "message": "PVR Palazzo ₹508",
            "click": "https://www.district.in/checkout/abc",
            "priority": 5,
            "tags": ["rotating_light", "ticket"],
        }
        signed_v2 = sign_envelope(
            payload,
            TEST_MASTER_KEY,
            now_ms=1_797_300_000_000,
            nonce="0123456789abcdef0123456789abcdef",
            iv="aabbccddeeff001122334455",
        )
        assert signed_v2 == GOLDEN_V2_ENV
        verified_v2 = verify_envelope(GOLDEN_V2_ENV, TEST_MASTER_KEY, now_ms=1_797_300_000_000)
        assert verified_v2.valid is True
        assert verified_v2.version == 2
        assert verified_v2.payload == payload

        # Legacy v1 HMAC-SHA256 verification backward compatibility
        golden_v1 = (
            '{"alg":"HMAC-SHA256","nonce":"0123456789abcdef0123456789abcdef",'
            '"payload":{"click":"https://www.district.in/checkout/abc",'
            '"message":"PVR Palazzo ₹508","priority":5,'
            '"tags":["rotating_light","ticket"],"title":"SEAT LOCKED"},'
            '"sig":"047d02f3292acfe7f35ede429ed908c36d70dbb951bedc73169dacc081e22cd2",'
            '"ts":1797300000000,"v":1}'
        )
        signed_v1 = sign_envelope(
            payload,
            "482910",
            version=ENVELOPE_VERSION_V1,
            now_ms=1_797_300_000_000,
            nonce="0123456789abcdef0123456789abcdef",
        )
        assert signed_v1 == golden_v1
        verified_v1 = verify_envelope(golden_v1, "482910", now_ms=1_797_300_000_000)
        assert verified_v1.valid is True
        assert verified_v1.version == 1


class TestSignedNotifierPayloads:
    def test_notifier_encrypts_all_alert_types_and_hides_metadata_from_ntfy_headers(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        custom = tmp_path / "encrypted.json"
        custom.write_text(
            json.dumps(
                {
                    "mode": "demo",
                    "target": {"movie_names": ["Dune: Part Three"]},
                    "notifications": {"ntfy_topic": "encrypted-topic"},
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("DISTRICT_AUTH_KEY", TEST_MASTER_KEY)
        cfg = load_config(custom)
        assert cfg.notifications.effective_auth_key == TEST_MASTER_KEY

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
            assert p.headers["Title"] == "Encrypted Ticket Alert"
            assert p.headers["Tags"] == "lock"
            assert "Click" not in p.headers
            # Zero plaintext movie/theatre/seat/key leakage on ntfy.sh wire
            wire_dump = json.dumps(p.headers) + "\n" + p.body
            for secret_or_plain in (TEST_MASTER_KEY, "Dune", "Palazzo", "H15", "district.in", "Turnstile"):
                assert secret_or_plain not in wire_dump

            env_obj = json.loads(p.body)
            assert env_obj["v"] == 2
            assert env_obj["alg"] == ALG_AES_GCM_HMAC_SHA256

            verified = verify_envelope(
                p.body,
                TEST_MASTER_KEY,
                expected_topic="encrypted-topic",
                expected_channel="ntfy-alert",
                require_context_binding=True,
            )
            assert verified.valid is True
            assert verified.payload is not None
            assert verified.payload["source"] == "python-bot"
            assert verified.payload["title"]
            assert verified.payload["message"]
            assert (
                verify_envelope(
                    p.body,
                    TEST_MASTER_KEY,
                    expected_topic="other-topic",
                    expected_channel="ntfy-alert",
                ).valid
                is False
            )

    def test_require_context_binding_without_expected_and_negative_skew_rejected(self) -> None:
        now = 1_797_300_000_000
        unbound = sign_envelope({"title": "SEAT LOCKED"}, TEST_MASTER_KEY, now_ms=now)
        res = verify_envelope(unbound, TEST_MASTER_KEY, now_ms=now, require_context_binding=True)
        assert res.valid is False
        assert "context" in res.reason.lower()

        bound = sign_envelope(
            {"title": "SEAT LOCKED"},
            TEST_MASTER_KEY,
            now_ms=now,
            topic="dune-topic",
            channel="ntfy-alert",
        )
        assert verify_envelope(bound, TEST_MASTER_KEY, now_ms=now, require_context_binding=True).valid is True
        assert verify_envelope(bound, TEST_MASTER_KEY, now_ms=now, max_clock_skew_ms=-1).valid is False

    def test_pairing_server_strict_https_and_subkey_lru_cache(self) -> None:
        from src import crypto_auth

        for bad_server in (
            "http://ntfy.sh",
            "https://user@ntfy.sh",
            "https://ntfy.sh:0",
            "https://ntfy.sh:99999",
            "https://ntfy.sh\\@evil.com",
            "https://ntfy.sh/ bad",
        ):
            with pytest.raises(ValueError, match="https://"):
                parse_pairing_payload(
                    json.dumps({"v": 2, "topic": "abc", "key": TEST_MASTER_KEY, "server": bad_server})
                )

        clear_key_cache()
        assert len(crypto_auth._SUBKEY_V2_CACHE) == 0
        b1 = crypto_auth._derive_subkeys_v2_bundle(TEST_MASTER_KEY)
        b2 = crypto_auth._derive_subkeys_v2_bundle(TEST_MASTER_KEY)
        assert b1[0] == b2[0] and b1[1] == b2[1] and b1[2] is b2[2]
        assert len(crypto_auth._SUBKEY_V2_CACHE) == 1

        # Bounded LRU capacity of 16 entries
        for i in range(20):
            k = f"dtk_{i:064x}"
            crypto_auth._derive_subkeys_v2_bundle(k)
        assert len(crypto_auth._SUBKEY_V2_CACHE) == 16

        # Golden vector still passes and cache clears cleanly
        verified_v2 = verify_envelope(GOLDEN_V2_ENV, TEST_MASTER_KEY, now_ms=1_797_300_000_000)
        assert verified_v2.valid is True
        clear_key_cache()
        assert len(crypto_auth._SUBKEY_V2_CACHE) == 0

    def test_pairing_payload_ntfy_token_variants_and_validation(self) -> None:
        p_snake = parse_pairing_payload(
            json.dumps(
                {
                    "v": 2,
                    "topic": "priv-topic",
                    "key": TEST_MASTER_KEY,
                    "server": "https://ntfy.example.com/",
                    "ntfy_token": "  tk_abc123_XYZ-9  ",
                }
            )
        )
        assert p_snake["server"] == "https://ntfy.example.com"
        assert p_snake["ntfy_token"] == "tk_abc123_XYZ-9"

        p_camel = parse_pairing_payload(
            json.dumps(
                {
                    "v": 2,
                    "topic": "priv-topic",
                    "key": TEST_MASTER_KEY,
                    "ntfyToken": "tk_camelCase_42",
                }
            )
        )
        assert p_camel["ntfy_token"] == "tk_camelCase_42"

        assert parse_pairing_payload(TEST_MASTER_KEY)["ntfy_token"] is None

        # Whitespace/CRLF rejected without leaking the secret token in exception text.
        secret_bad = "tk_leakme\r\nX-Evil: 1"
        with pytest.raises(ValueError, match="whitespace") as exc_info:
            parse_pairing_payload(
                json.dumps({"v": 2, "topic": "t", "key": TEST_MASTER_KEY, "ntfy_token": secret_bad})
            )
        assert "tk_leakme" not in str(exc_info.value)

        with pytest.raises(ValueError, match="string"):
            parse_pairing_payload(
                json.dumps({"v": 2, "topic": "t", "key": TEST_MASTER_KEY, "ntfy_token": 12345})
            )
