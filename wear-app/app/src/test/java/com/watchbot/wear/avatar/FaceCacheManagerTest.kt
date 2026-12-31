package com.watchbot.wear.avatar

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class FaceCacheManagerTest {

    @Test
    fun shouldRedownloadOnlyWhenMissingOrVersionChanged() {
        // Missing disk file -> always download
        assertTrue(FaceCacheManager.shouldRedownload(cachedVersion = 3L, expectedVersion = 3L, hasDiskFile = false))
        assertTrue(FaceCacheManager.shouldRedownload(cachedVersion = null, expectedVersion = 0L, hasDiskFile = false))

        // Disk file exists and expectedVersion is unknown (0, e.g. offline) -> keep cached
        assertFalse(FaceCacheManager.shouldRedownload(cachedVersion = 5L, expectedVersion = 0L, hasDiskFile = true))

        // Disk file exists and version matches -> no redownload
        assertFalse(FaceCacheManager.shouldRedownload(cachedVersion = 5L, expectedVersion = 5L, hasDiskFile = true))

        // Disk file exists but rig version changed -> redownload
        assertTrue(FaceCacheManager.shouldRedownload(cachedVersion = 5L, expectedVersion = 6L, hasDiskFile = true))
        assertTrue(FaceCacheManager.shouldRedownload(cachedVersion = null, expectedVersion = 6L, hasDiskFile = true))
    }

    @Test
    fun safeAvatarIdSanitizesPaths() {
        assertEquals("qianwen", RigSyncManager.safeAvatarId("qianwen"))
        assertEquals("a_b", RigSyncManager.safeAvatarId("../a/b"))
        assertEquals("avatar", RigSyncManager.safeAvatarId("///"))
    }

    @Test
    fun wsUrlToHttpBaseHandlesLanAndWss() {
        assertEquals("http://192.168.1.10:18765", RigSyncManager.wsUrlToHttpBase("ws://192.168.1.10:18765/ws/watch"))
        assertEquals("https://bot.example.com", RigSyncManager.wsUrlToHttpBase("wss://bot.example.com/ws/watch"))
        assertNull(RigSyncManager.wsUrlToHttpBase(""))
    }
}
