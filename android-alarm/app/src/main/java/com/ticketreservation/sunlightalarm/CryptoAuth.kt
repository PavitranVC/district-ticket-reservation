package com.ticketreservation.sunlightalarm

import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject
import java.net.URI
import java.net.URISyntaxException
import java.nio.charset.StandardCharsets
import java.security.GeneralSecurityException
import java.security.MessageDigest
import java.security.SecureRandom
import java.util.Base64
import javax.crypto.Cipher
import javax.crypto.Mac
import javax.crypto.SecretKeyFactory
import javax.crypto.spec.GCMParameterSpec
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
    val reason: String = "",
    val version: Int = 0,
    val ctx: String = ""
)

data class KeyFingerprint(
    val last4: String,
    val sha256Prefix: String,
    val masked: String,
    val display: String
)

data class PairingPayload(
    val version: Int,
    val topic: String?,
    val key: String,
    val server: String?,
    val ntfyToken: String? = null
)

/**
 * Algorithm-agile 256-bit Master Key + AES-256-GCM + HMAC-SHA256 E2E envelope crypto
 * with replay protection, backward-compatible v1 support, and PQC-ready provider dispatch.
 */
object CryptoAuth {
    const val ENVELOPE_VERSION_V1 = 1
    const val ENVELOPE_VERSION_V2 = 2
    const val ENVELOPE_VERSION = ENVELOPE_VERSION_V2

    const val ALG_AES_GCM_HMAC_SHA256 = "AES-256-GCM+HMAC-SHA256"
    const val ALG_HMAC_SHA256 = "HMAC-SHA256"
    const val ALG_ML_DSA_65 = "ML-DSA-65"
    const val ALG_ML_KEM_768_AES_GCM = "ML-KEM-768+AES-256-GCM"

    const val KEY_PREFIX = "dtk_"
    const val PBKDF2_SALT = "district-ticket-watcher-v1"
    const val PBKDF2_ITERATIONS = 100_000
    const val KEY_BITS = 256
    const val KEY_BYTES = 32
    const val NONCE_BYTES = 16
    const val IV_BYTES = 12
    const val GCM_TAG_BITS = 128
    const val GCM_TAG_BYTES = 16
    const val MAX_CLOCK_SKEW_MS = 180_000L

    private const val MAX_DERIVED_KEY_CACHE_SIZE = 16

    val SUPPORTED_ALGORITHMS: Set<String> = linkedSetOf(
        ALG_AES_GCM_HMAC_SHA256,
        ALG_HMAC_SHA256
    )
    val ALLOWED_VERIFY_ALGORITHMS: Set<String> = linkedSetOf(
        ALG_AES_GCM_HMAC_SHA256,
        ALG_HMAC_SHA256
    )
    val REGISTERED_ALGORITHMS: Set<String> = linkedSetOf(
        ALG_AES_GCM_HMAC_SHA256,
        ALG_HMAC_SHA256,
        ALG_ML_DSA_65,
        ALG_ML_KEM_768_AES_GCM
    )

    private val MASTER_KEY_REGEX = Regex("^dtk_([0-9a-fA-F]{64})$", RegexOption.IGNORE_CASE)
    private val NONCE_REGEX = Regex("^[A-Za-z0-9_-]{16,128}$")
    private val IV_HEX_REGEX = Regex("^[0-9a-fA-F]{24}$")
    private val HEX_SIG_REGEX = Regex("^[0-9a-fA-F]{64}$")
    private val CTX_HEX_REGEX = Regex("^[0-9a-fA-F]{16}$")
    private val BEARER_HEADER_REGEX = Regex("""Authorization:\s*Bearer\s+\S+""", RegexOption.IGNORE_CASE)
    private val NTFY_TOKEN_REGEX = Regex("""tk_[A-Za-z0-9_-]+""")
    private val PBKDF2_SALT_BYTES = PBKDF2_SALT.toByteArray(StandardCharsets.UTF_8)
    private val ENC_V2_DOMAIN = "enc-v2".toByteArray(StandardCharsets.UTF_8)
    private val MAC_V2_DOMAIN = "mac-v2".toByteArray(StandardCharsets.UTF_8)
    private val secureRandom = SecureRandom()

