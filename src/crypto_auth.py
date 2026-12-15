"""Algorithm-agile PBKDF2-HMAC-SHA256 + HMAC-SHA256 envelope authentication and replay protection."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import hmac
import json
import math
import re
import secrets
import threading
import time
from typing import Any, Iterable


ENVELOPE_VERSION = 1
ALG_HMAC_SHA256 = "HMAC-SHA256"
ALG_ML_DSA_65 = "ML-DSA-65"
ALG_ML_KEM_768_AES_GCM = "ML-KEM-768+AES-256-GCM"

SUPPORTED_ALGORITHMS: tuple[str, ...] = (ALG_HMAC_SHA256,)
REGISTERED_ALGORITHMS: tuple[str, ...] = (
    ALG_HMAC_SHA256,
    ALG_ML_DSA_65,
    ALG_ML_KEM_768_AES_GCM,
)

PBKDF2_SALT = b"district-ticket-watcher-v1"
PBKDF2_ITERATIONS = 100_000
KEY_BYTES = 32
NONCE_BYTES = 16
MAX_CLOCK_SKEW_MS = 180_000
_MAX_DERIVED_KEY_CACHE_SIZE = 16
DEFAULT_MAX_NONCES = 256

_NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
_HEX_SIG_RE = re.compile(r"^[0-9a-fA-F]{64}$")

_KEY_CACHE_LOCK = threading.Lock()
_DERIVED_KEY_CACHE: OrderedDict[str, bytes] = OrderedDict()


def sha256_hex(text: str) -> str:
    """Return lowercase hex SHA-256 digest of UTF-8 encoded ``text``."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalize_for_canonical_json(value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Non-finite JSON number: {value!r}")
        if value.is_integer():
            return int(value)
        return value
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return {str(k): _normalize_for_canonical_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize_for_canonical_json(item) for item in value]
    return str(value)


def canonical_json(value: Any) -> str:
    """Serialize ``value`` deterministically across Python, JS, and Kotlin."""
    normalized = _normalize_for_canonical_json(value)
    return json.dumps(normalized, separators=(",", ":"), sort_keys=True, ensure_ascii=False, allow_nan=False)


def derive_key(secret: str) -> bytes:
    """Derive and cache a 256-bit symmetric key via PBKDF2-HMAC-SHA256."""
    clean = (secret or "").strip()
    if not clean:
        raise ValueError("Secret/PIN cannot be blank.")
    cache_key = sha256_hex(clean)
    with _KEY_CACHE_LOCK:
        cached = _DERIVED_KEY_CACHE.get(cache_key)
        if cached is not None:
            _DERIVED_KEY_CACHE.move_to_end(cache_key)
            return cached

    derived = hashlib.pbkdf2_hmac(
        "sha256",
        clean.encode("utf-8"),
        PBKDF2_SALT,
        PBKDF2_ITERATIONS,
        dklen=KEY_BYTES,
    )
    with _KEY_CACHE_LOCK:
        _DERIVED_KEY_CACHE[cache_key] = derived
        _DERIVED_KEY_CACHE.move_to_end(cache_key)
        while len(_DERIVED_KEY_CACHE) > _MAX_DERIVED_KEY_CACHE_SIZE:
            _DERIVED_KEY_CACHE.popitem(last=False)
    return derived


def clear_key_cache() -> None:
    """Clear the in-memory derived key cache."""
    with _KEY_CACHE_LOCK:
        _DERIVED_KEY_CACHE.clear()


def generate_nonce_hex() -> str:
    """Generate a cryptographically random 16-byte nonce as 32 hex chars."""
    return secrets.token_hex(NONCE_BYTES)


class CryptoProvider(ABC):
    """Abstract signing/verification provider interface for algorithm agility."""

    algorithm: str

    @abstractmethod
    def sign(self, message: bytes, secret: str) -> str:
        """Return signature hex string for ``message``."""

    @abstractmethod
    def verify(self, message: bytes, signature_hex: str, secret: str) -> bool:
        """Verify ``signature_hex`` in constant time."""


class HmacSha256Provider(CryptoProvider):
    """256-bit HMAC-SHA256 provider backed by PBKDF2-HMAC-SHA256 key derivation."""

    algorithm = ALG_HMAC_SHA256

    def sign(self, message: bytes, secret: str) -> str:
        key = derive_key(secret)
        return hmac.new(key, message, hashlib.sha256).hexdigest()

    def verify(self, message: bytes, signature_hex: str, secret: str) -> bool:
        if not isinstance(signature_hex, str) or not _HEX_SIG_RE.match(signature_hex):
            return False
        actual_bytes = bytes.fromhex(signature_hex)
        key = derive_key(secret)
        expected_bytes = hmac.new(key, message, hashlib.sha256).digest()
        return hmac.compare_digest(expected_bytes, actual_bytes)


