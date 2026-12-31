package com.watchbot.wear.net

import com.watchbot.wear.avatar.RigSyncManager
import okhttp3.OkHttpClient
import okhttp3.Request
import java.util.concurrent.TimeUnit

/** An answer that points to another address is not followed: OkHttp would take `X-WatchBot-Token` along (C-66). */
internal fun OkHttpClient.Builder.stayingHere(): OkHttpClient.Builder = followRedirects(false).followSslRedirects(false)

/**
 * Which addresses the key of this watch belongs to, for downloading pictures (C-63).
 *
 * Pictures are downloaded one after another, and the address of each is known long before it is its turn. By then the watch
 * can have been paired with another Gateway: the key of that one must not go to the address from before.
 */
class DownloadAccess {
    companion object {
        fun client(connectSeconds: Long, readSeconds: Long): OkHttpClient = OkHttpClient.Builder()
            .stayingHere()
            .connectTimeout(connectSeconds, TimeUnit.SECONDS)
            .readTimeout(readSeconds, TimeUnit.SECONDS)
            .build()
    }

    private class Paired(val bases: List<String>, val token: String)

    // One object for both, so that nobody can see the new key together with the old addresses
    @Volatile
    private var paired = Paired(emptyList(), "")

    fun set(addresses: List<String>, token: String) {
        val bases = addresses.mapNotNull { RigSyncManager.wsUrlToHttpBase(GatewayClient.normalizeWsUrl(it))?.lowercase() }
        paired = Paired(bases, token.trim())
    }

    /** What to ask with, or null when this address is not one of the Gateway the watch is paired with now. */
    fun request(url: String): Request? {
        val now = paired
        if (now.bases.none { url.lowercase().startsWith("$it/") }) return null
        // Not encrypted: only at home, as for the conversation itself
        if (url.startsWith("http://", ignoreCase = true) && !GatewayClient.isLanUrl(url)) return null
        val builder = Request.Builder().url(url).get()
        if (now.token.isNotEmpty()) {
            builder.header("Authorization", "Bearer ${now.token}")
            builder.header("X-WatchBot-Token", now.token)
        }
        return builder.build()
    }
}
