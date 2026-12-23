package com.ticketreservation.sunlightalarm

import android.content.Context
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class SunlightAlarmCoordinatorTest {

    private class FakeAlarmActivityHandle(
        override var isActivityFinishingOrDestroyed: Boolean = false
    ) : SunlightAlarmCoordinator.AlarmActivityHandle {
        var finishCalls = 0
            private set

        override fun finishAlarmTask() {
            finishCalls++
            isActivityFinishingOrDestroyed = true
        }
    }

    private class FakeAlarmPlatformBackend : SunlightAlarmCoordinator.AlarmPlatformBackend {
        var wakeLockAcquireCount = 0
        var wakeLockReleaseCount = 0
        val startedVibrationAlertIds = mutableListOf<Long>()
        var vibrationCancelCount = 0
        var notificationCancelCount = 0
        var overlayDismissCount = 0
        val cancelledFallbackAlertIds = mutableListOf<Long>()
        val finishedActivities = mutableListOf<SunlightAlarmCoordinator.AlarmActivityHandle>()
        val launchedDistrictUrls = mutableListOf<String?>()
        val launchedWithActivities = mutableListOf<SunlightAlarmCoordinator.AlarmActivityHandle?>()
        val callOrder = mutableListOf<String>()

        var keyguardLocked = false
        var keyguardDismissRequested = false
        private var pendingOnSucceeded: (() -> Unit)? = null
        private var pendingOnError: (() -> Unit)? = null
        private var pendingOnCancelled: (() -> Unit)? = null

        override fun acquireWakeLock(appContext: Context?) {
            wakeLockAcquireCount++
        }

        override fun releaseWakeLock() {
            wakeLockReleaseCount++
        }

        override fun startVibration(appContext: Context?, alertId: Long) {
            startedVibrationAlertIds.add(alertId)
        }

        override fun cancelVibration() {
            vibrationCancelCount++
        }

        override fun cancelNotification(appContext: Context?) {
            notificationCancelCount++
        }

        override fun dismissOverlay() {
            overlayDismissCount++
        }

        override fun cancelPendingFallback(alertId: Long) {
            cancelledFallbackAlertIds.add(alertId)
        }

        override fun finishActivity(activity: SunlightAlarmCoordinator.AlarmActivityHandle) {
            callOrder.add("finish")
            finishedActivities.add(activity)
            activity.finishAlarmTask()
        }

        override fun isKeyguardLocked(activity: SunlightAlarmCoordinator.AlarmActivityHandle): Boolean =
            keyguardLocked

        override fun requestDismissKeyguard(
            activity: SunlightAlarmCoordinator.AlarmActivityHandle,
            onSucceeded: () -> Unit,
            onError: () -> Unit,
            onCancelled: () -> Unit
        ) {
            keyguardDismissRequested = true
            pendingOnSucceeded = onSucceeded
            pendingOnError = onError
            pendingOnCancelled = onCancelled
        }

        override fun launchDistrict(
            appContext: Context?,
            targetUrl: String?,
            activity: SunlightAlarmCoordinator.AlarmActivityHandle?
        ) {
            callOrder.add("launch")
            launchedDistrictUrls.add(targetUrl)
            launchedWithActivities.add(activity)
        }

        fun completeKeyguardSuccess() {
            pendingOnSucceeded?.invoke()
        }

        fun completeKeyguardCancelled() {
            pendingOnCancelled?.invoke()
        }
    }

    @Test
    fun openDistrictAndStop_tearsDownAlarmSessionAndLaunchesDistrict_withoutRemoteStop() {
        val backend = FakeAlarmPlatformBackend()
        val core = SunlightAlarmCoordinator.AlarmSessionCore(backend)
        val activity = FakeAlarmActivityHandle()

        val session = core.beginAlarmSession(
            appContext = null,
            title = "SEAT LOCKED!",
            message = "2 seats locked",
            checkoutUrl = DistrictDeepLinkHelper.TEST_DUNE_3_URL,
            wakeScreen = true
        )
        core.registerActivity(activity)

        assertTrue(core.isAlertActive(session.alertId))
        assertTrue(core.isActivityShowing(session.alertId))
        assertEquals(1, backend.wakeLockAcquireCount)
        assertEquals(listOf(session.alertId), backend.startedVibrationAlertIds)

        core.openDistrictAndStop(
            appContext = null,
            checkoutUrl = session.checkoutUrl,
            activity = activity
        )

        assertNull(core.currentState())
        assertFalse(core.isAlertActive(session.alertId))
        assertTrue(core.isAlertDismissed(session.alertId))
        assertFalse(core.isActivityShowing(session.alertId))

        assertEquals(1, backend.vibrationCancelCount)
        assertEquals(1, backend.wakeLockReleaseCount)
        assertEquals(1, backend.notificationCancelCount)
        assertEquals(1, backend.overlayDismissCount)
        assertEquals(listOf(session.alertId), backend.cancelledFallbackAlertIds)
        assertEquals(1, activity.finishCalls)
        assertTrue(activity.isActivityFinishingOrDestroyed)
        assertEquals(listOf(DistrictDeepLinkHelper.TEST_DUNE_3_URL), backend.launchedDistrictUrls)
        assertEquals(listOf(activity), backend.launchedWithActivities)
        assertEquals(listOf("launch", "finish"), backend.callOrder)
    }

    @Test
    fun dismissedAlertId_cannotBeReactivatedByLateFullScreenIntentOrActivityLaunch() {
        val backend = FakeAlarmPlatformBackend()
        val core = SunlightAlarmCoordinator.AlarmSessionCore(backend)

        val session = core.beginAlarmSession(
            appContext = null,
            title = "SEAT LOCKED!",
            message = "2 seats locked",
            checkoutUrl = DistrictDeepLinkHelper.TEST_DUNE_3_URL,
            wakeScreen = true
        )

        // User taps Open District from overlay (activity == null) before FSI Activity arrives.
        core.openDistrictAndStop(
            appContext = null,
            checkoutUrl = session.checkoutUrl,
            activity = null
        )

        assertTrue(core.isAlertDismissed(session.alertId))
        assertFalse(core.isAlertActive(session.alertId))

        // Late FullScreenIntent / fallback launches AlarmActivity with the dismissed alertId.
        val lateSession = core.ensureSessionForActivity(
            appContext = null,
            incomingAlertId = session.alertId,
            title = "SEAT LOCKED!",
            message = "2 seats locked",
            checkoutUrl = DistrictDeepLinkHelper.TEST_DUNE_3_URL
        )

        assertNull(lateSession)
        assertNull(core.currentState())
        // Vibration must only have started once (on the initial beginAlarmSession), never on the late launch.
        assertEquals(listOf(session.alertId), backend.startedVibrationAlertIds)
    }

    @Test
    fun openDistrictAndStop_whenKeyguardLocked_stopsAlarmImmediatelyAndFinishesAfterUnlock() {
        val backend = FakeAlarmPlatformBackend().apply {
            keyguardLocked = true
        }
        val core = SunlightAlarmCoordinator.AlarmSessionCore(backend)
        val activity = FakeAlarmActivityHandle()

        val session = core.beginAlarmSession(
            appContext = null,
            title = "SEAT LOCKED!",
            message = "2 seats locked",
            checkoutUrl = DistrictDeepLinkHelper.TEST_DUNE_3_URL,
            wakeScreen = true
        )
        core.registerActivity(activity)

        core.openDistrictAndStop(
            appContext = null,
            checkoutUrl = session.checkoutUrl,
            activity = activity
        )

        // Alarm effects are stopped immediately, but activity stays alive just for keyguard dismissal.
        assertTrue(backend.keyguardDismissRequested)
        assertNull(core.currentState())
        assertTrue(core.isAlertDismissed(session.alertId))
        assertEquals(1, backend.vibrationCancelCount)
        assertEquals(1, backend.wakeLockReleaseCount)
        assertEquals(1, backend.notificationCancelCount)
        assertEquals(1, backend.overlayDismissCount)
        assertEquals(listOf(session.alertId), backend.cancelledFallbackAlertIds)
        assertEquals(0, activity.finishCalls)
        assertTrue(backend.launchedDistrictUrls.isEmpty())

        backend.completeKeyguardSuccess()

        assertEquals(1, activity.finishCalls)
        assertTrue(activity.isActivityFinishingOrDestroyed)
        assertEquals(listOf(DistrictDeepLinkHelper.TEST_DUNE_3_URL), backend.launchedDistrictUrls)
        assertEquals(listOf(activity), backend.launchedWithActivities)
        assertEquals(listOf("launch", "finish"), backend.callOrder)
    }

    @Test
    fun openDistrictAndStop_whenKeyguardDismissCancelled_finishesActivityWithoutLaunchingDistrict() {
        val backend = FakeAlarmPlatformBackend().apply {
            keyguardLocked = true
        }
        val core = SunlightAlarmCoordinator.AlarmSessionCore(backend)
        val activity = FakeAlarmActivityHandle()

        val session = core.beginAlarmSession(
            appContext = null,
            title = "SEAT LOCKED!",
            message = "2 seats locked",
            checkoutUrl = DistrictDeepLinkHelper.TEST_DUNE_3_URL,
            wakeScreen = true
        )
        core.registerActivity(activity)

        core.openDistrictAndStop(
            appContext = null,
            checkoutUrl = session.checkoutUrl,
            activity = activity
        )
        backend.completeKeyguardCancelled()

        assertEquals(1, activity.finishCalls)
        assertTrue(activity.isActivityFinishingOrDestroyed)
        assertTrue(backend.launchedDistrictUrls.isEmpty())
        assertTrue(core.isAlertDismissed(session.alertId))
    }

    @Test
    fun newAlarmAfterOpenDistrict_getsFreshAlertIdAndActivatesNormally() {
        val backend = FakeAlarmPlatformBackend()
        val core = SunlightAlarmCoordinator.AlarmSessionCore(backend)

        val first = core.beginAlarmSession(
            appContext = null,
            title = "SEAT LOCKED!",
            message = "First hold",
            checkoutUrl = DistrictDeepLinkHelper.TEST_DUNE_3_URL,
            wakeScreen = true
        )
        core.openDistrictAndStop(appContext = null, checkoutUrl = first.checkoutUrl, activity = null)

        val second = core.beginAlarmSession(
            appContext = null,
            title = "SEAT LOCKED!",
            message = "Second hold",
            checkoutUrl = DistrictDeepLinkHelper.TEST_DUNE_3_URL,
            wakeScreen = true
        )

        assertNotNull(core.currentState())
        assertTrue(second.alertId > first.alertId)
        assertTrue(core.isAlertActive(second.alertId))
        assertFalse(core.isAlertDismissed(second.alertId))
        assertTrue(core.isAlertDismissed(first.alertId))
    }

    @Test
    fun overlayFallback_isNeverUsedWhileKeyguardIsLocked() {
        assertFalse(SunlightAlarmDispatcher.shouldUseOverlayFallback(canOverlay = true, isKeyguardLocked = true))
        assertFalse(SunlightAlarmDispatcher.shouldUseOverlayFallback(canOverlay = false, isKeyguardLocked = false))
        assertFalse(SunlightAlarmDispatcher.shouldUseOverlayFallback(canOverlay = false, isKeyguardLocked = true))
        assertTrue(SunlightAlarmDispatcher.shouldUseOverlayFallback(canOverlay = true, isKeyguardLocked = false))
    }

    @Test
    fun shadeDismissAction_silencesMatchingAlarmAndIgnoresStaleAlertId() {
        val backend = FakeAlarmPlatformBackend()
        val core = SunlightAlarmCoordinator.AlarmSessionCore(backend)

        val first = core.beginAlarmSession(
            appContext = null,
            title = "SEAT LOCKED!",
            message = "First hold",
            checkoutUrl = DistrictDeepLinkHelper.TEST_DUNE_3_URL,
            wakeScreen = true
        )
        val second = core.beginAlarmSession(
            appContext = null,
            title = "SEAT LOCKED!",
            message = "Second hold",
            checkoutUrl = DistrictDeepLinkHelper.TEST_DUNE_3_URL,
            wakeScreen = true
        )

        // Stale dismiss action from first alarm must NOT silence active second alarm.
        core.stopAlarm(appContext = null, expectedAlertId = first.alertId)
        assertTrue(core.isAlertActive(second.alertId))
        assertEquals(0, backend.vibrationCancelCount)

        // Matching dismiss action silences vibration, releases WakeLock, cancels notification, and dismisses overlay.
        core.stopAlarm(appContext = null, expectedAlertId = second.alertId)
        assertNull(core.currentState())
        assertTrue(core.isAlertDismissed(second.alertId))
        assertEquals(1, backend.vibrationCancelCount)
        assertEquals(1, backend.wakeLockReleaseCount)
        assertEquals(1, backend.notificationCancelCount)
        assertEquals(1, backend.overlayDismissCount)
        assertEquals("com.ticketreservation.sunlightalarm.DISMISS_ALARM", AlarmDismissReceiver.ACTION_DISMISS_ALARM)
        assertEquals("extra_alert_id", AlarmDismissReceiver.EXTRA_ALERT_ID)
    }

    @Test
    fun ensureSessionForActivity_returnsNullWithoutVibration_whenNoActiveSessionOrInvalidAlertId() {
        val backend = FakeAlarmPlatformBackend()
        val core = SunlightAlarmCoordinator.AlarmSessionCore(backend)

        // activeState == null with positive incomingAlertId (e.g. after process restart)
        val zombieSession = core.ensureSessionForActivity(
            appContext = null,
            incomingAlertId = 99L,
            title = "TEST: SEAT LOCKED",
            message = "Stale FullScreenIntent",
            checkoutUrl = DistrictDeepLinkHelper.TEST_DUNE_3_URL
        )
        assertNull(zombieSession)
        assertNull(core.currentState())
        assertTrue(backend.startedVibrationAlertIds.isEmpty())

        // incomingAlertId <= 0L even when an active session exists
        val active = core.beginAlarmSession(
            appContext = null,
            title = "SEAT LOCKED!",
            message = "Real hold",
            checkoutUrl = DistrictDeepLinkHelper.TEST_DUNE_3_URL,
            wakeScreen = true
        )
        val invalidIdSession = core.ensureSessionForActivity(
            appContext = null,
            incomingAlertId = 0L,
            title = "Stale",
            message = "No alert id",
            checkoutUrl = null
        )
        assertNull(invalidIdSession)
        assertEquals(listOf(active.alertId), backend.startedVibrationAlertIds)

        // Mismatched incomingAlertId returns null without vibrating
        val mismatchedSession = core.ensureSessionForActivity(
            appContext = null,
            incomingAlertId = active.alertId + 5L,
            title = "Wrong alert",
            message = "Mismatch",
            checkoutUrl = null
        )
        assertNull(mismatchedSession)
        assertEquals(listOf(active.alertId), backend.startedVibrationAlertIds)

        // Matching active alertId succeeds cleanly
        val validSession = core.ensureSessionForActivity(
            appContext = null,
            incomingAlertId = active.alertId,
            title = active.title,
            message = active.message,
            checkoutUrl = active.checkoutUrl
        )
        assertNotNull(validSession)
        assertEquals(active.alertId, validSession!!.alertId)
    }

    @Test
    fun shouldFinishOnResume_guardsActivityDuringKeyguardDismissAndAllowsZombieFinish() {
        val backend = FakeAlarmPlatformBackend().apply {
            keyguardLocked = true
        }
        val core = SunlightAlarmCoordinator.AlarmSessionCore(backend)
        val activity = FakeAlarmActivityHandle()
        val unrelatedActivity = FakeAlarmActivityHandle()

        val session = core.beginAlarmSession(
            appContext = null,
            title = "SEAT LOCKED!",
            message = "2 seats locked",
            checkoutUrl = DistrictDeepLinkHelper.TEST_DUNE_3_URL,
            wakeScreen = true
        )
        core.registerActivity(activity)

        // While awaiting keyguard dismiss, onResume() must NOT kill the activity holding the dismiss request.
        core.openDistrictAndStop(
            appContext = null,
            checkoutUrl = session.checkoutUrl,
            activity = activity
        )
        assertTrue(core.isAwaitingKeyguardDismiss(activity))
        assertFalse(core.shouldFinishOnResume(activity, session.alertId))
        // Unrelated/zombie activity must still finish on resume.
        assertTrue(core.shouldFinishOnResume(unrelatedActivity, session.alertId))

        // Once keyguard dismiss succeeds, guard clears and shouldFinishOnResume returns true.
        backend.completeKeyguardSuccess()
        assertFalse(core.isAwaitingKeyguardDismiss(activity))
        assertTrue(core.shouldFinishOnResume(activity, session.alertId))

        // Also verify cancellation clears the guard cleanly.
        val secondActivity = FakeAlarmActivityHandle()
        val second = core.beginAlarmSession(
            appContext = null,
            title = "SEAT LOCKED!",
            message = "Retry hold",
            checkoutUrl = DistrictDeepLinkHelper.TEST_DUNE_3_URL,
            wakeScreen = true
        )
        core.registerActivity(secondActivity)
        core.openDistrictAndStop(
            appContext = null,
            checkoutUrl = second.checkoutUrl,
            activity = secondActivity
        )
        assertFalse(core.shouldFinishOnResume(secondActivity, second.alertId))
        backend.completeKeyguardCancelled()
        assertFalse(core.isAwaitingKeyguardDismiss(secondActivity))
        assertTrue(core.shouldFinishOnResume(secondActivity, second.alertId))
    }

    @Test
    fun alert2ReplacingAlert1_explicitStopZeroStopsAlert2_andOldScreenDestroyDoesNot() {
        val backend = FakeAlarmPlatformBackend()
        val core = SunlightAlarmCoordinator.AlarmSessionCore(backend)
        val act1 = FakeAlarmActivityHandle()

        val first = core.beginAlarmSession(
            appContext = null,
            title = "SEAT LOCKED!",
            message = "First hold",
            checkoutUrl = DistrictDeepLinkHelper.TEST_DUNE_3_URL,
            wakeScreen = true
        )
        core.registerActivity(act1)

        val second = core.beginAlarmSession(
            appContext = null,
            title = "SEAT LOCKED!",
            message = "Second hold",
            checkoutUrl = DistrictDeepLinkHelper.TEST_DUNE_3_URL,
            wakeScreen = true
        )

        // Old screen (alert 1) destroying must NOT stop newer alert 2
        core.unregisterActivity(
            activity = act1,
            boundAlertId = first.alertId,
            isFinishing = true,
            isChangingConfigurations = false,
            appContext = null
        )
        assertTrue(core.isAlertActive(second.alertId))
        assertEquals(0, backend.vibrationCancelCount)

        // Explicit dismiss / swipe / Stop alarm passes expectedAlertId = 0L and stops whatever is active
        core.stopAlarm(appContext = null, expectedAlertId = 0L)
        assertNull(core.currentState())
        assertTrue(core.isAlertDismissed(second.alertId))
        assertEquals(1, backend.vibrationCancelCount)
        assertEquals(1, backend.wakeLockReleaseCount)
        assertEquals(1, backend.notificationCancelCount)
        assertEquals(1, backend.overlayDismissCount)
    }
}
