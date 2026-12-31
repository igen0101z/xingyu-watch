package com.watchbot.wear.avatar

import android.content.Context
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.LinearGradient
import android.graphics.Paint
import android.graphics.Path
import android.graphics.RadialGradient
import android.graphics.RectF
import android.graphics.Shader
import android.os.SystemClock
import android.util.AttributeSet
import android.view.Choreographer
import android.view.View
import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.cos
import kotlin.math.max
import kotlin.math.min
import kotlin.math.sin

/**
 * Silky 60 FPS procedural anime mascot renderer designed for circular Wear OS AMOLED screens.
 * Provides breathing, periodic blinking, gaze tracking, blush >_< petting + floating hearts,
 * and audio-reactive lip-sync out of the box.
 */
class ProceduralAnimeAvatarView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
) : View(context, attrs), WatchAvatarController, Choreographer.FrameCallback {

    private data class Particle(
        var x: Float,
        var y: Float,
        var vx: Float,
        var vy: Float,
        var life: Float,
        var maxLife: Float,
        var size: Float,
        val isHeart: Boolean,
    )

    private var avatarId: String = "qianwen"
    private var emotion: AvatarEmotion = AvatarEmotion.NEUTRAL
    private var emotionRevertAtMs: Long = 0L
    private var botStatus: BotStatus = BotStatus.OFFLINE

    private var targetLip: Float = 0f
    private var smoothLip: Float = 0f

    private var targetLookX: Float = 0f
    private var targetLookY: Float = 0f
    private var smoothLookX: Float = 0f
    private var smoothLookY: Float = 0f
    private var lookResetAtMs: Long = 0L

    private var headTilt: Float = 0f
    private var targetHeadTilt: Float = 0f
    private var petBounce: Float = 0f
    private var blushAlpha: Float = 0.28f

    private var blinkProgress: Float = 0f
    private var nextBlinkAtMs: Long = SystemClock.uptimeMillis() + 2600L
    private var blinkStartAtMs: Long = 0L

    private var lastFrameMs: Long = SystemClock.uptimeMillis()
    private var startTimeMs: Long = SystemClock.uptimeMillis()
    private var active: Boolean = true
    private var callbackScheduled: Boolean = false

    private val particles = mutableListOf<Particle>()

    private val paint = Paint(Paint.ANTI_ALIAS_FLAG)
    private val strokePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.ROUND
        strokeJoin = Paint.Join.ROUND
    }
    private val path = Path()
    private val rect = RectF()

    override fun setAvatarTheme(avatarId: String) {
        val normalized = if (avatarId.equals("gemini", ignoreCase = true)) "gemini" else "qianwen"
        if (this.avatarId == normalized) return
        this.avatarId = normalized
        emotion = AvatarEmotion.NEUTRAL
        emotionRevertAtMs = 0L
        targetHeadTilt = 0f
        targetLip = 0f
        smoothLip = 0f
        blushAlpha = 0.28f
        particles.clear()
        petBounce = 0.70f
        val w = width.coerceAtLeast(1).toFloat()
        val h = height.coerceAtLeast(1).toFloat()
        for (i in 0 until 8) {
            val angle = (i * 45f) * (PI / 180.0)
            particles.add(
                Particle(
                    x = w * 0.5f,
                    y = h * 0.48f,
                    vx = (cos(angle) * 75.0).toFloat(),
                    vy = (sin(angle) * 75.0 - 20.0).toFloat(),
                    life = 0f,
                    maxLife = 0.9f,
                    size = 11f,
                    isHeart = normalized == "qianwen" && i % 2 == 0,
                )
            )
        }
    }

    override fun setEmotion(emotion: AvatarEmotion, holdMs: Long) {
        this.emotion = emotion
        this.emotionRevertAtMs = if (holdMs > 0L) SystemClock.uptimeMillis() + holdMs else 0L
        if (emotion == AvatarEmotion.SHY) {
            targetHeadTilt = 7f
        } else if (emotion == AvatarEmotion.THINKING) {
            targetHeadTilt = -6f
        } else {
            targetHeadTilt = 0f
        }
    }

    override fun scheduleEmotionRevert(delayMs: Long) {
        if (emotion == AvatarEmotion.NEUTRAL) return
        val target = SystemClock.uptimeMillis() + delayMs.coerceAtLeast(100L)
        if (emotionRevertAtMs == 0L || target < emotionRevertAtMs) {
            emotionRevertAtMs = target
        }
    }

    override fun setBotStatus(status: BotStatus) {
        this.botStatus = status
        if (status == BotStatus.THINKING && emotion == AvatarEmotion.NEUTRAL) {
            targetHeadTilt = -5f
        } else if (status == BotStatus.IDLE && emotionRevertAtMs == 0L) {
            targetHeadTilt = 0f
        }
    }

    override fun setLipSync(level: Float) {
        targetLip = level.coerceIn(0f, 1f)
    }

    override fun setLookTarget(normX: Float, normY: Float) {
        targetLookX = ((normX - 0.5f) * 2f).coerceIn(-1f, 1f)
        targetLookY = ((normY - 0.5f) * 2f).coerceIn(-1f, 1f)
        lookResetAtMs = SystemClock.uptimeMillis() + 2400L
    }

    override fun triggerPet(normX: Float, normY: Float) {
        val now = SystemClock.uptimeMillis()
        emotion = AvatarEmotion.SHY
        emotionRevertAtMs = now + 2600L
        petBounce = 1.0f
        targetHeadTilt = if (normX < 0.5f) -8f else 8f
        setLookTarget(normX, normY)

        val w = width.coerceAtLeast(1).toFloat()
        val h = height.coerceAtLeast(1).toFloat()
        val px = normX * w
        val py = normY * h
        for (i in 0 until 6) {
            val angle = (-135f + i * 22f) * (PI / 180.0)
            val speed = 42f + (i % 3) * 26f
            particles.add(
                Particle(
                    x = px + (i - 2.5f) * 14f,
                    y = py,
                    vx = (cos(angle) * speed * 0.45).toFloat(),
                    vy = -(55f + (i % 3) * 25f),
                    life = 0f,
                    maxLife = 1.15f + (i % 3) * 0.25f,
                    size = 10f + (i % 3) * 4f,
                    isHeart = i % 2 == 0,
                )
            )
        }
    }

    override fun resetToNeutral() {
        emotion = AvatarEmotion.NEUTRAL
        emotionRevertAtMs = 0L
        blinkProgress = 0f
        blinkStartAtMs = 0L
        nextBlinkAtMs = SystemClock.uptimeMillis() + 2600L
        blushAlpha = 0.25f
        targetLookX = 0f
        targetLookY = 0f
        smoothLookX = 0f
        smoothLookY = 0f
        targetHeadTilt = 0f
        headTilt = 0f
        lookResetAtMs = 0L
        petBounce = 0f
        particles.clear()
        invalidate()
    }

    override fun setRenderingActive(active: Boolean) {
        this.active = active
        if (active) {
            lastFrameMs = SystemClock.uptimeMillis()
            scheduleNextFrame()
        } else {
            Choreographer.getInstance().removeFrameCallback(this)
            callbackScheduled = false
        }
    }

    override fun onAttachedToWindow() {
        super.onAttachedToWindow()
        setRenderingActive(true)
    }

    override fun onDetachedFromWindow() {
        setRenderingActive(false)
        super.onDetachedFromWindow()
    }

    private fun scheduleNextFrame() {
        if (!active || callbackScheduled) return
        callbackScheduled = true
        Choreographer.getInstance().postFrameCallback(this)
    }

    override fun doFrame(frameTimeNanos: Long) {
        callbackScheduled = false
        if (!active) return

        val now = SystemClock.uptimeMillis()
        val dt = ((now - lastFrameMs).coerceIn(1L, 50L)) / 1000f
        lastFrameMs = now

        updatePhysics(now, dt)
        invalidate()
        scheduleNextFrame()
    }

    private fun updatePhysics(now: Long, dt: Float) {
        if (emotionRevertAtMs in 1..now) {
            emotion = AvatarEmotion.NEUTRAL
            emotionRevertAtMs = 0L
            targetHeadTilt = 0f
        }
        if (lookResetAtMs in 1..now) {
            targetLookX = 0f
            targetLookY = 0f
            lookResetAtMs = 0L
        }

        // Smooth interpolation
        val lipLerp = min(1f, dt * 18f)
        val effectiveTargetLip = if (botStatus == BotStatus.SPEAKING) max(targetLip, 0.08f) else 0f
        smoothLip += (effectiveTargetLip - smoothLip) * lipLerp

        smoothLookX += (targetLookX - smoothLookX) * min(1f, dt * 7f)
        smoothLookY += (targetLookY - smoothLookY) * min(1f, dt * 7f)
        headTilt += (targetHeadTilt - headTilt) * min(1f, dt * 6f)
        petBounce = max(0f, petBounce - dt * 2.2f)

        val desiredBlush = when (emotion) {
            AvatarEmotion.SHY -> 0.92f
            AvatarEmotion.HAPPY, AvatarEmotion.EXCITED -> 0.52f
            else -> 0.25f
        }
        blushAlpha += (desiredBlush - blushAlpha) * min(1f, dt * 5f)

        // Periodic natural blinking
        if (blinkStartAtMs == 0L && now >= nextBlinkAtMs) {
            blinkStartAtMs = now
        }
        if (blinkStartAtMs > 0L) {
            val elapsed = (now - blinkStartAtMs) / 170f
            if (elapsed >= 1f) {
                blinkProgress = 0f
                blinkStartAtMs = 0L
                nextBlinkAtMs = now + 2600L + ((now * 17L) % 2400L)
            } else {
                blinkProgress = sin(elapsed * PI).toFloat().coerceIn(0f, 1f)
            }
        }

        // Update particles
        val iter = particles.iterator()
        while (iter.hasNext()) {
            val p = iter.next()
            p.life += dt
            if (p.life >= p.maxLife) {
                iter.remove()
            } else {
                p.x += p.vx * dt
                p.y += p.vy * dt
                p.vy *= 0.97f
            }
        }
    }

    override fun onDraw(canvas: Canvas) {
        val w = width.toFloat()
        val h = height.toFloat()
        if (w <= 0f || h <= 0f) return

        val cx = w * 0.5f
        val cy = h * 0.54f
        val r = min(w, h) * 0.5f
        val t = (SystemClock.uptimeMillis() - startTimeMs) / 1000f

        val breath = sin(t * 2.1f) * r * 0.014f
        val sway = sin(t * 1.15f) * 1.8f
        val bounceOffset = -sin(petBounce * PI).toFloat() * r * 0.045f

        drawAuraBackground(canvas, cx, cy, r)

        canvas.save()
        canvas.translate(0f, breath + bounceOffset)
        canvas.rotate(headTilt + sway + smoothLookX * 2.5f, cx, cy + r * 0.15f)

        drawBackHair(canvas, cx, cy, r, t)
        drawShouldersAndCollar(canvas, cx, cy, r)
        drawEars(canvas, cx, cy, r)
        drawHeadAndNeck(canvas, cx, cy, r)
        drawBlush(canvas, cx, cy, r)
        drawEyes(canvas, cx, cy, r, t)
        drawMouth(canvas, cx, cy, r)
        drawFrontBangsAndRibbons(canvas, cx, cy, r, t)

        canvas.restore()

        drawParticles(canvas)
    }

    private fun isGemini(): Boolean = avatarId == "gemini"

    private fun drawAuraBackground(canvas: Canvas, cx: Float, cy: Float, r: Float) {
        val centerColor = when {
            emotion == AvatarEmotion.SHY -> Color.rgb(86, 28, 84)
            botStatus == BotStatus.LISTENING -> Color.rgb(18, 58, 108)
            botStatus == BotStatus.THINKING -> Color.rgb(48, 32, 102)
            isGemini() -> Color.rgb(64, 28, 108)
            emotion == AvatarEmotion.EXCITED || emotion == AvatarEmotion.HAPPY -> Color.rgb(24, 56, 122)
            else -> Color.rgb(19, 34, 78)
        }
        val midColor = if (isGemini()) Color.rgb(18, 10, 38) else Color.rgb(8, 13, 30)
        paint.shader = RadialGradient(
            cx,
            cy * 0.92f,
            r * 1.1f,
            intArrayOf(centerColor, midColor, Color.BLACK),
            floatArrayOf(0f, 0.72f, 1f),
            Shader.TileMode.CLAMP,
        )
        canvas.drawRect(0f, 0f, width.toFloat(), height.toFloat(), paint)
        paint.shader = null
    }

    private fun drawBackHair(canvas: Canvas, cx: Float, cy: Float, r: Float, t: Float) {
        val hairSway = sin(t * 1.9f) * r * 0.022f
        val colors = if (isGemini()) {
            intArrayOf(Color.rgb(192, 132, 252), Color.rgb(129, 140, 248), Color.rgb(49, 46, 129))
        } else {
            intArrayOf(Color.rgb(59, 130, 246), Color.rgb(37, 99, 235), Color.rgb(23, 37, 84))
        }
        paint.shader = LinearGradient(
            cx, cy - r * 0.65f, cx, cy + r * 0.95f,
            colors,
            floatArrayOf(0f, 0.55f, 1f),
            Shader.TileMode.CLAMP,
        )
        path.reset()
        path.moveTo(cx - r * 0.62f, cy - r * 0.10f)
        path.cubicTo(
            cx - r * 0.70f, cy - r * 0.64f,
            cx - r * 0.25f, cy - r * 0.72f,
            cx, cy - r * 0.70f,
        )
        path.cubicTo(
            cx + r * 0.25f, cy - r * 0.72f,
            cx + r * 0.70f, cy - r * 0.64f,
            cx + r * 0.62f, cy - r * 0.10f,
        )
        path.cubicTo(
            cx + r * 0.76f + hairSway, cy + r * 0.45f,
            cx + r * 0.65f + hairSway, cy + r * 0.85f,
            cx + r * 0.45f + hairSway, cy + r * 0.98f,
        )
        path.lineTo(cx - r * 0.45f + hairSway, cy + r * 0.98f)
        path.cubicTo(
            cx - r * 0.65f + hairSway, cy + r * 0.85f,
            cx - r * 0.76f + hairSway, cy + r * 0.45f,
            cx - r * 0.62f, cy - r * 0.10f,
        )
        path.close()
        canvas.drawPath(path, paint)
        paint.shader = null
    }

    private fun drawShouldersAndCollar(canvas: Canvas, cx: Float, cy: Float, r: Float) {
        // Outfit torso
        paint.color = Color.rgb(241, 245, 255)
        path.reset()
        path.moveTo(cx - r * 0.52f, cy + r * 0.98f)
        path.quadTo(cx - r * 0.42f, cy + r * 0.52f, cx - r * 0.15f, cy + r * 0.46f)
        path.lineTo(cx + r * 0.15f, cy + r * 0.46f)
        path.quadTo(cx + r * 0.42f, cy + r * 0.52f, cx + r * 0.52f, cy + r * 0.98f)
        path.close()
        canvas.drawPath(path, paint)

        // Sailor / starry ribbon bow
        paint.color = if (isGemini()) Color.rgb(147, 51, 234) else Color.rgb(37, 99, 235)
        path.reset()
        path.moveTo(cx, cy + r * 0.62f)
        path.lineTo(cx - r * 0.18f, cy + r * 0.54f)
        path.lineTo(cx - r * 0.14f, cy + r * 0.72f)
        path.close()
        canvas.drawPath(path, paint)

        path.reset()
        path.moveTo(cx, cy + r * 0.62f)
        path.lineTo(cx + r * 0.18f, cy + r * 0.54f)
        path.lineTo(cx + r * 0.14f, cy + r * 0.72f)
        path.close()
        canvas.drawPath(path, paint)

        paint.color = if (isGemini()) Color.rgb(250, 204, 21) else Color.rgb(96, 165, 250)
        canvas.drawCircle(cx, cy + r * 0.62f, r * 0.055f, paint)
    }

    private fun drawEars(canvas: Canvas, cx: Float, cy: Float, r: Float) {
        // Cute pointed anime ears peeking past side hair
        paint.color = Color.rgb(255, 224, 210)
        // Left ear
        path.reset()
        path.moveTo(cx - r * 0.41f, cy + r * 0.02f)
        path.quadTo(cx - r * 0.64f, cy - r * 0.08f, cx - r * 0.60f, cy + r * 0.12f)
        path.quadTo(cx - r * 0.50f, cy + r * 0.22f, cx - r * 0.39f, cy + r * 0.18f)
        path.close()
        canvas.drawPath(path, paint)

        // Right ear
        path.reset()
        path.moveTo(cx + r * 0.41f, cy + r * 0.02f)
        path.quadTo(cx + r * 0.64f, cy - r * 0.08f, cx + r * 0.60f, cy + r * 0.12f)
        path.quadTo(cx + r * 0.50f, cy + r * 0.22f, cx + r * 0.39f, cy + r * 0.18f)
        path.close()
        canvas.drawPath(path, paint)
    }

    private fun drawHeadAndNeck(canvas: Canvas, cx: Float, cy: Float, r: Float) {
        // Neck
        paint.color = Color.rgb(245, 206, 190)
        rect.set(cx - r * 0.12f, cy + r * 0.30f, cx + r * 0.12f, cy + r * 0.54f)
        canvas.drawRoundRect(rect, r * 0.08f, r * 0.08f, paint)

        // Soft anime face oval with slight chin taper
        paint.shader = LinearGradient(
            cx, cy - r * 0.42f, cx, cy + r * 0.42f,
            intArrayOf(Color.rgb(255, 239, 231), Color.rgb(255, 226, 214)),
            null,
            Shader.TileMode.CLAMP,
        )
        path.reset()
        path.moveTo(cx, cy - r * 0.45f)
        path.cubicTo(
            cx + r * 0.38f, cy - r * 0.45f,
            cx + r * 0.47f, cy - r * 0.12f,
            cx + r * 0.43f, cy + r * 0.14f,
        )
        path.cubicTo(
            cx + r * 0.39f, cy + r * 0.33f,
            cx + r * 0.16f, cy + r * 0.43f,
            cx, cy + r * 0.44f,
        )
        path.cubicTo(
            cx - r * 0.16f, cy + r * 0.43f,
            cx - r * 0.39f, cy + r * 0.33f,
            cx - r * 0.43f, cy + r * 0.14f,
        )
        path.cubicTo(
            cx - r * 0.47f, cy - r * 0.12f,
            cx - r * 0.38f, cy - r * 0.45f,
            cx, cy - r * 0.45f,
        )
        path.close()
        canvas.drawPath(path, paint)
        paint.shader = null
    }

    private fun drawBlush(canvas: Canvas, cx: Float, cy: Float, r: Float) {
        val alpha = (blushAlpha * 165).toInt().coerceIn(0, 220)
        for (side in listOf(-1f, 1f)) {
            val bx = cx + side * r * 0.25f
            val by = cy + r * 0.17f
            paint.shader = RadialGradient(
                bx, by, r * 0.13f,
                intArrayOf(Color.argb(alpha, 244, 114, 182), Color.argb(0, 244, 114, 182)),
                null,
                Shader.TileMode.CLAMP,
            )
            canvas.drawCircle(bx, by, r * 0.13f, paint)
            paint.shader = null

            // Anime diagonal blush lines when shy
            if (blushAlpha > 0.55f) {
                strokePaint.color = Color.argb(((blushAlpha - 0.4f) * 240).toInt().coerceIn(0, 200), 236, 72, 153)
                strokePaint.strokeWidth = r * 0.015f
                for (k in -1..1) {
                    val ox = bx + k * r * 0.036f
                    canvas.drawLine(ox - r * 0.012f, by + r * 0.025f, ox + r * 0.012f, by - r * 0.022f, strokePaint)
                }
            }
        }
    }

    private fun drawEyes(canvas: Canvas, cx: Float, cy: Float, r: Float, t: Float) {
        val eyeY = cy + r * 0.04f
        val eyeOffsetX = r * 0.195f

        if (emotion == AvatarEmotion.SHY) {
            // Adorable squinting > < eyes like the video petting reaction!
            strokePaint.color = Color.rgb(30, 41, 82)
            strokePaint.strokeWidth = r * 0.034f

            // Left '>'
            path.reset()
            path.moveTo(cx - eyeOffsetX - r * 0.08f, eyeY - r * 0.06f)
            path.lineTo(cx - eyeOffsetX + r * 0.07f, eyeY + r * 0.01f)
            path.lineTo(cx - eyeOffsetX - r * 0.08f, eyeY + r * 0.075f)
            canvas.drawPath(path, strokePaint)

            // Right '<'
            path.reset()
            path.moveTo(cx + eyeOffsetX + r * 0.08f, eyeY - r * 0.06f)
            path.lineTo(cx + eyeOffsetX - r * 0.07f, eyeY + r * 0.01f)
            path.lineTo(cx + eyeOffsetX + r * 0.08f, eyeY + r * 0.075f)
            canvas.drawPath(path, strokePaint)
            return
        }

        if (emotion == AvatarEmotion.HAPPY && blinkProgress < 0.2f && petBounce > 0.2f) {
            // Happy smiling arcs ^ ^
            strokePaint.color = Color.rgb(30, 41, 82)
            strokePaint.strokeWidth = r * 0.034f
            for (side in listOf(-1f, 1f)) {
                val ex = cx + side * eyeOffsetX
                rect.set(ex - r * 0.09f, eyeY - r * 0.05f, ex + r * 0.09f, eyeY + r * 0.09f)
                canvas.drawArc(rect, 200f, 140f, false, strokePaint)
            }
            return
        }

        val openness = (1f - blinkProgress).coerceIn(0.06f, 1f)
        val gazeX = smoothLookX * r * 0.038f
        val gazeY = smoothLookY * r * 0.025f
        val eyeRx = r * 0.11f
        val eyeRy = r * 0.125f * openness

        for (side in listOf(-1f, 1f)) {
            val ex = cx + side * eyeOffsetX

            // Sclera
            paint.color = Color.WHITE
            rect.set(ex - eyeRx, eyeY - eyeRy, ex + eyeRx, eyeY + eyeRy)
            canvas.drawOval(rect, paint)

            if (openness > 0.24f) {
                val ix = ex + gazeX
                val iy = eyeY + gazeY + r * 0.008f
                val irisR = r * 0.084f * (if (emotion == AvatarEmotion.SURPRISED) 0.85f else 1f)

                canvas.save()
                path.reset()
                path.addOval(rect, Path.Direction.CW)
                canvas.clipPath(path)

                // Deep sapphire (Qianwen) or vibrant starlight-amethyst (Hajimi) iris gradient
                val irisColors = if (isGemini()) {
                    intArrayOf(Color.rgb(109, 40, 217), Color.rgb(168, 85, 247), Color.rgb(103, 232, 249))
                } else {
                    intArrayOf(Color.rgb(29, 78, 216), Color.rgb(59, 130, 246), Color.rgb(125, 211, 252))
                }
                paint.shader = LinearGradient(
                    ix, iy - irisR, ix, iy + irisR,
                    irisColors,
                    floatArrayOf(0f, 0.55f, 1f),
                    Shader.TileMode.CLAMP,
                )
                canvas.drawCircle(ix, iy, irisR, paint)
                paint.shader = null

                // Pupil
                paint.color = Color.rgb(15, 23, 66)
                canvas.drawCircle(ix, iy + irisR * 0.05f, irisR * 0.45f, paint)

                // Glossy anime catchlights
                paint.color = Color.WHITE
                canvas.drawCircle(ix - irisR * 0.34f, iy - irisR * 0.34f, irisR * 0.30f, paint)
                canvas.drawCircle(ix + irisR * 0.32f, iy + irisR * 0.28f, irisR * 0.14f, paint)

                // Extra sparkling star glint when happy/excited
                if (emotion == AvatarEmotion.HAPPY || emotion == AvatarEmotion.EXCITED) {
                    val pulse = 0.85f + 0.25f * sin(t * 7f)
                    drawSparkle(canvas, ix + irisR * 0.26f, iy - irisR * 0.22f, irisR * 0.28f * pulse)
                }

                canvas.restore()
            }

            // Upper curved eyelash
            strokePaint.color = Color.rgb(20, 28, 66)
            strokePaint.strokeWidth = r * 0.036f
            path.reset()
            path.moveTo(ex - eyeRx * 1.08f, eyeY - eyeRy * 0.15f)
            path.quadTo(ex, eyeY - eyeRy * 1.25f, ex + eyeRx * 1.08f, eyeY - eyeRy * 0.10f)
            canvas.drawPath(path, strokePaint)

            // Eyebrow
            strokePaint.color = Color.rgb(37, 99, 235)
            strokePaint.strokeWidth = r * 0.020f
            val browY = eyeY - r * 0.175f + (if (emotion == AvatarEmotion.THINKING && side > 0) -r * 0.02f else 0f)
            path.reset()
            path.moveTo(ex - eyeRx * 0.7f, browY)
            path.quadTo(ex, browY - r * 0.03f, ex + eyeRx * 0.7f, browY + r * 0.01f)
            canvas.drawPath(path, strokePaint)
        }
    }

    private fun drawMouth(canvas: Canvas, cx: Float, cy: Float, r: Float) {
        val my = cy + r * 0.265f
        val openAmount = max(smoothLip, if (emotion == AvatarEmotion.SURPRISED) 0.55f else 0f)

        if (openAmount > 0.08f) {
            val mw = r * (0.068f + openAmount * 0.045f)
            val mh = r * (0.035f + openAmount * 0.095f)
            paint.color = Color.rgb(190, 56, 94)
            rect.set(cx - mw, my - mh * 0.35f, cx + mw, my + mh * 0.85f)
            canvas.drawOval(rect, paint)

            // Cute pink tongue highlight
            paint.color = Color.rgb(244, 114, 182)
            rect.set(cx - mw * 0.65f, my + mh * 0.2f, cx + mw * 0.65f, my + mh * 0.80f)
            canvas.drawOval(rect, paint)

            strokePaint.color = Color.rgb(112, 34, 62)
            strokePaint.strokeWidth = r * 0.016f
            rect.set(cx - mw, my - mh * 0.35f, cx + mw, my + mh * 0.85f)
            canvas.drawOval(rect, strokePaint)
        } else {
            // Cute subtle cat-like / smiling curve
            strokePaint.color = Color.rgb(148, 56, 86)
            strokePaint.strokeWidth = r * 0.020f
            path.reset()
            if (emotion == AvatarEmotion.SHY || emotion == AvatarEmotion.HAPPY || emotion == AvatarEmotion.EXCITED) {
                // 'w' cute cat smile
                path.moveTo(cx - r * 0.075f, my - r * 0.01f)
                path.quadTo(cx - r * 0.035f, my + r * 0.042f, cx, my + r * 0.006f)
                path.quadTo(cx + r * 0.035f, my + r * 0.042f, cx + r * 0.075f, my - r * 0.01f)
            } else {
                path.moveTo(cx - r * 0.062f, my)
                path.quadTo(cx, my + r * 0.035f, cx + r * 0.062f, my)
            }
            canvas.drawPath(path, strokePaint)
        }
    }

    private fun drawFrontBangsAndRibbons(canvas: Canvas, cx: Float, cy: Float, r: Float, t: Float) {
        val sway = sin(t * 2.2f) * r * 0.015f

        // Side locks framing face
        val frontColors = if (isGemini()) {
            intArrayOf(Color.rgb(233, 213, 255), Color.rgb(168, 85, 247), Color.rgb(99, 102, 241))
        } else {
            intArrayOf(Color.rgb(147, 197, 253), Color.rgb(59, 130, 246), Color.rgb(37, 99, 235))
        }
        paint.shader = LinearGradient(
            cx, cy - r * 0.55f, cx, cy + r * 0.55f,
            frontColors,
            floatArrayOf(0f, 0.45f, 1f),
            Shader.TileMode.CLAMP,
        )

        // Left side lock
        path.reset()
        path.moveTo(cx - r * 0.48f, cy - r * 0.30f)
        path.cubicTo(
            cx - r * 0.58f, cy + r * 0.08f,
            cx - r * 0.50f + sway, cy + r * 0.45f,
            cx - r * 0.34f + sway, cy + r * 0.62f,
        )
        path.cubicTo(
            cx - r * 0.36f + sway, cy + r * 0.32f,
            cx - r * 0.38f, cy - r * 0.02f,
            cx - r * 0.35f, cy - r * 0.25f,
        )
        path.close()
        canvas.drawPath(path, paint)

        // Right side lock
        path.reset()
        path.moveTo(cx + r * 0.48f, cy - r * 0.30f)
        path.cubicTo(
            cx + r * 0.58f, cy + r * 0.08f,
            cx + r * 0.50f + sway, cy + r * 0.45f,
            cx + r * 0.34f + sway, cy + r * 0.62f,
        )
        path.cubicTo(
            cx + r * 0.36f + sway, cy + r * 0.32f,
            cx + r * 0.38f, cy - r * 0.02f,
            cx + r * 0.35f, cy - r * 0.25f,
        )
        path.close()
        canvas.drawPath(path, paint)

        // Layered front bangs
        path.reset()
        path.moveTo(cx - r * 0.48f, cy - r * 0.22f)
        path.cubicTo(cx - r * 0.42f, cy - r * 0.62f, cx + r * 0.42f, cy - r * 0.62f, cx + r * 0.48f, cy - r * 0.22f)
        // Bang teeth
        path.quadTo(cx + r * 0.34f, cy - r * 0.06f, cx + r * 0.24f, cy - r * 0.18f)
        path.quadTo(cx + r * 0.14f, cy - r * 0.01f, cx + r * 0.04f, cy - r * 0.14f)
        path.quadTo(cx - r * 0.06f, cy - r * 0.01f, cx - r * 0.18f, cy - r * 0.16f)
        path.quadTo(cx - r * 0.32f, cy - r * 0.04f, cx - r * 0.48f, cy - r * 0.22f)
        path.close()
        canvas.drawPath(path, paint)
        paint.shader = null

        // Glossy anime hair halo highlight
        strokePaint.color = Color.argb(145, 224, 242, 254)
        strokePaint.strokeWidth = r * 0.028f
        path.reset()
        path.moveTo(cx - r * 0.28f, cy - r * 0.34f)
        path.quadTo(cx, cy - r * 0.42f, cx + r * 0.28f, cy - r * 0.34f)
        canvas.drawPath(path, strokePaint)

        if (isGemini()) {
            // Adorable twitching Gemini 4-point star cat ears for Hajimi!
            val earTwitch = sin(t * 6.5f) * (if (petBounce > 0.1f || emotion == AvatarEmotion.EXCITED) 7f else 1.5f)
            for (side in listOf(-1f, 1f)) {
                val ex = cx + side * r * 0.34f
                val ey = cy - r * 0.46f
                canvas.save()
                canvas.rotate(side * (16f + earTwitch), ex, ey)
                // Outer cat ear
                paint.color = Color.rgb(139, 92, 246)
                path.reset()
                path.moveTo(ex - r * 0.13f, ey + r * 0.08f)
                path.lineTo(ex + side * r * 0.02f, ey - r * 0.23f)
                path.lineTo(ex + r * 0.13f, ey + r * 0.08f)
                path.close()
                canvas.drawPath(path, paint)
                // Pink inner ear
                paint.color = Color.rgb(249, 168, 212)
                path.reset()
                path.moveTo(ex - r * 0.07f, ey + r * 0.05f)
                path.lineTo(ex + side * r * 0.01f, ey - r * 0.14f)
                path.lineTo(ex + r * 0.07f, ey + r * 0.05f)
                path.close()
                canvas.drawPath(path, paint)
                // Glowing Gemini 4-point star charm on cat ear!
                paint.color = Color.rgb(125, 211, 252)
                drawSparkle(canvas, ex + side * r * 0.07f, ey + r * 0.02f, r * 0.075f)
                canvas.restore()
            }
        } else {
            // Cute white/ice-blue ribbons for Qianwen!
            for (side in listOf(-1f, 1f)) {
                val rx = cx + side * r * 0.38f
                val ry = cy - r * 0.40f
                paint.color = Color.rgb(240, 249, 255)
                canvas.save()
                canvas.rotate(side * 24f, rx, ry)
                rect.set(rx - r * 0.11f, ry - r * 0.055f, rx + r * 0.11f, ry + r * 0.055f)
                canvas.drawRoundRect(rect, r * 0.04f, r * 0.04f, paint)
                paint.color = Color.rgb(96, 165, 250)
                canvas.drawCircle(rx, ry, r * 0.032f, paint)
                canvas.restore()
            }
        }
    }

    private fun drawSparkle(canvas: Canvas, x: Float, y: Float, size: Float) {
        paint.color = Color.WHITE
        path.reset()
        path.moveTo(x, y - size)
        path.quadTo(x, y, x + size, y)
        path.quadTo(x, y, x, y + size)
        path.quadTo(x, y, x - size, y)
        path.quadTo(x, y, x, y - size)
        path.close()
        canvas.drawPath(path, paint)
    }

    private fun drawParticles(canvas: Canvas) {
        for (p in particles) {
            val alpha = ((1f - p.life / p.maxLife) * 230).toInt().coerceIn(0, 230)
            if (p.isHeart) {
                paint.color = Color.argb(alpha, 244, 114, 182)
                drawHeart(canvas, p.x, p.y, p.size)
            } else {
                paint.color = Color.argb(alpha, 186, 230, 253)
                drawSparkle(canvas, p.x, p.y, p.size * 0.7f)
            }
        }
    }

    private fun drawHeart(canvas: Canvas, x: Float, y: Float, s: Float) {
        path.reset()
        path.moveTo(x, y + s * 0.4f)
        path.cubicTo(x - s, y - s * 0.2f, x - s * 0.6f, y - s, x, y - s * 0.35f)
        path.cubicTo(x + s * 0.6f, y - s, x + s, y - s * 0.2f, x, y + s * 0.4f)
        path.close()
        canvas.drawPath(path, paint)
    }
}
