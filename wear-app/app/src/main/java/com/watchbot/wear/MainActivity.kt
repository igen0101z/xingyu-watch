package com.watchbot.wear

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.graphics.Rect
import android.graphics.RenderEffect
import android.graphics.Shader
import android.hardware.Sensor
import android.hardware.SensorEvent
import android.hardware.SensorEventListener
import android.hardware.SensorManager
import android.media.AudioManager
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.os.BatteryManager
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.os.VibrationEffect
import android.os.Vibrator
import android.os.VibratorManager
import android.provider.Settings
import android.view.MotionEvent
import android.view.View
import android.view.WindowManager
import android.widget.FrameLayout
import android.window.OnBackInvokedCallback
import android.window.OnBackInvokedDispatcher
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import com.watchbot.wear.audio.WatchAudioPlayer
import com.watchbot.wear.audio.WatchAudioRecorder
import com.watchbot.wear.avatar.AvatarEmotion
import com.watchbot.wear.avatar.BotStatus
import com.watchbot.wear.avatar.FaceCacheManager
import com.watchbot.wear.avatar.HybridAvatarHost
import com.watchbot.wear.avatar.RigSyncManager
import com.watchbot.wear.avatar.WatchAvatarController
import com.watchbot.wear.net.DownloadAccess
import com.watchbot.wear.net.GatewayClient
import com.watchbot.wear.net.GatewayListener
import com.watchbot.wear.net.WatchDeviceInfo
import com.watchbot.wear.net.WatchProfileItem
import com.watchbot.wear.sensor.TelemetrySnapshot
import com.watchbot.wear.sensor.WatchSensorMonitor
import com.watchbot.wear.ui.CharacterPickerOverlayView
import com.watchbot.wear.ui.PairingDialog
import com.watchbot.wear.ui.PickerLayoutMath
import com.watchbot.wear.ui.SPOKEN_LANGUAGES
import com.watchbot.wear.ui.spokenLanguage
import com.watchbot.wear.ui.SettingsDialog
import com.watchbot.wear.ui.StatusRing
import com.watchbot.wear.ui.WatchConsoleTheme
import com.watchbot.wear.ui.WatchOverlayView
import org.json.JSONArray
import org.json.JSONObject
import java.util.UUID
import kotlin.math.abs
import kotlin.math.max
import kotlin.math.sqrt

class MainActivity : Activity(), GatewayListener, SensorEventListener {

    companion object {
        private const val PREFS_NAME = "watchbot_prefs"
        private const val KEY_GATEWAY_URL = "gateway_url"
        private const val KEY_REMOTE_URL = "remote_gateway_url"
        private const val KEY_ACCESS_TOKEN = "gateway_access_token"
        private const val KEY_FORCE_REMOTE = "force_remote_wss"
        private const val KEY_PTT_MODE = "ptt_mode"
        private const val KEY_PROFILES_CACHE = "profiles_roster_cache"
        private const val KEY_LAST_PROFILE = "last_profile"
        private const val KEY_PICKER_ORDER = "character_picker_order"
        private const val KEY_DEVICE_ID = "watch_device_id"
        private const val REQ_AUDIO = 1001
        private const val REQ_SENSORS = 1002
    }

    private lateinit var avatarController: WatchAvatarController
    private var hybridAvatarHost: HybridAvatarHost? = null
    private val downloadAccess = DownloadAccess()
    private lateinit var rigSyncManager: RigSyncManager
    private lateinit var faceCacheManager: FaceCacheManager
    private lateinit var overlayView: WatchOverlayView
    private lateinit var statusRing: StatusRing
    private lateinit var characterPickerView: CharacterPickerOverlayView
    private lateinit var gatewayClient: GatewayClient
    private lateinit var recorder: WatchAudioRecorder
    private lateinit var player: WatchAudioPlayer
    private lateinit var watchSensorMonitor: WatchSensorMonitor
    private var lastSentHr: Int? = null
    private var lastSentSteps: Int? = null
    private var lastSentBattery: Int? = null
    private var lastSentTelemetryMs: Long = 0L

    private var currentStatus: BotStatus = BotStatus.OFFLINE
    private var currentProfileId: String = "qianwen"
    private var currentProfileName: String = ""
    private var currentProfileBadge: String = "🌸"
    private var currentThemeColor: String = WatchConsoleTheme.DEFAULT_THEME
    private var currentPurrStyle: String = "heartbeat"
    private var recordingDroppedAtMs: Long = 0L
    private var currentEngine: String = "omlx"
    private var currentLanguageMode: String = "zh"
    private val affectionByProfile = HashMap<String, Triple<Int, Int, String>>()
    private var availableProfiles: List<WatchProfileItem> = emptyList()  // the Gateway says who is there
    private var gatewayUrl: String = BuildConfig.DEFAULT_GATEWAY_URL
    private var remoteGatewayUrl: String = ""
    private var accessToken: String = ""
    private var watchDeviceId: String = ""
    private var forceRemoteWss: Boolean = false
    private var pushToTalkMode: Boolean = false

    private var downX = 0f
    private var downY = 0f
    private var downAtMs = 0L
    private var isHoldingMic = false
    private var touchStoppedHer = false // this touch has ended an answer, and does nothing more when the finger is lifted
    private var isPurringActive = false
    private var settingsOpen = false
    private var standsStill = false
    private lateinit var characterStage: FrameLayout
    private var pairingOpen = false
    private var pickerBackCallback: Any? = null
    private var lastPickerBackMs = 0L
    private var closePairing: (() -> Unit)? = null
    private var authRejected = false
    private var replacedByAnotherWatch = false
    private var isActivityStarted = false
    private var isActivityResumed = false
    @Volatile
    private var turnHasAudioCues = false
    @Volatile
    private var pendingIdleAfterPlayback = false

    private val wakeHandler = Handler(Looper.getMainLooper())
    private var keepAwakeUntilMs = 0L
    private var screenKeptOn = false
    private val releaseWakeRunnable = Runnable { updateKeepScreenOn() }
    private val bgHibernateRunnable = Runnable { hibernateNetworkIfBackgrounded() }
    private val longPressPurrRunnable = Runnable { startPurrInteraction() }
    private val holdDatePickerRunnable = Runnable { openCharacterPicker() }
    private val holdBatteryPickerRunnable = Runnable { openLanguagePicker() }
    private val purrHapticTickRunnable = object : Runnable {
        override fun run() {
            if (!isPurringActive) return
            emitSoftPurrPulse()
            val isCat = currentPurrStyle == "cat"
            wakeHandler.postDelayed(this, if (isCat) 360L else 840L)
        }
    }

    // Foreground-only wrist-shake detector (registered in onResume, unregistered in onPause -> 0% idle drain)
    private var sensorManager: SensorManager? = null
    private var accelerometer: Sensor? = null
    private var shakeListenerRegistered = false
    private var gravInit = false
    private var gravX = 0f
    private var gravY = 0f
    private var gravZ = 0f
    private var shakePeakCount = 0
    private var firstShakePeakMs = 0L
    private var lastShakePeakMs = 0L
    private var lastPeakX = 0f
    private var lastPeakY = 0f
    private var lastPeakZ = 0f
    private var lastDizzyTriggerMs = 0L

    private var connectivityManager: ConnectivityManager? = null
    private var networkCallbackRegistered = false

    private val networkCallback = object : ConnectivityManager.NetworkCallback() {
        override fun onAvailable(network: Network) {
            gatewayClient.onNetworkChanged(isWifiTransportActive())
        }

        override fun onLost(network: Network) {
            gatewayClient.onNetworkChanged(isWifiTransportActive())
        }

        override fun onCapabilitiesChanged(network: Network, networkCapabilities: NetworkCapabilities) {
            gatewayClient.onNetworkChanged(networkCapabilities.hasTransport(NetworkCapabilities.TRANSPORT_WIFI))
        }
    }

