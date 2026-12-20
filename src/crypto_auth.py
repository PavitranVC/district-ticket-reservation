"""Algorithm-agile 256-bit Master Key + AES-256-GCM + HMAC-SHA256 E2E envelope crypto & replay protection."""

from __future__ import annotations

from abc import ABC, abstractmethod
import base64
import binascii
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
from urllib.parse import urlparse

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


ENVELOPE_VERSION_V1 = 1
ENVELOPE_VERSION_V2 = 2
ENVELOPE_VERSION = ENVELOPE_VERSION_V2

ALG_HMAC_SHA256 = "HMAC-SHA256"
ALG_AES_GCM_HMAC_SHA256 = "AES-256-GCM+HMAC-SHA256"
ALG_ML_DSA_65 = "ML-DSA-65"
ALG_ML_KEM_768_AES_GCM = "ML-KEM-768+AES-256-GCM"

SUPPORTED_ALGORITHMS: tuple[str, ...] = (ALG_AES_GCM_HMAC_SHA256, ALG_HMAC_SHA256)
ALLOWED_VERIFY_ALGORITHMS: frozenset[str] = frozenset({ALG_AES_GCM_HMAC_SHA256, ALG_HMAC_SHA256})
REGISTERED_ALGORITHMS: tuple[str, ...] = (
    ALG_AES_GCM_HMAC_SHA256,
    ALG_HMAC_SHA256,
    ALG_ML_DSA_65,
    ALG_ML_KEM_768_AES_GCM,
)

KEY_PREFIX = "dtk_"
PBKDF2_SALT = b"district-ticket-watcher-v1"
PBKDF2_ITERATIONS = 100_000
KEY_BYTES = 32
NONCE_BYTES = 16
IV_BYTES = 12
GCM_TAG_BYTES = 16
MAX_CLOCK_SKEW_MS = 180_000
_MAX_DERIVED_KEY_CACHE_SIZE = 16
DEFAULT_MAX_NONCES = 256

_MASTER_KEY_RE = re.compile(r"^dtk_([0-9a-fA-F]{64})$", re.IGNORECASE)
_NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
_IV_HEX_RE = re.compile(r"^[0-9a-fA-F]{24}$")
_HEX_SIG_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_CTX_HEX_RE = re.compile(r"^[0-9a-fA-F]{16}$")

_KEY_CACHE_LOCK = threading.Lock()
_DERIVED_KEY_CACHE: OrderedDict[str, bytes] = OrderedDict()
_SUBKEY_V2_CACHE: OrderedDict[str, tuple[bytes, bytes, AESGCM]] = OrderedDict()


def is_strict_https_url(url: str | None) -> bool:
    """Return True only if ``url`` uses https:// with a valid non-empty host and no userinfo."""
    clean = (url or "").strip()
    if not clean or any(ch.isspace() for ch in clean) or "\\" in clean:
        return False
    try:
        parsed = urlparse(clean)
        port = parsed.port
    except ValueError:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    return (
        parsed.scheme.lower() == "https"
        and bool(parsed.hostname)
        and parsed.username is None
        and parsed.password is None
        and "@" not in (parsed.netloc or "")
    )


