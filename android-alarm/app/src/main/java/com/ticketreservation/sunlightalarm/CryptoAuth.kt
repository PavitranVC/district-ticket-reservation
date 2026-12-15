package com.ticketreservation.sunlightalarm

import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject
import java.nio.charset.StandardCharsets
import java.security.MessageDigest
import java.security.SecureRandom
import javax.crypto.Mac
import javax.crypto.SecretKeyFactory
import javax.crypto.spec.PBEKeySpec
import javax.crypto.spec.SecretKeySpec
import kotlin.math.abs
import kotlin.math.floor

interface CryptoProvider {
    val algorithm: String
    fun sign(message: ByteArray, secret: String): String
    fun verify(message: ByteArray, signatureHex: String, secret: String): Boolean
}

/**
 * Thread-safe bounded FIFO replay cache for envelope nonces.
 */
class NonceReplayCache(
    private val maxSize: Int = DEFAULT_MAX_NONCES
) {
    companion object {
        const val DEFAULT_MAX_NONCES = 256
    }

    private val seen = LinkedHashSet<String>()

    init {
        require(maxSize > 0) { "maxSize must be positive" }
    }

    @Synchronized
    fun contains(nonce: String): Boolean = seen.contains(nonce.trim())

    /**
     * Returns true and records [nonce] if it has not been seen before; returns false on replay.
     */
    @Synchronized
    fun checkAndRecord(nonce: String): Boolean {
        val clean = nonce.trim()
        if (clean.isEmpty() || seen.contains(clean)) {
            return false
        }
        seen.add(clean)
        while (seen.size > maxSize) {
            val oldest = seen.first()
            seen.remove(oldest)
        }
        return true
    }

    @Synchronized
    fun seed(nonces: Iterable<String>) {
        for (raw in nonces) {
            val clean = raw.trim()
            if (clean.isNotEmpty()) {
                seen.remove(clean)
                seen.add(clean)
            }
        }
        while (seen.size > maxSize) {
            val oldest = seen.first()
            seen.remove(oldest)
        }
    }

    @Synchronized
    fun snapshot(): List<String> = seen.toList()

    @Synchronized
    fun clear() {
        seen.clear()
    }
}

data class EnvelopeVerifyResult(
    val valid: Boolean,
    val payload: JSONObject? = null,
    val alg: String = "",
    val ts: Long = 0L,
    val nonce: String = "",
    val reason: String = ""
)

/**
 * Algorithm-agile PBKDF2-HMAC-SHA256 + HMAC-SHA256 envelope signing & verification
 * with replay protection and PQC-ready provider dispatch.
 */
object CryptoAuth {
    const val ENVELOPE_VERSION = 1
    const val ALG_HMAC_SHA256 = "HMAC-SHA256"
    const val ALG_ML_DSA_65 = "ML-DSA-65"
    const val ALG_ML_KEM_768_AES_GCM = "ML-KEM-768+AES-256-GCM"

    const val PBKDF2_SALT = "district-ticket-watcher-v1"
    const val PBKDF2_ITERATIONS = 100_000
    const val KEY_BITS = 256
    const val NONCE_BYTES = 16
    const val MAX_CLOCK_SKEW_MS = 180_000L

    private const val MAX_DERIVED_KEY_CACHE_SIZE = 16

    val SUPPORTED_ALGORITHMS: Set<String> = linkedSetOf(ALG_HMAC_SHA256)
    val REGISTERED_ALGORITHMS: Set<String> = linkedSetOf(
        ALG_HMAC_SHA256,
        ALG_ML_DSA_65,
        ALG_ML_KEM_768_AES_GCM
    )

    private val NONCE_REGEX = Regex("^[A-Za-z0-9_-]{16,128}$")
    private val HEX_SIG_REGEX = Regex("^[0-9a-fA-F]{64}$")
    private val PBKDF2_SALT_BYTES = PBKDF2_SALT.toByteArray(StandardCharsets.UTF_8)
    private val secureRandom = SecureRandom()

    private val keyCacheLock = Any()
    private val derivedKeyCache = object : LinkedHashMap<String, ByteArray>(MAX_DERIVED_KEY_CACHE_SIZE, 0.75f, true) {
        override fun removeEldestEntry(eldest: MutableMap.MutableEntry<String, ByteArray>?): Boolean =
            size > MAX_DERIVED_KEY_CACHE_SIZE
    }

    private class HmacSha256Provider : CryptoProvider {
        override val algorithm: String = ALG_HMAC_SHA256

