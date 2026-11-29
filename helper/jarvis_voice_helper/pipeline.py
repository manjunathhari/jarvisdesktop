"""Pipecat pipeline that speaks text with the Kokoro voice through the local sound output, and,
when listening is enabled, hears through the microphone first (see hearing.py)."""

import asyncio
import sys
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from loguru import logger
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    Frame,
    InterruptionFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
    TTSStartedFrame,
    TTSStoppedFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker, ProcessorUnusablePolicy
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.workers.runner import WorkerRunner

from jarvis_voice_helper.gain import Gain
from jarvis_voice_helper.protocol import (
    ModelMissing,
    NoInputDevice,
    NoOutputDevice,
    Settings,
)
from jarvis_voice_helper.talkover import Voice
from jarvis_voice_helper.text import speakable, split_first_chunk

OnSpeaking = Callable[[bool, int], None]
OnHeard = Callable[[str], None]
OnUserSpeaking = Callable[[bool], None]
OnInterrupted = Callable[[int], None]
InputFactory = Callable[[Settings, Any], FrameProcessor]  # (settings, TransportParams)

SAMPLE_RATE = 24000  # Kokoro's native rate
MIN_SPEED, MAX_SPEED = 0.5, 2.0  # the range Kokoro accepts
START_TIMEOUT_SECS = 60.0
CLOSE_TIMEOUT_SECS = 5.0
FIRST_CHUNK_MAX_WORDS = 12  # used until `hello` says otherwise; 0 turns the short first piece off


class Reporter(FrameProcessor):
    """First processor in the pipeline: turns the output's speaking frames into `on_speaking`."""

    def __init__(self, on_speaking: OnSpeaking):
        super().__init__()
        self._on_speaking = on_speaking
        self.turn = 0

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if direction == FrameDirection.UPSTREAM:
            if isinstance(frame, BotStartedSpeakingFrame):
                self._on_speaking(True, self.turn)
            elif isinstance(frame, BotStoppedSpeakingFrame):
                self._on_speaking(False, self.turn)
        await self.push_frame(frame, direction)


def _counts(text: str) -> str:
    """How a piece of text is made up, as numbers only."""
    letters = sum(ch.isalpha() for ch in text)
    digits = sum(ch.isdigit() for ch in text)
    return (
        f"chars={len(text)} letters={letters} digits={digits} other={len(text) - letters - digits}"
    )


class SilenceWatch(FrameProcessor):
    """Sits after the TTS service and notices a context that ends with no audio.

    Pipecat reports such a context itself, but its message quotes the spoken text, so that message
    is withheld (main.py). This watches the frames instead: each `say` is one context, contexts
    finish in the order they were sent, and the counts logged come from the text we sent.
    """

    def __init__(self):
        super().__init__()
        self._sent: deque[str] = deque()  # counts of each piece sent, oldest first
        self._started: dict[str, tuple[str, bool]] = {}  # context id -> (counts, got audio)

    def sent(self, text: str) -> None:
        self._sent.append(_counts(text))

    def forget(self) -> None:
        """An interruption drops every piece that has not finished."""
        self._sent.clear()
        self._started.clear()

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if direction == FrameDirection.DOWNSTREAM:
            context = getattr(frame, "context_id", None)
            if isinstance(frame, TTSStartedFrame) and context:
                counts = self._sent.popleft() if self._sent else _counts("")
                self._started[context] = (counts, False)
            elif isinstance(frame, TTSAudioRawFrame) and context in self._started:
                self._started[context] = (self._started[context][0], True)
            elif isinstance(frame, TTSStoppedFrame) and context in self._started:
                counts, got_audio = self._started.pop(context)
                if not got_audio:
                    logger.warning(f"unspoken piece: {counts}")
        await self.push_frame(frame, direction)


