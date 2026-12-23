"""Unit tests for zero-internet USB ADB pairing script `pair_phone.py`."""

from __future__ import annotations

import json
from pathlib import Path
import xml.etree.ElementTree as ET

import pair_phone
from src.config import load_config
from src.crypto_auth import is_master_key_format


class TestPairPhoneCli:
    def test_generate_random_topic_and_parse_adb_devices(self) -> None:
        topic = pair_phone.generate_random_topic(24)
        assert len(topic) == 24
        assert topic.startswith("dt")
        assert topic.isalnum()

        adb_out = (
            "List of devices attached\n"
            "emulator-5554          device product:sdk_gphone64_x86_64 model:Pixel_8\n"
            "R5CT12345AB            unauthorized usb:1-2\n"
            "\n"
        )
        parsed = pair_phone.parse_adb_devices_output(adb_out)
        assert len(parsed) == 2
        assert parsed[0].serial == "emulator-5554"
        assert parsed[0].state == "device"
        assert parsed[1].serial == "R5CT12345AB"
        assert parsed[1].state == "unauthorized"

    def test_merge_shared_prefs_xml_preserves_existing_keys_and_sets_auth_key(self) -> None:
        existing = """<?xml version='1.0' encoding='utf-8' standalone='yes' ?>
<map>
    <boolean name="listener_enabled" value="true" />
    <string name="ntfy_topic">old-topic</string>
    <string name="remote_pin">stale-pin</string>
    <string name="recent_alert_ids">["a1"]</string>
</map>
"""
        test_key = "dtk_" + ("ab" * 32)
        merged = pair_phone.merge_shared_prefs_xml(existing, topic="new-secure-topic", auth_key=test_key)
        root = ET.fromstring(merged)
        strings = {el.get("name"): el.text for el in root.findall("string")}
        booleans = {el.get("name"): el.get("value") for el in root.findall("boolean")}

        assert strings["ntfy_topic"] == "new-secure-topic"
        assert strings["auth_key"] == test_key
        assert "remote_pin" not in strings
        assert strings["recent_alert_ids"] == '["a1"]'
        assert booleans["listener_enabled"] == "true"
        assert booleans["topic_locked"] == "true"
        assert booleans["require_signed_alerts"] == "true"
        assert booleans["strict_v2_only"] == "true"

    def test_update_config_files_writes_atomically_via_os_replace(self, tmp_path: Path, monkeypatch) -> None:
        cfg_path = tmp_path / "config.prod.json"
        cfg_path.write_text(
            json.dumps({"mode": "prod", "target": {"movie_names": ["Dune 3"]}, "notifications": {"remote_pin": "old"}}),
            encoding="utf-8",
        )
        replace_calls: list[tuple[Path, Path]] = []
        real_replace = __import__("os").replace

        def spy_replace(src, dst) -> None:
            replace_calls.append((Path(src), Path(dst)))
            real_replace(src, dst)

        monkeypatch.setattr(pair_phone.os, "replace", spy_replace)
        test_key = "dtk_" + ("cd" * 32)
        updated = pair_phone.update_config_files([cfg_path], auth_key=test_key, topic="atomic-topic")
        assert updated == [cfg_path]
        assert len(replace_calls) == 1
        assert ".tmp." in replace_calls[0][0].name
        assert replace_calls[0][1] == cfg_path
        assert not replace_calls[0][0].exists()
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert raw["notifications"]["auth_key"] == test_key
        assert raw["notifications"]["ntfy_topic"] == "atomic-topic"
        assert "remote_pin" not in raw["notifications"]

    def test_main_saves_to_vault_leaves_configs_unchanged_and_calls_adb_provision(
        self, tmp_path: Path, monkeypatch, capsys
    ) -> None:
        vault_file = tmp_path / "vault.dpapi"
        monkeypatch.setenv("DISTRICT_VAULT_PATH", str(vault_file))

        prod_cfg = tmp_path / "config.prod.json"
        demo_cfg = tmp_path / "config.demo.json"
        base = {
            "mode": "prod",
            "target": {"movie_names": ["Dune: Part Three"]},
            "notifications": {
                "ntfy_server": "https://ntfy.sh",
                "ntfy_topic": "old-topic",
                "remote_pin": "123456",
            },
        }
        prod_text = json.dumps(base)
        demo_text = json.dumps(dict(base, mode="demo"))
        prod_cfg.write_text(prod_text, encoding="utf-8")
        demo_cfg.write_text(demo_text, encoding="utf-8")

        provision_calls: list[tuple[str, str, str]] = []
        monkeypatch.setattr(pair_phone, "find_adb_executable", lambda: "adb.exe")
        monkeypatch.setattr(
            pair_phone,
            "list_adb_devices",
            lambda _adb: [pair_phone.AdbDevice(serial="PIXEL9PRO", state="device")],
        )

        def fake_provision(adb_path: str, serial: str, *, topic: str, auth_key: str):
            provision_calls.append((serial, topic, auth_key))
            return True, "Provisioned via ADB broadcast (result=-1)"

        monkeypatch.setattr(pair_phone, "provision_android_via_adb", fake_provision)

        rc = pair_phone.main([
            "--random-topic",
            "--configs",
            str(prod_cfg),
            str(demo_cfg),
        ])
        assert rc == 0
        assert vault_file.exists()
        assert len(provision_calls) == 1
        serial, topic, auth_key = provision_calls[0]
        assert serial == "PIXEL9PRO"
        assert len(topic) == 24
        assert is_master_key_format(auth_key)

        loaded_prod = load_config(prod_cfg)
        loaded_demo = load_config(demo_cfg)
        assert loaded_prod.notifications.ntfy_topic == topic
        assert loaded_prod.notifications.effective_auth_key == auth_key
        assert loaded_demo.notifications.ntfy_topic == topic
        assert loaded_demo.notifications.effective_auth_key == auth_key

        # Both config files must remain completely unchanged.
        assert prod_cfg.read_text(encoding="utf-8") == prod_text
        assert demo_cfg.read_text(encoding="utf-8") == demo_text

        out = capsys.readouterr().out
        assert f"Paired Key: ••••{auth_key[-4:]}" in out
        assert "Vault:" in out
        assert '"v":2' in out

    def test_main_exits_nonzero_when_vault_write_fails(
        self, tmp_path: Path, monkeypatch, capsys
    ) -> None:
        def fail_save(**_kw):
            raise OSError("disk full")

        monkeypatch.setattr(pair_phone, "save_vault_credentials", fail_save)
        test_key = "dtk_" + ("11" * 32)
        rc = pair_phone.main(["--topic", "fail-topic", "--key", test_key, "--no-adb"])
        assert rc != 0
        err = capsys.readouterr().err
        assert "Failed to save encrypted credentials to local vault" in err
        assert test_key not in err

    def test_load_config_raises_on_unreadable_vault_unless_env_key_set(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        cfg_path = tmp_path / "config.prod.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "mode": "prod",
                    "target": {"movie_names": ["Dune: Part Three"]},
                    "notifications": {"ntfy_server": "https://ntfy.sh", "ntfy_topic": "plain-topic"},
                }
            ),
            encoding="utf-8",
        )
        corrupt_vault = tmp_path / "corrupt.dpapi"
        corrupt_vault.write_bytes(b"not-valid-dpapi-ciphertext")
        monkeypatch.setenv("DISTRICT_VAULT_PATH", str(corrupt_vault))
        monkeypatch.delenv("DISTRICT_AUTH_KEY", raising=False)
        monkeypatch.delenv("AUTH_KEY", raising=False)
        monkeypatch.delenv("DISTRICT_REMOTE_PIN", raising=False)
        monkeypatch.delenv("REMOTE_PIN", raising=False)

        try:
            load_config(cfg_path)
            raise AssertionError("Expected RuntimeError for unreadable vault")
        except RuntimeError as exc:
            assert "vault" in str(exc).lower()

        env_key = "dtk_" + ("22" * 32)
        monkeypatch.setenv("DISTRICT_AUTH_KEY", env_key)
        loaded = load_config(cfg_path)
        assert loaded.notifications.effective_auth_key == env_key

    def test_private_ntfy_server_and_token_flags_propagate_and_redact(
        self, tmp_path: Path, monkeypatch, capsys
    ) -> None:
        vault_file = tmp_path / "priv_vault.dpapi"
        monkeypatch.setenv("DISTRICT_VAULT_PATH", str(vault_file))
        cfg_path = tmp_path / "config.prod.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "mode": "prod",
                    "target": {"movie_names": ["Dune: Part Three"]},
                    "notifications": {"ntfy_server": "https://ntfy.sh", "ntfy_topic": "old-topic"},
                }
            ),
            encoding="utf-8",
        )
        secret_tok = "tk_privateServerToken_99"
        server_url = "https://ntfy.private.example/"

        # Reject insecure server and whitespace token cleanly.
        assert pair_phone.main(["--server", "http://ntfy.private.example", "--no-adb", "--no-write-configs"]) == 2
        assert pair_phone.main(["--server", "https://user@ntfy.private.example", "--no-adb", "--no-write-configs"]) == 2
        bad_err = capsys.readouterr().err
        assert "https://" in bad_err
        assert pair_phone.main(["--ntfy-token", "tk_bad token", "--no-adb", "--no-write-configs"]) == 2
        assert "tk_bad" not in capsys.readouterr().err

        # shared_prefs XML merge writes ntfy_server (trimmed) and ntfy_token.
        test_key = "dtk_" + ("ef" * 32)
        merged = pair_phone.merge_shared_prefs_xml(
            None,
            topic="priv-topic",
            auth_key=test_key,
            server=server_url,
            ntfy_token=secret_tok,
        )
        root = ET.fromstring(merged)
        strings = {el.get("name"): el.text for el in root.findall("string")}
        assert strings["ntfy_server"] == "https://ntfy.private.example"
        assert strings["ntfy_token"] == secret_tok

        # ADB broadcast includes --es server and --es ntfy_token extras.
        cmds: list[list[str]] = []

        def fake_run(cmd, **_kw):
            cmds.append(list(cmd))
            if "broadcast" in cmd:
                return type("Proc", (), {"returncode": 0, "stdout": f"result=-1, data=PAIRED:efef:12345678", "stderr": ""})()
            return type("Proc", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        monkeypatch.setattr(pair_phone.subprocess, "run", fake_run)
        monkeypatch.setattr(pair_phone, "find_adb_executable", lambda: "adb.exe")
        monkeypatch.setattr(
            pair_phone,
            "list_adb_devices",
            lambda _adb: [pair_phone.AdbDevice(serial="MOTO54", state="device")],
        )

        rc = pair_phone.main(
            [
                "--topic",
                "priv-topic",
                "--key",
                test_key,
                "--server",
                server_url,
                "--ntfy-token",
                secret_tok,
                "--configs",
                str(cfg_path),
            ]
        )
        assert rc == 0
        b_cmd = next(c for c in cmds if "broadcast" in c)
        assert "--es" in b_cmd and "server" in b_cmd and "https://ntfy.private.example" in b_cmd
        assert "ntfy_token" in b_cmd and secret_tok in b_cmd

        raw_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert raw_cfg["notifications"]["ntfy_server"] == "https://ntfy.sh"
        assert "ntfy_token" not in raw_cfg["notifications"]
        loaded = load_config(cfg_path)
        assert loaded.notifications.ntfy_server == "https://ntfy.private.example"
        assert loaded.notifications.ntfy_token == secret_tok

        out = capsys.readouterr().out
        header_part, json_part = out.split("--- ONE-TIME FIREFOX EXTENSION IMPORT JSON", 1)
        assert secret_tok not in header_part
        assert "Auth Token:  configured (hidden)" in header_part
        assert "https://ntfy.private.example" in header_part
        json_line = next(line.strip() for line in json_part.splitlines() if line.strip().startswith("{"))
        pairing_obj = json.loads(json_line)
        assert pairing_obj["server"] == "https://ntfy.private.example"
        assert pairing_obj["ntfy_token"] == secret_tok