        override fun sign(message: ByteArray, secret: String): String {
            val keyBytes = deriveKeyBytes(secret)
            val mac = Mac.getInstance("HmacSHA256")
            mac.init(SecretKeySpec(keyBytes, "HmacSHA256"))
            return bytesToHex(mac.doFinal(message))
        }

        override fun verify(message: ByteArray, signatureHex: String, secret: String): Boolean {
            if (!HEX_SIG_REGEX.matches(signatureHex)) {
                return false
            }
            val actualBytes = hexToBytes(signatureHex) ?: return false
            val keyBytes = deriveKeyBytes(secret)
            val mac = Mac.getInstance("HmacSHA256")
            mac.init(SecretKeySpec(keyBytes, "HmacSHA256"))
            val expectedBytes = mac.doFinal(message)
            return MessageDigest.isEqual(expectedBytes, actualBytes)
        }
    }

    private class PqcStubProvider(override val algorithm: String) : CryptoProvider {
        override fun sign(message: ByteArray, secret: String): String {
            throw UnsupportedOperationException("PQC provider not yet enabled: $algorithm")
        }

        override fun verify(message: ByteArray, signatureHex: String, secret: String): Boolean {
            throw UnsupportedOperationException("PQC provider not yet enabled: $algorithm")
        }
    }

    private val providers: Map<String, CryptoProvider> = linkedMapOf(
        ALG_HMAC_SHA256 to HmacSha256Provider(),
        ALG_ML_DSA_65 to PqcStubProvider(ALG_ML_DSA_65),
        ALG_ML_KEM_768_AES_GCM to PqcStubProvider(ALG_ML_KEM_768_AES_GCM)
    )

    fun getProvider(alg: String): CryptoProvider {
        return providers[alg] ?: throw IllegalArgumentException("Unsupported algorithm: $alg")
    }

    fun isPqcStubAlgorithm(alg: String): Boolean =
        alg == ALG_ML_DSA_65 || alg == ALG_ML_KEM_768_AES_GCM

    fun sha256Hex(input: String): String {
        val digest = MessageDigest.getInstance("SHA-256").digest(input.toByteArray(StandardCharsets.UTF_8))
        return bytesToHex(digest)
    }

    fun constantTimeEquals(a: String, b: String): Boolean {
        val aBytes = a.toByteArray(StandardCharsets.UTF_8)
        val bBytes = b.toByteArray(StandardCharsets.UTF_8)
        return MessageDigest.isEqual(aBytes, bBytes)
    }

    fun deriveKeyBytes(secret: String): ByteArray {
        val clean = secret.trim()
        require(clean.isNotEmpty()) { "Secret/PIN cannot be blank." }
        val cacheKey = sha256Hex(clean)
        synchronized(keyCacheLock) {
            val cached = derivedKeyCache[cacheKey]
            if (cached != null) {
                return cached.copyOf()
            }
        }

        val factory = SecretKeyFactory.getInstance("PBKDF2WithHmacSHA256")
        val spec = PBEKeySpec(clean.toCharArray(), PBKDF2_SALT_BYTES, PBKDF2_ITERATIONS, KEY_BITS)
        val derived = try {
            factory.generateSecret(spec).encoded
        } finally {
            spec.clearPassword()
        }

        synchronized(keyCacheLock) {
            derivedKeyCache[cacheKey] = derived.copyOf()
        }
        return derived
    }

    fun clearKeyCache() {
        synchronized(keyCacheLock) {
            derivedKeyCache.clear()
        }
    }

    fun generateNonceHex(): String {
        val bytes = ByteArray(NONCE_BYTES)
        secureRandom.nextBytes(bytes)
        return bytesToHex(bytes)
    }

    fun canonicalJson(value: Any?): String {
        val sb = StringBuilder()
        writeCanonicalJson(value, sb)
        return sb.toString()
    }

