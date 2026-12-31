package com.watchbot.wear.avatar

enum class AvatarEmotion {
    NEUTRAL,
    HAPPY,
    SHY,
    EXCITED,
    THINKING,
    SURPRISED,
    DIZZY;

    companion object {
        fun fromString(raw: String?): AvatarEmotion = when (raw?.lowercase()?.trim()) {
            "happy" -> HAPPY
            "shy" -> SHY
            "excited" -> EXCITED
            "thinking" -> THINKING
            "surprised" -> SURPRISED
            "dizzy" -> DIZZY
            else -> NEUTRAL
        }
    }
}

enum class BotStatus {
    OFFLINE,
    IDLE,
    LISTENING,
    THINKING,
    SPEAKING
}

interface WatchAvatarController {
    fun setAvatarTheme(avatarId: String)
    fun setThemeColor(themeColorHex: String?) {}
    fun setEmotion(emotion: AvatarEmotion, holdMs: Long = 0L)
    fun scheduleEmotionRevert(delayMs: Long) {}
    fun setBotStatus(status: BotStatus)
    fun setLipSync(level: Float)
    fun setLookTarget(normX: Float, normY: Float)
    fun triggerPet(normX: Float, normY: Float)
    fun setPurring(active: Boolean) {}
    fun triggerDizzy(durationMs: Long = 3200L) {}
    fun resetToNeutral() {}
    fun setRenderingActive(active: Boolean)
}
