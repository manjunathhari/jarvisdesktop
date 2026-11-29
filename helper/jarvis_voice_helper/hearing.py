"""The helper's ears: microphone gate, speech detection, Whisper and end of turn, on Pipecat.

    input transport (16 kHz mono, audio_in_filter=ListenGate)
      -> Whisper (Pipecat's segmented STT, epoch-gated)
      -> LLMUserAggregator (Silero VAD, turn start, Smart Turn or fixed-silence stop,
         TurnKeeper stop; SpeakingPlusTail mute while talk-over is off)
      -> Bridge (nothing of the hearing half reaches the voice)

Turn start: with talk-over off, Pipecat's VAD start strategy, and the helper is deaf while George
speaks and for TAIL_MS after (the mute, and the gate's hush). With talk-over on, no mute and no
hush: `talkover.ConfirmedSpeechStart` applies the talk-over rule (exported here).

`heard` is sent from the aggregator's `on_user_turn_stopped` event. This module is imported only
when `listen.enabled` is true; Whisper, Silero and Smart Turn are imported only when built.
Nothing said is ever logged here: counts and timings only.
"""

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from loguru import logger
from pipecat.audio.filters.base_audio_filter import BaseAudioFilter
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    CancelFrame,
    EndFrame,
    FilterControlFrame,
    Frame,
    InputAudioRawFrame,
    InterimTranscriptionFrame,
    InterruptionFrame,
    LLMContextFrame,
    LLMContextUserTurnFrame,
    StartFrame,
    TranscriptionFinalizedFrame,
    TranscriptionFrame,
    UserMuteStartedFrame,
    UserMuteStoppedFrame,
    UserSpeakingFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.transports.base_input import BaseInputTransport
from pipecat.transports.base_transport import TransportParams
from pipecat.turns.user_mute.base_user_mute_strategy import BaseUserMuteStrategy
from pipecat.turns.user_stop.base_user_turn_stop_strategy import BaseUserTurnStopStrategy
from pipecat.utils.time import time_now_iso8601

from jarvis_voice_helper.protocol import Settings, WhisperMissing
from jarvis_voice_helper.talkover import ConfirmedSpeechStart, Voice

__all__ = ["ConfirmedSpeechStart"]  # the talk-over rule, built here when talk-over is on

SAMPLE_RATE = 16000  # what Silero, Smart Turn and Whisper read
CHUNK_MS = 20
TAIL_MS = 250  # the mute outlasts George's last sound by this much (device latency, echo)
NO_SPEECH_PROB = 0.4  # Whisper segments at or above this no-speech probability are dropped
VAD_STOP_SECS = 0.2
# With no audio arriving (gate shut) Pipecat ends the speech it was hearing after this long.
# Pipecat's default: a shorter value split live speech whenever the event loop stalled for longer
# (the timer runs before the frames queued during the stall reach the aggregator). A turn the
# helper ends (`listen off`, max_turn_s) is ended by the TurnKeeper at once, whatever this is.
AUDIO_IDLE_TIMEOUT_SECS = 1.0
USER_TURN_STOP_TIMEOUT_SECS = 5.0  # a turn with no transcript (noise) ends after this
# The longest the turn waits, from the end of the speech, for the last segment's transcript when
# an earlier segment of the turn already gave words. A transcript (or a segment with no words,
# see `gated`) ends that wait at once, so this is only a safety net: above the slowest
# transcription of a last segment (CI's Windows runner: about 1.1 s for a 2.6 s phrase), and below
# USER_TURN_STOP_TIMEOUT_SECS, which would end the turn on the earlier words anyway. Pipecat's
# default, 1.0 s, cut a request with a pause in it whenever its last part took longer.
STT_P99_LATENCY_SECS = 4.0
ABANDON_HUSH_MAX_SECS = 1.0  # longest the mic is fed silence so an abandoned turn can end
CUT_HUSH_MAX_SECS = 5.0  # longest the mic is fed silence so a turn over max_turn_s can end
WHISPER_FILES = ("config.json", "model.bin", "tokenizer.json", "vocabulary.txt")
# With talk-over on, the longest a segment waits for the rule's verdict before it is transcribed.
# The verdict is normally in already, or follows within the aggregator's next few frames.
VERDICT_WAIT_SECS = 2.0

