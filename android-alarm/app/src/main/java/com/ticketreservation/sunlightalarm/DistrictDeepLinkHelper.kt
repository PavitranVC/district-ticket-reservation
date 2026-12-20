package com.ticketreservation.sunlightalarm

import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import java.net.URI
import java.net.URISyntaxException
import java.util.Locale

enum class DistrictLaunchStep {
    DISTRICT_DEEP_LINK,
    DISTRICT_LAUNCHER,
    BROWSER_FALLBACK
}

data class DistrictLaunchCandidate(
    val step: DistrictLaunchStep,
    val action: String,
    val dataUri: String?,
    val packageName: String?,
    val flags: Int
)

interface DistrictIntentResolverBackend {
    fun canResolveDeepLink(targetUri: String, packageName: String, flags: Int): Boolean
    fun hasLauncherIntent(packageName: String): Boolean
}

/**
 * Resolves the launch target and intent fallback chain for opening District:
 * 1. Deep-link directly inside `com.application.zomato.district` via `Intent.ACTION_VIEW`.
 * 2. Launch `com.application.zomato.district` via `PackageManager.getLaunchIntentForPackage`.
 * 3. Fall back to opening the `https://` target (or District home) in the browser.
 */
object DistrictDeepLinkHelper {

    const val DISTRICT_PACKAGE = "com.application.zomato.district"
    const val DISTRICT_FALLBACK_URL = "https://www.district.in"
    const val TEST_DUNE_3_URL =
        "https://www.district.in/movies/dune-part-three-movie-tickets-in-chennai-MV207332"

    const val DEEP_LINK_FLAGS =
        Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP
    const val FALLBACK_FLAGS = Intent.FLAG_ACTIVITY_NEW_TASK

    /**
     * Validates and normalizes a District deep-link URL (`https://...` or `district://...`).
     * Returns null for blank, malformed, or disallowed schemes (`http://`, `javascript:`, etc.).
     */
    fun sanitizeTargetUrl(raw: String?): String? {
        val clean = raw?.trim().orEmpty()
        if (clean.isEmpty() || clean.any { it.isWhitespace() } || clean.contains('\\')) {
            return null
        }

        val uri = try {
            URI(clean)
        } catch (_: URISyntaxException) {
            return null
        }

        if (uri.isOpaque) {
            return null
        }

        val scheme = uri.scheme ?: return null
        return when {
            scheme.equals("https", ignoreCase = true) -> {
                val host = uri.host?.lowercase(Locale.US)
                val isDistrictHost = !host.isNullOrBlank() &&
                    !host.startsWith('.') &&
                    (host == "district.in" || host.endsWith(".district.in"))
                if (!clean.startsWith("https://", ignoreCase = true) ||
                    !CryptoAuth.isStrictHttpsUrl(clean) ||
                    !isDistrictHost
                ) {
                    null
                } else {
                    "https" + clean.substring(5)
                }
            }
            scheme.equals("district", ignoreCase = true) -> {
                val hasTarget = !uri.host.isNullOrBlank() ||
                    (!uri.path.isNullOrBlank() && uri.path != "/") ||
                    !uri.query.isNullOrBlank()
                if (!clean.startsWith("district://", ignoreCase = true) || !hasTarget) {
                    null
                } else {
                    "district" + clean.substring(8)
                }
            }
            else -> null
        }
    }

    fun isValidDeepLinkUrl(raw: String?): Boolean = sanitizeTargetUrl(raw) != null

    fun isHttpsUrl(raw: String?): Boolean =
        sanitizeTargetUrl(raw)?.startsWith("https://") == true

    /**
     * Browsers can only navigate to `https://` URLs; custom `district://` or invalid/missing
     * targets safely fall back to [DISTRICT_FALLBACK_URL].
     */
    fun resolveBrowserFallbackUrl(raw: String?): String {
        val sanitized = sanitizeTargetUrl(raw)
        return if (sanitized != null && sanitized.startsWith("https://")) {
            sanitized
        } else {
            DISTRICT_FALLBACK_URL
        }
    }

