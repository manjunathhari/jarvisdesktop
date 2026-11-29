"""The helper hears: gate, speech detection, end of turn, mute while George speaks.

Every test here uses a fake recogniser (no Whisper model on this machine). The recogniser is a
real Pipecat SegmentedSTTService, so segmenting, the gate and the turn logic are Pipecat's own;
only `run_stt` is scripted: it answers with the word mapped to the loudest tone in the segment.
Speech detection is a fake VAD analyzer (loud = speech) behind Pipecat's real VAD state machine,
except in the one `needs_kokoro` test, which runs the real Silero VAD and Smart Turn analyzer.
"""

import asyncio
import io
import logging
import os
import struct
import sys
import time
import types

import pytest
from loguru import logger
from pipecat.audio.turn.base_turn_analyzer import BaseTurnAnalyzer, BaseTurnParams, EndOfTurnState
from pipecat.audio.vad.vad_analyzer import VADAnalyzer, VADParams
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    InputAudioRawFrame,
    InterruptionFrame,
    LLMContextFrame,
    LLMContextUserTurnFrame,
    TranscriptionFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.services.stt_service import SegmentedSTTService
from test_pipeline import LEVELS, CollectingSink, FakeTTS

from jarvis_voice_helper import hearing
from jarvis_voice_helper.pipeline import PipecatSpeaker
from jarvis_voice_helper.protocol import (
    ListenSettings,
    NoInputDevice,
    Settings,
    TalkOverSettings,
    WhisperMissing,
)

RATE = 16000
WORDS = {4000: "lights on in the", 8000: "kitchen\nplease", 12000: "fresh words"}


