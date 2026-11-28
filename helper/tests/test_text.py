import pytest

from jarvis_voice_helper.text import speakable


@pytest.mark.parametrize("text", ["", "  ", "—", "…", "**", "•", "🙂", "\u200b", "\u0301"])
def test_text_with_no_letter_or_digit_is_not_speakable(text):
    assert not speakable(text)


@pytest.mark.parametrize("text", ["Hello.", "1.", "ok", "नमस्ते", "3.5 cm", "— a —"])
def test_text_with_a_letter_or_digit_is_speakable(text):
    assert speakable(text)
