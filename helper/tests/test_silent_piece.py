"""Which pieces of reply text make the real voice produce no sound (needs the Kokoro files).

Run with the two files named in the environment, as CI does:
    JARVIS_KOKORO_MODEL=... JARVIS_KOKORO_VOICES=... uv run pytest -q -m needs_kokoro

Finding (Pipecat 1.17.0, kokoro-onnx, voice bm_george): the pieces with no sound are the ones
espeak turns into no phonemes (a bare bullet, hyphen or zero-width space). Kokoro raises "nothing
to synthesize", Pipecat then holds the context open for `stop_frame_timeout_s` (3 s) waiting for
audio, and every piece behind it waits too. Three such pieces in a row make Pipecat write the
service off, and it takes no more work. Dashes, ellipses, asterisks and emoji are not silent:
Kokoro speaks something for them, which a listener does not want either.
"""

import asyncio
import os
import time
from itertools import pairwise

import pytest
from pipecat.frames.frames import TTSSpeakFrame

from jarvis_voice_helper.pipeline import SAMPLE_RATE, PipecatSpeaker, null_output
from jarvis_voice_helper.protocol import Settings

MODEL = os.environ.get("JARVIS_KOKORO_MODEL")
VOICES = os.environ.get("JARVIS_KOKORO_VOICES")

pytestmark = [
    pytest.mark.needs_kokoro,
    pytest.mark.skipif(not (MODEL and VOICES), reason="JARVIS_KOKORO_MODEL/VOICES not set"),
]

WAIT_SECS = 5.0
PIECES = ["—", "…", "*", "**", "•", "🙂", "\u200b", "1.", "-", "Hello."]
NO_SOUND = {"•", "\u200b", "-"}  # no phonemes, so no audio
SOUND = {"1.", "Hello."}
# Speakable by the rule (a digit) yet silent: a circled digit gives no phonemes.
SILENT_BUT_SPEAKABLE = "①"


class Probe:
    """A real speaker (real voice, null output) that notes when `speaking on` arrives."""

    def __init__(self):
        self.on_times: list[float] = []
        self.speaker = PipecatSpeaker(self._on_speaking, sink_factory=null_output)

    def _on_speaking(self, on: bool, _turn: int) -> None:
        if on:
            self.on_times.append(time.monotonic())

    async def __aenter__(self):
        await self.speaker.start(Settings("bm_george", 1.0, MODEL, VOICES, None))
        return self

    async def __aexit__(self, *_exc):
        await self.speaker.close()

    async def send_raw(self, turn: int, text: str) -> None:
        """Hand the text to the voice as it is, without the `speakable` filter of `say`."""
        self.speaker._reporter.turn = turn
        self.speaker._watch.sent(text)
        await self.speaker._worker.queue_frame(TTSSpeakFrame(text))

    async def first_sound(self, begin: float, secs: float = WAIT_SECS) -> float | None:
        deadline = time.monotonic() + secs
        while not self.on_times and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        return self.on_times[0] - begin if self.on_times else None


async def test_which_pieces_make_no_sound():
    rows = {}
    for piece in PIECES:
        async with Probe() as probe:
            begin = time.monotonic()
            await probe.send_raw(1, piece)
            rows[piece] = await probe.first_sound(begin)
    for piece, secs in rows.items():
        print(f"{piece!r:12} {'no sound' if secs is None else f'sound after {secs:.2f} s'}")
    assert {p for p, secs in rows.items() if secs is None} == NO_SOUND
    assert all(rows[p] is not None for p in SOUND)


async def test_a_silent_piece_holds_up_the_next_one_as_the_logs_showed():
    async with Probe() as probe:
        begin = time.monotonic()
        await probe.send_raw(1, "-")
        await probe.send_raw(1, "Hello.")
        waited = await probe.first_sound(begin, 10.0)
    print(f"'-' then 'Hello.': sound after {waited:.2f} s")
    assert (
        waited is not None and 2.5 < waited < 8.0
    )  # 3 s is Pipecat's hold for a silent context; 8 s allows a slow runner


