package com.watchbot.wear.sensor

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.hardware.Sensor
import android.hardware.SensorEvent
import android.hardware.SensorEventListener
import android.hardware.SensorManager
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.Log
import androidx.core.content.ContextCompat
import androidx.health.services.client.HealthServices
import androidx.health.services.client.PassiveMonitoringClient
import androidx.health.services.client.data.DataType
import androidx.health.services.client.data.PassiveListenerConfig
import java.lang.ref.WeakReference
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

data class TelemetrySnapshot(
    val heartRate: Int? = null,
    val heartRateAgeSec: Int? = null,
    val steps: Int? = null,
    val battery: Int? = null,
    val measuringHr: Boolean = false,
)

/** As long as the Gateway takes it for the heart rate of now (`HR_FRESH_SEC`). */
private const val HR_FRESH_MS = 900_000L

/** How many seconds ago it was measured, or null when that is too long ago to be told as the heart rate of now (C-60). */
internal fun heartRateAgeSec(measuredAtMs: Long, nowMs: Long): Int? =
    (nowMs - measuredAtMs).takeIf { it in 0..HR_FRESH_MS }?.let { (it / 1000L).toInt() }

/**
 * Zero-background-drain Galaxy Watch 8 telemetry monitor:
 * - Heart Rate: foreground one-shot burst via `Sensor.TYPE_HEART_RATE` (stops PPG green LED the moment
 *   one valid BPM sample arrives or after 15s timeout; cached for 90s; immediately stopped onPause/onStop).
 * - Today's Steps: Wear OS Health Services `DataType.STEPS_DAILY` delivered passively via
 *   `DailyStepsPassiveService` (hardware Sensor Hub batch delivery, ~0% battery cost) + foreground
 *   `flushAsync()` + foreground hardware `Sensor.TYPE_STEP_COUNTER` fallback.
 * - Wear OS 6 (API 36+) compliant: uses `android.permission.health.READ_HEART_RATE` on API >= 36
 *   and `Manifest.permission.BODY_SENSORS` on API <= 35, plus `ACTIVITY_RECOGNITION`.
 */
