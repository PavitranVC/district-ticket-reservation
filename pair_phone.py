"""Zero-internet USB ADB + local config pairing tool for District Ticket Watcher & Android Alarm."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import secrets
import shlex
import shutil
import subprocess
import sys
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

from src.config import PROJECT_ROOT, sanitize_ntfy_topic
from src.crypto_auth import (
    generate_auth_key,
    is_master_key_format,
    is_strict_https_url,
    key_fingerprint,
    normalize_auth_key,
)
from src.local_vault import load_vault_credentials, resolve_vault_path, save_vault_credentials


ANDROID_PACKAGE = "com.ticketreservation.sunlightalarm"
ANDROID_PREFS_REL_PATH = "shared_prefs/sunlight_alarm_prefs.xml"
ADB_PAIR_ACTION = "com.ticketreservation.sunlightalarm.ACTION_ADB_PAIR"
DEFAULT_CONFIG_FILES = ("config.prod.json", "config.demo.json")


@dataclass(frozen=True, slots=True)
class AdbDevice:
    serial: str
    state: str
    description: str = ""


def generate_random_topic(length: int = 24) -> str:
    """Generate a cryptographically random URL-safe 24-char ntfy topic."""
    if length < 8:
        raise ValueError("Topic length must be >= 8")
    prefix = "dt"
    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789"
    suffix = "".join(secrets.choice(alphabet) for _ in range(length - len(prefix)))
    return f"{prefix}{suffix}"


def find_adb_executable() -> str | None:
    """Locate `adb` on PATH or standard Windows platform-tools locations."""
    found = shutil.which("adb")
    if found:
        return found
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        Path(local_app_data) / "Android" / "Sdk" / "platform-tools" / "adb.exe",
        Path(local_app_data)
        / "Microsoft"
        / "WinGet"
        / "Packages"
        / "Google.PlatformTools_Microsoft.Winget.Source_8wekyb3d8bbwe"
        / "platform-tools"
        / "adb.exe",
    ]
    for cand in candidates:
        if cand.exists():
            return str(cand)
    return None


def parse_adb_devices_output(output: str) -> list[AdbDevice]:
    """Parse `adb devices -l` stdout into `AdbDevice` entries."""
    devices: list[AdbDevice] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("List of devices"):
            continue
        parts = line.split(None, 2)
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        desc = parts[2] if len(parts) > 2 else ""
        devices.append(AdbDevice(serial=serial, state=state, description=desc))
    return devices


def list_adb_devices(adb_path: str, timeout_s: float = 10.0) -> list[AdbDevice]:
    """Run `adb devices -l` and return discovered devices."""
    proc = subprocess.run(
        [adb_path, "devices", "-l"],
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or f"adb exited with {proc.returncode}")
    return parse_adb_devices_output(proc.stdout)


def _validate_server_arg(raw_server: str | None) -> str | None:
    if raw_server is None:
        return None
    clean = raw_server.strip().rstrip("/")
    if not clean:
        return None
    if not is_strict_https_url(clean):
        raise ValueError("--server must use strict https:// (no whitespace, backslash, or userinfo).")
    return clean


def _validate_ntfy_token_arg(raw_token: str | None) -> str | None:
    if raw_token is None:
        return None
    clean = raw_token.strip()
    if not clean:
        return None
    if any(ch.isspace() for ch in clean):
        raise ValueError("--ntfy-token cannot contain whitespace.")
    return clean


def merge_shared_prefs_xml(
    existing_xml: str | None,
    *,
    topic: str,
    auth_key: str,
    server: str | None = None,
    ntfy_token: str | None = None,
) -> str:
    """Merge `ntfy_topic`, `auth_key`, optional `ntfy_server`/`ntfy_token`, and security flags into Android SharedPreferences XML."""
    clean_server = _validate_server_arg(server)
    clean_token = _validate_ntfy_token_arg(ntfy_token)
    root: ET.Element
    if existing_xml and existing_xml.strip().startswith("<"):
        try:
            root = ET.fromstring(existing_xml)
            if root.tag != "map":
                root = ET.Element("map")
        except ET.ParseError:
            root = ET.Element("map")
    else:
        root = ET.Element("map")

    def set_string(name: str, value: str) -> None:
        for child in root.findall("string"):
            if child.get("name") == name:
                child.text = value
                return
        el = ET.SubElement(root, "string", {"name": name})
        el.text = value

    def set_boolean(name: str, value: bool) -> None:
        val_str = "true" if value else "false"
        for child in root.findall("boolean"):
            if child.get("name") == name:
                child.set("value", val_str)
                return
        ET.SubElement(root, "boolean", {"name": name, "value": val_str})

    set_string("ntfy_topic", topic)
    set_string("auth_key", auth_key)
    if clean_server is not None:
        set_string("ntfy_server", clean_server)
    if clean_token is not None:
        set_string("ntfy_token", clean_token)
    for child in list(root.findall("string")):
        if child.get("name") == "remote_pin":
            root.remove(child)
    set_boolean("topic_locked", True)
    set_boolean("require_signed_alerts", True)
    set_boolean("strict_v2_only", True)

    ET.indent(root, space="    ")
    xml_body = ET.tostring(root, encoding="unicode")
    return f"<?xml version='1.0' encoding='utf-8' standalone='yes' ?>\n{xml_body}\n"


def update_config_files(
    config_paths: list[Path],
    *,
    auth_key: str,
    topic: str | None = None,
    server: str | None = None,
    ntfy_token: str | None = None,
) -> list[Path]:
    """Update `notifications.auth_key` (and optional `ntfy_topic`, `ntfy_server`, `ntfy_token`) in JSON config files."""
    clean_server = _validate_server_arg(server)
    clean_token = _validate_ntfy_token_arg(ntfy_token)
    updated: list[Path] = []
    for path in config_paths:
        if not path.exists():
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        notif = data.setdefault("notifications", {})
        if topic:
            notif["ntfy_topic"] = topic
        if clean_server is not None:
            notif["ntfy_server"] = clean_server
        if clean_token is not None:
            notif["ntfy_token"] = clean_token
        notif["auth_key"] = auth_key
        notif["strict_v2_only"] = True
        notif.pop("remote_pin", None)
        tmp_path = path.with_name(f"{path.name}.tmp.{os.getpid()}")
        try:
            tmp_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            os.replace(tmp_path, path)
        except BaseException:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            raise
        updated.append(path)
    return updated


def _servers_match(server_a: str | None, server_b: str | None) -> bool:
    if not server_a or not server_b:
        return False
    pa = urlsplit(server_a.strip().rstrip("/"))
    pb = urlsplit(server_b.strip().rstrip("/"))
    return (
        pa.scheme.lower() == pb.scheme.lower()
        and pa.netloc.lower() == pb.netloc.lower()
        and pa.path.rstrip("/") == pb.path.rstrip("/")
    )


def resolve_initial_topic(
    explicit_topic: str | None,
    random_topic: bool,
    config_paths: list[Path],
    *,
    vault_topic: str | None = None,
) -> str:
    """Resolve the ntfy topic from CLI flags, existing vault, or fallback config files."""
    if random_topic:
        return generate_random_topic(24)
    if explicit_topic:
        cleaned = sanitize_ntfy_topic(explicit_topic)
        if not cleaned:
            raise ValueError("Provided --topic is empty after sanitization.")
        return cleaned
    if vault_topic:
        cleaned = sanitize_ntfy_topic(vault_topic)
        if cleaned:
            return cleaned
    for path in config_paths:
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                cand = sanitize_ntfy_topic((raw.get("notifications") or {}).get("ntfy_topic"))
                if cand:
                    return cand
            except Exception:
                continue
    return generate_random_topic(24)


def provision_android_via_adb(
    adb_path: str,
    serial: str,
    *,
    topic: str,
    auth_key: str,
    server: str | None = None,
    ntfy_token: str | None = None,
    timeout_s: float = 15.0,
) -> tuple[bool, str]:
    """Provision topic, 256-bit key, and optional private ntfy server/token onto the connected Android device over USB ADB."""
    clean_server = _validate_server_arg(server)
    clean_token = _validate_ntfy_token_arg(ntfy_token)
    base = [adb_path, "-s", serial]

    # 1. Try debug-only AdbPairingReceiver broadcast (instant live update)
    broadcast_cmd = base + [
        "shell",
        "am",
        "broadcast",
        "-n",
        f"{ANDROID_PACKAGE}/.AdbPairingReceiver",
        "-a",
        ADB_PAIR_ACTION,
        "--es",
        "topic",
        topic,
        "--es",
        "key",
        auth_key,
        "--ez",
        "require_signed",
        "true",
        "--ez",
        "strict_v2_only",
        "true",
        "--ez",
        "lock_topic",
        "true",
    ]
    if clean_server is not None:
        broadcast_cmd.extend(["--es", "server", shlex.quote(clean_server)])
    if clean_token is not None:
        broadcast_cmd.extend(["--es", "ntfy_token", shlex.quote(clean_token)])
    b_proc = subprocess.run(broadcast_cmd, capture_output=True, text=True, timeout=timeout_s, check=False)
    b_out = f"{b_proc.stdout}\n{b_proc.stderr}".strip()
    if clean_token is not None:
        b_out = b_out.replace(clean_token, "<REDACTED_TOKEN>")
    if b_proc.returncode == 0 and "result=-1" in b_out and "PAIRED:" in b_out:
        subprocess.run(
            base + ["shell", "am", "start", "-n", f"{ANDROID_PACKAGE}/.MainActivity"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        return True, f"Provisioned via ADB broadcast ({b_out.splitlines()[-1].strip()})"

    # 2. Fallback: force-stop + merge shared_prefs/sunlight_alarm_prefs.xml via `run-as`
    subprocess.run(
        base + ["shell", "am", "force-stop", ANDROID_PACKAGE],
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    read_proc = subprocess.run(
        base + ["shell", "run-as", ANDROID_PACKAGE, "cat", ANDROID_PREFS_REL_PATH],
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    existing_xml = read_proc.stdout if read_proc.returncode == 0 else None
    merged_xml = merge_shared_prefs_xml(
        existing_xml,
        topic=topic,
        auth_key=auth_key,
        server=clean_server,
        ntfy_token=clean_token,
    )

    mkdir_proc = subprocess.run(
        base + ["shell", "run-as", ANDROID_PACKAGE, "mkdir", "-p", "shared_prefs"],
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    if mkdir_proc.returncode != 0:
        err = mkdir_proc.stderr.strip() or mkdir_proc.stdout.strip() or "run-as failed"
        return False, f"ADB run-as unavailable ({err}). Is debug APK installed?"

    write_proc = subprocess.run(
        base + ["shell", f"run-as {ANDROID_PACKAGE} sh -c 'cat > {ANDROID_PREFS_REL_PATH}'"],
        input=merged_xml.encode("utf-8"),
        capture_output=True,
        timeout=timeout_s,
        check=False,
    )
    if write_proc.returncode != 0:
        err = write_proc.stderr.decode("utf-8", errors="ignore").strip()
        return False, f"Failed writing Android shared_prefs via run-as: {err}"

    subprocess.run(
        base + ["shell", "am", "start", "-n", f"{ANDROID_PACKAGE}/.MainActivity"],
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    return True, "Provisioned via ADB run-as shared_prefs"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pair_phone.py",
        description="Generate a 256-bit E2E key, save credentials to the encrypted local vault, print Firefox import JSON, and pair Android over USB ADB.",
    )
    parser.add_argument("--topic", default=None, help="Explicit ntfy.sh topic name (overrides vault/config topic).")
    parser.add_argument(
        "--random-topic",
        action="store_true",
        help="Generate a fresh random 24-character ntfy.sh topic.",
    )
    parser.add_argument(
        "--key",
        default=None,
        help="Optional existing dtk_<64-hex> 256-bit key to provision (otherwise generates a fresh one).",
    )
    parser.add_argument(
        "--server",
        default=None,
        help="Optional private ntfy server base URL (must use strict https://).",
    )
    parser.add_argument(
        "--ntfy-token",
        default=None,
        help="Optional ntfy Bearer auth token (tk_...; never logged or placed in query strings).",
    )
    parser.add_argument(
        "--configs",
        nargs="*",
        default=list(DEFAULT_CONFIG_FILES),
        help="Config JSON files read only for fallback initial topic when no vault exists (not modified; default: config.prod.json config.demo.json).",
    )
    parser.add_argument(
        "--no-write-configs",
        action="store_true",
        help="Deprecated no-op (config files are never modified; credentials are saved to the encrypted local vault).",
    )
    parser.add_argument("--serial", "-s", default=None, help="Specific ADB device serial to target.")
    parser.add_argument("--no-adb", action="store_true", help="Skip USB ADB provisioning.")
    parser.add_argument(
        "--hide-import",
        action="store_true",
        help="Only show masked key fingerprint (suppress one-time Firefox import JSON).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    config_paths = [
        (Path(p) if Path(p).is_absolute() else (PROJECT_ROOT / p))
        for p in (args.configs or [])
    ]

    if args.key:
        auth_key = normalize_auth_key(args.key)
        if not is_master_key_format(auth_key):
            print("ERROR: --key must match dtk_<64-hex>.", file=sys.stderr)
            return 2
    else:
        auth_key = generate_auth_key()

    try:
        arg_server = _validate_server_arg(args.server)
        arg_ntfy_token = _validate_ntfy_token_arg(args.ntfy_token)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    vault_path = resolve_vault_path()
    existing_vault: dict[str, object] | None = None
    if vault_path.exists():
        try:
            existing_vault = load_vault_credentials(vault_path)
        except Exception as exc:  # noqa: BLE001
            if not args.topic and not args.random_topic:
                print(
                    f"ERROR: Existing encrypted vault ({vault_path}) could not be read ({type(exc).__name__}). "
                    "Pass --topic or --random-topic to replace it.",
                    file=sys.stderr,
                )
                return 1
            print(
                f"WARNING: Existing encrypted vault ({vault_path}) could not be read ({type(exc).__name__}); "
                "overwriting because --topic/--random-topic was provided.",
                file=sys.stderr,
            )

    vault_topic = str(existing_vault["topic"]) if (existing_vault and existing_vault.get("topic")) else None
    vault_server = str(existing_vault["server"]) if (existing_vault and existing_vault.get("server")) else None
    vault_token = str(existing_vault["ntfy_token"]) if (existing_vault and existing_vault.get("ntfy_token")) else None

    if arg_server is None:
        server = vault_server
        ntfy_token = arg_ntfy_token if arg_ntfy_token is not None else vault_token
    else:
        server = arg_server
        if arg_ntfy_token is not None:
            ntfy_token = arg_ntfy_token
        elif _servers_match(arg_server, vault_server):
            ntfy_token = vault_token
        else:
            ntfy_token = None

    topic = resolve_initial_topic(
        args.topic,
        args.random_topic,
        config_paths,
        vault_topic=vault_topic,
    )
    fp = key_fingerprint(auth_key)

    try:
        vault_meta = save_vault_credentials(
            topic=topic,
            key=auth_key,
            server=server,
            ntfy_token=ntfy_token,
        )
    except Exception as exc:  # noqa: BLE001
        err_txt = str(exc)
        if ntfy_token is not None:
            err_txt = err_txt.replace(ntfy_token, "<REDACTED_TOKEN>")
        err_txt = err_txt.replace(auth_key, "<REDACTED_KEY>")
        print(
            f"ERROR: Failed to save encrypted credentials to local vault ({resolve_vault_path()}): {err_txt}",
            file=sys.stderr,
        )
        return 1

    print(f"Topic:       {topic}")
    if server is not None:
        print(f"Server:      {server}")
    if ntfy_token is not None:
        print("Auth Token:  configured (hidden)")
    print(f"Fingerprint: {fp['display']}")
    print(f"Vault:       saved ({resolve_vault_path()}, key={vault_meta['fingerprint']})")

    prov_kwargs: dict[str, str] = {"topic": topic, "auth_key": auth_key}
    if server is not None:
        prov_kwargs["server"] = server
    if ntfy_token is not None:
        prov_kwargs["ntfy_token"] = ntfy_token

    if not args.no_adb:
        adb_path = find_adb_executable()
        if not adb_path:
            print("ADB:         adb executable not found (skipped USB provisioning).")
        else:
            try:
                devices = list_adb_devices(adb_path)
            except Exception as exc:  # noqa: BLE001
                err_txt = str(exc)
                if ntfy_token is not None:
                    err_txt = err_txt.replace(ntfy_token, "<REDACTED_TOKEN>")
                print(f"ADB:         Failed listing devices: {err_txt}")
                devices = []

            ready_devices = [d for d in devices if d.state == "device"]
            unauth_devices = [d for d in devices if d.state == "unauthorized"]

            if args.serial:
                matching = [d for d in ready_devices if d.serial == args.serial]
                if not matching:
                    print(f"ADB:         Device '{args.serial}' not ready (check USB debugging).")
                else:
                    _adb_ok, msg = provision_android_via_adb(adb_path, args.serial, **prov_kwargs)
                    print(f"ADB:         {msg}")
            elif len(ready_devices) == 1:
                _adb_ok, msg = provision_android_via_adb(
                    adb_path, ready_devices[0].serial, **prov_kwargs
                )
                print(f"ADB:         [{ready_devices[0].serial}] {msg}")
            elif len(ready_devices) > 1:
                serials = ", ".join(d.serial for d in ready_devices)
                print(f"ADB:         Multiple devices connected ({serials}); re-run with --serial <id>.")
            elif unauth_devices:
                print("ADB:         Device connected but UNAUTHORIZED — accept the USB debugging prompt on your phone.")
            else:
                print("ADB:         No authorized USB Android device detected (use QR or Paste Key in app).")

    if not args.hide_import:
        pairing_obj: dict[str, object] = {"v": 2, "topic": topic, "key": auth_key}
        if server is not None:
            pairing_obj["server"] = server
        if ntfy_token is not None:
            pairing_obj["ntfy_token"] = ntfy_token
        pairing_json = json.dumps(pairing_obj, separators=(",", ":"))
        print("\n--- ONE-TIME FIREFOX EXTENSION IMPORT JSON (paste in 'Import / Paste Key', then clear terminal) ---")
        print(pairing_json)
        print("---------------------------------------------------------------------------------------------------")

    return 0


if __name__ == "__main__":
    sys.exit(main())