OnHeard = Callable[[str], None]
OnUserSpeaking = Callable[[bool], None]
Clock = Callable[[], float]


class PipecatChanged(RuntimeError):
    """A private part of Pipecat 1.17.0 that the helper relies on is missing (an upgrade?).

    Raised while the pipeline is built, so the helper fails to start (`internal`, with this
    class name) instead of running with talk-over that can never stop George or a wrong
    pre-roll. The message names the part, never anything heard."""


class ListenGate(BaseAudioFilter):
    """Decides whether any microphone audio enters the pipeline. Starts off.

    Off: `filter` returns b"" and the input transport drops the frame. On but hushed: the audio
    is replaced by silence of the same length, so Pipecat's VAD hears the person stop and ends
    the turn its own way, and nothing George says reaches the recogniser's pre-speech buffer.
    `epoch` changes at every switch, so work begun before a switch can tell it is stale.
    """

    def __init__(self, hushed: Callable[[], bool] = lambda: False):
        self._on = False
        self.epoch = 0
        self.hushed = hushed

    @property
    def on(self) -> bool:
        return self._on

    def set(self, on: bool) -> None:
        if on != self._on:
            self._on = on
            self.epoch += 1

    async def start(self, sample_rate: int):
        pass

    async def stop(self):
        pass

    async def process_frame(self, frame: FilterControlFrame):
        pass

    async def filter(self, audio: bytes) -> bytes:
        if not self._on:
            return b""
        if self.hushed():
            return bytes(len(audio))
        return audio


class SpeakingPlusTail(BaseUserMuteStrategy):
    """Mutes the user while George speaks and until `tail_ms` after his last sound.

    Driven by the output's own speaking frames, which end at every piece of a reply (zero-length
    gaps between pieces); the tail bridges those gaps and covers the sound still in the device
    when the output reports it finished. Used in place of Pipecat's AlwaysUserMuteStrategy while
    talk-over is off.

    A user turn already open when George starts is not muted: Pipecat's mute would swallow the
    VAD's stop and leave that turn open for ever. The gate hushes the microphone instead
    (`active()`), so George is still never heard and that turn ends on the silence.
    """

    def __init__(
        self,
        tail_ms: int = TAIL_MS,
        *,
        turn_open: Callable[[], bool] = lambda: False,
        clock: Clock = time.monotonic,
    ):
        super().__init__()
        self._tail = tail_ms / 1000
        self._turn_open = turn_open
        self._clock = clock
        self._speaking = False
        self._stopped_at: float | None = None

    def active(self) -> bool:
        """Whether George is speaking or his tail has not yet passed."""
        if self._speaking:
            return True
        return self._stopped_at is not None and self._clock() - self._stopped_at < self._tail

    async def process_frame(self, frame: Frame) -> bool:
        await super().process_frame(frame)
        if isinstance(frame, BotStartedSpeakingFrame):
            self._speaking = True
        elif isinstance(frame, BotStoppedSpeakingFrame):
            self._speaking = False
            self._stopped_at = self._clock()
        return self.active() and not self._turn_open()


