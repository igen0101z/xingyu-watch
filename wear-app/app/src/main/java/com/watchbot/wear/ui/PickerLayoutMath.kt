package com.watchbot.wear.ui

import kotlin.math.abs
import kotlin.math.hypot
import kotlin.math.max
import kotlin.math.min
import kotlin.math.sqrt

/**
 * Pure-Kotlin layout & ordering math for A-M10 quick pickers (language list & character honeycomb/grid).
 * Kept free of Android framework dependencies so every screen geometry and swap invariant can be JVM unit-tested.
 */
object PickerLayoutMath {

    data class LanguageRowGeometry(
        val index: Int,
        val left: Float,
        val top: Float,
        val right: Float,
        val bottom: Float,
        val centerY: Float,
    ) {
        val height: Float get() = bottom - top
        val width: Float get() = right - left
    }

    data class LanguageLayout(
        val rows: List<LanguageRowGeometry>,
        val rowHeightPx: Float,
        val maxScrollY: Float,
        val initialScrollY: Float,
    )

    data class CharacterCellGeometry(
        val index: Int,
        val row: Int,
        val col: Int,
        val centerX: Float,
        val centerY: Float,
        val radiusPx: Float,
    )

    data class CharacterLayout(
        val cells: List<CharacterCellGeometry>,
        val avatarDiameterPx: Float,
        val centerSlotIndex: Int,
        val headerLabelCenterY: Float,
        val headerMaxWidthPx: Float,
        val headerScrimBottomY: Float,
        val maxScrollY: Float,
        val initialScrollY: Float,
    )

    data class EdgeTransform(
        val scale: Float,
        val alpha: Float,
    )

    // ==================== Language Menu Layout ====================

    /**
     * Compute vertical pill rows for the language picker:
     * - Every row is at least 48 dp tall (even on 192 dp Small Round and 180 dp Square).
     * - Centered vertically when all rows fit on screen; scrollable with safe top/bottom padding when overflowing.
     */
    fun computeLanguageLayout(
        count: Int,
        widthPx: Float,
        heightPx: Float,
        density: Float,
        isRound: Boolean,
        activeIndex: Int = 0,
    ): LanguageLayout {
        if (count <= 0 || widthPx <= 0f || heightPx <= 0f || density <= 0f) {
            return LanguageLayout(emptyList(), 48f * density, 0f, 0f)
        }
        val minDp = min(widthPx, heightPx) / density
        val compact = minDp < 205f
        val rowHeightDp = if (compact) 48f else 52f
        val gapDp = if (compact) 8f else 10f
        val rowH = rowHeightDp * density
        val gap = gapDp * density

        val sideInset = if (isRound) {
            max(widthPx * (if (compact) 0.135f else 0.145f), 22f * density)
        } else {
            max(14f * density, widthPx * 0.08f)
        }
        val rowLeft = sideInset
        val rowRight = (widthPx - sideInset).coerceAtLeast(rowLeft + 60f * density)

        val totalBlockH = count * rowH + (count - 1) * gap
        val safeTopPad = if (isRound) heightPx * 0.18f else 16f * density
        val safeBottomPad = if (isRound) heightPx * 0.18f else 16f * density
        val fitsCentered = totalBlockH + safeTopPad + safeBottomPad <= heightPx

        val startTop = if (fitsCentered) {
            (heightPx - totalBlockH) * 0.5f
        } else {
            safeTopPad
        }

        val rows = ArrayList<LanguageRowGeometry>(count)
        for (i in 0 until count) {
            val top = startTop + i * (rowH + gap)
            val bottom = top + rowH
            rows.add(
                LanguageRowGeometry(
                    index = i,
                    left = rowLeft,
                    top = top,
                    right = rowRight,
                    bottom = bottom,
                    centerY = (top + bottom) * 0.5f,
                )
            )
        }

        val maxScrollY = if (fitsCentered) {
            0f
        } else {
            (startTop + totalBlockH + safeBottomPad - heightPx).coerceAtLeast(0f)
        }

        val initialScrollY = if (maxScrollY <= 0f) {
            0f
        } else {
            val targetRow = rows.getOrNull(activeIndex.coerceIn(0, count - 1)) ?: rows.first()
            (targetRow.centerY - heightPx * 0.5f).coerceIn(0f, maxScrollY)
        }

        return LanguageLayout(
            rows = rows,
            rowHeightPx = rowH,
            maxScrollY = maxScrollY,
            initialScrollY = initialScrollY,
        )
    }

