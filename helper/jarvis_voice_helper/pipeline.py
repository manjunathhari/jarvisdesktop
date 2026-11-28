"""Pipecat pipeline that speaks text with the Kokoro voice through the local sound output."""

import asyncio
import sys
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
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.workers.runner import WorkerRunner

from jarvis_voice_helper.protocol import ModelMissing, NoOutputDevice, Settings
from jarvis_voice_helper.text import speakable, split_first_chunk

OnSpeaking = Callable[[bool, int], None]

SAMPLE_RATE = 24000  # Kokoro's native rate
MIN_SPEED, MAX_SPEED = 0.5, 2.0  # the range Kokoro accepts
START_TIMEOUT_SECS = 60.0
CLOSE_TIMEOUT_SECS = 5.0
FIRST_CHUNK_MAX_WORDS = 12  # Task 3 moves this into `hello`; 0 turns the short first piece off
HOLD_OFF_MAX_SECS = 15.0  # a held `speaking off` is sent after this long whatever happens


class Reporter(FrameProcessor):
    """First processor in the pipeline: turns the output's speaking frames into `on_speaking`.

    The two pieces of one split `say` are two contexts, and the output goes quiet for a moment
    between them while the second is made. The app must still see one stretch of speaking, so
    while such a pair is open (`open_pair` .. `close_pair`) an `off` is held back, and the `on`
    of the second piece that follows is dropped. A held `off` is always sent in the end: when the
    second piece turns out to make no sound (`close_pair`), on `reset` (stop), on `release`
    (close, failure) and, as a last resort, after HOLD_OFF_MAX_SECS.
    """

    def __init__(self, on_speaking: OnSpeaking):
        super().__init__()
        self._on_speaking = on_speaking
        self.turn = 0
        self._pair_open = False
        self._held_off = False
        self._hold_timer: asyncio.TimerHandle | None = None

    def open_pair(self) -> None:
        """The first piece of a split `say` has started; its second piece follows."""
        self._pair_open = True

    def close_pair(self, got_audio: bool) -> None:
        """The second piece is done. With no sound from it nothing follows a held `off`."""
        self._pair_open = False
        if self._held_off and not got_audio:
            self.release()

    def reset(self) -> None:
        """Stop: no pair is open any more, and an `off` held back is sent now."""
        self._pair_open = False
        self.release()

    def release(self) -> None:
        """Send an `off` that is being held, if there is one."""
        if self._hold_timer is not None:
            self._hold_timer.cancel()
            self._hold_timer = None
        if self._held_off:
            self._held_off = False
            self._on_speaking(False, self.turn)

    def _hold(self) -> None:
        self._held_off = True
        self._hold_timer = asyncio.get_running_loop().call_later(HOLD_OFF_MAX_SECS, self._timed_out)

    def _timed_out(self) -> None:
        self._hold_timer = None
        self._pair_open = False
        self.release()

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if direction == FrameDirection.UPSTREAM:
            if isinstance(frame, BotStartedSpeakingFrame):
                if self._held_off:  # the second piece of a pair: still the same stretch
                    self._held_off = False
                    if self._hold_timer is not None:
                        self._hold_timer.cancel()
                        self._hold_timer = None
                else:
                    self._on_speaking(True, self.turn)
            elif isinstance(frame, BotStoppedSpeakingFrame):
                if self._pair_open:
                    if not self._held_off:
                        self._hold()
                else:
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

    def __init__(self, reporter: Reporter | None = None):
        super().__init__()
        self._reporter = reporter
        # counts of each piece sent, oldest first, and its place in a split say (or None)
        self._sent: deque[tuple[str, str | None]] = deque()
        # context id -> (counts, got audio, place in a split say)
        self._started: dict[str, tuple[str, bool, str | None]] = {}

    def sent(self, text: str, pair: str | None = None) -> None:
        """`pair` is "first" or "second" for the two pieces of one split `say`, else None."""
        self._sent.append((_counts(text), pair))

    def forget(self) -> None:
        """An interruption drops every piece that has not finished."""
        self._sent.clear()
        self._started.clear()

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if direction == FrameDirection.DOWNSTREAM:
            context = getattr(frame, "context_id", None)
            if isinstance(frame, TTSStartedFrame) and context:
                counts, pair = self._sent.popleft() if self._sent else (_counts(""), None)
                self._started[context] = (counts, False, pair)
                if pair == "first" and self._reporter:
                    self._reporter.open_pair()
            elif isinstance(frame, TTSAudioRawFrame) and context in self._started:
                counts, _, pair = self._started[context]
                self._started[context] = (counts, True, pair)
            elif isinstance(frame, TTSStoppedFrame) and context in self._started:
                counts, got_audio, pair = self._started.pop(context)
                if not got_audio:
                    logger.warning(f"unspoken piece: {counts}")
                if pair == "second" and self._reporter:
                    self._reporter.close_pair(got_audio)
        await self.push_frame(frame, direction)


