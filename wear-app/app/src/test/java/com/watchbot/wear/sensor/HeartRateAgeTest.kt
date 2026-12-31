package com.watchbot.wear.sensor

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

/** C-60: a heart rate from an hour ago was told as the one of now. */
class HeartRateAgeTest {

    @Test
    fun onlyWhatWasMeasuredLatelyIsTold() {
        assertEquals(0, heartRateAgeSec(measuredAtMs = 5_000L, nowMs = 5_400L))
        assertEquals(90, heartRateAgeSec(measuredAtMs = 0L, nowMs = 90_000L))
        assertEquals(900, heartRateAgeSec(measuredAtMs = 0L, nowMs = 900_000L))
        assertNull(heartRateAgeSec(measuredAtMs = 0L, nowMs = 900_001L))
    }
}
