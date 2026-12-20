package com.ticketreservation.sunlightalarm

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

class CryptoAuthTest {

    companion object {
        private const val TEST_MASTER_KEY =
            "dtk_0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        private const val OTHER_MASTER_KEY =
            "dtk_ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
        private const val GOLDEN_V2_ENV =
            """{"alg":"AES-256-GCM+HMAC-SHA256","ct":"osHBYTixLcvSe8X9i817zeLdnkvwQ+yemq3da/9/3OlaNKN/Tn179cy7KL5rofuTx8SlfCeIVB0Acf67at5aZWg5kqruFKfu5sqDXqUfR7xr7AHqfrNJR4x2jO3h514ABFOdrIUIl7lRGf4esbGBpDgefJiSRXDPtfPON4WH3OZnbFUD2+pS5N7UBQOBcnn9s5quhhiA1pgnQwsStT67hcaPnEJA","iv":"aabbccddeeff001122334455","nonce":"0123456789abcdef0123456789abcdef","sig":"d3b06402dd0704f046a018f4d9feb72cf9b54e0d0fdfaa7b8be8f6cd2093793e","ts":1797300000000,"v":2}"""
    }

    @Test
    fun generateKeyFingerprintAndParsePairingPayload() {
        val generated = CryptoAuth.generateAuthKey()
        assertTrue(CryptoAuth.isMasterKeyFormat(generated))
        assertEquals(68, generated.length)
        assertFalse(CryptoAuth.isMasterKeyFormat("482910"))

        val fp = CryptoAuth.keyFingerprint(TEST_MASTER_KEY)
        assertEquals("cdef", fp.last4)
        assertEquals("4884fdaa", fp.sha256Prefix)
        assertEquals("••••cdef", fp.masked)
        assertTrue(fp.display.contains("Paired Key: ••••cdef (SHA-256: 4884fdaa)"))

        val parsedJson = CryptoAuth.parsePairingPayload(
            """{"v":2,"topic":"my-dune-topic","key":"${TEST_MASTER_KEY.uppercase()}"}"""
        )
        assertEquals(2, parsedJson.version)
        assertEquals("my-dune-topic", parsedJson.topic)
        assertEquals(TEST_MASTER_KEY, parsedJson.key)

        val parsedBare = CryptoAuth.parsePairingPayload(TEST_MASTER_KEY.uppercase())
        assertNull(parsedBare.topic)
        assertEquals(TEST_MASTER_KEY, parsedBare.key)

        assertThrows(IllegalArgumentException::class.java) {
            CryptoAuth.parsePairingPayload("""{"v":2,"topic":"abc","key":"482910"}""")
        }
        assertThrows(IllegalArgumentException::class.java) {
            CryptoAuth.parsePairingPayload("""{"v":2,"topic":"abc","key":"$TEST_MASTER_KEY","server":"http://ntfy.sh"}""")
        }
        val withHttps = CryptoAuth.parsePairingPayload(
            """{"v":2,"topic":"abc","key":"$TEST_MASTER_KEY","server":"https://ntfy.example.org/"}"""
        )
        assertEquals("https://ntfy.example.org", withHttps.server)
        assertNull(withHttps.ntfyToken)

        val withSnakeToken = CryptoAuth.parsePairingPayload(
            """{"v":2,"topic":"abc","key":"$TEST_MASTER_KEY","server":"https://ntfy.example.org","ntfy_token":" tk_secret_123-abc "}"""
        )
        assertEquals("tk_secret_123-abc", withSnakeToken.ntfyToken)

        val withCamelToken = CryptoAuth.parsePairingPayload(
            """{"v":2,"topic":"abc","key":"$TEST_MASTER_KEY","ntfyToken":"tk_camel_456"}"""
        )
        assertEquals("tk_camel_456", withCamelToken.ntfyToken)

        val withNonStringToken = CryptoAuth.parsePairingPayload(
            """{"v":2,"topic":"abc","key":"$TEST_MASTER_KEY","ntfy_token":12345}"""
        )
        assertNull(withNonStringToken.ntfyToken)

        assertThrows(IllegalArgumentException::class.java) {
            CryptoAuth.parsePairingPayload(
                """{"v":2,"topic":"abc","key":"$TEST_MASTER_KEY","ntfy_token":"tk_bad\r\nX-Inject: 1"}"""
            )
        }
        assertThrows(IllegalArgumentException::class.java) {
            CryptoAuth.parsePairingPayload(
                """{"v":2,"topic":"abc","key":"$TEST_MASTER_KEY","ntfy_token":"tk_bad token"}"""
            )
        }

        // Secret redaction contract (C3)
        assertEquals(
            "Failed: Authorization: Bearer <REDACTED> and <REDACTED_TOKEN>",
            CryptoAuth.redactSecrets("Failed: Authorization: Bearer tk_alpha_99 and tk_beta-12")
        )
        assertEquals(
            "Authorization: Bearer <REDACTED>",
            CryptoAuth.redactSecrets("authorization:   bearer mySecretJwt.token")
        )
    }