    fun buildLaunchCandidates(
        checkoutUrl: String?,
        backend: DistrictIntentResolverBackend
    ): List<DistrictLaunchCandidate> {
        val sanitizedTarget = sanitizeTargetUrl(checkoutUrl)
        val candidates = ArrayList<DistrictLaunchCandidate>(3)

        if (sanitizedTarget != null &&
            backend.canResolveDeepLink(sanitizedTarget, DISTRICT_PACKAGE, DEEP_LINK_FLAGS)
        ) {
            candidates.add(
                DistrictLaunchCandidate(
                    step = DistrictLaunchStep.DISTRICT_DEEP_LINK,
                    action = Intent.ACTION_VIEW,
                    dataUri = sanitizedTarget,
                    packageName = DISTRICT_PACKAGE,
                    flags = DEEP_LINK_FLAGS
                )
            )
        }

        if (backend.hasLauncherIntent(DISTRICT_PACKAGE)) {
            candidates.add(
                DistrictLaunchCandidate(
                    step = DistrictLaunchStep.DISTRICT_LAUNCHER,
                    action = Intent.ACTION_MAIN,
                    dataUri = null,
                    packageName = DISTRICT_PACKAGE,
                    flags = FALLBACK_FLAGS
                )
            )
        }

        candidates.add(
            DistrictLaunchCandidate(
                step = DistrictLaunchStep.BROWSER_FALLBACK,
                action = Intent.ACTION_VIEW,
                dataUri = resolveBrowserFallbackUrl(sanitizedTarget),
                packageName = null,
                flags = FALLBACK_FLAGS
            )
        )

        return candidates
    }

    fun resolvePrimaryLaunchCandidate(
        checkoutUrl: String?,
        backend: DistrictIntentResolverBackend
    ): DistrictLaunchCandidate = buildLaunchCandidates(checkoutUrl, backend).first()

    fun buildDeepLinkIntent(targetUrl: String?): Intent? {
        val clean = sanitizeTargetUrl(targetUrl) ?: return null
        return Intent(Intent.ACTION_VIEW, Uri.parse(clean)).apply {
            setPackage(DISTRICT_PACKAGE)
            addFlags(DEEP_LINK_FLAGS)
        }
    }

    fun buildLauncherFallbackIntent(pm: PackageManager): Intent? {
        return pm.getLaunchIntentForPackage(DISTRICT_PACKAGE)?.apply {
            addFlags(FALLBACK_FLAGS)
        }
    }

    fun buildBrowserFallbackIntent(targetUrl: String?): Intent {
        val browserUrl = resolveBrowserFallbackUrl(targetUrl)
        return Intent(Intent.ACTION_VIEW, Uri.parse(browserUrl)).apply {
            addFlags(FALLBACK_FLAGS)
        }
    }

    fun resolveLaunchIntents(pm: PackageManager, checkoutUrl: String?): List<Intent> {
        val sanitizedTarget = sanitizeTargetUrl(checkoutUrl)
        val deepLinkIntent = sanitizedTarget?.let { buildDeepLinkIntent(it) }
        val launcherIntent = buildLauncherFallbackIntent(pm)

        val backend = object : DistrictIntentResolverBackend {
            override fun canResolveDeepLink(
                targetUri: String,
                packageName: String,
                flags: Int
            ): Boolean {
                return deepLinkIntent != null && deepLinkIntent.resolveActivity(pm) != null
            }

            override fun hasLauncherIntent(packageName: String): Boolean {
                return launcherIntent != null
            }
        }

        return buildLaunchCandidates(sanitizedTarget, backend).mapNotNull { candidate ->
            when (candidate.step) {
                DistrictLaunchStep.DISTRICT_DEEP_LINK -> deepLinkIntent
                DistrictLaunchStep.DISTRICT_LAUNCHER -> launcherIntent
                DistrictLaunchStep.BROWSER_FALLBACK -> buildBrowserFallbackIntent(candidate.dataUri)
            }
        }
    }

    fun resolveLaunchIntent(pm: PackageManager, checkoutUrl: String?): Intent =
        resolveLaunchIntents(pm, checkoutUrl).first()
}
