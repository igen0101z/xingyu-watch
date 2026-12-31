package com.watchbot.wear.ui

import androidx.annotation.StringRes
import com.watchbot.wear.R

/** A language a character can speak: its name in itself for choosing, [called] in the language of the watch, [mark] after a name. */
data class SpokenLanguage(val id: String, val label: String, @StringRes val called: Int, val mark: String = "")

/** For every place where one is chosen or named. */
val SPOKEN_LANGUAGES: List<SpokenLanguage> = listOf(
    SpokenLanguage("zh", "中文", R.string.spoken_zh),
    SpokenLanguage("ja", "日本語", R.string.spoken_ja, "·JP"),
    SpokenLanguage("en", "English", R.string.spoken_en, "·EN"),
)

/** Chinese for one that this version does not know. */
fun spokenLanguage(id: String): SpokenLanguage = SPOKEN_LANGUAGES.firstOrNull { it.id == id } ?: SPOKEN_LANGUAGES.first()