    private fun isWifiTransportActive(): Boolean {
        val cm = connectivityManager ?: return false
        val active = cm.activeNetwork ?: return false
        val caps = cm.getNetworkCapabilities(active) ?: return false
        return caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)
    }

    private val batteryReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) {
            val level = intent?.getIntExtra(BatteryManager.EXTRA_LEVEL, -1) ?: -1
            val scale = intent?.getIntExtra(BatteryManager.EXTRA_SCALE, 100) ?: 100
            if (level >= 0 && scale > 0) {
                val pct = (level * 100) / scale
                overlayView.setBattery(pct)
                if (this@MainActivity::watchSensorMonitor.isInitialized) {
                    watchSensorMonitor.updateBattery(pct)
                }
            }
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        volumeControlStream = AudioManager.STREAM_MUSIC

        loadPreferences()
        val lastProfile = availableProfiles.firstOrNull { it.id == currentProfileId }
        handleIntentOverrides(intent)

        val root = FrameLayout(this)
        characterStage = FrameLayout(this)
        root.addView(
            characterStage,
            FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT),
        )

        // Priority: 1. Synced 2.5D Mesh Rig -> 2. Built-in 60FPS mascot
        val host = HybridAvatarHost(this, characterStage, lastProfile?.avatarId ?: currentProfileId)
        hybridAvatarHost = host
        avatarController = host

        statusRing = StatusRing(this)
        overlayView = WatchOverlayView(this).apply {
            setPushToTalk(pushToTalkMode)
            onStatus = statusRing::show
        }
        lastProfile?.let {
            host.setThemeColor(it.themeColor)
            overlayView.setProfile(it.badge, it.engine, it.themeColor)
        }

        root.addView(
            overlayView,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT,
            )
        )

        root.addView(
            statusRing,
            FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT),
        )

        characterPickerView = CharacterPickerOverlayView(this).apply {
            onHoverDetent = { vibratePickerDetent() }
            onSelectProfile = { item -> selectProfileByItem(item) }
            onClosed = {
                unregisterPickerBackCallback()
                updateKeepScreenOn()
            }
        }
        root.addView(
            characterPickerView,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT,
            )
        )

        setupTouchInteractions(root)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            root.addOnLayoutChangeListener { v, _, _, _, _, _, _, _, _ ->
                if (v.width > 0 && v.height > 0) {
                    // Protect the upper-left 10-o'clock date & curved rim arc from Wear OS left-edge gesture steals
                    v.systemGestureExclusionRects = listOf(Rect(0, 0, v.width, (v.height * 0.62f).toInt()))
                }
            }
        }
        setContentView(root)

        tellDownloads()
        rigSyncManager = RigSyncManager(
            context = this,
            access = downloadAccess,
            onRigReady = { avatarId, updated ->
                hybridAvatarHost?.onRigSynced(avatarId)
                if (updated) {
                    // Every drawing is brought here, but only that of somebody who is there is worth a word
                    availableProfiles.firstOrNull { it.avatarId == avatarId }?.let {
                        vibrateLight()
                        overlayView.showTransientMessage(getString(R.string.avatar_synced, it.name), 2400L)
                    }
                }
            },
            onRigRemoved = { avatarId ->
                hybridAvatarHost?.onRigSynced(avatarId)
            },
        )
        faceCacheManager = FaceCacheManager(this, downloadAccess)

        player = WatchAudioPlayer(
            onLipSync = { rms ->
                avatarController.setLipSync(rms)
            },
            onCue = { sentence ->
                runOnUiThread {
                    overlayView.showLiveCue(sentence)
                }
            },
            onPlaybackFinished = {
                runOnUiThread {
                    overlayView.scheduleSubtitleFadeAfterAudio(3200L)
                    avatarController.scheduleEmotionRevert(1800L)
                    if (pendingIdleAfterPlayback) {
                        pendingIdleAfterPlayback = false
                        currentStatus = BotStatus.IDLE
                        avatarController.setBotStatus(BotStatus.IDLE)
                        overlayView.setStatus(BotStatus.IDLE, currentEngine)
                    }
                    // Keep screen awake briefly so the final subtitle stays readable, then allow auto-sleep
                    updateKeepScreenOn(extraGraceMs = 4000L)
                }
            },
        )
        recorder = WatchAudioRecorder(
            onChunk = { chunk -> gatewayClient.sendAudioChunk(chunk) },
            onError = { runOnUiThread { onMicrophoneFailed() } },
            onFull = { runOnUiThread { stopRecordingIfNeeded() } },
        )
        gatewayClient = GatewayClient(this) { buildWatchDeviceInfo() }
        watchSensorMonitor = WatchSensorMonitor(this) { snap ->
            pushTelemetryIfNeeded(snap, force = false)
        }

        requestInitialPermissionsIfNeeded()
        registerNetworkMonitor()
        sensorManager = getSystemService(Context.SENSOR_SERVICE) as? SensorManager
        accelerometer = sensorManager?.getDefaultSensor(Sensor.TYPE_ACCELEROMETER)
        connectGateway()
    }

    private fun registerNetworkMonitor() {
        if (networkCallbackRegistered) return
        try {
            val cm = getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager ?: return
            connectivityManager = cm
            cm.registerDefaultNetworkCallback(networkCallback)
            networkCallbackRegistered = true
        } catch (_: Throwable) {}
    }

    private fun unregisterNetworkMonitor() {
        if (!networkCallbackRegistered) return
        try {
            connectivityManager?.unregisterNetworkCallback(networkCallback)
        } catch (_: Throwable) {}
        networkCallbackRegistered = false
    }

    private fun hibernateNetworkIfBackgrounded() {
        if (isActivityStarted || isActivityResumed) return
        // If AI is still finishing a spoken sentence, defer hibernation cleanly without cutting speech off
        if (player.isPlayingOrQueued) {
            wakeHandler.removeCallbacks(bgHibernateRunnable)
            wakeHandler.postDelayed(bgHibernateRunnable, 10_000L)
            return
        }
        player.stop()
        unregisterNetworkMonitor()
        gatewayClient.disconnect()
    }

    override fun onNewIntent(intent: Intent?) {
        super.onNewIntent(intent)
        if (intent != null && handleIntentOverrides(intent)) {
            tellDownloads()
            connectGateway()
            overlayView.showTransientMessage(getString(R.string.connection_updated))
        }
    }

    override fun onStart() {
        super.onStart()
        isActivityStarted = true
        wakeHandler.removeCallbacks(bgHibernateRunnable)
        registerNetworkMonitor()
        // Reopening the app after being replaced (4409) resumes connection cleanly
        if (replacedByAnotherWatch) {
            replacedByAnotherWatch = false
            refreshConnectionPrompt()
        }
        // Also after a refused key: whatever was wrong may be fixed by now. If not, 「尚未連線」 simply comes back.
        if (!gatewayClient.isConnected && !pairingOpen && hasConfiguredUrl()) {
            connectGateway()
        } else {
            refreshConnectionPrompt()
        }
    }

    override fun onResume() {
        super.onResume()
        isActivityStarted = true
        isActivityResumed = true
        wakeHandler.removeCallbacks(bgHibernateRunnable)
        val activeTurn = recorder.isRecording ||
            player.isPlayingOrQueued ||
            currentStatus == BotStatus.LISTENING ||
            currentStatus == BotStatus.THINKING ||
            currentStatus == BotStatus.SPEAKING
        if (!activeTurn) {
            avatarController.resetToNeutral()
        }
        avatarController.setRenderingActive(!standsStill)
        overlayView.setClockActive(true)
        registerReceiver(batteryReceiver, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
        registerShakeDetector()
        watchSensorMonitor.onForeground()
        registerNetworkMonitor()
        if (!gatewayClient.isConnected && !pairingOpen && !authRejected && !replacedByAnotherWatch && hasConfiguredUrl()) {
            connectGateway()
        } else {
            refreshConnectionPrompt()
        }
    }

    @Deprecated("Deprecated in Java")
    override fun onBackPressed() {
        if (handlePickerBack()) return
        // Android 11 (Wear OS 3) would end the app here, and she would stop in the middle of a sentence; later versions only leave it
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.S) moveTaskToBack(true) else super.onBackPressed()
    }

    override fun onGenericMotionEvent(event: MotionEvent): Boolean {
        if (this::characterPickerView.isInitialized && characterPickerView.isShowing) {
            if (characterPickerView.onGenericMotionEvent(event)) return true
        }
        return super.onGenericMotionEvent(event)
    }

    override fun onPause() {
        super.onPause()
        isActivityResumed = false
        wakeHandler.removeCallbacks(holdDatePickerRunnable)
        wakeHandler.removeCallbacks(holdBatteryPickerRunnable)
        if (this::characterPickerView.isInitialized && characterPickerView.isShowing) {
            characterPickerView.dismiss()
        }
        unregisterShakeDetector()
        watchSensorMonitor.onBackground()
        stopPurrInteraction()
        stopRecordingIfNeeded()
        if (!player.isPlayingOrQueued) {
            avatarController.resetToNeutral()
        }
        releaseKeepScreenOnImmediately()
        avatarController.setRenderingActive(false)
        overlayView.setClockActive(false)
        try {
            unregisterReceiver(batteryReceiver)
        } catch (_: Throwable) {}
    }

    override fun onStop() {
        super.onStop()
        isActivityStarted = false
        // Grace period (25s): quick glances / notifications keep the socket warm,
        // while leaving the app in background cleanly sleeps WebSocket & audio DSP for 0% idle drain!
        wakeHandler.removeCallbacks(bgHibernateRunnable)
        wakeHandler.postDelayed(bgHibernateRunnable, 25_000L)
    }

    override fun onDestroy() {
        super.onDestroy()
        unregisterPickerBackCallback()
        wakeHandler.removeCallbacks(bgHibernateRunnable)
        unregisterShakeDetector()
        if (this::watchSensorMonitor.isInitialized) {
            watchSensorMonitor.onBackground()
        }
        stopPurrInteraction()
        releaseKeepScreenOnImmediately()
        unregisterNetworkMonitor()
        recorder.stop()
        player.stop()
        closePairing?.invoke()
        gatewayClient.disconnect()
        rigSyncManager.shutdown()
        faceCacheManager.shutdown()
        hybridAvatarHost?.release()
    }

    private fun updateKeepScreenOn(extraGraceMs: Long = 0L) {
        val now = SystemClock.uptimeMillis()
        if (extraGraceMs > 0L) {
            keepAwakeUntilMs = maxOf(keepAwakeUntilMs, now + extraGraceMs)
        }
        val activeConversation =
            (this::recorder.isInitialized && recorder.isRecording) ||
                (this::player.isInitialized && player.isPlayingOrQueued) ||
                currentStatus == BotStatus.LISTENING ||
                currentStatus == BotStatus.THINKING ||
                currentStatus == BotStatus.SPEAKING
        val withinGrace = keepAwakeUntilMs > now
        val shouldKeepOn = activeConversation || withinGrace

        if (shouldKeepOn != screenKeptOn) {
            screenKeptOn = shouldKeepOn
            if (shouldKeepOn) {
                window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
            } else {
                window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
            }
        }

        wakeHandler.removeCallbacks(releaseWakeRunnable)
        if (!activeConversation && withinGrace) {
            val remaining = (keepAwakeUntilMs - now).coerceAtLeast(100L)
            wakeHandler.postDelayed(releaseWakeRunnable, remaining + 50L)
        }
    }

    private fun releaseKeepScreenOnImmediately() {
        wakeHandler.removeCallbacks(releaseWakeRunnable)
        keepAwakeUntilMs = 0L
        if (screenKeptOn) {
            screenKeptOn = false
            window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        }
    }

    private fun hasConfiguredUrl(): Boolean =
        gatewayUrl.isNotBlank() || remoteGatewayUrl.isNotBlank()

    private fun buildWatchDeviceInfo(): WatchDeviceInfo {
        val model = Build.MODEL?.trim().orEmpty()
        val sysName = try {
            Settings.Global.getString(contentResolver, Settings.Global.DEVICE_NAME)?.trim().orEmpty()
        } catch (_: Throwable) {
            ""
        }
        val name = sysName.ifEmpty { model.ifEmpty { "Wear OS Watch" } }
        return WatchDeviceInfo(
            deviceId = watchDeviceId,
            name = name,
            model = model,
            appVersion = BuildConfig.VERSION_NAME,
        )
    }

    private fun refreshConnectionPrompt() {
        if (!this::overlayView.isInitialized) return
        val prompt = when {
            this::gatewayClient.isInitialized && gatewayClient.isConnected -> WatchOverlayView.ConnectionPrompt.NONE
            replacedByAnotherWatch -> WatchOverlayView.ConnectionPrompt.REPLACED
            !hasConfiguredUrl() || authRejected -> WatchOverlayView.ConnectionPrompt.NEEDS_PAIRING
            else -> WatchOverlayView.ConnectionPrompt.NONE
        }
        overlayView.setConnectionPrompt(prompt)
    }

    private fun connectGateway() {
        // `isDestroyed`: the pairing page tells that it has closed after the activity that opened it is gone
        if (pairingOpen || isDestroyed) return
        if (!hasConfiguredUrl()) {
            gatewayClient.disconnect()
            refreshConnectionPrompt()
            return
        }
        authRejected = false
        replacedByAnotherWatch = false
        refreshConnectionPrompt()
        gatewayClient.connect(
            lanUrl = gatewayUrl,
            remoteUrl = remoteGatewayUrl,
            accessToken = accessToken,
            forceRemote = forceRemoteWss,
        )
    }

    private fun loadPreferences() {
        val prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE)
        gatewayUrl = prefs.getString(KEY_GATEWAY_URL, BuildConfig.DEFAULT_GATEWAY_URL)
            ?: BuildConfig.DEFAULT_GATEWAY_URL
        remoteGatewayUrl = prefs.getString(KEY_REMOTE_URL, "") ?: ""
        accessToken = prefs.getString(KEY_ACCESS_TOKEN, "") ?: ""
        forceRemoteWss = prefs.getBoolean(KEY_FORCE_REMOTE, false)
        // Default to Tap-to-Talk so curved Galaxy Watch 8 bottom bezel never cancels held speech
        pushToTalkMode = prefs.getBoolean(KEY_PTT_MODE, false)
        var devId = prefs.getString(KEY_DEVICE_ID, "")?.trim().orEmpty()
        if (devId.isEmpty()) {
            devId = UUID.randomUUID().toString()
            prefs.edit().putString(KEY_DEVICE_ID, devId).apply()
        }
        watchDeviceId = devId
        loadCachedProfiles(prefs.getString(KEY_PROFILES_CACHE, null))
        // The same character as the last time, until the Gateway says who it is now
        val last = prefs.getString(KEY_LAST_PROFILE, null)
        availableProfiles.firstOrNull { it.id == last }?.let(::becomes)
    }

    private fun becomes(item: WatchProfileItem) {
        currentProfileId = item.id
        currentProfileName = item.name
        currentProfileBadge = item.badge
        currentThemeColor = item.themeColor
        currentPurrStyle = item.purrStyle
        currentEngine = item.engine
        currentLanguageMode = item.languageMode
    }

    private fun loadCachedProfiles(rawJson: String?) {
        if (rawJson.isNullOrBlank()) return
        try {
            val arr = JSONArray(rawJson)
            val parsed = ArrayList<WatchProfileItem>(arr.length())
            for (i in 0 until arr.length()) {
                val o = arr.optJSONObject(i) ?: continue
                val rawId = o.optString("id", "").trim()
                if (rawId.isEmpty()) continue
                val id = if (rawId.equals("hajimi", ignoreCase = true)) "gemini" else rawId
                val rawAvatarId = o.optString("avatar_id", id).trim().ifEmpty { id }
                val avatarId = if (rawAvatarId.equals("hajimi", ignoreCase = true)) "gemini" else rawAvatarId
                parsed.add(
                    WatchProfileItem(
                        id = id,
                        name = o.optString("name", id),
                        badge = o.optString("badge", "✨"),
                        avatarId = avatarId,
                        themeColor = o.optString("theme_color", WatchConsoleTheme.DEFAULT_THEME),
                        engine = o.optString("engine", "omlx"),
                        languageMode = o.optString("language_mode", "zh"),
                        purrStyle = o.optString("purr_style", "heartbeat"),
                        modelName = o.optString("model_name", "").trim(),
                    )
                )
            }
            availableProfiles = parsed
        } catch (_: Throwable) {}
    }

    private fun persistCachedProfiles(list: List<WatchProfileItem>) {
        try {
            val arr = JSONArray()
            list.forEach { p ->
                arr.put(
                    JSONObject()
                        .put("id", p.id)
                        .put("name", p.name)
                        .put("badge", p.badge)
                        .put("avatar_id", p.avatarId)
                        .put("theme_color", p.themeColor)
                        .put("engine", p.engine)
                        .put("language_mode", p.languageMode)
                        .put("purr_style", p.purrStyle)
                        .put("model_name", p.modelName)
                )
            }
            getSharedPreferences(PREFS_NAME, MODE_PRIVATE)
                .edit()
                .putString(KEY_PROFILES_CACHE, arr.toString())
                .apply()
        } catch (_: Throwable) {}
    }

    /** Gives whether they could be saved. One of the two can be left empty. */
    private fun saveConnectionSettings(lanUrl: String, remoteUrl: String, forceRemote: Boolean): Boolean {
        val normLan = GatewayClient.addressToUse(lanUrl) ?: return false
        val normRemote = GatewayClient.addressToUse(remoteUrl) ?: return false
        if (normLan.isEmpty() && normRemote.isEmpty()) return false
        gatewayUrl = normLan
        remoteGatewayUrl = normRemote
        forceRemoteWss = forceRemote && normRemote.isNotBlank()
        getSharedPreferences(PREFS_NAME, MODE_PRIVATE)
            .edit()
            .putString(KEY_GATEWAY_URL, gatewayUrl)
            .putString(KEY_REMOTE_URL, remoteGatewayUrl)
            .putBoolean(KEY_FORCE_REMOTE, forceRemoteWss)
            .apply()
        tellDownloads()
        return true
    }

    /** Whenever an address or the key has changed. */
    private fun tellDownloads() = downloadAccess.set(listOf(gatewayUrl, remoteGatewayUrl), accessToken)

    private fun saveRemoteConfigFromPush(remoteUrl: String, newToken: String?) {
        val normRemote = if (remoteUrl.isNotBlank()) GatewayClient.normalizeWsUrl(remoteUrl) else remoteGatewayUrl
        remoteGatewayUrl = normRemote
        val editor = getSharedPreferences(PREFS_NAME, MODE_PRIVATE)
            .edit()
            .putString(KEY_REMOTE_URL, remoteGatewayUrl)
        // C-17: paired watches receive sync_remote_config without access_token and must keep their own token
        if (newToken != null) {
            accessToken = newToken.trim()
            editor.putString(KEY_ACCESS_TOKEN, accessToken)
        }
        editor.apply()
        tellDownloads()
    }

    private fun savePairedConnection(enteredWsUrl: String, newToken: String, remoteUrl: String) {
        val (lan, outside) = GatewayClient.addressesAfterPairing(enteredWsUrl, remoteUrl, gatewayUrl, remoteGatewayUrl)
        gatewayUrl = lan
        remoteGatewayUrl = outside
        accessToken = newToken.trim()
        tellDownloads()
        forceRemoteWss = false
        getSharedPreferences(PREFS_NAME, MODE_PRIVATE)
            .edit()
            .putString(KEY_GATEWAY_URL, gatewayUrl)
            .putString(KEY_REMOTE_URL, remoteGatewayUrl)
            .putString(KEY_ACCESS_TOKEN, accessToken)
            .putBoolean(KEY_FORCE_REMOTE, forceRemoteWss)
            .apply()
    }

    private fun defaultPairingHostHint(): String {
        val candidate = gatewayUrl.ifBlank { remoteGatewayUrl }
        if (candidate.isBlank()) return ""
        return candidate
            .removePrefix("wss://")
            .removePrefix("ws://")
            .removeSuffix("/ws/watch")
            .removeSuffix(":${GatewayClient.DEFAULT_LAN_PORT}")
    }

    private fun openPairing() {
        if (pairingOpen) return
        wakeHandler.removeCallbacks(longPressPurrRunnable)
        wakeHandler.removeCallbacks(holdDatePickerRunnable)
        wakeHandler.removeCallbacks(holdBatteryPickerRunnable)
        if (characterPickerView.isShowing) characterPickerView.dismiss()
        stopPurrInteraction()
        stopRecordingIfNeeded()
        // Pause background WebSocket reconnection while pairing is open (C-17)
        pairingOpen = true
        gatewayClient.disconnect()
        // Coming from the settings she is already out of focus, and stays it
        var behindSettings = if (standsStill) 1f else 0f
        closePairing = PairingDialog.show(
            context = this,
            initialHost = defaultPairingHostHint(),
            deviceInfo = buildWatchDeviceInfo(),
            colors = overlayView.buttonColors,
            onPaired = { enteredWsUrl, newToken, remoteUrl ->
                savePairedConnection(enteredWsUrl, newToken, remoteUrl)
                pairingOpen = false
                authRejected = false
                replacedByAnotherWatch = false
                vibrateLight()
                overlayView.showTransientMessage(getString(R.string.paired_and_connected), 2600L)
                connectGateway()
            },
            onFade = { amount ->
                if (amount >= 1f) behindSettings = 0f
                showBehindSettings(max(amount, behindSettings))
            },
            onDismiss = {
                closePairing = null
                showBehindSettings(0f)
                val wasPairing = pairingOpen
                pairingOpen = false
                refreshConnectionPrompt()
                if (wasPairing && !replacedByAnotherWatch && hasConfiguredUrl()) {
                    connectGateway()
                }
            },
        )
    }

    private fun savePttMode(ptt: Boolean) {
        pushToTalkMode = ptt
        overlayView.setPushToTalk(ptt)
        getSharedPreferences(PREFS_NAME, MODE_PRIVATE)
            .edit()
            .putBoolean(KEY_PTT_MODE, ptt)
            .apply()
    }

    private fun handleIntentOverrides(intent: Intent): Boolean {
        // Security (R3 / #11): disabled by default in BOTH debug and release builds so external watch
        // apps cannot hijack Gateway URL / token; enable only via `-PallowIntentOverrides=true`.
        if (!BuildConfig.ALLOW_INTENT_OVERRIDES) return false
        var changed = false
        val extraUrl = intent.getStringExtra("gateway_url")?.trim()
        if (!extraUrl.isNullOrEmpty()) {
            gatewayUrl = GatewayClient.normalizeWsUrl(extraUrl)
            changed = true
        }
        val extraRemote = intent.getStringExtra("remote_url")?.trim()
        if (!extraRemote.isNullOrEmpty()) {
            remoteGatewayUrl = GatewayClient.normalizeWsUrl(extraRemote)
            changed = true
        }
        val extraToken = intent.getStringExtra("access_token")?.trim()
        if (extraToken != null) {
            accessToken = extraToken
            changed = true
        }
        if (changed) {
            getSharedPreferences(PREFS_NAME, MODE_PRIVATE)
                .edit()
                .putString(KEY_GATEWAY_URL, gatewayUrl)
                .putString(KEY_REMOTE_URL, remoteGatewayUrl)
                .putString(KEY_ACCESS_TOKEN, accessToken)
                .apply()
        }
        return changed
    }

    private fun requestMicPermissionIfNeeded(): Boolean {
        val granted = ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) ==
            PackageManager.PERMISSION_GRANTED
        if (!granted) {
            ActivityCompat.requestPermissions(this, arrayOf(Manifest.permission.RECORD_AUDIO), REQ_AUDIO)
        }
        return granted
    }

    private fun requestInitialPermissionsIfNeeded() {
        val wanted = ArrayList<String>(3)
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            wanted.add(Manifest.permission.RECORD_AUDIO)
        }
        for (perm in WatchSensorMonitor.requiredPermissions()) {
            if (ContextCompat.checkSelfPermission(this, perm) != PackageManager.PERMISSION_GRANTED) {
                wanted.add(perm)
            }
        }
        if (wanted.isNotEmpty()) {
            ActivityCompat.requestPermissions(this, wanted.toTypedArray(), REQ_SENSORS)
        }
    }

    private fun requestSensorPermissionsIfNeeded(): Boolean {
        val missing = WatchSensorMonitor.requiredPermissions().filter {
            ContextCompat.checkSelfPermission(this, it) != PackageManager.PERMISSION_GRANTED
        }
        if (missing.isNotEmpty()) {
            ActivityCompat.requestPermissions(this, missing.toTypedArray(), REQ_SENSORS)
            return false
        }
        return true
    }

    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>, grantResults: IntArray) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode == REQ_SENSORS && this::watchSensorMonitor.isInitialized && isActivityResumed) {
            watchSensorMonitor.onForeground(forceHr = true)
        }
    }

    private fun pushTelemetryIfNeeded(snap: TelemetrySnapshot, force: Boolean) {
        if (!gatewayClient.isConnected) return
        if (snap.heartRate == null && snap.steps == null && snap.battery == null) return
        val now = SystemClock.uptimeMillis()
        val hrChanged = snap.heartRate != null && snap.heartRate != lastSentHr
        val stepsChanged = snap.steps != null && (lastSentSteps == null || abs(snap.steps - lastSentSteps!!) >= 10)
        val batChanged = snap.battery != null && snap.battery != lastSentBattery
        val periodic = (now - lastSentTelemetryMs) >= 60_000L
        if (!force && !hrChanged && !stepsChanged && !batChanged && !periodic) return
        lastSentHr = snap.heartRate ?: lastSentHr
        lastSentSteps = snap.steps ?: lastSentSteps
        lastSentBattery = snap.battery ?: lastSentBattery
        lastSentTelemetryMs = now
        gatewayClient.sendTelemetry(snap.heartRate, snap.heartRateAgeSec, snap.steps, snap.battery)
    }

    @SuppressLint("ClickableViewAccessibility")
    private fun setupTouchInteractions(root: View) {
        root.setOnTouchListener { v, event ->
            val w = v.width.coerceAtLeast(1).toFloat()
            val h = v.height.coerceAtLeast(1).toFloat()
            val nx = (event.x / w).coerceIn(0f, 1f)
            val ny = (event.y / h).coerceIn(0f, 1f)

            when (event.actionMasked) {
                MotionEvent.ACTION_DOWN -> {
                    v.parent?.requestDisallowInterceptTouchEvent(true)
                    downX = event.x
                    downY = event.y
                    downAtMs = System.currentTimeMillis()
                    touchStoppedHer = false
                    avatarController.setLookTarget(nx, ny)

                    // Top-left 10-o'clock date arc: 150ms hold opens the characters
                    if (ny <= 0.30f && nx <= 0.38f && !recorder.isRecording) {
                        wakeHandler.removeCallbacks(longPressPurrRunnable)
                        wakeHandler.removeCallbacks(holdDatePickerRunnable)
                        wakeHandler.removeCallbacks(holdBatteryPickerRunnable)
                        wakeHandler.postDelayed(holdDatePickerRunnable, 150L)
                    // Top-right 2-o'clock battery arc: 150ms hold opens the languages
                    } else if (ny <= 0.32f && nx >= 0.62f && !recorder.isRecording) {
                        wakeHandler.removeCallbacks(longPressPurrRunnable)
                        wakeHandler.removeCallbacks(holdDatePickerRunnable)
                        wakeHandler.removeCallbacks(holdBatteryPickerRunnable)
                        wakeHandler.postDelayed(holdBatteryPickerRunnable, 150L)
                    } else if (ny >= 0.70f) {
                        wakeHandler.removeCallbacks(longPressPurrRunnable)
                        wakeHandler.removeCallbacks(holdDatePickerRunnable)
                        wakeHandler.removeCallbacks(holdBatteryPickerRunnable)
                        stopPurrInteraction()
                        if (currentStatus == BotStatus.SPEAKING || currentStatus == BotStatus.THINKING) {
                            turnHasAudioCues = false
                            pendingIdleAfterPlayback = false
                            player.clear()
                            overlayView.clearWords()
                            currentStatus = BotStatus.IDLE
                            avatarController.setBotStatus(BotStatus.IDLE)
                            overlayView.setStatus(BotStatus.IDLE, currentEngine)
                            keepAwakeUntilMs = 0L
                            updateKeepScreenOn()
                            gatewayClient.sendInterrupt()
                            vibrateLight()
                            touchStoppedHer = true
                            return@setOnTouchListener true
                        }
                        if (pushToTalkMode) {
                            startVoiceTurn()
                            isHoldingMic = recorder.isRecording
                        }
                    } else if (ny in 0.24f..0.70f &&
                        (currentStatus == BotStatus.IDLE || currentStatus == BotStatus.OFFLINE) &&
                        !recorder.isRecording
                    ) {
                        // Hold still anywhere on middle avatar area (> 430ms) to trigger happy nuzzle + purr haptics
                        wakeHandler.removeCallbacks(longPressPurrRunnable)
                        wakeHandler.postDelayed(longPressPurrRunnable, 430L)
                    }
                    true
                }

                MotionEvent.ACTION_MOVE -> {
                    if (characterPickerView.isShowing) {
                        v.parent?.requestDisallowInterceptTouchEvent(true) // the finger that opened the menu does nothing more
                        return@setOnTouchListener true
                    }
                    // Pure gaze, head-turn, and hair/ear physics tracking — cancels pending long-press so drag never misfires!
                    val moved = abs(event.x - downX) + abs(event.y - downY)
                    if (!isPurringActive && moved > w * 0.07f) {
                        wakeHandler.removeCallbacks(longPressPurrRunnable)
                    }
                    if (moved > w * 0.11f) {
                        wakeHandler.removeCallbacks(holdDatePickerRunnable)
                        wakeHandler.removeCallbacks(holdBatteryPickerRunnable)
                    }
                    avatarController.setLookTarget(nx, ny)
                    true
                }

                MotionEvent.ACTION_CANCEL -> {
                    wakeHandler.removeCallbacks(longPressPurrRunnable)
                    wakeHandler.removeCallbacks(holdDatePickerRunnable)
                    wakeHandler.removeCallbacks(holdBatteryPickerRunnable)
                    stopPurrInteraction()
                    // System edge gesture cancelled the touch: cancel cleanly instead of sending empty audio!
                    if (isHoldingMic) {
                        isHoldingMic = false
                        val heldMs = System.currentTimeMillis() - downAtMs
                        if (heldMs < 650L) {
                            cancelRecordingWithoutSending()
                        } else {
                            stopRecordingIfNeeded()
                        }
                    }
                    true
                }

                MotionEvent.ACTION_UP -> {
                    wakeHandler.removeCallbacks(longPressPurrRunnable)
                    wakeHandler.removeCallbacks(holdDatePickerRunnable)
                    wakeHandler.removeCallbacks(holdBatteryPickerRunnable)
                    if (characterPickerView.isShowing) return@setOnTouchListener true
                    if (isPurringActive) {
                        stopPurrInteraction()
                        return@setOnTouchListener true
                    }
                    if (isHoldingMic) {
                        isHoldingMic = false
                        val heldMs = System.currentTimeMillis() - downAtMs
                        if (heldMs < 350L) {
                            cancelRecordingWithoutSending()
                        } else {
                            stopRecordingIfNeeded()
                        }
                        return@setOnTouchListener true
                    }
                    if (touchStoppedHer) return@setOnTouchListener true

                    val elapsed = System.currentTimeMillis() - downAtMs
                    val moved = abs(event.x - downX) + abs(event.y - downY)
                    if (moved < w * 0.09f) {
                        when {
                            // Top-center 12-o'clock clock opens Settings (10-o'clock date = Characters, 2-o'clock battery = Language)
                            ny <= 0.24f && nx in 0.38f..0.62f -> openSettings()
                            // Bottom 30% toggles recording in Tap-to-Talk mode
                            ny >= 0.70f && !pushToTalkMode -> {
                                if (recorder.isRecording) {
                                    stopRecordingIfNeeded()
                                } else {
                                    startVoiceTurn()
                                }
                            }
                            // Middle face short tap -> shy blush (> <)
                            ny in 0.24f..0.70f && elapsed < 430L -> {
                                performPet(nx, ny)
                            }
                        }
                    }
                    true
                }

                else -> false
            }
        }
    }

    private fun startVoiceTurn() {
        if (!gatewayClient.isConnected) {
            if (replacedByAnotherWatch) {
                vibrateLight()
                replacedByAnotherWatch = false
                overlayView.showTransientMessage(getString(R.string.reconnecting), 2000L)
                connectGateway()
                return
            }
            if (!hasConfiguredUrl() || authRejected) {
                vibrateLight()
                openPairing()
                return
            }
            overlayView.showTransientMessage(getString(R.string.tap_time_to_set_up))
            return
        }
        if (!requestMicPermissionIfNeeded()) {
            overlayView.showTransientMessage(getString(R.string.allow_microphone))
            return
        }
        player.clear()
        turnHasAudioCues = false
        pendingIdleAfterPlayback = false
        overlayView.clearWords()
        vibrateLight()
        currentStatus = BotStatus.LISTENING
        avatarController.setBotStatus(BotStatus.LISTENING)
        overlayView.setStatus(BotStatus.LISTENING)
        updateKeepScreenOn()
        if (this::watchSensorMonitor.isInitialized) {
            pushTelemetryIfNeeded(watchSensorMonitor.currentSnapshot(), force = true)
        }
        gatewayClient.sendAudioStart()
        recorder.start()
    }

    /** The Gateway does not listen to it any more: somebody chose another character or cleared the conversation. */
    override fun onRecordingDropped() {
        runOnUiThread {
            if (!recorder.isRecording) return@runOnUiThread
            cancelRecordingWithoutSending()
            recordingDroppedAtMs = SystemClock.uptimeMillis()
            overlayView.showResult(getString(R.string.recording_dropped))
        }
    }

    private fun cancelRecordingWithoutSending() {
        if (!recorder.isRecording) return
        recorder.stop()
        gatewayClient.sendInterrupt()
        currentStatus = BotStatus.IDLE
        avatarController.setBotStatus(BotStatus.IDLE)
        overlayView.setStatus(BotStatus.IDLE, currentEngine)
        keepAwakeUntilMs = 0L
        updateKeepScreenOn()
    }

    /** The microphone has ended by itself: the Gateway must not go on waiting, nor the screen stay on. */
    private fun onMicrophoneFailed() {
        if (recorder.isRecording) return // another recording has begun since
        if (currentStatus == BotStatus.LISTENING) {
            gatewayClient.sendInterrupt()
            currentStatus = BotStatus.IDLE
            avatarController.setBotStatus(BotStatus.IDLE)
            overlayView.setStatus(BotStatus.IDLE, currentEngine)
        }
        keepAwakeUntilMs = 0L
        updateKeepScreenOn()
        overlayView.showTransientMessage(getString(R.string.microphone_failed))
    }

    private fun stopRecordingIfNeeded() {
        if (!recorder.isRecording) return
        recorder.stop()
        vibrateLight()
        gatewayClient.sendAudioEnd()
        currentStatus = BotStatus.THINKING
        avatarController.setBotStatus(BotStatus.THINKING)
        overlayView.setStatus(BotStatus.THINKING)
        updateKeepScreenOn()
    }

    private fun performPet(nx: Float, ny: Float) {
        avatarController.triggerPet(nx, ny)
        vibrateLight()
        if (gatewayClient.isConnected) {
            gatewayClient.sendPet(nx, ny, voiceReply = false)
        }
    }

    private fun resetTransientStateOnProfileSwitch() {
        wakeHandler.removeCallbacks(longPressPurrRunnable)
        stopPurrInteraction()
        turnHasAudioCues = false
        pendingIdleAfterPlayback = false
        player.clear()
        overlayView.clearWords()
        avatarController.setLipSync(0f)
        avatarController.setEmotion(AvatarEmotion.NEUTRAL, holdMs = 0L)
        if (currentStatus == BotStatus.SPEAKING || currentStatus == BotStatus.THINKING) {
            currentStatus = BotStatus.IDLE
            avatarController.setBotStatus(BotStatus.IDLE)
            overlayView.setStatus(BotStatus.IDLE, currentEngine)
        }
        keepAwakeUntilMs = 0L
        updateKeepScreenOn()
    }

    private fun registerPickerBackCallback() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) return
        if (pickerBackCallback != null) return
        val cb = OnBackInvokedCallback { handlePickerBack() }
        onBackInvokedDispatcher.registerOnBackInvokedCallback(
            OnBackInvokedDispatcher.PRIORITY_OVERLAY,
            cb,
        )
        pickerBackCallback = cb
    }

    private fun unregisterPickerBackCallback() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) return
        val cb = pickerBackCallback as? OnBackInvokedCallback ?: return
        pickerBackCallback = null
        try {
            onBackInvokedDispatcher.unregisterOnBackInvokedCallback(cb)
        } catch (_: Throwable) {}
    }

    /** Which of the two ways a press of the back button takes depends on the watch, and one press can take both. */
    private fun handlePickerBack(): Boolean {
        val now = SystemClock.uptimeMillis()
        if (now - lastPickerBackMs < 400L) return true
        if (!this::characterPickerView.isInitialized || !characterPickerView.isShowing) return false
        lastPickerBackMs = now
        characterPickerView.dismiss()
        return true
    }

    private fun loadCharacterPickerOrder(): List<String> {
        val raw = getSharedPreferences(PREFS_NAME, MODE_PRIVATE)
            .getString(KEY_PICKER_ORDER, null)
            .orEmpty()
        if (raw.isBlank()) return emptyList()
        return try {
            val arr = JSONArray(raw)
            val out = ArrayList<String>(arr.length())
            for (i in 0 until arr.length()) {
                val id = arr.optString(i, "").trim()
                if (id.isNotEmpty()) out.add(if (id.equals("hajimi", ignoreCase = true)) "gemini" else id)
            }
            out
        } catch (_: Throwable) {
            emptyList()
        }
    }

    private fun persistCharacterPickerOrder(order: List<String>) {
        try {
            val arr = JSONArray()
            order.forEach { arr.put(it) }
            getSharedPreferences(PREFS_NAME, MODE_PRIVATE)
                .edit()
                .putString(KEY_PICKER_ORDER, arr.toString())
                .apply()
        } catch (_: Throwable) {}
    }

    private fun syncedOrderedProfilesForPicker(activeId: String): List<WatchProfileItem> {
        val byId = availableProfiles.associateBy { it.id }
        val isRound = resources.configuration.isScreenRound
        val syncedIds = PickerLayoutMath.syncCharacterOrder(
            savedOrder = loadCharacterPickerOrder(),
            availableIds = availableProfiles.map { it.id },
            activeId = activeId,
            isRound = isRound,
        )
        persistCharacterPickerOrder(syncedIds)
        return syncedIds.mapNotNull { byId[it] }
    }

    private fun openCharacterPicker() {
        if (settingsOpen || recorder.isRecording || availableProfiles.isEmpty()) return
        vibratePickerDetent(strong = true)
        updateKeepScreenOn(extraGraceMs = 5000L)
        registerPickerBackCallback()
        val ordered = syncedOrderedProfilesForPicker(currentProfileId)
        characterPickerView.openCharacters(
            orderedRoster = ordered,
            currentId = currentProfileId,
            faceCache = faceCacheManager,
            gatewayWsUrl = activeSyncUrl(),
        )
    }

    private fun openLanguagePicker() {
        if (settingsOpen || recorder.isRecording || availableProfiles.isEmpty()) return // a language is that of a character
        vibratePickerDetent(strong = true)
        updateKeepScreenOn(extraGraceMs = 5000L)
        registerPickerBackCallback()
        characterPickerView.openLanguages(
            options = SPOKEN_LANGUAGES,
            currentId = currentLanguageMode,
            accentThemeColor = currentThemeColor,
            onSelect = { opt -> applyLanguageMode(opt.id) },
        )
    }

    /** Only the Gateway can change this. Without it the choice would be gone as soon as the watch connects again. */
    private fun applyLanguageMode(lang: String) {
        if (!gatewayClient.isConnected) {
            overlayView.showTransientMessage(getString(R.string.gateway_not_connected))
            return
        }
        val chosen = spokenLanguage(lang)
        currentLanguageMode = chosen.id
        availableProfiles = availableProfiles.map { p ->
            if (p.id == currentProfileId) p.copy(languageMode = chosen.id) else p
        }
        persistCachedProfiles(availableProfiles)
        vibrateLight()
        gatewayClient.sendSetLanguage(chosen.id)
        overlayView.showTransientMessage(
            getString(R.string.switched_to, getString(chosen.called)),
            2200L,
        )
    }

    private fun selectProfileByItem(item: WatchProfileItem) {
        val switched = item.id != currentProfileId
        vibrateLight()
        if (!switched) return
        // Swap only the newly selected character with the previous center character in persisted order
        syncedOrderedProfilesForPicker(item.id)
        becomes(item)
        resetTransientStateOnProfileSwitch()
        avatarController.setThemeColor(item.themeColor)
        avatarController.setAvatarTheme(item.avatarId)
        overlayView.setProfile(
            badge = item.badge,
            engine = item.engine,
            themeColorHex = item.themeColor,
        )
        overlayView.showTransientMessage(getString(R.string.switched_to, item.name), 2200L)
        if (gatewayClient.isConnected) {
            gatewayClient.sendSetProfile(item.id)
        }
    }

    /**
     * The settings let the character shine through (A-M13). [amount] goes from 0, the main screen, to 1: then she stands still
     * and out of focus behind them, and neither she nor the clock is drawn again and again.
     */
    private fun showBehindSettings(amount: Float) {
        if (standsStill != (amount >= 1f)) {
            standsStill = !standsStill
            avatarController.setRenderingActive(isActivityResumed && !standsStill)
        }
        overlayView.alpha = 1f - amount
        overlayView.visibility = if (standsStill) View.INVISIBLE else View.VISIBLE
        statusRing.shown = 1f - amount
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            val blur = 7.5f * resources.displayMetrics.density * amount
            characterStage.setRenderEffect(if (blur < 0.5f) null else RenderEffect.createBlurEffect(blur, blur, Shader.TileMode.CLAMP))
        }
    }

    private fun openSettings() {
        if (settingsOpen) return
        wakeHandler.removeCallbacks(longPressPurrRunnable)
        wakeHandler.removeCallbacks(holdDatePickerRunnable)
        wakeHandler.removeCallbacks(holdBatteryPickerRunnable)
        if (characterPickerView.isShowing) characterPickerView.dismiss()
        stopPurrInteraction()
        stopRecordingIfNeeded()
        settingsOpen = true
        SettingsDialog.show(
            context = this,
            currentUrl = gatewayUrl,
            currentRemoteUrl = remoteGatewayUrl,
            hasAccessToken = accessToken.isNotBlank(),
            forceRemote = forceRemoteWss,
            connectionProvider = {
                SettingsDialog.ConnectionNow(gatewayClient.isConnected, gatewayClient.isConnected && gatewayClient.isUsingRemote)
            },
            currentProfileId = currentProfileId,
            profiles = availableProfiles,
            currentEngine = currentEngine,
            languageProvider = { currentLanguageMode },
            pushToTalk = pushToTalkMode,
            telemetryProvider = { watchSensorMonitor.currentSnapshot() },
            hasSensorPermission = watchSensorMonitor.hasHeartRatePermission(),
            affectionTitle = currentAffectionTitle(),
            faceCacheManager = faceCacheManager,
            activeGatewayWsUrl = activeSyncUrl(),
            onRefreshTelemetry = {
                if (requestSensorPermissionsIfNeeded()) {
                    watchSensorMonitor.forceRefreshHeartRate()
                }
            },
            onSelectProfile = { pid ->
                val found = availableProfiles.firstOrNull { it.id == pid }
                if (found != null) {
                    selectProfileByItem(found)
                } else {
                    val switched = pid != currentProfileId
                    currentProfileId = pid
                    if (switched) resetTransientStateOnProfileSwitch()
                    avatarController.setAvatarTheme(pid)
                    vibrateLight()
                    if (gatewayClient.isConnected) {
                        gatewayClient.sendSetProfile(pid)
                    }
                }
            },
            onSaveConnection = { newLan, newRemote, forceRemote ->
                saveConnectionSettings(newLan, newRemote, forceRemote).also { saved ->
                    if (saved) {
                        connectGateway()
                        val modeMsg = getString(if (forceRemoteWss) R.string.connecting_remote else R.string.reconnecting)
                        overlayView.showTransientMessage(modeMsg)
                    }
                }
            },
            onOpenPairing = { openPairing() },
            onToggleLanguage = { lang -> applyLanguageMode(lang) },
            onTogglePtt = { ptt -> savePttMode(ptt) },
            onSendTestPrompt = { prompt ->
                if (gatewayClient.isConnected) {
                    gatewayClient.sendText(prompt)
                } else {
                    overlayView.showTransientMessage(getString(R.string.gateway_not_connected))
                }
            },
            onResetConversation = {
                resetTransientStateOnProfileSwitch()
                vibrateLight()
                if (gatewayClient.isConnected) {
                    gatewayClient.sendText("/reset")
                    overlayView.showTransientMessage(getString(R.string.clearing_conversation)) // the Gateway says when it is done, an older one with a subtitle that would be gone behind a longer message
                } else {
                    overlayView.showTransientMessage(getString(R.string.gateway_not_connected))
                }
            },
            onFade = { amount -> if (!pairingOpen) showBehindSettings(amount) },
            onDismiss = {
                settingsOpen = false
                if (!pairingOpen) showBehindSettings(0f)
                overlayView.invalidate()
            },
        )
    }

    // ---------------- Long-Press Purr Haptics & Wrist-Shake Dizzy ----------------

    private fun startPurrInteraction() {
        if (settingsOpen || recorder.isRecording) return
        if (currentStatus != BotStatus.IDLE && currentStatus != BotStatus.OFFLINE) return
        isPurringActive = true
        avatarController.setPurring(true)
        wakeHandler.removeCallbacks(purrHapticTickRunnable)
        wakeHandler.post(purrHapticTickRunnable)
    }

    private fun stopPurrInteraction() {
        wakeHandler.removeCallbacks(longPressPurrRunnable)
        wakeHandler.removeCallbacks(purrHapticTickRunnable)
        if (!isPurringActive) return
        isPurringActive = false
        avatarController.setPurring(false)
        try {
            getVibrator()?.cancel()
        } catch (_: Throwable) {}
    }

    private fun emitSoftPurrPulse() {
        try {
            val vib = getVibrator() ?: return
            val isCat = currentPurrStyle == "cat"
            // Prefer Wear OS ultra-delicate mechanical tick primitives (3-4x softer than notification buzz!)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S &&
                vib.areAllPrimitivesSupported(VibrationEffect.Composition.PRIMITIVE_LOW_TICK)
            ) {
                val comp = VibrationEffect.startComposition()
                if (isCat) {
                    // Feather-light triple micro-tick cat purr
                    comp.addPrimitive(VibrationEffect.Composition.PRIMITIVE_LOW_TICK, 0.18f, 0)
                    comp.addPrimitive(VibrationEffect.Composition.PRIMITIVE_LOW_TICK, 0.24f, 65)
                    comp.addPrimitive(VibrationEffect.Composition.PRIMITIVE_LOW_TICK, 0.16f, 65)
                } else {
                    // Soft gentle double-beat heartbeat
                    comp.addPrimitive(VibrationEffect.Composition.PRIMITIVE_LOW_TICK, 0.24f, 0)
                    comp.addPrimitive(VibrationEffect.Composition.PRIMITIVE_LOW_TICK, 0.15f, 125)
                }
                vib.vibrate(comp.compose())
                return
            }
            // Fallback: ultra-short 12-15ms micro-pulses at low amplitude (never ramps into a harsh buzz)
            val effect = if (vib.hasAmplitudeControl()) {
                if (isCat) {
                    VibrationEffect.createWaveform(
                        longArrayOf(0L, 14L, 65L, 16L, 65L, 12L),
                        intArrayOf(0, 16, 0, 22, 0, 14),
                        -1,
                    )
                } else {
                    VibrationEffect.createWaveform(
                        longArrayOf(0L, 15L, 120L, 12L),
                        intArrayOf(0, 22, 0, 14),
                        -1,
                    )
                }
            } else {
                VibrationEffect.createOneShot(12L, VibrationEffect.DEFAULT_AMPLITUDE)
            }
            vib.vibrate(effect)
        } catch (_: Throwable) {}
    }

    private fun vibratePickerDetent(strong: Boolean = false) {
        try {
            val vib = getVibrator() ?: return
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S &&
                vib.areAllPrimitivesSupported(VibrationEffect.Composition.PRIMITIVE_LOW_TICK)
            ) {
                val scale = if (strong) 0.42f else 0.24f
                vib.vibrate(
                    VibrationEffect.startComposition()
                        .addPrimitive(VibrationEffect.Composition.PRIMITIVE_LOW_TICK, scale, 0)
                        .compose()
                )
                return
            }
            val effect = if (vib.hasAmplitudeControl()) {
                VibrationEffect.createOneShot(if (strong) 18L else 10L, if (strong) 42 else 22)
            } else {
                VibrationEffect.createOneShot(12L, VibrationEffect.DEFAULT_AMPLITUDE)
            }
            vib.vibrate(effect)
        } catch (_: Throwable) {}
    }

    private fun vibrateDizzy() {
        try {
            val vib = getVibrator() ?: return
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S &&
                vib.areAllPrimitivesSupported(VibrationEffect.Composition.PRIMITIVE_LOW_TICK)
            ) {
                val comp = VibrationEffect.startComposition()
                    .addPrimitive(VibrationEffect.Composition.PRIMITIVE_LOW_TICK, 0.32f, 0)
                    .addPrimitive(VibrationEffect.Composition.PRIMITIVE_LOW_TICK, 0.24f, 80)
                    .addPrimitive(VibrationEffect.Composition.PRIMITIVE_LOW_TICK, 0.18f, 80)
                    .compose()
                vib.vibrate(comp)
                return
            }
            val effect = if (vib.hasAmplitudeControl()) {
                VibrationEffect.createWaveform(
                    longArrayOf(0L, 18L, 70L, 16L, 70L, 14L),
                    intArrayOf(0, 32, 0, 24, 0, 18),
                    -1,
                )
            } else {
                VibrationEffect.createWaveform(longArrayOf(0L, 18L, 70L, 16L), -1)
            }
            vib.vibrate(effect)
        } catch (_: Throwable) {}
    }

    private fun registerShakeDetector() {
        if (shakeListenerRegistered) return
        val sm = sensorManager ?: return
        val acc = accelerometer ?: return
        gravInit = false
        shakePeakCount = 0
        try {
            sm.registerListener(this, acc, SensorManager.SENSOR_DELAY_UI)
            shakeListenerRegistered = true
        } catch (_: Throwable) {}
    }

    private fun unregisterShakeDetector() {
        if (!shakeListenerRegistered) return
        try {
            sensorManager?.unregisterListener(this)
        } catch (_: Throwable) {}
        shakeListenerRegistered = false
        shakePeakCount = 0
    }

    override fun onAccuracyChanged(sensor: Sensor?, accuracy: Int) = Unit

    override fun onSensorChanged(event: SensorEvent?) {
        if (event == null || event.sensor.type != Sensor.TYPE_ACCELEROMETER) return
        if (settingsOpen || characterPickerView.isShowing || isPurringActive || recorder.isRecording || player.isPlayingOrQueued) return
        if (currentStatus == BotStatus.LISTENING || currentStatus == BotStatus.THINKING || currentStatus == BotStatus.SPEAKING) return

        val x = event.values[0]
        val y = event.values[1]
        val z = event.values[2]
        if (!gravInit) {
            gravX = x
            gravY = y
            gravZ = z
            gravInit = true
            return
        }
        // High-pass filter isolates linear wrist shake from static 9.8 m/s² gravity
        gravX = 0.80f * gravX + 0.20f * x
        gravY = 0.80f * gravY + 0.20f * y
        gravZ = 0.80f * gravZ + 0.20f * z
        val lx = x - gravX
        val ly = y - gravY
        val lz = z - gravZ
        val mag = sqrt(lx * lx + ly * ly + lz * lz)
        if (mag < 13.0f) return

        val now = SystemClock.uptimeMillis()
        if (now - lastDizzyTriggerMs < 6000L) return
        if (now - lastShakePeakMs < 115L) return

        if (shakePeakCount == 0 || now - firstShakePeakMs > 1100L) {
            shakePeakCount = 1
            firstShakePeakMs = now
        } else {
            // Require clear directional reversal (back-and-forth wrist shake) or strong peak so arm raise never misfires
            val dot = lx * lastPeakX + ly * lastPeakY + lz * lastPeakZ
            if (dot < -12f || mag >= 17.5f) {
                shakePeakCount += 1
            } else {
                return
            }
        }
        lastShakePeakMs = now
        lastPeakX = lx
        lastPeakY = ly
        lastPeakZ = lz

        if (shakePeakCount >= 3) {
            shakePeakCount = 0
            lastDizzyTriggerMs = now
            performDizzy()
        }
    }

    private fun performDizzy() {
        val willVoiceReply = gatewayClient.isConnected
        avatarController.triggerDizzy(if (willVoiceReply) 4800L else 3400L)
        vibrateDizzy()
        overlayView.clearWords()
        if (willVoiceReply) {
            // Let the real AI voice reply drive the synced caption instead of flashing a duplicate hardcoded line
            updateKeepScreenOn(extraGraceMs = 4500L)
            gatewayClient.sendShake(voiceReply = true)
        } else {
            val isGemini = currentProfileId.equals("gemini", ignoreCase = true)
            val caption = getString(if (isGemini) R.string.dizzy_cat else R.string.dizzy)
            overlayView.showLiveCue(caption) // she says this, it is not a message
            overlayView.scheduleSubtitleFadeAfterAudio(3200L)
        }
    }

    @Suppress("DEPRECATION")
    private fun getVibrator(): Vibrator? = try {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            (getSystemService(Context.VIBRATOR_MANAGER_SERVICE) as VibratorManager).defaultVibrator
        } else {
            getSystemService(Context.VIBRATOR_SERVICE) as Vibrator
        }
    } catch (_: Throwable) {
        null
    }

    private fun vibrateLight() {
        try {
            getVibrator()?.vibrate(VibrationEffect.createOneShot(25L, VibrationEffect.DEFAULT_AMPLITUDE))
        } catch (_: Throwable) {}
    }

    // ---------------- GatewayListener ----------------

    override fun onConnectionChanged(connected: Boolean) {
        runOnUiThread {
            if (connected) {
                authRejected = false
                replacedByAnotherWatch = false
                faceCacheManager.activeGatewayWsUrl = activeSyncUrl()
                faceCacheManager.clearMissingCacheOnReconnect()
            }
            // What was going on belongs to the connection before. A recording would go on without anybody listening,
            // and nothing would ever say that the answer has ended: what is here of it is still spoken.
            val cutOff = recorder.isRecording
            recorder.stop()
            if (player.isPlayingOrQueued) player.enqueueEndOfTurn()
            pendingIdleAfterPlayback = false
            currentStatus = if (connected) BotStatus.IDLE else BotStatus.OFFLINE
            avatarController.setBotStatus(currentStatus)
            overlayView.setStatus(currentStatus, currentEngine)
            refreshConnectionPrompt()
            updateKeepScreenOn()
            if (cutOff) overlayView.showResult(getString(R.string.recording_not_sent))
            if (connected && this::watchSensorMonitor.isInitialized) {
                pushTelemetryIfNeeded(watchSensorMonitor.currentSnapshot(), force = true)
            }
        }
    }

    override fun onStatusChanged(status: BotStatus, engine: String) {
        runOnUiThread {
            if (engine.isNotBlank()) currentEngine = engine
            if (status == BotStatus.THINKING || status == BotStatus.LISTENING) {
                turnHasAudioCues = false
                pendingIdleAfterPlayback = false
            }
            // Keep SPEAKING status & subtitles alive until WatchAudioPlayer genuinely finishes draining!
            if (status == BotStatus.IDLE && player.isPlayingOrQueued) {
                pendingIdleAfterPlayback = true
                updateKeepScreenOn()
                return@runOnUiThread
            }
            pendingIdleAfterPlayback = false
            currentStatus = status
            avatarController.setBotStatus(status)
            overlayView.setStatus(status, currentEngine)
            updateKeepScreenOn()
        }
    }

    override fun onProfilesListUpdated(profiles: List<WatchProfileItem>) {
        runOnUiThread {
            availableProfiles = profiles
            persistCachedProfiles(profiles)
        }
    }

    override fun onProfileChanged(
        profileId: String,
        name: String,
        badge: String,
        avatarId: String,
        engine: String,
        languageMode: String,
        themeColor: String,
        purrStyle: String,
    ) {
        runOnUiThread {
            val changed = currentProfileId != profileId
            if (changed && recorder.isRecording) { // it was meant for the one before
                cancelRecordingWithoutSending()
                recordingDroppedAtMs = SystemClock.uptimeMillis()
            }
            currentProfileId = profileId
            currentProfileName = name
            currentProfileBadge = badge
            currentThemeColor = themeColor
            currentPurrStyle = purrStyle
            currentLanguageMode = spokenLanguage(languageMode).id
            if (engine.isNotBlank()) currentEngine = engine
            getSharedPreferences(PREFS_NAME, MODE_PRIVATE).edit().putString(KEY_LAST_PROFILE, profileId).apply()
            if (changed) {
                resetTransientStateOnProfileSwitch()
            }
            avatarController.setThemeColor(themeColor)
            avatarController.setAvatarTheme(avatarId)
            overlayView.setProfile(
                badge = badge,
                engine = currentEngine,
                themeColorHex = themeColor,
            )
            if (changed) {
                vibrateLight()
                val notSent = recordingDroppedAtMs > 0L && SystemClock.uptimeMillis() - recordingDroppedAtMs < 3000L
                val switched = if (notSent) R.string.switched_to_not_sent else R.string.switched_to
                val message = if (profileId.isBlank()) name else getString(switched, name)
                if (notSent) overlayView.showResult(message) else overlayView.showTransientMessage(message, 2200L)
            }
        }
    }

    private fun activeSyncUrl(): String =
        gatewayClient.activeUrl.ifBlank { if (forceRemoteWss && remoteGatewayUrl.isNotBlank()) remoteGatewayUrl else gatewayUrl.ifBlank { remoteGatewayUrl } }

    override fun onWelcomeRigs(rigs: Map<String, Long>) {
        val url = activeSyncUrl()
        rigSyncManager.syncFromWelcomeRigs(url, rigs)
        faceCacheManager.activeGatewayWsUrl = url
        faceCacheManager.updateRigVersions(rigs)
    }

    override fun onRigUpdated(avatarId: String, version: Long) {
        val url = activeSyncUrl()
        rigSyncManager.syncRig(url, avatarId, expectedVersion = version, force = true)
        faceCacheManager.activeGatewayWsUrl = url
        faceCacheManager.onRigUpdated(avatarId, version)
    }

    override fun onRigDeleted(avatarId: String) {
        rigSyncManager.clearLocalRig(avatarId)
        faceCacheManager.onRigDeleted(avatarId)
    }

    override fun onRemoteConfigSynced(remoteUrl: String, accessToken: String?) {
        runOnUiThread {
            saveRemoteConfigFromPush(remoteUrl, accessToken)
            vibrateLight()
            val detail = when {
                accessToken != null && remoteUrl.isNotBlank() -> R.string.synced_address_and_key
                accessToken != null -> R.string.synced_key
                else -> R.string.synced_address
            }
            overlayView.showTransientMessage(getString(detail), 3000L)
            connectGateway()
        }
    }

    override fun onAuthFailed() {
        runOnUiThread {
            authRejected = true
            refreshConnectionPrompt()
            overlayView.showResult(getString(R.string.key_rejected))
        }
    }

    override fun onReplacedByAnotherWatch() {
        runOnUiThread {
            replacedByAnotherWatch = true
            refreshConnectionPrompt()
            overlayView.showTransientMessage(getString(R.string.replaced_by_another), 4500L) // does not wait for the screen: raising the wrist connects this one again
        }
    }

    override fun onEmotion(emotion: AvatarEmotion) {
        runOnUiThread {
            // Ignore transient emotions broadcast while WatchBot is in background (e.g. Web Console chats)
            if (!isActivityResumed && !player.isPlayingOrQueued) return@runOnUiThread
            val hold = when (emotion) {
                AvatarEmotion.SHY -> 3000L
                AvatarEmotion.HAPPY -> 4800L
                AvatarEmotion.EXCITED -> 5500L
                AvatarEmotion.SURPRISED -> 4200L
                AvatarEmotion.THINKING -> 4500L
                AvatarEmotion.DIZZY -> 3200L
                AvatarEmotion.NEUTRAL -> 0L
            }
            avatarController.setEmotion(emotion, holdMs = hold)
        }
    }

    override fun onSubtitle(text: String, append: Boolean, final: Boolean, system: Boolean) {
        runOnUiThread {
            if (system) {
                overlayView.showResult(text)
                return@runOnUiThread
            }
            // Once synced per-sentence audio cues are active for this turn, let WatchAudioPlayer drive captions!
            if (turnHasAudioCues || player.isPlayingOrQueued) return@runOnUiThread
            overlayView.updateSubtitle(text, append, final)
        }
    }

    override fun onAudioStart(sampleRate: Int) {
        turnHasAudioCues = false
        pendingIdleAfterPlayback = false
        player.start(sampleRate)
        runOnUiThread { updateKeepScreenOn() }
    }

    override fun onAudioCue(text: String) {
        if (text.isNotBlank()) {
            turnHasAudioCues = true
            player.enqueueCue(text)
        }
    }

    override fun onAudioChunk(pcmBytes: ByteArray) {
        player.enqueue(pcmBytes)
    }

    override fun onAudioEnd() {
        player.enqueueEndOfTurn()
    }

    override fun onClearAudio() {
        turnHasAudioCues = false
        pendingIdleAfterPlayback = false
        player.clear()
        runOnUiThread {
            overlayView.scheduleSubtitleFadeAfterAudio(800L)
            keepAwakeUntilMs = 0L
            updateKeepScreenOn()
        }
    }

    override fun onRemotePet(x: Float, y: Float) {
        runOnUiThread {
            if (!isActivityResumed) return@runOnUiThread
            avatarController.triggerPet(x, y)
            vibrateLight()
        }
    }

    override fun onTelemetryBadge(text: String) {
        runOnUiThread {
            if (!isActivityResumed && !player.isPlayingOrQueued) return@runOnUiThread
            overlayView.showTelemetryBadge(text)
        }
    }

    private fun currentAffectionTitle(): String {
        val st = affectionByProfile[currentProfileId] ?: return ""
        return st.third.trim()
    }

    override fun onAffectionCleared(profileId: String) {
        runOnUiThread {
            affectionByProfile.remove(profileId)
        }
    }

    override fun onAffectionUpdated(
        profileId: String,
        level: Int,
        score: Int,
        title: String,
        delta: Int,
        leveledUp: Boolean,
    ) {
        runOnUiThread {
            affectionByProfile[profileId] = Triple(level, score, title)
            if (profileId != currentProfileId || delta == 0) return@runOnUiThread
            if (!isActivityResumed && !player.isPlayingOrQueued) return@runOnUiThread
            val named = leveledUp && title.isNotBlank()
            val badgeText = when {
                named -> title
                leveledUp -> getString(R.string.affection_stage, level)
                delta > 0 -> getString(R.string.affection_change, "+$delta")
                else -> getString(R.string.affection_change, "$delta")
            }
            overlayView.showTelemetryBadge(badgeText, if (leveledUp) 5200L else 3200L, if (named) getString(R.string.affection_up) else "")
        }
    }

    override fun onAddressRefused(why: Int) = onError(getString(why))

    override fun onError(message: String) {
        runOnUiThread {
            overlayView.showResult(message)
            // Nothing more comes after half an answer, and it would be there again once the message has gone
            if (!player.isPlayingOrQueued) overlayView.scheduleSubtitleFadeAfterAudio(3200L)
        }
    }
}