    private val keyCacheLock = Any()
    private val derivedKeyCache = object : LinkedHashMap<String, ByteArray>(MAX_DERIVED_KEY_CACHE_SIZE, 0.75f, true) {
        override fun removeEldestEntry(eldest: MutableMap.MutableEntry<String, ByteArray>?): Boolean =
            size > MAX_DERIVED_KEY_CACHE_SIZE
    }
    private val subkeySpecCache = object : LinkedHashMap<String, Pair<SecretKeySpec, SecretKeySpec>>(
        MAX_DERIVED_KEY_CACHE_SIZE,
        0.75f,
        true
    ) {
        override fun removeEldestEntry(
            eldest: MutableMap.MutableEntry<String, Pair<SecretKeySpec, SecretKeySpec>>?
        ): Boolean = size > MAX_DERIVED_KEY_CACHE_SIZE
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

    private class Aes256GcmHmacSha256Provider : CryptoProvider {
        override val algorithm: String = ALG_AES_GCM_HMAC_SHA256

        override fun sign(message: ByteArray, secret: String): String {
            val (_, macKeySpec) = deriveSubkeySpecsV2(secret)
            val mac = Mac.getInstance("HmacSHA256")
            mac.init(macKeySpec)
            return bytesToHex(mac.doFinal(message))
        }

        override fun verify(message: ByteArray, signatureHex: String, secret: String): Boolean {
            if (!HEX_SIG_REGEX.matches(signatureHex)) {
                return false
            }
            val actualBytes = hexToBytes(signatureHex) ?: return false
            val (_, macKeySpec) = deriveSubkeySpecsV2(secret)
            val mac = Mac.getInstance("HmacSHA256")
            mac.init(macKeySpec)
            val expectedBytes = mac.doFinal(message)
            return MessageDigest.isEqual(expectedBytes, actualBytes)
        }

        fun encryptPayload(plaintext: ByteArray, secret: String, ivBytes: ByteArray, aad: ByteArray): String {
            val (encKeySpec, _) = deriveSubkeySpecsV2(secret)
            val cipher = Cipher.getInstance("AES/GCM/NoPadding")
            cipher.init(Cipher.ENCRYPT_MODE, encKeySpec, GCMParameterSpec(GCM_TAG_BITS, ivBytes))
            cipher.updateAAD(aad)
            val ctBytes = cipher.doFinal(plaintext)
            return Base64.getEncoder().encodeToString(ctBytes)
        }

        fun decryptPayload(ctB64: String, secret: String, ivBytes: ByteArray, aad: ByteArray): ByteArray {
            require(!ctB64.contains('\n') && !ctB64.contains('\r')) { "Invalid ciphertext encoding" }
            val ctBytes = Base64.getDecoder().decode(ctB64)
            require(ctBytes.size >= GCM_TAG_BYTES) { "Ciphertext shorter than GCM tag" }
            val (encKeySpec, _) = deriveSubkeySpecsV2(secret)
            val cipher = Cipher.getInstance("AES/GCM/NoPadding")
            cipher.init(Cipher.DECRYPT_MODE, encKeySpec, GCMParameterSpec(GCM_TAG_BITS, ivBytes))
            cipher.updateAAD(aad)
            return cipher.doFinal(ctBytes)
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

    private val aesGcmProvider = Aes256GcmHmacSha256Provider()
    private val providers: Map<String, CryptoProvider> = linkedMapOf(
        ALG_AES_GCM_HMAC_SHA256 to aesGcmProvider,
        ALG_HMAC_SHA256 to HmacSha256Provider(),
        ALG_ML_DSA_65 to PqcStubProvider(ALG_ML_DSA_65),
        ALG_ML_KEM_768_AES_GCM to PqcStubProvider(ALG_ML_KEM_768_AES_GCM)
    )

    fun getProvider(alg: String): CryptoProvider {
        return providers[alg] ?: throw IllegalArgumentException("Unsupported algorithm: $alg")
    }

    fun isPqcStubAlgorithm(alg: String): Boolean =
        alg == ALG_ML_DSA_65 || alg == ALG_ML_KEM_768_AES_GCM

    fun isMasterKeyFormat(secret: String?): Boolean =
        MASTER_KEY_REGEX.matches(secret?.trim().orEmpty())

    fun redactSecrets(input: String?): String {
        if (input.isNullOrEmpty()) return ""
        return input
            .replace(BEARER_HEADER_REGEX, "Authorization: Bearer <REDACTED>")
            .replace(NTFY_TOKEN_REGEX, "<REDACTED_TOKEN>")
    }

    fun isStrictHttpsUrl(url: String?): Boolean {
        val clean = url?.trim().orEmpty()
        if (clean.isEmpty() || clean.any { it.isWhitespace() } || clean.contains('\\')) return false
        return try {
            val uri = URI(clean)
            uri.scheme.equals("https", ignoreCase = true) &&
                !uri.host.isNullOrBlank() &&
                uri.rawUserInfo == null &&
                !uri.rawAuthority.orEmpty().contains('@') &&
                (uri.port == -1 || uri.port in 1..65535)
        } catch (_: URISyntaxException) {
            false
        }
    }

    fun computeContextTag(topic: String? = null, channel: String? = null): String? {
        val cleanTopic = topic?.trim().orEmpty()
        val cleanChannel = channel?.trim().orEmpty()
        if (cleanTopic.isEmpty() && cleanChannel.isEmpty()) return null
        return sha256Hex("ctx-v2|$cleanTopic|$cleanChannel").take(16)
    }

    fun normalizeAuthKey(secret: String?): String {
        val clean = secret?.trim().orEmpty()
        val match = MASTER_KEY_REGEX.matchEntire(clean)
        return if (match != null) {
            "$KEY_PREFIX${match.groupValues[1].lowercase()}"
        } else {
            clean
        }
    }

    fun generateAuthKey(): String {
        val bytes = ByteArray(KEY_BYTES)
        secureRandom.nextBytes(bytes)
        return "$KEY_PREFIX${bytesToHex(bytes)}"
    }

    fun sha256Hex(input: String): String {
        val digest = MessageDigest.getInstance("SHA-256").digest(input.toByteArray(StandardCharsets.UTF_8))
        return bytesToHex(digest)
    }

    fun sha256Hex(bytes: ByteArray): String {
        val digest = MessageDigest.getInstance("SHA-256").digest(bytes)
        return bytesToHex(digest)
    }

    fun constantTimeEquals(a: String, b: String): Boolean {
        val aBytes = a.toByteArray(StandardCharsets.UTF_8)
        val bBytes = b.toByteArray(StandardCharsets.UTF_8)
        return MessageDigest.isEqual(aBytes, bBytes)
    }

    fun deriveKeyBytes(secret: String): ByteArray {
        val clean = normalizeAuthKey(secret)
        require(clean.isNotEmpty()) { "Auth key / secret cannot be blank." }

        val match = MASTER_KEY_REGEX.matchEntire(clean)
        if (match != null) {
            return hexToBytes(match.groupValues[1])
                ?: throw IllegalArgumentException("Invalid 256-bit master key hex.")
        }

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

    private fun deriveSubkeySpecsV2(secret: String): Pair<SecretKeySpec, SecretKeySpec> {
        val clean = normalizeAuthKey(secret)
        require(clean.isNotEmpty()) { "Auth key / secret cannot be blank." }
        val cacheKey = sha256Hex(clean)
        synchronized(keyCacheLock) {
            subkeySpecCache[cacheKey]?.let { return it }
        }
        val masterKey = deriveKeyBytes(clean)
        val encKey: ByteArray
        val macKey: ByteArray
        try {
            val mac = Mac.getInstance("HmacSHA256")
            val keySpec = SecretKeySpec(masterKey, "HmacSHA256")
            mac.init(keySpec)
            encKey = mac.doFinal(ENC_V2_DOMAIN)
            mac.init(keySpec)
            macKey = mac.doFinal(MAC_V2_DOMAIN)
        } finally {
            masterKey.fill(0)
        }
        val pair = try {
            SecretKeySpec(encKey, "AES") to SecretKeySpec(macKey, "HmacSHA256")
        } finally {
            encKey.fill(0)
            macKey.fill(0)
        }
        synchronized(keyCacheLock) {
            subkeySpecCache[cacheKey] = pair
        }
        return pair
    }

    fun deriveSubkeysV2(secret: String): Pair<ByteArray, ByteArray> {
        val (encSpec, macSpec) = deriveSubkeySpecsV2(secret)
        return encSpec.encoded to macSpec.encoded
    }

    internal fun subkeyCacheSizeForTesting(): Int = synchronized(keyCacheLock) { subkeySpecCache.size }

    fun keyFingerprint(secret: String?, shaPrefixLen: Int = 8): KeyFingerprint {
        val clean = normalizeAuthKey(secret)
        if (clean.isEmpty()) {
            return KeyFingerprint("", "", "", "Not paired")
        }
        val masterKey = deriveKeyBytes(clean)
        val shaPrefix = sha256Hex(masterKey).take(shaPrefixLen.coerceAtLeast(4))
        val last4 = if (clean.length >= 4) clean.takeLast(4) else clean
        val masked = "••••$last4"
        return KeyFingerprint(
            last4 = last4,
            sha256Prefix = shaPrefix,
            masked = masked,
            display = "Paired Key: $masked (SHA-256: $shaPrefix)"
        )
    }

    fun parsePairingPayload(rawText: String): PairingPayload {
        val clean = rawText.trim()
        require(clean.isNotEmpty()) { "Pairing payload cannot be empty." }

        if (MASTER_KEY_REGEX.matches(clean)) {
            return PairingPayload(
                version = ENVELOPE_VERSION_V2,
                topic = null,
                key = normalizeAuthKey(clean),
                server = null
            )
        }

        require(clean.startsWith("{")) { "Expected pairing JSON object or dtk_<64-hex> key." }
        val obj = try {
            JSONObject(clean)
        } catch (e: JSONException) {
            throw IllegalArgumentException("Malformed pairing JSON.", e)
        }

        val rawKey = listOf("key", "auth_key", "authKey", "remote_pin", "remotePin")
            .firstNotNullOfOrNull { k ->
                val v = obj.opt(k)
                if (v is String) v.trim().takeIf { it.isNotEmpty() } else null
            } ?: throw IllegalArgumentException("Pairing JSON is missing 'key'.")

        val normalizedKey = normalizeAuthKey(rawKey)
        require(MASTER_KEY_REGEX.matches(normalizedKey)) {
            "Pairing JSON 'key' must be a valid dtk_<64-hex> 256-bit key."
        }

        val topic = listOf("topic", "ntfy_topic", "ntfyTopic")
            .firstNotNullOfOrNull { k ->
                val v = obj.opt(k)
                if (v is String) v.trim().takeIf { it.isNotEmpty() } else null
            }

        val server = listOf("server", "ntfy_server", "ntfyServer")
            .firstNotNullOfOrNull { k ->
                val v = obj.opt(k)
                if (v is String) v.trim().trimEnd('/').takeIf { it.isNotEmpty() } else null
            }
        if (server != null) {
            require(isStrictHttpsUrl(server)) {
                "Pairing server URL must use strict https://: ${redactSecrets(server)}"
            }
        }

        val ntfyToken = listOf("ntfy_token", "ntfyToken")
            .firstNotNullOfOrNull { k ->
                val v = obj.opt(k)
                if (v is String) v.trim().takeIf { it.isNotEmpty() } else null
            }
        if (ntfyToken != null) {
            NtfyHttpHelper.normalizeBearerToken(ntfyToken)
        }

        val rawV = if (obj.has("v")) obj.opt("v") else ENVELOPE_VERSION_V2
        val version = when (rawV) {
            is Int -> rawV
            is Long -> {
                if (rawV == ENVELOPE_VERSION_V1.toLong() || rawV == ENVELOPE_VERSION_V2.toLong()) {
                    rawV.toInt()
                } else {
                    throw IllegalArgumentException("Unsupported pairing version: $rawV")
                }
            }
            else -> throw IllegalArgumentException("Unsupported pairing version: $rawV")
        }
        require(version == 1 || version == 2) { "Unsupported pairing version: $version" }

        return PairingPayload(
            version = version,
            topic = topic,
            key = normalizedKey,
            server = server,
            ntfyToken = ntfyToken
        )
    }

    fun clearKeyCache() {
        synchronized(keyCacheLock) {
            derivedKeyCache.clear()
            subkeySpecCache.clear()
        }
    }

    fun generateNonceHex(): String {
        val bytes = ByteArray(NONCE_BYTES)
        secureRandom.nextBytes(bytes)
        return bytesToHex(bytes)
    }

    fun generateIvHex(): String {
        val bytes = ByteArray(IV_BYTES)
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
        alg: String? = null,
        nowMs: Long = System.currentTimeMillis(),
        nonce: String? = null,
        iv: String? = null,
        version: Int? = null,
        topic: String? = null,
        channel: String? = null
    ): String {
        val effAlg = alg ?: if (version == ENVELOPE_VERSION_V1) ALG_HMAC_SHA256 else ALG_AES_GCM_HMAC_SHA256
        val effVersion = version ?: if (effAlg == ALG_HMAC_SHA256) ENVELOPE_VERSION_V1 else ENVELOPE_VERSION_V2

        val provider = getProvider(effAlg)
        require(nowMs > 0L) { "Invalid envelope timestamp." }
        val effNonce = nonce?.trim() ?: generateNonceHex()
        require(NONCE_REGEX.matches(effNonce)) { "Invalid nonce format." }
        val ctxTag = computeContextTag(topic, channel)

        if (isPqcStubAlgorithm(effAlg)) {
            provider.sign(ByteArray(0), secret)
        }

        if (effVersion == ENVELOPE_VERSION_V1) {
            require(effAlg == ALG_HMAC_SHA256) { "Algorithm $effAlg is incompatible with v1 envelope." }
            val payloadJson = canonicalJson(payload)
            val canonicalInput = if (ctxTag != null) {
                "$ENVELOPE_VERSION_V1|$effAlg|$nowMs|$effNonce|$ctxTag|$payloadJson"
            } else {
                "$ENVELOPE_VERSION_V1|$effAlg|$nowMs|$effNonce|$payloadJson"
            }
            val sig = provider.sign(canonicalInput.toByteArray(StandardCharsets.UTF_8), secret)
            val envelope = linkedMapOf<String, Any?>(
                "v" to ENVELOPE_VERSION_V1,
                "alg" to effAlg,
                "ts" to nowMs,
                "nonce" to effNonce,
                "payload" to payload,
                "sig" to sig
            )
            if (ctxTag != null) {
                envelope["ctx"] = ctxTag
            }
            return canonicalJson(envelope)
        }

        require(effVersion == ENVELOPE_VERSION_V2 && effAlg == ALG_AES_GCM_HMAC_SHA256) {
            "Unsupported envelope version/algorithm combination: v=$effVersion, alg=$effAlg"
        }
        val effIv = (iv?.trim()?.lowercase() ?: generateIvHex())
        require(IV_HEX_REGEX.matches(effIv)) { "Invalid AES-GCM IV format (expected 24 hex chars)." }
        val ivBytes = hexToBytes(effIv) ?: throw IllegalArgumentException("Invalid AES-GCM IV bytes.")

        val payloadJson = canonicalJson(payload)
        val aadString = if (ctxTag != null) {
            "$ENVELOPE_VERSION_V2|$effAlg|$nowMs|$effNonce|$ctxTag"
        } else {
            "$ENVELOPE_VERSION_V2|$effAlg|$nowMs|$effNonce"
        }
        val aad = aadString.toByteArray(StandardCharsets.UTF_8)
        val ctB64 = aesGcmProvider.encryptPayload(
            payloadJson.toByteArray(StandardCharsets.UTF_8),
            secret,
            ivBytes,
            aad
        )
        val macInput = if (ctxTag != null) {
            "$ENVELOPE_VERSION_V2|$effAlg|$nowMs|$effNonce|$effIv|$ctB64|$ctxTag"
        } else {
            "$ENVELOPE_VERSION_V2|$effAlg|$nowMs|$effNonce|$effIv|$ctB64"
        }
        val sig = provider.sign(macInput.toByteArray(StandardCharsets.UTF_8), secret)

        val envelope = linkedMapOf<String, Any?>(
            "v" to ENVELOPE_VERSION_V2,
            "alg" to effAlg,
            "ts" to nowMs,
            "nonce" to effNonce,
            "iv" to effIv,
            "ct" to ctB64,
            "sig" to sig
        )
        if (ctxTag != null) {
            envelope["ctx"] = ctxTag
        }
        return canonicalJson(envelope)
    }

    fun verifyEnvelope(
        envelopeJson: String,
        secret: String,
        replayCache: NonceReplayCache? = null,
        nowMs: Long = System.currentTimeMillis(),
        maxClockSkewMs: Long = MAX_CLOCK_SKEW_MS,
        strictV2Only: Boolean? = null,
        rejectLegacyV1: Boolean? = null,
        expectedTopic: String? = null,
        expectedChannel: String? = null,
        requireContextBinding: Boolean = false
    ): EnvelopeVerifyResult {
        val cleanSecret = normalizeAuthKey(secret)
        if (cleanSecret.isEmpty()) {
            return EnvelopeVerifyResult(valid = false, reason = "Auth key is not configured")
        }
        val effectiveStrictV2 = strictV2Only ?: rejectLegacyV1 ?: isMasterKeyFormat(cleanSecret)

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
        val version = when (rawVersion) {
            is Int -> rawVersion
            is Long -> {
                if (rawVersion == ENVELOPE_VERSION_V1.toLong() || rawVersion == ENVELOPE_VERSION_V2.toLong()) {
                    rawVersion.toInt()
                } else {
                    return EnvelopeVerifyResult(valid = false, reason = "Unsupported envelope version: $rawVersion")
                }
            }
            else -> return EnvelopeVerifyResult(valid = false, reason = "Invalid envelope version")
        }
        if (version != ENVELOPE_VERSION_V1 && version != ENVELOPE_VERSION_V2) {
            return EnvelopeVerifyResult(valid = false, reason = "Unsupported envelope version: $rawVersion")
        }
        if (effectiveStrictV2 && version != ENVELOPE_VERSION_V2) {
            return EnvelopeVerifyResult(
                valid = false,
                version = version,
                reason = "Legacy v1 unencrypted envelope rejected (strict v2-only mode active)"
            )
        }

        val rawAlg = obj.opt("alg")
        if (rawAlg !is String || rawAlg.isBlank()) {
            return EnvelopeVerifyResult(valid = false, version = version, reason = "Missing algorithm")
        }
        val alg = rawAlg.trim()
        if (alg.equals("none", ignoreCase = true)) {
            return EnvelopeVerifyResult(valid = false, alg = alg, version = version, reason = "Algorithm 'none' is forbidden")
        }
        if (isPqcStubAlgorithm(alg)) {
            return EnvelopeVerifyResult(valid = false, alg = alg, version = version, reason = "PQC provider not yet enabled: $alg")
        }
        if (!ALLOWED_VERIFY_ALGORITHMS.contains(alg)) {
            return EnvelopeVerifyResult(valid = false, alg = alg, version = version, reason = "Unsupported algorithm: $alg")
        }
        val provider = getProvider(alg)

        if (version == ENVELOPE_VERSION_V2 && alg != ALG_AES_GCM_HMAC_SHA256) {
            return EnvelopeVerifyResult(valid = false, alg = alg, version = version, reason = "Algorithm $alg requires v1 envelope")
        }
        if (version == ENVELOPE_VERSION_V1 && alg != ALG_HMAC_SHA256) {
            return EnvelopeVerifyResult(valid = false, alg = alg, version = version, reason = "Algorithm $alg requires v2 envelope")
        }

        val hasCtx = obj.has("ctx") && !obj.isNull("ctx")
        var ctxTag: String? = null
        if (hasCtx) {
            val rawCtx = obj.opt("ctx")
            if (rawCtx !is String || !CTX_HEX_REGEX.matches(rawCtx.trim())) {
                return EnvelopeVerifyResult(valid = false, alg = alg, version = version, reason = "Invalid envelope context tag")
            }
            ctxTag = rawCtx.trim().lowercase()
        }

        val expectedCtx = computeContextTag(expectedTopic, expectedChannel)
        if (expectedCtx != null) {
            if (ctxTag == null) {
                if (requireContextBinding) {
                    return EnvelopeVerifyResult(
                        valid = false,
                        alg = alg,
                        version = version,
                        reason = "Missing required envelope context binding"
                    )
                }
            } else if (!constantTimeEquals(ctxTag, expectedCtx)) {
                return EnvelopeVerifyResult(
                    valid = false,
                    alg = alg,
                    version = version,
                    ctx = ctxTag,
                    reason = "Envelope context binding mismatch (topic/channel)"
                )
            }
        } else if (requireContextBinding && ctxTag == null) {
            return EnvelopeVerifyResult(
                valid = false,
                alg = alg,
                version = version,
                reason = "Missing required envelope context binding"
            )
        }

        val rawTs = obj.opt("ts")
        if (rawTs !is Int && rawTs !is Long) {
            return EnvelopeVerifyResult(valid = false, alg = alg, version = version, reason = "Invalid envelope timestamp")
        }
        val ts = rawTs.toLong()
        val diff = if (nowMs >= ts) nowMs - ts else ts - nowMs
        if (maxClockSkewMs < 0L || ts <= 0L || diff < 0L || diff > maxClockSkewMs) {
            return EnvelopeVerifyResult(valid = false, alg = alg, ts = ts, version = version, reason = "Envelope timestamp outside clock skew window")
        }

        val rawNonce = obj.opt("nonce")
        if (rawNonce !is String || !NONCE_REGEX.matches(rawNonce.trim())) {
            return EnvelopeVerifyResult(valid = false, alg = alg, ts = ts, version = version, reason = "Invalid envelope nonce")
        }
        val nonce = rawNonce.trim()

        val rawSig = obj.opt("sig")
        if (rawSig !is String || !HEX_SIG_REGEX.matches(rawSig.trim())) {
            return EnvelopeVerifyResult(valid = false, alg = alg, ts = ts, nonce = nonce, version = version, reason = "Invalid signature format")
        }
        val sig = rawSig.trim()

        val payloadObj: JSONObject = if (version == ENVELOPE_VERSION_V1) {
            val candidate = obj.opt("payload") as? JSONObject
                ?: return EnvelopeVerifyResult(valid = false, alg = alg, ts = ts, nonce = nonce, version = version, reason = "Missing envelope payload object")
            val payloadJson = canonicalJson(candidate)
            val canonicalInput = if (ctxTag != null) {
                "$ENVELOPE_VERSION_V1|$alg|$ts|$nonce|$ctxTag|$payloadJson"
            } else {
                "$ENVELOPE_VERSION_V1|$alg|$ts|$nonce|$payloadJson"
            }
            val sigOk = try {
                provider.verify(canonicalInput.toByteArray(StandardCharsets.UTF_8), sig, cleanSecret)
            } catch (e: UnsupportedOperationException) {
                return EnvelopeVerifyResult(valid = false, alg = alg, ts = ts, nonce = nonce, version = version, reason = e.message ?: "Provider unavailable")
            }
            if (!sigOk) {
                return EnvelopeVerifyResult(valid = false, alg = alg, ts = ts, nonce = nonce, version = version, reason = "Invalid cryptographic signature")
            }
            candidate
        } else {
            val rawIv = obj.opt("iv")
            if (rawIv !is String || !IV_HEX_REGEX.matches(rawIv.trim())) {
                return EnvelopeVerifyResult(valid = false, alg = alg, ts = ts, nonce = nonce, version = version, reason = "Invalid AES-GCM IV")
            }
            val iv = rawIv.trim()
            val ivBytes = hexToBytes(iv)
                ?: return EnvelopeVerifyResult(valid = false, alg = alg, ts = ts, nonce = nonce, version = version, reason = "Invalid AES-GCM IV")

            val rawCt = obj.opt("ct")
            if (rawCt !is String || rawCt.isBlank()) {
                return EnvelopeVerifyResult(valid = false, alg = alg, ts = ts, nonce = nonce, version = version, reason = "Missing ciphertext")
            }
            val ctB64 = rawCt.trim()

            val macInput = if (ctxTag != null) {
                "$ENVELOPE_VERSION_V2|$alg|$ts|$nonce|$iv|$ctB64|$ctxTag"
            } else {
                "$ENVELOPE_VERSION_V2|$alg|$ts|$nonce|$iv|$ctB64"
            }
            val sigOk = try {
                provider.verify(macInput.toByteArray(StandardCharsets.UTF_8), sig, cleanSecret)
            } catch (e: UnsupportedOperationException) {
                return EnvelopeVerifyResult(valid = false, alg = alg, ts = ts, nonce = nonce, version = version, reason = e.message ?: "Provider unavailable")
            }
            if (!sigOk) {
                return EnvelopeVerifyResult(valid = false, alg = alg, ts = ts, nonce = nonce, version = version, reason = "Invalid cryptographic signature")
            }

            val aadString = if (ctxTag != null) {
                "$ENVELOPE_VERSION_V2|$alg|$ts|$nonce|$ctxTag"
            } else {
                "$ENVELOPE_VERSION_V2|$alg|$ts|$nonce"
            }
            val aad = aadString.toByteArray(StandardCharsets.UTF_8)
            val plaintextBytes = try {
                aesGcmProvider.decryptPayload(ctB64, cleanSecret, ivBytes, aad)
            } catch (_: GeneralSecurityException) {
                return EnvelopeVerifyResult(valid = false, alg = alg, ts = ts, nonce = nonce, version = version, reason = "AES-GCM decryption failed")
            } catch (_: IllegalArgumentException) {
                return EnvelopeVerifyResult(valid = false, alg = alg, ts = ts, nonce = nonce, version = version, reason = "AES-GCM decryption failed")
            }

            val decryptedText = try {
                StandardCharsets.UTF_8.newDecoder()
                    .onMalformedInput(java.nio.charset.CodingErrorAction.REPORT)
                    .onUnmappableCharacter(java.nio.charset.CodingErrorAction.REPORT)
                    .decode(java.nio.ByteBuffer.wrap(plaintextBytes))
                    .toString()
            } catch (_: java.nio.charset.CharacterCodingException) {
                return EnvelopeVerifyResult(valid = false, alg = alg, ts = ts, nonce = nonce, version = version, reason = "Decrypted payload is not valid UTF-8")
            }
            try {
                JSONObject(decryptedText)
            } catch (_: JSONException) {
                return EnvelopeVerifyResult(valid = false, alg = alg, ts = ts, nonce = nonce, version = version, reason = "Decrypted payload is not a JSON object")
            }
        }

        if (replayCache != null && !replayCache.checkAndRecord(nonce)) {
            return EnvelopeVerifyResult(valid = false, alg = alg, ts = ts, nonce = nonce, version = version, reason = "Replay detected: duplicate nonce")
        }

        return EnvelopeVerifyResult(
            valid = true,
            payload = payloadObj,
            alg = alg,
            ts = ts,
            nonce = nonce,
            reason = "OK",
            version = version,
            ctx = ctxTag.orEmpty()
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
