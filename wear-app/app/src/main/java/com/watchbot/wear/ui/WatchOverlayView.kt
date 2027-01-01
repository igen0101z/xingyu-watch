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
import java.util.TimeZone
import kotlin.math.min

/**
 * What lies over the character on the main screen:
 * - Top stays 100% uncluttered: curved 10-o'clock date, 2-o'clock battery, hairline accent arc, clean clock
 * - Bottom: one round button to talk, see `TalkButton`
 * - Above it what she says, or a message in a box, see `ScreenText`. The ring while it listens, thinks or speaks is `StatusRing`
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
    var onStatus: (BotStatus) -> Unit = {}
    private var engineLabel: String = "oMLX"
    private var profileBadge: String = "🌸"
    private var themeColor: Int = Color.parseColor(WatchConsoleTheme.DEFAULT_THEME)
    var buttonColors = WatchConsoleTheme.paletteFor(WatchConsoleTheme.DEFAULT_THEME)
        private set
    private val talkButton = TalkButton(context)
    private var batteryPercent: Int = 100
    private val words = ScreenText()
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
            timeFmt.timeZone = TimeZone.getDefault() // the app can stay open on a journey
            dateFmt.timeZone = timeFmt.timeZone
            words.removeOld(nowMs)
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
            words.screenOn(System.currentTimeMillis())
            handler.post(clockTicker)
        } else {
            words.screenOff(System.currentTimeMillis())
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

    private val messagePaint = TextPaint(Paint.ANTI_ALIAS_FLAG).apply {
        typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
    }

    private val ringPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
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
        onStatus(status)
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
        badge: String,
        engine: String? = null,
        themeColorHex: String? = null,
    ) {
        if (badge.isNotBlank()) profileBadge = badge
        if (!themeColorHex.isNullOrBlank()) {
            themeColor = try {
                Color.parseColor(themeColorHex.trim())
            } catch (_: Throwable) {
                Color.parseColor(WatchConsoleTheme.DEFAULT_THEME)
            }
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
        words.say(sentence)
        invalidate()
    }

    fun scheduleSubtitleFadeAfterAudio(delayMs: Long = 3200L) {
        words.fadeSubtitle(delayMs, System.currentTimeMillis())
    }

    /** What she says and the message. */
    fun clearWords() {
        words.clear()
        invalidate()
    }

    fun updateSubtitle(text: String, append: Boolean, final: Boolean) {
        words.write(text, append, final, System.currentTimeMillis())
        invalidate()
    }

    /** One line, or a small heading and a larger line below it. A name that somebody made up can be long: it gets smaller, then it is cut (C-74). */
    private fun drawBadge(canvas: Canvas, w: Float, h: Float, cx: Float, r: Float) {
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
        fillPaint.color = WatchConsoleTheme.boxColor(buttonColors)
        canvas.drawRoundRect(rect, corner, corner, fillPaint)

        fun middle(y: Float) = y - (badgeTextPaint.ascent() + badgeTextPaint.descent()) * 0.5f
        badgeTextPaint.color = WatchConsoleTheme.boxText(buttonColors)
        canvas.drawText(line, cx, middle(top + tall * (if (two) 0.66f else 0.5f)), badgeTextPaint)
        if (!two) return
        badgeTextPaint.textSize = headSize
        badgeTextPaint.color = buttonColors.acc // light enough on the dark badge, however dark her colour is
        canvas.drawText(telemetryBadgeHeading, cx, middle(top + tall * 0.27f), badgeTextPaint)
    }

    /** Something the watch or the Gateway has to say, not the character. */
    fun showTransientMessage(msg: String, durationMs: Long = 3000L) {
        words.show(msg, durationMs, System.currentTimeMillis())
        invalidate()
    }

    /** How something ended. With the screen off it waits until somebody can read it. */
    fun showResult(msg: String) {
        words.show(msg, 4500L, System.currentTimeMillis(), waits = true)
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

    /** Words between the face and the button: long ones get smaller, and what still does not fit ends with "…". [usual] is the size, in parts of [r]. */
    private fun fit(text: String, paint: TextPaint, width: Int, room: Float, r: Float, usual: Float, breaks: Int): StaticLayout {
        fun builder() = StaticLayout.Builder.obtain(text, 0, text.length, paint, width)
            .setAlignment(Layout.Alignment.ALIGN_CENTER).setBreakStrategy(breaks)
        var size = usual * resources.configuration.fontScale.coerceIn(1f, SUBTITLE_LARGEST) // the text size that is set on the watch
        while (true) {
            paint.textSize = r * size
            val whole = builder().build()
            if (whole.height <= room) return whole
            if (size <= SUBTITLE_SMALLEST) {
                val lines = (0 until whole.lineCount).count { whole.getLineBottom(it) <= room }.coerceAtLeast(1)
                return builder().setMaxLines(lines).setEllipsize(TextUtils.TruncateAt.END).build()
            }
            size = (size - 0.005f).coerceAtLeast(SUBTITLE_SMALLEST)
        }
    }

    private fun drawSubtitle(canvas: Canvas, w: Float, h: Float, r: Float, text: String) {
        scrimPaint.shader = LinearGradient(
            0f, h * 0.58f, 0f, h,
            intArrayOf(Color.TRANSPARENT, Color.argb(192, 0, 0, 0)),
            null,
            Shader.TileMode.CLAMP,
        )
        canvas.drawRect(0f, h * 0.58f, w, h, scrimPaint)
        scrimPaint.shader = null

        val width = (w * 0.78f).toInt().coerceAtLeast(80)
        val usual = when {
            text.length > 30 -> 0.088f
            text.length > 18 -> 0.098f
            else -> 0.110f
        }
        val layout = fit(text, subtitlePaint, width, h * (SUBTITLE_BOTTOM - SUBTITLE_TOP), r, usual, Layout.BREAK_STRATEGY_SIMPLE)
        canvas.save()
        canvas.translate((w - width) * 0.5f, h * SUBTITLE_BOTTOM - layout.height)
        layout.draw(canvas)
        canvas.restore()
    }

    /** In a box as wide as its longest line, so that nobody takes it for something she says. */
    private fun drawMessage(canvas: Canvas, w: Float, h: Float, cx: Float, r: Float, text: String) {
        val width = (w * 0.74f).toInt().coerceAtLeast(80)
        val above = r * 0.032f
        val usual = when {
            text.length > 30 -> 0.088f
            text.length > 18 -> 0.094f
            else -> 0.100f
        }
        messagePaint.color = WatchConsoleTheme.boxText(buttonColors)
        val layout = fit(text, messagePaint, width, h * (MESSAGE_BOTTOM - SUBTITLE_TOP) - above * 2f, r, usual, Layout.BREAK_STRATEGY_BALANCED)
        val half = (0 until layout.lineCount).maxOf { layout.getLineWidth(it) } * 0.5f + r * 0.08f
        val top = h * MESSAGE_BOTTOM - layout.height - above * 2f
        rect.set(cx - half, top, cx + half, h * MESSAGE_BOTTOM)
        val corner = min(rect.height() * 0.5f, r * 0.1f)
        fillPaint.color = WatchConsoleTheme.boxColor(buttonColors)
        canvas.drawRoundRect(rect, corner, corner, fillPaint)

        canvas.save()
        canvas.translate(cx - width * 0.5f, top + above)
        layout.draw(canvas)
        canvas.restore()
    }

    override fun onDraw(canvas: Canvas) {
        val w = width.toFloat()
        val h = height.toFloat()
        if (w <= 0f || h <= 0f) return
        val cx = w * 0.5f
        val cy = h * 0.5f
        val r = min(w, h) * 0.5f

        val themeAccent = WatchConsoleTheme.lighter(themeColor, 0.34f)

        // 1. Light & tight top scrim so character's beret, bangs, and cat ears shine unobstructed
        scrimPaint.shader = LinearGradient(
            0f, 0f, 0f, h * 0.24f,
            intArrayOf(Color.argb(150, 4, 7, 15), Color.TRANSPARENT),
            null,
            Shader.TileMode.CLAMP,
        )
        canvas.drawRect(0f, 0f, w, h * 0.24f, scrimPaint)
        scrimPaint.shader = null

        // 2. Delicate top-center hairline theme arc (hidden while `StatusRing` is there)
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

        val batteryColor = WatchConsoleTheme.batteryColor(batteryPercent, WatchConsoleTheme.lighter(themeColor, 0.8f))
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
        if (telemetryBadge.isNotBlank()) drawBadge(canvas, w, h, cx, r)

        // 5. A message, or what she says
        val message = when {
            words.message.isNotBlank() -> words.message
            words.subtitle.isNotBlank() || botStatus != BotStatus.OFFLINE -> ""
            connectionPrompt == ConnectionPrompt.NEEDS_PAIRING -> context.getString(R.string.not_connected_yet)
            connectionPrompt == ConnectionPrompt.REPLACED -> context.getString(R.string.replaced_by_another)
            else -> ""
        }
        if (message.isNotBlank()) {
            drawMessage(canvas, w, h, cx, r, message)
        } else if (words.subtitle.isNotBlank()) {
            drawSubtitle(canvas, w, h, r, words.subtitle)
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
    }

    private companion object {
        // In parts of the height. The button begins at 0.805, the mark for a muted watch on it at 0.780.
        const val SUBTITLE_TOP = 0.54f
        const val SUBTITLE_BOTTOM = 0.78f
        const val MESSAGE_BOTTOM = 0.76f
        const val SUBTITLE_LARGEST = 1.3f // times the usual size
        const val SUBTITLE_SMALLEST = 0.074f // in parts of half the width, like the other sizes
    }
}