    /**
     * Gentle Wear OS round-bezel shrink & fade for rows nearing the top/bottom curve.
     * No-op on square watches (`isRound = false`).
     */
    fun roundVerticalEdgeTransform(
        screenCenterY: Float,
        viewportHeight: Float,
        isRound: Boolean,
    ): EdgeTransform {
        if (!isRound || viewportHeight <= 0f) return EdgeTransform(1f, 1f)
        val halfH = viewportHeight * 0.5f
        val normDist = abs(screenCenterY - halfH) / halfH.coerceAtLeast(1f)
        val edgeT = ((normDist - 0.58f) / 0.46f).coerceIn(0f, 1f)
        val curved = edgeT * edgeT
        return EdgeTransform(
            scale = 1f - curved * 0.18f,
            alpha = 1f - curved * 0.42f,
        )
    }

    /**
     * Hit-test a language row in viewport coordinates (`x`, `y` with current `scrollY`).
     * Returns row index or -1 when touching blank space.
     */
    fun hitTestLanguageRow(
        layout: LanguageLayout,
        x: Float,
        y: Float,
        scrollY: Float,
        density: Float,
    ): Int {
        if (layout.rows.isEmpty()) return -1
        val contentY = y + scrollY
        val padX = 4f * density
        val padY = 2f * density
        for (row in layout.rows) {
            if (x >= row.left - padX && x <= row.right + padX &&
                contentY >= row.top - padY && contentY <= row.bottom + padY
            ) {
                return row.index
            }
        }
        return -1
    }

    // ==================== Character Honeycomb / Grid Layout ====================

    /**
     * Row sizes for character avatars:
     * - Round watches: honeycomb alternating 2 and 3 (for n >= 5: 2, 3, 2, 3, ... so 7 forms a 2-3-2 hexagon).
     *   Small counts: 1 -> [1], 2 -> [2], 3 -> [3], 4 -> [3, 1].
     * - Square watches: 3 per row (1 -> [1], 2 -> [2], 3 -> [3], 4 -> [3, 1], 5 -> [3, 2], 6 -> [3, 3], ...).
     */
    fun characterRowCounts(count: Int, isRound: Boolean): List<Int> {
        if (count <= 0) return emptyList()
        if (!isRound) {
            val rows = ArrayList<Int>((count + 2) / 3)
            var rem = count
            while (rem > 0) {
                val take = min(3, rem)
                rows.add(take)
                rem -= take
            }
            return rows
        }
        return when (count) {
            1 -> listOf(1)
            2 -> listOf(2)
            3 -> listOf(3)
            4 -> listOf(3, 1)
            else -> {
                val rows = ArrayList<Int>()
                var rem = count
                var rowIdx = 0
                while (rem > 0) {
                    val cap = if (rowIdx % 2 == 0) 2 else 3
                    val take = min(cap, rem)
                    rows.add(take)
                    rem -= take
                    rowIdx++
                }
                rows
            }
        }
    }

    /**
     * Slot index where the currently active character sits in the center of the picker:
     * - Round: 1->0, 2->0, 3->1, 4->1, >=5->3 (center of the 3-item Row 1 in 2-3-2-... honeycomb).
     * - Square: 1->0, 2->0, 3->1, 4->1, 5->1, >=6->4 (center of Row 1 in 3-3-... grid).
     */
    fun centerSlotIndex(count: Int, isRound: Boolean): Int {
        if (count <= 1) return 0
        if (count == 2) return 0
        if (isRound) {
            return if (count >= 5) 3 else 1
        }
        return if (count >= 6) 4 else 1
    }

