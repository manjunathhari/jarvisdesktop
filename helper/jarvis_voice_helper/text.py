"""What is worth sending to the voice."""

import re


def speakable(text: str) -> bool:
    """True when the text has at least one letter or digit in any script.

    Text without one (a dash, an ellipsis, a bullet, an emoji, a zero-width space, a lone
    combining mark) has nothing to say: Kokoro either makes no phonemes of it and Pipecat then
    waits for sound that never comes, or speaks a symbol's name. A combining mark alone is not a
    letter. Per-character `str.isalnum()` here and `char::is_alphanumeric()` in
    crates/jarvis-helper/src/link.rs (`speakable`) agree except for lone Indic vowel
    signs and circled letters, where Rust may send and Python drops (both harmless); keep the
    two in step.
    """
    return any(ch.isalnum() for ch in text)


CLAUSE_MARKS = ",;:\u2014\u2013"  # comma, semicolon, colon, em dash, en dash
SENTENCE_MARKS = ".!?"
CLOSERS = "\"'\u201d\u2019)]\u00bb"  # closing quotes and brackets
OPENERS = "(['\"\u201c\u2018"
MIN_FIRST_WORDS = 3
MIN_REST_WORDS = 2  # no one-word tail: a lone word after the cut would sound stranded
# Playing the first part must cover making the rest (the voice makes the second piece while the
# first one plays), so the rest of the first sentence may be at most this many times as long.
MAX_REST_RATIO = 4


def _ends_sentence(word: str) -> bool:
    """True when this whitespace-separated word ends a sentence.

    A full stop after a one- or two-letter abbreviation (`Dr.`, `Mr.`, `St.`, `e.g.`) does not.
    A full stop inside a number (`3.5`) is never at the end of a word, so it never counts.
    """
    core = word.rstrip(CLOSERS)
    if not core or core[-1] not in SENTENCE_MARKS:
        return False
    if core.endswith("."):
        letters = core.rstrip(".").lstrip(OPENERS).replace(".", "")
        if letters.isalpha() and len(letters) <= 2:
            return False
    return True


def split_first_chunk(text: str, max_words: int) -> tuple[str, str]:
    """Split the start of a reply so the voice can begin on a short first piece.

    Returns `(first, rest)`; `rest` is empty when there is no split. Kokoro makes a whole piece
    before any sound plays, so a long first sentence delays the first sound. If the first
    sentence has more than `max_words` words, cut after a clause mark (`,` `;` `:` em dash,
    en dash) that ends one of its first `max_words` words. A mark qualifies when the first part
    has at least 3 words, the rest of that sentence has at least 2 words and at most
    MAX_REST_RATIO times as many words as the first part. The last qualifying mark is used; none
    qualifying means no split. Text after the first sentence goes with `rest` and does not count.
    Words are whitespace-separated, so a mark inside `1,200` or `10:30`, or one with no space
    after it, is not a clause mark. Leading whitespace is ignored; on a split both parts are
    trimmed and `first + " " + rest` is the text with only that one join changed. With no
    split the text comes back as it was. `max_words` of 0 or less is off.
    """
    if max_words <= 0:
        return text, ""
    words = list(re.finditer(r"\S+", text))
    sentence_words = len(words)
    for index, word in enumerate(words):
        if _ends_sentence(word.group()):
            sentence_words = index + 1
            break
    if sentence_words <= max_words:
        return text, ""
    for index in range(max_words - 1, MIN_FIRST_WORDS - 2, -1):
        first_words = index + 1
        rest_words = sentence_words - first_words
        if (
            words[index].group().rstrip(CLOSERS).endswith(tuple(CLAUSE_MARKS))
            and rest_words >= MIN_REST_WORDS
            and rest_words <= MAX_REST_RATIO * first_words
        ):
            end = words[index].end()
            return text[:end].strip(), text[end:].strip()
    return text, ""
