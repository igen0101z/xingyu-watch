package com.watchbot.wear.net

import androidx.annotation.StringRes
import com.watchbot.wear.R
import java.io.IOException
import java.util.concurrent.TimeUnit
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONException
import org.json.JSONObject

data class PairingCodeResponse(
    val code: String,
    val pollToken: String,
    val expiresInSec: Int,
    val intervalSec: Int,
)

/** Something went wrong, in words that can be shown on the watch. */
/** Something that the person at the watch can do something about, in words of ours. */
class PairingException(@StringRes val words: Int, val httpCode: Int = 0) : IOException()

sealed class PairingPollResult {
    data class Waiting(val expiresInSec: Int) : PairingPollResult()
    data class Approved(val accessToken: String, val remoteUrl: String) : PairingPollResult()
    data object Expired : PairingPollResult()
}

/**
 * HTTP client for the watch side of C-17 6-digit pairing.
 * Never logs pairing codes, poll tokens, or issued access tokens.
 */
class WatchPairingClient {
    private val httpClient = OkHttpClient.Builder()
        .stayingHere()
        .connectTimeout(6, TimeUnit.SECONDS)
        .readTimeout(10, TimeUnit.SECONDS)
        .writeTimeout(6, TimeUnit.SECONDS)
        .build()

    private val jsonType = "application/json; charset=utf-8".toMediaType()

    private fun enforceSchemeSafety(url: String) {
        if (url.startsWith("http://", ignoreCase = true) && !GatewayClient.isLanUrl(url)) {
            throw PairingException(R.string.pairing_needs_https)
        }
    }

    fun requestCode(httpBase: String, deviceInfo: WatchDeviceInfo): PairingCodeResponse {
        val url = "${httpBase.trimEnd('/')}/api/watches/pairing/request"
        enforceSchemeSafety(url)
        val bodyObj = JSONObject()
            .put("device_id", deviceInfo.deviceId)
            .put("name", deviceInfo.name)
            .put("model", deviceInfo.model)
        val req = Request.Builder()
            .url(url)
            .post(bodyObj.toString().toRequestBody(jsonType))
            .build()
        httpClient.newCall(req).execute().use { resp ->
            val raw = resp.body?.string().orEmpty()
            if (resp.code == 403) {
                throw PairingException(R.string.pairing_not_started)
            }
            if (resp.code == 429) {
                throw PairingException(R.string.pairing_too_many)
            }
            if (resp.code == 404 || resp.code == 405) {
                throw PairingException(R.string.pairing_wrong_or_old)
            }
            if (!resp.isSuccessful) {
                throw PairingException(R.string.pairing_no_code, resp.code)
            }
            val json = try {
                JSONObject(raw)
            } catch (_: JSONException) {
                throw PairingException(R.string.pairing_not_xingyu)
            }
            val code = json.optString("code", "").trim()
            val pollToken = json.optString("poll_token", "").trim()
            if (code.length != 6 || pollToken.isEmpty()) {
                throw PairingException(R.string.pairing_bad_answer)
            }
            return PairingCodeResponse(
                code = code,
                pollToken = pollToken,
                expiresInSec = json.optInt("expires_in", 300).coerceAtLeast(1),
                intervalSec = json.optInt("interval", 3).coerceIn(2, 10),
            )
        }
    }

    fun pollStatus(httpBase: String, pollToken: String): PairingPollResult {
        val url = "${httpBase.trimEnd('/')}/api/watches/pairing/poll"
        enforceSchemeSafety(url)
        val bodyObj = JSONObject().put("poll_token", pollToken)
        val req = Request.Builder()
            .url(url)
            .post(bodyObj.toString().toRequestBody(jsonType))
            .build()
        httpClient.newCall(req).execute().use { resp ->
            if (!resp.isSuccessful) {
                return PairingPollResult.Waiting(expiresInSec = 0)
            }
            val json = JSONObject(resp.body?.string().orEmpty())
            return when (json.optString("status", "expired")) {
                "approved" -> PairingPollResult.Approved(
                    accessToken = json.optString("access_token", "").trim(),
                    remoteUrl = json.optString("remote_url", "").trim(),
                )
                "waiting" -> PairingPollResult.Waiting(
                    expiresInSec = json.optInt("expires_in", 0).coerceAtLeast(0),
                )
                else -> PairingPollResult.Expired
            }
        }
    }

    companion object {
        fun formatSpacedCode(code: String): String {
            val digits = code.filter { it.isDigit() }
            return if (digits.length == 6) "${digits.substring(0, 3)} ${digits.substring(3)}" else code
        }
    }
}
