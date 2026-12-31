package com.watchbot.wear.avatar

import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Matrix
import android.graphics.Paint
import android.graphics.PorterDuff
import android.graphics.PorterDuffXfermode
import android.graphics.RadialGradient
import android.graphics.RectF
import android.graphics.Shader
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.AttributeSet
import android.util.Log
import android.view.Choreographer
import android.view.View
import org.json.JSONObject
import java.io.File
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicLong
import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.cos
import kotlin.math.max
import kotlin.math.min
import kotlin.math.pow
import kotlin.math.sin
import kotlin.math.tanh

/**
 * Native 60 FPS 2.5D Layered Mesh Rig renderer for Galaxy Watch 8.
 *
 * Mirrors the WebGL Rig Studio's hierarchical shared-pivot skeleton:
 * - Rigid head bone (`head_pivot` at neck junction) keeps face, eyes, irises, eyelashes,
 *   eyebrows, nose, mouth, bangs, hats, and earrings 100% locked together without tearing
 * - Bounded iris gaze tracking + synchronized eye-line blink with iris/sclera alpha fade
 * - Root-pinned hair & earring spring physics
 * - Exact WYSIWYG circular framing matching the Web 2.5D Rig Studio preview
 */
class LayeredMeshAvatarView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
) : View(context, attrs), WatchAvatarController, Choreographer.FrameCallback {

    companion object {
        private const val TAG = "LayeredMeshAvatarView"
        private const val MESH_COLS = 10
        private const val MESH_ROWS = 10
        private const val STUDIO_BEZEL_RATIO = 0.88f
        // Keep 1024px rigs razor-sharp under ~1.5x watch framing; downsample oversized (>1280px) canvases.
        private const val MAX_DECODE_CANVAS = 1280
        private val CHEEK_SIDES = intArrayOf(-1, 1)
        private val SHY_HATCH_OFFSETS = floatArrayOf(-0.35f, 0f, 0.35f)

        private val HEAD_ROLES = setOf(
            "back_hair", "ear_left", "ear_right", "head", "face", "nose", "blush",
            "eyewhite", "iris", "eyelash", "eye_left", "eye_right", "eyebrow", "mouth",
            "side_hair", "front_hair", "head_acc", "dangling_acc", "accessory",
        )

        // All front-head layers share ONE continuous 3D spherical face-dome field so eyes, mouth,
        // baked nose/blush, chin tip, and bangs turn together as one solid 3D face (zero floating!).
        private val DOME_ROLES = setOf(
            "face", "head", "nose", "blush", "eyewhite", "iris", "eyelash",
            "eye_left", "eye_right", "eyebrow", "mouth", "front_hair", "side_hair",
        )
    }

    private data class RigFraming(
        val scale: Float = 1.45f,
        val offsetX: Float = 0f,
        val offsetY: Float = 0.24f,
    )

    private data class RigAnchors(
        val headPivotX: Float = 0.50f,
        val headPivotY: Float = 0.35f,
        val bodyPivotX: Float = 0.50f,
        val bodyPivotY: Float = 0.72f,
        val eyeCenterY: Float = 0.28f,
        val eyeX: Float = 0.42f,
        val eyeY: Float = 0.26f,
        val eyeW: Float = 0.13f,
        val eyeH: Float = 0.035f,
        val irisX: Float = 0.43f,
        val irisY: Float = 0.26f,
        val irisW: Float = 0.11f,
        val irisH: Float = 0.033f,
        val faceX: Float = 0.36f,
        val faceY: Float = 0.20f,
        val faceW: Float = 0.28f,
        val faceH: Float = 0.28f,
        val mouthX: Float = 0.47f,
        val mouthY: Float = 0.31f,
        val mouthW: Float = 0.05f,
        val mouthH: Float = 0.02f,
    )

    private data class RigPhysics(
        val breathAmp: Float = 1.0f,
        val hairSway: Float = 1.0f,
        val earSway: Float = 1.0f,
        val headRange: Float = 1.0f,
        val blushColor: Int = Color.rgb(244, 114, 182),
        val blushX: Float = 0.50f,
        val blushY: Float = 0.30f,
        val blushSpread: Float = 0.045f,
        val mouthX: Float = 0.50f,
        val mouthY: Float = 0.33f,
        val eyeSpread: Float = 0f,
        val eyeTiltDeg: Float = 0f,
        val overlayShyEyes: Boolean = true,
        val overlayMouth: Boolean = true,
        // Painted resting mouth must vanish once the procedural mouth is drawn (mouth > 0.06), or its ends
        // poke out beside the open mouth. gain 10 => fully hidden by mouth = 0.10. Overridable per rig.
        val mouthFadeFloor: Float = 0f,
        val mouthFadeGain: Float = 10f,
        val dizzyMouthAlpha: Float = 0f,
        val oMouthScale: Float = 1.0f,
        val oMouthOffsetY: Float = 0.0f,
    )

    private data class RigLayer(
        val id: String,
        val role: String,
        val group: String,
        val emotionOnly: String,
        val visible: Boolean,
        val x: Float,
        val y: Float,
        val w: Float,
        val h: Float,
        val parallaxX: Float,
        val parallaxY: Float,
        val sway: Float,
        val breath: Float,
        val blinkScale: Float,
        val mouthOpen: Float,
        val bitmap: Bitmap,
    )

    private data class LoadedRig(
        val avatarId: String,
        val version: Long,
        val canvasW: Int,
        val canvasH: Int,
        val anchors: RigAnchors,
        val framing: RigFraming,
        val physics: RigPhysics,
        val layers: List<RigLayer>,
        val hasCustomHappyEyes: Boolean,
        val eyewhiteLayer: RigLayer?,
    )

    private data class Particle(
        var x: Float,
        var y: Float,
        var vx: Float,
        var vy: Float,
        var life: Float,
        var maxLife: Float,
        var size: Float,
        val glyph: String,
    )

    private var currentAvatarId: String = "qianwen"
    private var loadedRig: LoadedRig? = null
    private var decodingAvatarId: String? = null
    private val decodeExecutor = Executors.newSingleThreadExecutor { runnable ->
        Thread(runnable, "WatchBot-RigDecode").apply { isDaemon = true }
    }
    private val mainHandler = Handler(Looper.getMainLooper())
    private val loadGeneration = AtomicLong(0L)
    @Volatile private var released: Boolean = false

    private var emotionLowerName: String = AvatarEmotion.NEUTRAL.name.lowercase()
    private var emotion: AvatarEmotion = AvatarEmotion.NEUTRAL
        set(value) {
            if (field != value) {
                field = value
                emotionLowerName = value.name.lowercase()
            }
        }
    private var emotionRevertAtMs: Long = 0L
    private var botStatus: BotStatus = BotStatus.OFFLINE

    private var targetLip: Float = 0f
    private var smoothLip: Float = 0f

    private var targetHeadX: Float = 0f
    private var targetHeadY: Float = 0f
    private var targetHeadZ: Float = 0f
    private var headX: Float = 0f
    private var headY: Float = 0f
    private var headZ: Float = 0f
    private var lookResetAtMs: Long = 0L

    private var sway1: Float = 0f
    private var swayV1: Float = 0f
    private var sway2: Float = 0f
    private var swayV2: Float = 0f
    private var sway3: Float = 0f
    private var swayV3: Float = 0f
    private var petBounce: Float = 0f
    private var blushAlpha: Float = 0.16f
    private var isPurring: Boolean = false
    private var purrIntensity: Float = 0f
    private var purrPhase: Float = 0f
    private var nextPurrParticleAtMs: Long = 0L
    private var dizzyIntensity: Float = 0f

    private var blinkVal: Float = 0f
    private var nextBlinkAtMs: Long = SystemClock.uptimeMillis() + 2600L
    private var blinkStartAtMs: Long = 0L

    private var lastFrameMs: Long = SystemClock.uptimeMillis()
    private var startTimeMs: Long = SystemClock.uptimeMillis()
    private var active: Boolean = false
    private var callbackScheduled: Boolean = false

    private val particles = mutableListOf<Particle>()

    private val meshVerts = FloatArray((MESH_COLS + 1) * (MESH_ROWS + 1) * 2)
    private val bitmapPaint = Paint(Paint.ANTI_ALIAS_FLAG or Paint.FILTER_BITMAP_FLAG)
    private val eyeMaskPaint = Paint(Paint.ANTI_ALIAS_FLAG or Paint.FILTER_BITMAP_FLAG).apply {
        xfermode = PorterDuffXfermode(PorterDuff.Mode.DST_IN)
    }
    private val eyeMaskRect = RectF()
    private val paint = Paint(Paint.ANTI_ALIAS_FLAG)
    private val blushPaint = Paint(Paint.ANTI_ALIAS_FLAG)
    private val blushMatrix = Matrix()
    private var cachedBlushColor: Int = 0
    private var blushShader: RadialGradient? = null
    private val strokePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.ROUND
        strokeJoin = Paint.Join.ROUND
    }
    private val path = android.graphics.Path()
    private val textPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        textAlign = Paint.Align.CENTER
    }
    private val rect = RectF()
    private val tmpPoint = FloatArray(2)
    private var cachedBgW = 0
    private var cachedBgH = 0
    private var cachedBgAvatar = ""
    private var cachedBgColor = 0
    private var themeAccentColor: Int = 0
    private val bgHsv = FloatArray(3)
    private var bgShader: Shader? = null

    override fun setThemeColor(themeColorHex: String?) {
        val parsed = if (!themeColorHex.isNullOrBlank()) {
            try {
                Color.parseColor(themeColorHex.trim())
            } catch (_: Throwable) {
                0
            }
        } else {
            0
        }
        if (parsed != themeAccentColor) {
            themeAccentColor = parsed
            bgShader = null
            invalidate()
        }
    }

    fun hasLoadedRig(): Boolean = loadedRig != null

    /**
     * Decodes rig PNG bitmaps off the main thread and atomically swaps [loadedRig] on the UI thread.
     * Any superseded or post-release decode recycles its own bitmaps before returning; live bitmaps
     * are only ever recycled on the main thread so [onDraw] never observes a recycled bitmap.
     */
    fun loadRigForAsync(
        avatarId: String,
        forceReload: Boolean = false,
        onComplete: ((Boolean) -> Unit)? = null,
    ) {
        if (released) {
            onComplete?.invoke(false)
            return
        }
        val safeId = RigSyncManager.safeAvatarId(avatarId)
        val existing = loadedRig
        val switchedCharacter = existing != null && existing.avatarId != safeId
        currentAvatarId = safeId

        if (!forceReload && existing != null && existing.avatarId == safeId) {
            // Cancel any in-flight decode of a different character (prevents A -> B -> A race),
            // while allowing an in-flight OTA force-reload of the same character to finish.
            if (decodingAvatarId != null && decodingAvatarId != safeId) {
                loadGeneration.incrementAndGet()
                decodingAvatarId = null
            }
            onComplete?.invoke(true)
            return
        }

        val gen = loadGeneration.incrementAndGet()
        decodingAvatarId = safeId
        val appCtx = context.applicationContext
        try {
            decodeExecutor.execute {
                if (released || loadGeneration.get() != gen) return@execute
                val parsed = tryLoadFromFilesDir(appCtx, safeId, gen)
                    ?: tryLoadFromAssets(appCtx, safeId, gen)
                if (released || loadGeneration.get() != gen) {
                    recycleRigBitmaps(parsed)
                    return@execute
                }
                mainHandler.post {
                    if (released || loadGeneration.get() != gen) {
                        recycleRigBitmaps(parsed)
                        return@post
                    }
                    decodingAvatarId = null
                    replaceLoadedRig(parsed)
                    if (switchedCharacter && parsed != null) {
                        resetExpressionAndPoseForSwitch()
                    }
                    invalidate()
                    onComplete?.invoke(parsed != null)
                }
            }
        } catch (t: Throwable) {
            decodingAvatarId = null
            Log.w(TAG, "Failed scheduling background rig decode for '$safeId': ${t.message}")
            onComplete?.invoke(false)
        }
    }

    private fun resetExpressionAndPoseForSwitch() {
        isPurring = false
        purrIntensity = 0f
        dizzyIntensity = 0f
        emotion = AvatarEmotion.NEUTRAL
        emotionRevertAtMs = 0L
        blinkVal = 0f
        blinkStartAtMs = 0L
        nextBlinkAtMs = SystemClock.uptimeMillis() + 2600L
        blushAlpha = 0.16f
        targetLip = 0f
        smoothLip = 0f
        targetHeadX = 0f
        targetHeadY = 0f
        targetHeadZ = 0f
        lookResetAtMs = 0L
        particles.clear()
        petBounce = 0.50f
        swayV1 += 1.5f
    }

    override fun resetToNeutral() {
        isPurring = false
        purrIntensity = 0f
        dizzyIntensity = 0f
        emotion = AvatarEmotion.NEUTRAL
        emotionRevertAtMs = 0L
        blinkVal = 0f
        blinkStartAtMs = 0L
        nextBlinkAtMs = SystemClock.uptimeMillis() + 2600L
        blushAlpha = 0.14f
        targetLip = 0f
        smoothLip = 0f
        headX = 0f
        headY = 0f
        headZ = 0f
        targetHeadX = 0f
        targetHeadY = 0f
        targetHeadZ = 0f
        lookResetAtMs = 0L
        petBounce = 0f
        particles.clear()
        invalidate()
    }

    fun unloadRig() {
        decodingAvatarId = null
        loadGeneration.incrementAndGet()
        replaceLoadedRig(null)
        invalidate()
    }

    fun release() {
        released = true
        decodingAvatarId = null
        loadGeneration.incrementAndGet()
        setRenderingActive(false)
        replaceLoadedRig(null)
        decodeExecutor.shutdownNow()
    }

    private fun recycleRigBitmaps(rig: LoadedRig?) {
        if (rig == null) return
        for (layer in rig.layers) {
            try {
                if (!layer.bitmap.isRecycled) layer.bitmap.recycle()
            } catch (_: Throwable) {}
        }
    }

    private fun replaceLoadedRig(newRig: LoadedRig?) {
        val old = loadedRig
        loadedRig = newRig
        if (old != null && old !== newRig) {
            recycleRigBitmaps(old)
        }
    }

    private fun computeSampleSize(canvasW: Int, canvasH: Int): Int {
        val maxDim = max(canvasW, canvasH)
        var sample = 1
        while (maxDim / (sample * 2) >= MAX_DECODE_CANVAS) {
            sample *= 2
        }
        return sample
    }

    private fun tryLoadFromFilesDir(appCtx: Context, safeId: String, expectedGen: Long): LoadedRig? {
        val rigFile = RigSyncManager.rigJsonFile(appCtx, safeId)
        if (!rigFile.isFile) return null
        val dir = RigSyncManager.avatarDir(appCtx, safeId)
        return try {
            val json = JSONObject(rigFile.readText(Charsets.UTF_8))
            parseRigJson(safeId, json, expectedGen) { fileName, sampleSize ->
                val f = File(dir, File(fileName).name)
                if (!f.isFile) return@parseRigJson null
                BitmapFactory.decodeFile(f.absolutePath, BitmapFactory.Options().apply {
                    inPreferredConfig = Bitmap.Config.ARGB_8888
                    inSampleSize = sampleSize
                })
            }
        } catch (t: Throwable) {
            Log.w(TAG, "Failed loading cached rig '$safeId': ${t.message}")
            null
        }
    }

    private fun tryLoadFromAssets(appCtx: Context, safeId: String, expectedGen: Long): LoadedRig? {
        if (!RigSyncManager.hasBundledRig(appCtx, safeId)) return null
        val assetBase = "rigs/$safeId"
        return try {
            val text = appCtx.assets.open("$assetBase/rig.json").bufferedReader().use { it.readText() }
            val json = JSONObject(text)
            parseRigJson(safeId, json, expectedGen) { fileName, sampleSize ->
                val safeFile = File(fileName).name
                appCtx.assets.open("$assetBase/$safeFile").use { stream ->
                    BitmapFactory.decodeStream(stream, null, BitmapFactory.Options().apply {
                        inPreferredConfig = Bitmap.Config.ARGB_8888
                        inSampleSize = sampleSize
                    })
                }
            }
        } catch (t: Throwable) {
            Log.w(TAG, "Failed loading bundled rig '$safeId': ${t.message}")
            null
        }
    }

    private fun parseRigJson(
        safeId: String,
        json: JSONObject,
        expectedGen: Long,
        bitmapLoader: (String, Int) -> Bitmap?,
    ): LoadedRig? {
        val version = json.optLong("version", 0L)
        val canvasW = json.optInt("canvas_w", 1024).coerceAtLeast(1)
        val canvasH = json.optInt("canvas_h", 1024).coerceAtLeast(1)
        val sampleSize = computeSampleSize(canvasW, canvasH)

        val fObj = json.optJSONObject("framing")
        val framing = RigFraming(
            scale = fObj?.optDouble("scale", 1.45)?.toFloat() ?: 1.45f,
            offsetX = fObj?.optDouble("offset_x", 0.0)?.toFloat() ?: 0f,
            offsetY = fObj?.optDouble("offset_y", 0.24)?.toFloat() ?: 0.24f,
        )

        val pObj = json.optJSONObject("physics")
        val blushHex = pObj?.optString("blush_tint", "#f472b6") ?: "#f472b6"
        val blushColor = try {
            Color.parseColor(blushHex)
        } catch (_: Throwable) {
            Color.rgb(244, 114, 182)
        }
        val physics = RigPhysics(
            breathAmp = pObj?.optDouble("breath_amp", 1.0)?.toFloat() ?: 1.0f,
            hairSway = pObj?.optDouble("hair_sway", 1.0)?.toFloat() ?: 1.0f,
            earSway = pObj?.optDouble("ear_sway", 1.0)?.toFloat() ?: 1.0f,
            headRange = pObj?.optDouble("head_range", 1.0)?.toFloat() ?: 1.0f,
            blushColor = blushColor,
            blushX = pObj?.optDouble("blush_x", 0.50)?.toFloat() ?: 0.50f,
            blushY = pObj?.optDouble("blush_y", 0.30)?.toFloat() ?: 0.30f,
            blushSpread = pObj?.optDouble("blush_spread", 0.045)?.toFloat() ?: 0.045f,
            mouthX = pObj?.optDouble("mouth_x", 0.50)?.toFloat() ?: 0.50f,
            mouthY = pObj?.optDouble("mouth_y", 0.33)?.toFloat() ?: 0.33f,
            eyeSpread = pObj?.optDouble("eye_spread", 0.0)?.toFloat() ?: 0f,
            eyeTiltDeg = pObj?.optDouble("eye_tilt_deg", 0.0)?.toFloat() ?: 0f,
            overlayShyEyes = pObj?.optBoolean("overlay_shy_eyes", true) ?: true,
            overlayMouth = pObj?.optBoolean("overlay_mouth", true) ?: true,
            mouthFadeFloor = (pObj?.optDouble("mouth_fade_floor", 0.0)?.toFloat() ?: 0f).coerceIn(0f, 1f),
            mouthFadeGain = (pObj?.optDouble("mouth_fade_gain", 10.0)?.toFloat() ?: 10f).coerceIn(0f, 12f),
            dizzyMouthAlpha = (pObj?.optDouble("dizzy_mouth_alpha", 0.0)?.toFloat() ?: 0f).coerceIn(0f, 1f),
            oMouthScale = (pObj?.optDouble("o_mouth_scale", 1.0)?.toFloat() ?: 1.0f).coerceIn(0.5f, 1.5f),
            oMouthOffsetY = (pObj?.optDouble("o_mouth_offset_y", 0.0)?.toFloat() ?: 0.0f).coerceIn(-0.5f, 0.5f),
        )

        val layersArr = json.optJSONArray("layers") ?: return null
        val layers = ArrayList<RigLayer>(layersArr.length())
        for (i in 0 until layersArr.length()) {
            if (released || loadGeneration.get() != expectedGen) {
                for (decoded in layers) {
                    try {
                        if (!decoded.bitmap.isRecycled) decoded.bitmap.recycle()
                    } catch (_: Throwable) {}
                }
                return null
            }
            val lObj = layersArr.optJSONObject(i) ?: continue
            val file = lObj.optString("file", "").trim()
            if (file.isEmpty()) continue
            val bmp = bitmapLoader(file, sampleSize) ?: continue
            val role = lObj.optString("role", "custom")
            val defaultGroup = when {
                role == "bg" -> "bg"
                role in HEAD_ROLES -> "head"
                else -> "body"
            }
            layers.add(
                RigLayer(
                    id = lObj.optString("id", "layer_$i"),
                    role = role,
                    group = lObj.optString("group", defaultGroup),
                    emotionOnly = lObj.optString("emotion_only", ""),
                    visible = lObj.optBoolean("visible", true),
                    x = lObj.optDouble("x", 0.0).toFloat(),
                    y = lObj.optDouble("y", 0.0).toFloat(),
                    w = lObj.optDouble("w", 1.0).toFloat(),
                    h = lObj.optDouble("h", 1.0).toFloat(),
                    parallaxX = lObj.optDouble("parallax_x", 0.005).toFloat(),
                    parallaxY = lObj.optDouble("parallax_y", 0.004).toFloat(),
                    sway = lObj.optDouble("sway", 0.0).toFloat(),
                    breath = lObj.optDouble("breath", 0.55).toFloat(),
                    blinkScale = lObj.optDouble("blink_scale", 0.0).toFloat(),
                    mouthOpen = lObj.optDouble("mouth_open", 0.0).toFloat(),
                    bitmap = bmp,
                )
            )
        }
        if (layers.isEmpty()) return null

        val anchors = parseOrDeriveAnchors(json.optJSONObject("anchors"), layers)
        val hasCustomHappyEyes = layers.any { it.visible && it.emotionOnly == "happy" }
        val eyewhiteLayer = layers.firstOrNull { it.visible && it.role == "eyewhite" }
        return LoadedRig(
            avatarId = safeId,
            version = version,
            canvasW = canvasW,
            canvasH = canvasH,
            anchors = anchors,
            framing = framing,
            physics = physics,
            layers = layers,
            hasCustomHappyEyes = hasCustomHappyEyes,
            eyewhiteLayer = eyewhiteLayer,
        )
    }

    private fun parseOrDeriveAnchors(aObj: JSONObject?, layers: List<RigLayer>): RigAnchors {
        val eyeLayer = layers.firstOrNull {
            it.role == "eyewhite" || it.role == "eyelash" || it.role == "iris" ||
                it.role == "eye_left" || it.role == "eye_right"
        }
        val irisLayer = layers.firstOrNull { it.role == "iris" } ?: eyeLayer

        if (aObj != null) {
            val hp = aObj.optJSONArray("head_pivot")
            val bp = aObj.optJSONArray("body_pivot")
            val fb = aObj.optJSONArray("face_box")
            val mb = aObj.optJSONArray("mouth_box")
            val eb = aObj.optJSONArray("eye_box")
            val ib = aObj.optJSONArray("iris_box")
            if (hp != null && bp != null && fb != null && mb != null &&
                hp.length() >= 2 && bp.length() >= 2 && fb.length() >= 4 && mb.length() >= 4
            ) {
                val fx = fb.optDouble(0, 0.36).toFloat()
                val fy = fb.optDouble(1, 0.20).toFloat()
                val fw = fb.optDouble(2, 0.28).toFloat()
                val fh = fb.optDouble(3, 0.28).toFloat()
                val ex = eb?.optDouble(0)?.toFloat() ?: eyeLayer?.x ?: (fx + fw * 0.12f)
                val ey = eb?.optDouble(1)?.toFloat() ?: eyeLayer?.y ?: (fy + fh * 0.36f)
                val ew = eb?.optDouble(2)?.toFloat() ?: eyeLayer?.w ?: (fw * 0.76f)
                val eh = eb?.optDouble(3)?.toFloat() ?: eyeLayer?.h ?: (fh * 0.22f)
                val ix = ib?.optDouble(0)?.toFloat() ?: irisLayer?.x ?: ex
                val iy = ib?.optDouble(1)?.toFloat() ?: irisLayer?.y ?: ey
                val iw = ib?.optDouble(2)?.toFloat() ?: irisLayer?.w ?: ew
                val ih = ib?.optDouble(3)?.toFloat() ?: irisLayer?.h ?: eh
                return RigAnchors(
                    headPivotX = hp.optDouble(0, 0.5).toFloat(),
                    headPivotY = hp.optDouble(1, 0.35).toFloat(),
                    bodyPivotX = bp.optDouble(0, 0.5).toFloat(),
                    bodyPivotY = bp.optDouble(1, 0.72).toFloat(),
                    eyeCenterY = aObj.optDouble("eye_center_y", 0.28).toFloat(),
                    eyeX = ex, eyeY = ey, eyeW = ew, eyeH = eh,
                    irisX = ix, irisY = iy, irisW = iw, irisH = ih,
                    faceX = fx, faceY = fy, faceW = fw, faceH = fh,
                    mouthX = mb.optDouble(0, 0.47).toFloat(),
                    mouthY = mb.optDouble(1, 0.31).toFloat(),
                    mouthW = mb.optDouble(2, 0.05).toFloat(),
                    mouthH = mb.optDouble(3, 0.02).toFloat(),
                )
            }
        }
        val face = layers.firstOrNull { it.role == "face" || it.role == "head" }
        val neck = layers.firstOrNull { it.role == "neck" }
        val mouth = layers.firstOrNull { it.role == "mouth" }
        val fx = face?.x ?: 0.36f
        val fy = face?.y ?: 0.20f
        val fw = face?.w ?: 0.28f
        val fh = face?.h ?: 0.28f
        val hpX = neck?.let { it.x + it.w * 0.5f } ?: (fx + fw * 0.5f)
        val hpY = neck?.let { it.y + it.h * 0.35f } ?: (fy + fh * 0.92f)
        val eyeY = eyeLayer?.let { it.y + it.h * 0.58f } ?: (fy + fh * 0.48f)
        val ex = eyeLayer?.x ?: (fx + fw * 0.12f)
        val ey = eyeLayer?.y ?: (fy + fh * 0.36f)
        val ew = eyeLayer?.w ?: (fw * 0.76f)
        val eh = eyeLayer?.h ?: (fh * 0.22f)
        return RigAnchors(
            headPivotX = hpX,
            headPivotY = hpY,
            bodyPivotX = hpX,
            bodyPivotY = min(0.96f, fy + fh * 2.5f),
            eyeCenterY = eyeY,
            eyeX = ex, eyeY = ey, eyeW = ew, eyeH = eh,
            irisX = irisLayer?.x ?: ex,
            irisY = irisLayer?.y ?: ey,
            irisW = irisLayer?.w ?: ew,
            irisH = irisLayer?.h ?: eh,
            faceX = fx, faceY = fy, faceW = fw, faceH = fh,
            mouthX = mouth?.x ?: (fx + fw * 0.39f),
            mouthY = mouth?.y ?: (fy + fh * 0.71f),
            mouthW = mouth?.w ?: (fw * 0.22f),
            mouthH = mouth?.h ?: (fh * 0.10f),
        )
    }

    // ---------------- WatchAvatarController ----------------

    override fun setAvatarTheme(avatarId: String) {
        val safeId = RigSyncManager.safeAvatarId(avatarId)
        if (safeId != currentAvatarId || loadedRig?.avatarId != safeId) {
            loadRigForAsync(safeId)
        }
    }

    override fun setEmotion(emotion: AvatarEmotion, holdMs: Long) {
        this.emotion = emotion
        this.emotionRevertAtMs = if (holdMs > 0L) SystemClock.uptimeMillis() + holdMs else 0L
        if (emotion == AvatarEmotion.SHY) {
            petBounce = max(petBounce, 0.55f)
        } else if (emotion == AvatarEmotion.EXCITED || emotion == AvatarEmotion.HAPPY) {
            petBounce = max(petBounce, 0.45f)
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
        if (status == BotStatus.LISTENING) {
            swayV1 += 1.0f
        }
    }

    override fun setLipSync(level: Float) {
        targetLip = level.coerceIn(0f, 1f)
    }

    override fun setLookTarget(normX: Float, normY: Float) {
        val nx = ((normX.coerceIn(0f, 1f) - 0.5f) * 2f).coerceIn(-1f, 1f)
        val ny = ((normY.coerceIn(0f, 1f) - 0.5f) * 2f).coerceIn(-1f, 1f)
        targetHeadX = nx
        targetHeadY = ny
        targetHeadZ = (nx * 0.55f).coerceIn(-1f, 1f)
        lookResetAtMs = SystemClock.uptimeMillis() + 3400L
    }

    override fun triggerPet(normX: Float, normY: Float) {
        isPurring = false
        setEmotion(AvatarEmotion.SHY, holdMs = 2800L)
        petBounce = 1.0f
        swayV1 += if (normX < 0.5f) 2.8f else -2.8f
        val w = width.coerceAtLeast(1).toFloat()
        val h = height.coerceAtLeast(1).toFloat()
        val cx = w * normX.coerceIn(0.2f, 0.8f)
        val cy = h * normY.coerceIn(0.2f, 0.65f)
        val isGemini = currentAvatarId.equals("gemini", ignoreCase = true)
        for (i in 0 until 6) {
            val angle = (-135f + i * 22f) * (PI / 180.0)
            val speed = 42f + (i % 3) * 20f
            particles.add(
                Particle(
                    x = cx + (i - 2.5f) * 10f,
                    y = cy,
                    vx = (cos(angle) * speed).toFloat(),
                    vy = (sin(angle) * speed - 26f).toFloat(),
                    life = 0f,
                    maxLife = 1.15f + (i % 2) * 0.25f,
                    size = 17f + (i % 3) * 4f,
                    glyph = if (isGemini && i % 2 == 1) "✦" else if (i % 2 == 0) "♥" else "✦",
                )
            )
        }
    }

    override fun setPurring(active: Boolean) {
        if (active == isPurring) return
        isPurring = active
        val now = SystemClock.uptimeMillis()
        if (active) {
            purrPhase = 0f
            targetHeadZ = 0f
            emotion = AvatarEmotion.HAPPY
            emotionRevertAtMs = 0L
            petBounce = max(petBounce, 0.28f)
            nextPurrParticleAtMs = now
        } else if (emotion == AvatarEmotion.HAPPY) {
            // Keep warm smile briefly after finger lifts, then smoothly open jewel eyes
            emotionRevertAtMs = now + 1350L
        }
    }

    override fun triggerDizzy(durationMs: Long) {
        isPurring = false
        val now = SystemClock.uptimeMillis()
        emotion = AvatarEmotion.DIZZY
        emotionRevertAtMs = now + durationMs.coerceIn(1500L, 6000L)
        petBounce = 0.85f
        swayV1 += 8.2f
        swayV2 -= 6.4f
        swayV3 += 5.2f

        val w = width.coerceAtLeast(1).toFloat()
        val h = height.coerceAtLeast(1).toFloat()
        val cx = w * 0.5f
        val cy = h * 0.34f
        for (i in 0 until 6) {
            val angle = (-155f + i * 26f) * (PI / 180.0)
            val speed = 52f + (i % 3) * 22f
            particles.add(
                Particle(
                    x = cx + (i - 2.5f) * 14f,
                    y = cy,
                    vx = (cos(angle) * speed).toFloat(),
                    vy = (sin(angle) * speed - 22f).toFloat(),
                    life = 0f,
                    maxLife = 1.35f + (i % 2) * 0.25f,
                    size = 16f + (i % 3) * 4f,
                    glyph = if (i % 2 == 0) "✦" else "★",
                )
            )
        }
    }

    override fun setRenderingActive(active: Boolean) {
        this.active = active
        if (active) {
            lastFrameMs = SystemClock.uptimeMillis()
            scheduleFrame()
        } else {
            cancelFrame()
        }
    }

    override fun onAttachedToWindow() {
        super.onAttachedToWindow()
        if (active) scheduleFrame()
    }

    override fun onDetachedFromWindow() {
        super.onDetachedFromWindow()
        cancelFrame()
    }

    private fun scheduleFrame() {
        if (!callbackScheduled && active && isAttachedToWindow) {
            callbackScheduled = true
            Choreographer.getInstance().postFrameCallback(this)
        }
    }

    private fun cancelFrame() {
        if (callbackScheduled) {
            callbackScheduled = false
            Choreographer.getInstance().removeFrameCallback(this)
        }
    }

    override fun doFrame(frameTimeNanos: Long) {
        callbackScheduled = false
        if (!active || !isAttachedToWindow) return

        val now = SystemClock.uptimeMillis()
        val dt = ((now - lastFrameMs).coerceIn(1L, 50L)) / 1000f
        lastFrameMs = now
        val t = (now - startTimeMs) / 1000f

        updateSimulation(now, t, dt)
        invalidate()
        scheduleFrame()
    }

    private fun updateSimulation(now: Long, t: Float, dt: Float) {
        if (emotionRevertAtMs > 0L && now >= emotionRevertAtMs) {
            val wasClosedEye = (
                emotion == AvatarEmotion.HAPPY ||
                    emotion == AvatarEmotion.SHY ||
                    emotion == AvatarEmotion.DIZZY
                )
            emotion = AvatarEmotion.NEUTRAL
            emotionRevertAtMs = 0L
            if (wasClosedEye) {
                // Smooth ~85ms eye-opening unfold from closed eyelids back to open jewel eyes
                blinkStartAtMs = now - 85L
                blinkVal = 1f
            }
        }

        if (lookResetAtMs > 0L && now >= lookResetAtMs) {
            targetHeadX = 0f
            targetHeadY = 0f
            targetHeadZ = 0f
            lookResetAtMs = 0L
        }

        val lipAlpha = min(1f, dt * 18f)
        smoothLip += (targetLip - smoothLip) * lipAlpha
        if (botStatus != BotStatus.SPEAKING && targetLip < 0.01f) {
            smoothLip *= (1f - min(1f, dt * 12f))
        }

        var poseX = 0f
        var poseY = 0f
        var poseZ = 0f
        when (emotion) {
            AvatarEmotion.SHY -> {
                poseY = 0.14f
                poseZ = 0.42f
            }
            AvatarEmotion.THINKING -> {
                poseX = -0.22f
                poseY = -0.20f
                poseZ = -0.42f
            }
            AvatarEmotion.EXCITED, AvatarEmotion.HAPPY -> {
                poseZ = sin(t * 3.0f) * 0.20f * (1f - purrIntensity)
            }
            AvatarEmotion.SURPRISED -> {
                poseY = -0.16f
            }
            AvatarEmotion.DIZZY -> {
                poseX = sin(t * 6.4f) * 0.65f
                poseY = cos(t * 4.8f) * 0.30f
                poseZ = sin(t * 5.6f) * 1.05f
                swayV1 += cos(t * 7.2f) * 9.5f * dt
                swayV2 -= sin(t * 6.4f) * 6.5f * dt
            }
            AvatarEmotion.NEUTRAL -> Unit
        }
        val targetPurr = if (isPurring) 1f else 0f
        purrIntensity += (targetPurr - purrIntensity) * min(1f, dt * 6.0f)
        if (purrIntensity > 0.005f) {
            // Affectionate cohesive 2.5D cheek-nuzzle: glides the whole head gently left <-> right
            // with tight depth parallax (zero hair/face detachment) and a soft U-arc cheek press.
            purrPhase += dt * 3.1f
            val nuzzleYaw = (tanh((sin(purrPhase) * 1.25f).toDouble()) / tanh(1.25)).toFloat()
            poseX += nuzzleYaw * 1.00f * purrIntensity
            poseY += (0.12f - cos(purrPhase * 2f) * 0.09f) * purrIntensity
            poseZ += nuzzleYaw * 0.14f * purrIntensity
            swayV1 += -cos(purrPhase) * 1.5f * purrIntensity * dt
            if (isPurring && now >= nextPurrParticleAtMs && width > 0 && height > 0) {
                nextPurrParticleAtMs = now + 420L
                val isGemini = currentAvatarId.equals("gemini", ignoreCase = true)
                val side = if (nuzzleYaw >= 0f) 1f else -1f
                particles.add(
                    Particle(
                        x = width * (0.5f + side * 0.17f),
                        y = height * 0.36f,
                        vx = side * 14f,
                        vy = -44f,
                        life = 0f,
                        maxLife = 1.25f,
                        size = 16f,
                        glyph = if (isGemini) (if (side > 0f) "♪" else "♥") else (if (side > 0f) "✦" else "♥"),
                    )
                )
            }
        }
        if (botStatus == BotStatus.LISTENING) {
            poseZ += 0.18f
            poseY -= 0.08f
        } else if (botStatus == BotStatus.THINKING) {
            poseX -= 0.16f
            poseZ -= 0.32f
        } else if (botStatus == BotStatus.SPEAKING) {
            poseY += sin(t * 5.0f) * 0.08f * (0.4f + smoothLip)
            poseZ += sin(t * 2.3f) * 0.15f
        }

        val idleX = sin(t * 0.85f) * 0.08f * (1f - purrIntensity)
        val idleZ = sin(t * 0.65f) * 0.06f * (1f - purrIntensity)
        val effTargetX = targetHeadX * (1f - purrIntensity * 0.72f)
        val effTargetZ = targetHeadZ * (1f - purrIntensity * 0.85f)
        val desiredX = (effTargetX + poseX + idleX).coerceIn(-1.15f, 1.15f)
        val desiredY = (targetHeadY + poseY).coerceIn(-1.05f, 1.05f)
        val desiredZ = (effTargetZ + poseZ + idleZ).coerceIn(-1.05f, 1.05f)

        val prevX = headX
        val prevZ = headZ
        val smoothStep = min(1f, dt * 9.5f)
        headX += (desiredX - headX) * smoothStep
        headY += (desiredY - headY) * smoothStep
        headZ += (desiredZ - headZ) * smoothStep

        val targetDizzy = if (emotion == AvatarEmotion.DIZZY) 1f else 0f
        dizzyIntensity += (targetDizzy - dizzyIntensity) * min(1f, dt * 7.5f)
        val swayClamp = 2.0f + dizzyIntensity * 1.8f

        val headVel = (headX - prevX) / dt + ((headZ - prevZ) / dt) * 0.6f
        val drive = -headVel * 0.12f + sin(t * 1.7f) * 0.18f
        swayV1 += ((drive - sway1) * 52f - swayV1 * 7.2f) * dt
        sway1 = (sway1 + swayV1 * dt).coerceIn(-swayClamp, swayClamp)
        swayV2 += ((sway1 - sway2) * 34f - swayV2 * 5.4f) * dt
        sway2 = (sway2 + swayV2 * dt).coerceIn(-swayClamp, swayClamp)
        swayV3 += ((sway2 - sway3) * 22f - swayV3 * 4.2f) * dt
        sway3 = (sway3 + swayV3 * dt).coerceIn(-swayClamp, swayClamp)

        if (petBounce > 0.001f) {
            petBounce = max(0f, petBounce - dt * 2.1f)
        }

        val targetBlush = when {
            isPurring -> 0.78f
            emotion == AvatarEmotion.SHY -> 0.90f
            emotion == AvatarEmotion.DIZZY -> 0.72f
            emotion == AvatarEmotion.HAPPY || emotion == AvatarEmotion.EXCITED -> 0.42f
            else -> 0.14f
        }
        blushAlpha += (targetBlush - blushAlpha) * min(1f, dt * 6f)

        if (blinkStartAtMs == 0L && now >= nextBlinkAtMs) {
            blinkStartAtMs = now
        }
        if (blinkStartAtMs > 0L) {
            val prog = (now - blinkStartAtMs) / 170f
            if (prog >= 1f) {
                blinkVal = 0f
                blinkStartAtMs = 0L
                nextBlinkAtMs = now + 2600L + ((now * 31L) % 2400L)
            } else {
                blinkVal = sin(prog * PI).toFloat()
            }
        }

        val iter = particles.iterator()
        while (iter.hasNext()) {
            val p = iter.next()
            p.life += dt
            p.x += p.vx * dt
            p.y += p.vy * dt
            if (p.life >= p.maxLife) iter.remove()
        }
    }

    // ---------------- Drawing ----------------

    override fun onDraw(canvas: Canvas) {
        val w = width.toFloat()
        val h = height.toFloat()
        if (w <= 0f || h <= 0f) return

        val t = (SystemClock.uptimeMillis() - startTimeMs) / 1000f
        drawBackdrop(canvas, w, h, t)

        val rig = loadedRig ?: return
        val breath = sin(t * 2.1f)
        val emoBounce = if (emotion == AvatarEmotion.EXCITED) -abs(sin(t * 4.2f)) * (h * 0.012f) else 0f
        val bounceY = -sin(petBounce * PI).toFloat() * (h * 0.028f) + emoBounce
        val hasCustomHappy = rig.hasCustomHappyEyes
        val usePurrSmileOverlay = isPurring && !hasCustomHappy && rig.physics.overlayShyEyes
        val effectiveBlink = if (
            emotion == AvatarEmotion.SHY ||
            emotion == AvatarEmotion.DIZZY ||
            usePurrSmileOverlay ||
            (emotion == AvatarEmotion.HAPPY && hasCustomHappy)
        ) 0f else blinkVal
        val emoMouth = when (emotion) {
            AvatarEmotion.SURPRISED -> 0.50f
            AvatarEmotion.EXCITED -> 0.34f
            else -> 0f
        }
        val effectiveMouth = max(smoothLip, emoMouth).coerceIn(0f, 1f)

        // Exact WYSIWYG projection matching Web 2.5D Rig Studio's 0.88 circular bezel preview
        val virtW = w / STUDIO_BEZEL_RATIO
        val virtH = h / STUDIO_BEZEL_RATIO
        val aspect = rig.canvasW.toFloat() / rig.canvasH.coerceAtLeast(1).toFloat()
        val baseW = if (aspect >= 1f) virtW else virtW * aspect
        val baseH = if (aspect >= 1f) virtH / aspect else virtH
        val drawScale = rig.framing.scale
        val scaledW = baseW * drawScale
        val scaledH = baseH * drawScale
        val originX = (w - scaledW) * 0.5f + rig.framing.offsetX * virtW
        val originY = (h - scaledH) * 0.5f + rig.framing.offsetY * virtH
        val pxUnit = virtH / 720f

        // Whole-body dizzy stagger wobble (sways shoulders, body, head, and overlays seamlessly with zero neck seam!)
        val hasBodyWobble = dizzyIntensity > 0.01f
        if (hasBodyWobble) {
            val bodyPivX = originX + rig.anchors.bodyPivotX * scaledW
            val bodyPivY = originY + rig.anchors.bodyPivotY * scaledH
            val wobbleWave = sin(t * 5.2f)
            val wobbleX = wobbleWave * (w * 0.036f) * dizzyIntensity
            val wobbleY = -abs(wobbleWave) * (h * 0.016f) * dizzyIntensity
            val wobbleDeg = wobbleWave * 5.8f * dizzyIntensity
            canvas.save()
            canvas.translate(wobbleX, wobbleY)
            canvas.rotate(wobbleDeg, bodyPivX, bodyPivY)
        }

        val eyewhiteLayer = rig.eyewhiteLayer?.takeIf { !it.bitmap.isRecycled }
        for (layer in rig.layers) {
            if (!layer.visible || layer.bitmap.isRecycled) continue
            if (layer.role == "iris" && eyewhiteLayer != null && effectiveBlink < 0.68f) {
                // Live2D-style eyewhite alpha clipping: iris glides smoothly inside the eye socket
                // and NEVER spills below the lower lid onto the cheek!
                val margin = max(w, h) * 0.14f
                eyeMaskRect.set(
                    (originX + eyewhiteLayer.x * scaledW - margin).coerceIn(0f, w),
                    (originY + eyewhiteLayer.y * scaledH - margin).coerceIn(0f, h),
                    (originX + (eyewhiteLayer.x + eyewhiteLayer.w) * scaledW + margin).coerceIn(0f, w),
                    (originY + (eyewhiteLayer.y + eyewhiteLayer.h) * scaledH + margin).coerceIn(0f, h),
                )
                if (eyeMaskRect.width() > 2f && eyeMaskRect.height() > 2f) {
                    val saveId = canvas.saveLayer(eyeMaskRect, null)
                    drawDeformedLayer(
                        canvas = canvas,
                        rig = rig,
                        layer = layer,
                        originX = originX,
                        originY = originY,
                        scaledW = scaledW,
                        scaledH = scaledH,
                        pxUnit = pxUnit,
                        t = t,
                        breath = breath,
                        blink = effectiveBlink,
                        mouth = effectiveMouth,
                        bounceY = bounceY,
                    )
                    drawDeformedLayer(
                        canvas = canvas,
                        rig = rig,
                        layer = eyewhiteLayer,
                        originX = originX,
                        originY = originY,
                        scaledW = scaledW,
                        scaledH = scaledH,
                        pxUnit = pxUnit,
                        t = t,
                        breath = breath,
                        blink = effectiveBlink,
                        mouth = effectiveMouth,
                        bounceY = bounceY,
                        paintOverride = eyeMaskPaint,
                        forceFullAlpha = true,
                    )
                    canvas.restoreToCount(saveId)
                    continue
                }
            }
            drawDeformedLayer(
                canvas = canvas,
                rig = rig,
                layer = layer,
                originX = originX,
                originY = originY,
                scaledW = scaledW,
                scaledH = scaledH,
                pxUnit = pxUnit,
                t = t,
                breath = breath,
                blink = effectiveBlink,
                mouth = effectiveMouth,
                bounceY = bounceY,
            )
        }

        drawProceduralOverlays(
            canvas = canvas,
            rig = rig,
            originX = originX,
            originY = originY,
            scaledW = scaledW,
            scaledH = scaledH,
            pxUnit = pxUnit,
            t = t,
            breath = breath,
            blink = effectiveBlink,
            mouth = effectiveMouth,
            bounceY = bounceY,
        )

        if (hasBodyWobble) {
            canvas.restore()
        }
    }

    private fun resolveAccentColor(): Int {
        if (themeAccentColor != 0) return themeAccentColor
        return if (currentAvatarId.equals("gemini", ignoreCase = true)) Color.rgb(168, 85, 247) else Color.rgb(59, 130, 246)
    }

    private fun drawBackdrop(canvas: Canvas, w: Float, h: Float, t: Float) {
        val accent = resolveAccentColor()
        if (bgShader == null || cachedBgW != width || cachedBgH != height ||
            cachedBgAvatar != currentAvatarId || cachedBgColor != accent
        ) {
            cachedBgW = width
            cachedBgH = height
            cachedBgAvatar = currentAvatarId
            cachedBgColor = accent
            Color.colorToHSV(accent, bgHsv)
            val hue = bgHsv[0]
            val baseSat = bgHsv[1]

            // Luminance-normalized dark AMOLED ambient glow derived from any character theme_color
            bgHsv[0] = hue
            bgHsv[1] = baseSat.coerceIn(0.45f, 0.78f)
            bgHsv[2] = 0.28f
            val centerColor = Color.HSVToColor(bgHsv)

            bgHsv[1] = (baseSat * 0.85f).coerceIn(0.35f, 0.72f)
            bgHsv[2] = 0.14f
            val midColor = Color.HSVToColor(bgHsv)

            bgHsv[1] = (baseSat * 0.65f).coerceIn(0.25f, 0.58f)
            bgHsv[2] = 0.065f
            val edgeColor = Color.HSVToColor(bgHsv)

            bgShader = RadialGradient(
                w * 0.5f, h * 0.44f, max(w, h) * 0.62f,
                intArrayOf(centerColor, midColor, edgeColor),
                floatArrayOf(0f, 0.58f, 1f),
                Shader.TileMode.CLAMP,
            )
        }
        paint.shader = bgShader
        paint.style = Paint.Style.FILL
        canvas.drawRect(0f, 0f, w, h, paint)
        paint.shader = null

        val ringColor = when (botStatus) {
            BotStatus.LISTENING -> {
                Color.colorToHSV(accent, bgHsv)
                bgHsv[1] = bgHsv[1].coerceIn(0.65f, 0.88f)
                bgHsv[2] = 0.96f
                Color.HSVToColor(bgHsv)
            }
            BotStatus.THINKING -> Color.rgb(168, 85, 247)
            BotStatus.SPEAKING -> {
                Color.colorToHSV(accent, bgHsv)
                bgHsv[1] = (bgHsv[1] * 0.55f).coerceIn(0.38f, 0.62f)
                bgHsv[2] = 0.98f
                Color.HSVToColor(bgHsv)
            }
            else -> 0
        }
        if (ringColor != 0) {
            val pulse = 0.55f + 0.45f * sin(t * 4.5f)
            paint.style = Paint.Style.STROKE
            paint.strokeWidth = 6f
            paint.color = Color.argb((70 + (pulse * 95).toInt()).coerceIn(0, 255), Color.red(ringColor), Color.green(ringColor), Color.blue(ringColor))
            canvas.drawCircle(w * 0.5f, h * 0.5f, min(w, h) * 0.485f, paint)
            paint.style = Paint.Style.FILL
        }
    }

    private fun effectiveParallaxX(basePx: Float, role: String): Float {
        // Front-face features share the unified 3D spherical dome warp (`computeFaceDomeX`),
        // so keep their flat parallax unified (~0.0015) so eyes/mouth NEVER float off the nose, blush, or chin!
        return when (role) {
            "back_hair" -> -0.0065f
            "face", "head", "nose", "blush",
            "eyewhite", "iris", "eyelash", "eye_left", "eye_right", "mouth" -> 0.0015f
            "eyebrow" -> 0.0018f
            "ear_left", "ear_right", "dangling_acc" -> 0.0010f
            "front_hair", "side_hair" -> 0.0024f
            "head_acc", "accessory" -> 0.0035f
            else -> basePx.coerceIn(-0.0085f, 0.0105f)
        }
    }

    /**
     * Unified 3D spherical face-dome displacement at normalized rig coordinate `(nx, ny)`.
     * Shifts nose, chin tip, baked blush, eyes, mouth, and forehead bangs by the exact same
     * smooth `sin(u_face * PI)` dome profile (expanding the near cheek & foreshortening the far cheek)
     * while anchoring outer temples to zero so hair & silhouette never detach.
     */
    private fun computeFaceDomeX(
        nx: Float,
        ny: Float,
        rig: LoadedRig,
        scaledW: Float,
        effHx: Float,
    ): Float {
        val anc = rig.anchors
        if (anc.faceW <= 0.001f || anc.faceH <= 0.001f) return 0f
        val uFace = ((nx - anc.faceX) / anc.faceW).coerceIn(0f, 1f)
        if (uFace <= 0.001f || uFace >= 0.999f) return 0f
        val vWeight = when {
            ny < anc.faceY -> (1f - (anc.faceY - ny) / (anc.faceH * 0.65f)).coerceIn(0f, 1f)
            ny > anc.faceY + anc.faceH -> (1f - (ny - (anc.faceY + anc.faceH)) / (anc.faceH * 0.35f)).coerceIn(0f, 1f)
            else -> 1f
        }
        if (vWeight <= 0.001f) return 0f
        val turnAmpFrac = anc.faceW * (0.042f + purrIntensity * 0.056f)
        return sin(uFace * PI).toFloat() * vWeight * effHx * turnAmpFrac * scaledW * rig.physics.headRange
    }

    private fun transformHeadPoint(
        nx: Float,
        ny: Float,
        rig: LoadedRig,
        originX: Float,
        originY: Float,
        scaledW: Float,
        scaledH: Float,
        pxUnit: Float,
        breath: Float,
        bounceY: Float,
        parallaxX: Float,
        parallaxY: Float,
        role: String = "eyelash",
    ) {
        val range = rig.physics.headRange
        val pivX = originX + rig.anchors.headPivotX * scaledW
        val pivY = originY + rig.anchors.headPivotY * scaledH
        val effHx = tanh((headX * 0.90f).toDouble()).toFloat()
        val effHy = tanh((headY * 0.85f).toDouble()).toFloat()
        val domeX = if (role in DOME_ROLES) computeFaceDomeX(nx, ny, rig, scaledW, effHx) else 0f
        val x = originX + nx * scaledW + domeX
        val y = originY + ny * scaledH
        val rotRad = (headZ * 5.8f * range * PI / 180.0).toFloat()
        val cosR = cos(rotRad)
        val sinR = sin(rotRad)
        val effPx = effectiveParallaxX(parallaxX, role)
        val sharedGlideX = effHx * 0.0085f * scaledW * range * purrIntensity
        val sharedGlideY = effHy * 0.0040f * scaledH * range * purrIntensity
        val shiftX = sharedGlideX + effHx * effPx * scaledW * range
        val shiftY = sharedGlideY + effHy * parallaxY * scaledH * range +
            breath * 0.55f * 5.5f * rig.physics.breathAmp * pxUnit +
            bounceY
        val headScale = 1f + 0.016f * purrIntensity
        val rx0 = (x - pivX) * headScale
        val ry0 = (y - pivY) * headScale
        tmpPoint[0] = pivX + rx0 * cosR - ry0 * sinR + shiftX
        tmpPoint[1] = pivY + rx0 * sinR + ry0 * cosR + shiftY
    }

    private fun smoothstep(e0: Float, e1: Float, x: Float): Float {
        val k = ((x - e0) / (e1 - e0)).coerceIn(0f, 1f)
        return k * k * (3f - 2f * k)
    }

    private fun drawDeformedLayer(
        canvas: Canvas,
        rig: LoadedRig,
        layer: RigLayer,
        originX: Float,
        originY: Float,
        scaledW: Float,
        scaledH: Float,
        pxUnit: Float,
        t: Float,
        breath: Float,
        blink: Float,
        mouth: Float,
        bounceY: Float,
        paintOverride: Paint? = null,
        forceFullAlpha: Boolean = false,
    ) {
        val phys = rig.physics
        val range = phys.headRange
        val role = layer.role
        val isHead = layer.group == "head"
        val isBg = layer.group == "bg"
        val isEyePart = role == "eyewhite" || role == "iris" || role == "eyelash" ||
            role == "eye_left" || role == "eye_right"
        val useShyChevron = phys.overlayShyEyes && emotion == AvatarEmotion.SHY
        val isDizzy = emotion == AvatarEmotion.DIZZY
        val isHappySmile = emotion == AvatarEmotion.HAPPY
        val hasCustomHappyEyes = rig.hasCustomHappyEyes
        val usePurrSmileOverlay = isPurring && !hasCustomHappyEyes && phys.overlayShyEyes
        val currentEmoName = emotionLowerName
        if (layer.emotionOnly.isNotEmpty()) {
            if (layer.emotionOnly != currentEmoName) return
        } else {
            if ((useShyChevron || isDizzy || usePurrSmileOverlay) && isEyePart) return
            if (isHappySmile && hasCustomHappyEyes && isEyePart) return
        }

        val alphaFrac = when {
            role == "iris" || role == "eyewhite" -> (1f - blink * 1.45f).coerceIn(0f, 1f)
            role == "mouth" && isDizzy && (mouth <= 0.06f || phys.overlayMouth) -> phys.dizzyMouthAlpha
            role == "mouth" && phys.overlayMouth && mouth > 0.06f ->
                (1f - mouth * phys.mouthFadeGain).coerceIn(phys.mouthFadeFloor, 1f)
            else -> 1f
        }
        if (alphaFrac <= 0.005f) return

        val lx = originX + layer.x * scaledW
        val ly = originY + layer.y * scaledH
        val lw = layer.w * scaledW
        val lh = layer.h * scaledH

        val pivX = originX + (if (isHead) rig.anchors.headPivotX else rig.anchors.bodyPivotX) * scaledW
        val pivY = originY + (if (isHead) rig.anchors.headPivotY else rig.anchors.bodyPivotY) * scaledH

        val isEar = role == "ear_left" || role == "ear_right"
        val isHair = role == "back_hair" || role == "side_hair" || role == "front_hair"
        val isDangling = role == "dangling_acc"
        val dizzyBoost = 1f + dizzyIntensity * 0.75f
        val swayMult = when {
            isEar || isDangling -> phys.earSway * dizzyBoost
            isHair -> phys.hairSway * dizzyBoost
            else -> 0.25f
        }

        val effHx = tanh((headX * 0.90f).toDouble()).toFloat()
        val effHy = tanh((headY * 0.85f).toDouble()).toFloat()
        val clampedPx = effectiveParallaxX(layer.parallaxX, role)
        val clampedPy = layer.parallaxY.coerceIn(-0.0055f, 0.0065f)
        val useDome = role in DOME_ROLES

        var extraX = 0f
        var extraY = 0f
        if (role == "iris") {
            val ewLayer = rig.eyewhiteLayer
            val eyeW = if (ewLayer != null && ewLayer.w > 0.01f) ewLayer.w else rig.anchors.eyeW
            val eyeH = if (ewLayer != null && ewLayer.h > 0.005f) ewLayer.h else rig.anchors.eyeH
            val maxGazeX = min(0.0052f, eyeW * 0.042f)
            val maxGazeUp = min(0.0040f, eyeH * 0.11f)
            val maxGazeDown = min(0.0028f, eyeH * 0.075f)
            val gazeHx = if (emotion == AvatarEmotion.THINKING) 0.72f else effHx
            val gazeHy = if (emotion == AvatarEmotion.THINKING) -0.78f else effHy
            extraX = (gazeHx * 0.0048f * range).coerceIn(-maxGazeX, maxGazeX) * scaledW
            extraY = (gazeHy * 0.0036f * range).coerceIn(-maxGazeUp, maxGazeDown) * scaledH
        } else if (role == "eyebrow") {
            val emoLift = when (emotion) {
                AvatarEmotion.SURPRISED -> -0.0085f
                AvatarEmotion.EXCITED -> -0.0055f
                AvatarEmotion.HAPPY -> -0.0040f
                AvatarEmotion.SHY -> 0.0035f
                AvatarEmotion.DIZZY -> 0.0048f
                AvatarEmotion.THINKING -> 0.0040f
                else -> 0f
            }
            extraY = (emoLift + blink * 0.003f) * scaledH
        }

        val shiftX = effHx * clampedPx * scaledW * range + extraX
        val shiftY = effHy * clampedPy * scaledH * range +
            breath * layer.breath * 5.5f * phys.breathAmp * pxUnit +
            (if (isBg) 0f else bounceY) +
            extraY

        val rotDeg = when {
            isBg -> 0f
            isHead -> headZ * 5.8f * range
            else -> headZ * 1.4f * range
        }

        val sharedEyeY = originY + rig.anchors.eyeCenterY * scaledH
        val eyeMidX = rig.anchors.eyeX + rig.anchors.eyeW * 0.5f
        val eyeTiltRad = (phys.eyeTiltDeg * PI / 180.0).toFloat()
        val eyeTiltSlope = kotlin.math.tan(eyeTiltRad)
        val blinkSquash = layer.blinkScale * blink
        val mouthStretch = if (!phys.overlayMouth && role == "mouth") layer.mouthOpen * mouth else 0f
        val headScale = if (isHead) (1f + 0.016f * purrIntensity) else 1f
        val baseSharedGlideX = if (isHead) (effHx * 0.0085f * scaledW * range * purrIntensity) else 0f
        val baseSharedGlideY = if (isHead) (effHy * 0.0040f * scaledH * range * purrIntensity) else 0f
        val surpriseScaleY = if (emotion == AvatarEmotion.SURPRISED) {
            when (role) {
                "iris" -> 0.82f
                "eyewhite", "eyelash" -> 1.14f
                else -> 1.0f
            }
        } else 1.0f

        var idx = 0
        for (r in 0..MESH_ROWS) {
            val v = r / MESH_ROWS.toFloat()

            var rowRotDeg = rotDeg
            var rowPx = clampedPx
            var rowPy = clampedPy
            var rowGlideX = baseSharedGlideX
            if (role == "back_hair") {
                val crownToMid = smoothstep(0.16f, 0.58f, v)
                rowRotDeg = rotDeg * (1f - 0.85f * smoothstep(0.18f, 0.72f, v))
                val backCrownPx = 0.0015f
                rowPx = backCrownPx * (1f - crownToMid) + clampedPx * crownToMid
                rowPy = 0.003f * (1f - crownToMid) + clampedPy * crownToMid
                // Crown stays 100% locked to skull; lower hanging back hair trails naturally behind shoulders
                rowGlideX = baseSharedGlideX * (1f - 0.55f * crownToMid)
            } else if (role == "front_hair" || role == "side_hair") {
                val crownBlend = smoothstep(0.14f, 0.48f, v)
                rowRotDeg = rotDeg * (1f - 0.65f * smoothstep(0.42f, 0.96f, v))
                rowPx = 0.0020f * (1f - crownBlend) + clampedPx * crownBlend
                rowPy = 0.003f * (1f - crownBlend) + clampedPy * crownBlend
            } else if (isDangling) {
                rowRotDeg = rotDeg * (1f - 0.58f * smoothstep(0.15f, 0.90f, v))
            }
            val rotRad = (rowRotDeg * PI / 180.0).toFloat()
            val cosR = cos(rotRad)
            val sinR = sin(rotRad)
            val rowShiftX = rowGlideX + effHx * rowPx * scaledW * range + extraX
            val rowShiftY = baseSharedGlideY + effHy * rowPy * scaledH * range +
                breath * layer.breath * 5.5f * phys.breathAmp * pxUnit +
                (if (isBg) 0f else bounceY) +
                extraY

            val chainSway = if (v < 0.5f) {
                sway1 * (1f - v * 2f) + sway2 * (v * 2f)
            } else {
                sway2 * (2f - v * 2f) + sway3 * (v * 2f - 1f)
            }

            val tipFactor = when {
                isEar -> {
                    val tip = max(0f, 1f - v * 1.15f)
                    tip * tip * (if (role == "ear_left") -1f else 1f)
                }
                role == "back_hair" -> smoothstep(0.24f, 1.0f, v).pow(1.45f)
                role == "front_hair" || role == "side_hair" -> smoothstep(0.38f, 1.0f, v).pow(1.4f)
                isDangling || role == "body_acc" -> smoothstep(0.16f, 1.0f, v)
                else -> 0f
            }

            for (c in 0..MESH_COLS) {
                val u = c / MESH_COLS.toFloat()

                var swayOffsetX = 0f
                var swayOffsetY = 0f
                if (tipFactor != 0f && layer.sway > 0.001f) {
                    val outerBoost = if (isHair) (0.55f + abs(u - 0.5f) * 1.25f) else 1.0f
                    val phase = t * 2.1f - v * 3.8f + u * 2.6f
                    val springWave = chainSway + sin(phase) * 0.28f
                    val amp = layer.sway * swayMult * tipFactor * outerBoost * pxUnit
                    swayOffsetX = springWave * amp * 10.5f
                    swayOffsetY = cos(phase * 0.92f) * amp * 2.0f
                }

                val normX = layer.x + u * layer.w
                val normY = layer.y + v * layer.h
                val domeX = if (useDome) computeFaceDomeX(normX, normY, rig, scaledW, effHx) else 0f
                val x = lx + u * lw + swayOffsetX + domeX
                var y = ly + v * lh + swayOffsetY

                if (isEyePart) {
                    val localEyeY = sharedEyeY + (normX - eyeMidX) * eyeTiltSlope * scaledH
                    if (isHappySmile && role == "eyewhite" && v > 0.65f) {
                        y -= ((v - 0.65f) / 0.35f) * lh * 0.08f
                    }
                    if (surpriseScaleY != 1.0f) {
                        y = localEyeY + (y - localEyeY) * surpriseScaleY
                    }
                    if (blinkSquash > 0.005f) {
                        val squash = if (role == "eyelash") {
                            max(0.28f, 1f - blinkSquash * 0.72f)
                        } else {
                            max(0.04f, 1f - blinkSquash * 0.96f)
                        }
                        y = localEyeY + (y - localEyeY) * squash
                    }
                }
                if (mouthStretch > 0.01f) {
                    val cy = ly + lh * 0.4f
                    y = cy + (y - cy) * (1f + mouthStretch * 0.75f)
                }

                val rx0 = (x - pivX) * headScale
                val ry0 = (y - pivY) * headScale

                meshVerts[idx++] = pivX + rx0 * cosR - ry0 * sinR + rowShiftX
                meshVerts[idx++] = pivY + rx0 * sinR + ry0 * cosR + rowShiftY
            }
        }

        val usePaint = paintOverride ?: bitmapPaint
        usePaint.alpha = if (forceFullAlpha) 255 else (alphaFrac * 255f).toInt().coerceIn(0, 255)
        canvas.drawBitmapMesh(
            layer.bitmap,
            MESH_COLS,
            MESH_ROWS,
            meshVerts,
            0,
            null,
            0,
            usePaint,
        )
        usePaint.alpha = 255
    }

    private fun drawStar4(canvas: Canvas, cx: Float, cy: Float, rOuter: Float, rInner: Float, color: Int) {
        path.reset()
        for (i in 0 until 8) {
            val r = if (i % 2 == 0) rOuter else rInner
            val a = i * (PI / 4.0)
            val x = cx + (cos(a) * r).toFloat()
            val y = cy + (sin(a) * r).toFloat()
            if (i == 0) path.moveTo(x, y) else path.lineTo(x, y)
        }
        path.close()
        paint.color = color
        canvas.drawPath(path, paint)
    }

    private fun getOrCreateBlushShader(blushColor: Int): RadialGradient {
        val existing = blushShader
        if (existing != null && cachedBlushColor == blushColor) {
            return existing
        }
        val r = Color.red(blushColor)
        val g = Color.green(blushColor)
        val b = Color.blue(blushColor)
        val created = RadialGradient(
            0f, 0f, 1f,
            Color.argb(255, r, g, b),
            Color.argb(0, r, g, b),
            Shader.TileMode.CLAMP,
        )
        cachedBlushColor = blushColor
        blushShader = created
        return created
    }

    private fun drawProceduralOverlays(
        canvas: Canvas,
        rig: LoadedRig,
        originX: Float,
        originY: Float,
        scaledW: Float,
        scaledH: Float,
        pxUnit: Float,
        t: Float,
        breath: Float,
        blink: Float,
        mouth: Float,
        bounceY: Float,
    ) {
        val phys = rig.physics
        val anc = rig.anchors
        val headRotDeg = headZ * 5.8f * phys.headRange
        val baseTiltRad = (phys.eyeTiltDeg * PI / 180.0).toFloat()
        val featureRotDeg = headRotDeg + phys.eyeTiltDeg
        val cosTilt = cos(baseTiltRad)
        val sinTilt = sin(baseTiltRad)
        val hasBaseTilt = abs(phys.eyeTiltDeg) > 0.25f

        if (blushAlpha > 0.05f && phys.overlayShyEyes) {
            val radius = max(10f, anc.faceW * scaledW * 0.20f)
            val centerAlpha = (blushAlpha * 0.56f * 255f).toInt().coerceIn(0, 255)
            val shader = getOrCreateBlushShader(phys.blushColor)
            blushPaint.shader = shader
            blushPaint.alpha = centerAlpha
            for (side in CHEEK_SIDES) {
                transformHeadPoint(
                    nx = phys.blushX + side * phys.blushSpread * cosTilt,
                    ny = phys.blushY + side * phys.blushSpread * sinTilt,
                    rig = rig, originX = originX, originY = originY,
                    scaledW = scaledW, scaledH = scaledH, pxUnit = pxUnit,
                    breath = breath, bounceY = bounceY, parallaxX = 0.006f, parallaxY = 0.004f,
                    role = "blush",
                )
                val bx = tmpPoint[0]
                val by = tmpPoint[1]
                blushMatrix.setScale(radius, radius)
                blushMatrix.postTranslate(bx, by)
                shader.setLocalMatrix(blushMatrix)
                canvas.drawCircle(bx, by, radius, blushPaint)

                if (emotion == AvatarEmotion.SHY) {
                    canvas.save()
                    canvas.translate(bx, by)
                    canvas.rotate(featureRotDeg)
                    strokePaint.color = Color.argb(165, 236, 72, 153)
                    strokePaint.strokeWidth = max(1.5f, radius * 0.07f)
                    for (k in SHY_HATCH_OFFSETS) {
                        canvas.drawLine(k * radius - radius * 0.08f, radius * 0.18f, k * radius + radius * 0.08f, -radius * 0.18f, strokePaint)
                    }
                    canvas.restore()
                }
            }
            blushPaint.shader = null
            blushPaint.alpha = 255
        }

        val eyeSpanPx = anc.eyeW * scaledW
        val eyeRadius = max(6.5f, eyeSpanPx * 0.132f)
        val eyeLineW = max(2.6f, eyeRadius * 0.21f)
        val eyeMidX = anc.eyeX + anc.eyeW * 0.5f
        val eyeBaseY = if (hasBaseTilt) anc.eyeCenterY else (anc.eyeY + anc.eyeH * 0.56f)
        val eyeHalfSpan = if (hasBaseTilt && phys.eyeSpread > 0.005f) phys.eyeSpread else (anc.eyeW * 0.285f)

        if (phys.overlayShyEyes && emotion == AvatarEmotion.SHY) {
            transformHeadPoint(
                eyeMidX - eyeHalfSpan * cosTilt, eyeBaseY - eyeHalfSpan * sinTilt, rig, originX, originY, scaledW, scaledH, pxUnit, breath, bounceY, 0.007f, 0.005f
            )
            val lx = tmpPoint[0]
            val ly = tmpPoint[1]
            transformHeadPoint(
                eyeMidX + eyeHalfSpan * cosTilt, eyeBaseY + eyeHalfSpan * sinTilt, rig, originX, originY, scaledW, scaledH, pxUnit, breath, bounceY, 0.007f, 0.005f
            )
            val rx = tmpPoint[0]
            val ry = tmpPoint[1]

            strokePaint.color = Color.rgb(77, 39, 56)
            strokePaint.strokeWidth = eyeLineW

            canvas.save()
            canvas.translate(lx, ly)
            canvas.rotate(featureRotDeg)
            path.reset()
            path.moveTo(-eyeRadius * 0.74f, -eyeRadius * 0.52f)
            path.lineTo(eyeRadius * 0.62f, 0f)
            path.lineTo(-eyeRadius * 0.74f, eyeRadius * 0.52f)
            canvas.drawPath(path, strokePaint)
            canvas.restore()

            canvas.save()
            canvas.translate(rx, ry)
            canvas.rotate(featureRotDeg)
            path.reset()
            path.moveTo(eyeRadius * 0.74f, -eyeRadius * 0.52f)
            path.lineTo(-eyeRadius * 0.62f, 0f)
            path.lineTo(eyeRadius * 0.74f, eyeRadius * 0.52f)
            canvas.drawPath(path, strokePaint)
            canvas.restore()
        } else if (emotion == AvatarEmotion.DIZZY) {
            // Spinning spiral eyes (@_@)
            val spiralMaxR = eyeRadius * 0.84f
            strokePaint.color = Color.rgb(77, 39, 56)
            strokePaint.strokeWidth = max(2.2f, eyeLineW * 0.82f)
            val spinRad = t * 7.5f

            for (idxEye in 0..1) {
                val side = CHEEK_SIDES[idxEye]
                transformHeadPoint(
                    eyeMidX + side * eyeHalfSpan * cosTilt,
                    eyeBaseY + side * eyeHalfSpan * sinTilt,
                    rig, originX, originY, scaledW, scaledH, pxUnit, breath, bounceY, 0.007f, 0.005f
                )
                val ex = tmpPoint[0]
                val ey = tmpPoint[1]
                val dir = if (idxEye == 0) 1f else -1f
                canvas.save()
                canvas.translate(ex, ey)
                canvas.rotate(featureRotDeg)
                path.reset()
                val steps = 38
                val maxTheta = (2.35 * 2.0 * PI).toFloat()
                for (s in 0..steps) {
                    val u = s / steps.toFloat()
                    val theta = u * maxTheta * dir + spinRad * dir
                    val rad = spiralMaxR * u
                    val sx = cos(theta) * rad
                    val sy = sin(theta) * rad
                    if (s == 0) path.moveTo(sx, sy) else path.lineTo(sx, sy)
                }
                canvas.drawPath(path, strokePaint)
                canvas.restore()
            }

            // Orbiting golden dizzy stars above forehead
            transformHeadPoint(
                anc.faceX + anc.faceW * 0.50f,
                anc.faceY + anc.faceH * 0.04f,
                rig, originX, originY, scaledW, scaledH, pxUnit, breath, bounceY, 0.008f, 0.006f
            )
            val haloCx = tmpPoint[0]
            val haloCy = tmpPoint[1]
            val orbitRx = max(26f, anc.faceW * scaledW * 0.52f)
            val orbitRy = orbitRx * 0.24f
            val isGemini = currentAvatarId.equals("gemini", ignoreCase = true)
            val starColor = if (isGemini) Color.argb(242, 233, 213, 255) else Color.argb(242, 253, 224, 155)
            for (k in 0 until 3) {
                val ang = t * 4.4f + k * ((2.0 * PI) / 3.0).toFloat()
                val sx = haloCx + cos(ang) * orbitRx
                val sy = haloCy + sin(ang) * orbitRy
                val depthScale = 0.78f + 0.30f * sin(ang)
                val sr = max(6f, eyeRadius * 0.56f * depthScale)
                drawStar4(canvas, sx, sy, sr, sr * 0.34f, starColor)
            }

            // Cute wavy flustered mouth
            if (mouth <= 0.06f) {
                transformHeadPoint(
                    nx = phys.mouthX, ny = phys.mouthY,
                    rig = rig, originX = originX, originY = originY,
                    scaledW = scaledW, scaledH = scaledH, pxUnit = pxUnit,
                    breath = breath, bounceY = bounceY, parallaxX = 0.007f, parallaxY = 0.005f,
                )
                val mx = tmpPoint[0]
                val my = tmpPoint[1]
                val mw = max(anc.mouthW * scaledW, anc.faceW * scaledW * 0.13f) * 0.44f
                val amp = mw * 0.26f
                canvas.save()
                canvas.translate(mx, my)
                canvas.rotate(featureRotDeg)
                strokePaint.color = Color.argb(215, 136, 66, 82)
                strokePaint.strokeWidth = max(2.0f, eyeLineW * 0.65f)
                path.reset()
                path.moveTo(-mw, 0f)
                path.quadTo(-mw * 0.5f, -amp, 0f, 0f)
                path.quadTo(mw * 0.5f, amp, mw, 0f)
                canvas.drawPath(path, strokePaint)
                canvas.restore()
            }
        } else if (isPurring && phys.overlayShyEyes && !rig.hasCustomHappyEyes) {
            // Blissful closed happy arches (◠ ◠) fallback for custom characters without painted happy_eyes.png
            val purrBaseY = if (hasBaseTilt) (anc.eyeCenterY + 0.004f) else (anc.eyeY + anc.eyeH * 0.62f)
            strokePaint.color = Color.rgb(77, 39, 56)
            strokePaint.strokeWidth = eyeLineW
            for (side in CHEEK_SIDES) {
                transformHeadPoint(
                    eyeMidX + side * eyeHalfSpan * cosTilt, purrBaseY + side * eyeHalfSpan * sinTilt, rig, originX, originY, scaledW, scaledH, pxUnit, breath, bounceY, 0.007f, 0.005f
                )
                canvas.save()
                canvas.translate(tmpPoint[0], tmpPoint[1])
                canvas.rotate(featureRotDeg)
                path.reset()
                path.moveTo(-eyeRadius * 0.78f, eyeRadius * 0.14f)
                path.quadTo(0f, -eyeRadius * 0.56f, eyeRadius * 0.78f, eyeRadius * 0.14f)
                canvas.drawPath(path, strokePaint)
                canvas.restore()
            }
        } else if (emotion == AvatarEmotion.HAPPY) {
            transformHeadPoint(
                anc.faceX + anc.faceW * 1.12f, anc.faceY + anc.faceH * 0.14f,
                rig, originX, originY, scaledW, scaledH, pxUnit, breath, bounceY, 0.008f, 0.005f
            )
            textPaint.color = Color.argb(225, 244, 114, 182)
            textPaint.textSize = max(16f, eyeRadius * 1.15f)
            canvas.drawText("♪", tmpPoint[0], tmpPoint[1] + sin(t * 3.8f) * 5f * pxUnit, textPaint)
        } else if (emotion == AvatarEmotion.EXCITED && blink < 0.4f) {
            val effHx = tanh((headX * 0.85f).toDouble()).toFloat()
            val effHy = tanh((headY * 0.85f).toDouble()).toFloat()
            val ewLayer = rig.eyewhiteLayer
            val eyeW = if (ewLayer != null && ewLayer.w > 0.01f) ewLayer.w else anc.eyeW
            val eyeH = if (ewLayer != null && ewLayer.h > 0.005f) ewLayer.h else anc.eyeH
            val maxGazeX = min(0.0052f, eyeW * 0.042f)
            val maxGazeUp = min(0.0040f, eyeH * 0.11f)
            val maxGazeDown = min(0.0028f, eyeH * 0.075f)
            val gazeDx = (effHx * 0.0048f * phys.headRange).coerceIn(-maxGazeX, maxGazeX)
            val gazeDy = (effHy * 0.0036f * phys.headRange).coerceIn(-maxGazeUp, maxGazeDown)
            val pulse = 0.88f + 0.22f * sin(t * 9.0f)
            val starR = max(5f, eyeRadius * 0.52f * pulse)
            val irisMidX = anc.irisX + anc.irisW * 0.5f
            val irisMidY = anc.irisY + anc.irisH * 0.50f
            val irisHalfSpan = if (hasBaseTilt && phys.eyeSpread > 0.005f) phys.eyeSpread else (anc.irisW * 0.355f)
            for (side in CHEEK_SIDES) {
                transformHeadPoint(
                    irisMidX + side * irisHalfSpan * cosTilt + gazeDx,
                    irisMidY + side * irisHalfSpan * sinTilt + gazeDy,
                    rig, originX, originY, scaledW, scaledH, pxUnit, breath, bounceY, 0.007f, 0.005f
                )
                drawStar4(canvas, tmpPoint[0], tmpPoint[1], starR, starR * 0.30f, Color.argb(242, 255, 251, 214))
            }
        } else if (emotion == AvatarEmotion.THINKING) {
            transformHeadPoint(
                anc.faceX + anc.faceW * 1.05f, anc.faceY + anc.faceH * 0.06f,
                rig, originX, originY, scaledW, scaledH, pxUnit, breath, bounceY, 0.007f, 0.005f
            )
            val tx = tmpPoint[0]
            val ty = tmpPoint[1]
            paint.color = Color.argb(230, 196, 181, 253)
            for (i in 0 until 3) {
                val dy = sin(t * 4.5f - i * 0.8f) * 3f * pxUnit
                canvas.drawCircle(tx + i * 10f * pxUnit, ty + dy, 3.2f * pxUnit, paint)
            }
        }

        if (phys.overlayMouth && mouth > 0.06f) {
            transformHeadPoint(
                nx = phys.mouthX, ny = phys.mouthY,
                rig = rig, originX = originX, originY = originY,
                scaledW = scaledW, scaledH = scaledH, pxUnit = pxUnit,
                breath = breath, bounceY = bounceY, parallaxX = 0.007f, parallaxY = 0.005f,
            )
            val mx = tmpPoint[0]
            val my = tmpPoint[1]
            val baseMouthW = max(anc.mouthW * scaledW, anc.faceW * scaledW * 0.13f)
            val isO = emotion == AvatarEmotion.SURPRISED

            canvas.save()
            canvas.translate(mx, my)
            canvas.rotate(featureRotDeg)

            if (isO) {
                val mw = baseMouthW * 0.24f * phys.oMouthScale
                val mh = baseMouthW * 0.30f * phys.oMouthScale
                val oy = baseMouthW * phys.oMouthOffsetY
                paint.color = Color.argb(225, 196, 86, 110)
                rect.set(-mw, oy - mh, mw, oy + mh)
                canvas.drawOval(rect, paint)
                strokePaint.color = Color.argb(165, 115, 58, 70)
                strokePaint.strokeWidth = max(1.0f, baseMouthW * 0.036f)
                canvas.drawOval(rect, strokePaint)
            } else {
                val mw = baseMouthW * (0.32f + mouth * 0.15f)
                val topY = -baseMouthW * (0.04f + mouth * 0.03f)
                val topCtrlY = topY + baseMouthW * 0.055f
                val botY = topY + baseMouthW * (0.14f + mouth * 0.38f)

                path.reset()
                path.moveTo(-mw, topY)
                path.quadTo(0f, topCtrlY, mw, topY)
                path.cubicTo(mw * 0.88f, botY, -mw * 0.88f, botY, -mw, topY)
                path.close()

                canvas.save()
                canvas.clipPath(path)
                paint.color = Color.argb(225, 198, 88, 112)
                canvas.drawRect(-mw * 1.2f, topY - 3f, mw * 1.2f, botY + 3f, paint)

                paint.color = Color.argb(225, 250, 164, 188)
                val tw = mw * 0.72f
                val th = (botY - topY) * 0.50f
                val tcy = botY + (botY - topY) * 0.06f
                rect.set(-tw, tcy - th, tw, tcy + th)
                canvas.drawOval(rect, paint)

                if (mouth > 0.48f) {
                    paint.color = Color.argb(210, 255, 250, 252)
                    canvas.drawRect(-mw * 0.75f, topY - 1f, mw * 0.75f, topY + (botY - topY) * 0.16f, paint)
                }
                canvas.restore()

                strokePaint.color = Color.argb(175, 116, 58, 70)
                strokePaint.strokeWidth = max(1.0f, baseMouthW * 0.036f)
                path.reset()
                path.moveTo(-mw * 1.03f, topY - 0.3f)
                path.quadTo(0f, topCtrlY, mw * 1.03f, topY - 0.3f)
                canvas.drawPath(path, strokePaint)
            }
            canvas.restore()
        }

        for (pt in particles) {
            val alpha = ((1f - pt.life / pt.maxLife).coerceIn(0f, 1f) * 255f).toInt()
            textPaint.color = Color.argb(
                alpha,
                Color.red(phys.blushColor),
                Color.green(phys.blushColor),
                Color.blue(phys.blushColor),
            )
            textPaint.textSize = pt.size * pxUnit * 1.45f
            canvas.drawText(pt.glyph, pt.x, pt.y, textPaint)
        }
    }
}
