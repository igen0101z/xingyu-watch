package com.watchbot.wear.avatar

import android.content.Context
import android.view.View
import android.widget.FrameLayout

/**
 * Seamlessly manages both the custom 2.5D Layered Mesh renderer and the built-in procedural
 * mascot renderer on Galaxy Watch 8:
 * - If the active character (e.g. 千問 or 哈基米) has a synced/bundled 2.5D rig, displays
 *   [LayeredMeshAvatarView] at 60 FPS and pauses the procedural view to save battery.
 * - Otherwise automatically falls back to [ProceduralAnimeAvatarView] with zero flicker.
 */
class HybridAvatarHost(
    private val context: Context,
    container: FrameLayout,
    avatarId: String,
) : WatchAvatarController {

    private val proceduralView = ProceduralAnimeAvatarView(context)
    private val meshView = LayeredMeshAvatarView(context)

    private var currentAvatarId: String = RigSyncManager.safeAvatarId(avatarId)
    private var currentThemeColorHex: String? = null
    private var usingMesh: Boolean = false
    private var renderingActive: Boolean = false
    private var lastBotStatus: BotStatus = BotStatus.OFFLINE
    private var lastEmotion: AvatarEmotion = AvatarEmotion.NEUTRAL

    init {
        val params = FrameLayout.LayoutParams(
            FrameLayout.LayoutParams.MATCH_PARENT,
            FrameLayout.LayoutParams.MATCH_PARENT,
        )
        container.addView(proceduralView, params)
        container.addView(meshView, params)
        refreshActiveRenderer(forceReloadMesh = true)
    }

    private val activeController: WatchAvatarController
        get() = if (usingMesh) meshView else proceduralView

    fun isUsingMeshRig(): Boolean = usingMesh

    fun onRigSynced(avatarId: String) {
        val safeTarget = RigSyncManager.safeAvatarId(avatarId)
        val safeCurrent = RigSyncManager.safeAvatarId(currentAvatarId)
        if (safeTarget == safeCurrent) {
            refreshActiveRenderer(forceReloadMesh = true)
        }
    }

    fun release() {
        proceduralView.setRenderingActive(false)
        meshView.release()
    }

    private fun applyActiveRenderer(useMesh: Boolean) {
        usingMesh = useMesh
        // Never replay a stale cached emotion with infinite holdMs=0 when reloading/syncing a rig
        lastEmotion = AvatarEmotion.NEUTRAL
        if (usingMesh) {
            proceduralView.setRenderingActive(false)
            proceduralView.visibility = View.GONE
            meshView.visibility = View.VISIBLE
            meshView.setThemeColor(currentThemeColorHex)
            meshView.setBotStatus(lastBotStatus)
            meshView.setEmotion(AvatarEmotion.NEUTRAL, 0L)
            meshView.setRenderingActive(renderingActive)
        } else {
            meshView.setRenderingActive(false)
            meshView.visibility = View.GONE
            proceduralView.visibility = View.VISIBLE
            proceduralView.setAvatarTheme(currentAvatarId)
            proceduralView.setBotStatus(lastBotStatus)
            proceduralView.setEmotion(AvatarEmotion.NEUTRAL, 0L)
            proceduralView.setRenderingActive(renderingActive)
        }
    }

    private fun refreshActiveRenderer(forceReloadMesh: Boolean) {
        val safeId = RigSyncManager.safeAvatarId(currentAvatarId)
        if (!RigSyncManager.hasAnyRig(context, safeId)) {
            meshView.unloadRig()
            applyActiveRenderer(useMesh = false)
            return
        }
        // Keep the currently visible mesh alive while decoding the next character off the main thread.
        // On cold start when a rig exists, show meshView's dark theme backdrop (NOT proceduralView) so
        // the user never sees a different procedural character flash before the rig appears; only fall
        // back to proceduralView if background decoding fails.
        if (!meshView.hasLoadedRig()) {
            usingMesh = true
            proceduralView.setRenderingActive(false)
            proceduralView.visibility = View.GONE
            meshView.visibility = View.VISIBLE
            meshView.setThemeColor(currentThemeColorHex)
            meshView.setBotStatus(lastBotStatus)
            meshView.invalidate()
        }
        meshView.loadRigForAsync(safeId, forceReload = forceReloadMesh) { loaded ->
            if (RigSyncManager.safeAvatarId(currentAvatarId) != safeId) return@loadRigForAsync
            applyActiveRenderer(useMesh = loaded)
        }
    }

    override fun setAvatarTheme(avatarId: String) {
        val normalized = RigSyncManager.safeAvatarId(avatarId)
        val switched = normalized != currentAvatarId
        currentAvatarId = normalized
        if (switched) {
            lastEmotion = AvatarEmotion.NEUTRAL
        }
        proceduralView.setAvatarTheme(normalized)
        refreshActiveRenderer(forceReloadMesh = false)
        if (switched) {
            meshView.setEmotion(AvatarEmotion.NEUTRAL, 0L)
            proceduralView.setEmotion(AvatarEmotion.NEUTRAL, 0L)
        }
    }

    override fun setThemeColor(themeColorHex: String?) {
        currentThemeColorHex = themeColorHex
        meshView.setThemeColor(themeColorHex)
    }

    override fun setEmotion(emotion: AvatarEmotion, holdMs: Long) {
        lastEmotion = emotion
        activeController.setEmotion(emotion, holdMs)
    }

    override fun scheduleEmotionRevert(delayMs: Long) {
        activeController.scheduleEmotionRevert(delayMs)
    }

    override fun setBotStatus(status: BotStatus) {
        lastBotStatus = status
        activeController.setBotStatus(status)
    }

    override fun setLipSync(level: Float) {
        activeController.setLipSync(level)
    }

    override fun setLookTarget(normX: Float, normY: Float) {
        activeController.setLookTarget(normX, normY)
    }

    override fun triggerPet(normX: Float, normY: Float) {
        activeController.triggerPet(normX, normY)
    }

    override fun setPurring(active: Boolean) {
        activeController.setPurring(active)
    }

    override fun triggerDizzy(durationMs: Long) {
        lastEmotion = AvatarEmotion.DIZZY
        activeController.triggerDizzy(durationMs)
    }

    override fun resetToNeutral() {
        lastEmotion = AvatarEmotion.NEUTRAL
        meshView.resetToNeutral()
        proceduralView.resetToNeutral()
    }

    override fun setRenderingActive(active: Boolean) {
        renderingActive = active
        if (usingMesh) {
            proceduralView.setRenderingActive(false)
            meshView.setRenderingActive(active)
        } else {
            meshView.setRenderingActive(false)
            proceduralView.setRenderingActive(active)
        }
    }
}
