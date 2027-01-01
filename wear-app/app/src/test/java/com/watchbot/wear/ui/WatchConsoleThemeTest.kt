package com.watchbot.wear.ui

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import kotlin.math.pow

class WatchConsoleThemeTest {

    @Test
    fun extractHueAndStrengthMatchesConsoleLookJs() {
        // Blue (#3b82f6 -> OKLCH hue ~259.8 deg, saturated k = 1.0)
        val blue = WatchConsoleTheme.extractHueAndStrength("#3b82f6")
        assertNotNull(blue)
        assertEquals(259.8, blue!!.hueDeg, 0.5)
        assertEquals(1.0, blue.strengthK, 0.01)

        // Neutral grey (#808080 -> chroma ~0, k ~0)
        val grey = WatchConsoleTheme.extractHueAndStrength("#808080")
        assertNotNull(grey)
        assertTrue("Grey should have strengthK near 0, got ${grey!!.strengthK}", grey.strengthK < 0.01)

        // Invalid input returns null and paletteFor falls back to hue 280, k 1
        assertNull(WatchConsoleTheme.extractHueAndStrength("not-a-color"))
        val fallback = WatchConsoleTheme.paletteFor("not-a-color")
        assertEquals(280.0, fallback.hueDeg, 0.01)
        assertEquals(1.0, fallback.strengthK, 0.01)
    }

    @Test
    fun paletteMaintainsOpaqueReadableColorsAcrossCharacterHues() {
        val colors = listOf("#3b82f6", "#a855f7", "#ec4899", "#f97316", "#808080", "#ffffff", "#000000")
        for (hex in colors) {
            val p = WatchConsoleTheme.paletteFor(hex)
            // All ARGB colors must be opaque (alpha = 0xFF)
            assertEquals(0xFF, (p.sel ushr 24) and 0xFF)
            assertEquals(0xFF, (p.onSel ushr 24) and 0xFF)
            assertEquals(0xFF, (p.acc ushr 24) and 0xFF)
            assertEquals(0xFF, (p.fill ushr 24) and 0xFF)
            assertEquals(0xFF, (p.dim ushr 24) and 0xFF)
            // onSel and acc must be noticeably lighter than sel (L=0.87 / 0.80 vs L=0.305)
            val selLuma = approxLuma(p.sel)
            val onSelLuma = approxLuma(p.onSel)
            val accLuma = approxLuma(p.acc)
            assertTrue("onSel ($onSelLuma) should be much lighter than sel ($selLuma) for $hex", onSelLuma - selLuma > 100)
            assertTrue("acc ($accLuma) should be much lighter than sel ($selLuma) for $hex", accLuma - selLuma > 80)
        }
    }

    /**
     * A message and the badge under the clock (A-M18): the box lets a little of the drawing through, and must be readable
     * on white clothes as well as on black ones, whatever colour the character has. The heading of the badge has the accent.
     */
    @Test
    fun theWordsInABoxCanBeReadOnAnyClothesAndInAnyColour() {
        for (hex in listOf("#000000", "#1e1b4b", "#3b0764", "#072ff2", "#3b82f6", "#e11d48", "#ea580c", "#8b8b95", "#eab308", "#22c55e", "#ffffff")) {
            val colors = WatchConsoleTheme.paletteFor(hex)
            for (clothes in listOf(0xFFFFFFFF.toInt(), 0xFF000000.toInt())) {
                val box = over(WatchConsoleTheme.boxColor(colors), clothes)
                assertTrue("$hex: words", contrast(WatchConsoleTheme.boxText(colors), box) > 7.0)
                assertTrue("$hex: heading", contrast(colors.acc, box) > 4.5)
            }
        }
    }

    private fun over(color: Int, below: Int): Int {
        val part = (color ushr 24) / 255.0
        fun mix(shift: Int) = (((color shr shift) and 0xFF) * part + ((below shr shift) and 0xFF) * (1 - part)).toInt()
        return (0xFF shl 24) or (mix(16) shl 16) or (mix(8) shl 8) or mix(0)
    }

    /** As in the WCAG, 1 to 21. */
    private fun contrast(a: Int, b: Int): Double {
        fun light(c: Int): Double {
            fun part(shift: Int) = (((c shr shift) and 0xFF) / 255.0).let { if (it <= 0.04045) it / 12.92 else ((it + 0.055) / 1.055).pow(2.4) }
            return 0.2126 * part(16) + 0.7152 * part(8) + 0.0722 * part(0)
        }
        return (maxOf(light(a), light(b)) + 0.05) / (minOf(light(a), light(b)) + 0.05)
    }

    @Test
    fun firstCharacterHandlesCjkAsciiAndEmpty() {
        assertEquals("千", WatchConsoleTheme.firstCharacterOf("千問"))
        assertEquals("A", WatchConsoleTheme.firstCharacterOf("  Alice "))
        assertEquals("?", WatchConsoleTheme.firstCharacterOf("   "))
        assertEquals("?", WatchConsoleTheme.firstCharacterOf(null))
    }

    private fun approxLuma(argb: Int): Int {
        val r = (argb ushr 16) and 0xFF
        val g = (argb ushr 8) and 0xFF
        val b = argb and 0xFF
        return (r * 299 + g * 587 + b * 114) / 1000
    }

    @Test
    fun theBatteryIsOnlyMarkedWhenItRunsLow() {
        val usual = 0xFF123456.toInt()
        for (percent in listOf(null, 100, 26)) assertEquals(usual, WatchConsoleTheme.batteryColor(percent, usual))
        for (percent in listOf(25, 16)) assertEquals(WatchConsoleTheme.WARN, WatchConsoleTheme.batteryColor(percent, usual))
        for (percent in listOf(15, 0)) assertEquals(WatchConsoleTheme.BAD, WatchConsoleTheme.batteryColor(percent, usual))
    }

    @Test
    fun lighterGoesFromTheColourToWhite() {
        assertEquals(0xFF3B82F6.toInt(), WatchConsoleTheme.lighter(0xFF3B82F6.toInt(), 0f))
        assertEquals(0xFFFFFFFF.toInt(), WatchConsoleTheme.lighter(0xFF3B82F6.toInt(), 1f))
        assertEquals(0xFF7F7F7F.toInt(), WatchConsoleTheme.lighter(0xFF000000.toInt(), 0.5f))
    }

    @Test
    fun theRingStartsAndEndsABreathBright() {
        assertEquals(1f, StatusRing.brightness(0f), 0.001f)
        assertEquals(1f, StatusRing.brightness(1f), 0.001f)
        val all = (0..100).map { StatusRing.brightness(it / 100f) }
        assertEquals("dimmest in the middle", all.min(), StatusRing.brightness(0.5f), 0.001f)
        assertTrue("never gone", all.min() > 0.25f)
    }
}