def build_pipeline(
    tts: FrameProcessor,
    sink: FrameProcessor,
    reporter: Reporter | None = None,
    watch: SilenceWatch | None = None,
) -> PipelineWorker:
    """Build the speaking pipeline: reporter, the TTS service, the silence watch, the output."""
    reporter = reporter or Reporter(lambda _on, _turn: None)
    worker = PipelineWorker(
        Pipeline([reporter, tts, watch or SilenceWatch(), sink]),
        params=PipelineParams(audio_out_sample_rate=SAMPLE_RATE),
        enable_rtvi=False,
        enable_turn_tracking=False,
        idle_timeout_secs=None,
        cancel_on_idle_timeout=False,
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

        async def start(self, frame: StartFrame):
            await super().start(frame)
            await self.set_transport_ready(frame)

        async def write_audio_frame(self, frame: OutputAudioRawFrame) -> bool:
            await asyncio.sleep(len(frame.audio) / 2 / SAMPLE_RATE)  # as long as playing takes
            return True

    return NullOutputTransport()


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
        tts_factory: Callable[[Settings], FrameProcessor] = kokoro_tts,
        sink_factory: Callable[[Settings], FrameProcessor] = local_output,
        first_chunk_max_words: int = FIRST_CHUNK_MAX_WORDS,
    ):
        self._first_chunk_max_words = first_chunk_max_words
        self._turn_started: int | None = None  # the turn whose first speakable `say` was seen
        self._reporter = Reporter(on_speaking)
        self._watch = SilenceWatch(self._reporter)
        self._tts_factory = tts_factory
        self._sink_factory = sink_factory
        self._worker: PipelineWorker | None = None
        self._runner_task: asyncio.Task[None] | None = None
        self._closing = False

    async def start(self, settings: Settings) -> None:
        tts = self._tts_factory(settings)
        sink = self._sink_factory(settings)
        worker = build_pipeline(tts, sink, self._reporter, self._watch)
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

    async def wait_failure(self) -> str:
        """Return the reason (an exception class name, never text) once the pipeline has ended
        without `close()` having been called. Never returns if `close()` ends it."""
        task = self._runner_task
        if task is None:
            await asyncio.Event().wait()
        await asyncio.wait({task})
        if self._closing:
            await asyncio.Event().wait()
        self._reporter.release()  # never leave the app thinking it is still being spoken to
        exc = None if task.cancelled() else task.exception()
        return type(exc).__name__ if exc else "PipelineEnded"

    async def say(self, turn: int, text: str) -> None:
        if self._worker is None or not speakable(text):
            return  # nothing to say: the voice would make no sound and its queue would wait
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
        for index, piece in enumerate(pieces):
            place = None if len(pieces) == 1 else ("first", "second")[index]
            self._watch.sent(piece, place)
            await self._worker.queue_frame(TTSSpeakFrame(piece))

    async def stop(self) -> None:
        self._turn_started = None  # the next say is the first of its turn again
        self._reporter.reset()
        if self._worker is not None:
            self._watch.forget()
            await self._worker.queue_frame(InterruptionFrame())

    async def close(self) -> None:
        worker, task = self._worker, self._runner_task
        self._closing = True
        self._reporter.release()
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
