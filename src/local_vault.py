"""Encrypted local credential vault (Windows DPAPI via stdlib ctypes; zero external deps).

Stores paired ntfy credentials (``topic``, ``key``, ``server``, optional ``ntfy_token``)
encrypted at rest with Windows DPAPI (CurrentUser scope, ``CRYPTPROTECT_UI_FORBIDDEN``).
Never prints, logs, or echoes raw ``key`` or ``ntfy_token`` values.
"""

from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from typing import Any, Mapping, Protocol

from src.crypto_auth import (
    is_master_key_format,
    is_strict_https_url,
    key_fingerprint,
    normalize_auth_key,
)


VAULT_VERSION = 2
DEFAULT_NTFY_SERVER = "https://ntfy.sh"
VAULT_PATH_ENV = "DISTRICT_VAULT_PATH"
MAX_VAULT_BYTES = 65536
CRYPTPROTECT_UI_FORBIDDEN = 0x1


class VaultCodec(Protocol):
    """Pluggable byte encryption codec for DPAPI production use and deterministic tests."""

    def encrypt(self, plaintext: bytes) -> bytes:
        """Encrypt UTF-8 JSON ``plaintext`` bytes."""

    def decrypt(self, ciphertext: bytes) -> bytes:
        """Decrypt ``ciphertext`` bytes back to UTF-8 JSON bytes."""


_DPAPI_LOCK = threading.Lock()
_DPAPI_READY = False
_CRYPT32: Any = None
_KERNEL32: Any = None
_DATA_BLOB_CLS: Any = None


def _init_windows_dpapi() -> tuple[Any, Any, Any]:
    """Lazily bind 64-bit-safe Windows DPAPI functions and DATA_BLOB struct."""
    global _DPAPI_READY, _CRYPT32, _KERNEL32, _DATA_BLOB_CLS
    if sys.platform != "win32":
        raise RuntimeError("Windows DPAPI is unavailable on this platform.")
    with _DPAPI_LOCK:
        if _DPAPI_READY:
            return _CRYPT32, _KERNEL32, _DATA_BLOB_CLS

        from ctypes import wintypes

        class _DATA_BLOB(ctypes.Structure):
            _fields_ = [
                ("cbData", wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_byte)),
            ]

        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        crypt32.CryptProtectData.argtypes = [
            ctypes.POINTER(_DATA_BLOB),
            wintypes.LPCWSTR,
            ctypes.POINTER(_DATA_BLOB),
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(_DATA_BLOB),
        ]
        crypt32.CryptProtectData.restype = wintypes.BOOL

        crypt32.CryptUnprotectData.argtypes = [
            ctypes.POINTER(_DATA_BLOB),
            ctypes.POINTER(wintypes.LPWSTR),
            ctypes.POINTER(_DATA_BLOB),
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(_DATA_BLOB),
        ]
        crypt32.CryptUnprotectData.restype = wintypes.BOOL

        kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
        kernel32.LocalFree.restype = wintypes.HLOCAL

        _CRYPT32 = crypt32
        _KERNEL32 = kernel32
        _DATA_BLOB_CLS = _DATA_BLOB
        _DPAPI_READY = True
        return _CRYPT32, _KERNEL32, _DATA_BLOB_CLS


def _free_dpapi_blob(kernel32: Any, blob: Any, *, zero_memory: bool) -> None:
    if blob.pbData:
        ptr = ctypes.cast(blob.pbData, ctypes.c_void_p)
        try:
            if zero_memory and blob.cbData > 0:
                ctypes.memset(ptr, 0, int(blob.cbData))
        finally:
            kernel32.LocalFree(ptr)
            blob.pbData = None
            blob.cbData = 0


