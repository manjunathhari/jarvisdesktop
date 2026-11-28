import pytest

from jarvis_voice_helper.text import speakable, split_first_chunk


@pytest.mark.parametrize("text", ["", "  ", "—", "…", "**", "•", "🙂", "\u200b", "\u0301"])
def test_text_with_no_letter_or_digit_is_not_speakable(text):
    assert not speakable(text)


@pytest.mark.parametrize("text", ["Hello.", "1.", "ok", "नमस्ते", "3.5 cm", "— a —"])
def test_text_with_a_letter_or_digit_is_speakable(text):
    assert speakable(text)


KEEPER = "The old keeper, a patient man called Odo, climbed the long stairs every evening to light the lamp."  # noqa: E501


@pytest.mark.parametrize(
    "text, expected",
    [
        (
            "Right, the lighthouse keeper called Odo climbed the stairs every evening to light the lamp.",  # noqa: E501
            None,  # the only mark would leave a first part of one word
        ),
        (
            KEEPER,
            (
                "The old keeper, a patient man called Odo,",
                "climbed the long stairs every evening to light the lamp.",
            ),
        ),
        (
            "Dr. Rao, who built the clock over many long winters in the hills, wound it by hand each morning.",  # noqa: E501
            None,  # "Dr." does not end the sentence; "Dr. Rao," is two words; the next mark is word 13  # noqa: E501
        ),
        (
            "It weighs 1,200 grams, which is more than anyone expected of a clock this small and old.",  # noqa: E501
            (
                "It weighs 1,200 grams,",
                "which is more than anyone expected of a clock this small and old.",
            ),
        ),
        ("The lamp is lit by hand, every night.", None),  # 8 words
        ("The lamp is lit. The stairs are long, steep and cold, and he knows them all.", None),
    ],
)
def test_split_first_chunk_brief_cases(text, expected):
    assert split_first_chunk(text, 12) == (expected or (text, ""))


def test_split_first_chunk_off_with_zero_max_words():
    assert split_first_chunk(KEEPER, 0) == (KEEPER, "")


def test_no_clause_mark_in_a_long_sentence_is_no_split():
    text = "The lighthouse keeper called Odo climbed the long stairs every single evening to light the lamp."  # noqa: E501
    assert split_first_chunk(text, 12) == (text, "")


def test_a_decimal_comma_followed_by_a_space_is_a_clause_mark_but_a_number_is_not():
    # "3.5 cm," is a clause mark (followed by a space); "3,5" inside a number is not.
    text = (
        "The stone was 3.5 cm, give or take, across and weighed 3,5 kilos on the old brass scale."
    )
    assert split_first_chunk(text, 12) == (
        "The stone was 3.5 cm, give or take,",
        "across and weighed 3,5 kilos on the old brass scale.",
    )


def test_a_time_with_a_colon_is_not_a_clause_mark():
    text = "He climbed at 10:30 every evening without fail to light the lamp in the tower."
    assert split_first_chunk(text, 12) == (text, "")


def test_a_question_ends_the_first_sentence():
    text = (
        "Did the keeper, who was old, climb? He did, every night, rain or shine, for forty years."
    )
    assert split_first_chunk(text, 12) == (text, "")  # 6 words before "?", so nothing to split


def test_a_long_question_is_split_at_its_last_mark_within_the_limit():
    text = (
        "Did the old keeper, who had a bad knee, really climb all those stairs every single night?"
    )
    assert split_first_chunk(text, 12) == (
        "Did the old keeper, who had a bad knee,",
        "really climb all those stairs every single night?",
    )


def test_an_exclamation_after_two_words_ends_the_first_sentence():
    text = (
        "Look out! The old keeper, a patient man called Odo, climbed the long stairs to the lamp."
    )
    assert split_first_chunk(text, 12) == (text, "")


def test_a_quotation_keeps_its_closing_quote_with_the_first_part():
    text = '"Well, the stairs are long, steep and cold," said the keeper to nobody in particular.'
    assert split_first_chunk(text, 12) == (
        '"Well, the stairs are long, steep and cold,"',
        "said the keeper to nobody in particular.",
    )


def test_a_dash_joined_without_spaces_is_not_a_clause_mark():
    text = "The keeper—a patient man called Odo—climbed the long stairs every evening to light it."
    assert split_first_chunk(text, 12) == (text, "")


def test_a_spaced_dash_is_a_clause_mark():
    text = "The old keeper — a patient man called Odo — climbed the long stairs every evening."
    assert split_first_chunk(text, 12) == (
        "The old keeper — a patient man called Odo —",
        "climbed the long stairs every evening.",
    )


def test_a_newline_between_words_is_whitespace_and_the_parts_are_trimmed():
    text = "  The old keeper,\na patient man called Odo,\nclimbed the long stairs every evening to light.  "  # noqa: E501
    first, rest = split_first_chunk(text, 12)
    assert first == "The old keeper,\na patient man called Odo,"
    assert rest == "climbed the long stairs every evening to light."


def test_joining_the_parts_with_one_space_gives_back_the_text():
    text = "The old keeper,  a patient   man called Odo, climbed the long stairs every  evening to light the lamp."  # noqa: E501
    first, rest = split_first_chunk(text, 12)
    assert rest and f"{first} {rest}" == text


def test_a_smaller_limit_moves_the_cut_earlier_or_stops_it_when_the_rest_is_too_long():
    assert split_first_chunk(KEEPER, 8) == (
        "The old keeper, a patient man called Odo,",
        "climbed the long stairs every evening to light the lamp.",
    )
    # The only mark within 7 words is the one after word 3, leaving 15 words: more than 4 times 3.
    assert split_first_chunk(KEEPER, 7) == (KEEPER, "")


def test_one_early_mark_and_a_long_remainder_is_not_split():
    text = (
        "Odo the keeper, who had climbed those long stairs every single evening for forty years "
        "without once missing a night, lit the lamp."
    )
    assert split_first_chunk(text, 12) == (text, "")  # 3 words, then 20: too long to cover


def test_a_one_word_tail_is_avoided():
    text = (
        "First, second, third, fourth, fifth, sixth, seventh, eighth, ninth, tenth, eleventh, "
        "twelfth, thirteenth."
    )
    assert split_first_chunk(text, 12) == (
        "First, second, third, fourth, fifth, sixth, seventh, eighth, ninth, tenth, eleventh,",
        "twelfth, thirteenth.",
    )


def test_the_last_mark_failing_only_the_two_word_rest_leaves_the_one_before_it():
    text = "The old keeper, a patient man called Odo, climbed stairs often and, lit."
    # the mark after word 12 leaves a one-word rest; the one after word 8 leaves five words
    assert split_first_chunk(text, 12) == (
        "The old keeper, a patient man called Odo,",
        "climbed stairs often and, lit.",
    )


def test_when_every_mark_fails_the_ratio_there_is_no_split():
    text = (
        "Odo, the keeper, who had climbed those long stairs every single evening for forty years "
        "without once missing a night, lit the lamp."
    )
    assert split_first_chunk(text, 12) == (text, "")  # "Odo," is one word; "keeper," 3 then 21


def test_only_the_first_sentence_counts_for_the_ratio():
    text = (
        "The old keeper, a patient man called Odo, climbed the stairs again and rested. "
        + "Then he rested some more. " * 20
    ).strip()
    first, rest = split_first_chunk(text, 12)  # 8 words, then 6 in the sentence; 100 after it
    assert first == "The old keeper, a patient man called Odo,"
    assert rest.startswith("climbed the stairs again and rested. Then he rested some more.")
