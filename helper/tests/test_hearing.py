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
from pipecat.audio.vad.vad_analyzer import VADAnalyzer, VADParams
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    InputAudioRawFrame,
    LLMContextFrame,
    LLMContextUserTurnFrame,
    TranscriptionFrame,
)
from pipecat.services.stt_service import SegmentedSTTService
from test_pipeline import CollectingSink, FakeTTS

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

    def __init__(self, words=None, **kwargs):
        super().__init__(ttfs_p99_latency=0.3, **kwargs)
        self.words = WORDS if words is None else words
        self.segments: list[int] = []  # peak of each segment transcribed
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

    def __init__(self, tts=None, words=None):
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
            self.recogniser = hearing.gated(ScriptedRecogniser)(gate=gate, words=self.words)
            return self.recogniser

        self.speaker = PipecatSpeaker(
            lambda on, turn: self.events.append(("speaking", on)),
            on_heard=lambda text: self.events.append(("heard", text)),
            on_user_speaking=lambda on: self.events.append(("user_speaking", on)),
            tts_factory=lambda _s: self.tts,
            sink_factory=lambda _s: self.sink,
            input_factory=input_factory,
            stt_factory=stt_factory,
            vad_factory=FakeVAD,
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
    try:
        await rig.play(tone(400, 12000) + quiet(150))
        await wait_for(lambda: rig.heard(), timeout=5)
        await rig.speaker.say(1, "Done.")
        await wait_for(lambda: (False) in rig.of("speaking"), timeout=5)
    finally:
        await rig.speaker.close()
    leaked = {LLMContextFrame, LLMContextUserTurnFrame, InputAudioRawFrame, TranscriptionFrame}
    assert not leaked & set(seen)
    assert rig.heard() == ["fresh words"]


# --- George's own voice -----------------------------------------------------------------------


async def test_speech_while_george_speaks_is_ignored_without_talk_over():
    # talk_over.enabled is true here and must make no difference in this task.
    settings = settings_with(talk_over=TalkOverSettings(enabled=True))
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
        while time.monotonic() < mute._stopped_at + 0.1:
            await asyncio.sleep(0.005)
        # 280 ms of sound from 100 ms after George: only its last 130 ms are after the 250 ms
        # tail, less than the 8 x 32 ms VAD frames speech detection needs (a frame partly holding
        # sound counts, so a turn needs more than about 224 ms after the tail: the sound may start
        # up to about 94 ms late). Without the tail all 280 ms count, and it would be a turn.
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
        return made[0]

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
