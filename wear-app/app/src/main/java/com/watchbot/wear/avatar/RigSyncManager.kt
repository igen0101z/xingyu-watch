package com.watchbot.wear.avatar

import android.content.Context
import android.net.Uri
import android.os.Handler
import android.os.Looper
import android.util.Log
import com.watchbot.wear.net.DownloadAccess
import okhttp3.Request
import org.json.JSONObject
import java.io.File
import java.util.concurrent.Executors

/**
 * Downloads and caches 2.5D layered mesh rigs (rig.json + transparent PNG layers)
 * from the WatchBot Gateway over Wi-Fi so the user never needs ADB again after
 * installing this APK once.
 */
class RigSyncManager(
    private val context: Context,
    private val access: DownloadAccess,
    private val onRigReady: (avatarId: String, updated: Boolean) -> Unit,
    private val onRigRemoved: (avatarId: String) -> Unit,
) {
    companion object {
        private const val TAG = "RigSyncManager"
        private val KNOWN_AVATARS = listOf("qianwen", "gemini")
        private val LEGACY_AVATAR_DIRS = listOf("hajimi")

        fun safeAvatarId(raw: String): String {
            val cleaned = raw.replace(Regex("[^a-zA-Z0-9_-]+"), "_").trim('_')
            return cleaned.ifEmpty { "avatar" }
        }

        fun rigsRootDir(context: Context): File = File(context.filesDir, "rigs")

        fun avatarDir(context: Context, avatarId: String): File =
            File(rigsRootDir(context), safeAvatarId(avatarId))

        fun rigJsonFile(context: Context, avatarId: String): File =
            File(avatarDir(context, avatarId), "rig.json")

        fun hasCachedRig(context: Context, avatarId: String): Boolean =
            rigJsonFile(context, avatarId).isFile

        fun hasBundledRig(context: Context, avatarId: String): Boolean = try {
            val list = context.assets.list("rigs/${safeAvatarId(avatarId)}")
            list != null && list.contains("rig.json")
        } catch (_: Throwable) {
            false
        }

        fun hasAnyRig(context: Context, avatarId: String): Boolean =
            hasCachedRig(context, avatarId) || hasBundledRig(context, avatarId)

        /**
         * Convert a WebSocket URL such as "ws://192.168.1.102:18765/ws/watch"
         * or "wss://bot.example.com/ws/watch" into its HTTP(S) Gateway base URL.
         */
        fun wsUrlToHttpBase(wsUrl: String): String? {
            val trimmed = wsUrl.trim()
            if (trimmed.isEmpty()) return null
            val httpUrl = when {
                trimmed.startsWith("wss://", ignoreCase = true) -> "https://" + trimmed.substring(6)
                trimmed.startsWith("ws://", ignoreCase = true) -> "http://" + trimmed.substring(5)
                trimmed.startsWith("https://", ignoreCase = true) ||
                    trimmed.startsWith("http://", ignoreCase = true) -> trimmed
                else -> return null
            }
            val cleaned = httpUrl
                .substringBefore('?')
                .substringBefore('#')
                .replace(Regex("/ws/(watch|monitor)/?$", RegexOption.IGNORE_CASE), "")
                .trimEnd('/')
            return cleaned.ifEmpty { null }
        }
    }

    private val httpClient = DownloadAccess.client(connectSeconds = 8, readSeconds = 25)

    private val executor = Executors.newSingleThreadExecutor()
    private val mainHandler = Handler(Looper.getMainLooper())

    init {
        cleanupLegacyAvatarCaches()
    }

    /** C-18: Remove old `rigs/hajimi` cache folder on upgraded watches so stale assets don't waste storage. */
    fun cleanupLegacyAvatarCaches() {
        executor.execute {
            for (legacyId in LEGACY_AVATAR_DIRS) {
                val legacyDir = avatarDir(context, legacyId)
                if (legacyDir.exists()) {
                    deleteDirQuietly(legacyDir)
                    Log.i(TAG, "Removed legacy cached rig directory '$legacyId'")
                }
            }
        }
    }

    fun syncFromWelcomeRigs(gatewayWsUrl: String, remoteRigs: Map<String, Long>) {
        // Sync every rig present on the Gateway
        for ((avatarId, remoteVersion) in remoteRigs) {
            syncRig(gatewayWsUrl, avatarId, expectedVersion = remoteVersion, force = false)
        }
        // Remove local OTA cache for known avatars deleted on the Gateway while watch was offline
        for (known in KNOWN_AVATARS) {
            if (!remoteRigs.containsKey(known) && hasCachedRig(context, known)) {
                clearLocalRig(known)
            }
        }
    }

    fun syncRig(
        gatewayWsUrl: String,
        avatarId: String,
        expectedVersion: Long = 0L,
        force: Boolean = false,
    ) {
        val safeId = safeAvatarId(avatarId)
        val baseUrl = wsUrlToHttpBase(gatewayWsUrl) ?: return

        executor.execute {
            try {
                if (!force && expectedVersion > 0L && isLocalRigUpToDate(safeId, expectedVersion)) {
                    mainHandler.post { onRigReady(safeId, false) }
                    return@execute
                }

                val metaUrl = "$baseUrl/api/rigs/${Uri.encode(safeId)}"
                val metaBody = fetchString(metaUrl) ?: return@execute
                val rootJson = JSONObject(metaBody)
                val exists = rootJson.optBoolean("exists", false)
                val rigObj = rootJson.optJSONObject("rig")
                if (!exists || rigObj == null) {
                    val hadLocal = hasCachedRig(context, safeId)
                    deleteDirQuietly(avatarDir(context, safeId))
                    if (hadLocal) {
                        mainHandler.post { onRigRemoved(safeId) }
                    }
                    return@execute
                }

                val remoteVersion = rigObj.optLong("version", 0L)
                if (!force && remoteVersion > 0L && isLocalRigUpToDate(safeId, remoteVersion)) {
                    mainHandler.post { onRigReady(safeId, false) }
                    return@execute
                }

                val layers = rigObj.optJSONArray("layers") ?: return@execute
                if (layers.length() == 0) return@execute

                // Stage all files in a temp directory so a mid-download Wi-Fi drop never corrupts an active rig
                val rootDir = rigsRootDir(context).apply { mkdirs() }
                val tmpDir = File(rootDir, "${safeId}_tmp_${System.currentTimeMillis()}")
                tmpDir.mkdirs()

                try {
                    val seenFiles = HashSet<String>()
                    for (i in 0 until layers.length()) {
                        val layerObj = layers.optJSONObject(i) ?: continue
                        val fileName = layerObj.optString("file", "").trim()
                        if (fileName.isEmpty() || !seenFiles.add(fileName)) continue
                        val safeFile = File(fileName).name
                        val assetUrl = "$baseUrl/api/rigs/${Uri.encode(safeId)}/assets/${Uri.encode(safeFile)}?v=$remoteVersion"
                        val pngBytes = fetchBytes(assetUrl)
                            ?: throw IllegalStateException("Failed downloading layer $safeFile")
                        File(tmpDir, safeFile).writeBytes(pngBytes)
                    }

                    File(tmpDir, "rig.json").writeText(rigObj.toString(), Charsets.UTF_8)

                    val finalDir = avatarDir(context, safeId)
                    val backupDir = File(rootDir, "${safeId}_old")
                    deleteDirQuietly(backupDir)
                    if (finalDir.exists()) {
                        if (!finalDir.renameTo(backupDir)) {
                            deleteDirQuietly(finalDir)
                        }
                    }
                    if (!tmpDir.renameTo(finalDir)) {
                        // Fallback copy if rename across dirs fails
                        tmpDir.copyRecursively(finalDir, overwrite = true)
                        deleteDirQuietly(tmpDir)
                    }
                    deleteDirQuietly(backupDir)

                    Log.i(TAG, "OTA rig synced for '$safeId' v$remoteVersion (${seenFiles.size} layers)")
                    mainHandler.post { onRigReady(safeId, true) }
                } catch (t: Throwable) {
                    deleteDirQuietly(tmpDir)
                    throw t
                }
            } catch (t: Throwable) {
                Log.w(TAG, "Rig sync failed for '$safeId': ${t.message}")
            }
        }
    }

    fun clearLocalRig(avatarId: String) {
        val safeId = safeAvatarId(avatarId)
        executor.execute {
            val dir = avatarDir(context, safeId)
            val existed = dir.exists()
            deleteDirQuietly(dir)
            if (existed) {
                Log.i(TAG, "Cleared local cached rig for '$safeId'")
            }
            mainHandler.post { onRigRemoved(safeId) }
        }
    }

    fun shutdown() {
        executor.shutdownNow()
    }

    private fun isLocalRigUpToDate(safeId: String, expectedVersion: Long): Boolean {
        val rigFile = rigJsonFile(context, safeId)
        if (!rigFile.isFile) return false
        return try {
            val obj = JSONObject(rigFile.readText(Charsets.UTF_8))
            if (obj.optLong("version", -1L) != expectedVersion) return false
            val dir = avatarDir(context, safeId)
            val layers = obj.optJSONArray("layers") ?: return false
            if (layers.length() == 0) return false
            for (i in 0 until layers.length()) {
                val fn = layers.optJSONObject(i)?.optString("file", "")?.trim().orEmpty()
                if (fn.isEmpty() || !File(dir, File(fn).name).isFile) return false
            }
            true
        } catch (_: Throwable) {
            false
        }
    }

    private fun authorizedRequest(url: String): Request =
        access.request(url) ?: throw IllegalStateException("Not an address of the Gateway this watch is paired with")

    private fun fetchString(url: String): String? {
        httpClient.newCall(authorizedRequest(url)).execute().use { resp ->
            if (!resp.isSuccessful) return null
            return resp.body?.string()
        }
    }

    private fun fetchBytes(url: String): ByteArray? {
        httpClient.newCall(authorizedRequest(url)).execute().use { resp ->
            if (!resp.isSuccessful) return null
            return resp.body?.bytes()
        }
    }

    private fun deleteDirQuietly(dir: File) {
        try {
            if (dir.exists()) dir.deleteRecursively()
        } catch (_: Throwable) {}
    }
}