    private fun writeCanonicalJson(value: Any?, sb: StringBuilder) {
        when (value) {
            null, JSONObject.NULL -> sb.append("null")
            is Boolean -> sb.append(if (value) "true" else "false")
            is Byte, is Short, is Int, is Long -> sb.append(value.toString())
            is Number -> {
                val d = value.toDouble()
                require(d.isFinite()) { "Non-finite JSON number: $value" }
                if (d == floor(d) && d >= Long.MIN_VALUE.toDouble() && d <= Long.MAX_VALUE.toDouble()) {
                    val asLong = d.toLong()
                    if (asLong.toDouble() == d) {
                        sb.append(asLong.toString())
                    } else {
                        sb.append(value.toString())
                    }
                } else {
                    sb.append(value.toString())
                }
            }
            is String -> appendJsonString(value, sb)
            is JSONObject -> {
                sb.append('{')
                val keys = ArrayList<String>()
                val it = value.keys()
                while (it.hasNext()) {
                    keys.add(it.next())
                }
                keys.sort()
                for (i in keys.indices) {
                    if (i > 0) sb.append(',')
                    val k = keys[i]
                    appendJsonString(k, sb)
                    sb.append(':')
                    writeCanonicalJson(value.opt(k), sb)
                }
                sb.append('}')
            }
            is JSONArray -> {
                sb.append('[')
                for (i in 0 until value.length()) {
                    if (i > 0) sb.append(',')
                    writeCanonicalJson(value.opt(i), sb)
                }
                sb.append(']')
            }
            is Map<*, *> -> {
                sb.append('{')
                val sortedKeys = value.keys.map { it?.toString() ?: "null" }.sorted()
                val strMap = HashMap<String, Any?>(value.size)
                for ((k, v) in value) {
                    strMap[k?.toString() ?: "null"] = v
                }
                for (i in sortedKeys.indices) {
                    if (i > 0) sb.append(',')
                    val k = sortedKeys[i]
                    appendJsonString(k, sb)
                    sb.append(':')
                    writeCanonicalJson(strMap[k], sb)
                }
                sb.append('}')
            }
            is Iterable<*> -> {
                sb.append('[')
                var first = true
                for (item in value) {
                    if (!first) sb.append(',')
                    first = false
                    writeCanonicalJson(item, sb)
                }
                sb.append(']')
            }
            is Array<*> -> {
                sb.append('[')
                for (i in value.indices) {
                    if (i > 0) sb.append(',')
                    writeCanonicalJson(value[i], sb)
                }
                sb.append(']')
            }
            else -> appendJsonString(value.toString(), sb)
        }
    }

    private fun appendJsonString(s: String, sb: StringBuilder) {
        sb.append('"')
        for (i in 0 until s.length) {
            val ch = s[i]
            when (ch) {
                '"' -> sb.append("\\\"")
                '\\' -> sb.append("\\\\")
                '\b' -> sb.append("\\b")
                '\u000C' -> sb.append("\\f")
                '\n' -> sb.append("\\n")
                '\r' -> sb.append("\\r")
                '\t' -> sb.append("\\t")
                else -> {
                    if (ch.code < 0x20) {
                        sb.append("\\u00")
                        val hex = ch.code.toString(16).padStart(2, '0')
                        sb.append(hex)
                    } else {
                        sb.append(ch)
                    }
                }
            }
        }
        sb.append('"')
    }

    fun signEnvelope(
        payload: JSONObject,
        secret: String,
        alg: String = ALG_HMAC_SHA256,
        nowMs: Long = System.currentTimeMillis(),
        nonce: String? = null
    ): String {
        val provider = getProvider(alg)
        val effNonce = nonce?.trim() ?: generateNonceHex()
        require(NONCE_REGEX.matches(effNonce)) { "Invalid nonce format." }

        val payloadJson = canonicalJson(payload)
        val canonicalInput = "$ENVELOPE_VERSION|$alg|$nowMs|$effNonce|$payloadJson"
        val sig = provider.sign(canonicalInput.toByteArray(StandardCharsets.UTF_8), secret)

        val envelope = linkedMapOf<String, Any?>(
            "v" to ENVELOPE_VERSION,
            "alg" to alg,
            "ts" to nowMs,
            "nonce" to effNonce,
            "payload" to payload,
            "sig" to sig
        )
        return canonicalJson(envelope)
    }