    @Test
    fun signAndVerifyV2Envelope_succeedsForMasterKeyAndLegacyPinWithoutPlaintextLeakage() {
        CryptoAuth.clearKeyCache()
        val now = 1_797_300_000_000L
        val payload = JSONObject()
            .put("title", "SEAT LOCKED: Dune: Part Three (H15)")
            .put("message", "Theatre: PVR Palazzo\nPrice: ₹508")
            .put("click", "https://www.district.in/checkout/abc")
            .put("priority", 5)

        val envelopeJson = CryptoAuth.signEnvelope(
            payload = payload,
            secret = TEST_MASTER_KEY,
            nowMs = now
        )
        val envObj = JSONObject(envelopeJson)
        assertEquals(2, envObj.getInt("v"))
        assertEquals("AES-256-GCM+HMAC-SHA256", envObj.getString("alg"))
        assertEquals(now, envObj.getLong("ts"))
        assertEquals(32, envObj.getString("nonce").length)
        assertEquals(24, envObj.getString("iv").length)
        assertEquals(64, envObj.getString("sig").length)
        assertFalse(envObj.has("payload"))
        assertFalse(envelopeJson.contains("Dune"))
        assertFalse(envelopeJson.contains("Palazzo"))
        assertFalse(envelopeJson.contains("H15"))
        assertFalse(envelopeJson.contains("district.in"))

        val cache = NonceReplayCache()
        val result = CryptoAuth.verifyEnvelope(
            envelopeJson = envelopeJson,
            secret = TEST_MASTER_KEY,
            replayCache = cache,
            nowMs = now + 5_000L
        )
        assertTrue(result.valid)
        assertEquals(2, result.version)
        assertNotNull(result.payload)
        assertEquals("SEAT LOCKED: Dune: Part Three (H15)", result.payload!!.getString("title"))
        assertEquals("https://www.district.in/checkout/abc", result.payload!!.getString("click"))

        val (encK, macK) = CryptoAuth.deriveSubkeysV2(TEST_MASTER_KEY)
        assertEquals(32, encK.size)
        assertEquals(32, macK.size)
        assertFalse(encK.contentEquals(macK))

        // Legacy short passphrase / PIN works cleanly with v2 AES-GCM
        val legacyEnv = CryptoAuth.signEnvelope(JSONObject().put("cmd", "STOP"), secret = "482910", nowMs = now)
        val legacyRes = CryptoAuth.verifyEnvelope(legacyEnv, secret = "482910", nowMs = now)
        assertTrue(legacyRes.valid)
        assertEquals("STOP", legacyRes.payload!!.getString("cmd"))

        val key1 = CryptoAuth.deriveKeyBytes("482910")
        val key2 = CryptoAuth.deriveKeyBytes("482910")
        assertArrayEquals(key1, key2)
        assertEquals(32, key1.size)
    }

    @Test
    fun verifyEnvelope_rejectsTamperedCiphertextIvAndWrongKey() {
        val now = 1_797_300_000_000L
        val payload = JSONObject()
            .put("cmd", "STOP")
            .put("source", "android")

        val envelopeJson = CryptoAuth.signEnvelope(payload, secret = TEST_MASTER_KEY, nowMs = now)
        val tamperedCt = JSONObject(envelopeJson)
        val ct = tamperedCt.getString("ct")
        val flip = if (ct[0] == 'A') 'B' else 'A'
        tamperedCt.put("ct", flip + ct.substring(1))

        val tamperedRes = CryptoAuth.verifyEnvelope(tamperedCt.toString(), secret = TEST_MASTER_KEY, nowMs = now)
        assertFalse(tamperedRes.valid)
        assertTrue(tamperedRes.reason.contains("signature", ignoreCase = true))

        val tamperedIv = JSONObject(envelopeJson).put("iv", "00".repeat(12))
        assertFalse(CryptoAuth.verifyEnvelope(tamperedIv.toString(), secret = TEST_MASTER_KEY, nowMs = now).valid)

        val wrongKeyRes = CryptoAuth.verifyEnvelope(envelopeJson, secret = OTHER_MASTER_KEY, nowMs = now)
        assertFalse(wrongKeyRes.valid)
        assertTrue(wrongKeyRes.reason.contains("signature", ignoreCase = true))
    }

