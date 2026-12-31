package com.watchbot.wear.audio

import android.annotation.SuppressLint
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.media.audiofx.AcousticEchoCanceler
import android.media.audiofx.NoiseSuppressor
import android.util.Log
import java.util.concurrent.atomic.AtomicReference
import kotlin.concurrent.thread

/**
 * Captures 16kHz 16-bit mono PCM audio from Galaxy Watch 8 microphone and streams chunks
 * over WebSocket with hardware echo cancellation and noise suppression enabled.
 */
class WatchAudioRecorder(
    private val onChunk: (ByteArray) -> Unit,
    private val onError: () -> Unit,
    private val onFull: () -> Unit,
) {
    companion object {
        private const val TAG = "WatchAudioRecorder"
        const val SAMPLE_RATE = 16000
        private const val CHUNK_BYTES = 3200 // 100ms at 16kHz 16-bit mono
        private const val MAX_BYTES = 290 * SAMPLE_RATE * 2 // the Gateway stops listening after 300 seconds
    }

    // Which recording is going on. The one before may still be putting its microphone away, and must not end the next one.
    private val current = AtomicReference<Any?>(null)

    val isRecording: Boolean
        get() = current.get() != null

    @SuppressLint("MissingPermission")
    fun start() {
        val mine = Any()
        if (!current.compareAndSet(null, mine)) return

        thread(name = "WatchAudioRecorder", isDaemon = true) {
            var recorder: AudioRecord? = null
            var aec: AcousticEchoCanceler? = null
            var ns: NoiseSuppressor? = null

            try {
                val minBuf = AudioRecord.getMinBufferSize(
                    SAMPLE_RATE,
                    AudioFormat.CHANNEL_IN_MONO,
                    AudioFormat.ENCODING_PCM_16BIT,
                ).coerceAtLeast(CHUNK_BYTES * 2)

                recorder = AudioRecord(
                    MediaRecorder.AudioSource.VOICE_COMMUNICATION,
                    SAMPLE_RATE,
                    AudioFormat.CHANNEL_IN_MONO,
                    AudioFormat.ENCODING_PCM_16BIT,
                    minBuf * 2,
                )

                if (recorder.state != AudioRecord.STATE_INITIALIZED) {
                    if (current.compareAndSet(mine, null)) onError()
                    return@thread
                }

                val sessionId = recorder.audioSessionId
                if (AcousticEchoCanceler.isAvailable()) {
                    aec = AcousticEchoCanceler.create(sessionId)?.apply { enabled = true }
                }
                if (NoiseSuppressor.isAvailable()) {
                    ns = NoiseSuppressor.create(sessionId)?.apply { enabled = true }
                }

                recorder.startRecording()
                val buf = ByteArray(CHUNK_BYTES)
                var total = 0
                while (current.get() === mine) {
                    val read = recorder.read(buf, 0, buf.size)
                    if (read > 0 && current.get() === mine) {
                        onChunk(buf.copyOf(read))
                        if (total < MAX_BYTES && total + read >= MAX_BYTES) onFull()
                        total += read
                    } else if (read < 0) {
                        Log.w(TAG, "AudioRecord.read returned $read")
                        if (current.compareAndSet(mine, null)) onError()
                        break
                    }
                }
            } catch (t: Throwable) {
                Log.e(TAG, "Recorder error", t)
                if (current.compareAndSet(mine, null)) onError()
            } finally {
                current.compareAndSet(mine, null)
                try { aec?.release() } catch (_: Throwable) {}
                try { ns?.release() } catch (_: Throwable) {}
                try {
                    recorder?.stop()
                } catch (_: Throwable) {}
                try {
                    recorder?.release()
                } catch (_: Throwable) {}
            }
        }
    }

    fun stop() {
        current.set(null)
    }
}
