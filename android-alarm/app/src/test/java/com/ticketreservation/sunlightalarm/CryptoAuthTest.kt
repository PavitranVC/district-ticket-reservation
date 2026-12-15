package com.ticketreservation.sunlightalarm

import org.json.JSONObject
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

class CryptoAuthTest {

    @Test
    fun signAndVerifyEnvelope_succeedsForValidPayloadAndCachesKey() {
        CryptoAuth.clearKeyCache()
        val now = 1_797_300_000_000L
        val payload = JSONObject()
            .put("title", "SEAT LOCKED: Dune: Part Three (H15)")
            .put("message", "Theatre: PVR Palazzo\nPrice: ₹508")
            .put("click", "https://www.district.in/checkout/abc")
            .put("priority", 5)

        val envelopeJson = CryptoAuth.signEnvelope(
            payload = payload,
            secret = "482910",
            nowMs = now
        )
        val envObj = JSONObject(envelopeJson)
        assertEquals(1, envObj.getInt("v"))
        assertEquals("HMAC-SHA256", envObj.getString("alg"))
        assertEquals(now, envObj.getLong("ts"))
        assertEquals(32, envObj.getString("nonce").length)
        assertEquals(64, envObj.getString("sig").length)

        val cache = NonceReplayCache()
        val result = CryptoAuth.verifyEnvelope(
            envelopeJson = envelopeJson,
            secret = "482910",
            replayCache = cache,
            nowMs = now + 5_000L
        )
        assertTrue(result.valid)
        assertNotNull(result.payload)
        assertEquals("SEAT LOCKED: Dune: Part Three (H15)", result.payload!!.getString("title"))
        assertEquals("https://www.district.in/checkout/abc", result.payload!!.getString("click"))

        // Cached PBKDF2 derivation matches cold derivation
        val key1 = CryptoAuth.deriveKeyBytes("482910")
        val key2 = CryptoAuth.deriveKeyBytes("482910")
        assertArrayEquals(key1, key2)
        assertEquals(32, key1.size)
    }

    @Test
    fun verifyEnvelope_rejectsTamperedPayloadAndWrongPin() {
        val now = 1_797_300_000_000L
        val payload = JSONObject()
            .put("cmd", "STOP")
            .put("source", "android")

        val envelopeJson = CryptoAuth.signEnvelope(payload, secret = "482910", nowMs = now)
        val tampered = JSONObject(envelopeJson)
        tampered.getJSONObject("payload").put("cmd", "RESUME")

        val tamperedRes = CryptoAuth.verifyEnvelope(tampered.toString(), secret = "482910", nowMs = now)
        assertFalse(tamperedRes.valid)
        assertTrue(tamperedRes.reason.contains("signature", ignoreCase = true))

        val wrongPinRes = CryptoAuth.verifyEnvelope(envelopeJson, secret = "999999", nowMs = now)
        assertFalse(wrongPinRes.valid)
        assertTrue(wrongPinRes.reason.contains("signature", ignoreCase = true))
    }

    @Test
    fun verifyEnvelope_rejectsReplayedNonceAndExpiredTimestamp() {
        val now = 1_797_300_000_000L
        val payload = JSONObject().put("title", "SEAT LOCKED")
        val envelopeJson = CryptoAuth.signEnvelope(payload, secret = "654321", nowMs = now)

        val cache = NonceReplayCache(maxSize = 3)
        val first = CryptoAuth.verifyEnvelope(envelopeJson, secret = "654321", replayCache = cache, nowMs = now + 10_000L)
        assertTrue(first.valid)

        // Exact same envelope replayed inside window must fail
        val replay = CryptoAuth.verifyEnvelope(envelopeJson, secret = "654321", replayCache = cache, nowMs = now + 15_000L)
        assertFalse(replay.valid)
        assertTrue(replay.reason.contains("Replay", ignoreCase = true))

        // Timestamp outside +/- 180,000 ms window must fail
        val expiredOld = CryptoAuth.verifyEnvelope(envelopeJson, secret = "654321", nowMs = now + 180_001L)
        assertFalse(expiredOld.valid)
        assertTrue(expiredOld.reason.contains("skew", ignoreCase = true))

        val expiredFuture = CryptoAuth.verifyEnvelope(envelopeJson, secret = "654321", nowMs = now - 180_001L)
        assertFalse(expiredFuture.valid)
        assertTrue(expiredFuture.reason.contains("skew", ignoreCase = true))
    }

