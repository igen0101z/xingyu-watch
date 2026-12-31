package com.watchbot.wear.audio

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Test

/** C-60: when the loudspeaker could not be opened, the connection broke and the watch believed for ever that it was speaking. */
class NoLoudspeakerTest {

    @Test
    fun theWordsStillAppearAndTheTurnEnds() { // on this computer there is no AudioTrack, so opening one always fails
        val words = ArrayList<String>()
        var ended = 0
        val player = WatchAudioPlayer(onLipSync = {}, onCue = { words.add(it) }, onPlaybackFinished = { ended += 1 })
        player.start(24000)
        player.enqueueCue("Hello")
        player.enqueue(ByteArray(4800))
        assertFalse(player.isPlayingOrQueued)
        player.enqueueEndOfTurn()
        assertEquals(listOf("Hello"), words)
        assertEquals(1, ended)
        assertFalse(player.isPlayingOrQueued)
    }
}