def build_pipeline(
    tts: FrameProcessor,
    sink: FrameProcessor,
    reporter: Reporter | None = None,
    watch: SilenceWatch | None = None,
    hearing: Any = None,
    source: FrameProcessor | None = None,
) -> PipelineWorker:
    """Build the speaking pipeline: reporter, the TTS service, the silence watch, the output.

    With `hearing` (hearing.HearingParts) and `source` (the input transport) the ears come first:
    input, recogniser, user aggregator, bridge, then the speaking pipeline as above.
    """
    reporter = reporter or Reporter(lambda _on, _turn: None)
    processors = [reporter, tts, watch or SilenceWatch(), sink]
    params = PipelineParams(audio_out_sample_rate=SAMPLE_RATE)
    if hearing is not None and source is not None:
        from jarvis_voice_helper.hearing import SAMPLE_RATE as HEARING_RATE

        processors = [source, *hearing.processors, *processors]
        params = PipelineParams(
            audio_in_sample_rate=HEARING_RATE, audio_out_sample_rate=SAMPLE_RATE
        )
    worker = PipelineWorker(
        Pipeline(processors),
        params=params,
        enable_rtvi=False,
        enable_turn_tracking=False,
        idle_timeout_secs=None,
        cancel_on_idle_timeout=False,
        # A voice, recogniser or output that can no longer work ends the pipeline, so the helper
        # exits (`internal`, code 1) and the app's restart and fallback take over: never alive
        # but mute or deaf.
        processor_unusable_policy=ProcessorUnusablePolicy.CANCEL,
    )
    return worker


def kokoro_tts(settings: Settings) -> FrameProcessor:
    """The Kokoro voice. Never downloads: missing files raise ModelMissing first."""
    for label, path in (("model", settings.model_path), ("voices", settings.voices_path)):
        if not Path(path).is_file():
            raise ModelMissing(f"speech {label} file not found: {path}")

    from pipecat.services.kokoro.tts import KokoroTTSService
    from pipecat.transcriptions.language import Language

    speed = min(MAX_SPEED, max(MIN_SPEED, float(settings.tts_speed)))
    return KokoroTTSService(
        model_path=settings.model_path,
        voices_path=settings.voices_path,
        # Pipecat writes a service off after 3 silent contexts in a row and gives it no more work.
        # Here a silent context is one odd piece of text (the voice is local and fine), and the
        # SilenceWatch still reports each one, so the voice must not be written off for it.
        max_consecutive_zero_audio_contexts=0,
        settings=KokoroTTSService.Settings(
            voice=settings.voice, language=Language.EN_GB, speed=speed
        ),
    )


def local_output(settings: Settings) -> FrameProcessor:
    """The sound output. PyAudio is imported here so the module loads without it."""
    try:
        import pyaudio

        audio = pyaudio.PyAudio()
        try:
            probe = audio.open(
                format=getattr(pyaudio, "paInt16", 8),
                channels=1,
                rate=SAMPLE_RATE,
                output=True,
                output_device_index=settings.output_device,
            )
            probe.close()
        finally:
            terminate = getattr(audio, "terminate", None)
            if terminate:
                terminate()
        from pipecat.transports.local.audio import LocalAudioTransport, LocalAudioTransportParams

        return LocalAudioTransport(
            LocalAudioTransportParams(
                audio_out_enabled=True, output_device_index=settings.output_device
            )
        ).output()
    except Exception as exc:
        raise NoOutputDevice(f"cannot open the sound output ({type(exc).__name__})") from exc


class RealTimePace:
    """Sleeps so that a run of waits lasts as long as the audio it stands for: each wait ends at
    its own deadline, so a sleep that ends early or late (Windows' 15.6 ms timer: either way,
    with the event loop idle or busy) is made up at the next and errors never add up. After a
    real pause (more than RESTART_SECS behind) it starts afresh rather than catching up."""

    RESTART_SECS = 0.05

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Any] = asyncio.sleep,
    ):
        self._clock = clock
        self._sleep = sleep
        self._next: float | None = None

    async def wait(self, secs: float) -> None:
        now = self._clock()
        if self._next is None or now - self._next > self.RESTART_SECS:
            self._next = now
        self._next += secs
        await self._sleep(max(0.0, self._next - now))