    @Test
    fun verifyEnvelope_rejectsReplayedNonceAndExpiredTimestamp() {
        val now = 1_797_300_000_000L
        val payload = JSONObject().put("title", "SEAT LOCKED")
        val envelopeJson = CryptoAuth.signEnvelope(payload, secret = TEST_MASTER_KEY, nowMs = now)

        val cache = NonceReplayCache(maxSize = 3)
        val first = CryptoAuth.verifyEnvelope(envelopeJson, secret = TEST_MASTER_KEY, replayCache = cache, nowMs = now + 10_000L)
        assertTrue(first.valid)

        // Exact same envelope replayed inside window must fail
        val replay = CryptoAuth.verifyEnvelope(envelopeJson, secret = TEST_MASTER_KEY, replayCache = cache, nowMs = now + 15_000L)
        assertFalse(replay.valid)
        assertTrue(replay.reason.contains("Replay", ignoreCase = true))

        // Timestamp outside +/- 180,000 ms window must fail
        val expiredOld = CryptoAuth.verifyEnvelope(envelopeJson, secret = TEST_MASTER_KEY, nowMs = now + 180_001L)
        assertFalse(expiredOld.valid)
        assertTrue(expiredOld.reason.contains("skew", ignoreCase = true))

        val expiredFuture = CryptoAuth.verifyEnvelope(envelopeJson, secret = TEST_MASTER_KEY, nowMs = now - 180_001L)
        assertFalse(expiredFuture.valid)
        assertTrue(expiredFuture.reason.contains("skew", ignoreCase = true))
    }

    @Test
    fun pqcProviderDispatch_exposesSupportedAndStubAlgorithms() {
        assertTrue(CryptoAuth.SUPPORTED_ALGORITHMS.containsAll(listOf("AES-256-GCM+HMAC-SHA256", "HMAC-SHA256")))
        assertTrue(
            CryptoAuth.REGISTERED_ALGORITHMS.containsAll(
                listOf("AES-256-GCM+HMAC-SHA256", "HMAC-SHA256", "ML-DSA-65", "ML-KEM-768+AES-256-GCM")
            )
        )

        val payload = JSONObject().put("msg", "hello")
        val mlDsaEx = assertThrows(UnsupportedOperationException::class.java) {
            CryptoAuth.signEnvelope(payload, secret = TEST_MASTER_KEY, alg = CryptoAuth.ALG_ML_DSA_65)
        }
        assertTrue(mlDsaEx.message!!.contains("PQC provider not yet enabled"))

        val mlKemEx = assertThrows(UnsupportedOperationException::class.java) {
            CryptoAuth.getProvider(CryptoAuth.ALG_ML_KEM_768_AES_GCM).verify(ByteArray(4), "00", TEST_MASTER_KEY)
        }
        assertTrue(mlKemEx.message!!.contains("PQC provider not yet enabled"))

        val pqcEnvelope = JSONObject()
            .put("v", 2)
            .put("alg", "ML-DSA-65")
            .put("ts", 1_797_300_000_000L)
            .put("nonce", "0123456789abcdef0123456789abcdef")
            .put("iv", "aabbccddeeff001122334455")
            .put("ct", "AAAA")
            .put("sig", "a".repeat(64))
            .toString()

        val pqcVerify = CryptoAuth.verifyEnvelope(pqcEnvelope, secret = TEST_MASTER_KEY, nowMs = 1_797_300_000_000L)
        assertFalse(pqcVerify.valid)
        assertTrue(pqcVerify.reason.contains("PQC provider not yet enabled"))

        val unknownEnvelope = JSONObject(pqcEnvelope).put("alg", "RSA-2048").toString()
        val unknownVerify = CryptoAuth.verifyEnvelope(unknownEnvelope, secret = TEST_MASTER_KEY, nowMs = 1_797_300_000_000L)
        assertFalse(unknownVerify.valid)
        assertTrue(unknownVerify.reason.contains("Unsupported algorithm"))
    }

