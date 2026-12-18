package com.ticketreservation.sunlightalarm

import android.annotation.SuppressLint
import android.os.Build
import android.view.View
import android.view.WindowManager
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat

/**
 * Applies system bar and display cutout window insets as view padding on top of
 * the view's initial XML padding so Android 15 edge-to-edge content never clashes
 * with status bars, punch-hole camera cutouts, or gesture/navigation bars.
 */
object WindowInsetsHelper {

    data class Padding(
        val left: Int,
        val top: Int,
        val right: Int,
        val bottom: Int
    )

    internal fun combinePadding(
        baseLeft: Int,
        baseTop: Int,
        baseRight: Int,
        baseBottom: Int,
        insetLeft: Int,
        insetTop: Int,
        insetRight: Int,
        insetBottom: Int
    ): Padding = Padding(
        left = baseLeft + insetLeft,
        top = baseTop + insetTop,
        right = baseRight + insetRight,
        bottom = baseBottom + insetBottom
    )

    @SuppressLint("InlinedApi")
    internal fun resolveDisplayCutoutMode(sdkInt: Int): Int? = when {
        sdkInt >= Build.VERSION_CODES.R ->
            WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_ALWAYS
        sdkInt >= Build.VERSION_CODES.P ->
            WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES
        else -> null
    }

    /**
     * Allows full-screen alarm activities and overlays to paint their background
     * edge-to-edge around display cutouts on API 28+ (`SHORT_EDGES`) and API 30+ (`ALWAYS`).
     */
    fun applyDisplayCutoutMode(params: WindowManager.LayoutParams) {
        val mode = resolveDisplayCutoutMode(Build.VERSION.SDK_INT) ?: return
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            params.layoutInDisplayCutoutMode = mode
        }
    }

    @JvmOverloads
    fun applySystemAndCutoutPadding(view: View, includeIme: Boolean = false) {
        val baseLeft = view.paddingLeft
        val baseTop = view.paddingTop
        val baseRight = view.paddingRight
        val baseBottom = view.paddingBottom

        val baseMask = WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout()
        val insetMask = if (includeIme) baseMask or WindowInsetsCompat.Type.ime() else baseMask

        ViewCompat.setOnApplyWindowInsetsListener(view) { v, insets ->
            val sys = insets.getInsets(insetMask)
            val combined = combinePadding(
                baseLeft = baseLeft,
                baseTop = baseTop,
                baseRight = baseRight,
                baseBottom = baseBottom,
                insetLeft = sys.left,
                insetTop = sys.top,
                insetRight = sys.right,
                insetBottom = sys.bottom
            )
            v.setPadding(combined.left, combined.top, combined.right, combined.bottom)
            insets
        }

        if (view.isAttachedToWindow) {
            ViewCompat.requestApplyInsets(view)
        } else {
            view.addOnAttachStateChangeListener(object : View.OnAttachStateChangeListener {
                override fun onViewAttachedToWindow(v: View) {
                    v.removeOnAttachStateChangeListener(this)
                    ViewCompat.requestApplyInsets(v)
                }

                override fun onViewDetachedFromWindow(v: View) = Unit
            })
        }
    }
}