    @Test
    fun pqcProviderDispatch_exposesSupportedAndStubAlgorithms() {
        assertTrue(CryptoAuth.SUPPORTED_ALGORITHMS.contains("HMAC-SHA256"))
        assertTrue(CryptoAuth.REGISTERED_ALGORITHMS.containsAll(listOf("HMAC-SHA256", "ML-DSA-65", "ML-KEM-768+AES-256-GCM")))

        val payload = JSONObject().put("msg", "hello")
        val mlDsaEx = assertThrows(UnsupportedOperationException::class.java) {
            CryptoAuth.signEnvelope(payload, secret = "482910", alg = CryptoAuth.ALG_ML_DSA_65)
        }
        assertTrue(mlDsaEx.message!!.contains("PQC provider not yet enabled"))

        val mlKemEx = assertThrows(UnsupportedOperationException::class.java) {
            CryptoAuth.getProvider(CryptoAuth.ALG_ML_KEM_768_AES_GCM).verify(ByteArray(4), "00", "482910")
        }
        assertTrue(mlKemEx.message!!.contains("PQC provider not yet enabled"))

        val pqcEnvelope = JSONObject()
            .put("v", 1)
            .put("alg", "ML-DSA-65")
            .put("ts", 1_797_300_000_000L)
            .put("nonce", "0123456789abcdef0123456789abcdef")
            .put("payload", payload)
            .put("sig", "a".repeat(64))
            .toString()

        val pqcVerify = CryptoAuth.verifyEnvelope(pqcEnvelope, secret = "482910", nowMs = 1_797_300_000_000L)
        assertFalse(pqcVerify.valid)
        assertTrue(pqcVerify.reason.contains("PQC provider not yet enabled"))

        val unknownEnvelope = JSONObject(pqcEnvelope).put("alg", "RSA-2048").toString()
        val unknownVerify = CryptoAuth.verifyEnvelope(unknownEnvelope, secret = "482910", nowMs = 1_797_300_000_000L)
        assertFalse(unknownVerify.valid)
        assertTrue(unknownVerify.reason.contains("Unsupported algorithm"))
    }

    @Test
    fun crossPlatformGoldenVector_matchesPythonAndFirefoxExtension() {
        val goldenEnv =
            """{"alg":"HMAC-SHA256","nonce":"0123456789abcdef0123456789abcdef","payload":{"click":"https://www.district.in/checkout/abc","message":"PVR Palazzo ₹508","priority":5,"tags":["rotating_light","ticket"],"title":"SEAT LOCKED"},"sig":"047d02f3292acfe7f35ede429ed908c36d70dbb951bedc73169dacc081e22cd2","ts":1797300000000,"v":1}"""

        val payload = JSONObject()
            .put("title", "SEAT LOCKED")
            .put("message", "PVR Palazzo ₹508")
            .put("click", "https://www.district.in/checkout/abc")
            .put("priority", 5)
            .put("tags", org.json.JSONArray(listOf("rotating_light", "ticket")))

        val signed = CryptoAuth.signEnvelope(
            payload = payload,
            secret = "482910",
            nowMs = 1_797_300_000_000L,
            nonce = "0123456789abcdef0123456789abcdef"
        )
        assertEquals(goldenEnv, signed)

        val verified = CryptoAuth.verifyEnvelope(goldenEnv, secret = "482910", nowMs = 1_797_300_000_000L)
        assertTrue(verified.valid)
        assertEquals("PVR Palazzo ₹508", verified.payload!!.getString("message"))
    }
}