    @Test
    fun crossPlatformGoldenV2AndLegacyV1Vectors_matchPythonAndFirefoxExtension() {
        val payload = JSONObject()
            .put("title", "SEAT LOCKED")
            .put("message", "PVR Palazzo ₹508")
            .put("click", "https://www.district.in/checkout/abc")
            .put("priority", 5)
            .put("tags", JSONArray(listOf("rotating_light", "ticket")))

        val signedV2 = CryptoAuth.signEnvelope(
            payload = payload,
            secret = TEST_MASTER_KEY,
            nowMs = 1_797_300_000_000L,
            nonce = "0123456789abcdef0123456789abcdef",
            iv = "aabbccddeeff001122334455"
        )
        assertEquals(GOLDEN_V2_ENV, signedV2)

        val verifiedV2 = CryptoAuth.verifyEnvelope(GOLDEN_V2_ENV, secret = TEST_MASTER_KEY, nowMs = 1_797_300_000_000L)
        assertTrue(verifiedV2.valid)
        assertEquals(2, verifiedV2.version)
        assertEquals("PVR Palazzo ₹508", verifiedV2.payload!!.getString("message"))

        // Legacy v1 golden vector
        val goldenV1 =
            """{"alg":"HMAC-SHA256","nonce":"0123456789abcdef0123456789abcdef","payload":{"click":"https://www.district.in/checkout/abc","message":"PVR Palazzo ₹508","priority":5,"tags":["rotating_light","ticket"],"title":"SEAT LOCKED"},"sig":"047d02f3292acfe7f35ede429ed908c36d70dbb951bedc73169dacc081e22cd2","ts":1797300000000,"v":1}"""

        val signedV1 = CryptoAuth.signEnvelope(
            payload = payload,
            secret = "482910",
            version = CryptoAuth.ENVELOPE_VERSION_V1,
            nowMs = 1_797_300_000_000L,
            nonce = "0123456789abcdef0123456789abcdef"
        )
        assertEquals(goldenV1, signedV1)

        val verifiedV1 = CryptoAuth.verifyEnvelope(goldenV1, secret = "482910", nowMs = 1_797_300_000_000L)
        assertTrue(verifiedV1.valid)
        assertEquals(1, verifiedV1.version)
        assertEquals("PVR Palazzo ₹508", verifiedV1.payload!!.getString("message"))
    }

    @Test
    fun strictV2Only_rejectsLegacyV1ForMasterKeysAndAllowsExplicitOptOut() {
        val now = 1_797_300_000_000L
        val payload = JSONObject().put("title", "SEAT LOCKED")
        val v1WithMaster = CryptoAuth.signEnvelope(
            payload = payload,
            secret = TEST_MASTER_KEY,
            version = CryptoAuth.ENVELOPE_VERSION_V1,
            nowMs = now
        )
        // dtk_ 256-bit key defaults strictV2Only = true -> rejects v1
        val rejectedDefault = CryptoAuth.verifyEnvelope(v1WithMaster, secret = TEST_MASTER_KEY, nowMs = now)
        assertFalse(rejectedDefault.valid)
        assertTrue(rejectedDefault.reason.contains("Strict v2", ignoreCase = true))

        // Explicit opt-out allows legacy v1 temporarily
        val allowedOptOut = CryptoAuth.verifyEnvelope(
            v1WithMaster,
            secret = TEST_MASTER_KEY,
            nowMs = now,
            strictV2Only = false
        )
        assertTrue(allowedOptOut.valid)

        // Legacy passphrase defaults strictV2Only = false, but explicit strictV2Only = true rejects v1
        val v1WithPin = CryptoAuth.signEnvelope(
            payload = payload,
            secret = "482910",
            version = CryptoAuth.ENVELOPE_VERSION_V1,
            nowMs = now
        )
        assertTrue(CryptoAuth.verifyEnvelope(v1WithPin, secret = "482910", nowMs = now).valid)
        assertFalse(
            CryptoAuth.verifyEnvelope(v1WithPin, secret = "482910", nowMs = now, strictV2Only = true).valid
        )
    }

