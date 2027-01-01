package com.watchbot.wear.ui

import kotlin.math.PI
import kotlin.math.atan2
import kotlin.math.cbrt
import kotlin.math.cos
import kotlin.math.hypot
import kotlin.math.min
import kotlin.math.pow
import kotlin.math.roundToInt
import kotlin.math.sin

/**
 * Dark console color palette matching `gateway/static/console/css/base.css` and
 * the OKLCH accent derivation in `gateway/static/console/look.js` (`setAccent`).
 *
 * Pure Kotlin math (zero Android framework dependency in calculations) so it can be
 * verified directly by JVM unit tests.
 */
object WatchConsoleTheme {
    // Fixed dark surfaces & text from base.css (:root[data-theme="dark"])
    const val SURFACE_RAIL: Int = 0xFF121116.toInt()
    const val SURFACE_LIST: Int = 0xFF17161C.toInt()
    const val SURFACE_MAIN: Int = 0xFF1D1C23.toInt()
    const val SURFACE_FIELD: Int = 0xFF24232B.toInt()
    const val SURFACE_RAISE: Int = 0xFF2A2933.toInt()
    const val SURFACE_LINE: Int = 0xFF2F2E38.toInt()
    const val SURFACE_TRACK: Int = 0xFF34333F.toInt()
    const val SURFACE_OFF: Int = 0xFF4C4A58.toInt()
    const val TEXT_PRIMARY: Int = 0xFFECEAF1.toInt()
    const val TEXT_SUB: Int = 0xFFAAA7B7.toInt()

    // Semantic colors from base.css
    const val HEART: Int = 0xFFF08FA8.toInt()
    const val STEPS: Int = 0xFF8CCFB0.toInt()
    const val OK: Int = 0xFF7BD9A2.toInt()
    const val BAD: Int = 0xFFF79A94.toInt()
    const val ON_BAD: Int = 0xFF1B0A09.toInt()
    const val WARN: Int = 0xFFF0C36A.toInt()

    /** The colour of the character that is built in, for as long as nobody else is there. The Gateway says the same. */
    const val DEFAULT_THEME: String = "#3b82f6"

    data class AccentHueChroma(val hueDeg: Double, val strengthK: Double)

    data class Palette(
        val hueDeg: Double,
        val strengthK: Double,
        val sel: Int,
        val onSel: Int,
        val acc: Int,
        val fill: Int,
        val dim: Int,
    )

    private val HEX_REGEX = Regex("^#?([0-9a-fA-F]{2})([0-9a-fA-F]{2})([0-9a-fA-F]{2})")

