"""E-17: in Japanese mode, short sentences in kanji alone (了解！, 大丈夫？) were read in Chinese."""
from __future__ import annotations

import pytest

from app.main import create_app
from app.spoken import is_chinese

JAPANESE = """了解！ 大丈夫？ 勿論！ 完璧！ 最高！ 残念… 乾杯！ 承知。 我慢。 無我夢中！ 帰還！ 還元 一生懸命！ 全力応援！ 本日晴天
今日最高気温25度。 明日、雨。 駄目！ 是非！ 目的地到着！ 天気予報 絶対無理！ 正解！ 不思議… 了解〜！ 給料日！ 没収！ 自我 準備完了！
電池残量82%。 午後3時。 心拍数78。 愛情 恋人 感謝！ 素敵！ 太田了解。 写真可 真正""".split()
CHINESE = """你好！ 早安！ 晚安。 好的。 好的，我知道了。 是的！ 謝謝！ 谢谢！ 沒問題！ 没问题！ 沒關係。 對不起。 再見！ 明天見。 太好了！
可以。 知道了。 加油！ 不客氣。 今天天氣很好。 今天天气很好，我们出去走走吧。 我是千問。 我在。 辛苦了，早點休息。 不好意思！ 太棒了！ 真可愛！ 真的嗎？ 为什么？
主人辛苦了，記得多喝水，早點休息喔。 一起去散步，順便買杯咖啡，回家再繼續工作""".split()


@pytest.mark.parametrize("text", JAPANESE)
def test_kanji_alone_is_japanese_in_japanese_mode(text: str) -> None:
    assert not is_chinese(text)


@pytest.mark.parametrize("text", CHINESE)
def test_chinese_from_a_careless_model_is_still_noticed(text: str) -> None:
    assert is_chinese(text)


def test_what_is_sent_to_the_voice_service() -> None:
    app = create_app()
    voice, profile = app.state.voice_service, app.state.profile_mgr.active_profile
    sent = lambda text, lang: voice._build_synthesis_context(text, profile=profile, language_override=lang)

    kanji = sent("勿論！", "ja")
    assert (kanji.speaks, kanji.language, kanji.tts_text) == ("ja", "Japanese", "勿論！")  # was Chinese, sent as 勿论
    slip = sent("好的，我知道了。", "ja")
    assert (slip.speaks, slip.language) == ("zh", "Chinese")
    assert sent("今日も頑張りましょう！", "ja").language == "Japanese"
    # Chinese mode is unchanged
    chinese = sent("了解！", "zh")
    assert (chinese.speaks, chinese.language) == ("zh", "Chinese")