class PqcStubProvider(CryptoProvider):
    """Explicit post-quantum algorithm stub reserved for future ML-DSA / ML-KEM rollout."""

    def __init__(self, algorithm: str) -> None:
        self.algorithm = algorithm

    def sign(self, message: bytes, secret: str) -> str:
        raise NotImplementedError(f"PQC provider not yet enabled: {self.algorithm}")

    def verify(self, message: bytes, signature_hex: str, secret: str) -> bool:
        raise NotImplementedError(f"PQC provider not yet enabled: {self.algorithm}")


PROVIDERS: dict[str, CryptoProvider] = {
    ALG_HMAC_SHA256: HmacSha256Provider(),
    ALG_ML_DSA_65: PqcStubProvider(ALG_ML_DSA_65),
    ALG_ML_KEM_768_AES_GCM: PqcStubProvider(ALG_ML_KEM_768_AES_GCM),
}


def is_pqc_stub_algorithm(alg: str) -> bool:
    return alg in {ALG_ML_DSA_65, ALG_ML_KEM_768_AES_GCM}


def get_provider(alg: str) -> CryptoProvider:
    """Return registered ``CryptoProvider`` for ``alg`` or raise ``ValueError``."""
    provider = PROVIDERS.get(alg)
    if provider is None:
        raise ValueError(f"Unsupported algorithm: {alg}")
    return provider


class NonceReplayCache:
    """Thread-safe bounded FIFO replay cache for envelope nonces."""

    def __init__(self, max_size: int = DEFAULT_MAX_NONCES) -> None:
        if max_size <= 0:
            raise ValueError("max_size must be positive")
        self._max_size = int(max_size)
        self._lock = threading.Lock()
        self._seen: OrderedDict[str, None] = OrderedDict()

    def __len__(self) -> int:
        with self._lock:
            return len(self._seen)

    def contains(self, nonce: str) -> bool:
        clean = (nonce or "").strip()
        with self._lock:
            return clean in self._seen

    def check_and_record(self, nonce: str) -> bool:
        clean = (nonce or "").strip()
        if not clean:
            return False
        with self._lock:
            if clean in self._seen:
                return False
            self._seen[clean] = None
            while len(self._seen) > self._max_size:
                self._seen.popitem(last=False)
            return True

    def seed(self, nonces: Iterable[str]) -> None:
        with self._lock:
            for raw in nonces:
                clean = str(raw or "").strip()
                if clean:
                    self._seen.pop(clean, None)
                    self._seen[clean] = None
            while len(self._seen) > self._max_size:
                self._seen.popitem(last=False)

    def snapshot(self) -> list[str]:
        with self._lock:
            return list(self._seen.keys())

    def clear(self) -> None:
        with self._lock:
            self._seen.clear()


@dataclass(frozen=True, slots=True)
class EnvelopeVerifyResult:
    """Structured result from ``verify_envelope``."""

    valid: bool
    payload: dict[str, Any] | None = None
    alg: str = ""
    ts: int = 0
    nonce: str = ""
    reason: str = ""


def sign_envelope(
    payload: dict[str, Any],
    secret: str,
    *,
    alg: str = ALG_HMAC_SHA256,
    now_ms: int | None = None,
    nonce: str | None = None,
) -> str:
    """Wrap ``payload`` in a versioned, signed JSON envelope."""
    if not isinstance(payload, dict):
        raise ValueError("Envelope payload must be a dict.")
    provider = get_provider(alg)
    ts = int(time.time() * 1000) if now_ms is None else int(now_ms)
    if ts <= 0:
        raise ValueError("Invalid envelope timestamp.")
    eff_nonce = generate_nonce_hex() if nonce is None else str(nonce).strip()
    if not _NONCE_RE.match(eff_nonce):
        raise ValueError("Invalid nonce format.")

    payload_json = canonical_json(payload)
    canonical_input = f"{ENVELOPE_VERSION}|{alg}|{ts}|{eff_nonce}|{payload_json}".encode("utf-8")
    sig = provider.sign(canonical_input, secret)
    return canonical_json(
        {
            "v": ENVELOPE_VERSION,
            "alg": alg,
            "ts": ts,
            "nonce": eff_nonce,
            "payload": payload,
            "sig": sig,
        }
    )


