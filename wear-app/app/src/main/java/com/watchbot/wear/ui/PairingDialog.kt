package com.watchbot.wear.ui

import android.annotation.SuppressLint
import android.content.Context
import android.content.res.ColorStateList
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.ColorDrawable
import android.graphics.drawable.Drawable
import android.graphics.drawable.GradientDrawable
import android.graphics.drawable.RippleDrawable
import android.net.ConnectivityManager
import android.net.LinkProperties
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.text.InputType
import android.util.TypedValue
import android.view.Gravity
import android.view.HapticFeedbackConstants
import android.view.MotionEvent
import android.view.View
import android.view.ViewGroup
import android.view.WindowInsets
import android.view.WindowManager
import android.view.animation.AccelerateInterpolator
import android.view.animation.DecelerateInterpolator
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.InputMethodManager
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import androidx.core.content.ContextCompat
import com.watchbot.wear.R
import com.watchbot.wear.net.GatewayClient
import com.watchbot.wear.net.PairingException
import com.watchbot.wear.net.PairingPollResult
import com.watchbot.wear.net.WatchDeviceInfo
import com.watchbot.wear.net.WatchPairingClient
import java.net.Inet4Address
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.math.max
import kotlin.math.min

/**
 * Connecting the watch to a Gateway (C-17), in the colours and shapes of `SettingsDialog`, with the character behind it:
 * 1. The address of the Gateway, typed on [AddressPad], or on the keyboard when it is a name.
 * 2. Six digits to enter in the console, while the watch asks every 3 seconds whether that was done.
 * The screen stays on, and closing it stops everything at once.
 */
object PairingDialog {
    private const val OPEN_MS = 180L
    private const val CLOSE_MS = 150L