    /**
     * Reconcile persisted character order with the current roster and place `activeId` in `centerSlot`:
     * - Deleted IDs are removed.
     * - Newly added IDs are appended at the end (in roster order).
     * - If `activeId` is not already at `centerSlot`, ONLY `activeId` and the character currently
     *   in `centerSlot` swap positions — every other character stays at its exact fixed slot!
     */
    fun syncCharacterOrder(
        savedOrder: List<String>,
        availableIds: List<String>,
        activeId: String,
        isRound: Boolean,
    ): List<String> {
        if (availableIds.isEmpty()) return emptyList()
        val availableSet = availableIds.toHashSet()
        val result = ArrayList<String>(availableIds.size)
        val seen = HashSet<String>(availableIds.size)

        // 1. Keep still-existing saved IDs in their exact order
        for (id in savedOrder) {
            if (id in availableSet && seen.add(id)) {
                result.add(id)
            }
        }
        // 2. Append newly added characters at the end
        for (id in availableIds) {
            if (seen.add(id)) {
                result.add(id)
            }
        }

        // 3. Swap activeId with centerSlot (leaving everyone else untouched)
        val centerIdx = centerSlotIndex(result.size, isRound).coerceIn(0, result.lastIndex)
        val curActiveIdx = result.indexOf(activeId)
        if (curActiveIdx >= 0 && curActiveIdx != centerIdx) {
            val prevCenter = result[centerIdx]
            result[centerIdx] = result[curActiveIdx]
            result[curActiveIdx] = prevCenter
        }
        return result
    }

    /**
     * Compute avatar cell coordinates for the character picker:
     * - Avatar diameter is ALWAYS >= 48 dp (even on 192 dp Small Round and 180 dp Square).
     * - Round watches use alternating 2/3 honeycomb; Square watches use 3 per row.
     * - Active character (at `centerSlotIndex`) starts centered in the viewport; vertical-only scroll.
     */
    fun computeCharacterLayout(
        count: Int,
        widthPx: Float,
        heightPx: Float,
        density: Float,
        isRound: Boolean,
    ): CharacterLayout {
        val headerCy = (if (isRound) 18f else 14f) * density
        val headerScrimBottom = (if (isRound) 30f else 25f) * density
        if (count <= 0 || widthPx <= 0f || heightPx <= 0f || density <= 0f) {
            return CharacterLayout(
                cells = emptyList(),
                avatarDiameterPx = 48f * density,
                centerSlotIndex = 0,
                headerLabelCenterY = headerCy,
                headerMaxWidthPx = widthPx * 0.6f,
                headerScrimBottomY = headerScrimBottom,
                maxScrollY = 0f,
                initialScrollY = 0f,
            )
        }

        val minDp = min(widthPx, heightPx) / density
        val compact = minDp < 205f
        val avatarDp = if (compact) 48f else 54f
        val colStepDp = if (compact) 55f else 64f
        val rowStepDp = when {
            isRound && compact -> 49f
            isRound -> 56f
            compact -> 54f
            else -> 62f
        }

        val avatarPx = avatarDp * density
        val radiusPx = avatarPx * 0.5f
        val colStepPx = colStepDp * density
        val rowStepPx = rowStepDp * density

        val cx = widthPx * 0.5f
        val cy = heightPx * 0.5f
        val labelCy = if (isRound) {
            (if (compact) 16.5f else 20f) * density
        } else {
            (if (compact) 14f else 16f) * density
        }
        val scrimBottom = labelCy + (if (compact) 11f else 13f) * density
        val headerMaxW = if (isRound) {
            val r = min(widthPx, heightPx) * 0.5f
            val dy = (r - labelCy).coerceIn(0f, r * 0.95f)
            val chord = 2f * sqrt((r * r - dy * dy).coerceAtLeast(0f))
            (chord - 14f * density).coerceAtLeast(64f * density)
        } else {
            (widthPx - 20f * density).coerceAtLeast(64f * density)
        }

        val rowCounts = characterRowCounts(count, isRound)
        val centerSlot = centerSlotIndex(count, isRound)
        val numRows = rowCounts.size

        // Visual center of the usable content region below the top name label
        val visualCenterY = if (isRound) {
            cy + (if (compact) 7f else 8f) * density
        } else {
            (scrimBottom + heightPx) * 0.5f
        }

        // Find which row holds centerSlot
        var centerRow = 0
        var acc = 0
        for (rIdx in rowCounts.indices) {
            if (centerSlot < acc + rowCounts[rIdx]) {
                centerRow = rIdx
                break
            }
            acc += rowCounts[rIdx]
        }

        // Position rows so:
        // - For multi-row grids where centerRow == 1 (5+ round, 6+ square): Row 1 sits at visualCenterY at scroll=0
        // - For smaller grids (1-2 rows): the block is vertically centered around visualCenterY
        val row0Y = if (centerRow >= 1) {
            val desiredRow0 = visualCenterY - centerRow * rowStepPx
            val minRow0 = scrimBottom + radiusPx + 2f * density
            max(desiredRow0, minRow0)
        } else {
            val blockSpan = (numRows - 1) * rowStepPx
            visualCenterY - blockSpan * 0.5f
        }

        val cells = ArrayList<CharacterCellGeometry>(count)
        var slotIdx = 0
        for (rIdx in rowCounts.indices) {
            val colsInRow = rowCounts[rIdx]
            val rowY = row0Y + rIdx * rowStepPx
            val rowStartX = cx - (colsInRow - 1) * colStepPx * 0.5f
            for (cIdx in 0 until colsInRow) {
                cells.add(
                    CharacterCellGeometry(
                        index = slotIdx,
                        row = rIdx,
                        col = cIdx,
                        centerX = rowStartX + cIdx * colStepPx,
                        centerY = rowY,
                        radiusPx = radiusPx,
                    )
                )
                slotIdx++
            }
        }

        val lastRowY = cells.last().centerY
        val minBottomMargin = if (isRound) 10f * density else 6f * density
        val needsScroll = (lastRowY + radiusPx + minBottomMargin) > heightPx
        val scrollBottomPad = if (isRound) {
            max(heightPx * 0.24f, radiusPx + 22f * density)
        } else {
            max(16f * density, radiusPx * 0.6f)
        }
        val maxScrollY = if (needsScroll) {
            (lastRowY + radiusPx + scrollBottomPad - heightPx).coerceAtLeast(0f)
        } else {
            0f
        }

        return CharacterLayout(
            cells = cells,
            avatarDiameterPx = avatarPx,
            centerSlotIndex = centerSlot,
            headerLabelCenterY = labelCy,
            headerMaxWidthPx = headerMaxW,
            headerScrimBottomY = scrimBottom,
            maxScrollY = maxScrollY,
            initialScrollY = 0f,
        )
    }