def verify_envelope(
    envelope_input: str | dict[str, Any],
    secret: str,
    *,
    replay_cache: NonceReplayCache | None = None,
    now_ms: int | None = None,
    max_clock_skew_ms: int = MAX_CLOCK_SKEW_MS,
) -> EnvelopeVerifyResult:
    """Verify a signed ``v1`` envelope's algorithm, timestamp, signature, and nonce."""
    clean_secret = (secret or "").strip()
    if not clean_secret:
        return EnvelopeVerifyResult(valid=False, reason="Secret/PIN is not configured")

    obj: Any = envelope_input
    if isinstance(envelope_input, str):
        trimmed = envelope_input.strip()
        if not trimmed.startswith("{"):
            return EnvelopeVerifyResult(valid=False, reason="Envelope is not JSON")
        try:
            obj = json.loads(trimmed)
        except json.JSONDecodeError:
            return EnvelopeVerifyResult(valid=False, reason="Malformed JSON envelope")

    if not isinstance(obj, dict):
        return EnvelopeVerifyResult(valid=False, reason="Invalid envelope object")

    raw_v = obj.get("v")
    if isinstance(raw_v, bool) or not isinstance(raw_v, int):
        return EnvelopeVerifyResult(valid=False, reason="Invalid envelope version")
    if raw_v != ENVELOPE_VERSION:
        return EnvelopeVerifyResult(valid=False, reason=f"Unsupported envelope version: {raw_v}")

    raw_alg = obj.get("alg")
    if not isinstance(raw_alg, str) or not raw_alg.strip():
        return EnvelopeVerifyResult(valid=False, reason="Missing algorithm")
    alg = raw_alg.strip()
    if is_pqc_stub_algorithm(alg):
        return EnvelopeVerifyResult(valid=False, alg=alg, reason=f"PQC provider not yet enabled: {alg}")
    try:
        provider = get_provider(alg)
    except ValueError:
        return EnvelopeVerifyResult(valid=False, alg=alg, reason=f"Unsupported algorithm: {alg}")

    raw_ts = obj.get("ts")
    if isinstance(raw_ts, bool) or not isinstance(raw_ts, int) or raw_ts <= 0:
        return EnvelopeVerifyResult(valid=False, alg=alg, reason="Invalid envelope timestamp")
    eff_now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    if abs(eff_now - raw_ts) > max_clock_skew_ms:
        return EnvelopeVerifyResult(
            valid=False,
            alg=alg,
            ts=raw_ts,
            reason="Envelope timestamp outside clock skew window",
        )

    raw_nonce = obj.get("nonce")
    if not isinstance(raw_nonce, str) or not _NONCE_RE.match(raw_nonce.strip()):
        return EnvelopeVerifyResult(valid=False, alg=alg, ts=raw_ts, reason="Invalid envelope nonce")
    nonce = raw_nonce.strip()

    payload_obj = obj.get("payload")
    if not isinstance(payload_obj, dict):
        return EnvelopeVerifyResult(
            valid=False,
            alg=alg,
            ts=raw_ts,
            nonce=nonce,
            reason="Missing envelope payload object",
        )

    raw_sig = obj.get("sig")
    if not isinstance(raw_sig, str) or not _HEX_SIG_RE.match(raw_sig.strip()):
        return EnvelopeVerifyResult(
            valid=False,
            alg=alg,
            ts=raw_ts,
            nonce=nonce,
            reason="Invalid signature format",
        )
    sig = raw_sig.strip()

    payload_json = canonical_json(payload_obj)
    canonical_input = f"{ENVELOPE_VERSION}|{alg}|{raw_ts}|{nonce}|{payload_json}".encode("utf-8")
    try:
        sig_ok = provider.verify(canonical_input, sig, clean_secret)
    except NotImplementedError as exc:
        return EnvelopeVerifyResult(valid=False, alg=alg, ts=raw_ts, nonce=nonce, reason=str(exc))

    if not sig_ok:
        return EnvelopeVerifyResult(
            valid=False,
            alg=alg,
            ts=raw_ts,
            nonce=nonce,
            reason="Invalid cryptographic signature",
        )

    if replay_cache is not None and not replay_cache.check_and_record(nonce):
        return EnvelopeVerifyResult(
            valid=False,
            alg=alg,
            ts=raw_ts,
            nonce=nonce,
            reason="Replay detected: duplicate nonce",
        )

    return EnvelopeVerifyResult(
        valid=True,
        payload=payload_obj,
        alg=alg,
        ts=raw_ts,
        nonce=nonce,
        reason="OK",
    )
