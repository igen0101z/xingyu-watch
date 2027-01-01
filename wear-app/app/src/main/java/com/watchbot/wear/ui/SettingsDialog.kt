package com.watchbot.wear.ui

import android.app.Activity
import android.app.Dialog
import android.content.Context
import android.content.res.ColorStateList
import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.Path
import android.graphics.RectF
import android.graphics.Typeface
import android.graphics.drawable.ColorDrawable
import android.graphics.drawable.Drawable
import android.graphics.drawable.GradientDrawable
import android.graphics.drawable.RippleDrawable
import android.media.AudioManager
import android.os.Build
import android.os.SystemClock
import android.text.Editable
import android.text.InputType
import android.text.TextUtils
import android.text.TextWatcher
import android.util.TypedValue
import android.view.Gravity
import android.view.HapticFeedbackConstants
import android.view.InputDevice
import android.view.MotionEvent
import android.view.View
import android.view.ViewConfiguration
import android.view.ViewGroup
import android.view.WindowInsets
import android.view.WindowManager
import android.view.animation.AccelerateInterpolator
import android.view.animation.DecelerateInterpolator
import android.view.inputmethod.InputMethodManager
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.window.OnBackInvokedCallback
import android.window.OnBackInvokedDispatcher
import androidx.core.content.ContextCompat
import com.watchbot.wear.R
import com.watchbot.wear.avatar.FaceCacheManager
import com.watchbot.wear.net.WatchProfileItem
import com.watchbot.wear.sensor.TelemetrySnapshot
import java.text.NumberFormat
import java.util.Locale
import kotlin.math.abs
import kotlin.math.max
import kotlin.math.min
import kotlin.math.roundToInt

/**
 * Redesigned Wear OS settings dialog (A-M9):
 * - Page 1 (Main): current partner, volume slider + mute, language, speak mode (點一下｜按住),
 *   2-tap clear conversation, connection status, compact telemetry row.
 * - Page 2 (切換角色): vertical scrollable partner list with cached `face.webp` avatars and active check.
 * - Page 3 (語言): the languages a character can speak, in `SPOKEN_LANGUAGES`.
 * - Page 4 (連線): connection status, re-pair, speak test, LAN/WAN URL editor, WAN-only switch.
 *
 * Matches the new web console's dark palette (`base.css`), OKLCH character accent (`look.js`),
 * and Lucide vector icons (`icons.js`) with zero emojis. Preserves rotary scrolling, curved rim
 * scaling on round screens, and swipe-right / back navigation.
 */
object SettingsDialog {

    private enum class Page { MAIN, PARTNERS, LANGUAGE, CONNECTION }

    private const val OPEN_MS = 200L
    private const val CLOSE_MS = 150L

    /** Asked again every second: the watch often connects just after the settings were opened. */
    data class ConnectionNow(val connected: Boolean = false, val viaRemote: Boolean = false)

