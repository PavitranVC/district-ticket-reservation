"""Tests for encrypted local DPAPI vault, native messaging host, config auto-load, and live hot-reload."""

from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys

import pytest

from native_host import sync_host
from src import local_vault, seat_timeline
from src.config import load_config
from src.crypto_auth import generate_auth_key, key_fingerprint


class _XorTestCodec:
    """Deterministic reversible codec for testing without touching OS key stores."""

    def __init__(self, *, fail_encrypt: bool = False) -> None:
        self.fail_encrypt = fail_encrypt
        self.encrypt_calls = 0
        self.decrypt_calls = 0

    def encrypt(self, plaintext: bytes) -> bytes:
        self.encrypt_calls += 1
        if self.fail_encrypt:
            raise OSError("simulated encryption failure")
        return bytes(b ^ 0x5A for b in plaintext)

    def decrypt(self, ciphertext: bytes) -> bytes:
        self.decrypt_calls += 1
        return bytes(b ^ 0x5A for b in ciphertext)


def _encode_frame(obj: dict) -> bytes:
    raw = json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return struct.pack("<I", len(raw)) + raw


def _decode_all_frames(data: bytes) -> list[dict]:
    buf = io.BytesIO(data)
    frames: list[dict] = []
    while True:
        hdr = buf.read(4)
        if not hdr:
            break
        assert len(hdr) == 4
        length = struct.unpack("<I", hdr)[0]
        body = buf.read(length)
        assert len(body) == length
        frames.append(json.loads(body.decode("utf-8")))
    return frames


