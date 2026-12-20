package com.ticketreservation.sunlightalarm

import android.content.Context
import android.graphics.Canvas
import android.graphics.Paint
import android.graphics.RectF
import android.util.AttributeSet
import android.view.View
import kotlin.math.max
import kotlin.math.min
import kotlin.math.roundToInt

/**
 * Compact Canvas auditorium trend visualization.
 * Renders a mini seat grid when `occupancy_b64` + `layout_rows` are present,
 * or row-level occupancy bars highlighting prime rows H/F/I/G/E otherwise.
 */
class MiniSeatMapView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
    defStyleAttr: Int = 0
) : View(context, attrs, defStyleAttr) {

    private var frame: SeatTimelineStore.TimelineFrame? = null
    private var decodedStates: IntArray = IntArray(0)
    private var rowCounts: List<SeatTimelineStore.RowCountStat> = emptyList()
    private var cachedGridTotalSeats: Int = 0
    private var lastHasGrid: Boolean = false
    private var lastRowCount: Int = 0
    private val density = resources.displayMetrics.density

    private val rectF = RectF()
    private val seatPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val primeStrokePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = 0xFF86EFAC.toInt()
        style = Paint.Style.STROKE
        strokeWidth = 1f * density
    }
    private val screenPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = 0xFF38BDF8.toInt()
        style = Paint.Style.STROKE
        strokeWidth = 2.5f * density
    }
    private val labelPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        textSize = 9.5f * density
        textAlign = Paint.Align.CENTER
    }
    private val countTextPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        textSize = 9.5f * density
        color = 0xFFCBD5E1.toInt()
        textAlign = Paint.Align.RIGHT
    }
    private val screenTextPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        textSize = 9f * density
        color = 0xFF94A3B8.toInt()
        textAlign = Paint.Align.CENTER
        letterSpacing = 0.2f
    }
    private val barBgPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = 0xFF1E293B.toInt()
        style = Paint.Style.FILL
    }
    private val barOpenPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = 0xFF10B981.toInt()
        style = Paint.Style.FILL
    }
    private val emptyTextPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        textSize = 12f * density
        color = 0xFF94A3B8.toInt()
        textAlign = Paint.Align.CENTER
    }

    fun setFrame(newFrame: SeatTimelineStore.TimelineFrame?) {
        frame = newFrame
        if (newFrame == null) {
            decodedStates = IntArray(0)
            rowCounts = emptyList()
            cachedGridTotalSeats = 0
        } else {
            val totalGridSeats = newFrame.layoutRows.sumOf { it.count.coerceAtLeast(0) }
            cachedGridTotalSeats = totalGridSeats
            decodedStates = if (newFrame.occupancyB64.isNotBlank() && totalGridSeats > 0) {
                SeatTimelineStore.decodeOccupancyB64(newFrame.occupancyB64, totalGridSeats)
            } else {
                IntArray(0)
            }
            val gridAvailable = totalGridSeats > 0 && decodedStates.size == totalGridSeats
            rowCounts = if (gridAvailable) {
                emptyList()
            } else {
                SeatTimelineStore.deriveRowCounts(newFrame)
            }
        }
        val nextHasGrid = hasGrid()
        val nextRowCount = if (nextHasGrid) {
            frame?.layoutRows?.size ?: 0
        } else {
            rowCounts.size
        }
        if (nextHasGrid != lastHasGrid || nextRowCount != lastRowCount) {
            lastHasGrid = nextHasGrid
            lastRowCount = nextRowCount
            requestLayout()
        }
        invalidate()
    }

    private fun hasGrid(): Boolean =
        cachedGridTotalSeats > 0 && decodedStates.size == cachedGridTotalSeats

    override fun onMeasure(widthMeasureSpec: Int, heightMeasureSpec: Int) {
        val w = MeasureSpec.getSize(widthMeasureSpec).coerceAtLeast((220f * density).roundToInt())
        val rowsCount = if (hasGrid()) {
            frame?.layoutRows?.size ?: 0
        } else {
            rowCounts.size
        }
        val contentHeight = if (rowsCount == 0) {
            (72f * density).roundToInt()
        } else if (hasGrid()) {
            val topHeader = 26f * density
            val rowH = (12f * density).coerceAtLeast(min(15f * density, 210f * density / max(1, rowsCount)))
            (topHeader + rowsCount * rowH + 14f * density).roundToInt()
        } else {
            (24f * density + rowsCount * 16f * density + 10f * density).roundToInt()
        }
        val h = resolveSize(contentHeight.coerceIn((72f * density).roundToInt(), (320f * density).roundToInt()), heightMeasureSpec)
        setMeasuredDimension(w, h)
    }

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        val f = frame
        if (f == null) {
            canvas.drawText("No frame data", width / 2f, height / 2f + 4f * density, emptyTextPaint)
            return
        }

        // Screen bar header
        val screenPadX = width * 0.18f
        canvas.drawLine(screenPadX, 18f * density, width - screenPadX, 18f * density, screenPaint)
        canvas.drawText("SCREEN THIS WAY", width / 2f, 12f * density, screenTextPaint)

        if (hasGrid()) {
            drawSeatGrid(canvas, f)
        } else if (rowCounts.isNotEmpty()) {
            drawRowBars(canvas)
        } else {
            canvas.drawText("Summary only — row grid omitted", width / 2f, height / 2f + 8f * density, emptyTextPaint)
        }
    }

    private fun drawSeatGrid(canvas: Canvas, f: SeatTimelineStore.TimelineFrame) {
        val rows = f.layoutRows
        val maxCols = rows.maxOfOrNull { it.count } ?: return
        if (maxCols <= 0) return

        val labelColW = 24f * density
        val topY = 26f * density
        val availW = (width - labelColW * 2f - 8f * density).coerceAtLeast(60f * density)
        val availH = (height - topY - 8f * density).coerceAtLeast(40f * density)
        val cellStepX = availW / maxCols.toFloat()
        val cellStepY = availH / rows.size.toFloat()
        val cellSize = min(cellStepX, cellStepY).coerceAtLeast(3f * density)
        val gap = (cellSize * 0.18f).coerceAtLeast(0.8f * density)
        val box = (cellSize - gap).coerceAtLeast(2f * density)
        val corner = (box * 0.25f).coerceAtLeast(1f)

        var offset = 0
        for ((rIdx, lr) in rows.withIndex()) {
            val isPrime = lr.row in SeatTimelineStore.PRIME_ROW_SET
            val rowW = lr.count * cellSize
            val startX = (width - rowW) / 2f
            val y = topY + rIdx * cellStepY + (cellStepY - box) / 2f
            val textY = y + box * 0.85f

            labelPaint.color = if (isPrime) 0xFF86EFAC.toInt() else 0xFF64748B.toInt()
            labelPaint.isFakeBoldText = isPrime
            canvas.drawText(lr.row, labelColW / 2f, textY, labelPaint)
            canvas.drawText(lr.row, width - labelColW / 2f, textY, labelPaint)

            for (c in 0 until lr.count) {
                val st = decodedStates[offset + c]
                seatPaint.color = when (st) {
                    SeatTimelineStore.STATE_OPEN -> 0xFF10B981.toInt()
                    SeatTimelineStore.STATE_BOOKED -> 0xFF334155.toInt()
                    SeatTimelineStore.STATE_BLOCKED -> 0xFF1E293B.toInt()
                    else -> 0xFF64748B.toInt()
                }
                val x = startX + c * cellSize + gap / 2f
                rectF.set(x, y, x + box, y + box)
                canvas.drawRoundRect(rectF, corner, corner, seatPaint)
                if (isPrime && st == SeatTimelineStore.STATE_OPEN) {
                    canvas.drawRoundRect(rectF, corner, corner, primeStrokePaint)
                }
            }
            offset += lr.count
        }
    }

    private fun drawRowBars(canvas: Canvas) {
        val topY = 26f * density
        val rowStep = ((height - topY - 6f * density) / max(1, rowCounts.size)).coerceAtLeast(10f * density)
        val barH = (rowStep * 0.56f).coerceIn(5f * density, 10f * density)
        val barLeft = 30f * density
        val barRight = (width - 56f * density).coerceAtLeast(barLeft + 40f * density)
        val barW = barRight - barLeft

        for ((idx, rc) in rowCounts.withIndex()) {
            val isPrime = rc.row in SeatTimelineStore.PRIME_ROW_SET
            val yCenter = topY + idx * rowStep + rowStep / 2f
            val yTop = yCenter - barH / 2f

            labelPaint.color = if (isPrime) 0xFF86EFAC.toInt() else 0xFF94A3B8.toInt()
            labelPaint.isFakeBoldText = isPrime
            canvas.drawText(rc.row, 14f * density, yCenter + 3.5f * density, labelPaint)

            rectF.set(barLeft, yTop, barRight, yTop + barH)
            canvas.drawRoundRect(rectF, barH / 2f, barH / 2f, barBgPaint)

            val bookable = rc.open + rc.booked
            val ratio = if (bookable > 0) rc.open.toFloat() / bookable.toFloat() else 0f
            if (ratio > 0f) {
                barOpenPaint.color = if (isPrime) 0xFF22C55E.toInt() else 0xFF10B981.toInt()
                rectF.set(barLeft, yTop, barLeft + barW * ratio, yTop + barH)
                canvas.drawRoundRect(rectF, barH / 2f, barH / 2f, barOpenPaint)
            }
            countTextPaint.color = if (isPrime && rc.open > 0) 0xFF86EFAC.toInt() else 0xFF94A3B8.toInt()
            canvas.drawText("${rc.open}/$bookable", width - 4f * density, yCenter + 3.5f * density, countTextPaint)
        }
    }
}
