package com.watchbot.wear.ui

/**
 * The words on the main screen (A-M18). There are two kinds, and they never mix: what the character says is a subtitle,
 * what the watch or the Gateway has to say is a message and stands in a box. While a message is there the subtitle waits
 * behind it, and is seen again as soon as the message has gone.
 *
 * Plain Kotlin, so that a test can run it. The caller says what time it is, in milliseconds.
 */
internal class ScreenText {
    var subtitle = ""
        private set
    var message = ""
        private set
    private var subtitleHideAt = 0L // 0: it stays
    private var messageHideAt = 0L
    private var messageWaits = false
    private var messageSince = 0L
    private var hiddenSince = 0L // the screen is off: 0 while it is on

    /** One sentence, just as it is spoken. */
    fun say(sentence: String) {
        val cleaned = sentence.trim()
        if (cleaned.isEmpty()) return
        subtitle = cleaned
        subtitleHideAt = 0L
    }

    /** The answer as it is written. [append]: this is only the next part of it. */
    fun write(text: String, append: Boolean, final: Boolean, now: Long) {
        subtitle = lastSentence(if (append) subtitle + text else text)
        subtitleHideAt = if (final) now + 4500L else 0L
    }

    /** She has finished speaking: the last sentence stays a little longer. One that already had longer keeps that. */
    fun fadeSubtitle(delayMs: Long, now: Long) {
        if (subtitle.isNotBlank()) subtitleHideAt = maxOf(subtitleHideAt, now + delayMs)
    }

    /** [waits]: how something ended, such as why there is no answer. The time while nobody can see it does not count. */
    fun show(text: String, durationMs: Long, now: Long, waits: Boolean = false) {
        message = text.trim()
        messageWaits = waits
        messageSince = now
        messageHideAt = now + durationMs
    }

    fun screenOff(now: Long) {
        hiddenSince = now
    }

    fun screenOn(now: Long) {
        val unseen = now - maxOf(hiddenSince, messageSince)
        if (messageWaits && hiddenSince > 0L && messageHideAt > 0L && unseen < 60_000L) messageHideAt += unseen // later it is no news any more
        hiddenSince = 0L
    }

    /** Something else begins: neither of them belongs to it. */
    fun clear() {
        subtitle = ""
        message = ""
        subtitleHideAt = 0L
        messageHideAt = 0L
    }

    fun removeOld(now: Long) {
        if (subtitleHideAt in 1..now) {
            subtitle = ""
            subtitleHideAt = 0L
        }
        if (messageHideAt in 1..now) {
            message = ""
            messageHideAt = 0L
        }
    }

    private fun lastSentence(raw: String): String {
        val trimmed = raw.trim()
        if (trimmed.length <= 32) return trimmed
        return trimmed.split(SENTENCE_ENDS).map { it.trim() }.lastOrNull { it.isNotEmpty() } ?: trimmed
    }

    private companion object {
        val SENTENCE_ENDS = Regex("(?<=[。！？!?\\n])")
    }
}
