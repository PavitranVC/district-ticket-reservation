package com.ticketreservation.sunlightalarm

import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Test

class NotificationBridgeMatcherTest {

    @Test
    fun phoneAndWhatsappCallNotifications_neverTriggerBridgeAlarm() {
        val nonWatchedCallInputs = listOf(
            NotificationBridgeInput(
                packageName = "com.whatsapp",
                title = "Incoming voice call",
                text = "District SEAT LOCKED",
                isOngoing = false
            ),
            NotificationBridgeInput(
                packageName = "com.whatsapp.w4b",
                title = "Incoming WhatsApp call",
                text = "Dune",
                isOngoing = false
            ),
            NotificationBridgeInput(
                packageName = "com.google.android.dialer",
                title = "Incoming call",
                text = "SEAT LOCKED",
                isOngoing = false
            ),
            NotificationBridgeInput(
                packageName = "com.android.server.telecom",
                title = "Ongoing call",
                text = "Dune3TicketBot",
                isOngoing = true
            )
        )

        for (input in nonWatchedCallInputs) {
            assertFalse("Unexpectedly watched package: ${input.packageName}", NotificationBridgeMatcher.isWatchedPackage(input.packageName))
            assertNull("Call notification must never match: ${input.packageName}", NotificationBridgeMatcher.match(input))
        }
    }

    @Test
    fun watchedPackageOngoingNotification_isIgnored() {
        val ongoingTelegram = NotificationBridgeInput(
            packageName = "org.telegram.messenger",
            title = "SEAT LOCKED",
            text = "Voice chat in progress",
            isOngoing = true
        )
        assertNull(NotificationBridgeMatcher.match(ongoingTelegram))
    }

    @Test
    fun watchedPackageSeatLockedNotification_matches() {
        val telegramAlert = NotificationBridgeInput(
            packageName = "org.telegram.messenger",
            title = "Dune3TicketBot",
            text = "SEAT LOCKED! https://www.district.in/movies/dune-part-three-movie-tickets-in-chennai-MV207332",
            isOngoing = false
        )
        val match = NotificationBridgeMatcher.match(telegramAlert)
        assertNotNull(match)
    }

    @Test
    fun bareDuneKeywordOrBodyMentionOfBot_withoutHighPriorityMarker_isRejected() {
        assertNull(
            NotificationBridgeMatcher.match(
                NotificationBridgeInput(
                    packageName = "io.heckel.ntfy",
                    title = "Booking Alert",
                    text = "Dune: Part Three trailer dropped tonight"
                )
            )
        )
        assertNull(
            NotificationBridgeMatcher.match(
                NotificationBridgeInput(
                    packageName = "org.telegram.messenger",
                    title = "Movie Friends",
                    text = "Check out @Dune3TicketBot for Dune tickets!"
                )
            )
        )
        assertNotNull(
            NotificationBridgeMatcher.match(
                NotificationBridgeInput(
                    packageName = "org.telegram.messenger",
                    conversationTitle = "Dune3TicketBot",
                    latestMessageSender = "Dune3TicketBot",
                    latestMessageText = "Instant booking window open!"
                )
            )
        )
    }

    @Test
    fun checkoutUrlIsPinnedToDistrictHttpsOrDistrictScheme() {
        val phishMatch = NotificationBridgeMatcher.match(
            NotificationBridgeInput(
                packageName = "org.telegram.messenger",
                title = "@Dune3TicketBot",
                text = "SEAT LOCKED! https://evil.example/fake http://www.district.in/insecure"
            )
        )
        assertNotNull(phishMatch)
        org.junit.Assert.assertNull(phishMatch!!.checkoutUrl)

        val mixedMatch = NotificationBridgeMatcher.match(
            NotificationBridgeInput(
                packageName = "org.telegram.messenger",
                title = "@Dune3TicketBot",
                text = "SEAT LOCKED! https://evil.example/fake https://www.district.in/checkout/real."
            )
        )
        assertNotNull(mixedMatch)
        org.junit.Assert.assertEquals("https://www.district.in/checkout/real", mixedMatch!!.checkoutUrl)
    }
}