    /** [onFade] goes from 0 to 1 while it opens and back while it closes. Returns what closes it at once. */
    @SuppressLint("ClickableViewAccessibility")
    fun show(
        context: Context,
        initialHost: String,
        deviceInfo: WatchDeviceInfo,
        colors: WatchConsoleTheme.Palette,
        onPaired: (enteredWsUrl: String, accessToken: String, remoteUrl: String) -> Unit,
        onFade: (Float) -> Unit = {},
        onDismiss: () -> Unit = {},
    ): () -> Unit {
        val dm = context.resources.displayMetrics
        val density = dm.density
        val screenW = dm.widthPixels.coerceAtLeast(320)
        val screenH = dm.heightPixels.coerceAtLeast(320)
        fun dp(v: Float): Int = (v * density + 0.5f).toInt()
        fun dpF(v: Float): Float = v * density

        // Small watches (192 dp round, 180 dp square) have less room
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

        lateinit var goBack: () -> Unit
        val dialog = BackDialog(context) { goBack() }

        fun card(color: Int, radiusDp: Float): Drawable = GradientDrawable().apply {
            setColor(color)
            cornerRadius = dpF(radiusDp)
        }

        fun mainButton(label: Int) = TextView(context).apply {
            text = context.getString(label)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            setTextColor(Color.WHITE)
            typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
            gravity = Gravity.CENTER
            minimumHeight = dp(pick(38f, 34f))
            background = RippleDrawable(ColorStateList.valueOf(Color.argb(46, 255, 255, 255)), card(colors.fill, 99f), card(Color.WHITE, 99f))
            setPadding(dp(14f), dp(6f), dp(14f), dp(6f))
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply {
                // This low on a round screen the full width would touch the edge
                marginStart = dp(16f)
                marginEnd = marginStart
            }
        }

        fun explanation(words: Int) = TextView(context).apply {
            text = context.getString(words)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, pick(11.5f, 10.5f))
            setTextColor(WatchConsoleTheme.TEXT_SUB)
            gravity = Gravity.CENTER
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = dp(pick(7f, 5f)) }
        }

        fun TextView.shrinkTo(room: Float) {
            val wanted = paint.measureText(text.toString())
            if (wanted > room) setTextSize(TypedValue.COMPLEX_UNIT_PX, textSize * room / wanted * 0.98f)
        }

        val sidePad = (screenW * 0.098f).toInt().coerceAtLeast(dp(16f))
        val content = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            setPadding(sidePad, (screenH * pick(0.115f, 0.10f)).toInt(), sidePad, (screenH * 0.16f).toInt())
        }

        content.addView(
            LinearLayout(context).apply {
                gravity = Gravity.CENTER
                minimumHeight = dp(pick(32f, 28f))
                setPadding(dp(8f), 0, dp(12f), 0)
                addView(
                    ImageView(context).apply {
                        setImageDrawable(ContextCompat.getDrawable(context, R.drawable.ic_lucide_back)?.mutate()?.apply { setTint(colors.acc) })
                    },
                    LinearLayout.LayoutParams(dp(18f), dp(18f)).apply { marginEnd = dp(3f) },
                )
                addView(
                    TextView(context).apply {
                        text = context.getString(R.string.connect_watch)
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, pick(15.5f, 14.5f))
                        setTextColor(WatchConsoleTheme.TEXT_PRIMARY)
                        typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
                        maxLines = 1
                        shrinkTo(screenW - 2f * sidePad - dp(41f))
                    }
                )
                setOnClickListener {
                    it.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
                    dialog.back()
                }
            },
            LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT),
        )

        // -------- Step 1: Enter Gateway IP / domain --------
        val inputStep = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            )
        }

        inputStep.addView(explanation(R.string.pairing_how))

        val hostEdit = EditText(context).apply {
            setText(initialHost)
            hint = "192.168.1.100"
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            setTextColor(WatchConsoleTheme.TEXT_PRIMARY)
            setHintTextColor(WatchConsoleTheme.SURFACE_OFF)
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            imeOptions = EditorInfo.IME_ACTION_DONE
            isSingleLine = true
            gravity = Gravity.CENTER
            minimumHeight = dp(pick(40f, 36f))
            background = card(WatchConsoleTheme.SURFACE_FIELD, 18f)
            setPadding(dp(10f), dp(6f), dp(10f), dp(6f))
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = dp(pick(9f, 7f)) }
        }
        inputStep.addView(hostEdit)

        val errorView = TextView(context).apply {
            visibility = View.GONE
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 10.5f)
            setTextColor(WatchConsoleTheme.BAD)
            gravity = Gravity.CENTER
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = dp(8f) }
        }
        inputStep.addView(errorView)

        val requestBtn = mainButton(R.string.get_code)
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

        val codePromptView = explanation(R.string.enter_code_in_console)
        codeStep.addView(codePromptView)

        val bigCodeView = TextView(context).apply {
            text = "000 000"
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 32f)
            setTextColor(WatchConsoleTheme.TEXT_PRIMARY)
            typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
            letterSpacing = 0.04f
            gravity = Gravity.CENTER
            isSingleLine = true
            background = card(WatchConsoleTheme.SURFACE_FIELD, 18f)
            setPadding(dp(12f), dp(pick(11f, 8f)), dp(12f), dp(pick(11f, 8f)))
            // The six digits stay on one line on any screen and with any font size set on the watch
            shrinkTo(screenW - 2f * sidePad - paddingLeft - paddingRight)
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = dp(pick(8f, 5f)) }
        }
        codeStep.addView(bigCodeView)

        val countdownView = TextView(context).apply {
            text = ""
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            setTextColor(colors.acc)
            typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
            gravity = Gravity.CENTER
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ).apply { bottomMargin = dp(pick(8f, 0f)) }
        }
        codeStep.addView(countdownView)

        val retryBtn = mainButton(R.string.get_code_again).apply { visibility = View.GONE }
        codeStep.addView(retryBtn)
        content.addView(codeStep)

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

        // -------- The number keys, over the first step --------
        lateinit var useKeyboard: (String) -> Unit
        lateinit var useAddress: (String) -> Unit
        val pad = AddressPad(context, colors, onDone = { useAddress(it) }, onKeyboard = { useKeyboard(it) })
        pad.visibility = View.INVISIBLE
        fun padIsOpen() = pad.visibility == View.VISIBLE

        val root = SwipeBackLayout(context, page = { if (padIsOpen()) pad else scrollView }) { dialog.back() }.apply {
            // The character shows through, dark enough for the words. A watch that cannot blur her gets it darker.
            val blurs = Build.VERSION.SDK_INT >= Build.VERSION_CODES.S
            background = GradientDrawable().apply {
                gradientType = GradientDrawable.RADIAL_GRADIENT
                gradientRadius = max(screenW, screenH) * 0.56f
                setColors(
                    intArrayOf(Color.argb(if (blurs) 204 else 226, 8, 8, 12), Color.argb(if (blurs) 232 else 242, 8, 8, 12)),
                    floatArrayOf(0.28f, 1f),
                )
            }
            val whole = ViewGroup.LayoutParams.MATCH_PARENT
            addView(scrollView, FrameLayout.LayoutParams(whole, whole))
            addView(pad, FrameLayout.LayoutParams(whole, whole))
        }

        fun showPad(open: Boolean) {
            val comes = if (open) pad else scrollView
            (if (open) scrollView else pad).visibility = View.INVISIBLE
            comes.visibility = View.VISIBLE
            comes.translationX = dpF(if (open) 24f else -24f)
            comes.alpha = 0.65f
            comes.animate().translationX(0f).alpha(1f).setDuration(150L).setInterpolator(DecelerateInterpolator()).start()
        }

        // Where the watch has Wi-Fi, the beginning of its own address is that of the Gateway at home as well
        var ownNetwork = emptyList<String>()
        val connectivity = context.getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager
        val networkListener = object : ConnectivityManager.NetworkCallback() {
            override fun onLinkPropertiesChanged(network: Network, properties: LinkProperties) {
                val own = properties.linkAddresses.firstOrNull { it.address is Inet4Address && it.address.isSiteLocalAddress } ?: return
                val shared = AddressEntry.sharedWith(own.address.hostAddress.orEmpty(), own.prefixLength)
                mainHandler.post {
                    ownNetwork = shared
                    if (padIsOpen()) pad.suggest(shared)
                }
            }
        }
        val listens = try {
            val wifi = NetworkRequest.Builder().addTransportType(NetworkCapabilities.TRANSPORT_WIFI).build()
            connectivity?.registerNetworkCallback(wifi, networkListener)
            connectivity != null
        } catch (_: RuntimeException) {
            false // it only saves some typing
        }

        var closing = false
        fun close() {
            if (closing) return
            closing = true
            root.animate().alpha(0f).setDuration(CLOSE_MS).setInterpolator(AccelerateInterpolator())
                .withEndAction { dialog.close() }.start()
        }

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
            countdownView.setTextColor(WatchConsoleTheme.BAD)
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
            if (root.windowVisibility != View.VISIBLE) {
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
                    if (cancelled.get() || pollTok != activePollToken) return@post // went back meanwhile
                    when (result) {
                        is PairingPollResult.Approved -> {
                            stopPolling()
                            if (result.accessToken.isNotBlank()) {
                                cancelled.set(true)
                                onPaired(wsUrl, result.accessToken, result.remoteUrl)
                                close()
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

        fun openPad(from: AddressEntry) {
            errorView.visibility = View.GONE
            pad.start(from)
            pad.suggest(ownNetwork)
            showPad(true)
        }

        fun startRequest() {
            val rawHost = AddressEntry.tidy(hostEdit.text)
            val numbers = AddressEntry.of(rawHost)
            if (numbers != null && !numbers.complete) return openPad(numbers)
            val wsUrl = GatewayClient.normalizeWsUrl(rawHost)
            val httpBase = GatewayClient.pairingHttpBaseUrl(rawHost)
            if (wsUrl.isEmpty() || httpBase == null) {
                errorView.text = context.getString(R.string.enter_valid_address)
                errorView.visibility = View.VISIBLE
                return
            }
            errorView.visibility = View.GONE
            requestBtn.isEnabled = false
            hostEdit.isEnabled = false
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
                        countdownView.setTextColor(colors.acc)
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
                        hostEdit.isEnabled = true
                        requestBtn.text = context.getString(R.string.get_code)
                        // Messages of the network library are technical and in English
                        errorView.text = (t as? PairingException)?.let { context.getString(it.words, it.httpCode) }
                            ?: context.getString(R.string.cannot_reach_address)
                        errorView.visibility = View.VISIBLE
                    }
                }
            }
        }

        val keyboard = context.getSystemService(InputMethodManager::class.java)

        // The keyboard only opens for what is not made of numbers
        fun keyboardFor(typed: Boolean) {
            hostEdit.showSoftInputOnFocus = typed
            hostEdit.isFocusableInTouchMode = typed
            if (!typed) hostEdit.clearFocus()
        }
        hostEdit.setOnTouchListener { _, event ->
            if (event.actionMasked == MotionEvent.ACTION_DOWN) keyboardFor(typed = AddressEntry.of(AddressEntry.tidy(hostEdit.text)) == null)
            false
        }
        hostEdit.setOnClickListener { AddressEntry.of(AddressEntry.tidy(hostEdit.text))?.let { openPad(it) } }
        useKeyboard = { address ->
            hostEdit.setText(address)
            hostEdit.setSelection(address.length)
            showPad(false)
            keyboardFor(typed = true)
            hostEdit.requestFocus()
            keyboard?.showSoftInput(hostEdit, 0)
        }
        useAddress = { address ->
            hostEdit.setText(address)
            showPad(false)
            startRequest()
        }

        requestBtn.setOnClickListener {
            it.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
            startRequest()
        }
        hostEdit.setOnEditorActionListener { _, actionId, _ ->
            if (actionId == EditorInfo.IME_ACTION_DONE) startRequest()
            false // the system then closes the keyboard, which would cover the code
        }
        fun toFirstStep() {
            stopPolling()
            activePollToken = ""
            codeStep.visibility = View.GONE
            inputStep.visibility = View.VISIBLE
            requestBtn.isEnabled = true
            hostEdit.isEnabled = true
            requestBtn.text = context.getString(R.string.get_code)
            errorView.visibility = View.GONE
        }
        retryBtn.setOnClickListener { toFirstStep() }

        goBack = {
            when {
                closing -> Unit
                root.rootWindowInsets?.isVisible(WindowInsets.Type.ime()) == true -> // it covers this page
                    keyboard?.hideSoftInputFromWindow(root.windowToken, 0)
                padIsOpen() -> {
                    pad.typed?.let { hostEdit.setText(it) }
                    showPad(false)
                }
                codeStep.visibility == View.VISIBLE -> toFirstStep()
                else -> close()
            }
        }

        dialog.setOnDismissListener {
            cancelled.set(true)
            stopPolling()
            executor.shutdownNow()
            if (listens) connectivity?.unregisterNetworkCallback(networkListener)
            root.animate().setUpdateListener(null).cancel() // closed before it had faded out: nothing may follow `onDismiss`
            onDismiss()
        }

        dialog.setContentView(root)
        dialog.window?.apply {
            setLayout(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT)
            setBackgroundDrawable(ColorDrawable(Color.TRANSPARENT)) // she shows through
            setWindowAnimations(0)
            addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
            setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_STATE_HIDDEN or WindowManager.LayoutParams.SOFT_INPUT_ADJUST_PAN)
        }

        root.alpha = 0f
        scrollView.scaleX = 0.94f
        scrollView.scaleY = 0.94f
        dialog.show()
        root.animate().setUpdateListener { onFade(root.alpha) }
        root.animate().alpha(1f).setDuration(OPEN_MS).setInterpolator(DecelerateInterpolator()).withEndAction { onFade(1f) }.start()
        scrollView.animate().scaleX(1f).scaleY(1f).setDuration(OPEN_MS).setInterpolator(DecelerateInterpolator()).start()
        return { dialog.close() }
    }
}