class TurnKeeper(BaseUserTurnStopStrategy):
    """A stop strategy that ends turns the helper must end: on `listen off` and at `max_turn_s`.

    Runs beside the real stop strategy (Smart Turn or fixed silence), the first to decide ending
    the turn. It also knows, synchronously with Pipecat's turn controller, whether a turn is open
    and whether it is still valid: begun in the current gate epoch with the gate on.
    """

    def __init__(self, gate: ListenGate, max_turn_secs: float, clock: Clock = time.monotonic):
        super().__init__()
        self._gate = gate
        self._max = max_turn_secs
        self._clock = clock
        self.user: FrameProcessor | None = None  # the user aggregator, set once built
        self._epoch: int | None = None  # the gate epoch the open turn began in; None: no turn
        self._ended: deque[bool] = deque()  # validity of each ended turn, oldest first
        self._timer: asyncio.Task | None = None
        self._cutting = False
        self._hush_until = 0.0
        self._vad_speaking = False
        self._text_since_stop = False

    @property
    def turn_open(self) -> bool:
        return self._epoch is not None

    def valid(self) -> bool:
        """Whether the open turn may still be sent."""
        return self._epoch is not None and self._epoch == self._gate.epoch and self._gate.on

    def hushing(self) -> bool:
        """Whether the gate must feed silence so Pipecat can end a turn the helper ended."""
        if not self.turn_open or self._clock() >= self._hush_until:
            return False
        return self._cutting or not self.valid()

    def pop_ended(self) -> bool:
        """Whether the turn whose end is being reported may be sent (False if unknown)."""
        return self._ended.popleft() if self._ended else False

    async def handle_user_turn_started(self):
        self._epoch = self._gate.epoch
        self._cutting = False
        self._text_since_stop = False
        if self.user is not None:
            # Text that arrived while no turn was open is not part of this one.
            await self.user.reset()
        await self._cancel_timer()
        self._timer = self.task_manager.create_task(self._max_turn(), f"{self}::max_turn")

    async def handle_user_turn_stopped(self):
        self._ended.append(self.valid())
        self._epoch = None
        self._cutting = False
        await self._cancel_timer()

    async def cleanup(self):
        await super().cleanup()
        await self._cancel_timer()

    async def abandon(self) -> None:
        """End the open turn without sending it (the gate has just been switched)."""
        if not self.turn_open:
            return
        self._hush_until = self._clock() + ABANDON_HUSH_MAX_SECS
        await self.report_user_turn_stopped()

    async def process_frame(self, frame: Frame):
        await super().process_frame(frame)
        if isinstance(frame, VADUserStartedSpeakingFrame):
            self._vad_speaking = True
            self._text_since_stop = False
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            self._vad_speaking = False
        elif isinstance(frame, TranscriptionFrame):
            self._text_since_stop = True
            if self._cutting and not self._vad_speaking:
                await self.report_user_turn_stopped()

    async def _max_turn(self):
        await asyncio.sleep(self._max)
        self._timer = None
        if not self.turn_open:
            return
        logger.info(f"turn longer than {self._max:g} s: ending it and sending it as it stands")
        self._cutting = True
        self._hush_until = self._clock() + CUT_HUSH_MAX_SECS
        if not self._vad_speaking and self._text_since_stop:
            await self.report_user_turn_stopped()
        # Otherwise the hushed microphone makes the VAD stop, the last segment is transcribed,
        # and its transcript ends the turn (or Pipecat's stop timeout does, if there is none).

    async def _cancel_timer(self):
        if self._timer is not None:
            await self.task_manager.cancel_task(self._timer)
            self._timer = None


# Frames of the hearing half that must never reach the voice or the output.
_HEARING_FRAMES = (
    InputAudioRawFrame,
    LLMContextFrame,
    LLMContextUserTurnFrame,
    TranscriptionFrame,
    InterimTranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
    UserSpeakingFrame,
    UserMuteStartedFrame,
    UserMuteStoppedFrame,
    # Nothing the user does may stop George through Pipecat's own interruption: with talk-over
    # on he is stopped where the app's `stop` enters, after this bridge (talkover.py).
    InterruptionFrame,
)


class Bridge(FrameProcessor):
    """Joins the ears to the voice. No model consumes the context: every LLMContextFrame (and
    everything else of the hearing half) is dropped, so nothing downstream can treat what was
    heard as a prompt or as sound to play. Frames going upstream (George's speaking frames, on
    their way to the mute) pass untouched."""

    def __init__(self):
        super().__init__()
        self.dropped = 0

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if direction == FrameDirection.DOWNSTREAM and isinstance(frame, _HEARING_FRAMES):
            self.dropped += 1
            return
        await self.push_frame(frame, direction)