    @Test
    fun algorithmWhitelistAndContextBinding_preventDowngradeAndCrossChannelReplay() {
        val now = 1_797_300_000_000L
        val payload = JSONObject().put("title", "SEAT LOCKED")
        val validV2 = CryptoAuth.signEnvelope(
            payload = payload,
            secret = TEST_MASTER_KEY,
            nowMs = now,
            topic = "my-alert-topic",
            channel = "ntfy-alert"
        )
        val envObj = JSONObject(validV2)
        assertTrue(envObj.has("ctx"))
        assertEquals(CryptoAuth.computeContextTag("my-alert-topic", "ntfy-alert"), envObj.getString("ctx"))
        assertFalse(validV2.contains("my-alert-topic"))
        assertFalse(validV2.contains("ntfy-alert"))

        val algNone = JSONObject(validV2).put("alg", "none").toString()
        val noneRes = CryptoAuth.verifyEnvelope(algNone, secret = TEST_MASTER_KEY, nowMs = now)
        assertFalse(noneRes.valid)
        assertTrue(noneRes.reason.contains("none", ignoreCase = true))

        val okCtx = CryptoAuth.verifyEnvelope(
            validV2,
            secret = TEST_MASTER_KEY,
            nowMs = now,
            expectedTopic = "my-alert-topic",
            expectedChannel = "ntfy-alert",
            requireContextBinding = true
        )
        assertTrue(okCtx.valid)

        val wrongChannel = CryptoAuth.verifyEnvelope(
            validV2,
            secret = TEST_MASTER_KEY,
            nowMs = now,
            expectedTopic = "my-alert-topic",
            expectedChannel = "remote-cmd",
            requireContextBinding = true
        )
        assertFalse(wrongChannel.valid)
        assertTrue(wrongChannel.reason.contains("context", ignoreCase = true))

        val wrongTopic = CryptoAuth.verifyEnvelope(
            validV2,
            secret = TEST_MASTER_KEY,
            nowMs = now,
            expectedTopic = "other-topic",
            expectedChannel = "ntfy-alert"
        )
        assertFalse(wrongTopic.valid)

        // Missing ctx when requireContextBinding = true fails
        val unbound = CryptoAuth.signEnvelope(payload = payload, secret = TEST_MASTER_KEY, nowMs = now)
        assertFalse(
            CryptoAuth.verifyEnvelope(
                unbound,
                secret = TEST_MASTER_KEY,
                nowMs = now,
                expectedTopic = "my-alert-topic",
                expectedChannel = "ntfy-alert",
                requireContextBinding = true
            ).valid
        )
        assertFalse(
            CryptoAuth.verifyEnvelope(
                unbound,
                secret = TEST_MASTER_KEY,
                nowMs = now,
                requireContextBinding = true
            ).valid
        )
    }