def _dpapi_encrypt(plaintext: bytes) -> bytes:
    if not plaintext:
        raise ValueError("Cannot encrypt empty vault payload.")
    crypt32, kernel32, blob_cls = _init_windows_dpapi()
    in_buf = ctypes.create_string_buffer(plaintext, len(plaintext))
    in_blob = blob_cls(len(plaintext), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_byte)))
    out_blob = blob_cls()
    try:
        ok = crypt32.CryptProtectData(
            ctypes.byref(in_blob),
            None,
            None,
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok:
            err_code = ctypes.get_last_error()
            raise OSError(err_code, f"DPAPI CryptProtectData failed (WinError {err_code}).")
        if not out_blob.pbData or out_blob.cbData <= 0:
            raise OSError("DPAPI CryptProtectData returned empty ciphertext.")
        return ctypes.string_at(out_blob.pbData, int(out_blob.cbData))
    finally:
        ctypes.memset(in_buf, 0, len(plaintext))
        _free_dpapi_blob(kernel32, out_blob, zero_memory=False)


def _dpapi_decrypt(ciphertext: bytes) -> bytes:
    if not ciphertext:
        raise ValueError("Vault ciphertext is empty.")
    crypt32, kernel32, blob_cls = _init_windows_dpapi()
    in_buf = ctypes.create_string_buffer(ciphertext, len(ciphertext))
    in_blob = blob_cls(len(ciphertext), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_byte)))
    out_blob = blob_cls()
    try:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            None,
            None,
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok:
            err_code = ctypes.get_last_error()
            raise OSError(err_code, f"DPAPI CryptUnprotectData failed (WinError {err_code}).")
        if not out_blob.pbData or out_blob.cbData <= 0:
            raise ValueError("DPAPI CryptUnprotectData returned empty plaintext.")
        return ctypes.string_at(out_blob.pbData, int(out_blob.cbData))
    finally:
        _free_dpapi_blob(kernel32, out_blob, zero_memory=True)


class DpapiVaultCodec:
    """Windows CurrentUser DPAPI codec backed by stdlib ``ctypes``."""

    def encrypt(self, plaintext: bytes) -> bytes:
        return _dpapi_encrypt(plaintext)

    def decrypt(self, ciphertext: bytes) -> bytes:
        return _dpapi_decrypt(ciphertext)


_DEFAULT_DPAPI_CODEC = DpapiVaultCodec()


def get_default_codec() -> VaultCodec:
    """Return the platform default vault codec (DPAPI on Windows)."""
    if sys.platform != "win32":
        raise RuntimeError("No default encrypted vault codec available on non-Windows platforms.")
    return _DEFAULT_DPAPI_CODEC


def is_vault_available(codec: VaultCodec | None = None) -> bool:
    """Return True if an encryption codec is available for vault operations."""
    if codec is not None:
        return True
    try:
        get_default_codec()
        return True
    except RuntimeError:
        return False


def resolve_vault_path(path: str | Path | None = None) -> Path:
    """Resolve the vault file path from explicit arg, ``DISTRICT_VAULT_PATH``, or OS default."""
    if path is not None:
        return Path(path).expanduser()
    env_override = os.environ.get(VAULT_PATH_ENV, "").strip()
    if env_override:
        return Path(env_override).expanduser()
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_app_data) if local_app_data else (Path.home() / "AppData" / "Local")
        return base / "DistrictTicketWatcher" / "vault.dpapi"
    return Path.home() / ".config" / "district-ticket-watcher" / "vault.enc"


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _validate_ntfy_token(raw_token: Any) -> str | None:
    if raw_token is None:
        return None
    if not isinstance(raw_token, str):
        raise ValueError("ntfy_token must be a string.")
    if _has_control_chars(raw_token):
        raise ValueError("ntfy_token cannot contain control characters.")
    cleaned = raw_token.strip()
    if not cleaned:
        return None
    if any(ch.isspace() for ch in cleaned):
        raise ValueError("ntfy_token cannot contain whitespace.")
    return cleaned