def gated(base: type) -> type:
    """A segmented STT service class that never transcribes a stale segment.

    A segment belongs to the gate epoch its speech started in. If the gate has been switched
    since (listen off, perhaps on again), its transcription is skipped, and a transcript that
    finishes after a switch is dropped: nothing half-heard is sent later or carried over.
    Segments are numbered by the detector's starts, so talk-over can discard the segment of a
    false alarm (`discard_segment`): a cough's transcript can never reach a later turn.

    With talk-over on (`await_verdicts`), a segment is not transcribed until the rule has given
    its verdict on it (`release_segment` or `discard_segment`), or VERDICT_WAIT_SECS have passed.
    The detector's start and stop frames reach this service (pushed upstream) and the rule (the
    aggregator's own queued copy) in two different tasks, so without the wait a cough could be
    transcribed before the rule had called it a false alarm. The rule gives a verdict on every
    segment: at its start when George is silent, else by the time its stop is handled.

    When the newest segment gives no words it says so (TranscriptionFinalizedFrame), as a final
    transcript would, so a trailing breath or click never holds the turn open for the stop
    strategies' safety net (STT_P99_LATENCY_SECS).
    """

    class Gated(base):
        def __init__(self, *args, gate: ListenGate, **kwargs):
            super().__init__(*args, **kwargs)
            self._gate = gate
            self._segment_epoch = -1
            self._starts = 0  # detector starts seen: the number of the current segment
            self._queued: deque[tuple[int, int]] = deque()  # (epoch, number) of each segment
            self._discarded: set[int] = set()
            self._await_verdicts = False
            self._verdicts: dict[int, asyncio.Event] = {}
            self.skipped_segments = 0
            self.late_verdicts = 0  # segments transcribed after VERDICT_WAIT_SECS without one

        def await_verdicts(self) -> None:
            """Wait for talk-over's verdict on each segment before transcribing it."""
            self._await_verdicts = True

        def _verdict(self, number: int) -> asyncio.Event:
            return self._verdicts.setdefault(number, asyncio.Event())

        def release_segment(self, number: int) -> None:
            """Talk-over's verdict: segment `number` may be transcribed."""
            self._verdict(number).set()

        def discard_segment(self, number: int) -> None:
            """Never transcribe segment `number` (the n-th detector start), or send its text."""
            self._discarded.add(number)
            self.release_segment(number)

        async def _wait_for_verdict(self, number: int) -> None:
            verdict = self._verdict(number)
            if not verdict.is_set():
                try:
                    await asyncio.wait_for(verdict.wait(), VERDICT_WAIT_SECS)
                except TimeoutError:
                    self.late_verdicts += 1
                    logger.info(f"speech segment {number} transcribed with no talk-over verdict")
            for old in [n for n in self._verdicts if n <= number]:
                del self._verdicts[old]  # this one, and any of a segment that never came

        async def process_frame(self, frame: Frame, direction: FrameDirection):
            if isinstance(frame, VADUserStartedSpeakingFrame):
                self._segment_epoch = self._gate.epoch
                self._starts += 1
            elif isinstance(frame, VADUserStoppedSpeakingFrame) and self.is_usable:
                # Pipecat queues one segment
                self._queued.append((self._segment_epoch, self._starts))
            await super().process_frame(frame, direction)

        def _current(self, epoch: int, number: int) -> bool:
            return epoch == self._gate.epoch and self._gate.on and number not in self._discarded

        async def run_stt(self, audio: bytes):
            epoch, number = self._queued.popleft() if self._queued else (-1, -1)
            if self._await_verdicts and number > 0:
                await self._wait_for_verdict(number)
            if not self._current(epoch, number):
                self.skipped_segments += 1
                self._discarded.discard(number)
                logger.info(f"stale speech segment skipped ({len(audio) // 2} samples)")
                return
            words = False
            async for frame in super().run_stt(audio):
                if isinstance(frame, TranscriptionFrame) and not self._current(epoch, number):
                    self.skipped_segments += 1
                    continue
                words = words or isinstance(frame, TranscriptionFrame)
                yield frame
            self._discarded.discard(number)
            if not words and number == self._starts:
                # The newest segment gave no words (a breath, a click): nothing more is coming,
                # as a final transcript would say, so the turn need not wait for its safety net.
                yield TranscriptionFinalizedFrame(timestamp=time_now_iso8601())

    Gated.__name__ = Gated.__qualname__ = f"Gated{base.__name__}"
    return Gated


