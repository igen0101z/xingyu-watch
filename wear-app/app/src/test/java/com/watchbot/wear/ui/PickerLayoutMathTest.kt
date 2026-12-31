package com.watchbot.wear.ui

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import kotlin.math.abs
import kotlin.math.hypot

class PickerLayoutMathTest {

    @Test
    fun languageRowsAtLeast48DpAcrossAllWatchFormFactors() {
        val screens = listOf(
            Triple(454f, 454f, true),   // Large Round (227 dp)
            Triple(384f, 384f, true),   // Small Round (192 dp)
            Triple(360f, 360f, false),  // Square (180 dp)
        )
        val density = 2f
        for ((w, h, round) in screens) {
            for (count in listOf(2, 5)) {
                val layout = PickerLayoutMath.computeLanguageLayout(
                    count = count,
                    widthPx = w,
                    heightPx = h,
                    density = density,
                    isRound = round,
                    activeIndex = 0,
                )
                assertEquals(count, layout.rows.size)
                assertTrue("Row height must be >= 48dp", layout.rowHeightPx >= 48f * density - 0.01f)
                for (row in layout.rows) {
                    assertTrue(row.left >= 0f)
                    assertTrue(row.right <= w)
                    assertTrue(row.width >= 100f * density)
                }
            }
        }
    }

    @Test
    fun twoLanguagesCenteredWithoutScrollAndFiveLanguagesScrollable() {
        val density = 2f
        val two = PickerLayoutMath.computeLanguageLayout(2, 454f, 454f, density, isRound = true, activeIndex = 1)
        assertEquals(0f, two.maxScrollY, 0.01f)
        assertEquals(0f, two.initialScrollY, 0.01f)
        val groupCenterY = (two.rows.first().top + two.rows.last().bottom) * 0.5f
        assertTrue("2 languages should be vertically centered", abs(groupCenterY - 227f) < 1f)

        val five = PickerLayoutMath.computeLanguageLayout(5, 384f, 384f, density, isRound = true, activeIndex = 3)
        assertTrue("5 languages must require scrolling", five.maxScrollY > 0f)
        assertTrue("Active row 3 should scroll into view", five.initialScrollY > 0f)
        val activeScreenY = five.rows[3].centerY - five.initialScrollY
        assertTrue(activeScreenY in 60f..324f)
    }

    @Test
    fun languageHitTestDistinguishesRowsAndBlankSpace() {
        val density = 2f
        val layout = PickerLayoutMath.computeLanguageLayout(2, 454f, 454f, density, isRound = true)
        val r0 = layout.rows[0]
        val r1 = layout.rows[1]
        assertEquals(0, PickerLayoutMath.hitTestLanguageRow(layout, 227f, r0.centerY, 0f, density = density))
        assertEquals(1, PickerLayoutMath.hitTestLanguageRow(layout, 227f, r1.centerY, 0f, density = density))
        assertEquals(-1, PickerLayoutMath.hitTestLanguageRow(layout, 227f, 20f, 0f, density = density))
        assertEquals(-1, PickerLayoutMath.hitTestLanguageRow(layout, 227f, 434f, 0f, density = density))
    }

    @Test
    fun characterHoneycombAndSquareGridGeometryAndMin48Dp() {
        val screens = listOf(
            Triple(454f, 454f, true),   // Large Round (227 dp)
            Triple(384f, 384f, true),   // Small Round (192 dp)
            Triple(360f, 360f, false),  // Square (180 dp)
        )
        val density = 2f
        for ((w, h, round) in screens) {
            for (count in listOf(1, 2, 7, 8, 24)) {
                val layout = PickerLayoutMath.computeCharacterLayout(count, w, h, density, round)
                assertEquals(count, layout.cells.size)
                assertTrue(
                    "Avatar diameter must be >= 48dp on ($w,$h,round=$round)",
                    layout.avatarDiameterPx >= 48f * density - 0.01f,
                )
                // No overlapping avatars
                for (i in layout.cells.indices) {
                    val a = layout.cells[i]
                    assertTrue(a.centerX - a.radiusPx >= 0f)
                    assertTrue(a.centerX + a.radiusPx <= w)
                    for (j in i + 1 until layout.cells.size) {
                        val b = layout.cells[j]
                        val dist = hypot(a.centerX - b.centerX, a.centerY - b.centerY)
                        assertTrue("Cells $i and $j overlap: dist=$dist < diam=${layout.avatarDiameterPx}", dist >= layout.avatarDiameterPx + 2f)
                    }
                }
                // 24 characters must scroll; 1 & 2 never scroll
                if (count == 24) assertTrue(layout.maxScrollY > 0f)
                if (count <= 2) assertEquals(0f, layout.maxScrollY, 0.01f)
            }
        }
        // Round honeycomb alternates 2, 3, 2, 3...
        assertEquals(listOf(2, 3, 2), PickerLayoutMath.characterRowCounts(7, isRound = true))
        assertEquals(listOf(2, 3, 2, 1), PickerLayoutMath.characterRowCounts(8, isRound = true))
        // Square always 3 per row
        assertEquals(listOf(3, 3, 1), PickerLayoutMath.characterRowCounts(7, isRound = false))
        assertEquals(listOf(3, 3, 2), PickerLayoutMath.characterRowCounts(8, isRound = false))
        assertEquals(listOf(3, 3, 3, 3, 3, 3, 3, 3), PickerLayoutMath.characterRowCounts(24, isRound = false))
    }