    fun show(
        context: Context,
        currentUrl: String,
        currentRemoteUrl: String = "",
        hasAccessToken: Boolean = false,
        forceRemote: Boolean = false,
        connectionProvider: () -> ConnectionNow = { ConnectionNow() },
        currentProfileId: String,
        profiles: List<WatchProfileItem> = emptyList(),
        currentEngine: String,
        languageProvider: () -> String = { "zh" }, // asked again every second as well: it can be changed on the web
        pushToTalk: Boolean,
        telemetryProvider: () -> TelemetrySnapshot = { TelemetrySnapshot() },
        hasSensorPermission: Boolean = true,
        affectionTitle: String = "",
        faceCacheManager: FaceCacheManager? = null,
        activeGatewayWsUrl: String = "",
        onRefreshTelemetry: () -> Unit = {},
        onSelectProfile: (String) -> Unit,
        onSaveConnection: (lanUrl: String, remoteUrl: String, forceRemote: Boolean) -> Boolean,
        onOpenPairing: () -> Unit = {},
        onToggleLanguage: (String) -> Unit,
        onTogglePtt: (Boolean) -> Unit,
        onSendTestPrompt: (String) -> Unit,
        onResetConversation: () -> Unit,
        onFade: (Float) -> Unit = {},
        onDismiss: () -> Unit = {},
    ) {
        val dm = context.resources.displayMetrics
        val density = dm.density
        val screenW = dm.widthPixels.coerceAtLeast(320)
        val screenH = dm.heightPixels.coerceAtLeast(320)
        val isRound = context.resources.configuration.isScreenRound
        val minDp = min(screenW, screenH) / density
        val compact = minDp < 205f

        fun dp(v: Float): Int = (v * density + 0.5f).toInt()
        fun dpF(v: Float): Float = v * density

        val activeItem = profiles.firstOrNull { it.id == currentProfileId } ?: profiles.firstOrNull()  // null: nobody is there
        val palette = WatchConsoleTheme.paletteFor(activeItem?.themeColor ?: WatchConsoleTheme.DEFAULT_THEME)

        // The system can close a dialog in several ways (a key, a gesture, a callback), and that differs between versions of
        // Wear OS and between watches. All of them end in `goBack` and mean the same: one page back. Only `close` closes.
        var closing = false
        lateinit var goBack: () -> Unit
        val dialog = object : Dialog(context, android.R.style.Theme_Black_NoTitleBar_Fullscreen) {
            @Deprecated("Deprecated in Java")
            override fun onBackPressed() = goBack()

            override fun dismiss() = if (closing || !isShowing) super.dismiss() else goBack()
        }
        dialog.setCancelable(true)
        dialog.setCanceledOnTouchOutside(false)

        var currentPage = Page.MAIN
        var sliderDragging = false
        var resetArmed = false
        var resetDisarmRunnable: Runnable? = null

        val touchSlop = ViewConfiguration.get(context).scaledTouchSlop
        var swipeStartX = 0f
        var swipeStartY = 0f
        var swipeTracking = false
        var swipeStartedInEdit = false

        lateinit var showPage: (Page, Boolean) -> Unit
        lateinit var scrollView: CurvedScrollView
        lateinit var pageContainer: LinearLayout
        var pageTickerView: View? = null
        var pageTicker: Runnable? = null

        fun isTouchInsideEditText(root: View, rawX: Float, rawY: Float): Boolean {
            fun check(v: View): Boolean {
                if (v.visibility != View.VISIBLE) return false
                if (v is EditText) {
                    val loc = IntArray(2)
                    v.getLocationOnScreen(loc)
                    if (rawX >= loc[0] && rawX <= loc[0] + v.width && rawY >= loc[1] && rawY <= loc[1] + v.height) {
                        return true
                    }
                }
                if (v is ViewGroup) {
                    for (i in 0 until v.childCount) {
                        if (check(v.getChildAt(i))) return true
                    }
                }
                return false
            }
            return check(root)
        }

        fun stopPageTicker() {
            pageTicker?.let { pageTickerView?.removeCallbacks(it) }
            pageTicker = null
            pageTickerView = null
        }

        fun everySecond(page: Page, view: View, refresh: () -> Unit) {
            val ticker = object : Runnable {
                override fun run() {
                    if (!dialog.isShowing || currentPage != page) return
                    refresh()
                    if (pageTicker === this) view.postDelayed(this, 1000L) // unless the page was drawn again
                }
            }
            pageTickerView = view
            pageTicker = ticker
            view.postDelayed(ticker, 1000L)
        }

        lateinit var root: FrameLayout

        fun close() {
            if (closing) return dialog.dismiss() // asked twice: at once
            closing = true
            scrollView.animate().scaleX(0.92f).scaleY(0.92f).setDuration(CLOSE_MS).setInterpolator(AccelerateInterpolator()).start()
            root.animate().alpha(0f).setDuration(CLOSE_MS).setInterpolator(AccelerateInterpolator())
                .withEndAction { dialog.dismiss() }.start()
        }

        var wentBackAt = 0L
        goBack = {
            val now = SystemClock.uptimeMillis()
            when {
                now - wentBackAt < 400L -> Unit // one press can arrive in more than one way
                else -> {
                    wentBackAt = now
                    when {
                        root.rootWindowInsets?.isVisible(WindowInsets.Type.ime()) == true -> // it covers this page
                            context.getSystemService(InputMethodManager::class.java)?.hideSoftInputFromWindow(root.windowToken, 0)
                        currentPage == Page.MAIN -> close()
                        else -> showPage(Page.MAIN, false)
                    }
                }
            }
        }

        // Pure AMOLED black root with right-swipe back navigation
        root = object : FrameLayout(context) {
            override fun onInterceptTouchEvent(ev: MotionEvent): Boolean {
                if (closing) return true
                if (sliderDragging) {
                    swipeTracking = false
                    return false
                }
                when (ev.actionMasked) {
                    MotionEvent.ACTION_DOWN -> {
                        swipeStartX = ev.x
                        swipeStartY = ev.y
                        swipeStartedInEdit = isTouchInsideEditText(this, ev.rawX, ev.rawY)
                        swipeTracking = !swipeStartedInEdit
                    }
                    MotionEvent.ACTION_MOVE -> {
                        if (swipeTracking && !sliderDragging) {
                            val dx = ev.x - swipeStartX
                            val dy = abs(ev.y - swipeStartY)
                            if (dx > touchSlop * 2.2f && dx > dy * 1.7f) {
                                return true
                            }
                            if (dy > touchSlop * 1.8f && dy > abs(dx)) {
                                swipeTracking = false
                            }
                        }
                    }
                    MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> {
                        swipeTracking = false
                    }
                }
                return super.onInterceptTouchEvent(ev)
            }

            override fun onTouchEvent(ev: MotionEvent): Boolean {
                if (closing) return true
                when (ev.actionMasked) {
                    MotionEvent.ACTION_MOVE -> {
                        val dx = (ev.x - swipeStartX).coerceAtLeast(0f)
                        scrollView.translationX = dx * 0.45f
                        scrollView.alpha = (1f - (dx / screenW.toFloat()) * 0.45f).coerceIn(0.45f, 1f)
                        return true
                    }
                    MotionEvent.ACTION_UP -> {
                        val dx = ev.x - swipeStartX
                        swipeTracking = false
                        if (dx > screenW * 0.24f) goBack()
                        // when it closes it fades out from where the finger left it
                        if (!closing) scrollView.animate().translationX(0f).alpha(1f).setDuration(140L).start()
                        return true
                    }
                    MotionEvent.ACTION_CANCEL -> {
                        swipeTracking = false
                        scrollView.animate().translationX(0f).alpha(1f).setDuration(140L).start()
                        return true
                    }
                }
                return super.onTouchEvent(ev)
            }
        }.apply {
            // The character shows through, dark enough for the titles. A watch that cannot blur her gets it darker.
            val blurs = Build.VERSION.SDK_INT >= Build.VERSION_CODES.S
            background = GradientDrawable().apply {
                gradientType = GradientDrawable.RADIAL_GRADIENT
                gradientRadius = max(screenW, screenH) * 0.56f
                setColors(
                    intArrayOf(Color.argb(if (blurs) 204 else 226, 8, 8, 12), Color.argb(if (blurs) 232 else 242, 8, 8, 12)),
                    floatArrayOf(0.28f, 1f),
                )
            }
        }

        // Curved Wear OS scroll container (rotary crown/bezel + rim scaling on round screens)
        scrollView = CurvedScrollView(context, isRound, dpF(56f))
        pageContainer = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            val sidePad = if (isRound) {
                (screenW * (if (compact) 0.095f else 0.098f)).toInt().coerceAtLeast(dp(16f))
            } else {
                dp(10f)
            }
            val topPad = if (isRound) {
                (screenH * (if (compact) 0.175f else 0.165f)).toInt().coerceAtLeast(dp(30f))
            } else {
                dp(12f)
            }
            val bottomPad = if (isRound) {
                (screenH * (if (compact) 0.30f else 0.28f)).toInt().coerceAtLeast(dp(50f))
            } else {
                dp(20f)
            }
            setPadding(sidePad, topPad, sidePad, bottomPad)
            clipChildren = false
            clipToPadding = false
        }
        scrollView.bindContent(pageContainer)
        scrollView.addView(
            pageContainer,
            FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ),
        )
        root.addView(
            scrollView,
            FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT,
            ),
        )

        // ---------- Shared visual builders ----------
        fun cardDrawable(fillColor: Int, radiusDp: Float = 18f, ripple: Boolean = true): Drawable {
            val shape = GradientDrawable().apply {
                setColor(fillColor)
                cornerRadius = dpF(radiusDp)
            }
            if (!ripple) return shape
            val mask = GradientDrawable().apply {
                setColor(Color.WHITE)
                cornerRadius = dpF(radiusDp)
            }
            return RippleDrawable(
                ColorStateList.valueOf(Color.argb(46, 255, 255, 255)),
                shape,
                mask,
            )
        }

        fun makeIcon(resId: Int, sizeDp: Float, tintColor: Int): ImageView {
            val d = ContextCompat.getDrawable(context, resId)?.mutate()
            d?.setTint(tintColor)
            return ImageView(context).apply {
                setImageDrawable(d)
                scaleType = ImageView.ScaleType.FIT_CENTER
                layoutParams = LinearLayout.LayoutParams(dp(sizeDp), dp(sizeDp))
            }
        }

        fun dotDrawable(connected: Boolean): Drawable = GradientDrawable().apply {
            shape = GradientDrawable.OVAL
            setColor(if (connected) WatchConsoleTheme.OK else WatchConsoleTheme.SURFACE_OFF)
        }

        fun makeStatusDot(sizeDp: Float = 8f): View = View(context).apply {
            layoutParams = LinearLayout.LayoutParams(dp(sizeDp), dp(sizeDp))
        }

        fun makeBackHeader(title: String): LinearLayout = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER
            minimumHeight = dp(42f)
            setPadding(dp(8f), dp(4f), dp(12f), dp(6f))
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = dp(4f) }
            addView(
                makeIcon(R.drawable.ic_lucide_back, 18f, palette.acc).apply {
                    (layoutParams as LinearLayout.LayoutParams).marginEnd = dp(4f)
                }
            )
            addView(
                TextView(context).apply {
                    text = title
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 15.5f)
                    setTextColor(WatchConsoleTheme.TEXT_PRIMARY)
                    typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
                    maxLines = 1
                    ellipsize = TextUtils.TruncateAt.END
                }
            )
            setOnClickListener {
                it.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
                goBack()
            }
        }

        fun makeAvatarBadge(item: WatchProfileItem, sizeDp: Float): AvatarCircleView {
            val charPalette = WatchConsoleTheme.paletteFor(item.themeColor)
            val view = AvatarCircleView(
                context = context,
                fallbackBgColor = charPalette.fill,
                fallbackLetter = WatchConsoleTheme.firstCharacterOf(item.name),
            ).apply {
                layoutParams = LinearLayout.LayoutParams(dp(sizeDp), dp(sizeDp))
            }
            val wsUrl = activeGatewayWsUrl.ifBlank {
                if (forceRemote && currentRemoteUrl.isNotBlank()) currentRemoteUrl else currentUrl
            }
            val cached = faceCacheManager?.loadFace(item.avatarId, wsUrl) { bmp ->
                if (dialog.isShowing && bmp != null) {
                    view.setAvatarBitmap(bmp)
                }
            }
            if (cached != null) {
                view.setAvatarBitmap(cached)
            }
            return view
        }

        /** A card with a title and two choices side by side. */
        fun makeSegmentCard(
            iconRes: Int,
            title: String,
            leftLabel: String,
            rightLabel: String,
            initialRightSelected: Boolean,
            onChanged: (Boolean) -> Unit,
        ): LinearLayout {
            var rightSelected = initialRightSelected
            val card = LinearLayout(context).apply {
                orientation = LinearLayout.VERTICAL
                background = cardDrawable(WatchConsoleTheme.SURFACE_FIELD, radiusDp = 18f, ripple = false)
                setPadding(dp(12f), dp(10f), dp(12f), dp(12f))
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                ).apply { topMargin = dp(7f) }
            }
            val head = LinearLayout(context).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                minimumHeight = dp(28f)
                setPadding(dp(4f), 0, 0, 0) // the icon stands below the one of the volume
            }
            head.addView(
                makeIcon(iconRes, 20f, WatchConsoleTheme.TEXT_PRIMARY).apply {
                    (layoutParams as LinearLayout.LayoutParams).marginEnd = dp(10f)
                }
            )
            head.addView(
                TextView(context).apply {
                    text = title
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
                    setTextColor(WatchConsoleTheme.TEXT_PRIMARY)
                    typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
                    maxLines = 1
                }
            )
            card.addView(head)

            val choices = LinearLayout(context).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                background = cardDrawable(WatchConsoleTheme.SURFACE_TRACK, radiusDp = 14f, ripple = false)
                setPadding(dp(3f), dp(3f), dp(3f), dp(3f))
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                ).apply { topMargin = dp(6f) }
            }

            fun buildSegment(label: String): TextView = TextView(context).apply {
                text = label
                setTextSize(TypedValue.COMPLEX_UNIT_SP, if (compact) 15f else 15.5f)
                gravity = Gravity.CENTER
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
                minimumHeight = dp(40f)
                setPadding(dp(6f), dp(6f), dp(6f), dp(6f))
                layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.MATCH_PARENT, 1f)
            }

            val leftBtn = buildSegment(leftLabel)
            val rightBtn = buildSegment(rightLabel)

            fun refresh() {
                fun styleBtn(btn: TextView, active: Boolean) {
                    btn.background = if (active) {
                        cardDrawable(palette.sel, radiusDp = 11f, ripple = true)
                    } else {
                        cardDrawable(Color.TRANSPARENT, radiusDp = 11f, ripple = true)
                    }
                    btn.setTextColor(if (active) palette.onSel else WatchConsoleTheme.TEXT_SUB)
                    btn.typeface = Typeface.create("sans-serif-medium", if (active) Typeface.BOLD else Typeface.NORMAL)
                }
                styleBtn(leftBtn, !rightSelected)
                styleBtn(rightBtn, rightSelected)
            }

            leftBtn.setOnClickListener {
                if (rightSelected) {
                    rightSelected = false
                    it.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
                    refresh()
                    onChanged(false)
                }
            }
            rightBtn.setOnClickListener {
                if (!rightSelected) {
                    rightSelected = true
                    it.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
                    refresh()
                    onChanged(true)
                }
            }

            refresh()
            choices.addView(leftBtn)
            choices.addView(rightBtn)
            card.addView(choices)
            return card
        }

        // State kept across subpage navigation within the same dialog session
        var pttEnabled = pushToTalk
        var draftLanUrl = currentUrl
        var draftRemoteUrl = currentRemoteUrl
        var draftForceRemote = forceRemote

        // ---------- Page 1: Main ----------
        fun populateMainPage() {
            // 1. Current partner card -> opens "切換角色"
            val partnerCard = LinearLayout(context).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                minimumHeight = dp(56f)
                background = cardDrawable(WatchConsoleTheme.SURFACE_FIELD, radiusDp = 18f)
                setPadding(dp(11f), dp(9f), dp(10f), dp(9f))
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                )
                if (activeItem != null) {
                    setOnClickListener {
                        it.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
                        showPage(Page.PARTNERS, true)
                    }
                }
            }
            if (activeItem != null) {
                partnerCard.addView(
                    makeAvatarBadge(activeItem, 36f).apply {
                        (layoutParams as LinearLayout.LayoutParams).marginEnd = dp(10f)
                    }
                )
            }
            val partnerTextCol = LinearLayout(context).apply {
                orientation = LinearLayout.VERTICAL
                layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
            }
            partnerTextCol.addView(
                TextView(context).apply {
                    text = activeItem?.name ?: context.getString(R.string.no_character)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
                    setTextColor(WatchConsoleTheme.TEXT_PRIMARY)
                    typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
                    maxLines = 1
                    ellipsize = TextUtils.TruncateAt.END
                }
            )
            if (affectionTitle.isNotBlank()) {
                partnerTextCol.addView(
                    TextView(context).apply {
                        text = affectionTitle
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
                        setTextColor(WatchConsoleTheme.TEXT_SUB)
                        maxLines = 1
                        ellipsize = TextUtils.TruncateAt.END
                        layoutParams = LinearLayout.LayoutParams(
                            ViewGroup.LayoutParams.MATCH_PARENT,
                            ViewGroup.LayoutParams.WRAP_CONTENT,
                        ).apply { topMargin = dp(1f) }
                    }
                )
            }
            partnerCard.addView(partnerTextCol)
            if (activeItem != null) {
                partnerCard.addView(
                    makeIcon(R.drawable.ic_lucide_next, 18f, WatchConsoleTheme.TEXT_SUB).apply {
                        (layoutParams as LinearLayout.LayoutParams).marginStart = dp(4f)
                    }
                )
            }
            pageContainer.addView(partnerCard)

            // 2. Volume card: icon (tap mute/restore), percentage, thick draggable slider
            val audioManager = context.getSystemService(Context.AUDIO_SERVICE) as? AudioManager
            if (audioManager != null) {
                val prefs = context.getSharedPreferences("watchbot_prefs", Context.MODE_PRIVATE)
                val minVol = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
                    audioManager.getStreamMinVolume(AudioManager.STREAM_MUSIC)
                } else {
                    0
                }
                val maxVol = audioManager.getStreamMaxVolume(AudioManager.STREAM_MUSIC).coerceAtLeast(minVol + 1)
                val volRange = (maxVol - minVol).coerceAtLeast(1)
                var currentVol = audioManager.getStreamVolume(AudioManager.STREAM_MUSIC).coerceIn(minVol, maxVol)
                val defaultRestoreVol = (minVol + (volRange * 0.6f).roundToInt()).coerceIn(minVol + 1, maxVol)
                var lastNonZeroVol = if (currentVol > minVol) {
                    currentVol
                } else {
                    prefs.getInt("last_non_zero_vol", defaultRestoreVol).coerceIn(minVol + 1, maxVol)
                }

                lateinit var volIconView: ImageView
                lateinit var volLabelView: TextView
                lateinit var volPctView: TextView
                lateinit var volSlider: View

                val volumeCard = LinearLayout(context).apply {
                    orientation = LinearLayout.VERTICAL
                    minimumHeight = dp(76f)
                    background = cardDrawable(WatchConsoleTheme.SURFACE_FIELD, radiusDp = 18f, ripple = false)
                    setPadding(dp(12f), dp(10f), dp(12f), dp(10f))
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT,
                    ).apply { topMargin = dp(7f) }
                }

                fun applyVolume(newVol: Int, hapticSource: View? = null) {
                    val clamped = newVol.coerceIn(minVol, maxVol)
                    if (clamped != currentVol) {
                        currentVol = clamped
                        try {
                            audioManager.setStreamVolume(AudioManager.STREAM_MUSIC, currentVol, 0)
                        } catch (_: Throwable) {}
                        if (currentVol > minVol) {
                            lastNonZeroVol = currentVol
                            prefs.edit().putInt("last_non_zero_vol", lastNonZeroVol).apply()
                        }
                        hapticSource?.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
                    }
                    val pct = (((currentVol - minVol).toFloat() / volRange.toFloat()) * 100f).roundToInt().coerceIn(0, 100)
                    val muted = currentVol <= minVol
                    val iconRes = when {
                        muted -> R.drawable.ic_lucide_volume_x
                        pct <= 45 -> R.drawable.ic_lucide_volume_1
                        else -> R.drawable.ic_lucide_volume_2
                    }
                    val iconTint = if (muted) WatchConsoleTheme.WARN else WatchConsoleTheme.TEXT_PRIMARY
                    val d = ContextCompat.getDrawable(context, iconRes)?.mutate()
                    d?.setTint(iconTint)
                    volIconView.setImageDrawable(d)
                    volLabelView.text = context.getString(if (muted) R.string.muted else R.string.volume)
                    volPctView.text = "$pct%"
                    volPctView.setTextColor(if (muted) WatchConsoleTheme.WARN else WatchConsoleTheme.TEXT_SUB)
                    volSlider.invalidate()
                }

                val volTopRow = LinearLayout(context).apply {
                    orientation = LinearLayout.HORIZONTAL
                    gravity = Gravity.CENTER_VERTICAL
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT,
                    )
                }

                val muteTapWrap = FrameLayout(context).apply {
                    background = cardDrawable(Color.TRANSPARENT, radiusDp = 12f)
                    setPadding(dp(4f), dp(4f), dp(6f), dp(4f))
                    contentDescription = context.getString(R.string.mute_or_unmute)
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.WRAP_CONTENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT,
                    ).apply { marginEnd = dp(4f) }
                    setOnClickListener {
                        if (currentVol > minVol) {
                            lastNonZeroVol = currentVol
                            prefs.edit().putInt("last_non_zero_vol", lastNonZeroVol).apply()
                            applyVolume(minVol, it)
                        } else {
                            applyVolume(lastNonZeroVol.coerceIn(minVol + 1, maxVol), it)
                        }
                    }
                }
                volIconView = makeIcon(R.drawable.ic_lucide_volume_2, 20f, WatchConsoleTheme.TEXT_PRIMARY)
                muteTapWrap.addView(volIconView)
                volTopRow.addView(muteTapWrap)

                volLabelView = TextView(context).apply {
                    text = context.getString(R.string.volume)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
                    setTextColor(WatchConsoleTheme.TEXT_PRIMARY)
                    typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
                    maxLines = 1
                    layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
                }
                volTopRow.addView(volLabelView)

                volPctView = TextView(context).apply {
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
                    setTextColor(WatchConsoleTheme.TEXT_SUB)
                    typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
                    maxLines = 1
                }
                volTopRow.addView(volPctView)
                volumeCard.addView(volTopRow)

                volSlider = object : View(context) {
                    private val trackPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
                        color = WatchConsoleTheme.SURFACE_TRACK
                    }
                    private val fillPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
                        color = palette.fill
                    }
                    private val thumbPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
                        color = WatchConsoleTheme.TEXT_PRIMARY
                    }
                    private val rect = RectF()
                    private val fillRect = RectF()

                    override fun onDraw(canvas: Canvas) {
                        val w = width.toFloat()
                        val h = height.toFloat()
                        if (w <= 0f || h <= 0f) return
                        val barH = dpF(16f)
                        val cy = h * 0.5f
                        val r = barH * 0.5f
                        rect.set(0f, cy - r, w, cy + r)
                        canvas.drawRoundRect(rect, r, r, trackPaint)

                        val frac = ((currentVol - minVol).toFloat() / volRange.toFloat()).coerceIn(0f, 1f)
                        if (frac > 0f) {
                            val fillW = (w * frac).coerceAtLeast(barH)
                            fillRect.set(0f, cy - r, fillW, cy + r)
                            canvas.drawRoundRect(fillRect, r, r, fillPaint)
                        }
                        val thumbX = (w * frac).coerceIn(r, (w - r).coerceAtLeast(r))
                        canvas.drawCircle(thumbX, cy, dpF(5f), thumbPaint)
                    }

                    private var downX = 0f
                    private var downY = 0f
                    private var draggingH = false

                    private fun setFromX(x: Float) {
                        val frac = (x / width.toFloat().coerceAtLeast(1f)).coerceIn(0f, 1f)
                        val target = minVol + (frac * volRange).roundToInt()
                        applyVolume(target, this)
                    }

                    override fun onTouchEvent(event: MotionEvent): Boolean {
                        when (event.actionMasked) {
                            MotionEvent.ACTION_DOWN -> {
                                downX = event.x
                                downY = event.y
                                draggingH = false
                                // Block horizontal swipe-back on root immediately, but let vertical ScrollView scroll if user swipes up/down
                                sliderDragging = true
                                return true
                            }
                            MotionEvent.ACTION_MOVE -> {
                                val dx = abs(event.x - downX)
                                val dy = abs(event.y - downY)
                                if (!draggingH) {
                                    if (dx > touchSlop * 0.6f && dx >= dy) {
                                        draggingH = true
                                        parent?.requestDisallowInterceptTouchEvent(true)
                                    } else if (dy > touchSlop && dy > dx * 1.2f) {
                                        sliderDragging = false
                                        parent?.requestDisallowInterceptTouchEvent(false)
                                        return false
                                    }
                                }
                                if (draggingH) {
                                    setFromX(event.x)
                                }
                                return true
                            }
                            MotionEvent.ACTION_UP -> {
                                if (!draggingH && abs(event.x - downX) <= touchSlop && abs(event.y - downY) <= touchSlop) {
                                    setFromX(event.x)
                                }
                                draggingH = false
                                sliderDragging = false
                                parent?.requestDisallowInterceptTouchEvent(false)
                                return true
                            }
                            MotionEvent.ACTION_CANCEL -> {
                                draggingH = false
                                sliderDragging = false
                                parent?.requestDisallowInterceptTouchEvent(false)
                                return true
                            }
                        }
                        return super.onTouchEvent(event)
                    }
                }.apply {
                    contentDescription = context.getString(R.string.adjust_volume)
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        dp(32f),
                    ).apply { topMargin = dp(4f) }
                }
                volumeCard.addView(volSlider)
                pageContainer.addView(volumeCard)
                applyVolume(currentVol, null)
            }

            // 3. Language card -> opens "語言"
            val languageCard = LinearLayout(context).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                minimumHeight = dp(48f)
                background = cardDrawable(WatchConsoleTheme.SURFACE_FIELD, radiusDp = 18f)
                setPadding(dp(16f), dp(10f), dp(10f), dp(10f)) // the icon stands below the one of the volume
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                ).apply { topMargin = dp(7f) }
                if (activeItem != null) { // a language is that of a character
                    setOnClickListener {
                        it.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
                        showPage(Page.LANGUAGE, true)
                    }
                }
            }
            languageCard.addView(
                makeIcon(R.drawable.ic_lucide_globe, 20f, WatchConsoleTheme.TEXT_PRIMARY).apply {
                    (layoutParams as LinearLayout.LayoutParams).marginEnd = dp(10f)
                }
            )
            val languageLabel = TextView(context).apply {
                text = context.getString(R.string.language)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
                setTextColor(WatchConsoleTheme.TEXT_PRIMARY)
                typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
                maxLines = 1
            }
            fun languageNow() = if (activeItem != null) spokenLanguage(languageProvider()).label else ""
            val languageText = TextView(context).apply {
                text = languageNow()
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
                setTextColor(WatchConsoleTheme.TEXT_SUB)
                maxLines = 1
            }
            languageCard.addView(LabelAndValue(context, languageLabel, languageText, dp(8f)))
            if (activeItem != null) languageCard.addView(makeIcon(R.drawable.ic_lucide_next, 18f, WatchConsoleTheme.TEXT_SUB))
            pageContainer.addView(languageCard)

            // 4. Speak mode 2-segment toggle: 點一下 | 按住
            pageContainer.addView(
                makeSegmentCard(R.drawable.ic_lucide_mic, context.getString(R.string.how_to_talk), context.getString(R.string.talk_tap), context.getString(R.string.talk_hold), pttEnabled) { ptt ->
                    pttEnabled = ptt
                    onTogglePtt(ptt)
                }
            )

            // 5. Clear conversation (2-tap safe confirmation)
            resetArmed = false
            lateinit var resetIconView: ImageView
            lateinit var resetTextView: TextView
            val resetCard = LinearLayout(context).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                minimumHeight = dp(48f)
                background = cardDrawable(WatchConsoleTheme.SURFACE_FIELD, radiusDp = 18f)
                setPadding(dp(16f), dp(10f), dp(12f), dp(10f)) // the icon stands below the others
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                ).apply { topMargin = dp(7f) }
            }
            resetIconView = makeIcon(R.drawable.ic_lucide_trash, 20f, WatchConsoleTheme.TEXT_SUB).apply {
                (layoutParams as LinearLayout.LayoutParams).marginEnd = dp(10f)
            }
            resetTextView = TextView(context).apply {
                text = context.getString(R.string.clear_conversation)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
                setTextColor(WatchConsoleTheme.TEXT_PRIMARY)
                typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
                maxLines = 2
                ellipsize = TextUtils.TruncateAt.END
                layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
            }
            resetCard.addView(resetIconView)
            resetCard.addView(resetTextView)

            fun setResetArmed(armed: Boolean) {
                resetArmed = armed
                resetDisarmRunnable?.let { resetCard.removeCallbacks(it) }
                resetDisarmRunnable = null
                if (armed) {
                    resetCard.background = cardDrawable(WatchConsoleTheme.BAD, radiusDp = 18f)
                    resetIconView.drawable?.mutate()?.setTint(WatchConsoleTheme.ON_BAD)
                    resetTextView.text = context.getString(R.string.clear_conversation_again)
                    resetTextView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
                    resetTextView.setTextColor(WatchConsoleTheme.ON_BAD)
                    resetTextView.typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
                    val r = Runnable {
                        if (dialog.isShowing && currentPage == Page.MAIN && resetArmed) {
                            setResetArmed(false)
                        }
                    }
                    resetDisarmRunnable = r
                    resetCard.postDelayed(r, 6000L)
                } else {
                    resetCard.background = cardDrawable(WatchConsoleTheme.SURFACE_FIELD, radiusDp = 18f)
                    resetIconView.drawable?.mutate()?.setTint(WatchConsoleTheme.TEXT_SUB)
                    resetTextView.text = context.getString(R.string.clear_conversation)
                    resetTextView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
                    resetTextView.setTextColor(WatchConsoleTheme.TEXT_PRIMARY)
                    resetTextView.typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
                }
            }

            resetCard.setOnClickListener {
                it.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
                if (!resetArmed) {
                    setResetArmed(true)
                } else {
                    setResetArmed(false)
                    onResetConversation()
                    close()
                }
            }
            pageContainer.addView(resetCard)

            // 6. Connection card -> opens "連線"
            val connCard = LinearLayout(context).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                minimumHeight = dp(48f)
                background = cardDrawable(WatchConsoleTheme.SURFACE_FIELD, radiusDp = 18f)
                setPadding(dp(12f), dp(10f), dp(10f), dp(10f))
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                ).apply { topMargin = dp(7f) }
                setOnClickListener {
                    it.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
                    showPage(Page.CONNECTION, true)
                }
            }
            val connLabel = TextView(context).apply {
                text = context.getString(R.string.connection)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 15.5f)
                setTextColor(WatchConsoleTheme.TEXT_PRIMARY)
                typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
                maxLines = 1
            }
            val connState = LinearLayout(context).apply { gravity = Gravity.CENTER_VERTICAL }
            val connDot = makeStatusDot(8f).apply {
                (layoutParams as LinearLayout.LayoutParams).marginEnd = dp(6f)
            }
            connState.addView(connDot)
            val connText = TextView(context).apply {
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
                maxLines = 1
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                ).apply { marginEnd = dp(4f) }
            }
            connState.addView(connText)
            connCard.addView(LabelAndValue(context, connLabel, connState, dp(8f)))

            fun refreshConnection() {
                val now = connectionProvider()
                connDot.background = dotDrawable(now.connected)
                connText.text = context.getString(when {
                    !now.connected -> R.string.offline
                    now.viaRemote -> R.string.remote
                    else -> R.string.local
                })
                connText.setTextColor(if (now.connected) WatchConsoleTheme.TEXT_PRIMARY else WatchConsoleTheme.TEXT_SUB)
            }
            refreshConnection()
            connCard.addView(makeIcon(R.drawable.ic_lucide_next, 18f, WatchConsoleTheme.TEXT_SUB))
            pageContainer.addView(connCard)

            // 7. Compact telemetry row (HR, steps, battery; tap re-measures HR)
            val numFmt = NumberFormat.getIntegerInstance(Locale.US)
            lateinit var hrValView: TextView
            lateinit var stepsValView: TextView
            lateinit var batValView: TextView

            val telRow = LinearLayout(context).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER
                minimumHeight = dp(48f)
                background = cardDrawable(WatchConsoleTheme.SURFACE_LIST, radiusDp = 18f)
                setPadding(dp(8f), dp(8f), dp(8f), dp(8f))
                contentDescription = context.getString(R.string.measure_heart_rate)
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                ).apply { topMargin = dp(7f) }
            }

            fun addTelemetryMetric(iconRes: Int, tint: Int, gapAfterDp: Float): TextView {
                val icon = makeIcon(iconRes, 14f, tint).apply {
                    (layoutParams as LinearLayout.LayoutParams).marginEnd = dp(3f)
                }
                val tv = TextView(context).apply {
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
                    setTextColor(WatchConsoleTheme.TEXT_SUB)
                    typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
                    maxLines = 1
                    ellipsize = TextUtils.TruncateAt.END
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.WRAP_CONTENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT,
                    ).apply { marginEnd = dp(gapAfterDp) }
                }
                telRow.addView(icon)
                telRow.addView(tv)
                return tv
            }

            val metricGap = if (compact) 7f else 10f
            hrValView = addTelemetryMetric(R.drawable.ic_lucide_heart, WatchConsoleTheme.HEART, metricGap)
            stepsValView = addTelemetryMetric(R.drawable.ic_lucide_steps, WatchConsoleTheme.STEPS, metricGap)
            batValView = addTelemetryMetric(R.drawable.ic_lucide_battery, WatchConsoleTheme.TEXT_SUB, 0f)

            fun refreshTelemetry(snap: TelemetrySnapshot) {
                hrValView.text = when {
                    snap.heartRate != null -> "${snap.heartRate}"
                    snap.measuringHr -> "…"
                    !hasSensorPermission -> context.getString(R.string.no_sensor_permission)
                    else -> "--"
                }
                stepsValView.text = when {
                    snap.steps == null -> "--"
                    snap.steps >= 10000 -> String.format(Locale.US, "%.1fk", snap.steps / 1000f)
                    else -> numFmt.format(snap.steps)
                }
                batValView.text = if (snap.battery != null) "${snap.battery}%" else "--"
                batValView.setTextColor(WatchConsoleTheme.batteryColor(snap.battery, WatchConsoleTheme.TEXT_SUB))
            }

            refreshTelemetry(telemetryProvider())
            telRow.setOnClickListener {
                it.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
                onRefreshTelemetry()
                refreshTelemetry(telemetryProvider())
            }
            pageContainer.addView(telRow)

            everySecond(Page.MAIN, telRow) {
                refreshTelemetry(telemetryProvider())
                refreshConnection()
                languageText.text = languageNow()
            }
        }

        // ---------- Page 2: 切換角色 ----------
        fun populatePartnersPage() {
            pageContainer.addView(makeBackHeader(context.getString(R.string.switch_character)))

            // Current partner sorted to the top, others keep their roster order
            val sorted = buildList {
                profiles.firstOrNull { it.id == currentProfileId }?.let { add(it) }
                profiles.filter { it.id != currentProfileId }.forEach { add(it) }
            }

            sorted.forEachIndexed { idx, item ->
                val selected = item.id == currentProfileId
                val engForItem = if (selected) currentEngine else item.engine
                val modelLabel = item.modelName.ifBlank {
                    when (engForItem) {
                        "gemini_live", "hybrid" -> "Gemini"
                        "anthropic" -> "Claude"
                        "openai_compat" -> "DeepSeek"
                        "muse_bridge" -> "Meta Muse"
                        else -> "Qwen"
                    }
                }
                val row = LinearLayout(context).apply {
                    orientation = LinearLayout.HORIZONTAL
                    gravity = Gravity.CENTER_VERTICAL
                    minimumHeight = dp(54f)
                    background = cardDrawable(
                        if (selected) palette.sel else WatchConsoleTheme.SURFACE_FIELD,
                        radiusDp = 18f,
                    )
                    setPadding(dp(10f), dp(8f), dp(11f), dp(8f))
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT,
                    ).apply {
                        if (idx > 0) topMargin = dp(7f)
                    }
                    setOnClickListener {
                        it.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
                        onSelectProfile(item.id)
                        close()
                    }
                }
                row.addView(
                    makeAvatarBadge(item, 34f).apply {
                        (layoutParams as LinearLayout.LayoutParams).marginEnd = dp(10f)
                    }
                )
                val col = LinearLayout(context).apply {
                    orientation = LinearLayout.VERTICAL
                    layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
                }
                col.addView(
                    TextView(context).apply {
                        text = item.name
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 15.5f)
                        setTextColor(if (selected) palette.onSel else WatchConsoleTheme.TEXT_PRIMARY)
                        typeface = Typeface.create("sans-serif-medium", if (selected) Typeface.BOLD else Typeface.NORMAL)
                        maxLines = 1
                        ellipsize = TextUtils.TruncateAt.END
                    }
                )
                col.addView(
                    TextView(context).apply {
                        text = modelLabel
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
                        setTextColor(
                            if (selected) Color.argb(210, Color.red(palette.onSel), Color.green(palette.onSel), Color.blue(palette.onSel))
                            else WatchConsoleTheme.TEXT_SUB
                        )
                        maxLines = 1
                        ellipsize = TextUtils.TruncateAt.END
                    }
                )
                row.addView(col)
                if (selected) {
                    row.addView(
                        makeIcon(R.drawable.ic_lucide_check, 18f, palette.acc).apply {
                            (layoutParams as LinearLayout.LayoutParams).marginStart = dp(6f)
                        }
                    )
                }
                pageContainer.addView(row)
            }
        }

        // ---------- Page 3: 語言 ----------
        fun populateLanguagePage() {
            val header = makeBackHeader(context.getString(R.string.language))
            pageContainer.addView(header)
            val spoken = languageProvider()
            everySecond(Page.LANGUAGE, header) { if (languageProvider() != spoken) showPage(Page.LANGUAGE, true) }

            SPOKEN_LANGUAGES.forEachIndexed { idx, option ->
                val selected = option.id == spoken
                val row = LinearLayout(context).apply {
                    orientation = LinearLayout.HORIZONTAL
                    gravity = Gravity.CENTER_VERTICAL
                    minimumHeight = dp(52f)
                    background = cardDrawable(
                        if (selected) palette.sel else WatchConsoleTheme.SURFACE_FIELD,
                        radiusDp = 18f,
                    )
                    setPadding(dp(16f), dp(8f), dp(12f), dp(8f))
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT,
                    ).apply {
                        if (idx > 0) topMargin = dp(7f)
                    }
                    setOnClickListener {
                        it.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
                        if (option.id != languageProvider()) onToggleLanguage(option.id)
                        showPage(Page.MAIN, false)
                    }
                }
                row.addView(
                    TextView(context).apply {
                        text = option.label
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 15.5f)
                        setTextColor(if (selected) palette.onSel else WatchConsoleTheme.TEXT_PRIMARY)
                        typeface = Typeface.create("sans-serif-medium", if (selected) Typeface.BOLD else Typeface.NORMAL)
                        maxLines = 1
                        layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
                    }
                )
                if (selected) row.addView(makeIcon(R.drawable.ic_lucide_check, 18f, palette.acc))
                pageContainer.addView(row)
            }
        }

        // ---------- Page 4: 連線 ----------
        fun populateConnectionPage() {
            pageContainer.addView(makeBackHeader(context.getString(R.string.connection)))

            // 1. Current status card
            val statusCard = LinearLayout(context).apply {
                orientation = LinearLayout.VERTICAL
                minimumHeight = dp(56f)
                background = cardDrawable(WatchConsoleTheme.SURFACE_FIELD, radiusDp = 18f, ripple = false)
                setPadding(dp(12f), dp(10f), dp(12f), dp(10f))
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                )
            }
            val topStatus = LinearLayout(context).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
            }
            val statusDot = makeStatusDot(9f).apply {
                (layoutParams as LinearLayout.LayoutParams).marginEnd = dp(8f)
            }
            topStatus.addView(statusDot)
            val statusText = TextView(context).apply {
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 15.5f)
                setTextColor(WatchConsoleTheme.TEXT_PRIMARY)
                typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
            }
            topStatus.addView(statusText)
            statusCard.addView(topStatus)

            val routeText = TextView(context).apply {
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
                setTextColor(if (hasAccessToken) WatchConsoleTheme.TEXT_SUB else WatchConsoleTheme.WARN)
                maxLines = 2
                ellipsize = TextUtils.TruncateAt.END
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                ).apply { topMargin = dp(4f) }
            }
            statusCard.addView(routeText)
            pageContainer.addView(statusCard)

            fun refreshStatus() {
                val now = connectionProvider()
                val route = when {
                    now.connected && now.viaRemote -> R.string.remote
                    now.connected -> R.string.local
                    currentUrl.isBlank() && currentRemoteUrl.isBlank() -> R.string.no_address
                    forceRemote -> R.string.remote_only
                    else -> R.string.local_and_remote
                }
                statusDot.background = dotDrawable(now.connected)
                statusText.text = context.getString(if (now.connected) R.string.connected else R.string.offline)
                routeText.text = context.getString(
                    R.string.route_and_pairing,
                    context.getString(route),
                    context.getString(if (hasAccessToken) R.string.paired else R.string.not_paired),
                )
            }
            refreshStatus()
            everySecond(Page.CONNECTION, statusCard) { refreshStatus() }

            fun addActionCard(iconRes: Int, title: String, onClick: () -> Unit) {
                val card = LinearLayout(context).apply {
                    orientation = LinearLayout.HORIZONTAL
                    gravity = Gravity.CENTER_VERTICAL
                    minimumHeight = dp(48f)
                    background = cardDrawable(WatchConsoleTheme.SURFACE_FIELD, radiusDp = 18f)
                    setPadding(dp(12f), dp(10f), dp(10f), dp(10f))
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT,
                    ).apply { topMargin = dp(7f) }
                    setOnClickListener {
                        it.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
                        onClick()
                    }
                }
                card.addView(
                    makeIcon(iconRes, 18f, palette.acc).apply {
                        (layoutParams as LinearLayout.LayoutParams).marginEnd = dp(9f)
                    }
                )
                card.addView(
                    TextView(context).apply {
                        text = title
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
                        setTextColor(WatchConsoleTheme.TEXT_PRIMARY)
                        typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
                        maxLines = 1
                        ellipsize = TextUtils.TruncateAt.END
                        layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
                    }
                )
                card.addView(makeIcon(R.drawable.ic_lucide_next, 18f, WatchConsoleTheme.TEXT_SUB))
                pageContainer.addView(card)
            }

            // 2. Re-pair
            addActionCard(R.drawable.ic_lucide_key, context.getString(if (hasAccessToken) R.string.pair_again else R.string.start_pairing)) {
                close()
                onOpenPairing()
            }

            // 3. Test speech
            addActionCard(R.drawable.ic_lucide_chat, context.getString(R.string.test_conversation)) {
                onSendTestPrompt(context.getString(R.string.test_question))
                close()
            }

            // 4. URL settings card (LAN, WAN, WAN-only toggle, save & reconnect)
            val urlCard = LinearLayout(context).apply {
                orientation = LinearLayout.VERTICAL
                background = cardDrawable(WatchConsoleTheme.SURFACE_FIELD, radiusDp = 18f, ripple = false)
                setPadding(dp(12f), dp(11f), dp(12f), dp(12f))
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                ).apply { topMargin = dp(7f) }
            }

            fun makeLabel(text: String, topDp: Float = 0f): TextView = TextView(context).apply {
                this.text = text
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
                setTextColor(WatchConsoleTheme.TEXT_SUB)
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                ).apply {
                    topMargin = dp(topDp)
                    bottomMargin = dp(4f)
                }
            }

            // What was typed is still there after going back and coming here again; only the button saves it
            fun makeInput(initial: String, hintTxt: String, onTyped: (String) -> Unit): EditText = EditText(context).apply {
                setText(initial)
                addTextChangedListener(object : TextWatcher {
                    override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) = Unit
                    override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) = Unit
                    override fun afterTextChanged(s: Editable?) = onTyped(s?.toString().orEmpty())
                })
                hint = hintTxt
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
                setTextColor(WatchConsoleTheme.TEXT_PRIMARY)
                setHintTextColor(WatchConsoleTheme.SURFACE_OFF)
                inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
                isSingleLine = true
                minimumHeight = dp(42f)
                background = cardDrawable(WatchConsoleTheme.SURFACE_TRACK, radiusDp = 12f, ripple = false)
                setPadding(dp(10f), dp(8f), dp(10f), dp(8f))
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                )
            }

            urlCard.addView(makeLabel(context.getString(R.string.local_address)))
            urlCard.addView(makeInput(draftLanUrl, "192.168.x.x") { draftLanUrl = it })

            urlCard.addView(makeLabel(context.getString(R.string.public_address), topDp = 9f))
            urlCard.addView(makeInput(draftRemoteUrl, "bot.example.com") { draftRemoteUrl = it })

            // WAN-only switch row
            val switchWidget = ConsoleSwitchView(context, palette.fill, draftForceRemote)
            val wanOnlyRow = LinearLayout(context).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                minimumHeight = dp(48f)
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                ).apply { topMargin = dp(6f) }
                setOnClickListener {
                    draftForceRemote = !draftForceRemote
                    switchWidget.setChecked(draftForceRemote)
                    it.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
                }
            }
            wanOnlyRow.addView(
                TextView(context).apply {
                    text = context.getString(R.string.remote_only)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
                    setTextColor(WatchConsoleTheme.TEXT_PRIMARY)
                    layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
                }
            )
            wanOnlyRow.addView(switchWidget)
            urlCard.addView(wanOnlyRow)

            val notSaved = TextView(context).apply {
                visibility = View.GONE
                text = context.getString(R.string.enter_valid_address)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
                setTextColor(WatchConsoleTheme.BAD)
                gravity = Gravity.CENTER
            }
            urlCard.addView(notSaved)

            // Save & reconnect button
            val saveBtn = TextView(context).apply {
                text = context.getString(R.string.save_and_reconnect)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
                setTextColor(Color.WHITE)
                typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
                gravity = Gravity.CENTER
                minimumHeight = dp(48f)
                background = cardDrawable(palette.fill, radiusDp = 24f)
                setPadding(dp(12f), dp(10f), dp(12f), dp(10f))
                layoutParams = LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                ).apply { topMargin = dp(8f) }
                setOnClickListener {
                    it.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
                    if (onSaveConnection(draftLanUrl, draftRemoteUrl, draftForceRemote)) close() else notSaved.visibility = View.VISIBLE
                }
            }
            urlCard.addView(saveBtn)
            pageContainer.addView(urlCard)
        }

        showPage = { target: Page, forward: Boolean ->
            stopPageTicker()
            resetArmed = false
            resetDisarmRunnable = null
            sliderDragging = false

            currentPage = target
            pageContainer.removeAllViews()
            when (target) {
                Page.MAIN -> populateMainPage()
                Page.PARTNERS -> populatePartnersPage()
                Page.LANGUAGE -> populateLanguagePage()
                Page.CONNECTION -> populateConnectionPage()
            }
            scrollView.scrollTo(0, 0)
            scrollView.translationX = if (forward) dpF(24f) else dpF(-24f)
            scrollView.alpha = 0.65f
            scrollView.animate()
                .translationX(0f)
                .alpha(1f)
                .setDuration(150L)
                .setInterpolator(DecelerateInterpolator())
                .start()
            scrollView.post {
                scrollView.requestFocus()
                scrollView.updateCurvedItems()
            }
        }

        // Android 16 no longer sends the back button as a key to apps made for it, but asks whoever is registered: for the
        // window of the settings, and in case the watch still counts the one behind it as the active one, for that as well.
        var stopListening = {}
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            dialog.onBackInvokedDispatcher.registerOnBackInvokedCallback(OnBackInvokedDispatcher.PRIORITY_DEFAULT) { goBack() }
            val behind = (context as? Activity)?.onBackInvokedDispatcher
            val fromBehind = OnBackInvokedCallback { goBack() }
            behind?.registerOnBackInvokedCallback(OnBackInvokedDispatcher.PRIORITY_OVERLAY, fromBehind)
            stopListening = { behind?.unregisterOnBackInvokedCallback(fromBehind) }
        }

        dialog.setOnDismissListener {
            root.animate().setUpdateListener(null).cancel() // closed before it had faded out: nothing may follow `onDismiss`
            stopListening()
            stopPageTicker()
            onDismiss()
        }

        dialog.setContentView(root)
        dialog.window?.apply {
            setLayout(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT)
            // The window is see-through, so that the character shows and the settings fade in over her and out again
            setBackgroundDrawable(ColorDrawable(Color.TRANSPARENT))
            setWindowAnimations(0)
            setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_STATE_HIDDEN or WindowManager.LayoutParams.SOFT_INPUT_ADJUST_PAN)
        }

        populateMainPage()
        root.alpha = 0f
        scrollView.scaleX = 0.88f
        scrollView.scaleY = 0.88f
        dialog.show()
        root.animate().setUpdateListener { onFade(root.alpha) }
        root.animate().alpha(1f).setDuration(OPEN_MS).setInterpolator(DecelerateInterpolator()).withEndAction { onFade(1f) }.start()
        scrollView.animate().scaleX(1f).scaleY(1f).setDuration(OPEN_MS).setInterpolator(DecelerateInterpolator()).start()
        scrollView.post {
            scrollView.requestFocus()
            scrollView.updateCurvedItems()
        }
    }

    /** ScrollView with rotary bezel/crown support and Wear OS curved rim scaling on round screens. */
    private class CurvedScrollView(
        context: Context,
        private val isRound: Boolean,
        private val rotaryStepPx: Float,
    ) : ScrollView(context) {
        private var contentLayout: LinearLayout? = null

        init {
            isVerticalScrollBarEnabled = false
            overScrollMode = View.OVER_SCROLL_ALWAYS
            isFocusable = true
            isFocusableInTouchMode = true
            clipChildren = false
            clipToPadding = false
        }

        fun bindContent(layout: LinearLayout) {
            contentLayout = layout
        }

        fun updateCurvedItems() {
            val container = contentLayout ?: return
            val vh = height
            if (vh <= 0) return
            if (!isRound) {
                for (i in 0 until container.childCount) {
                    val child = container.getChildAt(i)
                    child.scaleX = 1f
                    child.scaleY = 1f
                    child.alpha = 1f
                }
                return
            }
            val centerY = vh * 0.5f
            val sy = scrollY
            for (i in 0 until container.childCount) {
                val child = container.getChildAt(i)
                if (child.visibility != View.VISIBLE || child.height <= 0) continue
                val childCenterY = child.top + child.height * 0.5f - sy
                val normDist = abs(childCenterY - centerY) / centerY.coerceAtLeast(1f)
                val edgeT = ((normDist - 0.56f) / 0.54f).coerceIn(0f, 1f)
                val curved = edgeT * edgeT
                val scale = 1f - curved * 0.14f
                child.pivotX = child.width * 0.5f
                child.pivotY = child.height * 0.5f
                child.scaleX = scale
                child.scaleY = scale
                child.alpha = 1f - curved * 0.36f
            }
        }

        override fun onScrollChanged(l: Int, t: Int, oldl: Int, oldt: Int) {
            super.onScrollChanged(l, t, oldl, oldt)
            updateCurvedItems()
        }

        override fun onLayout(changed: Boolean, l: Int, t: Int, r: Int, b: Int) {
            super.onLayout(changed, l, t, r, b)
            updateCurvedItems()
        }

        override fun onGenericMotionEvent(event: MotionEvent): Boolean {
            if (event.action == MotionEvent.ACTION_SCROLL &&
                (event.isFromSource(InputDevice.SOURCE_ROTARY_ENCODER) ||
                    event.isFromSource(InputDevice.SOURCE_CLASS_POINTER))
            ) {
                val delta = -event.getAxisValue(MotionEvent.AXIS_SCROLL)
                smoothScrollBy(0, (delta * rotaryStepPx).toInt())
                return true
            }
            return super.onGenericMotionEvent(event)
        }
    }

    /** Circular character avatar: shows cached `face.webp` bitmap or accent circle + first letter. */
    private class AvatarCircleView(
        context: Context,
        fallbackBgColor: Int,
        private val fallbackLetter: String,
    ) : View(context) {
        private val bgPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = fallbackBgColor }
        private val textPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
            color = Color.WHITE
            textAlign = Paint.Align.CENTER
            typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
        }
        private val bmpPaint = Paint(Paint.ANTI_ALIAS_FLAG or Paint.FILTER_BITMAP_FLAG)
        private val clipPath = Path()
        private val dstRect = RectF()
        private var bitmap: Bitmap? = null

        fun setAvatarBitmap(bmp: Bitmap?) {
            bitmap = bmp
            invalidate()
        }

        override fun onDraw(canvas: Canvas) {
            val w = width.toFloat()
            val h = height.toFloat()
            if (w <= 0f || h <= 0f) return
            val r = min(w, h) * 0.5f
            val cx = w * 0.5f
            val cy = h * 0.5f

            val bmp = bitmap
            if (bmp != null && !bmp.isRecycled) {
                clipPath.reset()
                clipPath.addCircle(cx, cy, r, Path.Direction.CW)
                canvas.save()
                canvas.clipPath(clipPath)
                val bw = bmp.width.toFloat().coerceAtLeast(1f)
                val bh = bmp.height.toFloat().coerceAtLeast(1f)
                val scale = maxOf(w / bw, h / bh)
                val sw = bw * scale
                val sh = bh * scale
                dstRect.set(cx - sw * 0.5f, cy - sh * 0.5f, cx + sw * 0.5f, cy + sh * 0.5f)
                canvas.drawBitmap(bmp, null, dstRect, bmpPaint)
                canvas.restore()
            } else {
                canvas.drawCircle(cx, cy, r, bgPaint)
                textPaint.textSize = r * 0.96f
                val fm = textPaint.fontMetrics
                val textY = cy - (fm.ascent + fm.descent) * 0.5f
                canvas.drawText(fallbackLetter, cx, textY, textPaint)
            }
        }
    }

    /** Console-style pill toggle switch matching `base.css` `.switch`. */
    private class ConsoleSwitchView(
        context: Context,
        private val onColor: Int,
        initialChecked: Boolean,
    ) : View(context) {
        private val density = context.resources.displayMetrics.density
        private var checked = initialChecked
        private val trackPaint = Paint(Paint.ANTI_ALIAS_FLAG)
        private val thumbPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = Color.rgb(247, 246, 250) }
        private val rect = RectF()

        init {
            layoutParams = LinearLayout.LayoutParams(
                (44f * density + 0.5f).toInt(),
                (26f * density + 0.5f).toInt(),
            )
        }

        fun setChecked(value: Boolean) {
            checked = value
            invalidate()
        }

        override fun onDraw(canvas: Canvas) {
            val w = width.toFloat()
            val h = height.toFloat()
            if (w <= 0f || h <= 0f) return
            val r = h * 0.5f
            trackPaint.color = if (checked) onColor else WatchConsoleTheme.SURFACE_OFF
            rect.set(0f, 0f, w, h)
            canvas.drawRoundRect(rect, r, r, trackPaint)
            val pad = 3f * density
            val thumbR = (h - pad * 2f) * 0.5f
            val cx = if (checked) w - pad - thumbR else pad + thumbR
            canvas.drawCircle(cx, h * 0.5f, thumbR, thumbPaint)
        }
    }
}

