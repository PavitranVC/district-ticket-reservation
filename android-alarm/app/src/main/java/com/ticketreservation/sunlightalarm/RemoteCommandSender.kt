package com.ticketreservation.sunlightalarm

import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStreamReader
import java.io.OutputStreamWriter
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder
import java.util.Locale
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors

data class RemoteCommandResult(
    val success: Boolean,
    val statusCode: Int,
    val command: String,
    val commandTopic: String,
    val message: String
)

/**
 * Pure-Kotlin/Java helper for sending E2E encrypted & authenticated remote bot control
 * commands (STOP, PAUSE, RESUME, STATUS) to `<topic>-cmd` on ntfy.sh.
 */
object RemoteCommandSender {
    private const val DEFAULT_TIMEOUT_MS = 10_000
    val ALLOWED_COMMANDS = setOf("STOP", "PAUSE", "RESUME", "STATUS")

    private val executor: ExecutorService = Executors.newSingleThreadExecutor { runnable ->
        Thread(runnable, "RemoteCommandSender").apply { isDaemon = true }
    }

    fun normalizeCommand(cmd: String): String {
        val normalized = cmd.trim().uppercase(Locale.US)
        require(normalized in ALLOWED_COMMANDS) {
            "Unsupported command '$cmd'. Allowed: ${ALLOWED_COMMANDS.joinToString(", ")}"
        }
        return normalized
    }

    fun buildCommandPayload(
        cmd: String,
        pin: String,
        nowMs: Long = System.currentTimeMillis(),
        nonce: String? = null,
        iv: String? = null,
        topic: String? = null,
        channel: String? = null
    ): String {
        val normalizedCmd = normalizeCommand(cmd)
        val cleanKey = CryptoAuth.normalizeAuthKey(pin)
        require(cleanKey.isNotEmpty()) { "Auth key cannot be blank." }

        val innerPayload = JSONObject()
        innerPayload.put("cmd", normalizedCmd)
        innerPayload.put("source", "android")
        val cleanTopic = topic?.trim()?.takeIf { it.isNotEmpty() }
        val effChannel = channel ?: if (cleanTopic != null) "remote-cmd" else null
        return CryptoAuth.signEnvelope(
            payload = innerPayload,
            secret = cleanKey,
            nowMs = nowMs,
            nonce = nonce,
            iv = iv,
            topic = cleanTopic,
            channel = effChannel
        )
    }

    fun buildCommandUrl(server: String, commandTopic: String): String {
        val cleanServer = server.trim().trimEnd('/')
        require(CryptoAuth.isStrictHttpsUrl(cleanServer)) {
            "Remote command ntfy server URL must use https://: ${CryptoAuth.redactSecrets(server)}"
        }
        val cleanTopic = TopicSanitizer.sanitize(commandTopic, fallback = "")
        require(cleanTopic.isNotEmpty()) { "Command topic cannot be blank." }
        val encodedTopic = URLEncoder.encode(cleanTopic, "UTF-8").replace("+", "%20")
        return "$cleanServer/$encodedTopic"
    }

    fun sendCommandSync(
        server: String,
        commandTopic: String,
        cmd: String,
        pin: String,
        timeoutMs: Int = DEFAULT_TIMEOUT_MS,
        ntfyToken: String = ""
    ): RemoteCommandResult = sendCommandSyncWithOpener(
        server = server,
        commandTopic = commandTopic,
        cmd = cmd,
        pin = pin,
        timeoutMs = timeoutMs,
        ntfyToken = ntfyToken,
        connectionOpener = null
    )