@pytest.mark.parametrize("piece", ["—", "…", "*", "**", "•", "🙂", "\u200b", "-"])
async def test_say_drops_a_piece_with_nothing_to_say_so_the_next_one_is_not_held_up(piece):
    async with Probe() as probe:
        begin = time.monotonic()
        await probe.speaker.say(1, piece)
        await probe.speaker.say(1, "Hello.")
        waited = await probe.first_sound(begin, 3.5)
    assert (
        waited is not None and waited < 2.9
    )  # broken is 3 s hold plus synthesis; fixed is synthesis only


async def test_three_silent_pieces_in_a_row_do_not_stop_the_voice_for_good():
    async with Probe() as probe:
        for turn in (1, 2, 3):
            await probe.speaker.say(turn, SILENT_BUT_SPEAKABLE)
        await asyncio.sleep(11)  # three silent contexts, 3 s each
        assert not probe.on_times
        begin = time.monotonic()
        await probe.speaker.say(4, "Hello.")
        waited = await probe.first_sound(begin, 3.0)
    assert waited is not None


LONG_FIRST_SENTENCE = (
    "The old lighthouse keeper, a patient and careful man called Odo, climbed the long winding "
    "stairs every single evening to light the great lamp before the ships came in from the sea."
)


async def test_a_short_first_piece_gives_the_first_sound_sooner():
    async def run(max_words: int, turn: int = 2):
        """One turn on the real voice: (first sound ms, events with times, seconds of audio)."""
        events: list[tuple[float, bool]] = []
        audio = {"bytes": 0}

        def sink_factory(settings):
            sink = null_output(settings)
            write = sink.write_audio_frame

            async def counting(frame):
                audio["bytes"] += len(frame.audio)
                return await write(frame)

            sink.write_audio_frame = counting
            return sink

        speaker = PipecatSpeaker(
            lambda on, _turn: events.append((time.monotonic(), on)),
            sink_factory=sink_factory,
            first_chunk_max_words=max_words,
        )
        await speaker.start(Settings("bm_george", 1.0, MODEL, VOICES, None))
        try:
            await speaker.say(1, "Warm up.")  # the first call loads the model; not measured
            deadline = time.monotonic() + 30
            while (not events or events[-1][1]) and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            events.clear()
            audio["bytes"] = 0
            begin = time.monotonic()
            await speaker.say(turn, LONG_FIRST_SENTENCE)
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                await asyncio.sleep(0.1)
                if events and not events[-1][1]:
                    await asyncio.sleep(1.0)  # a late `on` after an `off` would show here
                    if not events[-1][1]:
                        break
        finally:
            await speaker.close()
        assert events
        return (
            (events[0][0] - begin) * 1000,
            [(round(t - begin, 2), on) for t, on in events],
            audio["bytes"] / 2 / SAMPLE_RATE,
        )

    # Best of three each, to keep a busy runner from deciding it.
    split_runs = [await run(12) for _ in range(3)]
    plain_runs = [await run(0) for _ in range(3)]
    on, off = min(r[0] for r in split_runs), min(r[0] for r in plain_runs)
    print(f"first_sound_ms split_on={on:.0f} split_off={off:.0f}")
    print(f"events split_on={split_runs[0][1]} split_off={plain_runs[0][1]}")
    print(f"audio_secs split_on={split_runs[0][2]:.2f} split_off={plain_runs[0][2]:.2f}")
    assert on <= off * 1.1  # the split is not slower (10% for timing noise)
    for _ms, events, _secs in split_runs:
        flags = [flag for _t, flag in events]
        assert flags[0] and not flags[-1]  # the turn ends in off
        assert all(a != b for a, b in pairwise(flags))  # on, off, on, off...
    for _ms, _events, secs in split_runs:
        assert abs(secs - plain_runs[0][2]) <= 0.1 * plain_runs[0][2]  # no words lost