    /**
     * Radial round-edge shrink for character avatars nearing the circular bezel edge.
     * Keeps the initial 7-character honeycomb at full >= 48 dp size while shrinking avatars
     * that peek at or scroll near the top/bottom circular rim so the user sees there is more below.
     * No-op on square watches (`isRound = false`).
     */
    fun roundCharacterEdgeTransform(
        screenX: Float,
        screenY: Float,
        widthPx: Float,
        heightPx: Float,
        isRound: Boolean,
    ): EdgeTransform {
        if (!isRound || widthPx <= 0f || heightPx <= 0f) return EdgeTransform(1f, 1f)
        val cx = widthPx * 0.5f
        val cy = heightPx * 0.5f
        val r = min(widthPx, heightPx) * 0.5f
        val norm = hypot(screenX - cx, screenY - cy) / r.coerceAtLeast(1f)
        val edgeT = ((norm - 0.68f) / 0.36f).coerceIn(0f, 1f)
        val curved = edgeT * edgeT
        return EdgeTransform(
            scale = 1f - curved * 0.36f,
            alpha = 1f - curved * 0.45f,
        )
    }

    /**
     * Hit-test character avatar circles in viewport coordinates (`x`, `y` with current `scrollY`).
     * Returns cell index or -1 when touching blank space.
     */
    fun hitTestCharacterCell(
        layout: CharacterLayout,
        x: Float,
        y: Float,
        scrollY: Float,
        widthPx: Float,
        heightPx: Float,
        isRound: Boolean,
    ): Int {
        if (layout.cells.isEmpty()) return -1
        // Touching the top header label area does not select a hidden avatar scrolled behind it
        if (y < layout.headerScrimBottomY * 0.72f) return -1
        var bestIdx = -1
        var bestDist = Float.MAX_VALUE
        for (cell in layout.cells) {
            val screenY = cell.centerY - scrollY
            if (screenY < layout.headerScrimBottomY * 0.5f || screenY > heightPx + cell.radiusPx * 0.4f) {
                continue
            }
            val edge = roundCharacterEdgeTransform(cell.centerX, screenY, widthPx, heightPx, isRound)
            val hitR = cell.radiusPx * edge.scale * 1.04f
            val d = hypot(x - cell.centerX, y - screenY)
            if (d <= hitR && d < bestDist) {
                bestDist = d
                bestIdx = cell.index
            }
        }
        return bestIdx
    }
}
