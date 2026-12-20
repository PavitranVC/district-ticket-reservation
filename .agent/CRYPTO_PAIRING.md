# .agent/CRYPTO_PAIRING.md — E2E Crypto & Key Pairing Spec

## Master Key & Subkey Derivation
- Master Key format: `dtk_<64-hex>` (256-bit CSPRNG). Legacy short secrets fallback to `PBKDF2-HMAC-SHA256` (`salt="district-ticket-watcher-v1"`, `100_000` iterations, cached in memory).
- Subkeys (domain-separated `HMAC-SHA256`):
  - `encKey = HMAC-SHA256(masterKey, "enc-v2")`
  - `macKey = HMAC-SHA256(masterKey, "mac-v2")`

## Wire Envelope (`v: 2`, `alg: "AES-256-GCM+HMAC-SHA256"`)
```json
{
  "v": 2,
  "alg": "AES-256-GCM+HMAC-SHA256",
  "ts": 1797300000000,
  "nonce": "<16-byte-hex>",
  "iv": "<12-byte-hex>",
  "ct": "<base64-aes-256-gcm-ciphertext+tag>",
  "sig": "<64-hex-hmac-sha256>"
}
```
- **AAD:** `2|<alg>|<ts>|<nonce>` (or with `|<ctx>` when context-bound).
- **MAC Input:** `2|<alg>|<ts>|<nonce>|<iv>|<ct>` (or with `|<ctx>`).
- **Context Binding (`ctx`):** Hashed tag for `"ntfy-alert"` vs `"remote-cmd"` prevents cross-channel replay.
- **Replay Protection:** `|now - ts| <= 180_000 ms` (16m allowed for Doze `?poll=1` fallback); bounded FIFO `NonceReplayCache` checked **after** MAC + GCM verification.
- **Strict Mode:** `strictV2Only = true` when paired with `dtk_` key (rejects `v1` unencrypted envelopes and `"none"` / unlisted `alg`).
- **PQC Agility:** `PROVIDERS` registry includes `"ML-DSA-65"` and `"ML-KEM-768+AES-256-GCM"` stubs for future drop-in replacement.

## Pairing & At-Rest Storage
- **ntfy Headers:** Generic only (`Title: "Encrypted Ticket Alert"` / `"Encrypted Remote Command"`, `Tags: "lock"`, no `Click` header); all metadata/URLs live inside `ct`. Custom `ntfy_server` instances enforce strict `https://` (default `https://ntfy.sh`) and send optional `ntfy_token` only via `Authorization: Bearer <token>` (never in URLs or plaintext logs).
- **Android Keystore (`KeystoreHelper.kt`):** Hardware-backed `AES-256-GCM` (`KeyGenParameterSpec`) wraps `auth_key` (and `ntfy_token` when paired) in `SharedPreferences`; `FLAG_SECURE` active on pairing dialogs.
- **Out-of-Band Transfer:**
  - `firefox-extension/lib/qrcode.js`: Pure-JS local QR (`{"v":2,"topic":"...","key":"dtk_...","server":"https://...","ntfy_token":"..."}` — `server` and `ntfy_token` omitted when default/unset), auto-wipes canvas & memory in 30s.
  - `pair_phone.py`: USB ADB provisioning via `AdbPairingReceiver` (debug-only) / `run-as` `shared_prefs` merge (propagates `topic`, `key`, custom `ntfy_server`, and optional `ntfy_token` for cross-platform Bearer auth parity).
- **UI Invariant:** Display only fingerprint `••••<last4> (SHA-256: <8-hex>)` post-pairing.
