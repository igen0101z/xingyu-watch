package com.watchbot.wear.net

import android.os.Handler
import android.os.Looper
import android.util.Log
import androidx.annotation.StringRes
import com.watchbot.wear.R
import com.watchbot.wear.avatar.AvatarEmotion
import com.watchbot.wear.avatar.BotStatus
import com.watchbot.wear.ui.AddressEntry
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import okio.ByteString.Companion.toByteString
import org.json.JSONArray
import org.json.JSONObject

data class WatchDeviceInfo(
    val deviceId: String = "",
    val name: String = "",
    val model: String = "",
    val appVersion: String = "",
)

data class WatchProfileItem(
    val id: String,
    val name: String,
    val badge: String,
    val avatarId: String,
    val themeColor: String = "#3b82f6",
    val engine: String = "omlx",
    val languageMode: String = "zh",
    val purrStyle: String = "heartbeat",
    val modelName: String = "",
)

interface GatewayListener {
    fun onConnectionChanged(connected: Boolean)
    fun onStatusChanged(status: BotStatus, engine: String)
    fun onProfilesListUpdated(profiles: List<WatchProfileItem>)
    fun onProfileChanged(
        profileId: String,
        name: String,
        badge: String,
        avatarId: String,
        engine: String,
        languageMode: String,
        themeColor: String,
        purrStyle: String,
    )
    fun onWelcomeRigs(rigs: Map<String, Long>)
    fun onRigUpdated(avatarId: String, version: Long)
    fun onRigDeleted(avatarId: String)
    fun onEmotion(emotion: AvatarEmotion)
    /** [system]: the Gateway says this, not the character. */
    fun onSubtitle(text: String, append: Boolean, final: Boolean, system: Boolean)
    fun onAudioStart(sampleRate: Int)
    fun onAudioCue(text: String)
    fun onAudioChunk(pcmBytes: ByteArray)
    fun onAudioEnd()
    fun onClearAudio()
    fun onRemotePet(x: Float, y: Float)
    fun onTelemetryBadge(text: String)
    fun onAffectionUpdated(
        profileId: String,
        level: Int,
        score: Int,
        title: String,
        delta: Int,
        leveledUp: Boolean,
    )
    fun onAffectionCleared(profileId: String) = Unit
    fun onRemoteConfigSynced(remoteUrl: String, accessToken: String?)
    fun onAuthFailed()
    fun onReplacedByAnotherWatch()
    fun onRecordingDropped()
    fun onError(message: String)
    fun onAddressRefused(@StringRes why: Int)
}

/**
 * Auto-reconnecting OkHttp WebSocket client connecting Galaxy Watch 8 to WatchBot Gateway.
 * Supports:
 * - Both LAN (`ws://`) and External Cloudflare/NPM (`wss://`) endpoints with fast auto-failover
 * - Header-based Access Token authentication (`Authorization: Bearer` + `X-WatchBot-Token`)
 * - 15s keep-alive pings so Cloudflare Proxy's 100s idle timeout never drops the watch
 */
