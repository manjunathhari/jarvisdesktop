"""Self-tests: speak one fixed phrase with the real voice into a WAV file and check it is audible
(`--selftest`); hear a synthesised phrase through the listening pipeline, first on its own and
then spoken over George (talk-over), with no sound device (`--selftest-listen`)."""

import array
import asyncio
import sys
import time
import wave
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from pipecat.frames.frames import Frame, TTSAudioRawFrame, TTSSpeakFrame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.workers.runner import WorkerRunner

from jarvis_voice_helper.pipeline import build_pipeline, kokoro_tts
from jarvis_voice_helper.protocol import (
    ListenSettings,
    ModelMissing,
    Settings,
    TalkOverSettings,
    WhisperMissing,
)

PHRASE = "Good evening, Manj. All systems are ready."
LISTEN_PHRASE = "The lighthouse keeper climbed the stairs."
LISTEN_WORDS = ("lighthouse", "stairs")
LEAD_IN_MS = 500  # silence before the phrase, as a microphone would give
HEARD_WAIT_SECS = 60.0  # after the phrase has been fed; the CI step allows 120 s in all
# One piece (no more words than the first-chunk limit), long enough that George is still
# speaking when the decision to stop him falls: about 3 s against about 1 s.
TALK_OVER_REPLY = "Please wait while I read out the whole of this long sentence."
TALK_OVER_AFTER_SECS = 0.3  # George has been speaking this long when the phrase starts
SPEAK_WAIT_SECS = 60.0  # for George's first sound (the voice makes the sentence first)
AUDIBLE = 100  # a written chunk with a sample above this is sound (full scale 32767)
VOICE = "bm_george"
MIN_SECONDS = 1.5
MIN_PEAK = 0.05


class AudioCollector(FrameProcessor):
    """Takes the place of the sound output: keeps the audio and passes every frame on."""

    def __init__(self):
        super().__init__()
        self.rates: set[int] = set()
        self.pcm = bytearray()

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, TTSAudioRawFrame):
            self.rates.add(frame.sample_rate)
            self.pcm += frame.audio
        await self.push_frame(frame, direction)


async def _speak(tts: FrameProcessor, phrase: str = PHRASE) -> AudioCollector:
    collector = AudioCollector()
    worker = build_pipeline(tts, collector)
    await worker.queue_frame(TTSSpeakFrame(phrase))
    await worker.stop_when_done()
    runner = WorkerRunner(handle_sigint=False)
    await runner.add_workers(worker)
    await runner.run()
    return collector


def _fail(why: str) -> int:
    print(f"selftest failed: {why}", file=sys.stderr)
    return 1