    fun verifyEnvelope(
        envelopeJson: String,
        secret: String,
        replayCache: NonceReplayCache? = null,
        nowMs: Long = System.currentTimeMillis(),
        maxClockSkewMs: Long = MAX_CLOCK_SKEW_MS
    ): EnvelopeVerifyResult {
        val cleanSecret = secret.trim()
        if (cleanSecret.isEmpty()) {
            return EnvelopeVerifyResult(valid = false, reason = "Secret/PIN is not configured")
        }

        val trimmed = envelopeJson.trim()
        if (!trimmed.startsWith("{")) {
            return EnvelopeVerifyResult(valid = false, reason = "Envelope is not JSON")
        }

        val obj = try {
            JSONObject(trimmed)
        } catch (_: JSONException) {
            return EnvelopeVerifyResult(valid = false, reason = "Malformed JSON envelope")
        }

        val rawVersion = obj.opt("v")
        if (rawVersion !is Int && rawVersion !is Long) {
            return EnvelopeVerifyResult(valid = false, reason = "Invalid envelope version")
        }
        if (rawVersion.toLong() != ENVELOPE_VERSION.toLong()) {
            return EnvelopeVerifyResult(valid = false, reason = "Unsupported envelope version: $rawVersion")
        }

        val rawAlg = obj.opt("alg")
        if (rawAlg !is String || rawAlg.isBlank()) {
            return EnvelopeVerifyResult(valid = false, reason = "Missing algorithm")
        }
        val alg = rawAlg.trim()
        if (isPqcStubAlgorithm(alg)) {
            return EnvelopeVerifyResult(valid = false, alg = alg, reason = "PQC provider not yet enabled: $alg")
        }
        val provider = try {
            getProvider(alg)
        } catch (_: IllegalArgumentException) {
            return EnvelopeVerifyResult(valid = false, alg = alg, reason = "Unsupported algorithm: $alg")
        }

        val rawTs = obj.opt("ts")
        if (rawTs !is Int && rawTs !is Long) {
            return EnvelopeVerifyResult(valid = false, alg = alg, reason = "Invalid envelope timestamp")
        }
        val ts = rawTs.toLong()
        if (ts <= 0L || abs(nowMs - ts) > maxClockSkewMs) {
            return EnvelopeVerifyResult(valid = false, alg = alg, ts = ts, reason = "Envelope timestamp outside clock skew window")
        }

        val rawNonce = obj.opt("nonce")
        if (rawNonce !is String || !NONCE_REGEX.matches(rawNonce.trim())) {
            return EnvelopeVerifyResult(valid = false, alg = alg, ts = ts, reason = "Invalid envelope nonce")
        }
        val nonce = rawNonce.trim()

        val payloadObj = obj.opt("payload") as? JSONObject
            ?: return EnvelopeVerifyResult(valid = false, alg = alg, ts = ts, nonce = nonce, reason = "Missing envelope payload object")

        val rawSig = obj.opt("sig")
        if (rawSig !is String || !HEX_SIG_REGEX.matches(rawSig.trim())) {
            return EnvelopeVerifyResult(valid = false, alg = alg, ts = ts, nonce = nonce, reason = "Invalid signature format")
        }
        val sig = rawSig.trim()

        val payloadJson = canonicalJson(payloadObj)
        val canonicalInput = "$ENVELOPE_VERSION|$alg|$ts|$nonce|$payloadJson"
        val sigOk = try {
            provider.verify(canonicalInput.toByteArray(StandardCharsets.UTF_8), sig, cleanSecret)
        } catch (e: UnsupportedOperationException) {
            return EnvelopeVerifyResult(valid = false, alg = alg, ts = ts, nonce = nonce, reason = e.message ?: "Provider unavailable")
        }
        if (!sigOk) {
            return EnvelopeVerifyResult(valid = false, alg = alg, ts = ts, nonce = nonce, reason = "Invalid cryptographic signature")
        }

        if (replayCache != null && !replayCache.checkAndRecord(nonce)) {
            return EnvelopeVerifyResult(valid = false, alg = alg, ts = ts, nonce = nonce, reason = "Replay detected: duplicate nonce")
        }

        return EnvelopeVerifyResult(
            valid = true,
            payload = payloadObj,
            alg = alg,
            ts = ts,
            nonce = nonce,
            reason = "OK"
        )
    }

    private fun bytesToHex(bytes: ByteArray): String {
        val hexChars = CharArray(bytes.size * 2)
        val digits = "0123456789abcdef"
        for (i in bytes.indices) {
            val v = bytes[i].toInt() and 0xFF
            hexChars[i * 2] = digits[v ushr 4]
            hexChars[i * 2 + 1] = digits[v and 0x0F]
        }
        return String(hexChars)
    }

    private fun hexToBytes(hex: String): ByteArray? {
        if (hex.length % 2 != 0) return null
        val out = ByteArray(hex.length / 2)
        for (i in out.indices) {
            val hi = Character.digit(hex[i * 2], 16)
            val lo = Character.digit(hex[i * 2 + 1], 16)
            if (hi == -1 || lo == -1) return null
            out[i] = ((hi shl 4) or lo).toByte()
        }
        return out
    }
}