class GatewayClient(
    private val listener: GatewayListener,
    private val deviceInfoProvider: () -> WatchDeviceInfo = { WatchDeviceInfo() },
) {
    companion object {
        private const val TAG = "GatewayClient"
        const val DEFAULT_LAN_PORT = 18765

        private fun splitAuthorityHostPort(authority: String): Pair<String, Boolean> {
            val auth = authority.substringAfterLast('@').trim()
            if (auth.isEmpty()) return "" to false
            if (auth.startsWith("[")) {
                val end = auth.indexOf(']')
                if (end <= 0) return auth to false
                val host = auth.substring(1, end)
                val rest = auth.substring(end + 1)
                return host to (rest.startsWith(":") && rest.length > 1)
            }
            val colonIdx = auth.lastIndexOf(':')
            if (colonIdx > 0) {
                val host = auth.substring(0, colonIdx)
                val portPart = auth.substring(colonIdx + 1)
                if (portPart.isNotEmpty() && portPart.all { it.isDigit() } && ':' !in host) {
                    return host to true
                }
            }
            return auth to false
        }

        fun normalizeWsUrl(raw: String, defaultLanPort: Int = DEFAULT_LAN_PORT): String {
            val trimmed = raw.trim()
            if (trimmed.isEmpty()) return ""
            val withScheme = when {
                trimmed.startsWith("https://", ignoreCase = true) -> "wss://" + trimmed.substring(8)
                trimmed.startsWith("http://", ignoreCase = true) -> "ws://" + trimmed.substring(7)
                trimmed.startsWith("wss://", ignoreCase = true) ||
                    trimmed.startsWith("ws://", ignoreCase = true) -> trimmed
                "://" in trimmed -> return ""
                else -> {
                    val authority = trimmed.substringBefore('/').substringBefore('?').substringBefore('#')
                    val (host, hasPort) = splitAuthorityHostPort(authority)
                    if (isLanHost(host)) {
                        if (!hasPort) {
                            val rest = trimmed.substring(authority.length)
                            "ws://$authority:$defaultLanPort$rest"
                        } else {
                            "ws://$trimmed"
                        }
                    } else {
                        "wss://$trimmed"
                    }
                }
            }
            val noQuery = withScheme.substringBefore('#')
            val base = noQuery.substringBefore('?').trimEnd('/')
            val query = if ('?' in noQuery) "?" + noQuery.substringAfter('?') else ""
            val afterScheme = base.substringAfter("://", "")
            val authority = afterScheme.substringBefore('/')
            if (authority.isEmpty()) return ""
            val normalizedBase = if ('/' !in afterScheme) {
                "$base/ws/watch"
            } else if (!base.endsWith("/ws/watch", ignoreCase = true)) {
                "$base/ws/watch"
            } else {
                base
            }
            val normalizedUrl = normalizedBase + query
            // Security (#16): never allow plaintext ws:// to public (non-LAN) hosts where bearer tokens would leak.
            return if (normalizedUrl.startsWith("ws://", ignoreCase = true) && !isLanUrl(normalizedUrl)) {
                "wss://" + normalizedUrl.substring(5)
            } else {
                normalizedUrl
            }
        }

        /** [raw] as somebody typed it, ready to be used. Empty when nothing was typed, null when it can never be an address. */
        fun addressToUse(raw: String): String? {
            val typed = AddressEntry.tidy(raw)
            if (typed.isEmpty()) return ""
            val url = normalizeWsUrl(typed)
            if (":/" in url.substringAfter("://")) return null // http:/192.168.1.50 would become a place called "http"
            val host = url.replaceFirst("ws", "http", ignoreCase = true).toHttpUrlOrNull()?.host ?: return null
            if (!host.all { it.isLetterOrDigit() || it in ".-_:" }) return null // OkHttp takes 192.168.1,50 for a name
            val onlyNumbers = host.all { it.isDigit() || it == '.' } // with one missing or too large it would count as a name
            return url.takeUnless { onlyNumbers && parseIpv4Octets(host) == null }
        }

        fun isLanHost(rawHost: String): Boolean {
            val cleaned = rawHost.trim().lowercase()
            if (cleaned.isEmpty()) return false
            val host = if (cleaned.startsWith("[") && cleaned.endsWith("]")) {
                cleaned.substring(1, cleaned.length - 1)
            } else {
                cleaned
            }
            if (host == "localhost" || host == "::1") return true
            if (host.endsWith(".local") || host.endsWith(".lan") || host.endsWith(".home.arpa")) {
                return host.length > 5 && !host.startsWith('.')
            }
            val ipv4Host = if (host.startsWith("::ffff:")) host.substring(7) else host
            val oct = parseIpv4Octets(ipv4Host) ?: return false
            val a = oct[0]
            val b = oct[1]
            return a == 127 || // Loopback 127.0.0.0/8
                a == 10 || // RFC 1918 10.0.0.0/8
                (a == 192 && b == 168) || // RFC 1918 192.168.0.0/16
                (a == 172 && b in 16..31) || // RFC 1918 172.16.0.0/12
                (a == 169 && b == 254) || // Link-local 169.254.0.0/16
                (a == 100 && b in 64..127) // Tailscale / CGNAT 100.64.0.0/10
        }

        /**
         * Convert a user-entered Gateway host/URL into an HTTP(S) base URL for pairing.
         * Security rule (same as RigSyncManager): plaintext `http://` is only permitted for LAN hosts;
         * every non-LAN host uses `https://`.
         */
        fun pairingHttpBaseUrl(raw: String, defaultLanPort: Int = DEFAULT_LAN_PORT): String? {
            val wsUrl = normalizeWsUrl(raw, defaultLanPort = defaultLanPort)
            if (wsUrl.isEmpty()) return null
            val httpUrl = when {
                wsUrl.startsWith("wss://", ignoreCase = true) -> "https://" + wsUrl.substring(6)
                wsUrl.startsWith("ws://", ignoreCase = true) -> {
                    if (isLanUrl(wsUrl)) "http://" + wsUrl.substring(5)
                    else "https://" + wsUrl.substring(5)
                }
                else -> return null
            }
            return httpUrl
                .substringBefore('?')
                .substringBefore('#')
                .replace(Regex("/ws/(watch|monitor)/?$", RegexOption.IGNORE_CASE), "")
                .trimEnd('/')
                .ifEmpty { null }
        }

        private fun parseIpv4Octets(host: String): IntArray? {
            val parts = host.split('.')
            if (parts.size != 4) return null
            val out = IntArray(4)
            for (i in 0 until 4) {
                val seg = parts[i]
                if (seg.isEmpty() || seg.length > 3 || !seg.all { it.isDigit() }) return null
                val n = seg.toIntOrNull() ?: return null
                if (n !in 0..255) return null
                out[i] = n
            }
            return out
        }

        private fun extractHostLower(url: String): String {
            val authority = url.substringAfter("://", "")
                .substringBefore('/')
                .substringBefore('?')
                .substringBefore('#')
                .substringAfterLast('@')
                .trim()
                .lowercase()
            if (authority.isEmpty()) return ""
            return if (authority.startsWith("[")) {
                authority.substringAfter('[').substringBefore(']')
            } else {
                authority.substringBefore(':')
            }
        }

        /**
         * The two addresses, at home and outside, after pairing by [entered]. One that was there before stays only when it is
         * known to belong to the same Gateway. Of another one it would be tried first, and that one refuses the new key (C-60).
         */
        fun addressesAfterPairing(entered: String, remote: String, oldLan: String, oldRemote: String): Pair<String, String> {
            val normEntered = normalizeWsUrl(entered)
            val normRemote = normalizeWsUrl(remote)
            if (isLanUrl(normEntered)) {
                val sameAsBefore = normEntered.equals(oldLan, ignoreCase = true)
                return normEntered to normRemote.ifEmpty { if (sameAsBefore) oldRemote else "" }
            }
            val sameAsBefore = normEntered.equals(oldRemote, ignoreCase = true)
            return (if (sameAsBefore) oldLan else "") to normRemote.ifEmpty { normEntered }
        }

        /**
         * Strictly classify LAN / loopback / Tailscale / local mDNS hosts (R10).
         * Rejects deceptive domain prefixes like `10.evil.com` or `192.168.x.example.com`.
         */
        fun isLanUrl(url: String): Boolean = isLanHost(extractHostLower(url))
    }

    // Fast 3s timeout for local LAN so walking outside fails over immediately
    private val lanClient = OkHttpClient.Builder()
        .stayingHere()
        .pingInterval(15, TimeUnit.SECONDS)
        .connectTimeout(3, TimeUnit.SECONDS)
        .readTimeout(0, TimeUnit.MILLISECONDS)
        .build()

    // Generous 12s timeout for external WSS over Wear OS Bluetooth proxy -> cold phone 4G/5G radio + DNS + TLS
    private val remoteClient = OkHttpClient.Builder()
        .stayingHere()
        .pingInterval(15, TimeUnit.SECONDS)
        .connectTimeout(12, TimeUnit.SECONDS)
        .readTimeout(0, TimeUnit.MILLISECONDS)
        .build()

    private val mainHandler = Handler(Looper.getMainLooper())
    private val shouldReconnect = AtomicBoolean(false)
    private val generation = AtomicLong(0L)
    // Connecting and ending happens on the main thread, news of it on threads of OkHttp. Without this lock, the end of an old
    // connection could wipe out the new one that has just taken its place (C-60).
    private val stateLock = Any()
    @Volatile
    private var webSocket: WebSocket? = null
    @Volatile
    private var attemptStartedNs: Long = 0L

    private var lanUrl: String = ""
    private var remoteUrl: String = ""
    private var accessToken: String = ""
    private var forceRemote: Boolean = false
    private var candidates: List<String> = emptyList()
    private var candidateIndex: Int = 0
    private var lastConnectedUrl: String = ""
    private var consecutiveFailuresOnCurrent: Int = 0
    private var failuresInARow: Int = 0
    private var retryDelayMs = 1000L

    private val reconnectRunnable = Runnable {
        synchronized(stateLock) {
            if (shouldReconnect.get() && candidates.isNotEmpty() && !isConnected) openSocket()
        }
    }

    /** An attempt that has only just started. Another one on top of it would only take longer. */
    private val attemptIsFresh: Boolean
        get() = webSocket != null && !isConnected &&
            System.nanoTime() - attemptStartedNs < TimeUnit.MILLISECONDS.toNanos(1500L)

    @Volatile
    var isConnected: Boolean = false
        private set

    @Volatile
    var activeUrl: String = ""
        private set

    val isUsingRemote: Boolean
        get() = activeUrl.startsWith("wss://", ignoreCase = true) ||
            (remoteUrl.isNotEmpty() && activeUrl.equals(remoteUrl, ignoreCase = true))

    fun connect(
        lanUrl: String,
        remoteUrl: String = "",
        accessToken: String = "",
        forceRemote: Boolean = false,
    ) = synchronized(stateLock) {
        val newLan = normalizeWsUrl(lanUrl)
        val newRemote = normalizeWsUrl(remoteUrl)
        val newToken = accessToken.trim()
        val sameTarget = newLan == this.lanUrl && newRemote == this.remoteUrl &&
            newToken == this.accessToken && forceRemote == this.forceRemote
        // onCreate, onStart and onResume all ask for a connection when the app opens: one is enough
        if (sameTarget && shouldReconnect.get() && attemptIsFresh) return@synchronized
        this.lanUrl = newLan
        this.remoteUrl = newRemote
        this.accessToken = newToken
        this.forceRemote = forceRemote

        val list = ArrayList<String>(2)
        if (forceRemote && this.remoteUrl.isNotEmpty()) {
            list.add(this.remoteUrl)
        } else {
            if (this.lanUrl.isNotEmpty()) list.add(this.lanUrl)
            if (this.remoteUrl.isNotEmpty() && !this.remoteUrl.equals(this.lanUrl, ignoreCase = true)) {
                list.add(this.remoteUrl)
            }
        }
        candidates = list.filter { addressToUse(it) != null } // trying the others again and again would not help
        // If we were already happily connected on remote WSS, try it first unless LAN was explicitly requested
        val stickyIdx = if (!forceRemote && lastConnectedUrl.isNotEmpty()) {
            candidates.indexOfFirst { it.equals(lastConnectedUrl, ignoreCase = true) }.coerceAtLeast(0)
        } else {
            0
        }
        candidateIndex = stickyIdx
        consecutiveFailuresOnCurrent = 0
        failuresInARow = 0
        shouldReconnect.set(candidates.isNotEmpty())
        retryDelayMs = 1000L
        mainHandler.removeCallbacks(reconnectRunnable)
        closeSocketInternal()
        if (candidates.isNotEmpty()) {
            openSocket()
        } else if (list.isNotEmpty()) {
            listener.onConnectionChanged(false)
            listener.onAddressRefused(R.string.address_invalid)
        }
    }

    /**
     * Called by ConnectivityManager when Watch transitions between Wi-Fi and Phone BT 4G/5G proxy.
     * Eliminates waiting 15s for a dead LAN socket ping timeout when leaving home Wi-Fi!
     */
    fun onNetworkChanged(hasWifi: Boolean) {
        if (!shouldReconnect.get()) return
        mainHandler.post { synchronized(stateLock) { followNetwork(hasWifi) } }
    }

    private fun followNetwork(hasWifi: Boolean) {
        if (!shouldReconnect.get() || candidates.isEmpty()) return
        if (isConnected) {
            // If Wi-Fi just dropped while connected to a LAN IP, fail over to remote WSS right away!
            if (!hasWifi && isLanUrl(activeUrl) && remoteUrl.isNotEmpty()) {
                val rIdx = candidates.indexOfFirst { it.equals(remoteUrl, ignoreCase = true) }
                if (rIdx >= 0) {
                    Log.i(TAG, "Wi-Fi lost while on LAN; switching immediately to external WSS")
                    candidateIndex = rIdx
                    consecutiveFailuresOnCurrent = 0
                    retryDelayMs = 1000L
                    isConnected = false
                    listener.onConnectionChanged(false)
                    mainHandler.removeCallbacks(reconnectRunnable)
                    closeSocketInternal()
                    openSocket()
                }
            }
        } else {
            // Not connected yet: pick the best candidate for the newly available transport and retry now!
            val before = candidateIndex
            if (!hasWifi && remoteUrl.isNotEmpty()) {
                val rIdx = candidates.indexOfFirst { it.equals(remoteUrl, ignoreCase = true) }
                if (rIdx >= 0) candidateIndex = rIdx
            }
            // The system also reports the network that was there all along, right after the app has opened
            if (candidateIndex == before && attemptIsFresh) return
            retryDelayMs = 800L
            mainHandler.removeCallbacks(reconnectRunnable)
            mainHandler.postDelayed(reconnectRunnable, 350L)
        }
    }

    fun disconnect() = synchronized(stateLock) {
        shouldReconnect.set(false)
        mainHandler.removeCallbacks(reconnectRunnable)
        closeSocketInternal()
        isConnected = false
        listener.onConnectionChanged(false)
    }

    private fun closeSocketInternal() {
        generation.incrementAndGet()
        val old = webSocket
        val wasOpen = isConnected
        webSocket = null
        isConnected = false
        try {
            // close() lets a socket that is still connecting finish first. It would reach the Gateway as one more watch
            // and could push off the connection that is meant to stay (one watch at a time). cancel() stops it for good.
            if (wasOpen) old?.close(1000, "client close") else old?.cancel()
        } catch (_: Throwable) {}
    }

    private fun openSocket() {
        if (candidates.isEmpty()) return
        closeSocketInternal()
        val targetUrl = candidates[candidateIndex % candidates.size]
        val myGen = generation.incrementAndGet()
        val httpClient = if (isLanUrl(targetUrl)) lanClient else remoteClient
        val isPlaintextRemote = targetUrl.startsWith("ws://", ignoreCase = true) && !isLanUrl(targetUrl)
        if (isPlaintextRemote) {
            Log.e(TAG, "Refusing plaintext ws:// connection to non-LAN host: $targetUrl")
            listener.onAddressRefused(R.string.address_needs_wss)
            return
        }
        try {
            val reqBuilder = Request.Builder().url(targetUrl)
            if (accessToken.isNotEmpty()) {
                reqBuilder.header("Authorization", "Bearer $accessToken")
                reqBuilder.header("X-WatchBot-Token", accessToken)
            }
            // Lets the Gateway tell this watch connecting again from another watch taking over (close code 4409)
            deviceInfoProvider().deviceId.takeIf { it.isNotBlank() }?.let { reqBuilder.header("X-WatchBot-Device", it) }
            val req = reqBuilder.build()
            attemptStartedNs = System.nanoTime()
            webSocket = httpClient.newWebSocket(req, object : WebSocketListener() {
                override fun onOpen(webSocket: WebSocket, response: Response): Unit = synchronized(stateLock) {
                    if (generation.get() != myGen) {
                        webSocket.cancel()
                        return
                    }
                    mainHandler.removeCallbacks(reconnectRunnable)
                    activeUrl = targetUrl
                    lastConnectedUrl = targetUrl
                    consecutiveFailuresOnCurrent = 0
                    failuresInARow = 0
                    isConnected = true
                    retryDelayMs = 1000L
                    listener.onConnectionChanged(true)
                    val dev = deviceInfoProvider()
                    val hello = JSONObject()
                        .put("type", "hello")
                        .put("device", "galaxy-watch-8")
                        .put("sample_rate", 16000)
                    if (dev.deviceId.isNotBlank()) hello.put("device_id", dev.deviceId)
                    if (dev.name.isNotBlank()) hello.put("name", dev.name)
                    if (dev.model.isNotBlank()) hello.put("model", dev.model)
                    if (dev.appVersion.isNotBlank()) hello.put("app_version", dev.appVersion)
                    sendJson(hello)
                }

                override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
                    if (generation.get() != myGen) return
                    listener.onAudioChunk(bytes.toByteArray())
                }

                override fun onMessage(webSocket: WebSocket, text: String) {
                    if (generation.get() != myGen) return
                    handleJsonMessage(text)
                }

                override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?): Unit = synchronized(stateLock) {
                    if (generation.get() != myGen) return
                    // Also for HTTP 401 / 403: the Gateway refuses a key with close code 4401, so these come from something
                    // in front of it (reverse proxy, a hotel's login page). The other address may still work.
                    Log.w(TAG, "WS failure ($targetUrl, http=${response?.code ?: 0}): ${t.message}")
                    handleDisconnect(targetUrl)
                }

                override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                    // OkHttp calls onClosed only after this side has closed as well. Without this, 4401 and 4409
                    // would never arrive: the watch would notice a broken line 30 seconds later and reconnect.
                    webSocket.close(1000, null)
                }

                override fun onClosed(webSocket: WebSocket, code: Int, reason: String): Unit = synchronized(stateLock) {
                    if (generation.get() != myGen) return
                    if (code != 4409 && code != 4401) {
                        handleDisconnect(targetUrl)
                        return
                    }
                    // Stop reconnecting: with 4409 two watches would push each other off for ever (C-17),
                    // with 4401 the key is not accepted any more.
                    shouldReconnect.set(false)
                    mainHandler.removeCallbacks(reconnectRunnable)
                    this@GatewayClient.webSocket = null
                    isConnected = false
                    listener.onConnectionChanged(false)
                    if (code == 4409) listener.onReplacedByAnotherWatch() else listener.onAuthFailed()
                }
            })
        } catch (t: Throwable) {
            Log.e(TAG, "Invalid WS URL: $targetUrl", t)
            listener.onAddressRefused(R.string.address_invalid)
            handleDisconnect(targetUrl)
        }
    }

    private fun handleDisconnect(targetUrl: String) {
        val wasConnected = isConnected
        webSocket = null
        isConnected = false
        listener.onConnectionChanged(false)
        if (!shouldReconnect.get() || candidates.isEmpty()) return

        consecutiveFailuresOnCurrent += 1
        failuresInARow += 1

        // Fail over immediately from unreachable LAN; for sticky remote WSS, allow 1 quick retry first
        val targetIsLan = isLanUrl(targetUrl)
        val shouldSwitch = candidates.size > 1 && (
            targetIsLan || !targetUrl.equals(lastConnectedUrl, ignoreCase = true) || consecutiveFailuresOnCurrent >= 2
        )
        if (shouldSwitch) {
            candidateIndex = (candidateIndex + 1) % candidates.size
            consecutiveFailuresOnCurrent = 0
        }
        val delay = when {
            // Straight on to the other address, but only once per round. Without any network both fail at once, and
            // the watch would try three times a second until its battery is empty.
            shouldSwitch && !wasConnected && failuresInARow % candidates.size != 0 -> 350L
            !targetIsLan && consecutiveFailuresOnCurrent == 1 -> 900L
            else -> retryDelayMs
        }
        mainHandler.removeCallbacks(reconnectRunnable)
        mainHandler.postDelayed(reconnectRunnable, delay)
        retryDelayMs = (retryDelayMs * 1.5).toLong().coerceAtMost(8000L)
    }

    private fun parseProfilesArray(arr: JSONArray?): List<WatchProfileItem> {
        if (arr == null || arr.length() == 0) return emptyList()
        val list = ArrayList<WatchProfileItem>(arr.length())
        for (i in 0 until arr.length()) {
            val obj = arr.optJSONObject(i) ?: continue
            val pid = obj.optString("id", "").trim()
            if (pid.isEmpty()) continue
            val defaultColor = if (pid.equals("gemini", ignoreCase = true)) "#a855f7" else "#3b82f6"
            val defaultPurr = if (pid.equals("gemini", ignoreCase = true)) "cat" else "heartbeat"
            list.add(
                WatchProfileItem(
                    id = pid,
                    name = obj.optString("name", pid).ifBlank { pid },
                    badge = obj.optString("badge", "✨").ifBlank { "✨" },
                    avatarId = obj.optString("avatar_id", pid).ifBlank { pid },
                    themeColor = obj.optString("theme_color", defaultColor).ifBlank { defaultColor },
                    engine = obj.optString("engine", "omlx").ifBlank { "omlx" },
                    languageMode = obj.optString("language_mode", "zh").ifBlank { "zh" },
                    purrStyle = obj.optString("purr_style", defaultPurr).ifBlank { defaultPurr },
                    modelName = obj.optString("model_name", "").trim(),
                )
            )
        }
        return list
    }

    private fun handleJsonMessage(raw: String) {
        val json = try {
            JSONObject(raw)
        } catch (_: Throwable) {
            return
        }
        when (json.optString("type")) {
            "welcome" -> {
                // An empty list means that nobody is there yet, or not any more (C-39)
                json.optJSONArray("profiles")?.let { listener.onProfilesListUpdated(parseProfilesArray(it)) }
                val engine = json.optString("engine", "omlx")
                val langMode = json.optString("language_mode", "zh")
                val pid = json.optString("profile_id", "qianwen")
                val name = json.optString("bot_name", "千問")
                val badge = json.optString("badge", "🌸")
                val avatarId = json.optString("avatar_id", pid)
                val themeColor = json.optString(
                    "theme_color",
                    if (pid.equals("gemini", ignoreCase = true)) "#a855f7" else "#3b82f6",
                )
                val purrStyle = json.optString(
                    "purr_style",
                    if (pid.equals("gemini", ignoreCase = true)) "cat" else "heartbeat",
                )
                listener.onProfileChanged(pid, name, badge, avatarId, engine, langMode, themeColor, purrStyle)
                val welcomeAff = json.optJSONObject("affection")
                if (welcomeAff != null) {
                    listener.onAffectionUpdated(
                        profileId = pid,
                        level = welcomeAff.optInt("level", 2),
                        score = welcomeAff.optInt("score", 25),
                        title = welcomeAff.optString("title", ""),
                        delta = 0,
                        leveledUp = false,
                    )
                } else if (json.has("affection") && json.isNull("affection")) {
                    listener.onAffectionCleared(pid)
                }
                listener.onStatusChanged(BotStatus.IDLE, engine)
                val rigsObj = json.optJSONObject("rigs")
                val rigVersions = LinkedHashMap<String, Long>()
                if (rigsObj != null) {
                    val keys = rigsObj.keys()
                    while (keys.hasNext()) {
                        val key = keys.next()
                        val meta = rigsObj.optJSONObject(key)
                        if (meta != null) {
                            rigVersions[key] = meta.optLong("version", 0L)
                        }
                    }
                }
                listener.onWelcomeRigs(rigVersions)
            }
            "profiles_updated" -> {
                // An empty list means that nobody is there yet, or not any more (C-39)
                json.optJSONArray("profiles")?.let { listener.onProfilesListUpdated(parseProfilesArray(it)) }
            }
            "sync_remote_config" -> {
                val rUrl = json.optString("remote_url", "").trim()
                val tok = if (json.has("access_token") && !json.isNull("access_token")) {
                    json.optString("access_token", "").trim()
                } else {
                    null
                }
                listener.onRemoteConfigSynced(rUrl, tok)
            }
            "rig_updated" -> {
                val avatarId = json.optString("avatar_id", "")
                val version = json.optLong("version", 0L)
                if (avatarId.isNotBlank()) {
                    listener.onRigUpdated(avatarId, version)
                }
            }
            "rig_deleted" -> {
                val avatarId = json.optString("avatar_id", "")
                if (avatarId.isNotBlank()) {
                    listener.onRigDeleted(avatarId)
                }
            }
            "profile_changed" -> {
                // An empty list means that nobody is there yet, or not any more (C-39)
                json.optJSONArray("profiles")?.let { listener.onProfilesListUpdated(parseProfilesArray(it)) }
                val pid = json.optString("profile_id", "qianwen")
                val name = json.optString("name", "千問")
                val badge = json.optString("badge", "🌸")
                val avatarId = json.optString("avatar_id", pid)
                val engine = json.optString("engine", "omlx")
                val langMode = json.optString("language_mode", "zh")
                val themeColor = json.optString(
                    "theme_color",
                    if (pid.equals("gemini", ignoreCase = true)) "#a855f7" else "#3b82f6",
                )
                val purrStyle = json.optString(
                    "purr_style",
                    if (pid.equals("gemini", ignoreCase = true)) "cat" else "heartbeat",
                )
                listener.onProfileChanged(pid, name, badge, avatarId, engine, langMode, themeColor, purrStyle)
                val changedAff = json.optJSONObject("affection")
                if (changedAff != null) {
                    listener.onAffectionUpdated(
                        profileId = pid,
                        level = changedAff.optInt("level", 2),
                        score = changedAff.optInt("score", 25),
                        title = changedAff.optString("title", ""),
                        delta = 0,
                        leveledUp = false,
                    )
                } else if (json.has("affection") && json.isNull("affection")) {
                    listener.onAffectionCleared(pid)
                }
            }
            "config_updated" -> {
                val engine = json.optString("engine", "")
                if (engine.isNotEmpty()) {
                    listener.onStatusChanged(BotStatus.IDLE, engine)
                }
            }
            "status" -> {
                val engine = json.optString("engine", "")
                val state = when (json.optString("state")) {
                    "listening" -> BotStatus.LISTENING
                    "thinking" -> BotStatus.THINKING
                    "speaking" -> BotStatus.SPEAKING
                    else -> BotStatus.IDLE
                }
                listener.onStatusChanged(state, engine)
            }
            "emotion" -> {
                listener.onEmotion(AvatarEmotion.fromString(json.optString("emotion")))
            }
            "subtitle" -> {
                listener.onSubtitle(
                    text = json.optString("text", ""),
                    append = json.optBoolean("append", false),
                    final = json.optBoolean("final", false),
                    system = json.optBoolean("system", false),
                )
            }
            "audio_start" -> {
                listener.onAudioStart(json.optInt("sample_rate", 24000))
            }
            "audio_cue" -> {
                listener.onAudioCue(json.optString("text", ""))
            }
            "audio_end" -> {
                listener.onAudioEnd()
            }
            "clear_audio" -> {
                listener.onClearAudio()
            }
            "pet" -> {
                listener.onRemotePet(
                    json.optDouble("x", 0.5).toFloat(),
                    json.optDouble("y", 0.35).toFloat(),
                )
            }
            "telemetry_badge" -> {
                val txt = json.optString("text", "").trim()
                if (txt.isNotEmpty()) {
                    listener.onTelemetryBadge(txt)
                }
            }
            "affection_updated" -> {
                val pid = json.optString("profile_id", "")
                val affObj = json.optJSONObject("affection")
                if (pid.isNotBlank() && affObj != null) {
                    listener.onAffectionUpdated(
                        profileId = pid,
                        level = affObj.optInt("level", 2),
                        score = affObj.optInt("score", 25),
                        title = affObj.optString("title", ""),
                        delta = json.optInt("delta", 0),
                        leveledUp = json.optBoolean("leveled_up", false),
                    )
                }
            }
            "recording_dropped" -> listener.onRecordingDropped()
            "error" -> {
                listener.onError(json.optString("message", "Unknown error"))
            }
        }
    }

    fun sendJson(obj: JSONObject) {
        webSocket?.send(obj.toString())
    }

    fun sendAudioChunk(pcmBytes: ByteArray) {
        webSocket?.send(pcmBytes.toByteString())
    }

    fun sendAudioStart() = sendJson(JSONObject().put("type", "audio_start").put("sample_rate", 16000))
    fun sendAudioEnd() = sendJson(JSONObject().put("type", "audio_end"))
    fun sendInterrupt() = sendJson(JSONObject().put("type", "interrupt"))
    fun sendPet(x: Float, y: Float, voiceReply: Boolean = false) = sendJson(
        JSONObject()
            .put("type", "pet")
            .put("x", x.toDouble())
            .put("y", y.toDouble())
            .put("voice_reply", voiceReply)
    )
    fun sendShake(voiceReply: Boolean = true) = sendJson(
        JSONObject()
            .put("type", "shake")
            .put("voice_reply", voiceReply)
    )
    fun sendText(text: String) = sendJson(JSONObject().put("type", "text").put("text", text))
    fun sendSetEngine(engine: String) = sendJson(JSONObject().put("type", "set_engine").put("engine", engine))
    fun sendSetLanguage(language: String) = sendJson(JSONObject().put("type", "set_language").put("language", language))
    fun sendSetProfile(profileId: String) = sendJson(JSONObject().put("type", "set_profile").put("profile_id", profileId))
    fun sendTelemetry(heartRate: Int?, heartRateAgeSec: Int?, steps: Int?, battery: Int?) {
        if (heartRate == null && steps == null && battery == null) return
        val obj = JSONObject()
            .put("type", "telemetry")
            .put("device", "galaxy-watch-8")
        if (heartRate != null) obj.put("heart_rate", heartRate).put("heart_rate_age", heartRateAgeSec ?: 0)
        if (steps != null) obj.put("steps", steps)
        if (battery != null) obj.put("battery", battery)
        sendJson(obj)
    }
}
