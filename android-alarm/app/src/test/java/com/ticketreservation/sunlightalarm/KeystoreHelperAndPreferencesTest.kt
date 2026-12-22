package com.ticketreservation.sunlightalarm

import android.content.SharedPreferences
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test
import java.security.GeneralSecurityException

class KeystoreHelperAndPreferencesTest {

    companion object {
        private const val TEST_MASTER_KEY =
            "dtk_0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    }

    private class InMemorySharedPreferences : SharedPreferences {
        private val data = LinkedHashMap<String, Any?>()

        override fun getAll(): MutableMap<String, *> = LinkedHashMap(data)

        override fun getString(key: String?, defValue: String?): String? =
            (data[key] as? String) ?: defValue

        @Suppress("UNCHECKED_CAST")
        override fun getStringSet(key: String?, defValues: MutableSet<String>?): MutableSet<String>? =
            (data[key] as? MutableSet<String>)?.let { LinkedHashSet(it) } ?: defValues

        override fun getInt(key: String?, defValue: Int): Int =
            (data[key] as? Int) ?: defValue

        override fun getLong(key: String?, defValue: Long): Long =
            (data[key] as? Long) ?: defValue

        override fun getFloat(key: String?, defValue: Float): Float =
            (data[key] as? Float) ?: defValue

        override fun getBoolean(key: String?, defValue: Boolean): Boolean =
            (data[key] as? Boolean) ?: defValue

        override fun contains(key: String?): Boolean = data.containsKey(key)

        override fun edit(): SharedPreferences.Editor = object : SharedPreferences.Editor {
            private var clearRequested = false
            private val pending = LinkedHashMap<String, Any?>()
            private val removals = LinkedHashSet<String>()

            override fun putString(key: String?, value: String?): SharedPreferences.Editor = apply {
                if (key != null) {
                    removals.remove(key)
                    pending[key] = value
                }
            }

            override fun putStringSet(key: String?, values: MutableSet<String>?): SharedPreferences.Editor = apply {
                if (key != null) {
                    removals.remove(key)
                    pending[key] = values?.let { LinkedHashSet(it) }
                }
            }

            override fun putInt(key: String?, value: Int): SharedPreferences.Editor = apply {
                if (key != null) {
                    removals.remove(key)
                    pending[key] = value
                }
            }

            override fun putLong(key: String?, value: Long): SharedPreferences.Editor = apply {
                if (key != null) {
                    removals.remove(key)
                    pending[key] = value
                }
            }

            override fun putFloat(key: String?, value: Float): SharedPreferences.Editor = apply {
                if (key != null) {
                    removals.remove(key)
                    pending[key] = value
                }
            }

            override fun putBoolean(key: String?, value: Boolean): SharedPreferences.Editor = apply {
                if (key != null) {
                    removals.remove(key)
                    pending[key] = value
                }
            }

            override fun remove(key: String?): SharedPreferences.Editor = apply {
                if (key != null) {
                    pending.remove(key)
                    removals.add(key)
                }
            }

            override fun clear(): SharedPreferences.Editor = apply {
                clearRequested = true
                pending.clear()
                removals.clear()
            }

            override fun commit(): Boolean {
                apply()
                return true
            }

            override fun apply() {
                if (clearRequested) {
                    data.clear()
                }
                for (k in removals) {
                    data.remove(k)
                }
                for ((k, v) in pending) {
                    if (v == null) {
                        data.remove(k)
                    } else {
                        data[k] = v
                    }
                }
            }
        }

        override fun registerOnSharedPreferenceChangeListener(
            listener: SharedPreferences.OnSharedPreferenceChangeListener?
        ) = Unit

        override fun unregisterOnSharedPreferenceChangeListener(
            listener: SharedPreferences.OnSharedPreferenceChangeListener?
        ) = Unit
    }

    @Test
    fun aesGcmSecretKeyWrapper_encryptsRandomlyDecryptsAndRejectsTampering() {
        val wrapper1 = AesGcmSecretKeyWrapper.generateRandom()
        val wrapper2 = AesGcmSecretKeyWrapper.generateRandom()

        val wrappedA = wrapper1.encrypt(TEST_MASTER_KEY)
        val wrappedB = wrapper1.encrypt(TEST_MASTER_KEY)

        assertTrue(wrapper1.isWrapped(wrappedA))
        assertTrue(wrappedA.startsWith(KeystoreCipherCodec.PREFIX))
        assertFalse(wrappedA.contains(TEST_MASTER_KEY))
        assertFalse(wrappedA.contains("dtk_"))
        assertNotEquals("Randomized IV must produce distinct ciphertexts", wrappedA, wrappedB)
        assertEquals(TEST_MASTER_KEY, wrapper1.decrypt(wrappedA))
        assertEquals(TEST_MASTER_KEY, wrapper1.decrypt(wrappedB))

        // Different key fails GCM tag verification
        assertThrows(GeneralSecurityException::class.java) {
            wrapper2.decrypt(wrappedA)
        }

        // Tampered ciphertext fails GCM tag verification
        val tampered = wrappedA.dropLast(2) + if (wrappedA.endsWith("AA")) "BB" else "AA"
        assertThrows(GeneralSecurityException::class.java) {
            wrapper1.decrypt(tampered)
        }
    }

    @Test
    fun alarmPreferences_wrapsAuthKeyAtRestAndMigratesLegacyPlaintext() {
        val wrapper = AesGcmSecretKeyWrapper.generateRandom()
        val sp = InMemorySharedPreferences()

        val stored = AlarmPreferences.setAuthKey(sp, "  ${TEST_MASTER_KEY.uppercase()} ", wrapper)
        assertEquals(TEST_MASTER_KEY, stored)

        val rawAtRest = sp.getString(AlarmPreferences.KEY_AUTH_KEY, null)
        assertTrue(wrapper.isWrapped(rawAtRest))
        assertFalse(rawAtRest!!.contains(TEST_MASTER_KEY))
        assertNull("Legacy plaintext remote_pin must not remain on disk", sp.getString(AlarmPreferences.KEY_REMOTE_PIN, null))
        assertEquals(TEST_MASTER_KEY, AlarmPreferences.getAuthKey(sp, wrapper))

        // Simulate upgrade from legacy plaintext stored under remote_pin only
        val legacySp = InMemorySharedPreferences()
        legacySp.edit().putString(AlarmPreferences.KEY_REMOTE_PIN, TEST_MASTER_KEY.uppercase()).commit()

        val migrated = AlarmPreferences.getAuthKey(legacySp, wrapper)
        assertEquals(TEST_MASTER_KEY, migrated)
        val upgradedRaw = legacySp.getString(AlarmPreferences.KEY_AUTH_KEY, null)
        assertTrue("Legacy key must auto-migrate to wrapped storage on read", wrapper.isWrapped(upgradedRaw))
        assertNull(legacySp.getString(AlarmPreferences.KEY_REMOTE_PIN, null))
        assertEquals(TEST_MASTER_KEY, AlarmPreferences.getAuthKey(legacySp, wrapper))
    }

    @Test
    fun alarmPreferences_handlesCorruptWrappedKeyFailClosedAndKeystoreUnavailableFallback() {
        val wrapper = AesGcmSecretKeyWrapper.generateRandom()
        val sp = InMemorySharedPreferences()
        sp.edit().putString(AlarmPreferences.KEY_AUTH_KEY, "ks1:AAAA:BBBB").commit()

        assertEquals(
            "Corrupt wrapped key must fail closed rather than crash",
            "",
            AlarmPreferences.getAuthKey(sp, wrapper)
        )
        assertTrue(
            "hasStoredAuthKey must stay true when wrapped key fails to unwrap",
            AlarmPreferences.hasStoredAuthKey(sp)
        )

        val brokenWrapper = object : SecretKeyWrapper {
            override fun encrypt(plaintext: String): String {
                throw GeneralSecurityException("Simulated Keystore unavailable")
            }

            override fun decrypt(ciphertext: String): String {
                throw GeneralSecurityException("Simulated Keystore unavailable")
            }

            override fun isWrapped(value: String?): Boolean = KeystoreCipherCodec.isWrapped(value)
        }
        val fallbackSp = InMemorySharedPreferences()
        val saved = AlarmPreferences.setAuthKey(fallbackSp, TEST_MASTER_KEY, brokenWrapper)
        assertEquals(TEST_MASTER_KEY, saved)
        assertEquals(TEST_MASTER_KEY, AlarmPreferences.getAuthKey(fallbackSp, brokenWrapper))

        val strictSp = InMemorySharedPreferences()
        assertThrows(IllegalStateException::class.java) {
            AlarmPreferences.setAuthKey(
                strictSp,
                TEST_MASTER_KEY,
                brokenWrapper,
                allowPlaintextFallback = false
            )
        }
        assertNull("Strict mode must never write plaintext auth_key on Keystore failure", strictSp.getString(AlarmPreferences.KEY_AUTH_KEY, null))
        assertFalse(AlarmPreferences.hasStoredAuthKey(strictSp))
    }

    @Test
    fun adbPairingReceiver_enforcesShellOrRootUidOnApi34Plus() {
        assertTrue(AdbPairingReceiver.isAuthorizedSenderUid(33, 10123))
        assertTrue(AdbPairingReceiver.isAuthorizedSenderUid(34, android.os.Process.SHELL_UID))
        assertTrue(AdbPairingReceiver.isAuthorizedSenderUid(35, android.os.Process.ROOT_UID))
        assertFalse(AdbPairingReceiver.isAuthorizedSenderUid(34, 10123))
        assertFalse(AdbPairingReceiver.isAuthorizedSenderUid(35, -1))
    }

    @Test
    fun strictV2Only_defaultsTrueForMasterKeyAndFalseForLegacyPinWithExplicitOverride() {
        val wrapper = AesGcmSecretKeyWrapper.generateRandom()

        val masterSp = InMemorySharedPreferences()
        AlarmPreferences.setAuthKey(masterSp, TEST_MASTER_KEY, wrapper)
        assertTrue("dtk_ master key must default to strictV2Only=true", AlarmPreferences.isStrictV2Only(masterSp, wrapper))

        AlarmPreferences.setStrictV2Only(masterSp, false)
        assertFalse(AlarmPreferences.isStrictV2Only(masterSp, wrapper))

        val legacySp = InMemorySharedPreferences()
        AlarmPreferences.setAuthKey(legacySp, "482910", wrapper)
        assertFalse("Legacy PIN must default to strictV2Only=false", AlarmPreferences.isStrictV2Only(legacySp, wrapper))

        AlarmPreferences.setStrictV2Only(legacySp, true)
        assertTrue(AlarmPreferences.isStrictV2Only(legacySp, wrapper))
    }

    @Test
    fun alarmPreferences_persistsStrictHttpsNtfyServerAndWrapsNtfyTokenFailClosed() {
        val wrapper = AesGcmSecretKeyWrapper.generateRandom()
        val sp = InMemorySharedPreferences()

        assertEquals(AlarmPreferences.DEFAULT_SERVER, AlarmPreferences.getNtfyServer(sp))
        assertEquals("https://ntfy.example.org:8443", AlarmPreferences.setNtfyServer(sp, " https://ntfy.example.org:8443/ "))
        assertEquals("https://ntfy.example.org:8443", AlarmPreferences.getNtfyServer(sp))

        // Invalid or non-HTTPS server falls back to DEFAULT_SERVER
        assertEquals(AlarmPreferences.DEFAULT_SERVER, AlarmPreferences.setNtfyServer(sp, "http://ntfy.example.org"))
        assertEquals(AlarmPreferences.DEFAULT_SERVER, AlarmPreferences.getNtfyServer(sp))
        sp.edit().putString(AlarmPreferences.KEY_NTFY_SERVER, "https://user:pass@ntfy.example.org").commit()
        assertEquals(AlarmPreferences.DEFAULT_SERVER, AlarmPreferences.getNtfyServer(sp))

        // ntfy_token Keystore wrapping
        assertFalse(AlarmPreferences.hasStoredNtfyToken(sp))
        assertEquals("tk_priv_abc123", AlarmPreferences.setNtfyToken(sp, "  tk_priv_abc123  ", wrapper))
        assertTrue(AlarmPreferences.hasStoredNtfyToken(sp))
        val rawTokenAtRest = sp.getString(AlarmPreferences.KEY_NTFY_TOKEN, null)
        assertTrue(wrapper.isWrapped(rawTokenAtRest))
        assertFalse(rawTokenAtRest!!.contains("tk_priv_abc123"))
        assertEquals("tk_priv_abc123", AlarmPreferences.getNtfyToken(sp, wrapper))

        // Reject whitespace / CRLF injection in token
        assertThrows(IllegalArgumentException::class.java) {
            AlarmPreferences.setNtfyToken(sp, "tk_bad\nX-Evil: 1", wrapper)
        }

        // Plaintext token migrates to wrapped storage on read
        val plainSp = InMemorySharedPreferences()
        plainSp.edit().putString(AlarmPreferences.KEY_NTFY_TOKEN, "tk_legacy_999").commit()
        assertEquals("tk_legacy_999", AlarmPreferences.getNtfyToken(plainSp, wrapper))
        assertTrue(wrapper.isWrapped(plainSp.getString(AlarmPreferences.KEY_NTFY_TOKEN, null)))

        // Corrupt wrapped token fails closed while hasStoredNtfyToken remains true
        val corruptSp = InMemorySharedPreferences()
        corruptSp.edit().putString(AlarmPreferences.KEY_NTFY_TOKEN, "ks1:AAAA:BBBB").commit()
        assertEquals("", AlarmPreferences.getNtfyToken(corruptSp, wrapper))
        assertTrue(AlarmPreferences.hasStoredNtfyToken(corruptSp))

        // Strict mode refuses plaintext fallback when Keystore fails
        val brokenWrapper = object : SecretKeyWrapper {
            override fun encrypt(plaintext: String): String {
                throw GeneralSecurityException("Simulated Keystore failure")
            }

            override fun decrypt(ciphertext: String): String {
                throw GeneralSecurityException("Simulated Keystore failure")
            }

            override fun isWrapped(value: String?): Boolean = KeystoreCipherCodec.isWrapped(value)
        }
        val strictSp = InMemorySharedPreferences()
        assertThrows(IllegalStateException::class.java) {
            AlarmPreferences.setNtfyToken(strictSp, "tk_secret_nope", brokenWrapper, allowPlaintextFallback = false)
        }
        assertNull(strictSp.getString(AlarmPreferences.KEY_NTFY_TOKEN, null))
        assertFalse(AlarmPreferences.hasStoredNtfyToken(strictSp))

        AlarmPreferences.clearNtfyToken(sp)
        assertFalse(AlarmPreferences.hasStoredNtfyToken(sp))
        assertEquals("", AlarmPreferences.getNtfyToken(sp, wrapper))
    }

    @Test
    fun applyPairingPayload_resetsServerAndTokenOnJsonAndPreservesOnBareKey() {
        val wrapper = AesGcmSecretKeyWrapper.generateRandom()
        val sp = InMemorySharedPreferences()
        val keyA = TEST_MASTER_KEY
        val keyB = "dtk_fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"
        val keyC = "dtk_1111111111111111222222222222222233333333333333334444444444444444"

        // 1. JSON pairing to custom server + Bearer token
        AlarmPreferences.applyPairingPayload(
            sp = sp,
            key = keyA,
            server = "https://priv.example.org/",
            ntfyToken = "tk_priv_old",
            isJsonPayload = true,
            wrapper = wrapper
        )
        assertEquals(keyA, AlarmPreferences.getAuthKey(sp, wrapper))
        assertEquals("https://priv.example.org", AlarmPreferences.getNtfyServer(sp))
        assertEquals("tk_priv_old", AlarmPreferences.getNtfyToken(sp, wrapper))

        // 2. JSON re-pairing omitting server and ntfy_token must reset server to DEFAULT_SERVER and clear token
        AlarmPreferences.applyPairingPayload(
            sp = sp,
            key = keyB,
            server = null,
            ntfyToken = null,
            isJsonPayload = true,
            wrapper = wrapper
        )
        assertEquals(keyB, AlarmPreferences.getAuthKey(sp, wrapper))
        assertEquals(AlarmPreferences.DEFAULT_SERVER, sp.getString(AlarmPreferences.KEY_NTFY_SERVER, null))
        assertEquals(AlarmPreferences.DEFAULT_SERVER, AlarmPreferences.getNtfyServer(sp))
        assertFalse(AlarmPreferences.hasStoredNtfyToken(sp))
        assertEquals("", AlarmPreferences.getNtfyToken(sp, wrapper))

        // 3. JSON re-pairing to the same custom server without token must still clear stale token
        AlarmPreferences.setNtfyServer(sp, "https://priv.example.org")
        AlarmPreferences.setNtfyToken(sp, "tk_stale_same_server", wrapper)
        AlarmPreferences.applyPairingPayload(
            sp = sp,
            key = keyC,
            server = "https://priv.example.org",
            ntfyToken = null,
            isJsonPayload = true,
            wrapper = wrapper
        )
        assertEquals("https://priv.example.org", AlarmPreferences.getNtfyServer(sp))
        assertFalse(AlarmPreferences.hasStoredNtfyToken(sp))

        // 4. Bare dtk_ key paste preserves existing custom server and Bearer token
        AlarmPreferences.setNtfyToken(sp, "tk_keep_bare", wrapper)
        AlarmPreferences.applyPairingPayload(
            sp = sp,
            key = keyA,
            server = null,
            ntfyToken = null,
            isJsonPayload = false,
            wrapper = wrapper
        )
        assertEquals(keyA, AlarmPreferences.getAuthKey(sp, wrapper))
        assertEquals("https://priv.example.org", AlarmPreferences.getNtfyServer(sp))
        assertEquals("tk_keep_bare", AlarmPreferences.getNtfyToken(sp, wrapper))

        // 5. Bare key with explicit changed server and no token clears old server's token
        AlarmPreferences.applyPairingPayload(
            sp = sp,
            key = keyB,
            server = "https://other.example.org",
            ntfyToken = null,
            isJsonPayload = false,
            wrapper = wrapper
        )
        assertEquals("https://other.example.org", AlarmPreferences.getNtfyServer(sp))
        assertFalse(AlarmPreferences.hasStoredNtfyToken(sp))

        // 6. Invalid server/token and partial Keystore failure leave prior state untouched
        AlarmPreferences.setNtfyToken(sp, "tk_atomic_keep", wrapper)
        assertThrows(IllegalArgumentException::class.java) {
            AlarmPreferences.applyPairingPayload(
                sp = sp,
                key = keyC,
                server = "http://insecure.example.org",
                ntfyToken = "tk_should_not_save",
                isJsonPayload = true,
                wrapper = wrapper
            )
        }
        assertThrows(IllegalArgumentException::class.java) {
            AlarmPreferences.applyPairingPayload(
                sp = sp,
                key = keyC,
                server = null,
                ntfyToken = "tk_bad\nX-Injected: 1",
                isJsonPayload = true,
                wrapper = wrapper
            )
        }
        var encryptCalls = 0
        val failOnSecondEncryptWrapper = object : SecretKeyWrapper {
            override fun encrypt(plaintext: String): String {
                encryptCalls++
                if (encryptCalls == 2) throw GeneralSecurityException("Simulated second wrap failure")
                return wrapper.encrypt(plaintext)
            }

            override fun decrypt(ciphertext: String): String = wrapper.decrypt(ciphertext)
            override fun isWrapped(value: String?): Boolean = wrapper.isWrapped(value)
        }
        assertThrows(IllegalStateException::class.java) {
            AlarmPreferences.applyPairingPayload(
                sp = sp,
                key = keyC,
                server = "https://fail.example.org",
                ntfyToken = "tk_fail_new",
                isJsonPayload = true,
                wrapper = failOnSecondEncryptWrapper,
                allowPlaintextFallback = false
            )
        }
        assertEquals(keyB, AlarmPreferences.getAuthKey(sp, wrapper))
        assertEquals("https://other.example.org", AlarmPreferences.getNtfyServer(sp))
        assertEquals("tk_atomic_keep", AlarmPreferences.getNtfyToken(sp, wrapper))
    }

    @Test
    fun alarmPreferences_persistsBridgeEventKeysAcrossRestart_withLruBound64() {
        val sp = InMemorySharedPreferences()
        val entries = LinkedHashMap<String, Long>()
        val baseTs = 1_760_000_000_000L
        for (i in 1..70) {
            entries["key-$i|sig-$i"] = baseTs + (i * 1000L)
        }
        BridgeDedupPolicy.pruneAndTrim(
            entries,
            nowMs = baseTs + 80_000L,
            windowMs = BridgeDedupPolicy.EVENT_KEY_DEDUP_WINDOW_MS,
            maxSize = BridgeDedupPolicy.MAX_CACHE_SIZE
        )
        AlarmPreferences.setBridgeEventKeys(sp, entries)

        val restored = AlarmPreferences.getBridgeEventKeys(sp)
        assertEquals(64, restored.size)
        assertFalse("Oldest entries must be evicted past 64", restored.containsKey("key-1|sig-1"))
        assertTrue("Newest entry must survive persistence", restored.containsKey("key-70|sig-70"))
        assertEquals(baseTs + 70_000L, restored["key-70|sig-70"])
    }
}
