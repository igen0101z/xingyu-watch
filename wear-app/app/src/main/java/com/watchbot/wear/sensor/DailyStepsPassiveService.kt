package com.watchbot.wear.sensor

import android.util.Log
import androidx.health.services.client.PassiveListenerService
import androidx.health.services.client.data.DataPointContainer
import androidx.health.services.client.data.DataType

/**
 * Lightweight Wear OS Health Services passive receiver for `DataType.STEPS_DAILY`.
 * Not a polling service: the OS only binds it briefly (~5ms) when hardware Sensor Hub
 * batches updated daily step counts, keeping background power draw near 0% while ensuring
 * 星語 always has today's real Samsung Health / Wear OS step count ready on open.
 */
class DailyStepsPassiveService : PassiveListenerService() {
    override fun onNewDataPointsReceived(dataPoints: DataPointContainer) {
        try {
            val points = dataPoints.getData(DataType.STEPS_DAILY)
            val latest = points.lastOrNull()?.value?.toInt() ?: return
            if (latest < 0) return
            Log.i("WatchSensorMonitor", "PassiveListenerService received STEPS_DAILY=$latest")
            WatchSensorMonitor.saveExternalDailySteps(applicationContext, latest)
        } catch (t: Throwable) {
            Log.w("WatchSensorMonitor", "PassiveListenerService parse error: ${t.message}")
        }
    }
}
