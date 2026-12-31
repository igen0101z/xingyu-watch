package com.watchbot.wear.ui

import android.annotation.SuppressLint
import android.content.Context
import android.content.res.ColorStateList
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.RectF
import android.graphics.Typeface
import android.graphics.drawable.Drawable
import android.graphics.drawable.GradientDrawable
import android.graphics.drawable.InsetDrawable
import android.graphics.drawable.RippleDrawable
import android.util.TypedValue
import android.view.Gravity
import android.view.HapticFeedbackConstants
import android.view.View
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.TextView
import androidx.core.content.ContextCompat
import com.watchbot.wear.R
import kotlin.math.min

/**
 * Number keys for the address of the Gateway (C-84). The keyboards of watches hide the dot behind several pages, or only
 * have the one of Chinese. A name, or an address with a port, still needs the keyboard: the "ABC" on the left.
 *
 * All measures are parts of a screen 226 wide, and every watch gets the same picture in its own size. What takes a tap is
 * larger than what is drawn: the keys leave no gap between them, only the check mark keeps away from the numbers.
 */
@SuppressLint("ViewConstructor")
internal class AddressPad(
    context: Context,
    private val colors: WatchConsoleTheme.Palette,
    private val onDone: (String) -> Unit,
    private val onKeyboard: (String) -> Unit,
) : FrameLayout(context) {
    private val screenW = context.resources.displayMetrics.widthPixels
    private val screenH = context.resources.displayMetrics.heightPixels
    private val unit = min(screenW, screenH) / 226f
    private val leftEdge = (screenW - 226f * unit) / 2f
    private val topEdge = (screenH - 226f * unit) / 2f
    private val dots = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = WatchConsoleTheme.TEXT_SUB }

    private var entry = AddressEntry()

    /** What was typed, or null when no key was pressed. */
    val typed: String? get() = if (touched) entry.text else null
    private var touched = false

    private val boxes = List(4) { i ->
        NumberBox(context).also { box ->
            val x = 53f + i * 40f
            put(box, RectF(if (i == 0) 0f else x - 20f, 0f, if (i == 3) 226f else x + 20f, 62f), x, 47f, 34f, 26f)
            box.setOnClickListener { press { entry.goTo(i) } }
        }
    }
    private val done: ImageView

    init {
        setWillNotDraw(false)
        layoutDirection = LAYOUT_DIRECTION_LTR // the same keys in the same places in Arabic and Hebrew
        for (i in 0 until 9) {
            val x = 65f + (i % 3) * 48f
            val y = 80f + (i / 3) * 36f
            addKey(RectF(x - 24f, y - 18f, x + 24f, y + 18f), x, y, 43f, i + 1)
        }
        addKey(RectF(89f, 170f, 137f, 226f), 113f, 188f, 43f, 0)
        val dot = GradientDrawable().apply {
            shape = GradientDrawable.OVAL
            setColor(WatchConsoleTheme.TEXT_PRIMARY)
            setSize(px(5f), px(5f))
        }
        val next = image(dot, R.string.next_number) { press { entry.dot() } }
        put(next, RectF(41f, 170f, 89f, 226f), 68.5f, 188f, 36f, 32f, rounded(WatchConsoleTheme.SURFACE_RAISE, 12f))
        next.setPadding(next.paddingLeft, next.paddingTop + px(9f), next.paddingRight, next.paddingBottom) // where a dot stands
        val delete = image(icon(R.drawable.ic_lucide_delete, 19f), R.string.delete_number) { press { entry.delete() } }
        put(delete, RectF(137f, 170f, 185f, 226f), 157.5f, 188f, 36f, 32f, rounded(WatchConsoleTheme.SURFACE_RAISE, 12f))

        val letters = words("ABC", 12f, WatchConsoleTheme.TEXT_PRIMARY)
        letters.contentDescription = context.getString(R.string.use_keyboard)
        letters.setOnClickListener {
            it.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
            onKeyboard(if (entry.complete) entry.text else "")
        }
        put(letters, RectF(0f, 92f, 39f, 140f), 21.25f, 116f, 35f, 35f, rounded(WatchConsoleTheme.SURFACE_RAISE, 17.5f))

        done = image(icon(R.drawable.ic_lucide_check, 19f), R.string.get_code) {
            it.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
            onDone(entry.text)
        }
        val ready = ColorStateList(
            arrayOf(intArrayOf(android.R.attr.state_enabled), intArrayOf()),
            intArrayOf(colors.fill, WatchConsoleTheme.SURFACE_FIELD),
        )
        put(done, RectF(187f, 92f, 226f, 140f), 204.75f, 116f, 35f, 35f, rounded(ready, 17.5f))
        refresh()
    }

    fun start(from: AddressEntry) {
        entry = from
        touched = false
        refresh()
    }

    /** The beginning of the address, once the watch knows its own. Not when someone has already started to type. */
    fun suggest(numbers: List<String>) {
        if (!touched && entry.text.isEmpty()) start(AddressEntry(numbers))
    }

    private fun press(change: () -> Unit) {
        performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
        touched = true
        change()
        refresh()
    }

    private fun refresh() {
        boxes.forEachIndexed { i, box ->
            box.text = entry[i]
            box.here = i == entry.at
            box.marked = box.here && entry.marked
            box.setTextColor(if (box.marked) Color.WHITE else if (box.here) colors.onSel else WatchConsoleTheme.TEXT_PRIMARY)
            box.contentDescription = context.getString(R.string.number_of_address, i + 1) + " " + entry[i]
            box.isSelected = box.here
            box.invalidate()
        }
        done.isEnabled = entry.complete
        done.imageAlpha = if (entry.complete) 255 else 64
    }

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        for (i in 0 until 3) canvas.drawCircle(leftEdge + (73f + i * 40f) * unit, topEdge + 57f * unit, 1.3f * unit, dots)
    }

    // ---------- Building ----------

    private fun px(units: Float): Int = (units * unit + 0.5f).toInt()

    private fun addKey(touch: RectF, cx: Float, cy: Float, width: Float, digit: Int) {
        val key = words(digit.toString(), 17.5f, WatchConsoleTheme.TEXT_PRIMARY)
        key.setOnClickListener { press { entry.digit(digit) } }
        put(key, touch, cx, cy, width, 32f, rounded(WatchConsoleTheme.SURFACE_RAISE, 12f))
    }

    /** [view] takes the taps in [touch], and is drawn [width] by [height] around ([cx], [cy]). */
    private fun put(view: View, touch: RectF, cx: Float, cy: Float, width: Float, height: Float, look: Drawable? = null) {
        val left = px(cx - width / 2f - touch.left)
        val top = px(cy - height / 2f - touch.top)
        val right = px(touch.right - cx - width / 2f)
        val bottom = px(touch.bottom - cy - height / 2f)
        if (look != null) view.background = InsetDrawable(look, left, top, right, bottom)
        view.setPadding(left, top, right, bottom)
        addView(
            view,
            LayoutParams(px(touch.width()), px(touch.height())).apply {
                leftMargin = (leftEdge + touch.left * unit + 0.5f).toInt()
                topMargin = (topEdge + touch.top * unit + 0.5f).toInt()
            },
        )
    }

    private fun rounded(color: Int, radius: Float): Drawable = rounded(ColorStateList.valueOf(color), radius)

    private fun rounded(color: ColorStateList, radius: Float): Drawable {
        fun shape(fill: ColorStateList) = GradientDrawable().apply {
            setColor(fill)
            cornerRadius = radius * unit
        }
        return RippleDrawable(ColorStateList.valueOf(Color.argb(64, 255, 255, 255)), shape(color), shape(ColorStateList.valueOf(Color.WHITE)))
    }

    private fun words(text: String, size: Float, color: Int) = TextView(context).apply {
        this.text = text
        setTextSize(TypedValue.COMPLEX_UNIT_PX, size * unit) // not in sp: the keys do not grow with it
        setTextColor(color)
        typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
        includeFontPadding = false
        gravity = Gravity.CENTER
    }

    private fun icon(id: Int, size: Float): Drawable? = ContextCompat.getDrawable(context, id)?.mutate()?.let {
        it.setTint(WatchConsoleTheme.TEXT_PRIMARY)
        object : InsetDrawable(it, 0) {
            override fun getIntrinsicWidth() = px(size)
            override fun getIntrinsicHeight() = px(size)
        }
    }

    private fun image(picture: Drawable?, says: Int, onPress: (View) -> Unit) = ImageView(context).apply {
        setImageDrawable(picture)
        scaleType = ImageView.ScaleType.CENTER
        contentDescription = context.getString(says)
        setOnClickListener(onPress)
    }

    /** One of the four numbers, with the mark over it or the line behind it that shows where the next digit goes. */
    private inner class NumberBox(context: Context) : TextView(context) {
        var here = false
        var marked = false
        private val fill = Paint(Paint.ANTI_ALIAS_FLAG)
        private val area = RectF()

        init {
            setTextSize(TypedValue.COMPLEX_UNIT_PX, 14.5f * unit)
            typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
            includeFontPadding = false
            gravity = Gravity.CENTER
        }

        override fun onDraw(canvas: Canvas) {
            val radius = 9f * unit
            area.set(paddingLeft.toFloat(), paddingTop.toFloat(), (width - paddingRight).toFloat(), (height - paddingBottom).toFloat())
            fill.style = Paint.Style.FILL
            fill.color = if (here) colors.sel else WatchConsoleTheme.SURFACE_FIELD
            canvas.drawRoundRect(area, radius, radius, fill)
            if (here) {
                val line = 1.4f * unit
                fill.style = Paint.Style.STROKE
                fill.strokeWidth = line
                fill.color = colors.acc
                area.inset(line / 2f, line / 2f)
                canvas.drawRoundRect(area, radius - line / 2f, radius - line / 2f, fill)
                fill.style = Paint.Style.FILL
                val half = paint.measureText(text.toString()) / 2f
                val tall = 8f * unit
                val from = if (marked) area.centerX() - half - 1.5f * unit else area.centerX() + half + unit
                val to = if (marked) area.centerX() + half + 1.5f * unit else from + 1.4f * unit
                if (marked) fill.color = colors.fill
                area.set(from, area.centerY() - tall, to, area.centerY() + tall)
                canvas.drawRoundRect(area, unit, unit, fill)
            }
            super.onDraw(canvas)
        }
    }
}