def run(
    out_wav: Path,
    model_path: str | Path,
    voices_path: str | Path,
    tts_factory: Callable[[Settings], FrameProcessor] = kokoro_tts,
    require_audio_lib: bool = False,
) -> int:
    """Speak PHRASE to `out_wav` (16-bit mono). Returns 0 if audible and long enough, else 1.

    With `require_audio_lib` it also fails if the sound library (pyaudio) cannot be imported; it
    only imports the module and never opens a device.
    """
    if require_audio_lib:
        try:
            import pyaudio  # noqa: F401
        except ImportError as exc:
            return _fail(f"the sound library (pyaudio) cannot be imported: {exc}")
    settings = Settings(VOICE, 1.0, str(model_path), str(voices_path), None)
    try:
        tts = tts_factory(settings)
        collector = asyncio.run(_speak(tts))
    except ModelMissing as exc:
        return _fail(str(exc))
    except Exception as exc:
        return _fail(f"{type(exc).__name__} while speaking")

    if not collector.pcm:
        return _fail("no audio was produced")
    if len(collector.rates) != 1:
        return _fail(f"audio frames carry different sample rates: {sorted(collector.rates)}")
    (rate,) = collector.rates
    pcm = bytes(collector.pcm[: len(collector.pcm) // 2 * 2])  # 16-bit little-endian
    samples = array.array("h")
    samples.frombytes(pcm)
    if sys.byteorder == "big":
        samples.byteswap()

    out_wav = Path(out_wav)
    with wave.open(str(out_wav), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(pcm)

    seconds = len(samples) / rate
    peak = max(abs(v) for v in samples) / 32768
    print(f"selftest: {seconds:.2f} s, peak {peak:.3f}, wrote {out_wav}", file=sys.stderr)
    if seconds <= MIN_SECONDS:
        return _fail(f"audio is {seconds:.2f} s, needs more than {MIN_SECONDS} s")
    if peak <= MIN_PEAK:
        return _fail(f"peak level is {peak:.3f}, needs more than {MIN_PEAK}")
    return 0


class _Listening:
    """What happened while listening, as numbers and stage names only (never the text)."""

    def __init__(self, case: str = "plain"):
        self.case = case
        self.stage = "start"
        self.interruptions = 0
        self.phrase_at: float | None = None  # the fed phrase's first sample
        self.dip_at: float | None = None
        self.fade_at: float | None = None  # the stop-fade began
        self.interrupted_at: float | None = None
        self.quiet_at: float | None = None  # the end of George's last audible chunk
        self.audio_ms = 0
        self.turns_started = 0
        self.turns_ended = 0
        self.heard: list[str] = []
        self.heard_at: float | None = None
        self.speech_end_at: float | None = None
        self.frames_fed = 0
        self.sound_frames = 0

    def line(self) -> str:
        heard_ms = (
            int((self.heard_at - self.speech_end_at) * 1000)
            if self.heard_at is not None and self.speech_end_at is not None
            else -1
        )
        text = " ".join(self.heard).lower()
        ok = all(word in text for word in LISTEN_WORDS)
        yes = {True: "yes", False: "no"}

        def since_phrase(at: float | None) -> int:
            if at is None or self.phrase_at is None:
                return -1
            return int((at - self.phrase_at) * 1000)

        return (
            f"selftest-listen: case={self.case} stage={self.stage} audio_ms={self.audio_ms} "
            f"frames_fed={self.frames_fed} sound_frames={self.sound_frames} "
            f"turn_started={yes[self.turns_started > 0]} turn_ended={yes[self.turns_ended > 0]} "
            f"turns={self.turns_started} interrupted={yes[self.interruptions > 0]} "
            f"interruptions={self.interruptions} dip_ms={since_phrase(self.dip_at)} "
            f"fade_ms={since_phrase(self.fade_at)} stop_ms={since_phrase(self.quiet_at)} "
            f"interrupted_ms={since_phrase(self.interrupted_at)} heard={yes[bool(self.heard)]} "
            f"heard_ms={heard_ms} words={len(text.split())} words_ok={yes[ok]}"
        )

    @property
    def passed(self) -> bool:
        text = " ".join(self.heard).lower()
        words = all(word in text for word in LISTEN_WORDS)
        if self.case == "talk-over":
            return words and self.interruptions == 1
        return words


async def _hear_both(
    pcm16: bytes,
    settings: Settings,
    plain: _Listening,
    talk: _Listening,
    factories: dict,
    tts_factory: Callable[[Settings], FrameProcessor],
) -> None:
    """One speaker, as the helper runs it (null output, file-backed microphone, talk-over on).
    The plain case: George silent, the phrase is fed after a lead-in. The talk-over case: George
    speaks a long sentence and the phrase is fed over him; it passes if he is stopped once
    (`interrupted`) and the phrase is heard."""
    from jarvis_voice_helper import hearing
    from jarvis_voice_helper.pipeline import PipecatSpeaker, null_output

    mics: list = []
    case = [plain]  # the case the events belong to

    def on_user_speaking(on: bool) -> None:
        if on:
            case[0].turns_started += 1
        else:
            case[0].turns_ended += 1

    def on_heard(text: str) -> None:
        case[0].heard.append(text)
        if case[0].heard_at is None:
            case[0].heard_at = time.monotonic()

    def on_interrupted(_turn: int) -> None:
        case[0].interruptions += 1
        if case[0].interrupted_at is None:
            case[0].interrupted_at = time.monotonic()

    def sink_factory(s: Settings) -> FrameProcessor:
        out = null_output(s)
        write = out.write_audio_frame

        async def write_audio_frame(frame) -> bool:  # given what the device would be given
            if any(abs(v) > AUDIBLE for v in memoryview(frame.audio).cast("h")):
                case[0].quiet_at = time.monotonic() + len(frame.audio) / 2 / 24000
            return await write(frame)

        out.write_audio_frame = write_audio_frame
        return out

    def input_factory(_s: Settings, params) -> FrameProcessor:
        mics.append(hearing.PcmInput(params))
        return mics[0]

    speaking: list[bool] = []
    speaker = PipecatSpeaker(
        lambda on, _turn: speaking.append(on),
        on_heard=on_heard,
        on_user_speaking=on_user_speaking,
        on_interrupted=on_interrupted,
        tts_factory=tts_factory,
        sink_factory=sink_factory,
        input_factory=input_factory,
        **factories,
    )
    gain = speaker._gain
    set_target = gain.set_target

    def watch_gain(level: float, fade_ms: int) -> None:
        if 0.0 < level < 1.0 and case[0].dip_at is None:
            case[0].dip_at = time.monotonic()
        if level == 0.0 and case[0].fade_at is None:
            case[0].fade_at = time.monotonic()
        set_target(level, fade_ms)

    gain.set_target = watch_gain

    async def until(done: Callable[[], bool], secs: float) -> bool:
        deadline = time.monotonic() + secs
        while time.monotonic() < deadline and not done():
            await asyncio.sleep(0.01)
        return done()

    def turn_over() -> bool:  # `heard` comes before `user_speaking off`
        return 0 < case[0].turns_started == case[0].turns_ended

    async def feed(audio: bytes) -> None:
        state, mic = case[0], mics[0]
        frames, sounds = mic.frames_fed, mic.sound_frames_fed
        state.stage = "feed"
        mic.play(audio)
        while not mic.idle:
            await asyncio.sleep(0.01)
            state.frames_fed, state.sound_frames = (
                mic.frames_fed - frames,
                mic.sound_frames_fed - sounds,
            )
        state.phrase_at = mic.first_sound_at
        state.speech_end_at = time.monotonic()

    try:
        plain.stage = "load"
        await speaker.start(settings)
        if not speaker.listens:
            raise RuntimeError("the speaker does not listen")
        await speaker.listen(True)

        total = len(pcm16) // 2 // (hearing.SAMPLE_RATE * hearing.CHUNK_MS // 1000)
        await feed(bytes(hearing.SAMPLE_RATE * LEAD_IN_MS // 1000 * 2) + pcm16)
        plain.stage = "wait_turn_end"
        await until(lambda: bool(plain.heard) and turn_over(), HEARD_WAIT_SECS)
        await asyncio.sleep(0.5)  # a moment more, so a second (wrong) turn would show
        plain.stage = "done" if plain.heard else "wait_turn_end"
        if total and plain.sound_frames < total:
            plain.stage = "feed"

        case[0] = talk
        talk.stage = "speak"
        await speaker.say(1, TALK_OVER_REPLY)
        if not await until(lambda: True in speaking, SPEAK_WAIT_SECS):
            return
        await asyncio.sleep(TALK_OVER_AFTER_SECS)
        talk.quiet_at = None  # from here on: when George went quiet
        await feed(pcm16)
        # The decision falls while the phrase is fed; a turn over without it means none.
        talk.stage = "wait_interrupt"
        if not await until(lambda: talk.interruptions > 0 or turn_over(), HEARD_WAIT_SECS):
            return
        talk.stage = "wait_turn_end"
        await until(turn_over, HEARD_WAIT_SECS)
        await asyncio.sleep(0.5)
        talk.stage = "done" if talk.heard else "wait_turn_end"
    finally:
        await speaker.close()


def _lines_out(*states: _Listening) -> None:
    for state in states:
        print(state.line(), file=sys.stderr)


def run_listen(
    model_path: str | Path,
    voices_path: str | Path,
    whisper_path: str | Path,
    *,
    tts_factory: Callable[[Settings], FrameProcessor] = kokoro_tts,
    stt_factory: Callable | None = None,
    vad_factory: Callable | None = None,
    turn_analyzer_factory: Callable | None = None,
    listen: ListenSettings | None = None,
) -> int:
    """Speak LISTEN_PHRASE with the real voice, resample it to 16 kHz and feed it, from a
    file-backed microphone, through the same VAD, Whisper and turn pipeline the helper uses:
    first on its own (case plain), then over George speaking on the null output with talk-over
    on (case talk-over). Exits 0 only if both cases hear LISTEN_WORDS and the second stops
    George once. Needs no sound device. Prints one line of numbers and stage names per case to
    stderr, never what was heard."""
    from pipecat.audio.utils import create_file_resampler

    from jarvis_voice_helper import hearing

    state, talk = _Listening(), _Listening("talk-over")
    talk.stage = "not_started"
    listen = listen or ListenSettings(enabled=True, whisper_path=str(whisper_path))
    settings = Settings(VOICE, 1.0, str(model_path), str(voices_path), None, listen=listen)
    factories = {
        name: f
        for name, f in (
            ("stt_factory", stt_factory),
            ("vad_factory", vad_factory),
            ("turn_analyzer_factory", turn_analyzer_factory),
        )
        if f is not None
    }
    try:
        state.stage = "whisper_files"
        if stt_factory is None:
            hearing.check_whisper(listen.whisper_path)
        state.stage = "synthesise"
        collector = asyncio.run(_speak(tts_factory(settings), LISTEN_PHRASE))
        if not collector.pcm or len(collector.rates) != 1:
            raise RuntimeError("no single-rate audio was produced")
        (rate,) = collector.rates
        state.stage = "resample"
        pcm = bytes(collector.pcm[: len(collector.pcm) // 2 * 2])
        pcm16 = asyncio.run(create_file_resampler().resample(pcm, rate, hearing.SAMPLE_RATE))
        state.audio_ms = talk.audio_ms = len(pcm16) // 2 * 1000 // hearing.SAMPLE_RATE
        talk_settings = replace(settings, talk_over=TalkOverSettings(enabled=True))
        asyncio.run(_hear_both(pcm16, talk_settings, state, talk, factories, tts_factory))
    except (ModelMissing, WhisperMissing) as exc:
        _lines_out(state, talk)
        return _fail(f"{exc} (stage {state.stage})")
    except Exception as exc:
        _lines_out(state, talk)
        failed = talk if talk.stage != "not_started" else state
        return _fail(f"{type(exc).__name__} at stage {failed.stage} ({failed.case})")
    _lines_out(state, talk)
    if not state.heard:
        return _fail(f"nothing was heard (stage {state.stage})")
    if not state.passed:
        return _fail("the heard text does not hold the expected words")
    if talk.interruptions != 1:
        return _fail(f"talk-over: George was stopped {talk.interruptions} times, not once")
    if not talk.heard:
        return _fail(f"talk-over: nothing was heard over George (stage {talk.stage})")
    if not talk.passed:
        return _fail("talk-over: the heard text does not hold the expected words")
    return 0