    /**
     * Exact port of `setAccent(hex)` in `gateway/static/console/look.js`.
     * Returns null when `hex` is not a valid 6-digit hex color.
     */
    fun extractHueAndStrength(hex: String?): AccentHueChroma? {
        val m = HEX_REGEX.find(hex?.trim().orEmpty()) ?: return null
        val r = srgbToLinear(m.groupValues[1].toInt(16) / 255.0)
        val g = srgbToLinear(m.groupValues[2].toInt(16) / 255.0)
        val b = srgbToLinear(m.groupValues[3].toInt(16) / 255.0)
        val l = cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b)
        val n = cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b)
        val s = cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b)
        val x = 1.9779984951 * l - 2.428592205 * n + 0.4505937099 * s
        val y = 0.0259040371 * l + 0.7827717662 * n - 0.808675766 * s
        val hue = ((atan2(y, x) * 180.0) / PI + 360.0) % 360.0
        val k = min(1.0, hypot(x, y) / 0.12)
        return AccentHueChroma(hue, k)
    }

    /**
     * Convert OKLCH (L in 0..1, C >= 0, H in degrees) to opaque ARGB int,
     * clamping out-of-gamut sRGB channels into [0, 1] just like CSS fallback clamping.
     */
    fun oklchToArgb(lightness: Double, chroma: Double, hueDeg: Double): Int {
        val rad = hueDeg * PI / 180.0
        val a = chroma * cos(rad)
        val b = chroma * sin(rad)
        val l_ = lightness + 0.3963377774 * a + 0.2158037573 * b
        val m_ = lightness - 0.1055613458 * a - 0.0638541728 * b
        val s_ = lightness - 0.0894841775 * a - 1.2914855480 * b

        val l = l_ * l_ * l_
        val m = m_ * m_ * m_
        val s = s_ * s_ * s_

        val linR = +4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s
        val linG = -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s
        val linB = -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s

        val r = (linearToSrgb(linR.coerceIn(0.0, 1.0)) * 255.0).roundToInt().coerceIn(0, 255)
        val g = (linearToSrgb(linG.coerceIn(0.0, 1.0)) * 255.0).roundToInt().coerceIn(0, 255)
        val bl = (linearToSrgb(linB.coerceIn(0.0, 1.0)) * 255.0).roundToInt().coerceIn(0, 255)
        return (0xFF shl 24) or (r shl 16) or (g shl 8) or bl
    }

    /**
     * Build the full dark accent palette matching `base.css`:
     *   --sel:    oklch(0.305 calc(0.052 * var(--k)) var(--h))
     *   --on-sel: oklch(0.87  calc(0.068 * var(--k)) var(--h))
     *   --acc:    oklch(0.8   calc(0.095 * var(--k)) var(--h))
     *   --fill:   oklch(0.53  calc(0.158 * var(--k)) var(--h))
     *   --dim:    oklch(0.42  calc(0.045 * var(--k)) var(--h))
     */
    fun paletteFor(hex: String?): Palette {
        val hc = extractHueAndStrength(hex) ?: AccentHueChroma(280.0, 1.0)
        val h = hc.hueDeg
        val k = hc.strengthK
        return Palette(
            hueDeg = h,
            strengthK = k,
            sel = oklchToArgb(0.305, 0.052 * k, h),
            onSel = oklchToArgb(0.87, 0.068 * k, h),
            acc = oklchToArgb(0.80, 0.095 * k, h),
            fill = oklchToArgb(0.53, 0.158 * k, h),
            dim = oklchToArgb(0.42, 0.045 * k, h),
        )
    }

    /** [usual] until the battery runs low, the same on every page. */
    fun batteryColor(percent: Int?, usual: Int): Int = when {
        percent == null || percent > 25 -> usual
        percent > 15 -> WARN
        else -> BAD
    }

    /** [part] of the way from a colour to white, 0 to 1. */
    fun lighter(color: Int, part: Float): Int {
        fun mix(shift: Int): Int {
            val v = (color shr shift) and 0xFF
            return (v + (255 - v) * part).toInt().coerceIn(0, 255)
        }
        return (0xFF shl 24) or (mix(16) shl 16) or (mix(8) shl 8) or mix(0)
    }

    /** The same colour, with [alpha] of 255. */
    fun seeThrough(color: Int, alpha: Int): Int = (alpha shl 24) or (color and 0xFFFFFF)

    /** The box for words that the watch says, over the drawing: the colour of the button to talk, but a little less of the drawing shows through. */
    fun boxColor(colors: Palette): Int = seeThrough(colors.sel, 224)

    /** The words in that box. */
    fun boxText(colors: Palette): Int = lighter(colors.onSel, 0.5f)

    fun firstCharacterOf(name: String?): String {
        val trimmed = name?.trim().orEmpty()
        if (trimmed.isEmpty()) return "?"
        val cp = trimmed.codePointAt(0)
        return String(Character.toChars(cp))
    }

    private fun srgbToLinear(v: Double): Double =
        if (v <= 0.04045) v / 12.92 else ((v + 0.055) / 1.055).pow(2.4)

    private fun linearToSrgb(v: Double): Double =
        if (v <= 0.0031308) v * 12.92 else 1.055 * v.pow(1.0 / 2.4) - 0.055
}
