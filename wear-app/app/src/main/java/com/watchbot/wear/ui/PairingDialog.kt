package com.watchbot.wear.ui

import android.app.Dialog
import android.content.Context
import android.content.res.ColorStateList
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.RadialGradient
import android.graphics.Shader
import android.graphics.Typeface
import android.graphics.drawable.ColorDrawable
import android.graphics.drawable.GradientDrawable
import android.graphics.drawable.RippleDrawable
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.text.InputType
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.view.animation.DecelerateInterpolator
import android.view.inputmethod.EditorInfo
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import com.watchbot.wear.R
import com.watchbot.wear.net.GatewayClient
import com.watchbot.wear.net.PairingException
import com.watchbot.wear.net.PairingPollResult
import com.watchbot.wear.net.WatchDeviceInfo
import com.watchbot.wear.net.WatchPairingClient
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.math.min

/**
 * Full-screen circular Wear OS pairing dialog (C-17):
 * Step 1: Enter Gateway IP / domain -> request 6-digit pairing code.
 * Step 2: Show big spaced 6-digit code (`123 456`) + countdown while polling every 3s.
 * Keeps screen on while active and stops all network polling immediately on dismiss.
 */
object PairingDialog {

    fun show(
        context: Context,
        initialHost: String,
        deviceInfo: WatchDeviceInfo,
        onPaired: (enteredWsUrl: String, accessToken: String, remoteUrl: String) -> Unit,
        onDismiss: () -> Unit = {},
    ): Dialog {
        val dm = context.resources.displayMetrics
        val density = dm.density
        val screenW = dm.widthPixels.coerceAtLeast(320)
        val screenH = dm.heightPixels.coerceAtLeast(320)
        fun dp(v: Float): Int = (v * density + 0.5f).toInt()
        fun dpF(v: Float): Float = v * density

        // Small watches (192 dp round, 180 dp square) have less room: without this the close button falls off the screen
        val small = min(screenW, screenH) / density < 210f
        fun pick(normal: Float, onSmall: Float): Float = if (small) onSmall else normal

        val client = WatchPairingClient()
        val executor = Executors.newSingleThreadExecutor()
        val mainHandler = Handler(Looper.getMainLooper())
        val cancelled = AtomicBoolean(false)

        var activeHttpBase = ""
        var activeWsUrl = ""
        var activePollToken = ""
        var pollIntervalMs = 3000L
        var deadlineUptimeMs = 0L

        val dialog = Dialog(context, android.R.style.Theme_Black_NoTitleBar_Fullscreen)
        dialog.setCancelable(true)
        dialog.setCanceledOnTouchOutside(false)

        val backdrop = object : FrameLayout(context) {
            private val bgPaint = Paint(Paint.ANTI_ALIAS_FLAG)
            private val rimPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
                style = Paint.Style.STROKE
                strokeWidth = dpF(1.2f)
                color = Color.argb(45, 147, 197, 253)
            }
            private var lastW = 0
            private var lastH = 0

            override fun onDraw(canvas: Canvas) {
                if (width != lastW || height != lastH) {
                    lastW = width
                    lastH = height
                    val r = min(width, height) * 0.68f
                    bgPaint.shader = RadialGradient(
                        width * 0.5f,
                        height * 0.35f,
                        r.coerceAtLeast(1f),
                        intArrayOf(Color.argb(72, 59, 130, 246), Color.rgb(10, 14, 24), Color.rgb(0, 0, 0)),
                        floatArrayOf(0f, 0.54f, 1f),
                        Shader.TileMode.CLAMP,
                    )
                }
                canvas.drawRect(0f, 0f, width.toFloat(), height.toFloat(), bgPaint)
                canvas.drawCircle(width * 0.5f, height * 0.5f, min(width, height) * 0.5f - dpF(1.5f), rimPaint)
                super.onDraw(canvas)
            }
        }.apply {
            setWillNotDraw(false)
        }

        fun pillBg(fillColors: IntArray, strokeColor: Int, radiusDp: Float = 999f): RippleDrawable {
            val shape = GradientDrawable(GradientDrawable.Orientation.TL_BR, fillColors).apply {
                cornerRadius = dpF(radiusDp)
                setStroke(dp(1.1f), strokeColor)
            }
            val mask = GradientDrawable().apply {
                setColor(Color.WHITE)
                cornerRadius = dpF(radiusDp)
            }
            return RippleDrawable(ColorStateList.valueOf(Color.argb(64, 255, 255, 255)), shape, mask)
        }

