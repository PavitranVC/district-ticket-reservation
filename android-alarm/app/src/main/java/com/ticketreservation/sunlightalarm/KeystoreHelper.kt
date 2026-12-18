package com.ticketreservation.sunlightalarm

import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import java.nio.charset.StandardCharsets
import java.security.GeneralSecurityException
import java.security.KeyStore
import java.util.Base64
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/**
 * Abstraction for wrapping and unwrapping sensitive credentials at rest.
 */
interface SecretKeyWrapper {
    fun encrypt(plaintext: String): String
    fun decrypt(ciphertext: String): String
    fun isWrapped(value: String?): Boolean
}

/**
 * Shared AES-256-GCM envelope codec (`ks1:<ivB64>:<ctB64>`) used by both
 * AndroidKeyStore and JVM-testable SecretKeyWrapper implementations.
 */
object KeystoreCipherCodec {
    const val PREFIX = "ks1:"
    private const val TRANSFORMATION = "AES/GCM/NoPadding"
    private const val GCM_TAG_BITS = 128
    private val AAD_BYTES = "sunlight-alarm:auth_key:v1".toByteArray(StandardCharsets.UTF_8)

    fun isWrapped(value: String?): Boolean =
        value?.trim()?.startsWith(PREFIX) == true

    fun encryptWithKey(plaintext: String, keyProvider: () -> SecretKey): String {
        val cipher = Cipher.getInstance(TRANSFORMATION)
        cipher.init(Cipher.ENCRYPT_MODE, keyProvider())
        cipher.updateAAD(AAD_BYTES)
        val iv = cipher.iv
            ?: throw GeneralSecurityException("Cipher did not produce an AES-GCM IV")
        val ciphertext = cipher.doFinal(plaintext.toByteArray(StandardCharsets.UTF_8))
        val encoder = Base64.getEncoder()
        return "$PREFIX${encoder.encodeToString(iv)}:${encoder.encodeToString(ciphertext)}"
    }

    fun decryptWithKey(wrapped: String, keyProvider: () -> SecretKey): String {
        val clean = wrapped.trim()
        if (!isWrapped(clean)) {
            throw IllegalArgumentException("Value is not wrapped with Keystore prefix '$PREFIX'")
        }
        val body = clean.removePrefix(PREFIX)
        val parts = body.split(":", limit = 2)
        if (parts.size != 2 || parts[0].isBlank() || parts[1].isBlank()) {
            throw IllegalArgumentException("Malformed wrapped key payload")
        }
        val decoder = Base64.getDecoder()
        val iv = decoder.decode(parts[0])
        val ciphertext = decoder.decode(parts[1])
        val cipher = Cipher.getInstance(TRANSFORMATION)
        cipher.init(Cipher.DECRYPT_MODE, keyProvider(), GCMParameterSpec(GCM_TAG_BITS, iv))
        cipher.updateAAD(AAD_BYTES)
        val plaintextBytes = cipher.doFinal(ciphertext)
        return String(plaintextBytes, StandardCharsets.UTF_8)
    }
}

/**
 * Pure JVM AES-256-GCM SecretKeyWrapper backed by an in-memory [SecretKey],
 * enabling deterministic unit testing without the Android Keystore runtime.
 */
class AesGcmSecretKeyWrapper(
    private val secretKey: SecretKey
) : SecretKeyWrapper {
    override fun encrypt(plaintext: String): String =
        KeystoreCipherCodec.encryptWithKey(plaintext) { secretKey }

    override fun decrypt(ciphertext: String): String =
        KeystoreCipherCodec.decryptWithKey(ciphertext) { secretKey }

    override fun isWrapped(value: String?): Boolean =
        KeystoreCipherCodec.isWrapped(value)

    companion object {
        fun generateRandom(): AesGcmSecretKeyWrapper {
            val generator = KeyGenerator.getInstance("AES")
            generator.init(256)
            return AesGcmSecretKeyWrapper(generator.generateKey())
        }
    }
}

/**
 * Android Keystore hardware-backed AES-256-GCM key wrapper using [KeyGenParameterSpec].
 */
class AndroidKeystoreSecretWrapper(
    private val alias: String = DEFAULT_ALIAS
) : SecretKeyWrapper {

    override fun encrypt(plaintext: String): String =
        KeystoreCipherCodec.encryptWithKey(plaintext) { getOrCreateSecretKey() }

    override fun decrypt(ciphertext: String): String =
        KeystoreCipherCodec.decryptWithKey(ciphertext) {
            getExistingSecretKey()
                ?: throw GeneralSecurityException("Android Keystore alias '$alias' not found")
        }

    override fun isWrapped(value: String?): Boolean =
        KeystoreCipherCodec.isWrapped(value)

    private fun getExistingSecretKey(): SecretKey? {
        val keyStore = KeyStore.getInstance(ANDROID_KEYSTORE).apply { load(null) }
        return keyStore.getKey(alias, null) as? SecretKey
    }

    @Synchronized
    private fun getOrCreateSecretKey(): SecretKey {
        getExistingSecretKey()?.let { return it }
        val keyGenerator = KeyGenerator.getInstance(
            KeyProperties.KEY_ALGORITHM_AES,
            ANDROID_KEYSTORE
        )
        val spec = KeyGenParameterSpec.Builder(
            alias,
            KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT
        )
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setKeySize(256)
            .setRandomizedEncryptionRequired(true)
            .setUserAuthenticationRequired(false)
            .build()
        keyGenerator.init(spec)
        return keyGenerator.generateKey()
    }

    companion object {
        const val DEFAULT_ALIAS = "sunlight_alarm_auth_key_v1"
        private const val ANDROID_KEYSTORE = "AndroidKeyStore"
    }
}

/**
 * Facade managing the active [SecretKeyWrapper] for at-rest credential wrapping.
 */
object KeystoreHelper {
    @Volatile
    private var activeWrapper: SecretKeyWrapper = AndroidKeystoreSecretWrapper()

    fun getWrapper(): SecretKeyWrapper = activeWrapper

    fun isWrapped(value: String?): Boolean = activeWrapper.isWrapped(value)

    fun wrap(plaintext: String): String = activeWrapper.encrypt(plaintext)

    fun unwrap(stored: String): String = activeWrapper.decrypt(stored)

    internal fun setWrapperForTesting(wrapper: SecretKeyWrapper) {
        activeWrapper = wrapper
    }

    internal fun resetForTesting() {
        activeWrapper = AndroidKeystoreSecretWrapper()
    }
}