    @Test
    fun hardening_rejectsVersionTruncationInvalidUtf8NonStringCoercionAndUrlUserinfo() {
        val now = 1_797_300_000_000L
        val truncatedV2 = (1L shl 32) + 2L

        // Reject Long -> Int truncation in parsePairingPayload and verifyEnvelope
        val badPairingVer = JSONObject().put("v", truncatedV2).put("key", TEST_MASTER_KEY).toString()
        assertThrows(IllegalArgumentException::class.java) {
            CryptoAuth.parsePairingPayload(badPairingVer)
        }
        val validV2 = CryptoAuth.signEnvelope(JSONObject().put("title", "OK"), TEST_MASTER_KEY, nowMs = now)
        val badEnvVer = JSONObject(validV2).put("v", truncatedV2).toString()
        assertFalse(CryptoAuth.verifyEnvelope(badEnvVer, secret = TEST_MASTER_KEY, nowMs = now).valid)

        // Reject non-string JSON coercion in parsePairingPayload
        assertThrows(IllegalArgumentException::class.java) {
            CryptoAuth.parsePairingPayload(JSONObject().put("v", 2).put("key", 123456).toString())
        }
        assertNull(
            CryptoAuth.parsePairingPayload(
                JSONObject().put("v", 2).put("key", TEST_MASTER_KEY).put("topic", 999).toString()
            ).topic
        )
        assertNull(
            CryptoAuth.parsePairingPayload(
                JSONObject().put("v", 2).put("key", TEST_MASTER_KEY).put("server", 999).toString()
            ).server
        )

        // Reject URL userinfo (including empty @) and invalid port
        for (badUrl in listOf(
            "https://user:pass@ntfy.sh",
            "https://user@ntfy.sh",
            "https://@ntfy.sh",
            "https://:@ntfy.sh",
            "https://ntfy.sh:99999",
            "https://ntfy.sh\\@evil.com"
        )) {
            assertFalse("Expected reject: $badUrl", CryptoAuth.isStrictHttpsUrl(badUrl))
            assertThrows(IllegalArgumentException::class.java) {
                CryptoAuth.parsePairingPayload(
                    JSONObject().put("v", 2).put("key", TEST_MASTER_KEY).put("server", badUrl).toString()
                )
            }
        }
        assertTrue(CryptoAuth.isStrictHttpsUrl("https://ntfy.sh"))

        // Reject negative maxClockSkewMs & handle Long.MAX_VALUE without overflow
        assertFalse(CryptoAuth.verifyEnvelope(validV2, secret = TEST_MASTER_KEY, nowMs = now, maxClockSkewMs = -1L).valid)
        assertFalse(CryptoAuth.verifyEnvelope(validV2, secret = TEST_MASTER_KEY, nowMs = Long.MIN_VALUE).valid)

        // Reject invalid UTF-8 bytes inside decrypted AES-256-GCM payload
        val invalidUtf8Bytes = byteArrayOf(0xFF.toByte(), 0xFE.toByte(), 0xC0.toByte(), 0xAF.toByte())
        val nonce = "0123456789abcdef0123456789abcdef"
        val ivHex = "aabbccddeeff001122334455"
        val ivBytes = ivHex.chunked(2).map { it.toInt(16).toByte() }.toByteArray()
        val aad = "2|${CryptoAuth.ALG_AES_GCM_HMAC_SHA256}|$now|$nonce".toByteArray(Charsets.UTF_8)
        val (encKey, _) = CryptoAuth.deriveSubkeysV2(TEST_MASTER_KEY)
        val cipher = javax.crypto.Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(
            javax.crypto.Cipher.ENCRYPT_MODE,
            javax.crypto.spec.SecretKeySpec(encKey, "AES"),
            javax.crypto.spec.GCMParameterSpec(128, ivBytes)
        )
        cipher.updateAAD(aad)
        val ctB64 = java.util.Base64.getEncoder().encodeToString(cipher.doFinal(invalidUtf8Bytes))
        val macInput = "2|${CryptoAuth.ALG_AES_GCM_HMAC_SHA256}|$now|$nonce|$ivHex|$ctB64"
        val sig = CryptoAuth.getProvider(CryptoAuth.ALG_AES_GCM_HMAC_SHA256)
            .sign(macInput.toByteArray(Charsets.UTF_8), TEST_MASTER_KEY)
        val invalidUtf8Env = JSONObject()
            .put("v", 2)
            .put("alg", CryptoAuth.ALG_AES_GCM_HMAC_SHA256)
            .put("ts", now)
            .put("nonce", nonce)
            .put("iv", ivHex)
            .put("ct", ctB64)
            .put("sig", sig)
            .toString()
        val utf8Res = CryptoAuth.verifyEnvelope(invalidUtf8Env, secret = TEST_MASTER_KEY, nowMs = now)
        assertFalse(utf8Res.valid)
        assertTrue(utf8Res.reason.contains("UTF-8", ignoreCase = true))
    }

    @Test
    fun subkeyLruCache_boundsEntriesAt16PreservesGoldenVectorAndClearsCleanly() {
        CryptoAuth.clearKeyCache()
        assertEquals(0, CryptoAuth.subkeyCacheSizeForTesting())

        val (encCold, macCold) = CryptoAuth.deriveSubkeysV2(TEST_MASTER_KEY)
        assertEquals(1, CryptoAuth.subkeyCacheSizeForTesting())
        val (encWarm, macWarm) = CryptoAuth.deriveSubkeysV2(TEST_MASTER_KEY)
        assertArrayEquals(encCold, encWarm)
        assertArrayEquals(macCold, macWarm)
        assertEquals(1, CryptoAuth.subkeyCacheSizeForTesting())

        val verifiedWarm = CryptoAuth.verifyEnvelope(GOLDEN_V2_ENV, secret = TEST_MASTER_KEY, nowMs = 1_797_300_000_000L)
        assertTrue(verifiedWarm.valid)

        // Inserting 20 distinct keys caps the LRU cache at 16 entries.
        for (i in 1..20) {
            val hex = i.toString(16).padStart(64, '0')
            CryptoAuth.deriveSubkeysV2("dtk_$hex")
        }
        assertEquals(16, CryptoAuth.subkeyCacheSizeForTesting())

        CryptoAuth.clearKeyCache()
        assertEquals(0, CryptoAuth.subkeyCacheSizeForTesting())

        val verifiedAfterClear = CryptoAuth.verifyEnvelope(GOLDEN_V2_ENV, secret = TEST_MASTER_KEY, nowMs = 1_797_300_000_000L)
        assertTrue(verifiedAfterClear.valid)
        assertEquals(1, CryptoAuth.subkeyCacheSizeForTesting())
    }
}
