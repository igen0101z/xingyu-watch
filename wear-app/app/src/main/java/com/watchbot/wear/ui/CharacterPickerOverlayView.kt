package com.watchbot.wear.ui

import android.content.Context
import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.LinearGradient
import android.graphics.Paint
import android.graphics.Path
import android.graphics.RadialGradient
import android.graphics.RectF
import android.graphics.Shader
import android.graphics.Typeface
import android.os.SystemClock
import android.text.TextPaint
import android.text.TextUtils
import android.util.AttributeSet
import android.util.TypedValue
import android.view.InputDevice
import android.view.KeyEvent
import android.view.MotionEvent
import android.view.View
import android.view.ViewConfiguration
import androidx.core.content.ContextCompat
import com.watchbot.wear.R
import com.watchbot.wear.avatar.FaceCacheManager
import com.watchbot.wear.net.WatchProfileItem
import kotlin.math.abs
import kotlin.math.max
import kotlin.math.min

/**
 * Redesigned Wear OS quick pickers for long-press date & battery (A-M10):
 * - Language menu (long-press battery): full names ("中文", "日本語", ...) that look like the language page of the
 *   settings, >= 48 dp tall, centered when fitting and vertically scrollable when overflowing.
 * - Character menu (long-press date): avatar honeycomb (2-3 alternating on round watches) or
 *   3-per-row grid (on square watches), >= 48 dp avatars using cached `face.webp` or accent-circle
 *   first-letter fallback, active character centered with accent ring, hovered/rotary name at top,
 *   vertical-only scroll with round-edge shrinking, and fixed positions (swap-with-center on switch).
 *
 * Shared interactions:
 * - A long press only opens the menu. The finger that opened it does nothing more until it is lifted; then tap, scroll up
 *   and down, or turn the bezel.
 * - Tap blank space, swipe right, or Back button closes without switching.
 */
