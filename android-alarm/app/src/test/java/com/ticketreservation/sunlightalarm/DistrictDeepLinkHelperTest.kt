package com.ticketreservation.sunlightalarm

import android.content.Intent
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class DistrictDeepLinkHelperTest {

    private class FakeBackend(
        private val resolveDeepLinkResult: Boolean,
        private val hasLauncherResult: Boolean
    ) : DistrictIntentResolverBackend {
        var deepLinkQueries = 0
            private set
        var lastQueriedUri: String? = null
            private set
        var lastQueriedPackage: String? = null
            private set
        var lastQueriedFlags: Int = 0
            private set

        override fun canResolveDeepLink(targetUri: String, packageName: String, flags: Int): Boolean {
            deepLinkQueries++
            lastQueriedUri = targetUri
            lastQueriedPackage = packageName
            lastQueriedFlags = flags
            return resolveDeepLinkResult
        }

        override fun hasLauncherIntent(packageName: String): Boolean = hasLauncherResult
    }

    @Test
    fun constants_matchDistrictPackageTestDuneUrlAndExpectedFlags() {
        assertEquals("com.application.zomato.district", DistrictDeepLinkHelper.DISTRICT_PACKAGE)
        assertEquals("https://www.district.in", DistrictDeepLinkHelper.DISTRICT_FALLBACK_URL)
        assertEquals(
            "https://www.district.in/movies/dune-part-three-movie-tickets-in-chennai-MV207332",
            DistrictDeepLinkHelper.TEST_DUNE_3_URL
        )
        assertEquals(
            Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP,
            DistrictDeepLinkHelper.DEEP_LINK_FLAGS
        )
        assertEquals(Intent.FLAG_ACTIVITY_NEW_TASK, DistrictDeepLinkHelper.FALLBACK_FLAGS)
    }

    @Test
    fun sanitizeTargetUrl_acceptsValidHttpsAndDistrictSchemesAndRejectsUnsafeInputs() {
        assertEquals(
            DistrictDeepLinkHelper.TEST_DUNE_3_URL,
            DistrictDeepLinkHelper.sanitizeTargetUrl(DistrictDeepLinkHelper.TEST_DUNE_3_URL)
        )
        assertEquals(
            "https://district.in/checkout/abc?seat=E7",
            DistrictDeepLinkHelper.sanitizeTargetUrl("  https://district.in/checkout/abc?seat=E7  ")
        )
        assertEquals(
            "https://pay.district.in/Movies/MV207332",
            DistrictDeepLinkHelper.sanitizeTargetUrl("HTTPS://pay.district.in/Movies/MV207332")
        )
        assertEquals(
            "district://movies/MV207332",
            DistrictDeepLinkHelper.sanitizeTargetUrl("district://movies/MV207332")
        )
        assertEquals(
            "district://Checkout?orderId=123",
            DistrictDeepLinkHelper.sanitizeTargetUrl("  DISTRICT://Checkout?orderId=123 ")
        )
        assertEquals(
            "district:///movies/MV207332",
            DistrictDeepLinkHelper.sanitizeTargetUrl("district:///movies/MV207332")
        )

        assertTrue(DistrictDeepLinkHelper.isValidDeepLinkUrl("district://movies/MV207332"))
        assertTrue(DistrictDeepLinkHelper.isHttpsUrl(DistrictDeepLinkHelper.TEST_DUNE_3_URL))
        assertFalse(DistrictDeepLinkHelper.isHttpsUrl("district://movies/MV207332"))

        val invalidInputs = listOf(
            null,
            "",
            "   ",
            "https://www.district.in/movies/with space",
            "http://www.district.in/movies/dune",
            "javascript:alert(1)",
            "file:///etc/passwd",
            "intent://district.in#Intent;scheme=https;end",
            "https://",
            "https:///nohost",
            "district://",
            "district:///",
            "district:opaque-payload",
            "https://evil.example/checkout/1",
            "https://evildistrict.in/checkout/1",
            "https://district.in.evil.com/checkout/1",
            "https://.district.in/checkout/1",
            "https://district.in./checkout/1",
            "https://user@www.district.in/checkout/1",
            "https://district.in@evil.example/checkout/1",
            "https://www.district.in\\@evil.example/checkout/1",
            "https://www.district.in:99999/checkout/1",
            "https://www.district.in:0/checkout/1"
        )
        for (bad in invalidInputs) {
            assertNull("Expected null for invalid URL: $bad", DistrictDeepLinkHelper.sanitizeTargetUrl(bad))
            assertFalse("Expected isValidDeepLinkUrl=false for: $bad", DistrictDeepLinkHelper.isValidDeepLinkUrl(bad))
        }
    }

    @Test
    fun resolvePrimaryLaunchCandidate_prefersDistrictDeepLinkForHttpsUrlWhenResolved() {
        val backend = FakeBackend(resolveDeepLinkResult = true, hasLauncherResult = true)

        val candidates = DistrictDeepLinkHelper.buildLaunchCandidates(
            checkoutUrl = DistrictDeepLinkHelper.TEST_DUNE_3_URL,
            backend = backend
        )

        assertEquals(
            listOf(
                DistrictLaunchStep.DISTRICT_DEEP_LINK,
                DistrictLaunchStep.DISTRICT_LAUNCHER,
                DistrictLaunchStep.BROWSER_FALLBACK
            ),
            candidates.map { it.step }
        )

        val primary = DistrictDeepLinkHelper.resolvePrimaryLaunchCandidate(
            checkoutUrl = DistrictDeepLinkHelper.TEST_DUNE_3_URL,
            backend = backend
        )
        assertEquals(DistrictLaunchStep.DISTRICT_DEEP_LINK, primary.step)
        assertEquals(Intent.ACTION_VIEW, primary.action)
        assertEquals(DistrictDeepLinkHelper.TEST_DUNE_3_URL, primary.dataUri)
        assertEquals(DistrictDeepLinkHelper.DISTRICT_PACKAGE, primary.packageName)
        assertEquals(
            Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP,
            primary.flags
        )
        assertEquals(DistrictDeepLinkHelper.TEST_DUNE_3_URL, backend.lastQueriedUri)
        assertEquals(DistrictDeepLinkHelper.DISTRICT_PACKAGE, backend.lastQueriedPackage)
        assertEquals(DistrictDeepLinkHelper.DEEP_LINK_FLAGS, backend.lastQueriedFlags)
    }

    @Test
    fun resolvePrimaryLaunchCandidate_prefersDistrictDeepLinkForDistrictSchemeWhenResolved() {
        val backend = FakeBackend(resolveDeepLinkResult = true, hasLauncherResult = true)
        val rawDistrictUri = "DISTRICT://movies/dune-part-three-MV207332"

        val primary = DistrictDeepLinkHelper.resolvePrimaryLaunchCandidate(
            checkoutUrl = rawDistrictUri,
            backend = backend
        )

        assertEquals(DistrictLaunchStep.DISTRICT_DEEP_LINK, primary.step)
        assertEquals(Intent.ACTION_VIEW, primary.action)
        assertEquals("district://movies/dune-part-three-MV207332", primary.dataUri)
        assertEquals(DistrictDeepLinkHelper.DISTRICT_PACKAGE, primary.packageName)
        assertEquals(
            Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP,
            primary.flags
        )
    }

    @Test
    fun resolvePrimaryLaunchCandidate_fallsBackToDistrictLauncherWhenDeepLinkCannotResolve() {
        val backend = FakeBackend(resolveDeepLinkResult = false, hasLauncherResult = true)

        val candidates = DistrictDeepLinkHelper.buildLaunchCandidates(
            checkoutUrl = "https://www.district.in/checkout/session-42",
            backend = backend
        )

        assertEquals(
            listOf(
                DistrictLaunchStep.DISTRICT_LAUNCHER,
                DistrictLaunchStep.BROWSER_FALLBACK
            ),
            candidates.map { it.step }
        )

        val primary = candidates.first()
        assertEquals(DistrictLaunchStep.DISTRICT_LAUNCHER, primary.step)
        assertEquals(DistrictDeepLinkHelper.DISTRICT_PACKAGE, primary.packageName)
        assertEquals(Intent.FLAG_ACTIVITY_NEW_TASK, primary.flags)

        val browserFallback = candidates[1]
        assertEquals(DistrictLaunchStep.BROWSER_FALLBACK, browserFallback.step)
        assertEquals("https://www.district.in/checkout/session-42", browserFallback.dataUri)
    }

    @Test
    fun resolvePrimaryLaunchCandidate_skipsDeepLinkAndUsesLauncherWhenUrlIsNullBlankOrUnsafe() {
        for (input in listOf(null, "   ", "http://www.district.in/checkout", "javascript:alert(1)")) {
            val backend = FakeBackend(resolveDeepLinkResult = true, hasLauncherResult = true)
            val candidates = DistrictDeepLinkHelper.buildLaunchCandidates(
                checkoutUrl = input,
                backend = backend
            )

            assertEquals("Deep link must not be queried for invalid/empty input: $input", 0, backend.deepLinkQueries)
            assertEquals(
                listOf(DistrictLaunchStep.DISTRICT_LAUNCHER, DistrictLaunchStep.BROWSER_FALLBACK),
                candidates.map { it.step }
            )
            assertEquals(DistrictDeepLinkHelper.DISTRICT_PACKAGE, candidates[0].packageName)
            assertEquals(Intent.FLAG_ACTIVITY_NEW_TASK, candidates[0].flags)
            assertEquals(DistrictDeepLinkHelper.DISTRICT_FALLBACK_URL, candidates[1].dataUri)
        }
    }

    @Test
    fun resolvePrimaryLaunchCandidate_fallsBackToBrowserWithTargetHttpsUrlWhenDistrictNotInstalled() {
        val backend = FakeBackend(resolveDeepLinkResult = false, hasLauncherResult = false)
        val checkoutUrl = "https://www.district.in/checkout/palazzo-e7"

        val candidates = DistrictDeepLinkHelper.buildLaunchCandidates(
            checkoutUrl = checkoutUrl,
            backend = backend
        )

        assertEquals(listOf(DistrictLaunchStep.BROWSER_FALLBACK), candidates.map { it.step })
        val primary = candidates.single()
        assertEquals(DistrictLaunchStep.BROWSER_FALLBACK, primary.step)
        assertEquals(Intent.ACTION_VIEW, primary.action)
        assertEquals(checkoutUrl, primary.dataUri)
        assertNull(primary.packageName)
        assertEquals(Intent.FLAG_ACTIVITY_NEW_TASK, primary.flags)
    }

    @Test
    fun resolvePrimaryLaunchCandidate_fallsBackToDistrictWebHomeForDistrictSchemeOrInvalidUrlWhenNotInstalled() {
        for (input in listOf("district://movies/MV207332", null, "   ", "http://www.district.in/bad")) {
            val backend = FakeBackend(resolveDeepLinkResult = false, hasLauncherResult = false)
            val primary = DistrictDeepLinkHelper.resolvePrimaryLaunchCandidate(
                checkoutUrl = input,
                backend = backend
            )

            assertEquals(DistrictLaunchStep.BROWSER_FALLBACK, primary.step)
            assertEquals(Intent.ACTION_VIEW, primary.action)
            assertEquals(DistrictDeepLinkHelper.DISTRICT_FALLBACK_URL, primary.dataUri)
            assertNull(primary.packageName)
            assertEquals(Intent.FLAG_ACTIVITY_NEW_TASK, primary.flags)
        }
    }

    @Test
    fun ntfyAndNotificationBridge_preserveDistrictSchemeDeepLinks() {
        val ntfyWithDistrictClick = """
            {
              "id": "d1",
              "event": "message",
              "priority": 5,
              "title": "SEAT LOCKED: Dune: Part Three",
              "message": "Open District checkout now",
              "click": "district://movies/MV207332"
            }
        """.trimIndent()
        val parsedClick = NtfyEventFilter.parseAndFilter(ntfyWithDistrictClick)
        assertNotNull(parsedClick)
        assertEquals("district://movies/MV207332", parsedClick!!.clickUrl)

        val ntfyWithDistrictInBody = """
            {
              "id": "d2",
              "event": "message",
              "priority": 5,
              "title": "SEAT LOCKED",
              "message": "Tap to pay: district://checkout/seat-e7."
            }
        """.trimIndent()
        val parsedBody = NtfyEventFilter.parseAndFilter(ntfyWithDistrictInBody)
        assertNotNull(parsedBody)
        assertEquals("district://checkout/seat-e7", parsedBody!!.clickUrl)

        val bridgeMatch = NotificationBridgeMatcher.match(
            NotificationBridgeInput(
                packageName = "org.telegram.messenger",
                title = "@Dune3TicketBot",
                text = "SEAT LOCKED: Dune: Part Three\ndistrict://checkout/tg-456"
            )
        )
        assertNotNull(bridgeMatch)
        assertEquals("district://checkout/tg-456", bridgeMatch!!.checkoutUrl)
    }
}