    @Test
    fun fixedCharacterOrderSwapsOnlyActiveAndCenterAcrossThreeSwitches() {
        val roster = listOf("a", "b", "c", "d", "e", "f", "g", "h")
        // Initial sync puts active "d" into centerSlot=3 (already at 3)
        val order0 = PickerLayoutMath.syncCharacterOrder(roster, roster, activeId = "d", isRound = true)
        assertEquals(listOf("a", "b", "c", "d", "e", "f", "g", "h"), order0)

        // Switch 1: d -> g (slot 6 swaps with slot 3; a,b,c,e,f,h MUST NOT move)
        val order1 = PickerLayoutMath.syncCharacterOrder(order0, roster, activeId = "g", isRound = true)
        assertEquals(listOf("a", "b", "c", "g", "e", "f", "d", "h"), order1)

        // Switch 2: g -> b (slot 1 swaps with slot 3; a,c,e,f,d,h MUST NOT move)
        val order2 = PickerLayoutMath.syncCharacterOrder(order1, roster, activeId = "b", isRound = true)
        assertEquals(listOf("a", "g", "c", "b", "e", "f", "d", "h"), order2)

        // Switch 3: b -> e (slot 4 swaps with slot 3; a,g,c,f,d,h MUST NOT move)
        val order3 = PickerLayoutMath.syncCharacterOrder(order2, roster, activeId = "e", isRound = true)
        assertEquals(listOf("a", "g", "c", "e", "b", "f", "d", "h"), order3)

        // Re-opening with same active "e" keeps exact order
        val reopened = PickerLayoutMath.syncCharacterOrder(order3, roster, activeId = "e", isRound = true)
        assertEquals(order3, reopened)

        // Adding "i" appends at the end; deleting "c" removes only "c"
        val updatedRoster = listOf("a", "b", "d", "e", "f", "g", "h", "i")
        val afterAddDelete = PickerLayoutMath.syncCharacterOrder(order3, updatedRoster, activeId = "e", isRound = true)
        // Before active-center swap: [a, g, e, b, f, d, h, i] -> e is at index 2, swaps with index 3 ("b")
        assertEquals(listOf("a", "g", "b", "e", "f", "d", "h", "i"), afterAddDelete)
        assertEquals("i", afterAddDelete.last())
        assertTrue("c" !in afterAddDelete)
    }

    @Test
    fun roundCharacterEdgeShrinksOnlyNearRimAndHitTestFindsCells() {
        val density = 2f
        val layout = PickerLayoutMath.computeCharacterLayout(8, 454f, 454f, density, isRound = true)
        val centerCell = layout.cells[layout.centerSlotIndex]
        val centerEdge = PickerLayoutMath.roundCharacterEdgeTransform(centerCell.centerX, centerCell.centerY, 454f, 454f, isRound = true)
        assertEquals(1f, centerEdge.scale, 0.01f)

        val eighthCell = layout.cells[7] // peeks near bottom bezel
        val rimEdge = PickerLayoutMath.roundCharacterEdgeTransform(eighthCell.centerX, eighthCell.centerY, 454f, 454f, isRound = true)
        assertTrue("Peeking bottom avatar should shrink near round bezel: scale=${rimEdge.scale}", rimEdge.scale < 0.85f)

        // Hit-testing center cell hits centerSlotIndex; hitting top-left corner blank space returns -1
        assertEquals(
            layout.centerSlotIndex,
            PickerLayoutMath.hitTestCharacterCell(layout, centerCell.centerX, centerCell.centerY, 0f, 454f, 454f, true),
        )
        assertEquals(
            -1,
            PickerLayoutMath.hitTestCharacterCell(layout, 20f, 20f, 0f, 454f, 454f, true),
        )
    }
}
