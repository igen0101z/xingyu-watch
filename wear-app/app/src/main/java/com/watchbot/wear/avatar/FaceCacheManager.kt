package com.watchbot.wear.avatar

import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.net.Uri
import android.os.Handler
import android.os.Looper
import android.util.Log
import android.util.LruCache
import com.watchbot.wear.net.DownloadAccess
import java.io.File
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.Executors

/**
 * Downloads and caches character face thumbnails from `GET /api/rigs/{id}/face.webp` (A-M9).
 *
 * - Authenticated with the watch's token (`Authorization: Bearer` + `X-WatchBot-Token`).
 * - Stored on disk in `filesDir/faces/` alongside a `.ver` version marker so thumbnails
 *   are re-downloaded ONLY when the rig version changes.
 * - Gracefully handles missing rigs (404), older Gateways without `/face.webp`, and offline mode.
 */
class FaceCacheManager(private val context: Context, private val access: DownloadAccess) {

    companion object {
        private const val TAG = "FaceCacheManager"

        fun facesRootDir(context: Context): File = File(context.filesDir, "faces")

        fun faceFile(context: Context, avatarId: String): File =
            File(facesRootDir(context), "${RigSyncManager.safeAvatarId(avatarId)}.webp")

        fun versionFile(context: Context, avatarId: String): File =
            File(facesRootDir(context), "${RigSyncManager.safeAvatarId(avatarId)}.ver")

        fun buildFaceUrl(gatewayWsUrl: String, avatarId: String, version: Long): String? {
            val base = RigSyncManager.wsUrlToHttpBase(gatewayWsUrl) ?: return null
            val safeId = RigSyncManager.safeAvatarId(avatarId)
            val encoded = Uri.encode(safeId)
            return if (version > 0L) "$base/api/rigs/$encoded/face.webp?v=$version" else "$base/api/rigs/$encoded/face.webp"
        }

        fun shouldRedownload(cachedVersion: Long?, expectedVersion: Long, hasDiskFile: Boolean): Boolean {
            if (!hasDiskFile) return true
            if (expectedVersion <= 0L) return false
            return cachedVersion == null || cachedVersion != expectedVersion
        }
    }

    private val httpClient = DownloadAccess.client(connectSeconds = 6, readSeconds = 12)

    private val executor = Executors.newSingleThreadExecutor()
    private val mainHandler = Handler(Looper.getMainLooper())

    private val memCache = object : LruCache<String, Bitmap>(32) {}
    private val inFlight = ConcurrentHashMap.newKeySet<String>()
    // Tracks avatars that returned 404 for a specific version so we don't spam older Gateways or rigless characters
    private val missingVersions = ConcurrentHashMap<String, Long>()
    private val rigVersions = ConcurrentHashMap<String, Long>()

    @Volatile
    var activeGatewayWsUrl: String = ""

    fun updateRigVersions(rigs: Map<String, Long>) {
        val prevKeys = rigVersions.keys.toSet()
        for ((id, ver) in rigs) {
            val safe = RigSyncManager.safeAvatarId(id)
            val old = rigVersions.put(safe, ver)
            if (old != ver) {
                missingVersions.remove(safe)
            }
        }
        for (removed in prevKeys - rigs.keys.map { RigSyncManager.safeAvatarId(it) }.toSet()) {
            rigVersions.remove(removed)
        }
    }

    fun onRigUpdated(avatarId: String, version: Long) {
        val safe = RigSyncManager.safeAvatarId(avatarId)
        rigVersions[safe] = version
        missingVersions.remove(safe)
        memCache.remove(safe)
    }

    fun onRigDeleted(avatarId: String) {
        val safe = RigSyncManager.safeAvatarId(avatarId)
        rigVersions.remove(safe)
        missingVersions.remove(safe)
        memCache.remove(safe)
        executor.execute {
            runCatching { faceFile(context, safe).delete() }
            runCatching { versionFile(context, safe).delete() }
        }
    }

