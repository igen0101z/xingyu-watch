package com.watchbot.wear.ui

import org.junit.Assert.assertEquals
import org.junit.Test

/** What she says and what the watch says are two things (A-M18). */
class ScreenTextTest {
    private val words = ScreenText()
    private fun ScreenText.at(now: Long) = apply { removeOld(now) }

    @Test
    fun aMessageDoesNotTakeThePlaceOfWhatSheSays() {
        words.say("十點有一場會議。")
        words.show("已同步千問立繪", 2400L, now = 1000L)
        assertEquals("已同步千問立繪", words.at(3399L).message)
        assertEquals("十點有一場會議。", words.subtitle)
        assertEquals("", words.at(3400L).message)
        assertEquals("十點有一場會議。", words.subtitle) // she is still speaking
    }

    /** The answer is written while the message is there: before, the next part was put behind the message. */
    @Test
    fun theNextPartOfAnAnswerIsNotAddedToAMessage() {
        words.write("明天", append = false, final = false, now = 0L)
        words.show("無法連線到語音服務", 4500L, now = 100L)
        words.write("會下雨。", append = true, final = false, now = 200L)
        assertEquals("明天會下雨。", words.subtitle)
        assertEquals("無法連線到語音服務", words.message)
    }

    @Test
    fun aMessageStaysForItsTimeWhateverSheSays() {
        words.show("對話模型連線中斷", 4500L, now = 0L)
        words.say("第一句。")
        words.say("第二句。")
        words.fadeSubtitle(800L, now = 1000L)
        assertEquals("對話模型連線中斷", words.at(4499L).message)
        assertEquals("", words.subtitle)
        assertEquals("", words.at(4500L).message)
    }

    /** The hand goes down right after the question: before, the reason had gone again when it came up. */
    @Test
    fun aMessageWaitsUntilSomebodyCanSeeIt() {
        words.screenOff(1000L)
        words.show("無法辨識語音內容，請再說一次", 4500L, now = 3000L, waits = true)
        words.screenOn(20_000L)
        assertEquals("無法辨識語音內容，請再說一次", words.at(24_499L).message)
        assertEquals("", words.at(24_500L).message)

        words.show("對話模型連線中斷", 4500L, now = 30_000L, waits = true) // seen for a second, then the hand goes down
        words.screenOff(31_000L)
        words.screenOn(40_000L)
        assertEquals("對話模型連線中斷", words.at(43_499L).message)
        assertEquals("", words.at(43_500L).message)

        words.screenOff(50_000L)
        words.show("對話模型連線中斷", 4500L, now = 51_000L, waits = true)
        words.screenOn(200_000L) // that was long ago
        assertEquals("", words.at(200_000L).message)
    }

    /** The question whether it may listen covers the screen, too: after "Allow" it would still ask for that. */
    @Test
    fun aHintDoesNotWait() {
        words.show("請允許麥克風權限", 3000L, now = 1000L)
        words.screenOff(1200L)
        words.screenOn(7000L)
        assertEquals("", words.at(7000L).message)
    }

    @Test
    fun aNewTurnBeginsWithNeither() {
        words.say("一句話。")
        words.show("無法辨識語音內容，請再說一次", 4500L, now = 0L)
        words.clear()
        assertEquals("", words.message + words.subtitle)
    }

    @Test
    fun theNextSentenceIsNotTakenAwayWhenTheOneBeforeItWouldHaveGone() {
        words.say("第一句。")
        words.fadeSubtitle(800L, now = 0L)
        words.say("第二句。")
        assertEquals("第二句。", words.at(1_000_000L).subtitle)
        words.write("好。", append = false, final = true, now = 0L)
        words.write("明天", append = false, final = false, now = 300L)
        assertEquals("明天", words.at(1_000_000L).subtitle)
    }

    @Test
    fun theLastSentenceStaysALittleLonger() {
        words.write("好。", append = false, final = true, now = 0L)
        words.fadeSubtitle(800L, now = 100L) // does not make it shorter
        assertEquals("好。", words.at(4499L).subtitle)
        assertEquals("", words.at(4500L).subtitle)
        words.fadeSubtitle(3200L, now = 5000L) // nothing is there, and nothing comes back
        assertEquals("", words.at(5000L).subtitle)
    }

    @Test
    fun ofALongAnswerOnlyTheSentenceThatIsBeingWrittenIsShown() {
        val first = "早上十點有一場會議，記得先把資料準備好，再確認一次投影片。"
        words.write(first, append = false, final = false, now = 0L)
        assertEquals(first, words.subtitle)
        words.write("下午是空的。", append = true, final = false, now = 0L)
        assertEquals("下午是空的。", words.subtitle)
    }
}
