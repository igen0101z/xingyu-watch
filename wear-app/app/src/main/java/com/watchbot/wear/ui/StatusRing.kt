package com.watchbot.wear.ui

import android.animation.ValueAnimator
import android.content.Context
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Matrix
import android.graphics.Paint
import android.graphics.RadialGradient
import android.graphics.RectF
import android.graphics.Shader
import android.view.View
import android.view.animation.LinearInterpolator
import com.watchbot.wear.avatar.BotStatus
import kotlin.math.PI
import kotlin.math.cos
import kotlin.math.min

/**
 * The ring around the main screen while the watch listens, thinks or speaks. Its colour says which of them it is, the same
 * for every character, and it breathes.
 *
 * It is a view of its own so that breathing costs next to nothing: the ring is drawn once for a colour, after that only
 * the alpha of the view changes, and the clock and the subtitle over the character are not drawn again.
 */
internal class StatusRing(context: Context) : View(context) {
    private val line = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.STROKE }
    private val glow = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.STROKE }
    private val rect = RectF()
    private var color = 0
    private var seen = false

    /** How much of it is to be seen while the settings come up over the main screen, 1 to 0. */
    var shown = 1f
        set(value) {
            field = value
            keepBreathing()
        }

    private val breath = ValueAnimator.ofFloat(0f, 1f).apply {
        duration = BREATH_MS
        repeatCount = ValueAnimator.INFINITE
        interpolator = LinearInterpolator()
        addUpdateListener { breathe() }
    }

    init {
        visibility = GONE
        importantForAccessibility = IMPORTANT_FOR_ACCESSIBILITY_NO
    }

    fun show(status: BotStatus) {
        val next = when (status) {
            BotStatus.LISTENING -> Color.rgb(56, 189, 248)
            BotStatus.THINKING -> Color.rgb(167, 139, 250)
            BotStatus.SPEAKING -> Color.rgb(244, 114, 182)
            else -> 0
        }
        if (next == color) return
        color = next
        colorGlow()
        visibility = if (next == 0) GONE else VISIBLE
        breath.cancel() // a new colour begins bright
        keepBreathing()
        invalidate()
    }

    /** Only while somebody can see it, and not on a watch whose animations are turned off. */
    private fun keepBreathing() {
        if (seen && shown > 0f && color != 0 && ValueAnimator.areAnimatorsEnabled()) {
            if (!breath.isStarted) breath.start()
        } else {
            breath.cancel()
        }
        breathe()
    }

    private fun breathe() {
        alpha = shown * (if (breath.isStarted) brightness(breath.animatedFraction) else 1f)
    }

    override fun onVisibilityAggregated(isVisible: Boolean) {
        super.onVisibilityAggregated(isVisible)
        seen = isVisible
        keepBreathing()
    }

    override fun onDetachedFromWindow() {
        breath.cancel()
        super.onDetachedFromWindow()
    }

    /** The line and the glow lie side by side, so the alpha needs no layer. */
    override fun hasOverlappingRendering() = false

    override fun onSizeChanged(w: Int, h: Int, oldw: Int, oldh: Int) = colorGlow()

    private fun colorGlow() {
        val r = min(width, height) * 0.5f
        if (r <= 0f || color == 0) return
        val clear = color and 0xFFFFFF
        glow.shader = RadialGradient(
            width * 0.5f, height * 0.5f, r,
            intArrayOf(clear, clear, (GLOW_ALPHA shl 24) or clear),
            floatArrayOf(0f, 1f - LINE - GLOW, 1f - LINE),
            Shader.TileMode.CLAMP,
        ).apply { setLocalMatrix(Matrix().apply { setScale(width * 0.5f / r, height * 0.5f / r, width * 0.5f, height * 0.5f) }) }
    }

    override fun onDraw(canvas: Canvas) {
        val r = min(width, height) * 0.5f
        if (r <= 0f || color == 0) return
        fun ring(from: Float, wide: Float, paint: Paint) {
            paint.strokeWidth = r * wide
            val inset = r * (from + wide * 0.5f)
            rect.set(inset, inset, width - inset, height - inset)
            canvas.drawOval(rect, paint)
        }
        ring(LINE, GLOW, glow)
        line.color = color
        ring(EDGE, LINE - EDGE, line)
    }

    internal companion object {
        // In parts of half the screen's width
        private const val EDGE = 0.008f
        private const val LINE = 0.04f
        private const val GLOW = 0.075f
        private const val GLOW_ALPHA = 120
        private const val DIMMEST = 0.32f
        private const val BREATH_MS = 2800L

        /** Bright at both ends of a breath, dim in the middle. [t] goes from 0 to 1. */
        fun brightness(t: Float): Float = DIMMEST + (1f - DIMMEST) * (0.5f + 0.5f * cos(t * 2f * PI.toFloat()))
    }
}
