package com.ticketreservation.sunlightalarm

import android.content.Context
import android.graphics.Canvas
import android.graphics.LinearGradient
import android.graphics.Paint
import android.graphics.RectF
import android.graphics.Shader
import android.util.AttributeSet
import android.view.MotionEvent
import android.view.View
import kotlin.math.abs
import kotlin.math.roundToInt

/**
 * Smooth 60fps Canvas-based YouTube-style timeline scrubber with color-coded event dots.
 */
class TimelineScrubberView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
    defStyleAttr: Int = 0
) : View(context, attrs, defStyleAttr) {

    var onFrameSelectedListener: ((index: Int, fromUser: Boolean) -> Unit)? = null

    private var frames: List<SeatTimelineStore.TimelineFrame> = emptyList()
    private var selectedIndex: Int = 0
    private var isDragging: Boolean = false

    private val density = resources.displayMetrics.density
    private val trackHeight = 7f * density
    private val horizontalPad = 16f * density
    private val thumbRadius = 9f * density
    private val thumbGlowRadius = 15f * density
    private val dotRadius = 5.5f * density
    private val dotActiveRadius = 7f * density
    private val dotTapSlop = 22f * density

    private val trackRect = RectF()
    private val progressRect = RectF()

    private val trackPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = 0xFF1E293B.toInt()
        style = Paint.Style.FILL
    }
    private val progressPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.FILL
    }
    private val dotPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.FILL
    }
    private val dotBorderPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = 0xFF0F1219.toInt()
        style = Paint.Style.STROKE
        strokeWidth = 2f * density
    }
    private val activeHaloPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = 0x73FFFFFF
        style = Paint.Style.STROKE
        strokeWidth = 2.5f * density
    }
    private val thumbGlowPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = 0x3838BDF8
        style = Paint.Style.FILL
    }
    private val thumbFillPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = 0xFFF8FAFC.toInt()
        style = Paint.Style.FILL
    }
    private val thumbStrokePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = 0xFF0284C7.toInt()
        style = Paint.Style.STROKE
        strokeWidth = 2.5f * density
    }

    private var lastGradientWidth = -1f

    init {
        isClickable = true
        isFocusable = true
        contentDescription = "Palazzo seat timeline scrubber"
    }

    fun setFrames(newFrames: List<SeatTimelineStore.TimelineFrame>, targetIndex: Int) {
        frames = newFrames
        selectedIndex = if (newFrames.isEmpty()) 0 else targetIndex.coerceIn(0, newFrames.lastIndex)
        invalidate()
    }

    fun setSelectedIndex(index: Int) {
        if (frames.isEmpty()) {
            selectedIndex = 0
        } else {
            selectedIndex = index.coerceIn(0, frames.lastIndex)
        }
        invalidate()
    }

    override fun onMeasure(widthMeasureSpec: Int, heightMeasureSpec: Int) {
        val desiredHeight = (46f * density).roundToInt()
        val w = resolveSize((240f * density).roundToInt(), widthMeasureSpec)
        val h = resolveSize(desiredHeight, heightMeasureSpec)
        setMeasuredDimension(w, h)
    }

    private fun trackLeft(): Float = paddingLeft + horizontalPad
    private fun trackRight(): Float = (width - paddingRight - horizontalPad).coerceAtLeast(trackLeft() + 1f)
    private fun xForIndex(index: Int): Float {
        val left = trackLeft()
        val right = trackRight()
        if (frames.size <= 1) return (left + right) / 2f
        val ratio = index.toFloat() / (frames.size - 1).toFloat()
        return left + ratio * (right - left)
    }

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        val left = trackLeft()
        val right = trackRight()
        val cy = height / 2f
        val halfH = trackHeight / 2f
        trackRect.set(left, cy - halfH, right, cy + halfH)
        canvas.drawRoundRect(trackRect, halfH, halfH, trackPaint)

        if (frames.isEmpty()) return

        val thumbX = if (frames.size == 1) right else xForIndex(selectedIndex)
        if (lastGradientWidth != (right - left)) {
            lastGradientWidth = right - left
            progressPaint.shader = LinearGradient(
                left, 0f, right, 0f,
                0xFF0284C7.toInt(),
                0xFF38BDF8.toInt(),
                Shader.TileMode.CLAMP
            )
        }
        progressRect.set(left, cy - halfH, thumbX.coerceIn(left, right), cy + halfH)
        canvas.drawRoundRect(progressRect, halfH, halfH, progressPaint)

        // Draw event markers along the track before the thumb border.
        for (i in frames.indices) {
            val evType = frames[i].dotEventType
            if (evType.isEmpty()) continue
            val dx = xForIndex(i)
            val isActive = i == selectedIndex
            val r = if (isActive) dotActiveRadius else dotRadius
            dotPaint.color = SeatTimelineStore.dotColorForEvent(evType)
            if (isActive) {
                canvas.drawCircle(dx, cy, r + 2.5f * density, activeHaloPaint)
            }
            canvas.drawCircle(dx, cy, r, dotPaint)
            canvas.drawCircle(dx, cy, r, dotBorderPaint)
        }

        // Thumb indicator
        val cx = if (frames.size == 1) (left + right) / 2f else thumbX
        canvas.drawCircle(cx, cy, thumbGlowRadius, thumbGlowPaint)
        canvas.drawCircle(cx, cy, thumbRadius, thumbFillPaint)
        canvas.drawCircle(cx, cy, thumbRadius, thumbStrokePaint)
    }

    override fun onTouchEvent(event: MotionEvent): Boolean {
        if (frames.isEmpty()) return super.onTouchEvent(event)
        when (event.actionMasked) {
            MotionEvent.ACTION_DOWN -> {
                parent?.requestDisallowInterceptTouchEvent(true)
                isDragging = true
                val snappedDot = findNearestDotIndex(event.x)
                val target = snappedDot ?: indexForX(event.x)
                selectFromUser(target)
                return true
            }
            MotionEvent.ACTION_MOVE -> {
                if (isDragging) {
                    selectFromUser(indexForX(event.x))
                    return true
                }
            }
            MotionEvent.ACTION_UP -> {
                if (isDragging) {
                    isDragging = false
                    parent?.requestDisallowInterceptTouchEvent(false)
                    performClick()
                    return true
                }
            }
            MotionEvent.ACTION_CANCEL -> {
                isDragging = false
                parent?.requestDisallowInterceptTouchEvent(false)
                return true
            }
        }
        return super.onTouchEvent(event)
    }

    override fun performClick(): Boolean {
        super.performClick()
        return true
    }

    private fun findNearestDotIndex(x: Float): Int? {
        var bestIdx: Int? = null
        var bestDist = dotTapSlop
        for (i in frames.indices) {
            if (frames[i].dotEventType.isEmpty()) continue
            val dist = abs(x - xForIndex(i))
            if (dist <= bestDist) {
                bestDist = dist
                bestIdx = i
            }
        }
        return bestIdx
    }

    private fun indexForX(x: Float): Int {
        if (frames.size <= 1) return 0
        val left = trackLeft()
        val right = trackRight()
        val ratio = ((x - left) / (right - left)).coerceIn(0f, 1f)
        return (ratio * (frames.size - 1)).roundToInt().coerceIn(0, frames.lastIndex)
    }

    private fun selectFromUser(index: Int) {
        if (index != selectedIndex) {
            selectedIndex = index
            invalidate()
            onFrameSelectedListener?.invoke(index, true)
        } else {
            invalidate()
            onFrameSelectedListener?.invoke(index, true)
        }
    }
}