    fun clearMissingCacheOnReconnect() {
        missingVersions.clear()
    }

    fun getMemoryCached(avatarId: String): Bitmap? =
        memCache.get(RigSyncManager.safeAvatarId(avatarId))

    /**
     * Load a character's face bitmap asynchronously.
     * - Immediately returns the in-memory cached bitmap if already up to date.
     * - Otherwise decodes from disk cache and, if needed (missing or rig version bumped),
     *   downloads from `GET /api/rigs/{id}/face.webp` and invokes `onLoaded` on the main thread.
     */
    fun loadFace(
        avatarId: String,
        gatewayWsUrl: String = activeGatewayWsUrl,
        onLoaded: (Bitmap?) -> Unit,
    ): Bitmap? {
        val safe = RigSyncManager.safeAvatarId(avatarId)
        val expectedVer = rigVersions[safe] ?: 0L
        val mem = memCache.get(safe)
        val cachedDiskVer = readCachedVersion(safe)
        val needsFetch = shouldRedownload(cachedDiskVer, expectedVer, faceFile(context, safe).isFile)

        if (mem != null && !needsFetch) {
            return mem
        }

        executor.execute {
            // 1) Try disk cache first so UI shows cached image immediately even while offline
            val diskFile = faceFile(context, safe)
            var currentBmp: Bitmap? = mem
            if (currentBmp == null && diskFile.isFile) {
                currentBmp = runCatching { BitmapFactory.decodeFile(diskFile.absolutePath) }.getOrNull()
                if (currentBmp != null) {
                    memCache.put(safe, currentBmp)
                    val bmpToPost = currentBmp
                    mainHandler.post { onLoaded(bmpToPost) }
                }
            }

            // 2) Download only when needed & not already known missing for this version
            val diskVer = readCachedVersion(safe)
            if (!shouldRedownload(diskVer, expectedVer, diskFile.isFile && currentBmp != null)) {
                return@execute
            }
            if (missingVersions[safe] == expectedVer && missingVersions.containsKey(safe)) {
                return@execute
            }
            val url = buildFaceUrl(gatewayWsUrl, safe, expectedVer) ?: return@execute
            if (!inFlight.add(safe)) return@execute

            try {
                val bytes = fetchFaceBytes(url, safe, expectedVer) ?: return@execute
                val decoded = BitmapFactory.decodeByteArray(bytes, 0, bytes.size) ?: return@execute
                facesRootDir(context).mkdirs()
                val tmp = File(facesRootDir(context), "$safe.webp.tmp")
                tmp.writeBytes(bytes)
                if (!tmp.renameTo(diskFile)) {
                    diskFile.writeBytes(bytes)
                    tmp.delete()
                }
                versionFile(context, safe).writeText(expectedVer.toString(), Charsets.UTF_8)
                missingVersions.remove(safe)
                memCache.put(safe, decoded)
                mainHandler.post { onLoaded(decoded) }
            } catch (t: Throwable) {
                Log.w(TAG, "Face fetch failed for '$safe': ${t.message}")
            } finally {
                inFlight.remove(safe)
            }
        }
        return mem
    }

    fun shutdown() {
        executor.shutdownNow()
    }

    private fun readCachedVersion(safeId: String): Long? {
        val vf = versionFile(context, safeId)
        if (!vf.isFile) return null
        return runCatching { vf.readText(Charsets.UTF_8).trim().toLong() }.getOrNull()
    }

    private fun fetchFaceBytes(url: String, safeId: String, expectedVer: Long): ByteArray? {
        val request = access.request(url) ?: return null
        httpClient.newCall(request).execute().use { resp ->
            if (resp.code == 404) {
                // Missing rig or older Gateway without /face.webp — remember so we don't keep retrying
                missingVersions[safeId] = expectedVer
                return null
            }
            if (!resp.isSuccessful) return null
            return resp.body?.bytes()
        }
    }
}