def sha256_hex(text: str) -> str:
    """Return lowercase hex SHA-256 digest of UTF-8 encoded ``text``."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_context_tag(topic: str | None = None, channel: str | None = None) -> str | None:
    """Return a 16-hex-char SHA-256 context binding tag for ``(topic, channel)``, or None when omitted."""
    clean_topic = (topic or "").strip()
    clean_channel = (channel or "").strip()
    if not clean_topic and not clean_channel:
        return None
    return sha256_hex(f"ctx-v2|{clean_topic}|{clean_channel}")[:16]


def generate_auth_key() -> str:
    """Generate a fresh 256-bit master authentication key in ``dtk_<64-hex>`` format."""
    return f"{KEY_PREFIX}{secrets.token_hex(KEY_BYTES)}"


def is_master_key_format(secret: str | None) -> bool:
    """Return True if ``secret`` matches ``dtk_<64-hex>``."""
    return _MASTER_KEY_RE.match((secret or "").strip()) is not None


def normalize_auth_key(secret: str | None) -> str:
    """Normalize ``dtk_<64-hex>`` keys to lowercase hex while trimming arbitrary secrets."""
    clean = (secret or "").strip()
    match = _MASTER_KEY_RE.match(clean)
    if match:
        return f"{KEY_PREFIX}{match.group(1).lower()}"
    return clean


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
    """Resolve a 256-bit master key from ``dtk_<64-hex>`` or legacy PBKDF2-HMAC-SHA256."""
    clean = normalize_auth_key(secret)
    if not clean:
        raise ValueError("Auth key / secret cannot be blank.")

    match = _MASTER_KEY_RE.match(clean)
    if match:
        return bytes.fromhex(match.group(1))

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


def _derive_subkeys_v2_bundle(secret: str) -> tuple[bytes, bytes, AESGCM]:
    master_key = derive_key(secret)
    cache_key = hashlib.sha256(master_key).hexdigest()
    with _KEY_CACHE_LOCK:
        cached = _SUBKEY_V2_CACHE.get(cache_key)
        if cached is not None:
            _SUBKEY_V2_CACHE.move_to_end(cache_key)
            return cached
    enc_key = hmac.new(master_key, b"enc-v2", hashlib.sha256).digest()
    mac_key = hmac.new(master_key, b"mac-v2", hashlib.sha256).digest()
    bundle = (enc_key, mac_key, AESGCM(enc_key))
    with _KEY_CACHE_LOCK:
        _SUBKEY_V2_CACHE[cache_key] = bundle
        _SUBKEY_V2_CACHE.move_to_end(cache_key)
        while len(_SUBKEY_V2_CACHE) > _MAX_DERIVED_KEY_CACHE_SIZE:
            _SUBKEY_V2_CACHE.popitem(last=False)
    return bundle


def derive_subkeys_v2(secret: str) -> tuple[bytes, bytes]:
    """Derive independent 256-bit ``(enc_key, mac_key)`` via domain-separated HMAC-SHA256."""
    enc_key, mac_key, _ = _derive_subkeys_v2_bundle(secret)
    return enc_key, mac_key


def key_fingerprint(secret: str | None, *, sha_prefix_len: int = 8) -> dict[str, str]:
    """Return masked key metadata (never exposing the full secret)."""
    clean = normalize_auth_key(secret)
    if not clean:
        return {
            "last4": "",
            "sha256_prefix": "",
            "masked": "",
            "display": "Not paired",
        }
    master_key = derive_key(clean)
    sha_prefix = hashlib.sha256(master_key).hexdigest()[: max(4, int(sha_prefix_len))]
    last4 = clean[-4:] if len(clean) >= 4 else clean
    masked = f"••••{last4}"
    return {
        "last4": last4,
        "sha256_prefix": sha_prefix,
        "masked": masked,
        "display": f"Paired Key: {masked} (SHA-256: {sha_prefix})",
    }


def parse_pairing_payload(raw_text: str) -> dict[str, Any]:
    """Parse a pairing JSON payload ``{"v":2,"topic":"...","key":"dtk_..."}`` or bare ``dtk_`` key."""
    clean = (raw_text or "").strip()
    if not clean:
        raise ValueError("Pairing payload cannot be empty.")

    if _MASTER_KEY_RE.match(clean):
        return {
            "v": ENVELOPE_VERSION_V2,
            "topic": None,
            "key": normalize_auth_key(clean),
            "server": None,
            "ntfy_token": None,
        }

    if not clean.startswith("{"):
        raise ValueError("Expected pairing JSON object or dtk_<64-hex> key.")

    try:
        obj = json.loads(clean)
    except json.JSONDecodeError as exc:
        raise ValueError("Malformed pairing JSON.") from exc

    if not isinstance(obj, dict):
        raise ValueError("Pairing payload must be a JSON object.")

    raw_key = obj.get("key") or obj.get("auth_key") or obj.get("remote_pin") or ""
    if not isinstance(raw_key, str) or not raw_key.strip():
        raise ValueError("Pairing JSON is missing 'key'.")
    key = normalize_auth_key(raw_key)
    if not _MASTER_KEY_RE.match(key):
        raise ValueError("Pairing JSON 'key' must be a valid dtk_<64-hex> 256-bit key.")

    raw_topic = obj.get("topic") or obj.get("ntfy_topic") or obj.get("ntfyTopic")
    topic = str(raw_topic).strip() if isinstance(raw_topic, str) and raw_topic.strip() else None

    raw_server = obj.get("server") or obj.get("ntfy_server") or obj.get("ntfyServer")
    server = str(raw_server).strip().rstrip("/") if isinstance(raw_server, str) and raw_server.strip() else None
    if server is not None and not is_strict_https_url(server):
        raise ValueError("Pairing JSON 'server' must use https://.")

    raw_token = obj.get("ntfy_token") or obj.get("ntfyToken")
    ntfy_token: str | None = None
    if raw_token is not None:
        if not isinstance(raw_token, str):
            raise ValueError("Pairing JSON 'ntfy_token' must be a string.")
        stripped_tok = raw_token.strip()
        if stripped_tok:
            if any(ch.isspace() for ch in stripped_tok):
                raise ValueError("Pairing JSON 'ntfy_token' cannot contain whitespace.")
            ntfy_token = stripped_tok

    raw_v = obj.get("v", ENVELOPE_VERSION_V2)
    if isinstance(raw_v, bool) or not isinstance(raw_v, int) or raw_v not in (1, 2):
        raise ValueError(f"Unsupported pairing version: {raw_v!r}")

    return {"v": raw_v, "topic": topic, "key": key, "server": server, "ntfy_token": ntfy_token}


def clear_key_cache() -> None:
    """Clear the in-memory derived key and v2 subkey/AESGCM caches."""
    with _KEY_CACHE_LOCK:
        _DERIVED_KEY_CACHE.clear()
        _SUBKEY_V2_CACHE.clear()


def generate_nonce_hex() -> str:
    """Generate a cryptographically random 16-byte nonce as 32 hex chars."""
    return secrets.token_hex(NONCE_BYTES)


def generate_iv_hex() -> str:
    """Generate a cryptographically random 12-byte AES-GCM IV as 24 hex chars."""
    return secrets.token_hex(IV_BYTES)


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
    """v1 HMAC-SHA256 provider backed by master key or PBKDF2-HMAC-SHA256 key derivation."""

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


class Aes256GcmHmacSha256Provider(CryptoProvider):
    """v2 Encrypt-then-MAC AEAD provider (AES-256-GCM + domain-separated HMAC-SHA256)."""

    algorithm = ALG_AES_GCM_HMAC_SHA256

    def sign(self, message: bytes, secret: str) -> str:
        _, mac_key, _ = _derive_subkeys_v2_bundle(secret)
        return hmac.new(mac_key, message, hashlib.sha256).hexdigest()

    def verify(self, message: bytes, signature_hex: str, secret: str) -> bool:
        if not isinstance(signature_hex, str) or not _HEX_SIG_RE.match(signature_hex):
            return False
        actual_bytes = bytes.fromhex(signature_hex)
        _, mac_key, _ = _derive_subkeys_v2_bundle(secret)
        expected_bytes = hmac.new(mac_key, message, hashlib.sha256).digest()
        return hmac.compare_digest(expected_bytes, actual_bytes)

    def encrypt_payload(self, plaintext: bytes, secret: str, iv_bytes: bytes, aad: bytes) -> str:
        _, _, aead = _derive_subkeys_v2_bundle(secret)
        ct_bytes = aead.encrypt(iv_bytes, plaintext, aad)
        return base64.b64encode(ct_bytes).decode("ascii")

    def decrypt_payload(self, ct_b64: str, secret: str, iv_bytes: bytes, aad: bytes) -> bytes:
        _, _, aead = _derive_subkeys_v2_bundle(secret)
        ct_bytes = base64.b64decode(ct_b64, validate=True)
        if len(ct_bytes) < GCM_TAG_BYTES:
            raise ValueError("Ciphertext shorter than GCM tag")
        return aead.decrypt(iv_bytes, ct_bytes, aad)


class PqcStubProvider(CryptoProvider):
    """Explicit post-quantum algorithm stub reserved for future ML-DSA / ML-KEM rollout."""

    def __init__(self, algorithm: str) -> None:
        self.algorithm = algorithm

    def sign(self, message: bytes, secret: str) -> str:
        raise NotImplementedError(f"PQC provider not yet enabled: {self.algorithm}")

    def verify(self, message: bytes, signature_hex: str, secret: str) -> bool:
        raise NotImplementedError(f"PQC provider not yet enabled: {self.algorithm}")


PROVIDERS: dict[str, CryptoProvider] = {
    ALG_AES_GCM_HMAC_SHA256: Aes256GcmHmacSha256Provider(),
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
    version: int = 0
    ctx: str = ""


def sign_envelope(
    payload: dict[str, Any],
    secret: str,
    *,
    alg: str | None = None,
    now_ms: int | None = None,
    nonce: str | None = None,
    iv: str | None = None,
    version: int | None = None,
    topic: str | None = None,
    channel: str | None = None,
) -> str:
    """Wrap ``payload`` in an encrypted & authenticated v2 (or legacy v1) JSON envelope."""
    if not isinstance(payload, dict):
        raise ValueError("Envelope payload must be a dict.")

    eff_alg = alg
    if eff_alg is None:
        eff_alg = ALG_HMAC_SHA256 if version == ENVELOPE_VERSION_V1 else ALG_AES_GCM_HMAC_SHA256
    eff_version = version
    if eff_version is None:
        eff_version = ENVELOPE_VERSION_V1 if eff_alg == ALG_HMAC_SHA256 else ENVELOPE_VERSION_V2

    provider = get_provider(eff_alg)
    ts = int(time.time() * 1000) if now_ms is None else int(now_ms)
    if ts <= 0:
        raise ValueError("Invalid envelope timestamp.")
    eff_nonce = generate_nonce_hex() if nonce is None else str(nonce).strip()
    if not _NONCE_RE.match(eff_nonce):
        raise ValueError("Invalid nonce format.")
    ctx_tag = compute_context_tag(topic, channel)

    if is_pqc_stub_algorithm(eff_alg):
        # Delegates to stub so callers receive the standard NotImplementedError
        provider.sign(b"", secret)

    if eff_version == ENVELOPE_VERSION_V1:
        if eff_alg != ALG_HMAC_SHA256:
            raise ValueError(f"Algorithm {eff_alg} is incompatible with v1 envelope.")
        payload_json = canonical_json(payload)
        canonical_input = (
            f"{ENVELOPE_VERSION_V1}|{eff_alg}|{ts}|{eff_nonce}|{ctx_tag}|{payload_json}"
            if ctx_tag
            else f"{ENVELOPE_VERSION_V1}|{eff_alg}|{ts}|{eff_nonce}|{payload_json}"
        ).encode("utf-8")
        sig = provider.sign(canonical_input, secret)
        env_v1: dict[str, Any] = {
            "v": ENVELOPE_VERSION_V1,
            "alg": eff_alg,
            "ts": ts,
            "nonce": eff_nonce,
            "payload": payload,
            "sig": sig,
        }
        if ctx_tag is not None:
            env_v1["ctx"] = ctx_tag
        return canonical_json(env_v1)

    if eff_version != ENVELOPE_VERSION_V2 or eff_alg != ALG_AES_GCM_HMAC_SHA256:
        raise ValueError(f"Unsupported envelope version/algorithm combination: v={eff_version}, alg={eff_alg}")

    assert isinstance(provider, Aes256GcmHmacSha256Provider)
    eff_iv = generate_iv_hex() if iv is None else str(iv).strip().lower()
    if not _IV_HEX_RE.match(eff_iv):
        raise ValueError("Invalid AES-GCM IV format (expected 24 hex chars).")

    payload_json = canonical_json(payload)
    aad = (
        f"{ENVELOPE_VERSION_V2}|{eff_alg}|{ts}|{eff_nonce}|{ctx_tag}"
        if ctx_tag
        else f"{ENVELOPE_VERSION_V2}|{eff_alg}|{ts}|{eff_nonce}"
    ).encode("utf-8")
    ct_b64 = provider.encrypt_payload(payload_json.encode("utf-8"), secret, bytes.fromhex(eff_iv), aad)
    mac_input = (
        f"{ENVELOPE_VERSION_V2}|{eff_alg}|{ts}|{eff_nonce}|{eff_iv}|{ct_b64}|{ctx_tag}"
        if ctx_tag
        else f"{ENVELOPE_VERSION_V2}|{eff_alg}|{ts}|{eff_nonce}|{eff_iv}|{ct_b64}"
    ).encode("utf-8")
    sig = provider.sign(mac_input, secret)

    env_v2: dict[str, Any] = {
        "v": ENVELOPE_VERSION_V2,
        "alg": eff_alg,
        "ts": ts,
        "nonce": eff_nonce,
        "iv": eff_iv,
        "ct": ct_b64,
        "sig": sig,
    }
    if ctx_tag is not None:
        env_v2["ctx"] = ctx_tag
    return canonical_json(env_v2)


def verify_envelope(
    envelope_input: str | dict[str, Any],
    secret: str,
    *,
    replay_cache: NonceReplayCache | None = None,
    now_ms: int | None = None,
    max_clock_skew_ms: int = MAX_CLOCK_SKEW_MS,
    strict_v2_only: bool | None = None,
    reject_legacy_v1: bool | None = None,
    expected_topic: str | None = None,
    expected_channel: str | None = None,
    require_context_binding: bool = False,
) -> EnvelopeVerifyResult:
    """Verify & decrypt a ``v2`` (or legacy ``v1``) envelope's auth, timestamp, context binding, and replay nonce."""
    clean_secret = normalize_auth_key(secret)
    if not clean_secret:
        return EnvelopeVerifyResult(valid=False, reason="Auth key is not configured")

    if reject_legacy_v1 is not None:
        effective_strict_v2 = bool(reject_legacy_v1)
    elif strict_v2_only is not None:
        effective_strict_v2 = bool(strict_v2_only)
    else:
        effective_strict_v2 = is_master_key_format(clean_secret)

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
    if raw_v not in (ENVELOPE_VERSION_V1, ENVELOPE_VERSION_V2):
        return EnvelopeVerifyResult(valid=False, reason=f"Unsupported envelope version: {raw_v}")
    if effective_strict_v2 and raw_v != ENVELOPE_VERSION_V2:
        return EnvelopeVerifyResult(
            valid=False,
            version=raw_v,
            reason="Legacy v1 unencrypted envelope rejected (strict v2-only mode active)",
        )

    raw_alg = obj.get("alg")
    if not isinstance(raw_alg, str) or not raw_alg.strip():
        return EnvelopeVerifyResult(valid=False, reason="Missing algorithm", version=raw_v)
    alg = raw_alg.strip()
    if alg.lower() == "none":
        return EnvelopeVerifyResult(valid=False, alg=alg, version=raw_v, reason="Algorithm 'none' is forbidden")
    if is_pqc_stub_algorithm(alg):
        return EnvelopeVerifyResult(
            valid=False, alg=alg, version=raw_v, reason=f"PQC provider not yet enabled: {alg}"
        )
    if alg not in ALLOWED_VERIFY_ALGORITHMS:
        return EnvelopeVerifyResult(valid=False, alg=alg, version=raw_v, reason=f"Unsupported algorithm: {alg}")
    provider = get_provider(alg)

    if raw_v == ENVELOPE_VERSION_V2 and alg != ALG_AES_GCM_HMAC_SHA256:
        return EnvelopeVerifyResult(
            valid=False, alg=alg, version=raw_v, reason=f"Algorithm {alg} requires v1 envelope"
        )
    if raw_v == ENVELOPE_VERSION_V1 and alg != ALG_HMAC_SHA256:
        return EnvelopeVerifyResult(
            valid=False, alg=alg, version=raw_v, reason=f"Algorithm {alg} requires v2 envelope"
        )

    raw_ctx = obj.get("ctx")
    ctx_tag: str | None = None
    if raw_ctx is not None:
        if not isinstance(raw_ctx, str) or not _CTX_HEX_RE.match(raw_ctx.strip()):
            return EnvelopeVerifyResult(valid=False, alg=alg, version=raw_v, reason="Invalid envelope context tag")
        ctx_tag = raw_ctx.strip().lower()

    expected_ctx = compute_context_tag(expected_topic, expected_channel)
    if expected_ctx is not None:
        if ctx_tag is None:
            if require_context_binding:
                return EnvelopeVerifyResult(
                    valid=False, alg=alg, version=raw_v, reason="Missing required envelope context binding"
                )
        elif not hmac.compare_digest(ctx_tag, expected_ctx):
            return EnvelopeVerifyResult(
                valid=False,
                alg=alg,
                version=raw_v,
                ctx=ctx_tag,
                reason="Envelope context binding mismatch (topic/channel)",
            )
    elif require_context_binding and ctx_tag is None:
        return EnvelopeVerifyResult(
            valid=False, alg=alg, version=raw_v, reason="Missing required envelope context binding"
        )

    raw_ts = obj.get("ts")
    if isinstance(raw_ts, bool) or not isinstance(raw_ts, int) or raw_ts <= 0:
        return EnvelopeVerifyResult(valid=False, alg=alg, version=raw_v, reason="Invalid envelope timestamp")
    eff_now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    if max_clock_skew_ms < 0 or abs(eff_now - raw_ts) > max_clock_skew_ms:
        return EnvelopeVerifyResult(
            valid=False,
            alg=alg,
            ts=raw_ts,
            version=raw_v,
            reason="Envelope timestamp outside clock skew window",
        )

    raw_nonce = obj.get("nonce")
    if not isinstance(raw_nonce, str) or not _NONCE_RE.match(raw_nonce.strip()):
        return EnvelopeVerifyResult(
            valid=False, alg=alg, ts=raw_ts, version=raw_v, reason="Invalid envelope nonce"
        )
    nonce = raw_nonce.strip()

    raw_sig = obj.get("sig")
    if not isinstance(raw_sig, str) or not _HEX_SIG_RE.match(raw_sig.strip()):
        return EnvelopeVerifyResult(
            valid=False,
            alg=alg,
            ts=raw_ts,
            nonce=nonce,
            version=raw_v,
            reason="Invalid signature format",
        )
    sig = raw_sig.strip()

    if raw_v == ENVELOPE_VERSION_V1:
        payload_obj = obj.get("payload")
        if not isinstance(payload_obj, dict):
            return EnvelopeVerifyResult(
                valid=False,
                alg=alg,
                ts=raw_ts,
                nonce=nonce,
                version=raw_v,
                reason="Missing envelope payload object",
            )
        payload_json = canonical_json(payload_obj)
        canonical_input = (
            f"{ENVELOPE_VERSION_V1}|{alg}|{raw_ts}|{nonce}|{ctx_tag}|{payload_json}"
            if ctx_tag
            else f"{ENVELOPE_VERSION_V1}|{alg}|{raw_ts}|{nonce}|{payload_json}"
        ).encode("utf-8")
        try:
            sig_ok = provider.verify(canonical_input, sig, clean_secret)
        except NotImplementedError as exc:
            return EnvelopeVerifyResult(
                valid=False, alg=alg, ts=raw_ts, nonce=nonce, version=raw_v, reason=str(exc)
            )
        if not sig_ok:
            return EnvelopeVerifyResult(
                valid=False,
                alg=alg,
                ts=raw_ts,
                nonce=nonce,
                version=raw_v,
                reason="Invalid cryptographic signature",
            )
    else:
        assert isinstance(provider, Aes256GcmHmacSha256Provider)
        raw_iv = obj.get("iv")
        if not isinstance(raw_iv, str) or not _IV_HEX_RE.match(raw_iv.strip()):
            return EnvelopeVerifyResult(
                valid=False, alg=alg, ts=raw_ts, nonce=nonce, version=raw_v, reason="Invalid AES-GCM IV"
            )
        iv = raw_iv.strip()

        raw_ct = obj.get("ct")
        if not isinstance(raw_ct, str) or not raw_ct.strip():
            return EnvelopeVerifyResult(
                valid=False, alg=alg, ts=raw_ts, nonce=nonce, version=raw_v, reason="Missing ciphertext"
            )
        ct_b64 = raw_ct.strip()

        mac_input = (
            f"{ENVELOPE_VERSION_V2}|{alg}|{raw_ts}|{nonce}|{iv}|{ct_b64}|{ctx_tag}"
            if ctx_tag
            else f"{ENVELOPE_VERSION_V2}|{alg}|{raw_ts}|{nonce}|{iv}|{ct_b64}"
        ).encode("utf-8")
        if not provider.verify(mac_input, sig, clean_secret):
            return EnvelopeVerifyResult(
                valid=False,
                alg=alg,
                ts=raw_ts,
                nonce=nonce,
                version=raw_v,
                reason="Invalid cryptographic signature",
            )

        aad = (
            f"{ENVELOPE_VERSION_V2}|{alg}|{raw_ts}|{nonce}|{ctx_tag}"
            if ctx_tag
            else f"{ENVELOPE_VERSION_V2}|{alg}|{raw_ts}|{nonce}"
        ).encode("utf-8")
        try:
            plaintext_bytes = provider.decrypt_payload(ct_b64, clean_secret, bytes.fromhex(iv), aad)
            decrypted_obj = json.loads(plaintext_bytes.decode("utf-8"))
        except (InvalidTag, ValueError, binascii.Error, UnicodeDecodeError, json.JSONDecodeError):
            return EnvelopeVerifyResult(
                valid=False,
                alg=alg,
                ts=raw_ts,
                nonce=nonce,
                version=raw_v,
                reason="AES-GCM decryption failed",
            )

        if not isinstance(decrypted_obj, dict):
            return EnvelopeVerifyResult(
                valid=False,
                alg=alg,
                ts=raw_ts,
                nonce=nonce,
                version=raw_v,
                reason="Decrypted payload is not a JSON object",
            )
        payload_obj = decrypted_obj

    if replay_cache is not None and not replay_cache.check_and_record(nonce):
        return EnvelopeVerifyResult(
            valid=False,
            alg=alg,
            ts=raw_ts,
            nonce=nonce,
            version=raw_v,
            reason="Replay detected: duplicate nonce",
        )

    return EnvelopeVerifyResult(
        valid=True,
        payload=payload_obj,
        alg=alg,
        ts=raw_ts,
        nonce=nonce,
        version=raw_v,
        ctx=ctx_tag or "",
        reason="OK",
    )