def validate_vault_credentials(
    *,
    topic: Any,
    key: Any,
    server: Any = None,
    ntfy_token: Any = None,
    v: Any = VAULT_VERSION,
    synced_at_ms: Any = None,
) -> dict[str, Any]:
    """Validate and normalize vault credential fields without echoing secrets in errors."""
    if isinstance(v, bool) or v != VAULT_VERSION:
        raise ValueError(f"Unsupported vault schema version: {v!r}.")

    if not isinstance(topic, str) or _has_control_chars(topic):
        raise ValueError("topic must be a valid string without control characters.")
    # Lazy import avoids any circular import with src.config at module load time.
    from src.config import sanitize_ntfy_topic

    clean_topic = sanitize_ntfy_topic(topic)
    if not clean_topic:
        raise ValueError("topic cannot be empty.")

    if not isinstance(key, str) or _has_control_chars(key):
        raise ValueError("key must be a valid dtk_<64-hex> master key.")
    clean_key = normalize_auth_key(key)
    if not is_master_key_format(clean_key):
        raise ValueError("key must be a valid dtk_<64-hex> master key.")

    if server is None:
        clean_server = DEFAULT_NTFY_SERVER
    else:
        if not isinstance(server, str) or _has_control_chars(server):
            raise ValueError("server must be a strict https:// URL.")
        stripped_server = server.strip().rstrip("/")
        clean_server = stripped_server or DEFAULT_NTFY_SERVER
        if not is_strict_https_url(clean_server):
            raise ValueError("server must use strict https:// (insecure http:// is rejected).")

    clean_token = _validate_ntfy_token(ntfy_token)

    if synced_at_ms is None:
        ts_ms = int(time.time() * 1000)
    else:
        if isinstance(synced_at_ms, bool) or not isinstance(synced_at_ms, int) or synced_at_ms <= 0:
            raise ValueError("synced_at_ms must be a positive integer.")
        ts_ms = synced_at_ms

    return {
        "v": VAULT_VERSION,
        "topic": clean_topic,
        "key": clean_key,
        "server": clean_server,
        "ntfy_token": clean_token,
        "synced_at_ms": ts_ms,
    }


