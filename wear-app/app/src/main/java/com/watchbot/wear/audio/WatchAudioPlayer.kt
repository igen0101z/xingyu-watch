package com.watchbot.wear.audio

import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioTrack
import android.util.Log
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.concurrent.thread
import kotlin.math.min
import kotlin.math.sqrt

/**
 * Low-latency 24kHz 16-bit mono PCM streaming player for Galaxy Watch 8 speaker.
 *
 * Uses a single FIFO playback queue carrying both PCM audio chunks and in-band sentence
 * cue markers so on-screen subtitles switch at the exact moment each sentence starts
 * playing out of the watch speaker and never disappear before speech finishes.
 */
class WatchAudioPlayer(
    private val onLipSync: (Float) -> Unit,
    private val onCue: (String) -> Unit = {},
    private val onPlaybackFinished: () -> Unit = {},
) {
    companion object {
        private const val TAG = "WatchAudioPlayer"
        const val DEFAULT_SAMPLE_RATE = 24000
    }

    private sealed class PlaybackItem {
        data class Audio(val pcm: ByteArray) : PlaybackItem()
        data class Cue(val text: String) : PlaybackItem()
        data object EndOfTurn : PlaybackItem()
    }

    private val queue = LinkedBlockingQueue<PlaybackItem>()
    private val running = AtomicBoolean(false)
    private val stateLock = Any()
    private var track: AudioTrack? = null
    private var currentSampleRate = DEFAULT_SAMPLE_RATE
    private var playThread: Thread? = null

    @Volatile
    var isPlayingOrQueued: Boolean = false
        private set

    /** Without a loudspeaker, nothing plays and nobody waits for the end of it: the words of the answer still appear (C-60). */
    fun start(sampleRate: Int = DEFAULT_SAMPLE_RATE) {
        synchronized(stateLock) {
            isPlayingOrQueued = true
            if (running.get() && sampleRate == currentSampleRate && track != null) return
            stopLocked(resetPlayingFlag = false)
            currentSampleRate = sampleRate
            try {
                openTrackLocked(sampleRate)
            } catch (t: Throwable) {
                Log.e(TAG, "No loudspeaker", t)
                stopLocked(resetPlayingFlag = true)
            }
        }
    }

    private fun openTrackLocked(sampleRate: Int) {
        running.set(true)

        val minBuf = AudioTrack.getMinBufferSize(
            sampleRate,
            AudioFormat.CHANNEL_OUT_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
        ).coerceAtLeast(4800)

        val audioTrack = AudioTrack.Builder()
            .setAudioAttributes(
                AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_MEDIA)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                    .build()
            )
            .setAudioFormat(
                AudioFormat.Builder()
                    .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                    .setSampleRate(sampleRate)
                    .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
                    .build()
            )
            .setBufferSizeInBytes(minBuf * 2)
            .setTransferMode(AudioTrack.MODE_STREAM)
            .build()

        track = audioTrack
        audioTrack.play()

        val worker = thread(name = "WatchAudioPlayer", isDaemon = true) {
            var idlePolls = 0
            try {
                while (running.get()) {
                    val item = queue.poll(150, java.util.concurrent.TimeUnit.MILLISECONDS)
                    if (item == null) {
                        onLipSync(0f)
                        if (!isPlayingOrQueued) {
                            idlePolls += 1
                            // Auto-release AudioTrack after ~2.1s idle so Wear OS audio DSP can sleep!
                            if (idlePolls >= 14 && releaseIfIdleLocked(audioTrack)) {
                                break
                            }
                        }
                        continue
                    }
                    idlePolls = 0
                    if (!running.get()) break
                    when (item) {
                        is PlaybackItem.Cue -> {
                            onCue(item.text)
                        }
                        is PlaybackItem.Audio -> {
                            isPlayingOrQueued = true
                            val rms = computeRms(item.pcm)
                            onLipSync(min(1f, rms * 4.2f))
                            audioTrack.write(item.pcm, 0, item.pcm.size)
                        }
                        is PlaybackItem.EndOfTurn -> {
                            // Brief tail drain (~180ms) for AudioTrack hardware buffer to finish speaking last syllable
                            try {
                                Thread.sleep(180L)
                            } catch (_: InterruptedException) {
                                break
                            }
                            onLipSync(0f)
                            if (queue.isEmpty()) {
                                isPlayingOrQueued = false
                                onPlaybackFinished()
                            }
                        }
                    }
                }
            } catch (_: InterruptedException) {
                // normal shutdown
            } catch (t: Throwable) {
                Log.e(TAG, "Playback loop error", t)
            } finally {
                synchronized(stateLock) {
                    if (track === audioTrack) {
                        running.set(false)
                        isPlayingOrQueued = false
                        try {
                            audioTrack.stop()
                        } catch (_: Throwable) {}
                        try {
                            audioTrack.release()
                        } catch (_: Throwable) {}
                        track = null
                        playThread = null
                    }
                }
                onLipSync(0f)
            }
        }
        playThread = worker
    }

    private fun releaseIfIdleLocked(expectedTrack: AudioTrack): Boolean = synchronized(stateLock) {
        if (track !== expectedTrack || isPlayingOrQueued || queue.isNotEmpty()) {
            return false
        }
        running.set(false)
        try {
            expectedTrack.stop()
        } catch (_: Throwable) {}
        try {
            expectedTrack.release()
        } catch (_: Throwable) {}
        track = null
        playThread = null
        true
    }

    fun enqueueCue(text: String) {
        val cleaned = text.trim()
        if (cleaned.isEmpty()) return
        synchronized(stateLock) {
            if (!running.get() || track == null) {
                start(currentSampleRate)
            }
            if (track == null) {
                onCue(cleaned)
                return
            }
            isPlayingOrQueued = true
            queue.offer(PlaybackItem.Cue(cleaned))
        }
    }

    fun enqueue(pcmBytes: ByteArray) {
        synchronized(stateLock) {
            if (!running.get() || track == null) {
                start(currentSampleRate)
            }
            if (track == null) return
            isPlayingOrQueued = true
            queue.offer(PlaybackItem.Audio(pcmBytes))
        }
    }

    fun enqueueEndOfTurn() {
        synchronized(stateLock) {
            if (running.get() && track != null) {
                queue.offer(PlaybackItem.EndOfTurn)
            } else {
                isPlayingOrQueued = false
                onPlaybackFinished()
            }
        }
    }

    fun clear() {
        synchronized(stateLock) {
            // Release AudioTrack cleanly instead of keeping hardware DSP spinning after interrupt!
            stopLocked(resetPlayingFlag = true)
        }
    }

    fun stop() {
        synchronized(stateLock) {
            stopLocked(resetPlayingFlag = true)
        }
    }

    private fun stopLocked(resetPlayingFlag: Boolean) {
        running.set(false)
        queue.clear()
        if (resetPlayingFlag) isPlayingOrQueued = false
        onLipSync(0f)
        val prevThread = playThread
        playThread = null
        if (prevThread != null && prevThread !== Thread.currentThread()) {
            prevThread.interrupt()
        }
        val prevTrack = track
        track = null
        try {
            prevTrack?.stop()
        } catch (_: Throwable) {}
        try {
            prevTrack?.release()
        } catch (_: Throwable) {}
    }

    private fun computeRms(pcm16Le: ByteArray): Float {
        val count = pcm16Le.size / 2
        if (count == 0) return 0f
        var sumSq = 0.0
        var i = 0
        while (i + 1 < pcm16Le.size) {
            val lo = pcm16Le[i].toInt() and 0xFF
            val hi = pcm16Le[i + 1].toInt()
            val sample = (hi shl 8) or lo
            sumSq += sample * sample
            i += 2
        }
        return (sqrt(sumSq / count) / 32768.0).toFloat()
    }
}
