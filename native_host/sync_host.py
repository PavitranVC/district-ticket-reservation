"""Firefox Native Messaging host for zero-touch encrypted key sync into the local DPAPI vault.

Protocol contract:
- Host name: ``com.ticketreservation.keysync``
- Framing: 4-byte little-endian uint32 byte length + UTF-8 JSON (max 65536 bytes)
- Actions: ``PING``, ``SYNC_CREDENTIALS``, ``CLEAR_CREDENTIALS``
- Security: Never emit non-framed text to stdout; never echo raw ``key`` or ``ntfy_token``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import struct
import sys
from typing import Any, BinaryIO, Iterable


_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from src.local_vault import (  # noqa: E402
    VaultCodec,
    clear_vault_credentials,
    is_vault_available,
    save_vault_credentials,
)


HOST_NAME = "com.ticketreservation.keysync"
MAX_MESSAGE_BYTES = 65536

_DTK_SECRET_RE = re.compile(r"dtk_[0-9a-fA-F]+", re.IGNORECASE)
_NTFY_TOKEN_RE = re.compile(r"\btk_[A-Za-z0-9_-]+")
_BEARER_RE = re.compile(r"Bearer\s+\S+", re.IGNORECASE)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")


class FrameTooLargeError(ValueError):
    """Raised when an incoming native messaging frame exceeds the 64 KB cap."""


def _redact_error(message: str | Exception, secrets_to_scrub: Iterable[Any] = ()) -> str:
    text = str(message or "Unknown error")
    for raw in secrets_to_scrub:
        if isinstance(raw, str):
            trimmed = raw.strip()
            if len(trimmed) >= 4:
                text = text.replace(trimmed, "[REDACTED]")
    text = _DTK_SECRET_RE.sub("dtk_[REDACTED]", text)
    text = _NTFY_TOKEN_RE.sub("tk_[REDACTED]", text)
    text = _BEARER_RE.sub("Bearer [REDACTED]", text)
    text = _CONTROL_RE.sub(" ", text).strip()
    if len(text) > 240:
        text = text[:240]
    return text or "Operation failed."


def _read_exact(stream: BinaryIO, count: int) -> bytes:
    chunks: list[bytes] = []
    remaining = count
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_native_message(stream: BinaryIO) -> dict[str, Any] | None:
    """Read one length-prefixed UTF-8 JSON message; return None on clean EOF."""
    header = _read_exact(stream, 4)
    if not header:
        return None
    if len(header) != 4:
        raise ValueError("Truncated native message length header.")
    length = struct.unpack("<I", header)[0]
    if length == 0:
        raise ValueError("Empty native message frame.")
    if length > MAX_MESSAGE_BYTES:
        raise FrameTooLargeError(f"Native message exceeds {MAX_MESSAGE_BYTES} byte limit.")

    body = _read_exact(stream, length)
    if len(body) != length:
        raise ValueError("Truncated native message body.")

    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Malformed UTF-8 JSON native message.") from exc

    if not isinstance(parsed, dict):
        raise ValueError("Native message must be a JSON object.")
    return parsed


def write_native_message(stream: BinaryIO, payload: dict[str, Any]) -> None:
    """Serialize and write one length-prefixed UTF-8 JSON message."""
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(encoded) > MAX_MESSAGE_BYTES:
        fallback = json.dumps(
            {"ok": False, "error": "Response exceeds maximum allowed frame size."},
            separators=(",", ":"),
        ).encode("utf-8")
        encoded = fallback
    stream.write(struct.pack("<I", len(encoded)))
    stream.write(encoded)
    stream.flush()


def handle_message(
    msg: dict[str, Any],
    *,
    vault_path: str | Path | None = None,
    codec: VaultCodec | None = None,
) -> dict[str, Any]:
    """Dispatch a single decoded native messaging request without ever echoing secrets."""
    action = msg.get("action")
    if not isinstance(action, str) or not action.strip():
        return {"ok": False, "error": "Missing action."}
    action = action.strip()

    if action == "PING":
        return {
            "ok": True,
            "host": HOST_NAME,
            "vault_ready": is_vault_available(codec),
        }

    if action == "SYNC_CREDENTIALS":
        raw_key = msg.get("key")
        raw_token = msg.get("ntfy_token")
        scrub_list = (raw_key, raw_token)
        try:
            saved = save_vault_credentials(
                v=msg.get("v"),
                topic=msg.get("topic"),  # type: ignore[arg-type]
                key=raw_key,  # type: ignore[arg-type]
                server=msg.get("server"),
                ntfy_token=raw_token,
                path=vault_path,
                codec=codec,
            )
            return {
                "ok": True,
                "fingerprint": saved["fingerprint"],
                "synced_at_ms": saved["synced_at_ms"],
            }
        except (ValueError, OSError, RuntimeError) as exc:
            return {"ok": False, "error": _redact_error(exc, scrub_list)}
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": "Failed to persist credentials."}

    if action == "CLEAR_CREDENTIALS":
        try:
            clear_vault_credentials(path=vault_path)
            return {"ok": True}
        except (OSError, RuntimeError) as exc:
            return {"ok": False, "error": _redact_error(exc)}
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": "Failed to clear credentials."}

    return {"ok": False, "error": "Unsupported action."}


def run_host_loop(
    in_stream: BinaryIO,
    out_stream: BinaryIO,
    *,
    vault_path: str | Path | None = None,
    codec: VaultCodec | None = None,
) -> int:
    """Process length-prefixed native messaging frames until EOF or fatal framing error."""
    while True:
        try:
            msg = read_native_message(in_stream)
        except FrameTooLargeError as exc:
            write_native_message(out_stream, {"ok": False, "error": _redact_error(exc)})
            return 1
        except ValueError as exc:
            write_native_message(out_stream, {"ok": False, "error": _redact_error(exc)})
            return 1
        if msg is None:
            return 0
        response = handle_message(msg, vault_path=vault_path, codec=codec)
        write_native_message(out_stream, response)


def _configure_binary_stdio() -> None:
    if sys.platform == "win32":
        import msvcrt

        try:
            msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
            msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)
        except (OSError, ValueError):
            pass


def main() -> int:
    _configure_binary_stdio()
    return run_host_loop(sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    raise SystemExit(main())