    internal fun sendCommandSyncWithOpener(
        server: String,
        commandTopic: String,
        cmd: String,
        pin: String,
        timeoutMs: Int = DEFAULT_TIMEOUT_MS,
        ntfyToken: String = "",
        connectionOpener: ((String) -> HttpURLConnection)? = null
    ): RemoteCommandResult {
        val normalizedCmd = try {
            normalizeCommand(cmd)
        } catch (e: IllegalArgumentException) {
            return RemoteCommandResult(false, 0, cmd.trim(), commandTopic.trim(), e.message ?: "Invalid command")
        }

        val cleanTopic = TopicSanitizer.sanitize(commandTopic, fallback = "")
        val urlString = try {
            buildCommandUrl(server, cleanTopic)
        } catch (e: IllegalArgumentException) {
            return RemoteCommandResult(false, 0, normalizedCmd, cleanTopic, e.message ?: "Invalid URL")
        }

        val cleanToken = try {
            NtfyHttpHelper.normalizeBearerToken(ntfyToken)
        } catch (e: IllegalArgumentException) {
            return RemoteCommandResult(false, 0, normalizedCmd, cleanTopic, e.message ?: "Invalid ntfy token")
        }

        val payload = try {
            buildCommandPayload(
                cmd = normalizedCmd,
                pin = pin,
                topic = cleanTopic,
                channel = "remote-cmd"
            )
        } catch (e: IllegalArgumentException) {
            return RemoteCommandResult(false, 0, normalizedCmd, cleanTopic, e.message ?: "Pair phone key first")
        }

        var conn: HttpURLConnection? = null
        return try {
            conn = (connectionOpener?.invoke(urlString)
                ?: (URL(urlString).openConnection() as HttpURLConnection)).apply {
                requestMethod = "POST"
                connectTimeout = timeoutMs
                readTimeout = timeoutMs
                doOutput = true
                setRequestProperty("Content-Type", "text/plain; charset=utf-8")
                setRequestProperty("Title", "Encrypted Remote Command")
                setRequestProperty("Tags", "lock")
                NtfyHttpHelper.applyBearerAuthHeader(this, cleanToken)
            }

            OutputStreamWriter(conn.outputStream, Charsets.UTF_8).use { writer ->
                writer.write(payload)
                writer.flush()
            }

            val code = conn.responseCode
            val stream = if (code in 200..299) conn.inputStream else conn.errorStream
            val body = if (stream != null) {
                BufferedReader(InputStreamReader(stream, Charsets.UTF_8)).use { it.readText() }
            } else {
                ""
            }

            if (code in 200..299) {
                RemoteCommandResult(
                    success = true,
                    statusCode = code,
                    command = normalizedCmd,
                    commandTopic = cleanTopic,
                    message = "Sent $normalizedCmd to $cleanTopic"
                )
            } else {
                val safeBody = CryptoAuth.redactSecrets(body).take(120)
                RemoteCommandResult(
                    success = false,
                    statusCode = code,
                    command = normalizedCmd,
                    commandTopic = cleanTopic,
                    message = "HTTP $code${if (safeBody.isNotBlank()) ": $safeBody" else ""}"
                )
            }
        } catch (e: Exception) {
            RemoteCommandResult(
                success = false,
                statusCode = 0,
                command = normalizedCmd,
                commandTopic = cleanTopic,
                message = CryptoAuth.redactSecrets(e.message ?: e.javaClass.simpleName)
            )
        } finally {
            conn?.disconnect()
        }
    }

    fun sendCommandAsync(
        server: String,
        commandTopic: String,
        cmd: String,
        pin: String,
        ntfyToken: String = "",
        callback: (RemoteCommandResult) -> Unit
    ) {
        sendCommandAsyncWithOpener(
            server = server,
            commandTopic = commandTopic,
            cmd = cmd,
            pin = pin,
            ntfyToken = ntfyToken,
            connectionOpener = null,
            callback = callback
        )
    }

    internal fun sendCommandAsyncWithOpener(
        server: String,
        commandTopic: String,
        cmd: String,
        pin: String,
        ntfyToken: String = "",
        connectionOpener: ((String) -> HttpURLConnection)? = null,
        callback: (RemoteCommandResult) -> Unit
    ) {
        executor.execute {
            val result = sendCommandSyncWithOpener(
                server = server,
                commandTopic = commandTopic,
                cmd = cmd,
                pin = pin,
                ntfyToken = ntfyToken,
                connectionOpener = connectionOpener
            )
            callback(result)
        }
    }
}
