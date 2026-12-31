package com.watchbot.wear.ui

/**
 * The four numbers of a local address while they are typed on the watch (C-84). It knows when a number is finished and
 * moves on by itself, so that "192.168.1.20" can be typed as it stands in the console. Plain Kotlin, tested without a watch.
 */
internal class AddressEntry(numbers: List<String> = emptyList()) {
    private val parts = Array(4) { numbers.getOrElse(it) { "" } }

    /** The number that is typed now, and whether all of it is marked: the next digit then takes its place. */
    var at = 0
        private set
    var marked = false
        private set

    val complete: Boolean get() = parts.all { it.isNotEmpty() }
    val text: String get() = parts.joinToString(".").trimEnd('.')

    init {
        goTo(parts.indexOfFirst { it.isEmpty() }.let { if (it < 0) 3 else it })
    }

    operator fun get(index: Int): String = parts[index]

    fun goTo(index: Int) {
        at = index
        marked = parts[index].isNotEmpty()
    }

    fun digit(digit: Int) {
        val now = (if (marked) "" else parts[at].removePrefix("0")) + digit
        if (now.toInt() > 255) return
        parts[at] = now
        marked = false
        // Finished when no other digit fits: 192, 26 to 99, and 0
        if (at < 3 && (now.length == 3 || now.toInt() > 25 || now == "0")) goTo(at + 1)
    }

    /** Only after a digit: people also press it when the watch has already moved on, and must not skip a number then. */
    fun dot() {
        if (at < 3 && !marked && parts[at].isNotEmpty()) goTo(at + 1)
    }

    fun delete() {
        when {
            parts[at].isEmpty() -> if (at > 0) goTo(at - 1)
            else -> {
                parts[at] = if (marked) "" else parts[at].dropLast(1)
                marked = false
            }
        }
    }

    companion object {
        /** The full stops and colons of Chinese and Japanese keyboards, which look right on the watch but are not. */
        fun tidy(typed: CharSequence): String =
            typed.toString().trim().replace(Regex("[。．｡]"), ".").replace('：', ':')

        /** Null when [address] is something else than four numbers, or the beginning of them: a name, or one with a port. */
        fun of(address: String): AddressEntry? {
            val numbers = address.split('.')
            if (numbers.size > 4 || address.any { it != '.' && it !in '0'..'9' }) return null
            if (numbers.any { it.length > 3 || (it.toIntOrNull() ?: 0) > 255 }) return null
            return AddressEntry(numbers.map { if (it.isEmpty()) it else it.toInt().toString() })
        }

        /** The numbers that every device in the watch's own network shares. */
        fun sharedWith(ownAddress: String, prefixLength: Int): List<String> =
            ownAddress.split('.').take((prefixLength / 8).coerceIn(0, 3))
    }
}
