"""What is worth sending to the voice."""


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