class TestLocalVault:
    def test_resolve_vault_path_env_override(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        custom = tmp_path / "custom" / "vault.dpapi"
        monkeypatch.setenv(local_vault.VAULT_PATH_ENV, str(custom))
        assert local_vault.resolve_vault_path() == custom

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI test")
    def test_windows_dpapi_roundtrip_and_no_plaintext_at_rest(self, tmp_path: Path) -> None:
        vault_path = tmp_path / "vault.dpapi"
        key = generate_auth_key()
        token = "tk_supersecret_dpapi_token_1234"
        topic = "district-palazzo-dpapi-test"
        server = "https://ntfy.example.com"

        meta = local_vault.save_vault_credentials(
            topic=topic,
            key=key,
            server=server,
            ntfy_token=token,
            path=vault_path,
        )
        assert meta["fingerprint"] == key_fingerprint(key)["masked"]
        assert meta["has_ntfy_token"] is True
        assert key not in json.dumps(meta)
        assert token not in json.dumps(meta)

        raw_bytes = vault_path.read_bytes()
        assert key.encode("utf-8") not in raw_bytes
        assert token.encode("utf-8") not in raw_bytes
        assert topic.encode("utf-8") not in raw_bytes

        loaded = local_vault.load_vault_credentials(vault_path)
        assert loaded is not None
        assert loaded["v"] == 2
        assert loaded["topic"] == topic
        assert loaded["key"] == key
        assert loaded["server"] == server
        assert loaded["ntfy_token"] == token

        assert local_vault.clear_vault_credentials(vault_path) is True
        assert local_vault.clear_vault_credentials(vault_path) is False
        assert local_vault.load_vault_credentials(vault_path) is None

    def test_mock_codec_atomic_write_and_mtime_cache(self, tmp_path: Path) -> None:
        vault_path = tmp_path / "vault.enc"
        codec = _XorTestCodec()
        key1 = generate_auth_key()
        key2 = generate_auth_key()

        meta1 = local_vault.save_vault_credentials(
            topic="  /My Topic!! ",
            key=key1.upper().replace("DTK_", "dtk_"),
            server=None,
            ntfy_token="tk_first",
            path=vault_path,
            codec=codec,
            synced_at_ms=1_700_000_000_000,
        )
        assert meta1["topic"] == "My-Topic"
        assert meta1["server"] == "https://ntfy.sh"
        assert meta1["fingerprint"] == key_fingerprint(key1)["masked"]
        assert list(tmp_path.glob(".vault_*.tmp")) == []

        # Failure during encrypt leaves existing file intact and cleans temp files.
        failing_codec = _XorTestCodec(fail_encrypt=True)
        with pytest.raises(OSError):
            local_vault.save_vault_credentials(
                topic="other-topic",
                key=key2,
                path=vault_path,
                codec=failing_codec,
            )
        assert list(tmp_path.glob(".vault_*.tmp")) == []

        loaded1, mtime1 = local_vault.load_vault_if_changed(0, path=vault_path, codec=codec)
        assert loaded1 is not None and loaded1["key"] == key1
        assert mtime1 > 0
        decrypts_before = codec.decrypt_calls

        # Same mtime_ns does not re-read/decrypt.
        loaded_same, mtime_same = local_vault.load_vault_if_changed(mtime1, path=vault_path, codec=codec)
        assert loaded_same is None
        assert mtime_same == mtime1
        assert codec.decrypt_calls == decrypts_before

        # Updating vault + advancing mtime_ns triggers reload.
        local_vault.save_vault_credentials(
            topic="new-topic",
            key=key2,
            server="https://ntfy.custom.org/",
            ntfy_token=None,
            path=vault_path,
            codec=codec,
        )
        bumped_ns = mtime1 + 10_000_000
        os.utime(vault_path, ns=(bumped_ns, bumped_ns))

        loaded2, mtime2 = local_vault.load_vault_if_changed(mtime1, path=vault_path, codec=codec)
        assert loaded2 is not None
        assert mtime2 == bumped_ns
        assert loaded2["topic"] == "new-topic"
        assert loaded2["key"] == key2
        assert loaded2["server"] == "https://ntfy.custom.org"
        assert loaded2["ntfy_token"] is None

    @pytest.mark.parametrize(
        "bad_server",
        [
            "http://ntfy.sh",
            "https://user:pass@ntfy.example.com",
            "javascript:alert(1)",
            "https://ntfy.example.com\r\nX-Injected: 1",
            "not-a-url",
        ],
    )
    def test_rejects_invalid_server_url(self, tmp_path: Path, bad_server: str) -> None:
        with pytest.raises(ValueError):
            local_vault.save_vault_credentials(
                topic="valid-topic",
                key=generate_auth_key(),
                server=bad_server,
                path=tmp_path / "vault.enc",
                codec=_XorTestCodec(),
            )

    @pytest.mark.parametrize(
        "bad_token",
        [
            "tok with space",
            "tok\nnewline",
            "tok\r\nheader",
            "tok\x00nul",
            "tok\ttab",
            12345,
        ],
    )
    def test_rejects_invalid_ntfy_token(self, tmp_path: Path, bad_token: object) -> None:
        with pytest.raises(ValueError) as exc_info:
            local_vault.save_vault_credentials(
                topic="valid-topic",
                key=generate_auth_key(),
                ntfy_token=bad_token,  # type: ignore[arg-type]
                path=tmp_path / "vault.enc",
                codec=_XorTestCodec(),
            )
        if isinstance(bad_token, str):
            assert bad_token not in str(exc_info.value)

    def test_rejects_invalid_key_topic_version_and_oversized_file(self, tmp_path: Path) -> None:
        codec = _XorTestCodec()
        vault_path = tmp_path / "vault.enc"
        bad_key = "dtk_short_secret_value"
        with pytest.raises(ValueError) as exc_info:
            local_vault.save_vault_credentials(
                topic="valid-topic",
                key=bad_key,
                path=vault_path,
                codec=codec,
            )
        assert bad_key not in str(exc_info.value)

        with pytest.raises(ValueError):
            local_vault.save_vault_credentials(
                topic="!!!///",
                key=generate_auth_key(),
                path=vault_path,
                codec=codec,
            )

        with pytest.raises(ValueError):
            local_vault.save_vault_credentials(
                topic="valid-topic",
                key=generate_auth_key(),
                v=1,
                path=vault_path,
                codec=codec,
            )

        vault_path.write_bytes(b"X" * (local_vault.MAX_VAULT_BYTES + 1))
        with pytest.raises(ValueError):
            local_vault.load_vault_credentials(vault_path, codec=codec)


class TestNativeMessagingHost:
    def test_ping_sync_clear_and_no_secret_echo(self, tmp_path: Path) -> None:
        vault_path = tmp_path / "vault.enc"
        codec = _XorTestCodec()
        key = generate_auth_key()
        token = "tk_never_echo_this_token_99"
        raw_in = b"".join(
            [
                _encode_frame({"action": "PING"}),
                _encode_frame(
                    {
                        "action": "SYNC_CREDENTIALS",
                        "v": 2,
                        "topic": "palazzo-sync-topic",
                        "key": key,
                        "server": "https://ntfy.example.net",
                        "ntfy_token": token,
                    }
                ),
                _encode_frame(
                    {
                        "action": "SYNC_CREDENTIALS",
                        "v": 2,
                        "topic": "palazzo-sync-topic",
                        "key": key,
                        "server": "http://insecure.example.net",
                        "ntfy_token": token,
                    }
                ),
                _encode_frame({"action": "UNKNOWN"}),
                _encode_frame({"action": "CLEAR_CREDENTIALS"}),
            ]
        )
        out = io.BytesIO()
        rc = sync_host.run_host_loop(io.BytesIO(raw_in), out, vault_path=vault_path, codec=codec)
        assert rc == 0

        out_bytes = out.getvalue()
        assert key.encode("utf-8") not in out_bytes
        assert token.encode("utf-8") not in out_bytes

        responses = _decode_all_frames(out_bytes)
        assert len(responses) == 5
        assert responses[0] == {
            "ok": True,
            "host": "com.ticketreservation.keysync",
            "vault_ready": True,
        }
        assert responses[1]["ok"] is True
        assert responses[1]["fingerprint"] == f"••••{key[-4:]}"
        assert isinstance(responses[1]["synced_at_ms"], int) and responses[1]["synced_at_ms"] > 0
        assert responses[2]["ok"] is False
        assert "error" in responses[2]
        assert responses[3]["ok"] is False
        assert responses[4] == {"ok": True}
        assert not vault_path.exists()

    def test_oversized_and_truncated_frames_rejected(self, tmp_path: Path) -> None:
        oversized_in = struct.pack("<I", sync_host.MAX_MESSAGE_BYTES + 1) + b"{}"
        out = io.BytesIO()
        rc = sync_host.run_host_loop(
            io.BytesIO(oversized_in),
            out,
            vault_path=tmp_path / "vault.enc",
            codec=_XorTestCodec(),
        )
        assert rc == 1
        responses = _decode_all_frames(out.getvalue())
        assert len(responses) == 1
        assert responses[0]["ok"] is False
        assert "65536" in responses[0]["error"]

        trunc_out = io.BytesIO()
        rc2 = sync_host.run_host_loop(
            io.BytesIO(struct.pack("<I", 20) + b'{"a":1'),
            trunc_out,
            vault_path=tmp_path / "vault.enc",
            codec=_XorTestCodec(),
        )
        assert rc2 == 1
        resp2 = _decode_all_frames(trunc_out.getvalue())
        assert len(resp2) == 1 and resp2[0]["ok"] is False

    def test_subprocess_ping_emits_only_framed_json(self) -> None:
        script = Path(__file__).resolve().parent.parent / "native_host" / "sync_host.py"
        proc = subprocess.run(
            [sys.executable, "-u", str(script)],
            input=_encode_frame({"action": "PING"}),
            capture_output=True,
            timeout=10,
            check=False,
        )
        assert proc.returncode == 0
        assert proc.stderr == b""
        frames = _decode_all_frames(proc.stdout)
        assert frames == [
            {
                "ok": True,
                "host": "com.ticketreservation.keysync",
                "vault_ready": sys.platform == "win32",
            }
        ]


class TestConfigPrecedenceAndHotReload:
    def test_load_config_precedence_cli_gt_env_gt_vault_gt_json(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        codec = _XorTestCodec()
        vault_path = tmp_path / "vault.enc"
        cfg_path = tmp_path / "cfg.json"
        json_key = generate_auth_key()
        vault_key = generate_auth_key()
        env_key = generate_auth_key()

        cfg_path.write_text(
            json.dumps(
                {
                    "mode": "demo",
                    "target": {"movie_names": ["Dune: Part Three"]},
                    "notifications": {
                        "ntfy_topic": "json-topic",
                        "ntfy_server": "https://json.ntfy.example",
                        "ntfy_token": "tk_json_old",
                        "auth_key": json_key,
                    },
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv(local_vault.VAULT_PATH_ENV, str(vault_path))
        monkeypatch.setattr(local_vault, "get_default_codec", lambda: codec)
        for name in (
            "DISTRICT_NTFY_TOPIC",
            "NTFY_TOPIC",
            "DISTRICT_NTFY_TOKEN",
            "NTFY_TOKEN",
            "NTFY_SERVER",
            "DISTRICT_AUTH_KEY",
            "AUTH_KEY",
            "DISTRICT_REMOTE_PIN",
            "REMOTE_PIN",
        ):
            monkeypatch.delenv(name, raising=False)

        # Save vault with a different server and NO token: must clear stale JSON token!
        local_vault.save_vault_credentials(
            topic="vault-topic",
            key=vault_key,
            server="https://vault.ntfy.example",
            ntfy_token=None,
            path=vault_path,
            codec=codec,
        )
        cfg_vault = load_config(cfg_path)
        assert cfg_vault.notifications.ntfy_topic == "vault-topic"
        assert cfg_vault.notifications.ntfy_server == "https://vault.ntfy.example"
        assert cfg_vault.notifications.auth_key == vault_key
        assert cfg_vault.notifications.remote_pin == vault_key
        assert cfg_vault.notifications.ntfy_token is None

        # Env overrides vault.
        monkeypatch.setenv("DISTRICT_NTFY_TOPIC", "env-topic")
        monkeypatch.setenv("DISTRICT_AUTH_KEY", env_key)
        monkeypatch.setenv("NTFY_SERVER", "https://env.ntfy.example")
        monkeypatch.setenv("DISTRICT_NTFY_TOKEN", "tk_env")
        cfg_env = load_config(cfg_path)
        assert cfg_env.notifications.ntfy_topic == "env-topic"
        assert cfg_env.notifications.ntfy_server == "https://env.ntfy.example"
        assert cfg_env.notifications.auth_key == env_key
        assert cfg_env.notifications.ntfy_token == "tk_env"

        # CLI override beats env and vault.
        cfg_cli = load_config(cfg_path, ntfy_topic_override="cli-topic")
        assert cfg_cli.notifications.ntfy_topic == "cli-topic"

        # Corrupt vault never crashes load_config.
        vault_path.write_bytes(b"\x00\x01corrupt")
        cfg_fallback = load_config(cfg_path)
        assert cfg_fallback.notifications.ntfy_topic == "env-topic"

    def test_seat_timeline_hot_reloads_vault_between_wakes(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        codec = _XorTestCodec()
        vault_path = tmp_path / "vault.enc"
        db_path = tmp_path / "seat.db"
        key1 = generate_auth_key()
        key2 = generate_auth_key()

        monkeypatch.setenv(local_vault.VAULT_PATH_ENV, str(vault_path))
        monkeypatch.setattr(local_vault, "get_default_codec", lambda: codec)

        local_vault.save_vault_credentials(
            topic="initial-topic",
            key=key1,
            server="https://first.ntfy.example",
            ntfy_token="tk_first_server",
            path=vault_path,
            codec=codec,
        )
        initial_mtime = local_vault.get_vault_mtime_ns(vault_path)
        cfg = load_config("config.prod.json", headless_override=True)
        cfg.browser.profile_dir = str(tmp_path / "ff")
        cfg.safety.save_screenshots = False
        assert cfg.notifications.ntfy_topic == "initial-topic"
        assert cfg.notifications.auth_key == key1
        assert cfg.notifications.ntfy_token == "tk_first_server"

        observed_snapshots: list[tuple[str, str | None, str | None, str, str | None]] = []

        class _FakeCtx:
            async def close(self) -> None:
                pass

        class _FakePW:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return False

        async def _fake_launch(_p, _cfg):
            return _FakeCtx()

        async def _fake_page(_ctx, _cfg):
            return object()

        async def _fake_discover(_page, _cfg):
            return "https://www.district.in/movies/dune-3-MV207332"

        async def _fake_collect(_page, active_cfg, _url):
            n = active_cfg.notifications
            observed_snapshots.append(
                (n.ntfy_topic, n.auth_key, n.remote_pin, n.ntfy_server, n.ntfy_token)
            )
            return "Dune 3", []

        sleep_count = 0

        async def _fake_sleep(_secs: float) -> None:
            nonlocal sleep_count
            sleep_count += 1
            if sleep_count == 1:
                local_vault.save_vault_credentials(
                    topic="reloaded-topic",
                    key=key2,
                    server="https://second.ntfy.example",
                    ntfy_token=None,
                    path=vault_path,
                    codec=codec,
                )
                bumped = initial_mtime + 20_000_000
                os.utime(vault_path, ns=(bumped, bumped))
                return
            raise asyncio.CancelledError()

        monkeypatch.setattr(seat_timeline, "async_playwright", lambda: _FakePW())
        monkeypatch.setattr(seat_timeline, "_launch_firefox_context", _fake_launch)
        monkeypatch.setattr(seat_timeline, "_get_primary_page", _fake_page)
        monkeypatch.setattr(seat_timeline, "_discover_movie_url", _fake_discover)
        monkeypatch.setattr(seat_timeline, "_collect_palazzo_show_links", _fake_collect)
        monkeypatch.setattr(seat_timeline, "filter_and_prioritize_palazzo_shows", lambda *_a, **_k: [])
        monkeypatch.setattr(seat_timeline, "compute_triangular_jitter_seconds", lambda *_a, **_k: 30.0)
        monkeypatch.setattr(seat_timeline.asyncio, "sleep", _fake_sleep)

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(seat_timeline.run_palazzo_seat_sweep(cfg, db_path=db_path, once=False))

        assert observed_snapshots == [
            ("initial-topic", key1, key1, "https://first.ntfy.example", "tk_first_server"),
            ("reloaded-topic", key2, key2, "https://second.ntfy.example", None),
        ]