def tone(ms: int, level: int = 8000) -> bytes:
    n = RATE * ms // 1000
    return struct.pack(f"<{n}h", *[level if (i // 16) % 2 else -level for i in range(n)])


def quiet(ms: int) -> bytes:
    return bytes(RATE * ms // 1000 * 2)


def peak(audio: bytes) -> int:
    if len(audio) < 2:
        return 0
    return max(abs(v) for v in struct.unpack(f"<{len(audio) // 2}h", audio[: len(audio) // 2 * 2]))


class FakeVAD(VADAnalyzer):
    """Pipecat's VAD state machine with a loud-means-speech model."""

    def __init__(self, params: VADParams):
        super().__init__(params=params.model_copy(update={"min_volume": 0.0}))

    def num_frames_required(self) -> int:
        return 512

    def voice_confidence(self, buffer: bytes) -> float:
        return 1.0 if peak(buffer) > 1000 else 0.0


class ScriptedRecogniser(SegmentedSTTService):
    """A recogniser that answers each segment with the word of its loudest tone."""

    def __init__(self, words=None, ttfs_p99_latency=0.3, **kwargs):
        super().__init__(ttfs_p99_latency=ttfs_p99_latency, **kwargs)
        self.words = WORDS if words is None else words
        self.segments: list[int] = []  # peak of each segment transcribed
        self.audio: list[bytes] = []  # each segment transcribed, as given
        self.audio_frames = 0

    @property
    def wants_wav_segments(self) -> bool:
        return False

    def can_generate_metrics(self) -> bool:
        return False

    async def process_audio_frame(self, frame, direction):
        self.audio_frames += 1
        await super().process_audio_frame(frame, direction)

    async def run_stt(self, audio):
        level = peak(audio)
        self.segments.append(level)
        self.audio.append(audio)
        text = next((w for lv, w in sorted(self.words.items()) if abs(lv - level) < 1000), "")
        # The real Whisper service logs what it heard at DEBUG, as Pipecat; do the same.
        logger.patch(lambda r: r.update(name="pipecat.services.whisper.stt")).debug(
            f"Transcription: [{text}]"
        )
        if text:
            yield TranscriptionFrame(text, "", "now")


def listen_settings(**overrides) -> ListenSettings:
    base = {
        "enabled": True,
        "whisper_path": "/unused",
        "smart_turn": False,
        "end_of_turn_silence_ms": 50,
        "vad_min_speech_ms": 250,
    }
    return ListenSettings(**{**base, **overrides})


def settings_with(listen=None, talk_over=None) -> Settings:
    return Settings(
        "bm_george",
        1.0,
        "/m/k.onnx",
        "/m/v.bin",
        None,
        listen=listen or listen_settings(),
        talk_over=talk_over or TalkOverSettings(),
    )


class Rig:
    """A PipecatSpeaker with a fake voice, a collecting sink, a scripted mic and recogniser."""

    def __init__(self, tts=None, words=None, recogniser=None, turn_analyzer=None):
        self.events: list[tuple] = []
        self.sink = CollectingSink()
        self.tts = tts or FakeTTS(seconds=0.4)
        self.mic: hearing.PcmInput | None = None
        self.recogniser: ScriptedRecogniser | None = None
        self.input_calls = 0
        self.words = words

        def input_factory(_settings, params):
            self.input_calls += 1
            self.mic = hearing.PcmInput(params)
            return self.mic

        def stt_factory(_settings, gate):
            made = hearing.gated(recogniser or ScriptedRecogniser)
            self.recogniser = made(gate=gate, words=self.words)
            return self.recogniser

        turn = {} if turn_analyzer is None else {"turn_analyzer_factory": lambda _s: turn_analyzer}
        self.speaker = PipecatSpeaker(
            lambda on, turn: self.events.append(("speaking", on)),
            on_heard=lambda text: self.events.append(("heard", text)),
            on_user_speaking=lambda on: self.events.append(("user_speaking", on)),
            tts_factory=lambda _s: self.tts,
            sink_factory=lambda _s: self.sink,
            input_factory=input_factory,
            stt_factory=stt_factory,
            vad_factory=FakeVAD,
            **turn,
        )

    def heard(self) -> list[str]:
        return [e[1] for e in self.events if e[0] == "heard"]

    def of(self, kind: str) -> list:
        return [e[1] for e in self.events if e[0] == kind]

    async def start(self, settings: Settings | None = None, listening: bool = True):
        await self.speaker.start(settings or settings_with())
        if listening:
            await self.speaker.listen(True)
        return self

    async def play(self, audio: bytes) -> None:
        """Play audio into the mic and wait until it has been fed in real time."""
        assert self.mic is not None
        self.mic.play(audio)
        await wait_for(lambda: self.mic.idle, timeout=len(audio) / 2 / RATE + 5)


async def wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.01)


# --- the gate ---------------------------------------------------------------------------------


async def test_the_gate_starts_off_and_lets_nothing_through_while_off():
    gate = hearing.ListenGate()
    assert not gate.on
    assert await gate.filter(tone(20)) == b""
    gate.set(True)
    assert await gate.filter(b"\x01\x02") == b"\x01\x02"
    gate.set(False)
    assert await gate.filter(b"\x01\x02") == b""


async def test_the_gate_turns_audio_into_silence_while_hushed():
    hushed = [True]
    gate = hearing.ListenGate(hushed=lambda: hushed[0])
    gate.set(True)
    assert await gate.filter(b"\x01\x02\x03\x04") == bytes(4)
    hushed[0] = False
    assert await gate.filter(b"\x01\x02") == b"\x01\x02"


async def test_nothing_is_heard_while_the_gate_is_off():
    rig = await Rig().start(listening=False)
    try:
        await rig.play(tone(500) + quiet(500))
        await asyncio.sleep(0.3)
        assert rig.recogniser.audio_frames == 0  # no frame reached the recogniser
        assert rig.recogniser.segments == []
        assert rig.of("heard") == [] and rig.of("user_speaking") == []
    finally:
        await rig.speaker.close()


# --- turns ------------------------------------------------------------------------------------


async def test_a_finished_turn_is_sent_as_one_heard_line():
    rig = await Rig().start(settings_with(listen_settings(end_of_turn_silence_ms=900)))
    try:
        # Two stretches of speech with a short pause: two segments, two transcripts, one turn.
        await rig.play(tone(400, 4000) + quiet(300) + tone(400, 8000) + quiet(200))
        await wait_for(lambda: rig.heard(), timeout=5)
        await asyncio.sleep(0.3)
        assert rig.heard() == ["lights on in the kitchen please"]
        assert rig.recogniser.segments and len(rig.recogniser.segments) == 2
        kinds = [e for e in rig.events if e[0] in ("heard", "user_speaking")]
        assert kinds == [
            ("user_speaking", True),
            ("heard", "lights on in the kitchen please"),
            ("user_speaking", False),
        ]
    finally:
        await rig.speaker.close()


class PacedRecogniser(ScriptedRecogniser):
    """A ScriptedRecogniser that takes `DELAYS[n]` seconds over its n-th segment (the last one for
    any later segment) and is given the latency the Whisper service is given (hearing's)."""

    DELAYS: tuple[float, ...] = (0.3,)

    def __init__(self, **kwargs):
        # None (no value in hearing) is what Pipecat gives a service built without one: 1.0 s.
        p99 = getattr(hearing, "STT_P99_LATENCY_SECS", None)
        super().__init__(ttfs_p99_latency=p99, **kwargs)

    async def run_stt(self, audio):
        await asyncio.sleep(self.DELAYS[min(len(self.segments), len(self.DELAYS) - 1)])
        async for frame in super().run_stt(audio):
            yield frame


def paced(*delays: float) -> type:
    return type("Paced", (PacedRecogniser,), {"DELAYS": delays})


class FakeTurn(BaseTurnAnalyzer):
    """A turn model that finds the turn incomplete at the first pause and complete at the next."""

    def __init__(self):
        super().__init__()
        self.calls = 0

    @property
    def speech_triggered(self) -> bool:
        return False

    @property
    def params(self) -> BaseTurnParams:
        return BaseTurnParams()

    def append_audio(self, buffer, is_speech):
        return EndOfTurnState.INCOMPLETE

    async def analyze_end_of_turn(self):
        self.calls += 1
        return (EndOfTurnState.INCOMPLETE if self.calls == 1 else EndOfTurnState.COMPLETE), None

    def clear(self):
        pass


def pause_rig(smart: bool, *delays: float) -> tuple["Rig", Settings]:
    """A rig whose turn ends on Smart Turn (a fake model) or on 900 ms of silence."""
    if smart:
        settings = settings_with(listen_settings(smart_turn=True))
        return Rig(recogniser=paced(*delays), turn_analyzer=FakeTurn()), settings
    settings = settings_with(listen_settings(end_of_turn_silence_ms=900))
    return Rig(recogniser=paced(*delays)), settings


@pytest.mark.parametrize("smart", [False, True], ids=["silence", "smart_turn"])
async def test_a_request_with_a_pause_is_one_heard_even_when_its_last_transcript_is_slow(smart):
    # "lights on in the" (transcribed in 0.3 s), a 0.6 s pause, "kitchen please", whose
    # transcript takes 1.5 s: about 1.7 s after the speech ends. With Pipecat's default latency
    # (1.0 s) the turn closed on the first part about 1.0 s (Smart Turn) or 1.1 s (silence)
    # after the speech ended, and the second part's transcript found no turn open.
    rig, settings = pause_rig(smart, 0.3, 1.5)
    await rig.start(settings)
    try:
        await rig.play(tone(500, 4000) + quiet(600) + tone(600, 8000) + quiet(300))
        await wait_for(lambda: rig.heard(), timeout=8)
        await asyncio.sleep(1.0)
        assert rig.heard() == ["lights on in the kitchen please"]
        assert len(rig.recogniser.segments) == 2
        assert rig.of("user_speaking") == [True, False]
    finally:
        await rig.speaker.close()


@pytest.mark.parametrize("smart", [False, True], ids=["silence", "smart_turn"])
async def test_a_quick_last_transcript_ends_the_turn_as_soon_as_before(smart):
    # The last transcript takes 0.2 s, and it is final: the turn ends on it (Smart Turn), or at
    # the 900 ms silence (about 1.1 s after the speech), never at the recogniser's safety net
    # (STT_P99_LATENCY_SECS after the speech). Bounds: about 0.45 s and 1.1 s expected, 1.2 s and
    # 1.9 s allowed, the net is 3.8 s or more away.
    rig, settings = pause_rig(smart, 0.3, 0.2)
    await rig.start(settings)
    try:
        await rig.play(tone(500, 4000) + quiet(600) + tone(600, 8000))
        ended = time.monotonic()
        await wait_for(lambda: rig.heard(), timeout=8)
        took = time.monotonic() - ended
        assert took < (1.2 if smart else 1.9), took
        assert rig.heard() == ["lights on in the kitchen please"]
    finally:
        await rig.speaker.close()


@pytest.mark.parametrize("smart", [False, True], ids=["silence", "smart_turn"])
async def test_a_trailing_sound_with_no_words_does_not_hold_the_turn_open(smart):
    # Words, then a breath or click (level 3000: no words) as the last segment. Its empty result
    # tells the turn that nothing more is coming, so the turn ends as on a final transcript and
    # does not wait for the safety net (STT_P99_LATENCY_SECS after the speech). Bounds as above.
    rig, settings = pause_rig(smart, 0.3, 0.1)
    await rig.start(settings)
    try:
        await rig.play(tone(500, 4000) + quiet(400) + tone(300, 3000))
        ended = time.monotonic()
        await wait_for(lambda: rig.heard(), timeout=8)
        took = time.monotonic() - ended
        assert took < (1.2 if smart else 1.9), took
        assert rig.heard() == ["lights on in the"]
        assert len(rig.recogniser.segments) == 2
    finally:
        await rig.speaker.close()


async def test_a_stall_of_the_event_loop_mid_speech_does_not_split_it():
    # Kokoro's phonemisation (or a starved CPU) can hold the loop: after it, Pipecat's idle timer
    # runs before the queued microphone frames reach the aggregator. 0.4 s held 1.2 s into 3 s of
    # speech: with an idle timeout of 0.3 s that ended the speech and split it in two segments
    # (two transcripts, the second overlapping the first); at 1.0 s there is 0.6 s to spare.
    rig = await Rig().start()
    try:
        asyncio.get_running_loop().call_later(1.2, lambda: time.sleep(0.4))
        await rig.play(tone(3000, 8000) + quiet(400))
        await wait_for(lambda: rig.heard(), timeout=5)
        await asyncio.sleep(1.0)
        assert len(rig.recogniser.segments) == 1
        assert rig.heard() == ["kitchen please"]
        assert rig.of("user_speaking") == [True, False]
    finally:
        await rig.speaker.close()


async def test_an_empty_turn_sends_nothing(monkeypatch):
    monkeypatch.setattr(hearing, "USER_TURN_STOP_TIMEOUT_SECS", 0.5)
    rig = await Rig(words={8000: "   "}).start()  # a blank transcript, as noise can give
    try:
        await rig.play(tone(400, 8000) + quiet(100))
        await wait_for(lambda: rig.of("user_speaking") == [True, False], timeout=5)
        await rig.play(tone(400, 3000) + quiet(100))  # nothing recognised at all
        await wait_for(lambda: rig.of("user_speaking") == [True, False, True, False], timeout=5)
        assert rig.heard() == []
        assert len(rig.recogniser.segments) == 2
    finally:
        await rig.speaker.close()


async def test_silence_with_the_gate_on_sends_nothing_and_never_wakes_the_recogniser():
    rig = await Rig().start()
    try:
        await rig.play(quiet(1500))
        assert rig.recogniser.audio_frames > 50  # the silence did reach it
        assert rig.recogniser.segments == []  # but no segment was ever transcribed
        assert rig.heard() == [] and rig.of("user_speaking") == []
    finally:
        await rig.speaker.close()


async def test_the_context_never_grows():
    rig = await Rig().start()
    try:
        for n in range(3):
            await rig.play(tone(400, 12000) + quiet(150))
            await wait_for(lambda n=n: len(rig.heard()) == n + 1, timeout=5)
            await asyncio.sleep(0.05)
            assert rig.speaker._hearing.user.context.messages == []
        assert rig.heard() == ["fresh words"] * 3
    finally:
        await rig.speaker.close()


async def test_the_context_frame_never_reaches_the_voice():
    seen: list[type] = []

    class Watching(FakeTTS):
        async def process_frame(self, frame, direction):
            seen.append(type(frame))
            await super().process_frame(frame, direction)

    rig = await Rig(tts=Watching(seconds=0.3)).start()
    bridge = rig.speaker._hearing.bridge
    dropped: list[type] = []  # what the Bridge was given going downstream, and dropped
    bridge_process = bridge.process_frame

    async def recording(frame, direction):
        before = bridge.dropped
        await bridge_process(frame, direction)
        if bridge.dropped > before:
            dropped.append(type(frame))

    bridge.process_frame = recording
    try:
        await rig.play(tone(400, 12000) + quiet(150))
        await wait_for(lambda: rig.heard(), timeout=5)
        await rig.speaker.say(1, "Done.")
        await wait_for(lambda: (False) in rig.of("speaking"), timeout=5)
    finally:
        await rig.speaker.close()
    leaked = {LLMContextFrame, LLMContextUserTurnFrame, InputAudioRawFrame, TranscriptionFrame}
    assert not leaked & set(seen)
    # The guard is only meaningful if a context frame was made: the Bridge dropped it.
    assert {LLMContextFrame, LLMContextUserTurnFrame} & set(dropped), set(dropped)
    assert rig.heard() == ["fresh words"]


# --- George's own voice -----------------------------------------------------------------------


async def test_speech_while_george_speaks_is_ignored_without_talk_over():
    settings = settings_with(talk_over=TalkOverSettings(enabled=False))
    rig = await Rig(tts=FakeTTS(seconds=1.5)).start(settings)
    try:
        await rig.speaker.say(1, "A long sentence.")
        await wait_for(lambda: True in rig.of("speaking"))
        await asyncio.sleep(0.2)
        await rig.play(tone(700, 12000))
        await wait_for(lambda: False in rig.of("speaking"), timeout=5)
        await asyncio.sleep(0.6)
        assert rig.heard() == [] and rig.of("user_speaking") == []
        assert rig.recogniser.segments == []  # George's time never even became a segment
    finally:
        await rig.speaker.close()


async def test_the_mute_outlasts_george_by_the_tail():
    rig = await Rig(tts=FakeTTS(seconds=0.4)).start()
    try:
        await rig.speaker.say(1, "Short.")
        mute = rig.speaker._hearing.mute
        await wait_for(lambda: mute._stopped_at is not None, timeout=5)
        # Timed from the mute's own record of George's last sound, not from the Reporter event.
        while time.monotonic() < mute._stopped_at + 0.05:
            await asyncio.sleep(0.005)
        # 280 ms of sound from 50 ms after George: only its last 80 ms are after the 250 ms
        # tail, less than the 8 x 32 ms VAD frames speech detection needs (a frame partly holding
        # sound counts, so a turn needs more than about 224 ms after the tail: the sound may start
        # up to about 194 ms after George; under a 15.6 ms timer it started about 62 ms after,
        # leaving about 132 ms). Without the tail all 280 ms count, and it would be a turn.
        await rig.play(tone(280, 12000) + quiet(500))
        assert rig.heard() == [] and rig.of("user_speaking") == []
        await rig.play(tone(500, 12000) + quiet(200))  # well after the tail: heard
        await wait_for(lambda: rig.heard(), timeout=5)
        assert rig.heard() == ["fresh words"]
    finally:
        await rig.speaker.close()


def test_speaking_plus_tail_counts_the_tail_from_the_last_sound():
    now = [100.0]
    open_turn = [False]
    mute = hearing.SpeakingPlusTail(
        tail_ms=250, turn_open=lambda: open_turn[0], clock=lambda: now[0]
    )

    def step(frame=None):
        return asyncio.run(mute.process_frame(frame or InputAudioRawFrame(b"", RATE, 1)))

    assert step() is False
    assert step(BotStartedSpeakingFrame()) is True
    now[0] += 5
    assert step() is True
    assert step(BotStoppedSpeakingFrame()) is True
    now[0] += 0.1
    assert step() is True  # 100 ms after: still in the tail
    assert step(BotStartedSpeakingFrame()) is True  # the next piece starts: the tail bridged it
    assert step(BotStoppedSpeakingFrame()) is True
    now[0] += 0.26
    assert step() is False  # 260 ms after the last sound
    open_turn[0] = True
    assert step(BotStartedSpeakingFrame()) is False  # a turn already open is never muted
    assert mute.active()  # but George is speaking (the gate hushes the microphone)


async def test_stop_still_silences_george_while_listening():
    rig = await Rig(tts=FakeTTS(seconds=2.0)).start()
    try:
        await rig.speaker.say(1, "A long one.")
        await wait_for(lambda: rig.sink.chunks)
        began = time.monotonic()
        await rig.speaker.stop()
        await wait_for(lambda: False in rig.of("speaking"), timeout=2)
        assert time.monotonic() - began < 0.5
        await rig.speaker.say(2, "Again.")
        await wait_for(lambda: rig.of("speaking").count(True) == 2, timeout=5)
    finally:
        await rig.speaker.close()


# --- talk-over --------------------------------------------------------------------------------
#
# Timings, with the fake VAD: speech is detected after 8 x 32 ms = 256 ms of sound (rule 1, the
# dip), the decision falls barge_in_after_ms after that, and a stop is confirmed after 6 quiet
# frames (192 ms) plus up to one frame of alignment. Each test states the margin it relies on.

FULL = set(LEVELS)  # FakeTTS levels at gain 1.0; a dipped or fading chunk has none of these peaks


def talk_over(**overrides) -> TalkOverSettings:
    return TalkOverSettings(**{"enabled": True, **overrides})


class TalkRig(Rig):
    """A Rig that also records every gain target and every `interrupted`, with their times."""

    def __init__(self, tts=None, words=None):
        super().__init__(tts=tts, words=words)
        self.targets: list[tuple[float, int, float]] = []  # (level, fade_ms, when)
        self.interrupted_at: list[float] = []
        gain = self.speaker._gain
        set_target = gain.set_target

        def recording(level, fade_ms):
            self.targets.append((level, fade_ms, time.monotonic()))
            set_target(level, fade_ms)

        gain.set_target = recording

        def on_interrupted(turn):
            self.interrupted_at.append(time.monotonic())
            self.events.append(("interrupted", turn))

        self.speaker.on_interrupted = on_interrupted

    def levels(self) -> list[float]:
        return [level for level, _, _ in self.targets]

    def target_at(self, level: float) -> float:
        return next(when for lv, _, when in self.targets if lv == level)

    def peaks_after(self, when: float) -> list[int]:
        return [peak(a) for t, a in self.sink.chunks if t > when]

    async def george_starts(self, turn: int, *texts: str) -> float:
        for text in texts:
            await self.speaker.say(turn, text)
        await wait_for(lambda: True in self.of("speaking"))
        return time.monotonic()

    async def past_the_tail(self, margin: float = 0.15) -> None:
        """Wait until George is silent and his tail has been over for `margin`: speech from here
        always takes rule 4 (the turn at once), never rule 1."""
        voice = self.speaker._voice
        await wait_for(lambda: not voice._sounding and voice._stopped_at is not None, timeout=5)
        await wait_for(lambda: not voice.speaking(), timeout=5)
        while time.monotonic() < voice._stopped_at + voice._tail + margin:
            await asyncio.sleep(0.01)

    async def next_reply_is_at_full_volume(self, turn: int) -> None:
        """George's next reply is never dipped: every chunk of it is at its full level."""
        await wait_for(lambda: self.of("speaking").count(True) == self.of("speaking").count(False))
        mark = time.monotonic()
        await self.speaker.say(turn, "Next reply.")
        before = self.of("speaking").count(False)
        # Its first 200 ms (five 40 ms chunks) are enough: the gain is set before the first one.
        await wait_for(lambda: len([p for p in self.peaks_after(mark) if p]) >= 5, timeout=5)
        played = [p for p in self.peaks_after(mark) if p]
        assert set(played) <= FULL, played
        assert self.speaker._gain.level() == 1.0
        await self.speaker.stop()
        await wait_for(lambda: self.of("speaking").count(False) > before, timeout=5)


def balanced(values: list[bool]) -> bool:
    """on/off strictly alternating, starting with on, ending with off."""
    return values == [True, False] * (len(values) // 2)


async def test_long_speech_over_george_dips_then_stops_him():
    # No pre-roll: the recogniser's buffer keeps only the vad_min_speech_ms (250 ms) before the
    # detector's start, so a segment begun at the interruption (about 620 ms in) could not reach
    # back to the first word (level 4000, the first 300 ms).
    settings = settings_with(listen_settings(vad_pre_roll_ms=0), talk_over())
    rig = await TalkRig(tts=FakeTTS(seconds=3.0)).start(settings)
    try:
        await rig.george_starts(7, "A long sentence.")
        await asyncio.sleep(0.2)
        began = time.monotonic()
        await rig.play(tone(300, 4000) + tone(1200, 12000) + quiet(300))
        await wait_for(lambda: rig.heard(), timeout=5)
        await asyncio.sleep(0.3)
        assert rig.levels() == [0.3, 0.0, 1.0]
        assert [fade for _, fade, _ in rig.targets] == [80, 60, 0]
        assert rig.of("interrupted") == [7]
        assert rig.heard() == ["fresh words"]
        assert rig.of("speaking") == [True, False] and rig.of("user_speaking") == [True, False]
        kinds = [e[0] for e in rig.events if e[0] != "speaking"]
        assert kinds == ["user_speaking", "interrupted", "heard", "user_speaking"]
        # Dip at about 256 ms, stop at about 620 ms: the speech goes on to 1,500 ms, so either
        # moment may be about 800 ms late and the order above still holds.
        assert rig.target_at(0.0) - began < 1.4
        assert not [p for p in rig.peaks_after(rig.interrupted_at[0] + 0.1) if p]  # silent
        # One segment, covering the first word: about 294 ms of level 4000 (all but the frame
        # the detector may lag); 200 ms are required, so the margin is about 94 ms.
        assert len(rig.recogniser.audio) == 1
        first_word = sum(
            1
            for v in struct.unpack(
                f"<{len(rig.recogniser.audio[0]) // 2}h", rig.recogniser.audio[0]
            )
            if abs(v) == 4000
        )
        assert first_word >= RATE * 200 // 1000
    finally:
        await rig.speaker.close()


async def test_a_cough_dips_and_recovers_and_stops_nothing():
    rig = await TalkRig(tts=FakeTTS(seconds=1.0)).start(settings_with(talk_over=talk_over()))
    try:
        await rig.george_starts(3, "First sentence.", "Second sentence.")
        await asyncio.sleep(0.2)
        # 400 ms of sound: detected at about 256 ms; the decision falls at about 556 ms, when the
        # detector is inside its run of silence (from about 432 ms) and before it confirms the
        # stop (about 624 ms): it waits for that verdict (R14). A plain "has it stopped yet?" at
        # 556 ms would stop George. Margin: the sound would have to run about 124 ms longer.
        await rig.play(tone(400, 12000) + quiet(600))
        # Two pieces: the output reports off and on between them (zero-length).
        await wait_for(lambda: rig.of("speaking") == [True, False] * 2, timeout=5)
        await asyncio.sleep(0.2)
        assert rig.levels() == [0.3, 1.0]
        assert [fade for _, fade, _ in rig.targets] == [80, 250]
        assert rig.of("interrupted") == []
        assert rig.heard() == [] and rig.of("user_speaking") == [True, False]
        # Both sentences played to the end, the second at full volume once recovered.
        assert LEVELS[1] in [peak(a) for _, a in rig.sink.chunks]
        played = sum(len(a) for _, a in rig.sink.chunks) / 2 / 24000
        assert played >= 1.9
        # The cough was never handed to the recogniser (nothing of it can reach a later turn).
        assert rig.recogniser.segments == [] and rig.recogniser.skipped_segments == 1
        await rig.next_reply_is_at_full_volume(4)
    finally:
        await rig.speaker.close()


async def test_without_talk_over_enabled_nothing_dips():
    rig = await TalkRig(tts=FakeTTS(seconds=1.5)).start(settings_with())  # enabled false
    try:
        await rig.george_starts(1, "A long sentence.")
        await asyncio.sleep(0.2)
        await rig.play(tone(700, 12000))
        await wait_for(lambda: False in rig.of("speaking"), timeout=5)
        await asyncio.sleep(0.4)
        assert rig.targets == [] and rig.of("interrupted") == []
        assert {peak(a) for _, a in rig.sink.chunks} == {LEVELS[0]}
        assert rig.heard() == [] and rig.of("user_speaking") == []
        assert rig.recogniser.segments == []
    finally:
        await rig.speaker.close()


async def test_speech_when_george_is_silent_starts_a_turn_at_once():
    rig = await TalkRig().start(settings_with(talk_over=talk_over()))
    try:
        began = time.monotonic()
        rig.mic.play(tone(500, 12000) + quiet(300))
        await wait_for(lambda: rig.of("user_speaking") == [True], timeout=5)
        took = time.monotonic() - began
        # Detected at about 256 ms; waiting for the barge-in decision would make it 556 ms or
        # more. 450 ms leaves about 190 ms for lateness and 100 ms against a wrong wait.
        assert took < 0.45
        await wait_for(lambda: rig.heard(), timeout=5)
        await asyncio.sleep(0.2)
        assert rig.heard() == ["fresh words"] and rig.of("user_speaking") == [True, False]
        assert rig.targets == [] and rig.of("interrupted") == []
    finally:
        await rig.speaker.close()


async def test_duck_off_still_interrupts():
    settings = settings_with(talk_over=talk_over(duck_on_speech=False))
    rig = await TalkRig(tts=FakeTTS(seconds=3.0)).start(settings)
    try:
        await rig.george_starts(2, "A long sentence.")
        await asyncio.sleep(0.2)
        await rig.play(tone(1200, 12000) + quiet(300))
        await wait_for(lambda: rig.heard(), timeout=5)
        await asyncio.sleep(0.2)
        assert rig.levels() == [0.0, 1.0]
        assert rig.of("interrupted") == [2] and rig.heard() == ["fresh words"]
        assert rig.of("speaking") == [True, False] and rig.of("user_speaking") == [True, False]
    finally:
        await rig.speaker.close()


async def test_a_pause_at_the_decision_waits_for_the_detectors_verdict(monkeypatch):
    # stop_secs 0.8 makes the detector's run of silence long enough to aim at: 400 ms of speech,
    # a 600 ms pause (the detector would need 800 ms to confirm a stop), then speech again.
    monkeypatch.setattr(hearing, "VAD_STOP_SECS", 0.8)
    settings = settings_with(talk_over=talk_over(barge_in_after_ms=350))
    rig = await TalkRig(tts=FakeTTS(seconds=3.0)).start(settings)
    try:
        await rig.george_starts(5, "A long sentence.")
        await asyncio.sleep(0.2)
        began = time.monotonic()
        await rig.play(tone(400, 12000) + quiet(600) + tone(900, 12000) + quiet(1100))
        await wait_for(lambda: rig.heard(), timeout=5)
        await asyncio.sleep(0.2)
        assert rig.levels() == [0.3, 0.0, 1.0] and rig.of("interrupted") == [5]
        # The decision falls at about 606 ms, inside the pause (about 432 to 1,000 ms): it waits
        # until the speech resumes (about 1,032 ms). 820 ms is about 214 ms after the one and
        # 212 ms before the other (under a 15.6 ms timer, at most about 35 ms early was seen).
        assert rig.target_at(0.0) - began > 0.82
        assert rig.heard() == ["fresh words"]
        assert rig.of("user_speaking") == [True, False]
    finally:
        await rig.speaker.close()


async def test_speech_begun_over_george_and_confirmed_after_he_finished_still_reports_interrupted():
    """R33: the speech began over George, so the app is told (`interrupted`, before `heard`)
    even though nothing is left to stop: George's own last words could be in it."""
    settings = settings_with(talk_over=talk_over(barge_in_after_ms=700))
    rig = await TalkRig(tts=FakeTTS(seconds=0.6)).start(settings)
    try:
        await rig.george_starts(9, "Short one.")
        await asyncio.sleep(0.15)
        # Detected at about 406 ms into George (he plays 600 ms, then the 250 ms tail): rule 1,
        # with about 190 ms to spare. Decided at about 1,106 ms, about 256 ms after his tail.
        await rig.play(tone(1500, 12000) + quiet(300))
        await wait_for(lambda: rig.heard(), timeout=5)
        await asyncio.sleep(0.2)
        assert rig.levels() == [0.3, 1.0]  # nothing to fade: the gain went straight back
        assert rig.of("interrupted") == [9]  # once, for the turn he was speaking
        kinds = [e[0] for e in rig.events if e[0] != "speaking"]
        assert kinds == ["user_speaking", "interrupted", "heard", "user_speaking"]
        assert rig.heard() == ["fresh words"] and rig.of("user_speaking") == [True, False]
        assert rig.of("speaking") == [True, False]
        await rig.speaker.say(9, "A late sentence of that reply.")  # dropped, as after any
        await asyncio.sleep(0.5)
        assert rig.of("speaking") == [True, False]
        await rig.next_reply_is_at_full_volume(10)
        assert rig.of("interrupted") == [9]
    finally:
        await rig.speaker.close()


async def test_after_interrupted_a_late_say_of_that_turn_is_dropped_and_the_next_turn_plays():
    rig = await TalkRig(tts=FakeTTS(seconds=3.0)).start(settings_with(talk_over=talk_over()))
    try:
        await rig.george_starts(4, "A long sentence.")
        await asyncio.sleep(0.2)
        await rig.play(tone(1000, 12000) + quiet(300))
        await wait_for(lambda: rig.heard(), timeout=5)
        assert rig.of("interrupted") == [4]
        await rig.speaker.say(4, "A late sentence of the talked-over reply.")
        await asyncio.sleep(0.5)
        assert rig.of("speaking") == [True, False]  # dropped: never spoken over the person
        await rig.next_reply_is_at_full_volume(5)
        assert rig.of("speaking") == [True, False, True, False]
        assert rig.of("interrupted") == [4]
    finally:
        await rig.speaker.close()


async def test_without_resume_the_dip_stays_for_the_rest_of_the_reply_only():
    settings = settings_with(talk_over=talk_over(resume_if_false_alarm=False))
    rig = await TalkRig(tts=FakeTTS(seconds=1.0)).start(settings)
    try:
        await rig.george_starts(1, "First sentence.", "Second sentence.")
        await asyncio.sleep(0.2)
        await rig.play(tone(400, 12000) + quiet(400))  # a cough, as above
        await wait_for(lambda: rig.of("speaking") == [True, False] * 2, timeout=5)
        assert rig.levels() == [0.3] and rig.of("interrupted") == []
        assert rig.of("user_speaking") == [True, False]
        second = [peak(a) for _, a in rig.sink.chunks if peak(a) in (LEVELS[1], 1800)]
        assert second and set(second) == {1800}  # the second sentence stayed at 0.3
        await rig.next_reply_is_at_full_volume(2)
        assert rig.levels() == [0.3, 1.0]
    finally:
        await rig.speaker.close()


async def test_a_stop_from_the_app_during_the_stop_fade_silences_at_once():
    settings = settings_with(talk_over=talk_over(stop_fade_ms=500))
    rig = await TalkRig(tts=FakeTTS(seconds=3.0)).start(settings)
    try:
        await rig.george_starts(6, "A long sentence.")
        await asyncio.sleep(0.2)
        rig.mic.play(tone(1500, 12000) + quiet(300))
        await wait_for(lambda: 0.0 in rig.levels(), timeout=5)
        stopped_at = time.monotonic()
        await rig.speaker.stop()  # 500 ms of fade left: the app's stop comes first
        await wait_for(lambda: rig.of("speaking") == [True, False], timeout=2)
        assert time.monotonic() - stopped_at < 0.5
        await wait_for(lambda: rig.heard(), timeout=5)
        await asyncio.sleep(0.2)
        assert [t for t, a in rig.sink.chunks if t > stopped_at + 0.3] == []
        # R33: the speech began over him, so it is reported, though the app had stopped him.
        assert rig.of("interrupted") == [6]
        assert rig.heard() == ["fresh words"] and rig.of("user_speaking") == [True, False]
        await rig.next_reply_is_at_full_volume(7)
    finally:
        await rig.speaker.close()


@pytest.mark.parametrize("during", ["dip", "stop-fade"])
async def test_listen_off_during_a_dip_or_a_stop_fade_lets_george_carry_on(during):
    settings = settings_with(talk_over=talk_over(stop_fade_ms=500))
    rig = await TalkRig(tts=FakeTTS(seconds=2.0)).start(settings)
    try:
        await rig.george_starts(8, "A long sentence.")
        await asyncio.sleep(0.2)
        rig.mic.play(tone(1500, 12000) + quiet(300))
        await wait_for(lambda: (0.3 if during == "dip" else 0.0) in rig.levels(), timeout=5)
        switched = time.monotonic()
        await rig.speaker.listen(False)
        assert rig.of("user_speaking") == [True, False]
        await wait_for(lambda: rig.of("speaking") == [True, False], timeout=5)
        await asyncio.sleep(0.3)
        assert rig.levels()[-1] == 1.0 and rig.targets[-1][1] == 250  # resumed with its fade
        assert rig.of("interrupted") == [] and rig.heard() == []
        later = [p for p in rig.peaks_after(switched + 0.4) if p]
        assert later and set(later) == {LEVELS[0]}  # George went on at full volume
        await rig.next_reply_is_at_full_volume(9)
    finally:
        await rig.speaker.close()


async def test_closing_during_a_dip_sends_nothing_more_and_leaves_nothing_running():
    rig = await TalkRig(tts=FakeTTS(seconds=3.0)).start(settings_with(talk_over=talk_over()))
    await rig.george_starts(1, "A long sentence.")
    await asyncio.sleep(0.2)
    rig.mic.play(tone(1500, 12000))
    await wait_for(lambda: 0.3 in rig.levels(), timeout=5)
    await rig.speaker.close()
    seen = list(rig.events)
    await asyncio.sleep(1.0)
    assert rig.events == seen
    assert ("interrupted", 1) not in rig.events and rig.heard() == []
    lingering = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    assert lingering == []


def test_the_gain_is_never_left_below_one_when_george_next_sounds():
    """Every way a dip can end, then George's next sound: the gain is 1.0 before it."""
    from jarvis_voice_helper.gain import Gain
    from jarvis_voice_helper.talkover import Voice

    now, turn = [0.0], [1]

    def fresh():
        voice = Voice(Gain(24000), clock=lambda: now[0], turn=lambda: turn[0])
        voice.started()
        voice.dip(0.3, 80)
        return voice

    def next_reply(voice):
        now[0] += 0.5
        turn[0] += 1
        voice.started()
        assert voice.gain.target() == 1.0 and voice.gain.level() == 1.0

    endings = {
        # talk-over stops him while he sounds: settled as the output stops
        "interrupted": lambda v: (v.fade_out(60), v.stopping(), v.interrupted(), v.stopped()),
        # ... while he is in the gap after a piece: settled at his next start
        "interrupted_silent": lambda v: (v.stopped(), v.stopping(), v.interrupted()),
        # the app's stop during a dip, then the speech ends
        "app_stop_then_false_alarm": lambda v: (v.interrupted(), v.stopped(), v.resume(250)),
        # the app's stop during the stop-fade, then the turn starts with nothing to stop
        "app_stop_in_fade": lambda v: (v.fade_out(500), v.interrupted(), v.stopped(), v.resume(0)),
        # a false alarm, resume off, then the reply ends
        "stay": lambda v: (v.stay(), v.stopped()),
        # resume off, and the next reply follows within the tail
        "stay_then_quick_reply": lambda v: (v.stay(), v.stopped(), setattr_now(-0.45)),
        # a false alarm whose fade back up is cut short by the end of the reply
        "resume_cut_short": lambda v: (v.resume(250), v.gain.apply(bytes(200)), v.stopped()),
        # listen off during the dip, George silent by then
        "listen_off_silent": lambda v: (v.stopped(), v.resume(250)),
        # natural end during a dip, then the speech is confirmed: nothing to interrupt
        "natural_end_then_turn": lambda v: (v.stopped(), v.resume(0)),
    }

    def setattr_now(delta):
        now[0] += delta  # next_reply adds 0.5: the next start is 50 ms after the stop

    for name, end in endings.items():
        voice = fresh()
        end(voice)
        try:
            next_reply(voice)
        except AssertionError as exc:
            raise AssertionError(name) from exc


async def test_talking_on_after_the_interruption_gives_one_interrupted():
    rig = await TalkRig(tts=FakeTTS(seconds=3.0)).start(settings_with(talk_over=talk_over()))
    try:
        await rig.george_starts(3, "A long sentence.")
        await asyncio.sleep(0.2)
        # Interrupted at about 620 ms; a pause (the turn ends 50 ms after its transcript), then
        # more words with George silent: a second turn, started at once, interrupting nothing.
        await rig.play(tone(1000, 12000) + quiet(600) + tone(500, 4000) + quiet(400))
        await wait_for(lambda: len(rig.heard()) == 2, timeout=5)
        await asyncio.sleep(0.2)
        assert rig.of("interrupted") == [3]
        assert rig.heard() == ["fresh words", "lights on in the"]
        assert balanced(rig.of("user_speaking")) and len(rig.of("user_speaking")) == 4
        assert rig.levels() == [0.3, 0.0, 1.0]
    finally:
        await rig.speaker.close()


async def test_a_false_alarm_inside_an_open_turn_leaves_user_speaking_to_the_turn():
    settings = settings_with(listen_settings(end_of_turn_silence_ms=900), talk_over())
    rig = await TalkRig(tts=FakeTTS(seconds=2.0)).start(settings)
    try:
        rig.mic.play(tone(400, 4000) + quiet(300))  # a turn opens with George silent
        await wait_for(lambda: rig.of("user_speaking") == [True], timeout=5)
        await rig.george_starts(1, "George talks over the open turn.")
        await wait_for(lambda: rig.mic.idle, timeout=5)
        # 380 ms more, inside the open turn and over George: dipped, then a false alarm (its
        # decision at about 556 ms finds the detector in its silence from about 412 ms).
        await rig.play(tone(380, 8000) + quiet(400))
        await wait_for(lambda: rig.heard(), timeout=5)
        await asyncio.sleep(0.2)
        assert rig.levels() == [0.3, 1.0] and rig.of("interrupted") == []
        assert rig.of("user_speaking") == [True, False]  # one pair: the turn's
        kinds = [e[0] for e in rig.events if e[0] in ("user_speaking", "heard")]
        assert kinds == ["user_speaking", "heard", "user_speaking"]  # off only after the words
        assert rig.heard() == ["lights on in the kitchen please"]  # its words were kept
    finally:
        await rig.speaker.close()


async def test_a_decision_in_the_tail_after_a_piece_cuts_the_rest_of_that_turn():
    """R17: the decision lands in the tail after a piece has ended while the turn's next piece
    is still being made: `interrupted` follows `speaking off`, and that piece is never spoken.

    So that the outcome does not hang on a narrow wall-clock window between two separately paced
    streams (the sink and the microphone; Windows' 15.6 ms timer moves both), this rig's tail is
    four times talkover.TAIL_MS (1 s; with TAIL_MS = 0 it is 0 and the test fails) and the
    second piece is held 3 s."""
    from jarvis_voice_helper import talkover

    class SlowSecond(FakeTTS):
        async def run_tts(self, text, context_id):
            if self.sentences:
                await asyncio.sleep(3.0)  # the next piece is still being made
            async for frame in super().run_tts(text, context_id):
                yield frame

    rig = TalkRig(tts=SlowSecond(seconds=0.8))
    rig.speaker._voice._tail = 4 * talkover.TAIL_MS / 1000
    await rig.start(settings_with(talk_over=talk_over()))
    try:
        await rig.george_starts(6, "First piece.", "Second piece.")
        await wait_for(lambda: rig.of("speaking") == [True, False], timeout=5)
        ended = time.monotonic()  # the first piece has ended (0.8 s); its tail runs to 1.8 s
        # Speech fed from the piece's end: detected after 256 ms of it (in the tail: rule 1),
        # confirmed after 300 ms more, George stopped after 60 ms more: about 616 ms after the
        # end, about 384 ms before the tail runs out, about 1.6 s before the second piece could
        # start (3.0 s after the first was made), and wholly after `speaking off`.
        await rig.play(tone(1200, 12000) + quiet(300))
        await wait_for(lambda: rig.heard(), timeout=5)
        await asyncio.sleep(max(0.0, ended + 2.6 - time.monotonic()))  # past the second's start
        assert rig.of("interrupted") == [6]
        kinds = [(e[0], e[1]) for e in rig.events if e[0] in ("speaking", "interrupted")]
        assert kinds == [("speaking", True), ("speaking", False), ("interrupted", 6)]
        assert LEVELS[1] not in [peak(a) for _, a in rig.sink.chunks]  # never spoken
        assert rig.heard() == ["fresh words"]
        assert balanced(rig.of("user_speaking")) and len(rig.of("user_speaking")) == 2
        await rig.next_reply_is_at_full_volume(7)  # also: the gain is back at 1.0
        assert rig.of("interrupted") == [6]
    finally:
        await rig.speaker.close()


def hold_the_aggregator_at_the_stop(rig, until):
    """Hold the aggregator's task as it reaches the detector's stop (its own queued copy), as a
    slow scheduler might, until `until()` is true: the recogniser's tasks run on meanwhile with
    the upstream copy of the same stop. Forces the order; no timing decides it."""
    strategy = rig.speaker._hearing.talk_over
    original = strategy.process_frame

    async def process_frame(frame):
        if isinstance(frame, VADUserStoppedSpeakingFrame):
            await wait_for(until, timeout=5)
        await original(frame)

    strategy.process_frame = process_frame


async def test_a_cough_is_never_transcribed_even_if_the_aggregator_lags_behind_the_recogniser():
    rig = await TalkRig(tts=FakeTTS(seconds=1.0)).start(settings_with(talk_over=talk_over()))
    held = []

    def released():  # the aggregator is let go once the recogniser has had 0.3 s to act
        held.append(time.monotonic())
        return time.monotonic() - held[0] > 0.3

    hold_the_aggregator_at_the_stop(rig, released)
    try:
        await rig.george_starts(3, "First sentence.", "Second sentence.")
        await asyncio.sleep(0.2)
        await rig.play(tone(400, 12000) + quiet(600))
        await wait_for(lambda: rig.of("user_speaking") == [True, False], timeout=5)
        assert rig.recogniser.segments == [] and rig.recogniser.skipped_segments == 1
        await wait_for(lambda: rig.of("speaking") == [True, False] * 2, timeout=5)
        await rig.past_the_tail()  # real words, George silent and his tail over: rule 4
        await rig.play(tone(500, 4000) + quiet(300))
        await wait_for(lambda: rig.heard(), timeout=5)
        await asyncio.sleep(0.2)
        assert rig.heard() == ["lights on in the"]  # the cough's words went nowhere
        assert rig.recogniser.segments == [4000]
        assert rig.speaker._hearing.talk_over.stats["quiet_starts"] == 1  # rule 4, as meant
    finally:
        await rig.speaker.close()


async def test_a_cough_transcribed_past_the_bounded_wait_still_goes_nowhere(monkeypatch):
    # The recogniser waits at most VERDICT_WAIT_SECS for the rule's verdict; past that it
    # transcribes, and the text is dropped after: it reaches no turn, now or later.
    monkeypatch.setattr(hearing, "VERDICT_WAIT_SECS", 0.05)
    rig = await TalkRig(tts=FakeTTS(seconds=1.0)).start(settings_with(talk_over=talk_over()))
    hold_the_aggregator_at_the_stop(rig, lambda: rig.recogniser.segments)
    try:
        await rig.george_starts(3, "First sentence.", "Second sentence.")
        await asyncio.sleep(0.2)
        await rig.play(tone(400, 12000) + quiet(600))
        await wait_for(lambda: rig.of("user_speaking") == [True, False], timeout=5)
        assert rig.recogniser.segments == [12000]  # the recogniser won the race
        await wait_for(lambda: rig.of("speaking") == [True, False] * 2, timeout=5)
        await rig.past_the_tail()  # real words, George silent and his tail over: rule 4
        await rig.play(tone(500, 4000) + quiet(300))
        await wait_for(lambda: rig.heard(), timeout=5)
        await asyncio.sleep(0.2)
        assert rig.heard() == ["lights on in the"]  # "fresh words" (the cough) went nowhere
        assert balanced(rig.of("user_speaking")) and rig.of("interrupted") == []
        assert rig.speaker._hearing.talk_over.stats["quiet_starts"] == 1  # rule 4, as meant
    finally:
        await rig.speaker.close()


async def test_after_the_apps_stop_the_rule_never_counts_george_as_speaking_whatever_the_order():
    """The app's `stop` during the stop-fade: the rule does not take George for speaking (nothing
    is held, the gain is back at 1.0 for his next reply) even if the output takes the
    interruption only after the fade has ended (the order is forced). `interrupted` is still
    sent once (R33): the speech began over him."""
    settings = settings_with(talk_over=talk_over(stop_fade_ms=100))
    rig = await TalkRig(tts=FakeTTS(seconds=3.0)).start(settings)
    sink_process = rig.sink.process_frame
    keeper = rig.speaker._hearing.keeper

    async def late_interruption(frame, direction):
        if isinstance(frame, InterruptionFrame):  # held until the turn has started
            await wait_for(lambda: keeper.turn_open, timeout=5)
        await sink_process(frame, direction)

    rig.sink.process_frame = late_interruption
    try:
        await rig.george_starts(6, "A long sentence.")
        await asyncio.sleep(0.2)
        rig.mic.play(tone(1500, 12000) + quiet(300))
        await wait_for(lambda: 0.0 in rig.levels(), timeout=5)
        await rig.speaker.stop()
        await wait_for(lambda: rig.heard(), timeout=5)
        await wait_for(lambda: rig.of("speaking") == [True, False], timeout=5)
        await asyncio.sleep(0.2)
        # R33: the speech began over him, so it is reported, though the app had stopped him.
        assert rig.of("interrupted") == [6]
        assert rig.heard() == ["fresh words"] and balanced(rig.of("user_speaking"))
        await rig.next_reply_is_at_full_volume(7)
    finally:
        await rig.speaker.close()


async def test_a_chunk_that_slips_out_after_a_commit_in_the_tail_is_silent():
    """George is stopped in the tail after a piece (not sounding); the next piece's first chunk
    reaches the output before the interruption does (the order is forced). The gain is held
    until the output has taken the interruption, at 0 since nothing was sounding: that chunk
    is silent, not George at full volume."""
    from jarvis_voice_helper import talkover

    go = asyncio.Event()  # piece 2 is made only once George is being stopped

    class SecondOnCue(FakeTTS):
        async def run_tts(self, text, context_id):
            if self.sentences:
                await go.wait()
            async for frame in super().run_tts(text, context_id):
                yield frame

    tts = SecondOnCue(seconds=0.8)
    rig = TalkRig(tts=tts)
    rig.speaker._voice._tail = 4 * talkover.TAIL_MS / 1000  # as in the R17 test
    interrupted = rig.speaker.on_interrupted

    def on_interrupted(turn):
        interrupted(turn)
        go.set()

    rig.speaker.on_interrupted = on_interrupted
    tts_process = tts.process_frame
    mark: list[int] = []

    async def late_interruption(frame, direction):
        if isinstance(frame, InterruptionFrame) and not mark:
            mark.append(len(rig.sink.chunks))
            await wait_for(lambda: len(rig.sink.chunks) > mark[0], timeout=5)  # one more chunk
        await tts_process(frame, direction)

    tts.process_frame = late_interruption
    await rig.start(settings_with(talk_over=talk_over()))
    try:
        await rig.george_starts(6, "First piece.", "Second piece.")
        await wait_for(lambda: rig.of("speaking") == [True, False], timeout=5)
        await rig.play(tone(1200, 12000) + quiet(300))
        await wait_for(lambda: rig.heard(), timeout=5)
        assert rig.of("interrupted") == [6] and mark
        slipped = [peak(a) for _, a in rig.sink.chunks[mark[0] :]]
        assert slipped and set(slipped) == {0}, slipped  # out of the device: nothing
        await rig.next_reply_is_at_full_volume(7)
    finally:
        await rig.speaker.close()


# --- listen off, max turn ---------------------------------------------------------------------


async def test_listen_off_mid_turn_sends_nothing_later_and_carries_nothing_over():
    rig = await Rig().start(settings_with(listen_settings(end_of_turn_silence_ms=300)))
    try:
        rig.mic.play(tone(900, 4000))
        await wait_for(lambda: rig.of("user_speaking") == [True], timeout=5)
        await rig.speaker.listen(False)
        assert rig.of("user_speaking") == [True, False]
        await wait_for(lambda: rig.mic.idle, timeout=5)
        await asyncio.sleep(1.0)
        assert rig.heard() == []
        await rig.speaker.listen(True)
        await rig.play(tone(500, 12000) + quiet(500))
        await wait_for(lambda: rig.heard(), timeout=5)
        await asyncio.sleep(0.3)
        assert rig.heard() == ["fresh words"]
        assert 4000 not in rig.recogniser.segments  # the half-heard segment was never transcribed
    finally:
        await rig.speaker.close()


async def test_listen_off_and_on_again_while_still_talking_drops_the_old_turn():
    rig = await Rig().start(settings_with(listen_settings(end_of_turn_silence_ms=300)))
    try:
        # Words before the switch (level 4000), then, without a pause, words after it (12000).
        rig.mic.play(tone(700, 4000) + tone(900, 12000) + quiet(500))
        await wait_for(lambda: rig.of("user_speaking") == [True], timeout=5)
        await rig.speaker.listen(False)
        await asyncio.sleep(0.1)
        await rig.speaker.listen(True)  # the old turn is still open: it must not swallow the next
        await wait_for(lambda: rig.mic.idle, timeout=10)
        await wait_for(lambda: rig.heard(), timeout=5)
        await asyncio.sleep(0.3)
        assert rig.heard() == ["fresh words"]
        assert 4000 not in rig.recogniser.segments
        assert rig.recogniser.skipped_segments >= 1  # the old turn's segment was never transcribed
        speaking = rig.of("user_speaking")
        assert speaking.count(True) == speaking.count(False) == 2
    finally:
        await rig.speaker.close()


async def test_a_turn_longer_than_max_turn_s_is_ended_and_sent():
    rig = await Rig().start(settings_with(listen_settings(max_turn_s=1)))
    try:
        began = time.monotonic()
        rig.mic.play(tone(3000, 12000) + quiet(300))
        await wait_for(lambda: rig.heard(), timeout=5)
        assert time.monotonic() - began < 2.5  # before the person stopped talking
        assert rig.heard()[0] == "fresh words"
        await wait_for(lambda: rig.mic.idle, timeout=10)
        await asyncio.sleep(0.5)
        speaking = rig.of("user_speaking")
        assert speaking.count(True) == speaking.count(False)
    finally:
        await rig.speaker.close()


# --- logging ----------------------------------------------------------------------------------


async def test_heard_text_never_reaches_stderr():
    from jarvis_voice_helper.main import configure_logging

    phrase = "Zanzibar quokka umbrella"
    production, raw = io.StringIO(), []
    configure_logging(production)
    raw_id = logger.add(raw.append, level="TRACE")
    try:
        rig = await Rig(words={12000: phrase}).start()
        try:
            await rig.play(tone(400, 12000) + quiet(150))
            await wait_for(lambda: rig.heard(), timeout=5)
        finally:
            await rig.speaker.close()
    finally:
        logger.remove(raw_id)
    assert rig.heard() == [phrase]
    assert any(phrase in str(m) for m in raw), "the guard is only meaningful if DEBUG sees it"
    assert phrase not in production.getvalue()
    assert "Zanzibar" not in production.getvalue()


def test_a_transcription_log_line_from_pipecat_is_withheld():
    from jarvis_voice_helper.main import configure_logging

    out = io.StringIO()
    configure_logging(out)
    secret = "open the pod bay doors"
    frame = TranscriptionFrame(secret, "", "now")
    stt = logger.patch(lambda r: r.update(name="pipecat.services.whisper.stt"))
    agg = logger.patch(lambda r: r.update(name="pipecat.processors.aggregators.llm_response"))
    stt.debug(f"Transcription: [{secret}]")
    stt.warning(f"exception processing {frame}")
    agg.error(f"Something went wrong: {frame}")
    text = out.getvalue()
    assert secret not in text
    assert text.count("message withheld") == 2


@pytest.fixture
def stdlib_logging_restored():
    factory = logging.getLogRecordFactory()
    yield
    logging.setLogRecordFactory(factory)
    logging.disable(logging.NOTSET)


def test_no_stdlib_logger_can_emit_below_warning_or_carry_text(stdlib_logging_restored):
    from jarvis_voice_helper.main import configure_logging

    configure_logging(io.StringIO())
    secret = "what the person said"
    for name in ("faster_whisper", "ctranslate2", "some.other.library"):
        stream = io.StringIO()
        library = logging.getLogger(name)
        handler = logging.StreamHandler(stream)  # its own handler, as kokoro_onnx has
        library.addHandler(handler)
        library.setLevel(logging.DEBUG)
        try:
            library.debug(secret)
            library.info("Processing audio: %s", secret)
            library.warning("odd segment: %s", secret)
            library.error(secret, exc_info=ValueError(secret))
        finally:
            library.removeHandler(handler)
        written = stream.getvalue()
        assert secret not in written
        assert written.count("message withheld") == 2  # the warning and the error, nothing below


# --- starting -------------------------------------------------------------------------------


async def test_missing_whisper_files_raise_whisper_missing_before_any_device(tmp_path):
    (tmp_path / "config.json").write_text("{}")
    (tmp_path / "model.bin").write_bytes(b"x")  # tokenizer.json and vocabulary.txt are missing
    opened = []
    speaker = PipecatSpeaker(
        lambda on, turn: None,
        tts_factory=lambda _s: opened.append("tts") or FakeTTS(),
        sink_factory=lambda _s: opened.append("sink") or CollectingSink(),
        input_factory=lambda _s, _p: opened.append("input"),
    )
    with pytest.raises(WhisperMissing):
        await speaker.start(settings_with(listen_settings(whisper_path=str(tmp_path))))
    assert opened == []
    assert not (tmp_path / "tokenizer.json").exists()


def test_the_recogniser_is_whisper_from_the_local_folder_on_the_cpu(tmp_path, monkeypatch):
    import pipecat.services.whisper.stt as whisper_stt

    loads = []

    class FakeWhisperModel:
        def __init__(self, model, **kwargs):
            loads.append((model, kwargs))

    monkeypatch.setattr(whisper_stt, "WhisperModel", FakeWhisperModel)
    for name in hearing.WHISPER_FILES:
        (tmp_path / name).write_bytes(b"x")
    settings = settings_with(listen_settings(whisper_path=str(tmp_path)))
    stt = hearing.whisper_stt(settings, hearing.ListenGate())
    assert loads == [(str(tmp_path), {"device": "cpu", "compute_type": "int8"})]
    assert isinstance(stt, whisper_stt.WhisperSTTService)
    assert stt._settings.language == "en"
    assert stt._settings.no_speech_prob == hearing.NO_SPEECH_PROB
    assert stt.service_metadata_frame().ttfs_p99_latency == hearing.STT_P99_LATENCY_SECS


def test_a_recogniser_without_pipecats_speech_buffer_fails_the_build(tmp_path, monkeypatch):
    """The pre-roll is set on a private part of Pipecat 1.17.0: if an upgrade renames it, the
    build fails with PipecatChanged instead of quietly keeping Pipecat's 1 s buffer."""
    import pipecat.services.whisper.stt as whisper_stt

    class FakeWhisperModel:
        def __init__(self, model, **kwargs):
            pass

    init = SegmentedSTTService.__init__

    def without_buffer(self, *args, **kwargs):
        init(self, *args, **kwargs)
        del self._speech_buffer

    monkeypatch.setattr(whisper_stt, "WhisperModel", FakeWhisperModel)
    monkeypatch.setattr(SegmentedSTTService, "__init__", without_buffer)
    for name in hearing.WHISPER_FILES:
        (tmp_path / name).write_bytes(b"x")
    settings = settings_with(listen_settings(whisper_path=str(tmp_path)))
    with pytest.raises(hearing.PipecatChanged, match="_speech_buffer"):
        hearing.whisper_stt(settings, hearing.ListenGate())


def test_a_vad_without_pipecats_state_fails_the_build():
    """Talk-over reads the detector's private state to tell speech from a pause: without it,
    George could never be stopped, so the build fails with PipecatChanged instead."""

    class NoState(FakeVAD):
        def set_params(self, params):
            super().set_params(params)
            del self._vad_state

    with pytest.raises(hearing.PipecatChanged, match="_vad_state"):
        hearing.build_input(
            settings_with(talk_over=talk_over()),
            lambda _text: None,
            lambda _on: None,
            stt_factory=lambda _s, gate: hearing.gated(ScriptedRecogniser)(gate=gate),
            vad_factory=NoState,
        )


async def test_a_microphone_that_cannot_open_means_no_hearing_but_speech_works():
    events = []

    def no_mic(_settings, _params):
        raise NoInputDevice("cannot open the microphone (OSError)")

    speaker = PipecatSpeaker(
        lambda on, turn: events.append(on),
        tts_factory=lambda _s: FakeTTS(seconds=0.2),
        sink_factory=lambda _s: CollectingSink(),
        input_factory=no_mic,
        stt_factory=lambda _s, gate: hearing.gated(ScriptedRecogniser)(gate=gate),
        vad_factory=FakeVAD,
    )
    await speaker.start(settings_with())
    try:
        assert speaker.listens is False
        assert speaker.input_problem == "cannot open the microphone (OSError)"
        await speaker.listen(True)  # harmless
        await speaker.say(1, "Still talking.")
        await wait_for(lambda: events == [True, False], timeout=5)
    finally:
        await speaker.close()


def _fake_pyaudio(monkeypatch, open_error=None):
    opened = []

    class FakePyAudio:
        def open(self, **kwargs):
            opened.append(kwargs)
            if open_error and kwargs.get("input"):
                raise open_error
            return types.SimpleNamespace(close=lambda: None)

        def terminate(self):
            pass

    fake = types.ModuleType("pyaudio")
    fake.PyAudio = FakePyAudio
    fake.paInt16 = 8
    monkeypatch.setitem(sys.modules, "pyaudio", fake)
    return opened


def test_the_local_microphone_failing_to_open_raises_no_input_device(monkeypatch):
    from jarvis_voice_helper.pipeline import local_input

    opened = _fake_pyaudio(monkeypatch, OSError("no microphone"))
    params = hearing.input_params(hearing.ListenGate())
    settings = settings_with(listen_settings(input_device=3))
    with pytest.raises(NoInputDevice):
        local_input(settings, params)
    assert opened and opened[0]["input_device_index"] == 3 and opened[0]["rate"] == RATE
    sys.modules.pop("pipecat.transports.local.audio", None)


def test_the_local_microphone_reads_16_khz_through_the_gate(monkeypatch):
    from jarvis_voice_helper.pipeline import local_input

    _fake_pyaudio(monkeypatch)
    gate = hearing.ListenGate()
    mic = local_input(settings_with(listen_settings(input_device=2)), hearing.input_params(gate))
    try:
        assert mic._params.audio_in_filter is gate
        assert mic._params.input_device_index == 2
        assert mic._params.audio_in_sample_rate == RATE and mic._params.audio_in_enabled
    finally:
        sys.modules.pop("pipecat.transports.local.audio", None)


def test_the_hearing_stack_is_not_imported_with_the_modules():
    import subprocess

    code = (
        "import sys, jarvis_voice_helper.main, jarvis_voice_helper.pipeline, "
        "jarvis_voice_helper.selftest\n"
        "heavy = ['faster_whisper', 'ctranslate2', 'pipecat.services.whisper.stt', "
        "'pipecat.audio.vad.silero', 'pipecat.audio.turn.smart_turn.local_smart_turn_v3', "
        "'jarvis_voice_helper.hearing']\n"
        "loaded = [m for m in heavy if m in sys.modules]\n"
        "assert not loaded, loaded"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False, timeout=60
    )
    assert done.returncode == 0, done.stderr


# --- the self-test ----------------------------------------------------------------------------


def _selftest_listen(tmp_path, words, capsys):
    from jarvis_voice_helper import selftest

    code = selftest.run_listen(
        "m",
        "v",
        str(tmp_path),
        tts_factory=lambda _s: FakeTTS(seconds=1.0, scale=1.0),
        stt_factory=lambda _s, gate: hearing.gated(ScriptedRecogniser)(gate=gate, words=words),
        vad_factory=FakeVAD,
        listen=listen_settings(whisper_path=str(tmp_path)),
    )
    return code, capsys.readouterr().err


def test_selftest_listen_passes_when_the_phrase_is_heard(tmp_path, capsys):
    words = {lv: "The lighthouse keeper climbed the STAIRS." for lv in (3000, 6000, 9000)}
    code, err = _selftest_listen(tmp_path, words, capsys)
    assert code == 0, err
    assert "heard_ms=" in err and "turn_started=yes" in err and "turn_ended=yes" in err
    assert "lighthouse" not in err.lower()


def test_selftest_listen_fails_when_the_words_are_wrong_and_says_where(tmp_path, capsys):
    words = {lv: "the lighthouse keeper" for lv in (3000, 6000, 9000)}
    code, err = _selftest_listen(tmp_path, words, capsys)
    assert code == 1
    assert "words_ok=no" in err and "frames_fed=" in err
    assert "lighthouse" not in err.lower()


def test_selftest_listen_fails_when_nothing_is_heard(tmp_path, capsys):
    code, err = _selftest_listen(tmp_path, {}, capsys)
    assert code == 1
    assert "turn_started=yes" in err and "heard=no" in err


def _lines(err: str) -> dict[str, str]:
    return {
        line.split("case=")[1].split()[0]: line
        for line in err.splitlines()
        if line.startswith("selftest-listen: case=")
    }


def test_selftest_listen_runs_a_plain_and_a_talk_over_case_and_prints_numbers_only(
    tmp_path, capsys
):
    words = {lv: "The lighthouse keeper climbed the STAIRS." for lv in (3000, 6000, 9000)}
    code, err = _selftest_listen(tmp_path, words, capsys)
    assert code == 0, err
    lines = _lines(err)
    assert set(lines) == {"plain", "talk-over"}
    assert "interrupted=no" in lines["plain"] and "words_ok=yes" in lines["plain"]
    talk = lines["talk-over"]
    assert "stage=done" in talk and "interrupted=yes interruptions=1" in talk
    assert "words_ok=yes" in talk and "turns=1" in talk
    stop_ms = int(talk.split("stop_ms=")[1].split()[0])
    dip_ms = int(talk.split("dip_ms=")[1].split()[0])
    assert 0 < dip_ms < stop_ms
    assert "lighthouse" not in err.lower()


def test_selftest_listen_prints_each_line_as_its_case_ends_with_talk_over_off_then_on(
    tmp_path, capsys
):
    """R16: the plain case runs Task 4's path (talk-over off), the talk-over case runs with it
    on, one speaker after the other; the plain line is out before the second speaker is built."""
    from jarvis_voice_helper import selftest

    words = {lv: "The lighthouse keeper climbed the STAIRS." for lv in (3000, 6000, 9000)}
    built, err_so_far = [], []

    def stt_factory(settings, gate):
        err_so_far.append(capsys.readouterr().err)
        built.append(settings.talk_over.enabled)
        return hearing.gated(ScriptedRecogniser)(gate=gate, words=words)

    code = selftest.run_listen(
        "m",
        "v",
        str(tmp_path),
        tts_factory=lambda _s: FakeTTS(seconds=1.0, scale=1.0),
        stt_factory=stt_factory,
        vad_factory=FakeVAD,
        listen=listen_settings(whisper_path=str(tmp_path)),
    )
    err = "".join(err_so_far) + capsys.readouterr().err
    assert code == 0, err
    assert built == [False, True]  # the plain speaker had talk-over off, the second on
    assert "case=plain stage=done" in err_so_far[1]  # printed before the second was built
    assert "case=talk-over" not in err_so_far[1]
    assert "case=talk-over stage=done" in err


def test_selftest_listen_skips_the_talk_over_case_when_the_plain_case_fails(tmp_path, capsys):
    from jarvis_voice_helper import selftest

    words = {lv: "the lighthouse keeper" for lv in (3000, 6000, 9000)}  # "stairs" missing
    built = []

    def stt_factory(settings, gate):
        built.append(settings.talk_over.enabled)
        return hearing.gated(ScriptedRecogniser)(gate=gate, words=words)

    code = selftest.run_listen(
        "m",
        "v",
        str(tmp_path),
        tts_factory=lambda _s: FakeTTS(seconds=1.0, scale=1.0),
        stt_factory=stt_factory,
        vad_factory=FakeVAD,
        listen=listen_settings(whisper_path=str(tmp_path)),
    )
    err = capsys.readouterr().err
    assert code == 1 and built == [False]  # the talk-over speaker was never built
    lines = _lines(err)
    assert "words_ok=no" in lines["plain"]
    assert "stage=not_started" in lines["talk-over"]
    assert err.index("case=plain") < err.index("case=talk-over")


def test_selftest_listen_fails_when_george_is_not_stopped(tmp_path, capsys):
    """George's sentence (0.1 s) ends before the speech: heard, but nothing interrupted."""
    from jarvis_voice_helper import selftest

    words = {lv: "The lighthouse keeper climbed the STAIRS." for lv in (3000, 6000, 9000)}
    # George speaks 0.1 s: the phrase (fed 0.3 s after his start) is detected at about 0.556 s,
    # about 206 ms after his tail (0.35 s), so it always takes rule 4.
    voices = iter([FakeTTS(seconds=s, scale=1.0) for s in (1.0, 1.0, 0.1)])
    code = selftest.run_listen(
        "m",
        "v",
        str(tmp_path),
        # the phrase, the plain case's voice (silent), then George's sentence
        tts_factory=lambda _s: next(voices),
        stt_factory=lambda _s, gate: hearing.gated(ScriptedRecogniser)(gate=gate, words=words),
        vad_factory=FakeVAD,
        listen=listen_settings(whisper_path=str(tmp_path)),
    )
    err = capsys.readouterr().err
    assert code == 1
    lines = _lines(err)
    assert "words_ok=yes" in lines["plain"]
    assert "interrupted=no" in lines["talk-over"] and "words_ok=yes" in lines["talk-over"]
    assert "stopped 0 times" in err


# --- real speech detection and end of turn ----------------------------------------------------


@pytest.mark.needs_kokoro
@pytest.mark.skipif(
    not (os.environ.get("JARVIS_KOKORO_MODEL") and os.environ.get("JARVIS_KOKORO_VOICES")),
    reason="JARVIS_KOKORO_MODEL/VOICES not set",
)
def test_real_silero_and_smart_turn_find_one_finished_turn_in_georges_voice(tmp_path, capsys):
    """Kokoro speech at 16 kHz through the real Silero VAD and Smart Turn v3, fake recogniser."""
    from jarvis_voice_helper import selftest

    class CountingRecogniser(ScriptedRecogniser):
        async def run_stt(self, audio):
            self.segments.append(len(audio) // 2 * 1000 // RATE)  # segment length in ms
            yield TranscriptionFrame("the lighthouse keeper climbed the stairs", "", "now")

    made = []

    def stt_factory(_s, gate):
        made.append(hearing.gated(CountingRecogniser)(gate=gate))
        return made[-1]  # a fresh one for each case's pipeline; made[0] is the plain case's

    code = selftest.run_listen(
        os.environ["JARVIS_KOKORO_MODEL"],
        os.environ["JARVIS_KOKORO_VOICES"],
        str(tmp_path),
        stt_factory=stt_factory,
    )
    err = capsys.readouterr().err
    print(err, f"segments_ms={made[0].segments}", file=sys.__stderr__)
    assert code == 0, err
    assert "turn_started=yes" in err and "turn_ended=yes" in err and "turns=1" in err
    assert len(made[0].segments) >= 1


@pytest.mark.needs_kokoro
@pytest.mark.skipif(
    not (os.environ.get("JARVIS_KOKORO_MODEL") and os.environ.get("JARVIS_KOKORO_VOICES")),
    reason="JARVIS_KOKORO_MODEL/VOICES not set",
)
def test_real_silero_and_smart_turn_stop_george_when_talked_over(tmp_path, capsys):
    """The self-test's talk-over case with real Kokoro, Silero and Smart Turn, fake recogniser:
    George is stopped once, and the segment handed to the recogniser starts before the stop."""
    from jarvis_voice_helper import selftest

    class CountingRecogniser(ScriptedRecogniser):
        async def run_stt(self, audio):
            self.segments.append(len(audio) // 2 * 1000 // RATE)  # segment length in ms
            yield TranscriptionFrame("the lighthouse keeper climbed the stairs", "", "now")

    made = []

    def stt_factory(_s, gate):
        made.append(hearing.gated(CountingRecogniser)(gate=gate))
        return made[-1]

    code = selftest.run_listen(
        os.environ["JARVIS_KOKORO_MODEL"],
        os.environ["JARVIS_KOKORO_VOICES"],
        str(tmp_path),
        stt_factory=stt_factory,
    )
    err = capsys.readouterr().err
    print(err, f"segments_ms={[m.segments for m in made]}", file=sys.__stderr__)
    assert code == 0, err
    talk = _lines(err)["talk-over"]
    assert "interrupted=yes interruptions=1" in talk and "turns=1" in talk
    stop_ms = int(talk.split("stop_ms=")[1].split()[0])
    assert 0 < stop_ms < 2000
    # One speaker per case: the talk-over segment, begun at the detector's start with its
    # pre-roll, holds the whole phrase, as the plain case's does (not just what followed the stop).
    plain, talk = made
    assert len(plain.segments) == 1 and len(talk.segments) == 1
    assert talk.segments[0] >= plain.segments[0] - 100