class WatchSensorMonitor(
    private val context: Context,
    private val onSnapshotChanged: (TelemetrySnapshot) -> Unit,
) {
    companion object {
        private const val TAG = "WatchSensorMonitor"
        private const val PREFS_NAME = "watchbot_telemetry_prefs"
        private const val KEY_DAY = "steps_day"
        private const val KEY_DAILY_STEPS = "steps_daily_cached"
        private const val KEY_DAILY_IS_HS = "steps_daily_from_hs"
        private const val KEY_BOOT_BASELINE = "steps_boot_baseline"
        private const val KEY_LAST_RAW_COUNTER = "steps_last_raw"

        private const val HR_CACHE_TTL_MS = 90_000L
        private const val HR_BURST_TIMEOUT_MS = 15_000L
        const val PERM_READ_HEART_RATE = "android.permission.health.READ_HEART_RATE"

        @Volatile
        private var activeInstanceRef: WeakReference<WatchSensorMonitor>? = null

        fun heartRatePermission(): String =
            if (Build.VERSION.SDK_INT >= 36) PERM_READ_HEART_RATE else Manifest.permission.BODY_SENSORS

        fun requiredPermissions(): Array<String> = arrayOf(
            heartRatePermission(),
            Manifest.permission.ACTIVITY_RECOGNITION,
        )

        private fun todayKey(): String = SimpleDateFormat("yyyy-MM-dd", Locale.US).format(Date())

        fun saveExternalDailySteps(context: Context, steps: Int) {
            if (steps < 0) return
            context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
                .edit()
                .putString(KEY_DAY, todayKey())
                .putInt(KEY_DAILY_STEPS, steps)
                .putBoolean(KEY_DAILY_IS_HS, true)
                .apply()
            activeInstanceRef?.get()?.onExternalDailyStepsReceived(steps)
        }
    }

    private val mainHandler = Handler(Looper.getMainLooper())
    private val mainExecutor = ContextCompat.getMainExecutor(context)
    private val sensorManager: SensorManager? =
        context.getSystemService(Context.SENSOR_SERVICE) as? SensorManager
    private val heartRateSensor: Sensor? = sensorManager?.getDefaultSensor(Sensor.TYPE_HEART_RATE)
    private val stepCounterSensor: Sensor? = sensorManager?.getDefaultSensor(Sensor.TYPE_STEP_COUNTER)
    private val passiveClient: PassiveMonitoringClient? = try {
        HealthServices.getClient(context).passiveMonitoringClient
    } catch (t: Throwable) {
        Log.w(TAG, "HealthServices unavailable: ${t.message}")
        null
    }

    private var foregroundActive = false
    private var hrRegistered = false
    private var stepFallbackRegistered = false
    private var passiveServiceRegistered = false
    private var hasHealthServicesStepsToday = false

    private var lastHeartRate: Int? = null
    private var lastHrMeasuredMs: Long = 0L // of elapsedRealtime, which also counts while the watch sleeps
    private var lastSteps: Int? = null
    private var lastBattery: Int? = null

    private val hrTimeoutRunnable = Runnable { stopHrBurst(notify = true) }

    private val hrListener = object : SensorEventListener {
        override fun onAccuracyChanged(sensor: Sensor?, accuracy: Int) = Unit

        override fun onSensorChanged(event: SensorEvent?) {
            if (event == null || event.sensor.type != Sensor.TYPE_HEART_RATE) return
            if (event.accuracy == SensorManager.SENSOR_STATUS_NO_CONTACT) return
            val bpm = event.values.firstOrNull()?.toInt() ?: return
            if (bpm !in 30..240) return
            lastHeartRate = bpm
            lastHrMeasuredMs = SystemClock.elapsedRealtime()
            Log.i(TAG, "HR burst measured: $bpm bpm")
            stopHrBurst(notify = false)
            emitSnapshot()
        }
    }

    private val stepFallbackListener = object : SensorEventListener {
        override fun onAccuracyChanged(sensor: Sensor?, accuracy: Int) = Unit

        override fun onSensorChanged(event: SensorEvent?) {
            if (event == null || event.sensor.type != Sensor.TYPE_STEP_COUNTER) return
            val rawTotal = event.values.firstOrNull()?.toLong() ?: return
            if (rawTotal < 0L) return
            if (hasHealthServicesStepsToday) {
                stopStepFallback()
                return
            }
            val computed = updateBootCounterDailySteps(rawTotal)
            if (computed != lastSteps) {
                lastSteps = computed
                Log.i(TAG, "Step counter fallback: raw=$rawTotal daily=$computed")
                emitSnapshot()
            }
        }
    }

    init {
        activeInstanceRef = WeakReference(this)
        loadCachedDailySteps()
    }

    fun hasHeartRatePermission(): Boolean =
        ContextCompat.checkSelfPermission(context, heartRatePermission()) == PackageManager.PERMISSION_GRANTED

    fun hasActivityPermission(): Boolean =
        ContextCompat.checkSelfPermission(context, Manifest.permission.ACTIVITY_RECOGNITION) == PackageManager.PERMISSION_GRANTED

    fun currentSnapshot(): TelemetrySnapshot {
        val age = lastHeartRate?.let { heartRateAgeSec(lastHrMeasuredMs, SystemClock.elapsedRealtime()) }
        return TelemetrySnapshot(
            heartRate = lastHeartRate.takeIf { age != null },
            heartRateAgeSec = age,
            steps = lastSteps,
            battery = lastBattery,
            measuringHr = hrRegistered,
        )
    }

    fun updateBattery(percent: Int) {
        val clamped = percent.coerceIn(0, 100)
        if (lastBattery != clamped) {
            lastBattery = clamped
            emitSnapshot()
        }
    }

    fun onForeground(forceHr: Boolean = false) {
        foregroundActive = true
        activeInstanceRef = WeakReference(this)
        loadCachedDailySteps()
        ensurePassiveStepsService()
        maybeStartHrBurst(force = forceHr)
    }

    fun onBackground() {
        foregroundActive = false
        stopHrBurst(notify = false)
        stopStepFallback()
    }

    fun forceRefreshHeartRate() {
        if (!foregroundActive) return
        ensurePassiveStepsService(flushNow = true)
        maybeStartHrBurst(force = true)
    }

    private fun onExternalDailyStepsReceived(steps: Int) {
        mainHandler.post {
            hasHealthServicesStepsToday = true
            stopStepFallback()
            if (lastSteps != steps) {
                lastSteps = steps
                emitSnapshot()
            }
        }
    }

    private fun maybeStartHrBurst(force: Boolean) {
        if (!foregroundActive || !hasHeartRatePermission()) return
        val sm = sensorManager ?: return
        val sensor = heartRateSensor ?: return
        val now = SystemClock.elapsedRealtime()
        if (!force && lastHeartRate != null && (now - lastHrMeasuredMs) < HR_CACHE_TTL_MS) {
            return
        }
        if (hrRegistered) return
        try {
            val ok = sm.registerListener(hrListener, sensor, SensorManager.SENSOR_DELAY_NORMAL)
            if (ok) {
                hrRegistered = true
                mainHandler.removeCallbacks(hrTimeoutRunnable)
                mainHandler.postDelayed(hrTimeoutRunnable, HR_BURST_TIMEOUT_MS)
                emitSnapshot()
            }
        } catch (t: Throwable) {
            Log.w(TAG, "HR register failed: ${t.message}")
        }
    }

    private fun stopHrBurst(notify: Boolean) {
        mainHandler.removeCallbacks(hrTimeoutRunnable)
        if (!hrRegistered) return
        try {
            sensorManager?.unregisterListener(hrListener)
        } catch (_: Throwable) {}
        hrRegistered = false
        if (notify) emitSnapshot()
    }

    private fun ensurePassiveStepsService(flushNow: Boolean = true) {
        if (!hasActivityPermission()) return
        val client = passiveClient
        if (client != null) {
            if (passiveServiceRegistered) {
                if (flushNow) triggerHealthServicesFlush(client)
            } else {
                try {
                    val capFuture = client.getCapabilitiesAsync()
                    capFuture.addListener(
                        {
                            try {
                                val caps = capFuture.get()
                                val supportsDaily = DataType.STEPS_DAILY in caps.supportedDataTypesPassiveMonitoring
                                Log.i(TAG, "HealthServices capabilities: supportsDailySteps=$supportsDaily")
                                if (supportsDaily) {
                                    val config = PassiveListenerConfig.builder()
                                        .setDataTypes(setOf(DataType.STEPS_DAILY))
                                        .build()
                                    val regFuture = client.setPassiveListenerServiceAsync(
                                        DailyStepsPassiveService::class.java,
                                        config,
                                    )
                                    regFuture.addListener(
                                        {
                                            try {
                                                regFuture.get()
                                                passiveServiceRegistered = true
                                                Log.i(TAG, "Registered DailyStepsPassiveService for STEPS_DAILY")
                                                if (flushNow) triggerHealthServicesFlush(client)
                                            } catch (t: Throwable) {
                                                Log.w(TAG, "PassiveListenerService register failed: ${t.message}")
                                            }
                                        },
                                        mainExecutor,
                                    )
                                }
                            } catch (t: Throwable) {
                                Log.w(TAG, "HealthServices capabilities failed: ${t.message}")
                            }
                            if (foregroundActive && !hasHealthServicesStepsToday) {
                                startStepFallbackForeground()
                            }
                        },
                        mainExecutor,
                    )
                } catch (t: Throwable) {
                    Log.w(TAG, "HealthServices init error: ${t.message}")
                    if (foregroundActive && !hasHealthServicesStepsToday) {
                        startStepFallbackForeground()
                    }
                }
            }
        } else if (foregroundActive && !hasHealthServicesStepsToday) {
            startStepFallbackForeground()
        }
    }

    private fun triggerHealthServicesFlush(client: PassiveMonitoringClient) {
        try {
            val flushFuture = client.flushAsync()
            flushFuture.addListener(
                {
                    try {
                        flushFuture.get()
                        Log.i(TAG, "HealthServices flushAsync completed")
                    } catch (t: Throwable) {
                        Log.d(TAG, "HealthServices flushAsync note: ${t.message}")
                    }
                },
                mainExecutor,
            )
        } catch (_: Throwable) {}
    }

    private fun startStepFallbackForeground() {
        if (!foregroundActive || stepFallbackRegistered || !hasActivityPermission()) return
        val sm = sensorManager ?: return
        val sensor = stepCounterSensor ?: return
        try {
            if (sm.registerListener(stepFallbackListener, sensor, SensorManager.SENSOR_DELAY_NORMAL)) {
                stepFallbackRegistered = true
                // Request immediate delivery of any buffered step-counter event from hardware Sensor Hub
                sm.flush(stepFallbackListener)
            }
        } catch (_: Throwable) {}
    }

    private fun stopStepFallback() {
        if (!stepFallbackRegistered) return
        try {
            sensorManager?.unregisterListener(stepFallbackListener)
        } catch (_: Throwable) {}
        stepFallbackRegistered = false
    }

    private fun loadCachedDailySteps() {
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        val savedDay = prefs.getString(KEY_DAY, "")
        val today = todayKey()
        if (savedDay == today) {
            val cached = prefs.getInt(KEY_DAILY_STEPS, -1)
            hasHealthServicesStepsToday = prefs.getBoolean(KEY_DAILY_IS_HS, false)
            if (cached >= 0) {
                lastSteps = cached
            }
        } else {
            hasHealthServicesStepsToday = false
            lastSteps = null
        }
    }

    private fun updateBootCounterDailySteps(rawTotal: Long): Int {
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        val today = todayKey()
        val savedDay = prefs.getString(KEY_DAY, "")
        val prevRaw = prefs.getLong(KEY_LAST_RAW_COUNTER, -1L)
        val savedCached = prefs.getInt(KEY_DAILY_STEPS, 0).coerceAtLeast(0)
        var baseline = prefs.getLong(KEY_BOOT_BASELINE, -1L)

        val computed = if (savedDay != today || baseline < 0L) {
            baseline = rawTotal
            0
        } else if (rawTotal < baseline || (prevRaw >= 0L && rawTotal < prevRaw)) {
            baseline = 0L
            (savedCached + rawTotal.toInt()).coerceAtLeast(savedCached)
        } else {
            maxOf(savedCached, (rawTotal - baseline).toInt().coerceAtLeast(0))
        }

        prefs.edit()
            .putString(KEY_DAY, today)
            .putLong(KEY_BOOT_BASELINE, baseline)
            .putLong(KEY_LAST_RAW_COUNTER, rawTotal)
            .putInt(KEY_DAILY_STEPS, computed)
            .putBoolean(KEY_DAILY_IS_HS, false)
            .apply()
        return computed
    }

    private fun emitSnapshot() {
        onSnapshotChanged(currentSnapshot())
    }
}