def check_whisper(path: str | None) -> Path:
    """The local Whisper folder, with every file it needs. Never downloads."""
    folder = Path(path or "")
    missing = [name for name in WHISPER_FILES if not (folder / name).is_file()]
    if not path or missing:
        raise WhisperMissing(f"speech recognition model incomplete: missing {', '.join(missing)}")
    return folder


def whisper_stt(settings: Settings, gate: ListenGate) -> FrameProcessor:
    """faster-whisper base.en from the local folder, CPU, int8, English."""
    listen = settings.listen
    folder = check_whisper(listen.whisper_path)
    from pipecat.audio.speech_segment_buffer import SpeechSegmentBuffer
    from pipecat.services.whisper.stt import WhisperSTTService
    from pipecat.transcriptions.language import Language

    try:
        stt = gated(WhisperSTTService)(
            gate=gate,
            settings=WhisperSTTService.Settings(
                model=str(folder), language=Language.EN, no_speech_prob=NO_SPEECH_PROB
            ),
            device="cpu",
            compute_type="int8",
            ttfs_p99_latency=STT_P99_LATENCY_SECS,
        )
    except Exception as exc:
        name = type(exc).__name__
        raise WhisperMissing(f"speech recognition model cannot be loaded ({name})") from exc
    # The audio kept from before the VAD reports speech: the VAD reports it vad_min_speech_ms
    # late, and vad_pre_roll_ms more is kept before that (as Smart Turn counts its pre-speech).
    # Pipecat's default is 1 s and is not a constructor parameter in 1.17.0.
    if not hasattr(stt, "_speech_buffer"):
        raise PipecatChanged("SegmentedSTTService has no _speech_buffer")
    stt._speech_buffer = SpeechSegmentBuffer(pre_speech_secs=_pre_speech_secs(settings))
    return stt


def _pre_speech_secs(settings: Settings) -> float:
    return (settings.listen.vad_min_speech_ms + settings.listen.vad_pre_roll_ms) / 1000


def silero_vad(params):
    from pipecat.audio.vad.silero import SileroVADAnalyzer

    return SileroVADAnalyzer(params=params)


def smart_turn(settings: Settings):
    from pipecat.audio.turn.smart_turn.base_smart_turn import SmartTurnParams
    from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3

    return LocalSmartTurnAnalyzerV3(
        cpu_count=1, params=SmartTurnParams(pre_speech_ms=settings.listen.vad_pre_roll_ms)
    )


def input_params(gate: ListenGate) -> TransportParams:
    """Input transport parameters: 16 kHz mono through the gate, audio passed downstream."""
    return TransportParams(
        audio_in_enabled=True,
        audio_in_sample_rate=SAMPLE_RATE,
        audio_in_channels=1,
        audio_in_filter=gate,
        audio_in_passthrough=True,
    )