def null_output(settings: Settings) -> FrameProcessor:
    """Diagnostic output (`--output null`): behaves like the sound output but plays nothing.

    It is a real output transport, so the speaking-started and speaking-stopped events happen as
    usual, and it takes as long as the audio would to play. It needs no sound device or PyAudio.
    (selftest.AudioCollector is not an output transport and would produce no such events.)
    """
    from pipecat.frames.frames import OutputAudioRawFrame, StartFrame
    from pipecat.transports.base_output import BaseOutputTransport
    from pipecat.transports.base_transport import TransportParams

    class NullOutputTransport(BaseOutputTransport):
        def __init__(self):
            super().__init__(
                TransportParams(audio_out_enabled=True, audio_out_sample_rate=SAMPLE_RATE)
            )
            self._pace = RealTimePace()

        async def start(self, frame: StartFrame):
            await super().start(frame)
            await self.set_transport_ready(frame)

        async def write_audio_frame(self, frame: OutputAudioRawFrame) -> bool:
            await self._pace.wait(len(frame.audio) / 2 / SAMPLE_RATE)  # as long as playing takes
            return True

    return NullOutputTransport()


def with_gain(output: FrameProcessor, gain: Gain, voice: Voice | None = None) -> FrameProcessor:
    """Scale every chunk by `gain` as it is handed to the device: in the output's own
    `write_audio_frame`, after Pipecat's queue and chunking, so a change of gain is heard at the
    next chunk (a processor earlier in the pipeline is too early: a whole sentence is already
    queued in the output). Works for any output transport; the speaker wraps its sink with it.

    With `voice`, the output's own speaking and interruption frames are reported to it as the
    output sends them on: its started frame goes out before the first chunk of a sound is
    written, its stopped frame after an interruption has cleared its queue.
    """
    write = output.write_audio_frame

    async def write_audio_frame(frame: Any) -> bool:
        frame.audio = gain.apply(frame.audio)
        return await write(frame)

    output.write_audio_frame = write_audio_frame  # type: ignore[method-assign]
    if voice is not None:
        push = output.push_frame

        async def push_frame(frame: Frame, direction: FrameDirection = FrameDirection.DOWNSTREAM):
            if direction == FrameDirection.UPSTREAM:
                if isinstance(frame, BotStartedSpeakingFrame):
                    voice.started()
                elif isinstance(frame, BotStoppedSpeakingFrame):
                    voice.stopped()
            elif isinstance(frame, InterruptionFrame):
                voice.interrupted()
            await push(frame, direction)

        output.push_frame = push_frame  # type: ignore[method-assign]
    return output


def local_input(settings: Settings, params: Any) -> FrameProcessor:
    """The microphone, opened once here and kept open. PyAudio is imported here."""
    from jarvis_voice_helper.hearing import SAMPLE_RATE as HEARING_RATE

    device = settings.listen.input_device
    try:
        import pyaudio

        audio = pyaudio.PyAudio()
        try:
            probe = audio.open(
                format=getattr(pyaudio, "paInt16", 8),
                channels=1,
                rate=HEARING_RATE,
                input=True,
                input_device_index=device,
            )
            probe.close()
        finally:
            terminate = getattr(audio, "terminate", None)
            if terminate:
                terminate()
        from pipecat.transports.local.audio import LocalAudioTransport, LocalAudioTransportParams

        return LocalAudioTransport(
            LocalAudioTransportParams(**params.model_dump(), input_device_index=device)
        ).input()
    except Exception as exc:
        raise NoInputDevice(f"cannot open the microphone ({type(exc).__name__})") from exc