class CharacterPickerOverlayView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
) : View(context, attrs) {

    private enum class Mode {
        LANGUAGE,
        CHARACTER,
    }

    var onSelectProfile: ((WatchProfileItem) -> Unit)? = null
    var onHoverDetent: (() -> Unit)? = null
    var onClosed: (() -> Unit)? = null

    private var mode: Mode = Mode.CHARACTER

    // Shared overlay state
    private var activeItemId: String = "qianwen"
    private var hoveredIndex: Int = -1
    private var isOpen: Boolean = false

    // Tap / vertical scroll / right-swipe state (once the finger that opened the menu is lifted)
    private val touchSlop: Float = ViewConfiguration.get(context).scaledTouchSlop.toFloat()
    private val density: Float = context.resources.displayMetrics.density
    private var touchDownX: Float = 0f
    private var touchDownY: Float = 0f
    private var touchStartScrollY: Float = 0f
    private var isVerticalScrolling: Boolean = false
    private var isSwipingRight: Boolean = false
    private var swipeOffsetX: Float = 0f
    private var scrollOffsetY: Float = 0f

    // Smooth <= 200ms fade + subtle scale open/close animation
    private var animProgress: Float = 0f
    private var animStartProgress: Float = 0f
    private var animTargetProgress: Float = 0f
    private var animStartMs: Long = 0L
    private val animDurationMs: Long = 170L

    // --- Language mode state ---
    private var languageOptions: List<SpokenLanguage> = emptyList()
    private var languageAccentHex: String = WatchConsoleTheme.DEFAULT_THEME
    private var languageLayout: PickerLayoutMath.LanguageLayout =
        PickerLayoutMath.LanguageLayout(emptyList(), 48f * density, 0f, 0f)
    private var onSelectLanguage: ((SpokenLanguage) -> Unit)? = null
    private var needsInitialScroll: Boolean = false

    // --- Character mode state ---
    private var orderedProfiles: List<WatchProfileItem> = emptyList()
    private var characterLayout: PickerLayoutMath.CharacterLayout =
        PickerLayoutMath.CharacterLayout(emptyList(), 48f * density, 0, 18f * density, 120f * density, 30f * density, 0f, 0f)
    private var faceCacheManager: FaceCacheManager? = null
    private var activeGatewayWsUrl: String = ""
    private val avatarBitmaps = HashMap<String, Bitmap>()

    // Reusable drawing geometry & paints (zero allocation inside draw loops)
    private val rowRect = RectF()
    private val avatarDstRect = RectF()
    private val avatarClipPath = Path()

    private val dimPaint = Paint(Paint.ANTI_ALIAS_FLAG)
    private val headerScrimPaint = Paint(Paint.ANTI_ALIAS_FLAG)
    private val rowFillPaint = Paint(Paint.ANTI_ALIAS_FLAG)
    private val rowBorderPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
    }
    private val rowTextPaint = TextPaint(Paint.ANTI_ALIAS_FLAG)
    private val check = ContextCompat.getDrawable(context, R.drawable.ic_lucide_check)?.mutate()
    private val avatarBgPaint = Paint(Paint.ANTI_ALIAS_FLAG)
    private val avatarBmpPaint = Paint(Paint.ANTI_ALIAS_FLAG or Paint.FILTER_BITMAP_FLAG)
    private val avatarLetterPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.WHITE
        textAlign = Paint.Align.CENTER
        typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
    }
    private val avatarRingPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
    }
    private val headerNamePaint = TextPaint(Paint.ANTI_ALIAS_FLAG).apply {
        textAlign = Paint.Align.CENTER
        typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
        setShadowLayer(4f * context.resources.displayMetrics.density, 0f, context.resources.displayMetrics.density, Color.argb(220, 0, 0, 0))
    }

    val isShowing: Boolean
        get() = isOpen

    init {
        visibility = GONE
        isFocusable = true
        isFocusableInTouchMode = true
    }

    /**
     * Open the A-M10 vertical full-name language picker (long-press battery).
     */
    fun openLanguages(
        options: List<SpokenLanguage>,
        currentId: String,
        accentThemeColor: String,
        onSelect: (SpokenLanguage) -> Unit,
    ) {
        if (options.isEmpty()) return
        mode = Mode.LANGUAGE
        languageOptions = options
        languageAccentHex = accentThemeColor
        onSelectLanguage = onSelect
        activeItemId = currentId
        val activeIdx = options.indexOfFirst { it.id == currentId }.let { if (it >= 0) it else 0 }
        hoveredIndex = activeIdx
        beginOpen()
    }

    /**
     * Open the A-M10 honeycomb/grid avatar character picker (long-press date).
     * `orderedRoster` must already be synced with fixed positions so `currentId` sits at `centerSlotIndex`.
     */
    fun openCharacters(
        orderedRoster: List<WatchProfileItem>,
        currentId: String,
        faceCache: FaceCacheManager?,
        gatewayWsUrl: String,
    ) {
        if (orderedRoster.isEmpty()) return
        mode = Mode.CHARACTER
        orderedProfiles = orderedRoster
        faceCacheManager = faceCache
        activeGatewayWsUrl = gatewayWsUrl
        activeItemId = currentId
        val activeIdx = orderedRoster.indexOfFirst { it.id == currentId }.let { if (it >= 0) it else 0 }
        hoveredIndex = activeIdx
        preloadAvatars(orderedRoster)
        beginOpen()
    }

    private fun beginOpen() {
        isOpen = true
        isVerticalScrolling = false
        isSwipingRight = false
        swipeOffsetX = 0f
        needsInitialScroll = true
        visibility = VISIBLE
        startAnim(1f)
        recomputeLayoutIfPossible()
        requestFocus()
        invalidate()
    }

    private fun preloadAvatars(roster: List<WatchProfileItem>) {
        avatarBitmaps.clear()
        val mgr = faceCacheManager ?: return
        val wsUrl = activeGatewayWsUrl
        for (p in roster) {
            val aid = p.avatarId
            if (avatarBitmaps.containsKey(aid)) continue
            val cached = mgr.loadFace(aid, wsUrl) { bmp ->
                if (bmp != null && !bmp.isRecycled) {
                    avatarBitmaps[aid] = bmp
                    if (isOpen && mode == Mode.CHARACTER) {
                        invalidate()
                    }
                }
            }
            if (cached != null && !cached.isRecycled) {
                avatarBitmaps[aid] = cached
            }
        }
    }

    fun dismiss() {
        if (!isOpen) return
        isOpen = false
        isVerticalScrolling = false
        isSwipingRight = false
        startAnim(0f)
        invalidate()
        onClosed?.invoke()
    }

    private fun startAnim(target: Float) {
        animStartProgress = animProgress
        animTargetProgress = target
        animStartMs = SystemClock.uptimeMillis()
    }

    private fun currentMaxScrollY(): Float = when (mode) {
        Mode.LANGUAGE -> languageLayout.maxScrollY
        Mode.CHARACTER -> characterLayout.maxScrollY
    }

    private fun isRoundScreen(): Boolean = resources.configuration.isScreenRound

    private fun recomputeLayoutIfPossible() {
        val w = width.toFloat()
        val h = height.toFloat()
        if (w <= 0f || h <= 0f) return
        when (mode) {
            Mode.LANGUAGE -> {
                if (languageOptions.isEmpty()) return
                val activeIdx = languageOptions.indexOfFirst { it.id == activeItemId }.let { if (it >= 0) it else 0 }
                languageLayout = PickerLayoutMath.computeLanguageLayout(
                    count = languageOptions.size,
                    widthPx = w,
                    heightPx = h,
                    density = density,
                    isRound = isRoundScreen(),
                    activeIndex = activeIdx,
                )
                if (needsInitialScroll) {
                    scrollOffsetY = languageLayout.initialScrollY
                    needsInitialScroll = false
                } else {
                    scrollOffsetY = scrollOffsetY.coerceIn(0f, languageLayout.maxScrollY)
                }
            }
            Mode.CHARACTER -> {
                if (orderedProfiles.isEmpty()) return
                characterLayout = PickerLayoutMath.computeCharacterLayout(
                    count = orderedProfiles.size,
                    widthPx = w,
                    heightPx = h,
                    density = density,
                    isRound = isRoundScreen(),
                )
                if (needsInitialScroll) {
                    scrollOffsetY = characterLayout.initialScrollY
                    needsInitialScroll = false
                } else {
                    scrollOffsetY = scrollOffsetY.coerceIn(0f, characterLayout.maxScrollY)
                }
            }
        }
    }

    private fun hitTestCurrent(x: Float, y: Float): Int = when (mode) {
        Mode.LANGUAGE -> PickerLayoutMath.hitTestLanguageRow(
            layout = languageLayout,
            x = x,
            y = y,
            scrollY = scrollOffsetY,
            density = density,
        )
        Mode.CHARACTER -> PickerLayoutMath.hitTestCharacterCell(
            layout = characterLayout,
            x = x,
            y = y,
            scrollY = scrollOffsetY,
            widthPx = width.toFloat(),
            heightPx = height.toFloat(),
            isRound = isRoundScreen(),
        )
    }

    private fun confirmOrCancel(index: Int) {
        when (mode) {
            Mode.LANGUAGE -> {
                val chosen = languageOptions.getOrNull(index)
                val callback = onSelectLanguage
                dismiss()
                if (chosen != null && chosen.id != activeItemId) {
                    callback?.invoke(chosen)
                }
            }
            Mode.CHARACTER -> {
                val chosen = orderedProfiles.getOrNull(index)
                val callback = onSelectProfile
                dismiss()
                if (chosen != null && chosen.id != activeItemId) {
                    callback?.invoke(chosen)
                }
            }
        }
    }

    override fun onTouchEvent(event: MotionEvent): Boolean {
        if (!isOpen) return false

        recomputeLayoutIfPossible()
        val maxScroll = currentMaxScrollY()
        when (event.actionMasked) {
            MotionEvent.ACTION_DOWN -> {
                touchDownX = event.x
                touchDownY = event.y
                touchStartScrollY = scrollOffsetY
                isVerticalScrolling = false
                isSwipingRight = false
                swipeOffsetX = 0f
                val hit = hitTestCurrent(event.x, event.y)
                if (hit >= 0 && hit != hoveredIndex) {
                    hoveredIndex = hit
                    onHoverDetent?.invoke()
                    invalidate()
                }
                return true
            }
            MotionEvent.ACTION_MOVE -> {
                val dx = event.x - touchDownX
                val dy = event.y - touchDownY
                if (!isSwipingRight && !isVerticalScrolling) {
                    if (dx > touchSlop * 2.0f && dx > abs(dy) * 1.6f) {
                        isSwipingRight = true
                    } else if (abs(dy) > touchSlop && abs(dy) >= abs(dx) && maxScroll > 0.5f) {
                        isVerticalScrolling = true
                    }
                }
                if (isSwipingRight) {
                    swipeOffsetX = dx.coerceAtLeast(0f) * 0.5f
                    invalidate()
                } else if (isVerticalScrolling) {
                    scrollOffsetY = (touchStartScrollY - dy).coerceIn(0f, maxScroll)
                    invalidate()
                }
                return true
            }
            MotionEvent.ACTION_UP -> {
                when {
                    isSwipingRight -> {
                        val dx = event.x - touchDownX
                        isSwipingRight = false
                        if (dx > width * 0.24f) {
                            dismiss()
                        } else {
                            swipeOffsetX = 0f
                            invalidate()
                        }
                    }
                    isVerticalScrolling -> {
                        isVerticalScrolling = false
                    }
                    else -> {
                        val hit = hitTestCurrent(event.x, event.y)
                        confirmOrCancel(hit)
                    }
                }
                return true
            }
            MotionEvent.ACTION_CANCEL -> {
                isVerticalScrolling = false
                isSwipingRight = false
                swipeOffsetX = 0f
                invalidate()
                return true
            }
        }
        return true
    }

    override fun onGenericMotionEvent(event: MotionEvent): Boolean {
        if (!isOpen) return super.onGenericMotionEvent(event)
        if (event.action == MotionEvent.ACTION_SCROLL &&
            (event.isFromSource(InputDevice.SOURCE_ROTARY_ENCODER) ||
                event.isFromSource(InputDevice.SOURCE_CLASS_POINTER))
        ) {
            val axisVal = if (event.isFromSource(InputDevice.SOURCE_ROTARY_ENCODER)) {
                event.getAxisValue(MotionEvent.AXIS_SCROLL)
            } else {
                val vscroll = event.getAxisValue(MotionEvent.AXIS_VSCROLL)
                if (abs(vscroll) > 0.01f) vscroll else event.getAxisValue(MotionEvent.AXIS_SCROLL)
            }
            val delta = -axisVal
            if (abs(delta) > 0.05f) {
                recomputeLayoutIfPossible()
                val count = when (mode) {
                    Mode.LANGUAGE -> languageOptions.size
                    Mode.CHARACTER -> orderedProfiles.size
                }
                if (count > 0) {
                    val step = if (delta > 0f) 1 else -1
                    val cur = if (hoveredIndex in 0 until count) hoveredIndex else 0
                    val next = (cur + step).coerceIn(0, count - 1)
                    if (next != hoveredIndex) {
                        hoveredIndex = next
                        scrollToFocusItem(next)
                        onHoverDetent?.invoke()
                        invalidate()
                    }
                }
            }
            return true
        }
        return super.onGenericMotionEvent(event)
    }

    private fun scrollToFocusItem(index: Int) {
        val h = height.toFloat()
        if (h <= 0f) return
        when (mode) {
            Mode.LANGUAGE -> {
                if (languageLayout.maxScrollY <= 0f) return
                val row = languageLayout.rows.getOrNull(index) ?: return
                scrollOffsetY = (row.centerY - h * 0.5f).coerceIn(0f, languageLayout.maxScrollY)
            }
            Mode.CHARACTER -> {
                if (characterLayout.maxScrollY <= 0f) return
                val cell = characterLayout.cells.getOrNull(index) ?: return
                val targetCenterY = (characterLayout.headerScrimBottomY + h) * 0.5f
                scrollOffsetY = (cell.centerY - targetCenterY).coerceIn(0f, characterLayout.maxScrollY)
            }
        }
    }

    override fun onKeyUp(keyCode: Int, event: KeyEvent?): Boolean {
        if (isOpen && (keyCode == KeyEvent.KEYCODE_DPAD_CENTER || keyCode == KeyEvent.KEYCODE_ENTER)) {
            val count = if (mode == Mode.LANGUAGE) languageOptions.size else orderedProfiles.size
            if (hoveredIndex in 0 until count) {
                confirmOrCancel(hoveredIndex)
                return true
            }
        }
        return super.onKeyUp(keyCode, event)
    }

    override fun onSizeChanged(w: Int, h: Int, oldw: Int, oldh: Int) {
        super.onSizeChanged(w, h, oldw, oldh)
        if (isOpen) {
            recomputeLayoutIfPossible()
        }
    }

    override fun onDraw(canvas: Canvas) {
        val now = SystemClock.uptimeMillis()
        if (animProgress != animTargetProgress) {
            val t = ((now - animStartMs).toFloat() / animDurationMs).coerceIn(0f, 1f)
            val eased = 1f - (1f - t) * (1f - t) * (1f - t)
            animProgress = animStartProgress + (animTargetProgress - animStartProgress) * eased
            if (t < 1f) {
                postInvalidateOnAnimation()
            } else {
                animProgress = animTargetProgress
                if (!isOpen && animProgress <= 0.001f) {
                    swipeOffsetX = 0f
                    visibility = GONE
                    return
                }
            }
        }
        if (animProgress <= 0.001f) return

        when (mode) {
            Mode.LANGUAGE -> drawLanguageMenu(canvas)
            Mode.CHARACTER -> drawCharacterMenu(canvas)
        }
    }

    private fun drawDimBackdrop(canvas: Canvas, alphaFactor: Float) {
        val w = width.toFloat()
        val h = height.toFloat()
        val cx = w * 0.5f
        val cy = h * 0.5f
        val r = max(w, h) * 0.56f
        // Dim the live character behind the menu without turning the screen pitch black
        dimPaint.shader = RadialGradient(
            cx,
            cy,
            r,
            intArrayOf(
                Color.argb((168 * alphaFactor).toInt().coerceIn(0, 255), 8, 8, 12),
                Color.argb((212 * alphaFactor).toInt().coerceIn(0, 255), 4, 4, 8),
            ),
            floatArrayOf(0.28f, 1f),
            Shader.TileMode.CLAMP,
        )
        canvas.drawRect(0f, 0f, w, h, dimPaint)
        dimPaint.shader = null
    }

    private fun drawLanguageMenu(canvas: Canvas) {
        if (languageOptions.isEmpty()) return
        val w = width.toFloat()
        val h = height.toFloat()
        if (w <= 0f || h <= 0f) return
        recomputeLayoutIfPossible()

        val swipeAlpha = (1f - (swipeOffsetX / (w * 0.55f).coerceAtLeast(1f)) * 0.48f).coerceIn(0.45f, 1f)
        val masterAlpha = (animProgress * swipeAlpha).coerceIn(0f, 1f)

        drawDimBackdrop(canvas, masterAlpha)

        val palette = WatchConsoleTheme.paletteFor(languageAccentHex)
        val isRound = isRoundScreen()
        val openScale = 0.92f + 0.08f * animProgress

        canvas.save()
        canvas.translate(swipeOffsetX, 0f)
        canvas.scale(openScale, openScale, w * 0.5f, h * 0.5f)

        rowTextPaint.textSize = TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_SP, 15.5f, resources.displayMetrics)

        for (i in languageLayout.rows.indices) {
            val row = languageLayout.rows[i]
            val opt = languageOptions[i]
            val screenTop = row.top - scrollOffsetY
            val screenBottom = row.bottom - scrollOffsetY
            val screenCenterY = row.centerY - scrollOffsetY
            if (screenBottom < -row.height || screenTop > h + row.height) continue

            val edge = PickerLayoutMath.roundVerticalEdgeTransform(screenCenterY, h, isRound)
            val isActive = (opt.id == activeItemId)
            val isHovered = (i == hoveredIndex)
            val rowScale = edge.scale * (if (isHovered) 1.035f else 1f)
            val rowAlpha = (masterAlpha * edge.alpha).coerceIn(0f, 1f)

            val cx = (row.left + row.right) * 0.5f
            val halfW = row.width * 0.5f * rowScale
            val halfH = row.height * 0.5f * rowScale
            rowRect.set(cx - halfW, screenCenterY - halfH, cx + halfW, screenCenterY + halfH)
            val cornerR = 18f * density * rowScale
            val alphaInt = (255 * rowAlpha).toInt()

            rowFillPaint.color = withAlpha(if (isActive) palette.sel else WatchConsoleTheme.SURFACE_FIELD, alphaInt)
            canvas.drawRoundRect(rowRect, cornerR, cornerR, rowFillPaint)
            if (isHovered && !isActive) { // where the bezel is now; the one that is spoken is marked like in the settings
                rowBorderPaint.strokeWidth = 2f * density
                rowBorderPaint.color = withAlpha(palette.acc, (235 * rowAlpha).toInt())
                canvas.drawRoundRect(rowRect, cornerR, cornerR, rowBorderPaint)
            }

            rowTextPaint.typeface = Typeface.create("sans-serif-medium", if (isActive) Typeface.BOLD else Typeface.NORMAL)
            rowTextPaint.color = withAlpha(if (isActive) palette.onSel else WatchConsoleTheme.TEXT_PRIMARY, alphaInt)
            val textLeft = rowRect.left + 16f * density
            val checkSize = 18f * density
            val textRight = rowRect.right - 12f * density - (if (isActive) checkSize + 4f * density else 0f)
            val shown = TextUtils.ellipsize(opt.label, rowTextPaint, (textRight - textLeft).coerceAtLeast(24f * density), TextUtils.TruncateAt.END).toString()
            canvas.drawText(shown, textLeft, screenCenterY - (rowTextPaint.ascent() + rowTextPaint.descent()) * 0.5f, rowTextPaint)
            if (isActive) check?.let {
                val right = (rowRect.right - 12f * density).toInt()
                val top = (screenCenterY - checkSize * 0.5f).toInt()
                it.setTint(palette.acc)
                it.alpha = alphaInt.coerceIn(0, 255)
                it.setBounds(right - checkSize.toInt(), top, right, top + checkSize.toInt())
                it.draw(canvas)
            }
        }

        canvas.restore()
    }

    private fun drawCharacterMenu(canvas: Canvas) {
        if (orderedProfiles.isEmpty()) return
        val w = width.toFloat()
        val h = height.toFloat()
        if (w <= 0f || h <= 0f) return
        recomputeLayoutIfPossible()

        val swipeAlpha = (1f - (swipeOffsetX / (w * 0.55f).coerceAtLeast(1f)) * 0.48f).coerceIn(0.45f, 1f)
        val masterAlpha = (animProgress * swipeAlpha).coerceIn(0f, 1f)

        drawDimBackdrop(canvas, masterAlpha)

        val isRound = isRoundScreen()
        val compact = min(w, h) / density < 205f
        val openScale = 0.92f + 0.08f * animProgress

        canvas.save()
        canvas.translate(swipeOffsetX, 0f)
        canvas.scale(openScale, openScale, w * 0.5f, h * 0.5f)

        // Draw hovered cell last so its focus ring & slight pop scale sit cleanly on top
        val cells = characterLayout.cells
        val drawOrder = cells.indices.sortedBy { if (it == hoveredIndex) 1 else 0 }
        for (i in drawOrder) {
            val cell = cells[i]
            val profile = orderedProfiles[i]
            val screenX = cell.centerX
            val screenY = cell.centerY - scrollOffsetY
            if (screenY < -cell.radiusPx * 1.4f || screenY > h + cell.radiusPx * 1.4f) continue

            val edge = PickerLayoutMath.roundCharacterEdgeTransform(screenX, screenY, w, h, isRound)
            // Softly fade avatars as they tuck under the top name header while scrolling
            val topFade = if (screenY < characterLayout.headerScrimBottomY + cell.radiusPx * 0.55f) {
                ((screenY - characterLayout.headerScrimBottomY * 0.45f) / (cell.radiusPx * 1.0f)).coerceIn(0.15f, 1f)
            } else {
                1f
            }
            val isActive = (profile.id == activeItemId)
            val isHovered = (i == hoveredIndex)
            val focusScale = if (isHovered) 1.08f else 1f
            val curR = cell.radiusPx * edge.scale * focusScale
            val cellAlpha = (masterAlpha * edge.alpha * topFade).coerceIn(0f, 1f)
            val alphaInt = (255 * cellAlpha).toInt().coerceIn(0, 255)
            val charPalette = WatchConsoleTheme.paletteFor(profile.themeColor)

            // 1. Circular avatar (cached face.webp on dark disc or accent-circle + first letter fallback)
            val bmp = avatarBitmaps[profile.avatarId]
            if (bmp != null && !bmp.isRecycled) {
                avatarBgPaint.color = withAlpha(WatchConsoleTheme.SURFACE_MAIN, (242 * cellAlpha).toInt())
                canvas.drawCircle(screenX, screenY, curR, avatarBgPaint)
                avatarClipPath.reset()
                avatarClipPath.addCircle(screenX, screenY, curR, Path.Direction.CW)
                canvas.save()
                canvas.clipPath(avatarClipPath)
                val bw = bmp.width.toFloat().coerceAtLeast(1f)
                val bh = bmp.height.toFloat().coerceAtLeast(1f)
                val diam = curR * 2f
                val bmpScale = max(diam / bw, diam / bh)
                val sw = bw * bmpScale
                val sh = bh * bmpScale
                avatarDstRect.set(screenX - sw * 0.5f, screenY - sh * 0.5f, screenX + sw * 0.5f, screenY + sh * 0.5f)
                avatarBmpPaint.alpha = alphaInt
                canvas.drawBitmap(bmp, null, avatarDstRect, avatarBmpPaint)
                canvas.restore()
            } else {
                avatarBgPaint.color = withAlpha(charPalette.fill, alphaInt)
                canvas.drawCircle(screenX, screenY, curR, avatarBgPaint)
                avatarLetterPaint.textSize = curR * 0.96f
                avatarLetterPaint.color = withAlpha(Color.WHITE, alphaInt)
                val fm = avatarLetterPaint.fontMetrics
                val textY = screenY - (fm.ascent + fm.descent) * 0.5f
                canvas.drawText(WatchConsoleTheme.firstCharacterOf(profile.name), screenX, textY, avatarLetterPaint)
            }

            // 2. Outer rings: active character wears its accent color ring; hovered/rotary gets bright white focus ring
            if (isActive) {
                avatarRingPaint.strokeWidth = (if (isHovered) 3.2f else 2.8f) * density
                avatarRingPaint.color = withAlpha(charPalette.acc, alphaInt)
                canvas.drawCircle(screenX, screenY, curR + 2.4f * density, avatarRingPaint)
            } else if (isHovered) {
                avatarRingPaint.strokeWidth = 2.6f * density
                avatarRingPaint.color = withAlpha(Color.WHITE, (245 * cellAlpha).toInt())
                canvas.drawCircle(screenX, screenY, curR + 2.4f * density, avatarRingPaint)
            } else {
                avatarRingPaint.strokeWidth = 1.1f * density
                avatarRingPaint.color = withAlpha(WatchConsoleTheme.SURFACE_LINE, (205 * cellAlpha).toInt())
                canvas.drawCircle(screenX, screenY, curR + 0.6f * density, avatarRingPaint)
            }
        }

        // 3. Top gradient scrim + focused character name at the very top
        val scrimH = characterLayout.headerScrimBottomY + 14f * density
        headerScrimPaint.shader = LinearGradient(
            0f,
            0f,
            0f,
            scrimH,
            intArrayOf(
                Color.argb((238 * masterAlpha).toInt().coerceIn(0, 255), 6, 6, 10),
                Color.argb((190 * masterAlpha).toInt().coerceIn(0, 255), 6, 6, 10),
                Color.TRANSPARENT,
            ),
            floatArrayOf(0f, 0.65f, 1f),
            Shader.TileMode.CLAMP,
        )
        canvas.drawRect(0f, 0f, w, scrimH, headerScrimPaint)
        headerScrimPaint.shader = null

        headerNamePaint.textSize = (if (compact) 13.5f else 15f) * density
        headerNamePaint.color = withAlpha(WatchConsoleTheme.TEXT_PRIMARY, (255 * masterAlpha).toInt())
        val shownName = TextUtils.ellipsize(
            orderedProfiles.getOrNull(hoveredIndex)?.name.orEmpty(),
            headerNamePaint,
            characterLayout.headerMaxWidthPx,
            TextUtils.TruncateAt.END,
        ).toString()
        val labelBaseY = characterLayout.headerLabelCenterY - (headerNamePaint.ascent() + headerNamePaint.descent()) * 0.5f
        canvas.drawText(shownName, w * 0.5f, labelBaseY, headerNamePaint)

        canvas.restore()
    }

    private fun withAlpha(color: Int, alpha: Int): Int =
        (alpha.coerceIn(0, 255) shl 24) or (color and 0x00FFFFFF)
}
