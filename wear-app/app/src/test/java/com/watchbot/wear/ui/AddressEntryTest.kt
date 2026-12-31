package com.watchbot.wear.ui

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class AddressEntryTest {

    /** '<' is the delete key. */
    private fun type(keys: String, into: AddressEntry = AddressEntry()): AddressEntry {
        for (key in keys) when (key) {
            '.' -> into.dot()
            '<' -> into.delete()
            else -> into.digit(key - '0')
        }
        return into
    }

    @Test
    fun typedAsItStandsInTheConsole() {
        for (address in listOf("192.168.1.20", "10.0.0.5", "203.0.113.254", "10.0.0.10", "198.51.100.7", "192.168.1.1", "25.2.99.3")) {
            val entry = type(address)
            assertEquals(address, entry.text)
            assertTrue(address, entry.complete)
        }
    }

    @Test
    fun aFinishedNumberMovesOnWithoutTheDot() {
        assertEquals("192.168.1.20", type("1921681.20").text)
        assertEquals("198.51.100.7", type("198511007").text)
        assertEquals(1, type("0").at)
        assertEquals("25 can still become 255", 0, type("25").at)
        assertEquals("the last one stays", 3, type("192.168.1.255").at)
    }

    @Test
    fun aDotTooManySkipsNothing() {
        assertEquals("192.168.1.20", type("192..168...1.20").text)
        assertEquals(0, type("...").at)
        // Moved on to a number that is there already: the dot of habit leaves it alone
        val entry = AddressEntry(listOf("192", "168", "1", "20"))
        entry.goTo(0)
        type("172.", entry)
        assertEquals(1, entry.at)
    }

    @Test
    fun nothingAbove255() {
        assertEquals("192.168.1.25", type("192.168.1.256").text)
        assertEquals("192.168.1.30", type("192.168.1.300").text)
        assertEquals("192.168.1.7", type("192.168.1.07").text)
        assertEquals("192.168.1.0", type("192.168.1.00").text)
    }

    @Test
    fun aNumberThatIsThereIsReplaced() {
        val entry = AddressEntry(listOf("192", "168", "1", "20"))
        assertEquals(3, entry.at)
        assertTrue(entry.marked)
        assertEquals("192.168.1.35", type("35", entry).text)
        entry.goTo(1)
        assertEquals("192.51.1.35", type("51", entry).text)
        assertEquals(2, entry.at)
    }

    @Test
    fun deletingGoesBackwards() {
        assertEquals("192.168.1.2", type("192.168.1.20<").text)
        assertEquals("192.168.1", type("192.168.1.20<<").text)
        assertEquals("an empty one goes to the number before it", 2, type("192.168.1.20<<<").at)
        assertEquals("192.168", type("192.168.1.20<<<<").text)
        assertEquals("", type("192<<<<<<").text)
        assertEquals("192.168.1.8", type("192.168.1.20<<<<1.8").text)
        val whole = AddressEntry(listOf("192", "168", "1", "20"))
        assertEquals("a marked number goes at once", "192.168.1", type("<", whole).text)
    }

    @Test
    fun whatTheNumberKeysCanShow() {
        assertEquals("192.168.1.20", AddressEntry.of("192.168.1.20")!!.text)
        assertEquals(0, AddressEntry.of("")!!.at)
        val begun = AddressEntry.of("192.168.1")!!
        assertEquals(3, begun.at)
        assertFalse(begun.complete)
        assertFalse(AddressEntry.of("192.168.1.")!!.complete)
        assertFalse(AddressEntry.of("192..1.5")!!.complete)
        for (other in listOf("bot.example.com", "192.168.1.20:8000", "http://192.168.1.20", "192.168.1.300", "1.2.3.4.5", "1921.1.1.1", "[::1]")) {
            assertNull(other, AddressEntry.of(other))
        }
    }

    @Test
    fun chineseAndJapanesePunctuation() {
        assertEquals("192.168.1.20", AddressEntry.tidy(" 192。168．1｡20 "))
        assertEquals("192.168.1.20:8000", AddressEntry.tidy("192.168.1.20：8000"))
    }

    @Test
    fun theBeginningIsThatOfTheWatchItself() {
        assertEquals(listOf("192", "168", "1"), AddressEntry.sharedWith("192.168.1.77", 24))
        assertEquals(listOf("192", "168"), AddressEntry.sharedWith("192.168.1.77", 22))
        assertEquals(listOf("10"), AddressEntry.sharedWith("10.0.0.5", 8))
        assertEquals("never the whole address", 3, AddressEntry.sharedWith("10.0.0.5", 32).size)
        val entry = AddressEntry(AddressEntry.sharedWith("192.168.1.77", 24))
        assertEquals(3, entry.at)
        assertFalse(entry.marked)
        assertEquals("192.168.1.20", type("20", entry).text)
    }
}
