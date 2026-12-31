package com.watchbot.wear.ui

import android.content.Context
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.LinearGradient
import android.graphics.Paint
import android.graphics.Path
import android.graphics.RectF
import android.graphics.Shader
import android.graphics.Typeface
import android.media.AudioManager
import android.os.Handler
import android.os.Looper
import android.text.Layout
import android.text.StaticLayout
import android.text.TextPaint
import android.text.TextUtils
import android.text.format.DateFormat
import android.util.AttributeSet
import android.view.View
import com.watchbot.wear.R
import com.watchbot.wear.avatar.BotStatus
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import kotlin.math.min

/**
 * What lies over the character on the main screen:
 * - Top stays 100% uncluttered: curved 10-o'clock date, 2-o'clock battery, hairline accent arc, clean clock
 * - Bottom: one round button to talk, see `TalkButton`
 * - Synced bottom subtitles & glowing active-voice bezel ring
 */
class WatchOverlayView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
) : View(context, attrs) {

    enum class ConnectionPrompt {
        NONE,
        NEEDS_PAIRING,
        REPLACED,
    }

    private var botStatus: BotStatus = BotStatus.OFFLINE
    private var connectionPrompt: ConnectionPrompt = ConnectionPrompt.NONE
    private var engineLabel: String = "oMLX"
    private var profileId: String = "qianwen"
    private var profileBadge: String = "🌸"
    private var profileThemeColorHex: String? = null
    private var buttonColors = WatchConsoleTheme.paletteFor(null)
    private val talkButton = TalkButton(context)
    private var batteryPercent: Int = 100
    private var subtitle: String = ""
    private var subtitleHideAtMs: Long = 0L
    private var telemetryBadge: String = ""
    private var telemetryBadgeHeading: String = "" // a small line above it
    private var telemetryBadgeHideAtMs: Long = 0L
    private var pushToTalkMode: Boolean = false

    private val audioManager: AudioManager? =
        context.getSystemService(Context.AUDIO_SERVICE) as? AudioManager

    private val handler = Handler(Looper.getMainLooper())
    private var clockActive = false
    private val clockTicker = object : Runnable {
        override fun run() {
            if (!clockActive) return
            val nowMs = System.currentTimeMillis()
            if (subtitleHideAtMs > 0L && nowMs >= subtitleHideAtMs) {
                subtitle = ""
                subtitleHideAtMs = 0L
            }
            if (telemetryBadgeHideAtMs > 0L && nowMs >= telemetryBadgeHideAtMs) {
                telemetryBadge = ""
                telemetryBadgeHideAtMs = 0L
            }
            invalidate()
            handler.postDelayed(this, 1000L)
        }
    }

    fun setClockActive(active: Boolean) {
        if (clockActive == active) return
        clockActive = active
        handler.removeCallbacks(clockTicker)
        if (active) {
            handler.post(clockTicker)
        }
    }

    private val clockPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.WHITE
        textAlign = Paint.Align.CENTER
        typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
        letterSpacing = 0.03f
        setShadowLayer(7f, 0f, 2f, Color.argb(195, 0, 0, 0))
    }

    private val arcTextPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        textAlign = Paint.Align.CENTER
        typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
        letterSpacing = 0.04f
        setShadowLayer(4f, 0f, 1.5f, Color.argb(200, 0, 0, 0))
    }

    private val badgeTextPaint = TextPaint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.WHITE
        textAlign = Paint.Align.CENTER
        typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
        setShadowLayer(3f, 0f, 1f, Color.argb(150, 0, 0, 0))
    }

    private val subtitlePaint = TextPaint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.WHITE
        typeface = Typeface.create(Typeface.SANS_SERIF, Typeface.BOLD)
        setShadowLayer(5f, 0f, 2f, Color.argb(230, 0, 0, 0))
    }

    private val ringPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.ROUND
    }

    private val strokePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.ROUND
    }

    private val scrimPaint = Paint(Paint.ANTI_ALIAS_FLAG)
    private val fillPaint = Paint(Paint.ANTI_ALIAS_FLAG)
    private val rect = RectF()
    private val arcRect = RectF()
    private val arcPath = Path()

    private val timeFmt = SimpleDateFormat("H:mm", Locale.getDefault())
    private val dateFmt = Locale.getDefault().let {
        SimpleDateFormat(if (it.language == "zh") "M.d E" else DateFormat.getBestDateTimePattern(it, "EEEMd"), it)
    }

    fun setStatus(status: BotStatus, engine: String? = null) {
        botStatus = status
        if (status != BotStatus.OFFLINE) {
            connectionPrompt = ConnectionPrompt.NONE
        }
        if (!engine.isNullOrBlank()) {
            engineLabel = when (engine) {
                "gemini_live" -> "Gemini"
                "hybrid" -> "Hybrid"
                "anthropic" -> "Claude"
                "openai_compat" -> "API"
                else -> "oMLX"
            }
        }
        invalidate()
    }

    fun setConnectionPrompt(prompt: ConnectionPrompt) {
        if (connectionPrompt == prompt) return
        connectionPrompt = prompt
        invalidate()
    }

    fun setProfile(
        name: String,
        badge: String,
        engine: String? = null,
        id: String? = null,
        themeColorHex: String? = null,
    ) {
        if (!id.isNullOrBlank()) {
            profileId = id
        } else if (name.contains("哈基米")) {
            profileId = "gemini"
        } else if (name.contains("千問")) {
            profileId = "qianwen"
        }
        if (badge.isNotBlank()) profileBadge = badge
        if (!themeColorHex.isNullOrBlank()) {
            profileThemeColorHex = themeColorHex
            buttonColors = WatchConsoleTheme.paletteFor(themeColorHex)
        }
        if (!engine.isNullOrBlank()) {
            engineLabel = when (engine) {
                "gemini_live" -> "Gemini"
                "hybrid" -> "Hybrid"
                "anthropic" -> "Claude"
                "openai_compat" -> "API"
                else -> "oMLX"
            }
        }
        invalidate()
    }

    fun setBattery(percent: Int) {
        batteryPercent = percent.coerceIn(0, 100)
        invalidate()
    }

    fun setPushToTalk(ptt: Boolean) {
        pushToTalkMode = ptt
        invalidate()
    }

    fun showLiveCue(sentence: String) {
        val cleaned = sentence.trim()
        if (cleaned.isEmpty()) return
        subtitle = cleaned
        subtitleHideAtMs = 0L
        invalidate()
    }

    fun scheduleSubtitleFadeAfterAudio(delayMs: Long = 3200L) {
        if (subtitle.isNotBlank()) {
            subtitleHideAtMs = maxOf(subtitleHideAtMs, System.currentTimeMillis() + delayMs) // a message keeps its own time
        }
    }

    fun clearSubtitle() {
        subtitle = ""
        subtitleHideAtMs = 0L
        invalidate()
    }

    fun updateSubtitle(text: String, append: Boolean, final: Boolean) {
        val combined = if (append) subtitle + text else text
        subtitle = extractActiveSentence(combined)
        subtitleHideAtMs = if (final) System.currentTimeMillis() + 4500L else 0L
        invalidate()
    }

    private fun extractActiveSentence(raw: String): String {
        val trimmed = raw.trim()
        if (trimmed.length <= 32) return trimmed
        val parts = trimmed.split(Regex("(?<=[。！？!?\\n])"))
            .map { it.trim() }
            .filter { it.isNotEmpty() }
        return parts.lastOrNull() ?: trimmed
    }

    /** One line, or a small heading and a larger line below it. A name that somebody made up can be long: it gets smaller, then it is cut (C-74). */
    private fun drawBadge(canvas: Canvas, w: Float, h: Float, cx: Float, r: Float, accent: Int) {
        val two = telemetryBadgeHeading.isNotBlank()
        val top = h * 0.236f - r * 0.055f
        val tall = r * (if (two) 0.225f else 0.110f)
        val corner = if (two) r * 0.095f else tall * 0.5f
        val room = w * (if (two) 0.62f else 0.56f) - r * 0.14f

        val headSize = r * 0.058f
        badgeTextPaint.textSize = headSize
        val headW = if (two) badgeTextPaint.measureText(telemetryBadgeHeading) else 0f
        val size = r * (if (two) 0.086f else 0.060f)
        badgeTextPaint.textSize = size
        badgeTextPaint.textSize = (size * room / badgeTextPaint.measureText(telemetryBadge)).coerceIn(r * 0.056f, size)
        val line = TextUtils.ellipsize(telemetryBadge, badgeTextPaint, room, TextUtils.TruncateAt.END).toString()
        val wide = maxOf(headW, badgeTextPaint.measureText(line)) + r * (if (two) 0.16f else 0.12f)

        rect.set(cx - wide * 0.5f, top, cx + wide * 0.5f, top + tall)
        fillPaint.color = Color.argb(198, 12, 18, 34)
        canvas.drawRoundRect(rect, corner, corner, fillPaint)
        strokePaint.color = Color.argb(165, Color.red(accent), Color.green(accent), Color.blue(accent))
        strokePaint.strokeWidth = r * 0.0055f
        canvas.drawRoundRect(rect, corner, corner, strokePaint)

        fun middle(y: Float) = y - (badgeTextPaint.ascent() + badgeTextPaint.descent()) * 0.5f
        badgeTextPaint.color = Color.argb(246, 248, 250, 252)
        canvas.drawText(line, cx, middle(top + tall * (if (two) 0.66f else 0.5f)), badgeTextPaint)
        if (!two) return
        badgeTextPaint.textSize = headSize
        badgeTextPaint.color = accent
        canvas.drawText(telemetryBadgeHeading, cx, middle(top + tall * 0.27f), badgeTextPaint)
    }

    fun showTransientMessage(msg: String, durationMs: Long = 3000L) {
        subtitle = msg
        subtitleHideAtMs = System.currentTimeMillis() + durationMs
        invalidate()
    }

    fun showTelemetryBadge(text: String, durationMs: Long = 6500L, heading: String = "") {
        val cleaned = text.trim()
        if (cleaned.isEmpty()) return
        telemetryBadge = cleaned
        telemetryBadgeHeading = heading
        telemetryBadgeHideAtMs = System.currentTimeMillis() + durationMs
        invalidate()
    }

    override fun onAttachedToWindow() {
        super.onAttachedToWindow()
        setClockActive(windowVisibility == View.VISIBLE)
    }

    override fun onWindowVisibilityChanged(visibility: Int) {
        super.onWindowVisibilityChanged(visibility)
        setClockActive(visibility == View.VISIBLE)
    }

    override fun onDetachedFromWindow() {
        setClockActive(false)
        super.onDetachedFromWindow()
    }

    private fun isMediaMuted(): Boolean {
        val am = audioManager ?: return false
        return try {
            am.getStreamVolume(AudioManager.STREAM_MUSIC) <= 0
        } catch (_: Throwable) {
            false
        }
    }

    private fun drawCurvedBezelText(
        canvas: Canvas,
        text: String,
        cx: Float,
        cy: Float,
        arcRadius: Float,
        centerAngleDeg: Float,
        sweepDeg: Float,
        color: Int,
    ) {
        arcRect.set(cx - arcRadius, cy - arcRadius, cx + arcRadius, cy + arcRadius)
        arcPath.reset()
        arcPath.addArc(arcRect, centerAngleDeg - sweepDeg * 0.5f, sweepDeg)
        arcTextPaint.color = color
        val vOffset = -(arcTextPaint.ascent() + arcTextPaint.descent()) * 0.5f
        canvas.drawTextOnPath(text, arcPath, 0f, vOffset, arcTextPaint)
    }

    /** A sentence between the face and the button: a long one gets smaller, and one that still does not fit ends with "…". */
    private fun subtitleLayout(text: String, width: Int, room: Float, r: Float): StaticLayout {
        fun builder() = StaticLayout.Builder.obtain(text, 0, text.length, subtitlePaint, width).setAlignment(Layout.Alignment.ALIGN_CENTER)
        var size = when {
            text.length > 30 -> 0.088f
            text.length > 18 -> 0.098f
            else -> 0.110f
        } * resources.configuration.fontScale.coerceIn(1f, SUBTITLE_LARGEST) // the text size that is set on the watch
        while (true) {
            subtitlePaint.textSize = r * size
            val whole = builder().build()
            if (whole.height <= room) return whole
            if (size <= SUBTITLE_SMALLEST) {
                val lines = (0 until whole.lineCount).count { whole.getLineBottom(it) <= room }.coerceAtLeast(1)
                return builder().setMaxLines(lines).setEllipsize(TextUtils.TruncateAt.END).build()
            }
            size = (size - 0.005f).coerceAtLeast(SUBTITLE_SMALLEST)
        }
    }

    override fun onDraw(canvas: Canvas) {
        val w = width.toFloat()
        val h = height.toFloat()
        if (w <= 0f || h <= 0f) return
        val cx = w * 0.5f
        val cy = h * 0.5f
        val r = min(w, h) * 0.5f

        val isGemini = profileId.equals("gemini", ignoreCase = true)
        val isQianwen = profileId.equals("qianwen", ignoreCase = true)
        val (themeAccent, themeStar) = when {
            isQianwen -> Pair(
                Color.rgb(125, 211, 252),
                Color.rgb(253, 224, 155),
            )
            isGemini -> Pair(
                Color.rgb(192, 132, 252),
                Color.rgb(233, 213, 255),
            )
            else -> {
                val base = try {
                    Color.parseColor(profileThemeColorHex ?: "#06b6d4")
                } catch (_: Throwable) {
                    Color.rgb(6, 182, 212)
                }
                val br = (Color.red(base) + (255 - Color.red(base)) * 0.34f).toInt().coerceIn(0, 255)
                val bg = (Color.green(base) + (255 - Color.green(base)) * 0.34f).toInt().coerceIn(0, 255)
                val bb = (Color.blue(base) + (255 - Color.blue(base)) * 0.34f).toInt().coerceIn(0, 255)
                val sr = (Color.red(base) + (255 - Color.red(base)) * 0.65f).toInt().coerceIn(0, 255)
                val sg = (Color.green(base) + (255 - Color.green(base)) * 0.65f).toInt().coerceIn(0, 255)
                val sb = (Color.blue(base) + (255 - Color.blue(base)) * 0.65f).toInt().coerceIn(0, 255)
                Pair(
                    Color.rgb(br, bg, bb),
                    Color.rgb(sr, sg, sb),
                )
            }
        }

        // 1. Light & tight top scrim so character's beret, bangs, and cat ears shine unobstructed
        scrimPaint.shader = LinearGradient(
            0f, 0f, 0f, h * 0.24f,
            intArrayOf(Color.argb(150, 4, 7, 15), Color.TRANSPARENT),
            null,
            Shader.TileMode.CLAMP,
        )
        canvas.drawRect(0f, 0f, w, h * 0.24f, scrimPaint)
        scrimPaint.shader = null

        // 2. Delicate top-center hairline theme arc (hidden while active status ring glows)
        if (botStatus == BotStatus.IDLE || botStatus == BotStatus.OFFLINE) {
            ringPaint.color = Color.argb(125, Color.red(themeAccent), Color.green(themeAccent), Color.blue(themeAccent))
            ringPaint.strokeWidth = r * 0.010f
            val inset = r * 0.036f
            arcRect.set(cx - (r - inset), cy - (r - inset), cx + (r - inset), cy + (r - inset))
            canvas.drawArc(arcRect, -112f, 44f, false, ringPaint)
        }

        // 3. Curved 10-o'clock date & 2-o'clock battery arcs
        val now = Date()
        val dateStr = dateFmt.format(now).replace("週", "").replace("周", "")
        val textArcR = r * 0.892f
        arcTextPaint.textSize = r * 0.070f
        drawCurvedBezelText(
            canvas = canvas,
            text = dateStr,
            cx = cx,
            cy = cy,
            arcRadius = textArcR,
            centerAngleDeg = -138f,
            sweepDeg = 48f,
            color = Color.argb(232, 226, 232, 240),
        )

        val batteryColor = when {
            batteryPercent <= 15 -> Color.rgb(252, 165, 165)
            batteryPercent <= 25 -> Color.rgb(253, 186, 116)
            else -> Color.argb(240, Color.red(themeStar), Color.green(themeStar), Color.blue(themeStar))
        }
        drawCurvedBezelText(
            canvas = canvas,
            text = "${batteryPercent}%",
            cx = cx,
            cy = cy,
            arcRadius = textArcR,
            centerAngleDeg = -42f,
            sweepDeg = 44f,
            color = batteryColor,
        )

        // 4. Clean centered watch clock (zero clutter below it!)
        clockPaint.textSize = r * 0.198f
        val clockCenterY = h * 0.130f
        val clockBaselineY = clockCenterY - (clockPaint.ascent() + clockPaint.descent()) * 0.5f
        canvas.drawText(timeFmt.format(now), cx, clockBaselineY, clockPaint)

        // 4.5 Transient sensor badge (only shown briefly when character references HR / steps / battery!)
        if (telemetryBadge.isNotBlank()) drawBadge(canvas, w, h, cx, r, themeAccent)

        // 5. Bottom live subtitle overlay (or connection prompt when unpaired / replaced)
        val displaySubtitle = when {
            subtitle.isNotBlank() -> subtitle
            botStatus == BotStatus.OFFLINE && connectionPrompt == ConnectionPrompt.NEEDS_PAIRING -> context.getString(R.string.not_connected_yet)
            botStatus == BotStatus.OFFLINE && connectionPrompt == ConnectionPrompt.REPLACED -> context.getString(R.string.replaced_by_another)
            else -> ""
        }
        if (displaySubtitle.isNotBlank()) {
            scrimPaint.shader = LinearGradient(
                0f, h * 0.58f, 0f, h,
                intArrayOf(Color.TRANSPARENT, Color.argb(192, 0, 0, 0)),
                null,
                Shader.TileMode.CLAMP,
            )
            canvas.drawRect(0f, h * 0.58f, w, h, scrimPaint)
            scrimPaint.shader = null

            val maxTextWidth = (w * 0.78f).toInt().coerceAtLeast(80)
            val layout = subtitleLayout(displaySubtitle, maxTextWidth, h * (SUBTITLE_BOTTOM - SUBTITLE_TOP), r)

            canvas.save()
            canvas.translate((w - maxTextWidth) * 0.5f, h * SUBTITLE_BOTTOM - layout.height)
            layout.draw(canvas)
            canvas.restore()
        }

        // 6. The button to talk
        if (botStatus == BotStatus.OFFLINE) {
            when (connectionPrompt) {
                ConnectionPrompt.NEEDS_PAIRING -> talkButton.drawWords(canvas, cx, h, r, context.getString(R.string.start_pairing), R.drawable.ic_lucide_watch, true, buttonColors)
                ConnectionPrompt.REPLACED -> talkButton.drawWords(canvas, cx, h, r, context.getString(R.string.reconnect), R.drawable.ic_lucide_refresh, true, buttonColors)
                ConnectionPrompt.NONE -> talkButton.drawWords(canvas, cx, h, r, context.getString(R.string.offline), null, false, buttonColors)
            }
        } else {
            talkButton.draw(canvas, cx, h, r, botStatus, isMediaMuted(), buttonColors)
        }

        // 7. Glowing outer bezel status ring during active voice states
        if (botStatus == BotStatus.LISTENING || botStatus == BotStatus.THINKING || botStatus == BotStatus.SPEAKING) {
            ringPaint.color = when (botStatus) {
                BotStatus.LISTENING -> Color.rgb(56, 189, 248)
                BotStatus.THINKING -> Color.rgb(167, 139, 250)
                else -> Color.rgb(244, 114, 182)
            }
            ringPaint.strokeWidth = r * 0.032f
            val inset = ringPaint.strokeWidth * 0.5f + 2f
            rect.set(inset, inset, w - inset, h - inset)
            canvas.drawOval(rect, ringPaint)
        }
    }

    private companion object {
        // In parts of the height. The button begins at 0.805, the mark for a muted watch on it at 0.780.
        const val SUBTITLE_TOP = 0.54f
        const val SUBTITLE_BOTTOM = 0.78f
        const val SUBTITLE_LARGEST = 1.3f // times the usual size
        const val SUBTITLE_SMALLEST = 0.074f // in parts of half the width, like the other sizes
    }
}
