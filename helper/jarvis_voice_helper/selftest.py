"""Self-tests: speak one fixed phrase with the real voice into a WAV file and check it is audible
(`--selftest`); hear a synthesised phrase through the listening pipeline (`--selftest-listen`)."""

import array
import asyncio
import sys
import time
import wave
from collections.abc import Callable
from pathlib import Path

from pipecat.frames.frames import Frame, TTSAudioRawFrame, TTSSpeakFrame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.workers.runner import WorkerRunner

from jarvis_voice_helper.pipeline import build_pipeline, kokoro_tts
from jarvis_voice_helper.protocol import ListenSettings, ModelMissing, Settings, WhisperMissing

PHRASE = "Good evening, Manj. All systems are ready."
LISTEN_PHRASE = "The lighthouse keeper climbed the stairs."
LISTEN_WORDS = ("lighthouse", "stairs")
LEAD_IN_MS = 500  # silence before the phrase, as a microphone would give
HEARD_WAIT_SECS = 60.0  # after the phrase has been fed; the CI step allows 120 s in all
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

    def __init__(self):
        self.stage = "start"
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
        return (
            f"selftest-listen: stage={self.stage} audio_ms={self.audio_ms} "
            f"frames_fed={self.frames_fed} sound_frames={self.sound_frames} "
            f"turn_started={yes[self.turns_started > 0]} turn_ended={yes[self.turns_ended > 0]} "
            f"turns={self.turns_started} heard={yes[bool(self.heard)]} heard_ms={heard_ms} "
            f"words={len(text.split())} words_ok={yes[ok]}"
        )

    @property
    def passed(self) -> bool:
        text = " ".join(self.heard).lower()
        return all(word in text for word in LISTEN_WORDS)


async def _hear(pcm16: bytes, settings: Settings, state: _Listening, factories: dict) -> None:
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.pipeline.worker import PipelineParams, PipelineWorker

    from jarvis_voice_helper import hearing

    def on_user_speaking(on: bool) -> None:
        if on:
            state.turns_started += 1
        else:
            state.turns_ended += 1

    def on_heard(text: str) -> None:
        state.heard.append(text)
        if state.heard_at is None:
            state.heard_at = time.monotonic()

    state.stage = "load"
    parts = hearing.build_input(settings, on_heard, on_user_speaking, **factories)
    mic = hearing.PcmInput(parts.input_params)
    worker = PipelineWorker(
        Pipeline([mic, *parts.processors]),
        params=PipelineParams(audio_in_sample_rate=hearing.SAMPLE_RATE),
        enable_rtvi=False,
        enable_turn_tracking=False,
        idle_timeout_secs=None,
        cancel_on_idle_timeout=False,
    )
    started = asyncio.Event()

    @worker.event_handler("on_pipeline_started")
    async def _on_started(_worker, _frame):
        started.set()

    runner = WorkerRunner(handle_sigint=False)
    await runner.add_workers(worker)
    task = asyncio.create_task(runner.run())
    try:
        state.stage = "start"
        await asyncio.wait_for(started.wait(), 60)
        await parts.listen(True)
        state.stage = "feed"
        total = len(pcm16) // 2 // (hearing.SAMPLE_RATE * hearing.CHUNK_MS // 1000)
        mic.play(bytes(hearing.SAMPLE_RATE * LEAD_IN_MS // 1000 * 2) + pcm16)
        while not mic.idle:
            await asyncio.sleep(0.01)
            state.frames_fed, state.sound_frames = mic.frames_fed, mic.sound_frames_fed
        state.speech_end_at = time.monotonic()
        state.stage = "wait_turn_end"
        deadline = state.speech_end_at + HEARD_WAIT_SECS
        while time.monotonic() < deadline and not (state.heard and state.turns_ended):
            await asyncio.sleep(0.02)
        # A moment more, so a second (wrong) turn would show in the counts.
        await asyncio.sleep(0.5)
        state.frames_fed, state.sound_frames = mic.frames_fed, mic.sound_frames_fed
        state.stage = "done" if state.heard else "wait_turn_end"
        if total and state.sound_frames < total:
            state.stage = "feed"
    finally:
        parts.closing = True
        await worker.cancel()
        try:
            await asyncio.wait_for(task, 10)
        except (TimeoutError, asyncio.CancelledError):
            task.cancel()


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
    file-backed microphone, through the same VAD, Whisper and turn pipeline the helper uses.
    Exits 0 only if the heard text holds LISTEN_WORDS. Needs no sound device. Prints numbers and
    stage names to stderr, never what was heard."""
    from pipecat.audio.utils import create_file_resampler

    from jarvis_voice_helper import hearing

    state = _Listening()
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
        state.audio_ms = len(pcm16) // 2 * 1000 // hearing.SAMPLE_RATE
        asyncio.run(_hear(pcm16, settings, state, factories))
    except (ModelMissing, WhisperMissing) as exc:
        print(state.line(), file=sys.stderr)
        return _fail(f"{exc} (stage {state.stage})")
    except Exception as exc:
        print(state.line(), file=sys.stderr)
        return _fail(f"{type(exc).__name__} at stage {state.stage}")
    print(state.line(), file=sys.stderr)
    if not state.heard:
        return _fail(f"nothing was heard (stage {state.stage})")
    if not state.passed:
        return _fail("the heard text does not hold the expected words")
    return 0