class PcmInput(BaseInputTransport):
    """A microphone made of PCM: plays what `play` is given, in real time, then silence.

    With nothing played it is `--input null`, a microphone that never produces sound. The
    self-test plays a synthesised phrase through it. Needs no sound device.
    """

    def __init__(self, params: TransportParams):
        super().__init__(params)
        self._pending = bytearray()
        self._task: asyncio.Task | None = None
        self.frames_fed = 0  # frames handed to the gate
        self.sound_frames_fed = 0  # of those, frames of played audio (not filler silence)
        self.first_sound_at: float | None = None  # when this stretch's first frame was fed
        self.idle = True  # nothing played is left to feed

    def play(self, pcm: bytes) -> None:
        if self.idle:
            self.first_sound_at = None  # a new stretch of played audio
        self._pending += pcm[: len(pcm) // 2 * 2]
        self.idle = not self._pending

    async def start(self, frame: StartFrame):
        await super().start(frame)
        await self.set_transport_ready(frame)
        if self._task is None:
            self._task = self.create_task(self._feed(), f"{self}::feed")

    async def stop(self, frame: EndFrame):
        await self._stop_feed()
        await super().stop(frame)

    async def cancel(self, frame: CancelFrame):
        await self._stop_feed()
        await super().cancel(frame)

    async def cleanup(self):
        await self._stop_feed()
        await super().cleanup()

    async def _stop_feed(self):
        if self._task is not None:
            await self.cancel_task(self._task)
            self._task = None

    async def _feed(self):
        size = SAMPLE_RATE * CHUNK_MS // 1000 * 2
        next_at = time.monotonic()
        while True:
            chunk = bytes(self._pending[:size])
            del self._pending[:size]
            sound = bool(chunk)
            chunk += bytes(size - len(chunk))
            await self.push_audio_frame(
                InputAudioRawFrame(audio=chunk, sample_rate=SAMPLE_RATE, num_channels=1)
            )
            self.frames_fed += 1
            self.sound_frames_fed += sound
            if sound and self.first_sound_at is None:
                self.first_sound_at = time.monotonic()
            if not self._pending:
                self.idle = True
            next_at += CHUNK_MS / 1000
            await asyncio.sleep(max(0.0, next_at - time.monotonic()))


class UserSpeaking:
    """`user_speaking` on/off, always in pairs: on when a turn starts with the gate on, off when
    it ends or when listening is switched off under it."""

    def __init__(self, report: OnUserSpeaking):
        self._report = report
        self.on = False

    def set(self, on: bool) -> None:
        if on != self.on:
            self.on = on
            self._report(on)


@dataclass
class HearingParts:
    """What `build_input` makes for `build_pipeline`: the input transport's parameters, and the
    processors that follow the input (recogniser, user aggregator, bridge)."""

    gate: ListenGate
    input_params: TransportParams
    stt: FrameProcessor
    user: FrameProcessor
    bridge: Bridge
    keeper: TurnKeeper
    mute: SpeakingPlusTail  # installed only while talk-over is off
    speaking: UserSpeaking
    talk_over: ConfirmedSpeechStart | None = None  # while talk-over is on
    stats: dict = field(default_factory=lambda: {"turns": 0, "heard": 0, "dropped": 0})
    closing: bool = False

    @property
    def processors(self) -> list[FrameProcessor]:
        return [self.stt, self.user, self.bridge]

    async def listen(self, on: bool) -> None:
        """Switch listening. Off in the middle of a turn ends it, and it is never sent."""
        self.gate.set(on)
        if not on:
            self.speaking.set(False)
            if self.talk_over is not None:
                await self.talk_over.cancel()
            await self.keeper.abandon()


def build_input(
    settings: Settings,
    on_heard: OnHeard,
    on_user_speaking: OnUserSpeaking,
    *,
    stt_factory: Callable[[Settings, ListenGate], FrameProcessor] = whisper_stt,
    vad_factory: Callable = silero_vad,
    turn_analyzer_factory: Callable = smart_turn,
    voice: Voice | None = None,
    barge_in: Callable[[], Awaitable[None]] | None = None,
) -> HearingParts:
    """Build the hearing half. Raises WhisperMissing (before any device is opened).

    Talk-over applies when `talk_over.enabled` and the voice gives `voice` (George's voice as
    the output sees it) and `barge_in` (stop him and send `interrupted`).
    """
    from pipecat.audio.vad.vad_analyzer import VADParams
    from pipecat.processors.aggregators.llm_context import LLMContext
    from pipecat.processors.aggregators.llm_response_universal import (
        LLMContextAggregatorPair,
        LLMUserAggregatorParams,
    )
    from pipecat.turns.user_start import VADUserTurnStartStrategy
    from pipecat.turns.user_stop import (
        SpeechTimeoutUserTurnStopStrategy,
        TurnAnalyzerUserTurnStopStrategy,
    )
    from pipecat.turns.user_turn_strategies import (
        StrategyMode,
        UserTurnStrategies,
        UserTurnStrategiesParams,
    )

    listen = settings.listen
    talk = settings.talk_over.enabled and voice is not None and barge_in is not None
    keeper_box: list[TurnKeeper] = []
    mute_box: list[SpeakingPlusTail] = []
    # With talk-over on the microphone stays open while George speaks (mic_open_while_speaking):
    # the gate hushes only so that the helper can end a turn it ended.
    gate = ListenGate(hushed=lambda: keeper_box[0].hushing() or (not talk and mute_box[0].active()))
    keeper = TurnKeeper(gate, float(listen.max_turn_s))
    mute = SpeakingPlusTail(TAIL_MS, turn_open=lambda: keeper.turn_open)
    keeper_box.append(keeper)
    mute_box.append(mute)
    stt = stt_factory(settings, gate)

    if listen.smart_turn:
        stop = TurnAnalyzerUserTurnStopStrategy(turn_analyzer=turn_analyzer_factory(settings))
    else:
        stop = SpeechTimeoutUserTurnStopStrategy(
            user_speech_timeout=listen.end_of_turn_silence_ms / 1000
        )
    vad = vad_factory(
        VADParams(
            confidence=listen.vad_threshold,
            start_secs=listen.vad_min_speech_ms / 1000,
            stop_secs=VAD_STOP_SECS,
        )
    )
    # Talk-over reads the detector's state to tell speech from a pause. Pipecat creates it when
    # the sample rate is set (at pipeline start, to this same rate); set it now to check it.
    vad.set_sample_rate(SAMPLE_RATE)
    if not hasattr(vad, "_vad_state"):
        raise PipecatChanged("the VAD analyzer has no _vad_state")
    speaking = UserSpeaking(on_user_speaking)
    parts_box: list[HearingParts] = []
    if talk:
        start = ConfirmedSpeechStart(
            settings.talk_over,
            voice=voice,
            vad=vad,
            barge_in=barge_in,
            user_speaking=speaking.set,
            turn_open=lambda: keeper.turn_open,
            discard_segment=getattr(stt, "discard_segment", None),
            release_segment=getattr(stt, "release_segment", None),
            closing=lambda: bool(parts_box) and parts_box[0].closing,
        )
        if hasattr(stt, "await_verdicts"):
            stt.await_verdicts()
    else:
        # Pipecat's own interruption never stops George: the Bridge drops it as well.
        start = VADUserTurnStartStrategy(enable_interruptions=False)
    pair = LLMContextAggregatorPair(
        LLMContext(),
        user_params=LLMUserAggregatorParams(
            vad_analyzer=vad,
            user_turn_strategies=UserTurnStrategies(start=[start], stop=[stop, keeper]),
            user_turn_strategies_params=UserTurnStrategiesParams(stop_mode=StrategyMode.FIRST),
            # Talk-over off: deaf while George speaks. On: the rule decides (no mute, which
            # would swallow the detector's frames while he speaks).
            user_mute_strategies=[] if talk else [mute],
            user_turn_stop_timeout=USER_TURN_STOP_TIMEOUT_SECS,
            audio_idle_timeout=AUDIO_IDLE_TIMEOUT_SECS,
            empty_user_turn=None,  # no prompt is added for a turn with no words
        ),
        realtime_service_mode=False,
    )
    user = pair.user()
    keeper.user = user
    parts = HearingParts(
        gate=gate,
        input_params=input_params(gate),
        stt=stt,
        user=user,
        bridge=Bridge(),
        keeper=keeper,
        mute=mute,
        speaking=speaking,
        talk_over=start if talk else None,
    )
    parts_box.append(parts)
    started_at: list[float] = []

    @user.event_handler("on_user_turn_started")
    async def _on_started(_aggregator, _strategy):
        parts.stats["turns"] += 1
        started_at[:] = [time.monotonic()]
        if keeper.valid() and not parts.closing:
            speaking.set(True)

    @user.event_handler("on_user_turn_stopped")
    async def _on_stopped(aggregator, _strategy, message):
        valid = keeper.pop_ended() and not parts.closing
        text = " ".join((message.content or "").split())  # one line, trimmed
        aggregator.context.set_messages([])  # no model reads it: it must not grow
        took = int((time.monotonic() - started_at[0]) * 1000) if started_at else -1
        if valid and text:
            parts.stats["heard"] += 1
            logger.info(f"heard: {len(text.split())} words, {len(text)} chars, turn {took} ms")
            on_heard(text)
        elif text:
            parts.stats["dropped"] += 1
            logger.info(f"turn dropped (listening was switched): {len(text.split())} words")
        else:
            logger.info(f"turn ended with no words ({took} ms)")
        speaking.set(False)

    @user.event_handler("on_user_turn_stop_timeout")
    async def _on_stop_timeout(_aggregator):
        logger.info("turn ended by the stop timeout")

    return parts