/** What a row sets, and what it is set to: side by side, or below each other where the screen is too narrow for the words (C-74). */
private class LabelAndValue(context: Context, private val label: TextView, private val value: View, private val gap: Int) : LinearLayout(context) {
    init {
        gravity = Gravity.CENTER_VERTICAL
        layoutParams = LayoutParams(0, LayoutParams.WRAP_CONTENT, 1f)
        addView(label, LayoutParams(0, LayoutParams.WRAP_CONTENT, 1f))
        addView(value, LayoutParams(LayoutParams.WRAP_CONTENT, LayoutParams.WRAP_CONTENT))
    }

    override fun onMeasure(widthMeasureSpec: Int, heightMeasureSpec: Int) {
        val free = MeasureSpec.makeMeasureSpec(0, MeasureSpec.UNSPECIFIED)
        label.measure(free, free)
        value.measure(free, free)
        val stacked = label.measuredWidth + gap + value.measuredWidth > MeasureSpec.getSize(widthMeasureSpec)
        orientation = if (stacked) VERTICAL else HORIZONTAL
        (label.layoutParams as LayoutParams).apply { width = if (stacked) LayoutParams.WRAP_CONTENT else 0; weight = if (stacked) 0f else 1f }
        (value.layoutParams as LayoutParams).leftMargin = if (stacked) 0 else gap
        super.onMeasure(widthMeasureSpec, heightMeasureSpec)
    }
}