def _atomic_write_bytes(target_path: Path, data: bytes) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(target_path.parent),
            prefix=".vault_",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(data)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        if sys.platform != "win32":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def save_vault_credentials(
    *,
    topic: str,
    key: str,
    server: str | None = None,
    ntfy_token: str | None = None,
    v: int = VAULT_VERSION,
    synced_at_ms: int | None = None,
    path: str | Path | None = None,
    codec: VaultCodec | None = None,
) -> dict[str, Any]:
    """Validate, encrypt, and atomically persist credentials; return redacted metadata only."""
    record = validate_vault_credentials(
        topic=topic,
        key=key,
        server=server,
        ntfy_token=ntfy_token,
        v=v,
        synced_at_ms=synced_at_ms,
    )
    payload_bytes = json.dumps(record, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(payload_bytes) > MAX_VAULT_BYTES:
        raise ValueError("Vault credential payload exceeds maximum allowed size.")

    eff_codec = codec if codec is not None else get_default_codec()
    ciphertext = eff_codec.encrypt(payload_bytes)
    if not ciphertext or len(ciphertext) > MAX_VAULT_BYTES:
        raise ValueError("Encrypted vault payload size is invalid.")

    target_path = resolve_vault_path(path)
    _atomic_write_bytes(target_path, ciphertext)

    fp = key_fingerprint(record["key"])
    return {
        "v": record["v"],
        "topic": record["topic"],
        "server": record["server"],
        "fingerprint": fp["masked"],
        "synced_at_ms": record["synced_at_ms"],
        "has_ntfy_token": record["ntfy_token"] is not None,
    }


def load_vault_credentials(
    path: str | Path | None = None,
    *,
    codec: VaultCodec | None = None,
) -> dict[str, Any] | None:
    """Load, decrypt, and validate credentials from the vault; return None if absent."""
    target_path = resolve_vault_path(path)
    try:
        st = target_path.stat()
    except FileNotFoundError:
        return None
    if st.st_size <= 0 or st.st_size > MAX_VAULT_BYTES:
        raise ValueError("Vault file size is invalid or exceeds 64 KB limit.")

    try:
        ciphertext = target_path.read_bytes()
    except FileNotFoundError:
        return None

    eff_codec = codec if codec is not None else get_default_codec()
    plaintext = eff_codec.decrypt(ciphertext)
    if len(plaintext) > MAX_VAULT_BYTES:
        raise ValueError("Decrypted vault payload exceeds 64 KB limit.")

    try:
        parsed = json.loads(plaintext.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Vault payload is not valid UTF-8 JSON.") from exc

    if not isinstance(parsed, dict):
        raise ValueError("Vault payload must be a JSON object.")

    return validate_vault_credentials(
        v=parsed.get("v"),
        topic=parsed.get("topic"),
        key=parsed.get("key"),
        server=parsed.get("server"),
        ntfy_token=parsed.get("ntfy_token"),
        synced_at_ms=parsed.get("synced_at_ms"),
    )


def get_vault_mtime_ns(path: str | Path | None = None) -> int:
    """Return vault ``st_mtime_ns`` or ``0`` if the vault file does not exist."""
    target_path = resolve_vault_path(path)
    try:
        return int(target_path.stat().st_mtime_ns)
    except FileNotFoundError:
        return 0


def load_vault_if_changed(
    last_mtime_ns: int,
    path: str | Path | None = None,
    *,
    codec: VaultCodec | None = None,
) -> tuple[dict[str, Any] | None, int]:
    """Load vault credentials only when file ``st_mtime_ns`` differs from ``last_mtime_ns``."""
    target_path = resolve_vault_path(path)
    try:
        mtime_ns = int(target_path.stat().st_mtime_ns)
    except FileNotFoundError:
        return None, 0

    if last_mtime_ns != 0 and mtime_ns == last_mtime_ns:
        return None, last_mtime_ns

    creds = load_vault_credentials(target_path, codec=codec)
    if creds is None:
        return None, 0
    return creds, mtime_ns


def clear_vault_credentials(path: str | Path | None = None) -> bool:
    """Delete the vault file if present; return True if a file was removed."""
    target_path = resolve_vault_path(path)
    try:
        target_path.unlink()
        return True
    except FileNotFoundError:
        return False


def apply_vault_to_notifications(
    notifications: Any,
    creds: Mapping[str, Any],
    *,
    clear_missing_token: bool = False,
) -> bool:
    """Apply validated vault credentials onto a ``NotificationConfig`` instance in memory."""
    from src.config import sanitize_ntfy_topic

    prev_server = str(getattr(notifications, "ntfy_server", "") or "").strip().rstrip("/")
    updated = False

    topic = sanitize_ntfy_topic(creds.get("topic"))
    if topic:
        notifications.ntfy_topic = topic
        updated = True

    raw_server = creds.get("server")
    vault_server = str(raw_server).strip().rstrip("/") if isinstance(raw_server, str) else ""
    if vault_server and is_strict_https_url(vault_server):
        notifications.ntfy_server = vault_server
        updated = True

    raw_key = creds.get("key")
    if isinstance(raw_key, str):
        clean_key = normalize_auth_key(raw_key)
        if is_master_key_format(clean_key):
            notifications.auth_key = clean_key
            notifications.remote_pin = clean_key
            if getattr(notifications, "strict_v2_only", None) is None:
                notifications.strict_v2_only = True
            updated = True

    raw_token = creds.get("ntfy_token")
    if raw_token is not None:
        try:
            clean_token = _validate_ntfy_token(raw_token)
        except ValueError:
            clean_token = None
    else:
        clean_token = None

    if clean_token is not None:
        notifications.ntfy_token = clean_token
        updated = True
    elif clear_missing_token or (vault_server and vault_server != prev_server):
        # Never carry over an old server's Bearer token onto a newly paired server.
        notifications.ntfy_token = None
        updated = True

    return updated
