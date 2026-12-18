package com.ticketreservation.sunlightalarm

import android.os.Build
import android.view.WindowManager
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class WindowInsetsHelperTest {

    @Test
    fun combinePadding_preservesBaseXmlPaddingAndAddsPortraitSystemAndCutoutInsetsWithoutCompounding() {
        // Moto G54 5G portrait (~3x density): 36dp base vertical (108px), 24dp horizontal (72px),
        // punch-hole + status bar ~44dp (132px), gesture nav bar ~24dp (72px).
        val firstPass = WindowInsetsHelper.combinePadding(
            baseLeft = 72,
            baseTop = 108,
            baseRight = 72,
            baseBottom = 108,
            insetLeft = 0,
            insetTop = 132,
            insetRight = 0,
            insetBottom = 72
        )
        assertEquals(WindowInsetsHelper.Padding(left = 72, top = 240, right = 72, bottom = 180), firstPass)

        // Simulates repeated OnApplyWindowInsetsListener dispatch (e.g. nav bar / IME toggle):
        // base paddings remain anchored to XML values rather than compounding with previous padding.
        val secondPass = WindowInsetsHelper.combinePadding(
            baseLeft = 72,
            baseTop = 108,
            baseRight = 72,
            baseBottom = 108,
            insetLeft = 0,
            insetTop = 132,
            insetRight = 0,
            insetBottom = 144
        )
        assertEquals(WindowInsetsHelper.Padding(left = 72, top = 240, right = 72, bottom = 252), secondPass)
    }

    @Test
    fun combinePadding_handlesLandscapeCutoutSideInsetsAndZeroInsets() {
        val landscapeLeftCutout = WindowInsetsHelper.combinePadding(
            baseLeft = 60,
            baseTop = 60,
            baseRight = 60,
            baseBottom = 60,
            insetLeft = 132,
            insetTop = 0,
            insetRight = 0,
            insetBottom = 72
        )
        assertEquals(WindowInsetsHelper.Padding(left = 192, top = 60, right = 60, bottom = 132), landscapeLeftCutout)

        val zeroInsets = WindowInsetsHelper.combinePadding(
            baseLeft = 60,
            baseTop = 60,
            baseRight = 60,
            baseBottom = 60,
            insetLeft = 0,
            insetTop = 0,
            insetRight = 0,
            insetBottom = 0
        )
        assertEquals(WindowInsetsHelper.Padding(left = 60, top = 60, right = 60, bottom = 60), zeroInsets)
    }

    @Test
    fun resolveDisplayCutoutMode_selectsShortEdgesOnApi28To29AndAlwaysOnApi30Plus() {
        assertNull(WindowInsetsHelper.resolveDisplayCutoutMode(Build.VERSION_CODES.O))
        assertNull(WindowInsetsHelper.resolveDisplayCutoutMode(Build.VERSION_CODES.O_MR1))

        assertEquals(
            WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES,
            WindowInsetsHelper.resolveDisplayCutoutMode(Build.VERSION_CODES.P)
        )
        assertEquals(
            WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES,
            WindowInsetsHelper.resolveDisplayCutoutMode(Build.VERSION_CODES.Q)
        )

        assertEquals(
            WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_ALWAYS,
            WindowInsetsHelper.resolveDisplayCutoutMode(Build.VERSION_CODES.R)
        )
        assertEquals(
            WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_ALWAYS,
            WindowInsetsHelper.resolveDisplayCutoutMode(Build.VERSION_CODES.UPSIDE_DOWN_CAKE)
        )
        assertEquals(
            WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_ALWAYS,
            WindowInsetsHelper.resolveDisplayCutoutMode(Build.VERSION_CODES.VANILLA_ICE_CREAM)
        )
    }
}
