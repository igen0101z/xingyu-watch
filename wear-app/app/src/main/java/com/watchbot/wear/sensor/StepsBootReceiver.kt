package com.watchbot.wear.sensor

import android.Manifest
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.util.Log
import androidx.core.content.ContextCompat
import androidx.health.services.client.HealthServices
import androidx.health.services.client.data.DataType
import androidx.health.services.client.data.PassiveListenerConfig

/**
 * One-shot boot receiver (runs once on watch reboot only, 0% daily battery impact).
 * Re-registers `DailyStepsPassiveService` with Wear OS Health Services so daily step counts
 * never reset to 0 after a watch reboot even if the user hasn't opened 星語 yet.
 */
class StepsBootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent?) {
        if (intent?.action != Intent.ACTION_BOOT_COMPLETED) return
        if (ContextCompat.checkSelfPermission(context, Manifest.permission.ACTIVITY_RECOGNITION) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            return
        }
        val pendingResult = goAsync()
        val executor = ContextCompat.getMainExecutor(context)
        try {
            val client = HealthServices.getClient(context).passiveMonitoringClient
            val capFuture = client.getCapabilitiesAsync()
            capFuture.addListener(
                {
                    try {
                        val caps = capFuture.get()
                        if (DataType.STEPS_DAILY in caps.supportedDataTypesPassiveMonitoring) {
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
                                        Log.i("WatchSensorMonitor", "BootReceiver re-registered STEPS_DAILY")
                                    } catch (t: Throwable) {
                                        Log.w("WatchSensorMonitor", "BootReceiver register error: ${t.message}")
                                    } finally {
                                        pendingResult.finish()
                                    }
                                },
                                executor,
                            )
                            return@addListener
                        }
                    } catch (t: Throwable) {
                        Log.w("WatchSensorMonitor", "BootReceiver capabilities error: ${t.message}")
                    }
                    pendingResult.finish()
                },
                executor,
            )
        } catch (t: Throwable) {
            Log.w("WatchSensorMonitor", "BootReceiver skipped: ${t.message}")
            pendingResult.finish()
        }
    }
}