        val sidePad = (screenW * 0.11f).toInt().coerceAtLeast(dp(18f))
        val content = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            val topPad = if (small) (screenH * 0.10f).toInt() else (screenH * 0.13f).toInt().coerceAtLeast(dp(24f))
            val bottomPad = if (small) dp(12f) else (screenH * 0.18f).toInt().coerceAtLeast(dp(34f))
            setPadding(sidePad, topPad, sidePad, bottomPad)
        }

        val titleView = TextView(context).apply {
            text = context.getString(R.string.connect_watch)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, pick(14.5f, 13f))
            setTextColor(Color.WHITE)
            typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
            gravity = Gravity.CENTER
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = dp(pick(6f, 3f)) }
        }
        content.addView(titleView)

        // -------- Step 1: Enter Gateway IP / domain --------
        val inputStep = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            )
        }

        inputStep.addView(
            TextView(context).apply {
                text = context.getString(R.string.pairing_how)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, pick(10.5f, 10f))
                setTextColor(Color.argb(200, 203, 213, 225))
                gravity = Gravity.CENTER
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                ).apply { bottomMargin = dp(pick(8f, 5f)) }
            }
        )

        val hostEdit = EditText(context).apply {
            setText(initialHost)
            hint = "192.168.1.100"
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
            setTextColor(Color.WHITE)
            setHintTextColor(Color.argb(120, 148, 163, 184))
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            imeOptions = EditorInfo.IME_ACTION_DONE
            isSingleLine = true
            gravity = Gravity.CENTER
            background = GradientDrawable().apply {
                setColor(Color.rgb(12, 18, 32))
                cornerRadius = dpF(14f)
                setStroke(dp(1f), Color.argb(110, 148, 163, 184))
            }
            setPadding(dp(10f), dp(pick(8f, 6f)), dp(10f), dp(pick(8f, 6f)))
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = dp(pick(8f, 6f)) }
        }
        inputStep.addView(hostEdit)

        val errorView = TextView(context).apply {
            visibility = View.GONE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 10f)
            setTextColor(Color.rgb(252, 165, 165))
            gravity = Gravity.CENTER
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = dp(8f) }
        }
        inputStep.addView(errorView)

        val requestBtn = TextView(context).apply {
            text = context.getString(R.string.get_code)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            setTextColor(Color.WHITE)
            typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
            gravity = Gravity.CENTER
            background = pillBg(
                intArrayOf(Color.rgb(37, 99, 235), Color.rgb(59, 130, 246)),
                Color.rgb(147, 197, 253),
            )
            setPadding(dp(14f), dp(pick(9f, 7f)), dp(14f), dp(pick(9f, 7f)))
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply {
                // This low on a small round screen the full width would touch the edge
                marginStart = dp(pick(0f, 12f))
                marginEnd = marginStart
            }
        }
        inputStep.addView(requestBtn)
        content.addView(inputStep)

        // -------- Step 2: Big 6-digit code & countdown --------
        val codeStep = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            visibility = View.GONE
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            )
        }

        val codePromptView = TextView(context).apply {
            text = context.getString(R.string.enter_code_in_console)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, pick(10.5f, 10f))
            setTextColor(Color.argb(205, 203, 213, 225))
            gravity = Gravity.CENTER
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = dp(8f) }
        }
        codeStep.addView(codePromptView)

        val bigCodeView = TextView(context).apply {
            text = "000 000"
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 30f)
            setTextColor(Color.WHITE)
            typeface = Typeface.create(Typeface.MONOSPACE, Typeface.BOLD)
            letterSpacing = 0.08f
            gravity = Gravity.CENTER
            isSingleLine = true
            background = GradientDrawable().apply {
                setColor(Color.argb(205, 16, 26, 48))
                cornerRadius = dpF(18f)
                setStroke(dp(1.2f), Color.argb(165, 125, 211, 252))
            }
            setPadding(dp(12f), dp(pick(10f, 7f)), dp(12f), dp(pick(10f, 7f)))
            // The six digits stay on one line on any screen and with any font size set on the watch
            val room = screenW - 2f * sidePad - paddingLeft - paddingRight
            val wanted = paint.measureText("000 000")
            if (wanted > room) setTextSize(TypedValue.COMPLEX_UNIT_PX, textSize * room / wanted * 0.98f)
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = dp(pick(8f, 5f)) }
        }
        codeStep.addView(bigCodeView)

        val countdownView = TextView(context).apply {
            text = ""
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
            setTextColor(Color.rgb(147, 197, 253))
            typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
            gravity = Gravity.CENTER
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = dp(pick(8f, 0f)) }
        }
        codeStep.addView(countdownView)

        val retryBtn = TextView(context).apply {
            text = context.getString(R.string.get_code_again)
            visibility = View.GONE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
            setTextColor(Color.WHITE)
            typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
            gravity = Gravity.CENTER
            background = pillBg(
                intArrayOf(Color.rgb(37, 99, 235), Color.rgb(59, 130, 246)),
                Color.rgb(147, 197, 253),
            )
            setPadding(dp(14f), dp(8f), dp(14f), dp(8f))
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            )
        }
        codeStep.addView(retryBtn)
        content.addView(codeStep)

        // -------- Close button --------
        val closeBtn = TextView(context).apply {
            text = "✕"
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
            setTextColor(Color.WHITE)
            gravity = Gravity.CENTER
            background = pillBg(
                intArrayOf(Color.argb(190, 42, 52, 74), Color.argb(190, 42, 52, 74)),
                Color.argb(85, 203, 213, 225),
            )
            val sz = dp(pick(40f, 32f))
            layoutParams = LinearLayout.LayoutParams(sz, sz).apply {
                topMargin = dp(pick(12f, 6f))
                gravity = Gravity.CENTER_HORIZONTAL
            }
            setOnClickListener { dialog.dismiss() }
        }
        content.addView(closeBtn)

        val scrollView = ScrollView(context).apply {
            isVerticalScrollBarEnabled = false
            addView(
                content,
                FrameLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                ),
            )
        }
        backdrop.addView(
            scrollView,
            FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT,
            ),
        )

        lateinit var countdownTicker: Runnable
        lateinit var pollRunnable: Runnable

        fun stopPolling() {
            mainHandler.removeCallbacks(countdownTicker)
            mainHandler.removeCallbacks(pollRunnable)
        }

        fun showExpiredState() {
            stopPolling()
            codePromptView.visibility = View.GONE
            bigCodeView.visibility = View.GONE // no longer valid, and the button below needs the room
            countdownView.text = context.getString(R.string.pairing_expired)
            countdownView.setTextColor(Color.rgb(252, 165, 165))
            retryBtn.visibility = View.VISIBLE
        }

        countdownTicker = object : Runnable {
            override fun run() {
                if (cancelled.get()) return
                val remSec = ((deadlineUptimeMs - SystemClock.uptimeMillis()) / 1000L).coerceAtLeast(0L)
                if (remSec <= 0L) {
                    showExpiredState()
                    return
                }
                val m = remSec / 60L
                val s = remSec % 60L
                countdownView.text = context.getString(R.string.pairing_time_left, m, s)
                mainHandler.postDelayed(this, 1000L)
            }
        }

        pollRunnable = Runnable {
            if (cancelled.get() || activePollToken.isEmpty() || activeHttpBase.isEmpty()) return@Runnable
            if (backdrop.windowVisibility != View.VISIBLE) {
                // The app is in the background: ask again once this screen can be seen
                mainHandler.postDelayed(pollRunnable, pollIntervalMs)
                return@Runnable
            }
            val httpBase = activeHttpBase
            val pollTok = activePollToken
            val wsUrl = activeWsUrl
            executor.execute {
                if (cancelled.get()) return@execute
                val result = try {
                    client.pollStatus(httpBase, pollTok)
                } catch (_: Throwable) {
                    PairingPollResult.Waiting(expiresInSec = 0)
                }
                mainHandler.post {
                    if (cancelled.get()) return@post
                    when (result) {
                        is PairingPollResult.Approved -> {
                            stopPolling()
                            if (result.accessToken.isNotBlank()) {
                                cancelled.set(true)
                                onPaired(wsUrl, result.accessToken, result.remoteUrl)
                                dialog.dismiss()
                            } else {
                                showExpiredState()
                            }
                        }
                        is PairingPollResult.Expired -> {
                            showExpiredState()
                        }
                        is PairingPollResult.Waiting -> {
                            if (result.expiresInSec > 0) {
                                deadlineUptimeMs = SystemClock.uptimeMillis() + result.expiresInSec * 1000L
                            }
                            if (SystemClock.uptimeMillis() < deadlineUptimeMs) {
                                mainHandler.postDelayed(pollRunnable, pollIntervalMs)
                            } else {
                                showExpiredState()
                            }
                        }
                    }
                }
            }
        }

        fun startRequest() {
            val rawHost = hostEdit.text.toString().trim()
            val wsUrl = GatewayClient.normalizeWsUrl(rawHost)
            val httpBase = GatewayClient.pairingHttpBaseUrl(rawHost)
            if (wsUrl.isEmpty() || httpBase == null) {
                errorView.text = context.getString(R.string.enter_valid_address)
                errorView.visibility = View.VISIBLE
                return
            }
            errorView.visibility = View.GONE
            requestBtn.isEnabled = false
            requestBtn.text = context.getString(R.string.connecting)
            executor.execute {
                try {
                    val resp = client.requestCode(httpBase, deviceInfo)
                    mainHandler.post {
                        if (cancelled.get()) return@post
                        activeHttpBase = httpBase
                        activeWsUrl = wsUrl
                        activePollToken = resp.pollToken
                        pollIntervalMs = resp.intervalSec * 1000L
                        deadlineUptimeMs = SystemClock.uptimeMillis() + resp.expiresInSec * 1000L

                        inputStep.visibility = View.GONE
                        codeStep.visibility = View.VISIBLE
                        retryBtn.visibility = View.GONE
                        countdownView.setTextColor(Color.rgb(147, 197, 253))
                        codePromptView.visibility = View.VISIBLE
                        bigCodeView.visibility = View.VISIBLE
                        bigCodeView.text = WatchPairingClient.formatSpacedCode(resp.code)

                        stopPolling()
                        mainHandler.post(countdownTicker)
                        mainHandler.postDelayed(pollRunnable, pollIntervalMs)
                    }
                } catch (t: Throwable) {
                    mainHandler.post {
                        if (cancelled.get()) return@post
                        requestBtn.isEnabled = true
                        requestBtn.text = context.getString(R.string.get_code)
                        // Messages of the network library are technical and in English
                        errorView.text = (t as? PairingException)?.let { context.getString(it.words, it.httpCode) }
                            ?: context.getString(R.string.cannot_reach_address)
                        errorView.visibility = View.VISIBLE
                    }
                }
            }
        }

        requestBtn.setOnClickListener { startRequest() }
        hostEdit.setOnEditorActionListener { _, actionId, _ ->
            if (actionId == EditorInfo.IME_ACTION_DONE) {
                startRequest()
                true
            } else {
                false
            }
        }
        retryBtn.setOnClickListener {
            stopPolling()
            codeStep.visibility = View.GONE
            inputStep.visibility = View.VISIBLE
            requestBtn.isEnabled = true
            requestBtn.text = context.getString(R.string.get_code)
            errorView.visibility = View.GONE
        }

        dialog.setOnDismissListener {
            cancelled.set(true)
            stopPolling()
            executor.shutdownNow()
            onDismiss()
        }

        dialog.setContentView(backdrop)
        dialog.window?.apply {
            setLayout(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT)
            setBackgroundDrawable(ColorDrawable(Color.TRANSPARENT))
            addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
            setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_STATE_HIDDEN or WindowManager.LayoutParams.SOFT_INPUT_ADJUST_PAN)
        }

        backdrop.alpha = 0f
        backdrop.scaleX = 0.94f
        backdrop.scaleY = 0.94f
        dialog.show()
        backdrop.animate()
            .alpha(1f)
            .scaleX(1f)
            .scaleY(1f)
            .setDuration(180L)
            .setInterpolator(DecelerateInterpolator())
            .start()
        return dialog
    }
}