def null_input(settings: Settings, params: Any) -> FrameProcessor:
    """Diagnostic input (`--input null`): a microphone that never produces sound."""
    from jarvis_voice_helper.hearing import PcmInput

    return PcmInput(params)


async def _reap(task: asyncio.Task[None]) -> None:
    """Cancel a runner task and retrieve its outcome so asyncio never reports it as lost."""
    task.cancel()
    await asyncio.wait({task}, timeout=CLOSE_TIMEOUT_SECS)
    if task.done() and not task.cancelled():
        task.exception()


class PipecatSpeaker:
    """Speaks queued text. `say` and `stop` only queue frames and return at once."""

    def __init__(
        self,
        on_speaking: OnSpeaking,
        *,
        on_heard: OnHeard | None = None,
        on_user_speaking: OnUserSpeaking | None = None,
        on_interrupted: OnInterrupted | None = None,
        tts_factory: Callable[[Settings], FrameProcessor] = kokoro_tts,
        sink_factory: Callable[[Settings], FrameProcessor] = local_output,
        input_factory: InputFactory = local_input,
        stt_factory: Callable | None = None,  # hearing's defaults (Whisper, Silero, Smart Turn)
        vad_factory: Callable | None = None,
        turn_analyzer_factory: Callable | None = None,
        first_chunk_max_words: int | None = None,  # None: take it from the hello settings
    ):
        self._given_first_chunk_max_words = first_chunk_max_words
        self._first_chunk_max_words = (
            FIRST_CHUNK_MAX_WORDS if first_chunk_max_words is None else first_chunk_max_words
        )
        self._turn_started: int | None = None  # the turn whose first speakable `say` was seen
        self._reporter = Reporter(on_speaking)
        self._watch = SilenceWatch()
        self._gain = Gain(SAMPLE_RATE)  # on everything George says, applied at the device
        # What talk-over knows of his voice, from the output.
        self._voice = Voice(self._gain, turn=lambda: self._reporter.turn)
        self._interrupted_turn: int | None = None  # its later `say`s are dropped (R13)
        # Called with the turn George was speaking when talk-over stopped him (`interrupted`).
        # main.run sets it after construction.
        self.on_interrupted: OnInterrupted = on_interrupted or (lambda _turn: None)
        self._tts_factory = tts_factory
        self._sink_factory = sink_factory
        self._input_factory = input_factory
        self._on_heard = on_heard or (lambda _text: None)
        self._on_user_speaking = on_user_speaking or (lambda _on: None)
        self._hearing_factories = {
            name: f
            for name, f in (
                ("stt_factory", stt_factory),
                ("vad_factory", vad_factory),
                ("turn_analyzer_factory", turn_analyzer_factory),
            )
            if f is not None
        }
        self._hearing: Any = None  # hearing.HearingParts while the helper listens
        self.input_problem: str | None = None  # why it does not listen, when it was asked to
        self._worker: PipelineWorker | None = None
        self._runner_task: asyncio.Task[None] | None = None
        self._closing = False

    @property
    def listens(self) -> bool:
        """True once started with listening enabled, the microphone open and the model loaded."""
        return self._hearing is not None and self._worker is not None

    async def start(self, settings: Settings) -> None:
        if self._given_first_chunk_max_words is None:
            self._first_chunk_max_words = settings.first_chunk_max_words
        hearing = None
        if settings.listen.enabled:
            from jarvis_voice_helper import hearing as ears

            # Whisper first: a missing model fails before any audio device is opened.
            hearing = ears.build_input(
                settings,
                self._on_heard,
                self._on_user_speaking,
                voice=self._voice,
                barge_in=self._talked_over,
                **self._hearing_factories,
            )
        tts = self._tts_factory(settings)
        sink = with_gain(self._sink_factory(settings), self._gain, self._voice)
        source = None
        if hearing is not None:
            try:
                source = self._input_factory(settings, hearing.input_params)
            except NoInputDevice as exc:
                self.input_problem = str(exc)
                hearing = None
        worker = build_pipeline(tts, sink, self._reporter, self._watch, hearing, source)
        started = asyncio.Event()

        @worker.event_handler("on_pipeline_started")
        async def _on_started(_worker: Any, _frame: Any) -> None:
            started.set()

        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(worker)
        runner_task = asyncio.create_task(runner.run())
        waiter = asyncio.create_task(started.wait())
        try:
            await asyncio.wait(
                {runner_task, waiter},
                timeout=START_TIMEOUT_SECS,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            waiter.cancel()
        if not started.is_set():
            await _reap(runner_task)
            raise RuntimeError("speech pipeline did not start")
        self._worker, self._runner_task = worker, runner_task
        self._hearing = hearing

    async def listen(self, on: bool) -> None:
        """Let microphone audio in, or shut it out. Ignored if the helper does not listen."""
        if self._hearing is not None and self._worker is not None:
            await self._hearing.listen(on)

    async def _queue(self, frame: Frame) -> None:
        """Hand a frame to the voice. While listening, frames enter at the reporter, after the
        hearing half: the user aggregator would swallow an InterruptionFrame while the user is
        muted (George speaking), and `say` frames must not queue behind the hearing processors."""
        if self._hearing is not None:
            await self._reporter.queue_frame(frame)
        elif self._worker is not None:
            await self._worker.queue_frame(frame)

    async def wait_failure(self) -> str:
        """Return the reason (an exception class name, never text) once the pipeline has ended
        without `close()` having been called. Never returns if `close()` ends it."""
        task = self._runner_task
        if task is None:
            await asyncio.Event().wait()
        await asyncio.wait({task})
        if self._closing:
            await asyncio.Event().wait()
        exc = None if task.cancelled() else task.exception()
        return type(exc).__name__ if exc else "PipelineEnded"

    async def say(self, turn: int, text: str) -> None:
        if self._worker is None or not speakable(text):
            return  # nothing to say: the voice would make no sound and its queue would wait
        if turn == self._interrupted_turn:
            return  # the rest of a reply the person talked over: never spoken over them
        self._reporter.turn = turn
        pieces = [text]
        if turn != self._turn_started:  # the first speakable say of this turn
            self._turn_started = turn
            first, rest = split_first_chunk(text, self._first_chunk_max_words)
            if rest and speakable(first) and speakable(rest):
                pieces = [first, rest]
        # Each piece is its own frame, so its own context: Pipecat 1.17.0 hands a TTSSpeakFrame's
        # text to the voice whole (it does not split it into sentences), so the short first piece
        # is made and played without waiting for the rest.
        for piece in pieces:
            self._watch.sent(piece)
            await self._queue(TTSSpeakFrame(piece))

    async def stop(self) -> None:
        self._turn_started = None  # the next say is the first of its turn again
        if self._worker is not None:
            self._watch.forget()
            # For talk-over George stops speaking now, not when the output gets to the frame.
            self._voice.cut()
            await self._queue(InterruptionFrame())

    async def _talked_over(self) -> None:
        """Talk-over stops George: exactly as `stop` does, then `interrupted` with the turn he
        was speaking. The output then reports `speaking off` for it, as after `stop`."""
        turn = self._reporter.turn
        self._interrupted_turn = turn
        await self.stop()
        logger.info(f"talked over: turn {turn} stopped")
        self.on_interrupted(turn)

    async def close(self) -> None:
        worker, task = self._worker, self._runner_task
        self._closing = True
        if self._hearing is not None:
            self._hearing.closing = True  # whatever the shutdown flushes is not sent
        self._worker = self._runner_task = None
        if worker is None or task is None:
            return
        await worker.cancel()
        try:
            await asyncio.wait_for(task, CLOSE_TIMEOUT_SECS)
        except (TimeoutError, asyncio.CancelledError):
            task.cancel()
        except Exception as exc:
            print(f"speech pipeline ended with {type(exc).__name__}", file=sys.stderr)
