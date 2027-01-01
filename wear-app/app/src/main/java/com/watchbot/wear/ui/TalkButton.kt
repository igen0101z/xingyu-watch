package com.watchbot.wear.ui

import android.content.Context
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.RectF
import android.graphics.Typeface
import android.graphics.drawable.Drawable
import androidx.core.content.ContextCompat
import com.watchbot.wear.R
import com.watchbot.wear.avatar.BotStatus

/**
 * The button at the bottom of the main screen (A-M12): round, with a microphone, and a pill with words only while the
 * watch is not connected. It is dark and lets a little of the drawing through, with an edge in the character's colour, so
 * that the icon can be read on white clothes and on black ones. While the watch listens it is white: a red button would
 * not say anything on a character whose colour is red.
 *
 * Only drawn here. The whole lower part of the screen takes the tap, see `MainActivity`.
 */
internal class TalkButton(private val context: Context) {
    private val fill = Paint(Paint.ANTI_ALIAS_FLAG)
    private val edge = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.STROKE }
    private val words = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        textAlign = Paint.Align.LEFT
        typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
    }
    private val rect = RectF()
    private val icons = HashMap<Int, Drawable?>()

    /** [r] is half the width of the screen, [bottom] its lower edge. */
    fun draw(canvas: Canvas, cx: Float, bottom: Float, r: Float, status: BotStatus, muted: Boolean, colors: WatchConsoleTheme.Palette) {
        val cy = bottom - r * CENTER
        val size = r * SIZE
        val listening = status == BotStatus.LISTENING
        fill.color = if (listening) Color.argb(235, 255, 255, 255) else WatchConsoleTheme.seeThrough(colors.sel, ALPHA)
        canvas.drawCircle(cx, cy, size / 2f, fill)
        if (!listening) {
            edge.color = colors.acc
            edge.strokeWidth = r * EDGE
            canvas.drawCircle(cx, cy, size / 2f - r * EDGE / 2f, edge)
        }
        when (status) {
            BotStatus.LISTENING -> drawStop(canvas, cx, cy, r, RECORDING)
            BotStatus.SPEAKING -> drawStop(canvas, cx, cy, r, colors.onSel)
            BotStatus.THINKING -> {
                fill.color = colors.onSel
                for (i in -1..1) canvas.drawCircle(cx + i * r * 0.058f, cy, r * 0.018f, fill)
            }
            else -> drawIcon(canvas, R.drawable.ic_lucide_mic, cx, cy, r * 0.165f, colors.onSel)
        }
        if (muted && !listening) {
            val x = cx + size * 0.42f
            val y = cy - size * 0.42f
            fill.color = WatchConsoleTheme.SURFACE_MAIN
            canvas.drawCircle(x, y, r * 0.075f, fill)
            drawIcon(canvas, R.drawable.ic_lucide_volume_x, x, y, r * 0.1f, WatchConsoleTheme.WARN)
        }
    }

    /** Not connected: what is wrong or what a tap does. [asks] is for a tap that helps, and stands out. */
    fun drawWords(canvas: Canvas, cx: Float, bottom: Float, r: Float, text: String, icon: Int?, asks: Boolean, colors: WatchConsoleTheme.Palette) {
        val cy = bottom - r * CENTER
        val iconSize = if (icon == null) 0f else r * 0.13f
        val gap = if (icon == null) 0f else r * 0.05f
        words.textSize = r * 0.115f
        val width = iconSize + gap + words.measureText(text)
        val halfW = width / 2f + r * 0.115f
        val halfH = r * WORDS_HEIGHT / 2f
        rect.set(cx - halfW, cy - halfH, cx + halfW, cy + halfH)
        fill.color = if (asks) colors.fill else WatchConsoleTheme.seeThrough(WatchConsoleTheme.SURFACE_MAIN, ALPHA)
        canvas.drawRoundRect(rect, halfH, halfH, fill)
        var x = cx - width / 2f
        if (icon != null) {
            drawIcon(canvas, icon, x + iconSize / 2f, cy, iconSize, Color.WHITE)
            x += iconSize + gap
        }
        words.color = if (asks) Color.WHITE else WatchConsoleTheme.TEXT_PRIMARY
        canvas.drawText(text, x, cy - (words.ascent() + words.descent()) / 2f, words)
    }

    private fun drawStop(canvas: Canvas, cx: Float, cy: Float, r: Float, color: Int) {
        val half = r * 0.055f
        fill.color = color
        rect.set(cx - half, cy - half, cx + half, cy + half)
        canvas.drawRoundRect(rect, r * 0.02f, r * 0.02f, fill)
    }

    private fun drawIcon(canvas: Canvas, id: Int, cx: Float, cy: Float, size: Float, color: Int) {
        val icon = icons.getOrPut(id) { ContextCompat.getDrawable(context, id)?.mutate() } ?: return
        icon.setTint(color)
        icon.setBounds((cx - size / 2f).toInt(), (cy - size / 2f).toInt(), (cx + size / 2f).toInt(), (cy + size / 2f).toInt())
        icon.draw(canvas)
    }

    companion object {
        // In parts of half the screen's width, like everything on the main screen
        const val SIZE = 0.32f
        const val CENTER = 0.23f
        const val WORDS_HEIGHT = 0.25f
        private const val EDGE = 0.0125f
        private const val ALPHA = 204
        private val RECORDING = Color.rgb(201, 48, 60)
    }
}
