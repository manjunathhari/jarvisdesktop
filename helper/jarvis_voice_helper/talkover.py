"""Talk-over: the person speaks while George speaks. George dips; if the speech goes on he fades
out and stops, and the words become the next request; if it was only a cough he recovers.

Two parts:

- `Voice`: what the rule knows of George's voice, from the output's own frames (see
  `pipeline.with_gain`), and the holds on his gain. "George is speaking" includes the gap between
  two pieces of one reply and the 250 ms after his last sound, but not after an interruption.
- `ConfirmedSpeechStart`: the user turn start strategy that applies the rule (in place of
  Pipecat's `VADUserTurnStartStrategy`, only while `talk_over.enabled`).

Nothing here sleeps or starts a task: every step is taken on a frame (the detector's start and
stop frames, and the microphone frames that arrive every 20 ms while listening), so nothing can
outlive the speech, the session or shutdown. Nothing said is logged: counts and timings only.
"""

import time
from collections.abc import Awaitable, Callable
from enum import Enum

from loguru import logger
from pipecat.audio.vad.vad_analyzer import VADAnalyzer, VADState
from pipecat.frames.frames import (
    Frame,
    InputAudioRawFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.turns.user_start.base_user_turn_start_strategy import BaseUserTurnStartStrategy

from jarvis_voice_helper.gain import Gain
from jarvis_voice_helper.protocol import TalkOverSettings

TAIL_MS = 250  # as hearing.TAIL_MS: device latency, and the gap between two pieces of a reply

Clock = Callable[[], float]


class _Hold(Enum):
    """Why the gain may not go back to 1.0 by itself."""

    DIP = "dip"  # speech over George, not yet decided
    FADE = "fade"  # the stop-fade
    STOPPING = "stopping"  # George is being stopped: the output has not yet taken the interruption
    STAY = "stay"  # a false alarm with resume_if_false_alarm off: for the rest of this reply


class Voice:
    """George's voice as the talk-over rule sees it, and the gain on it.

    Fed by the output's own frames, at the output (`started`, `stopped`, `interrupted`), which is
    also where the gain is applied. The gain goes back to 1.0 at every start and stop of the
    output's sound unless a hold says otherwise, so a dip never carries into George's next sound
    after any stop, interruption, `listen off` or natural end, and nothing can leave it low.
    """

    def __init__(
        self,
        gain: Gain,
        tail_ms: int = TAIL_MS,
        clock: Clock = time.monotonic,
        turn: Callable[[], int] = lambda: 0,
    ):
        self.gain = gain
        self._tail = tail_ms / 1000
        self._clock = clock
        self._turn = turn  # the turn of the latest `say` handed to the voice
        self._reply_turn: int | None = None  # the turn at the output's last start
        self._sounding = False  # between the output's started and stopped
        self._stopped_at: float | None = None
        self._cut = False  # interrupted since the output last started: no tail
        self._hold: _Hold | None = None

    def speaking(self) -> bool:
        """Whether George is speaking, for the rule: sounding, between two pieces, or less than
        the tail after his last sound; never after an interruption."""
        if self._cut:
            return False
        if self._sounding:
            return True
        return self._stopped_at is not None and self._clock() - self._stopped_at < self._tail

    # --- from the output (called just before it hands its frame on) ---

    def started(self) -> None:
        # A new reply: after a silence longer than the tail, after an interruption, or once a
        # `say` of another turn has been handed to the voice.
        new_reply = not self.speaking() or self._turn() != self._reply_turn
        self._reply_turn = self._turn()
        if self._hold is _Hold.STAY and new_reply:
            self._hold = None  # the rest of the dipped reply is over
        self._sounding, self._cut = True, False
        # A fade back up still running across two pieces of one reply is left to finish.
        self._settle(finish_fade=new_reply)

    def stopped(self) -> None:
        self._sounding = False
        self._stopped_at = self._clock()
        if self._hold is _Hold.STOPPING:
            self._hold = None  # after an interruption the output stops once its queue is clear
        self._settle(finish_fade=False)  # another piece of this reply may follow at once

    def interrupted(self) -> None:
        """The output is taking an interruption: its queued sound is dropped next, and, if it
        was sounding, it reports its stop after that."""
        self._cut = True
        if self._hold is _Hold.STOPPING and not self._sounding:
            self._hold = None  # silent already: no stop will follow; the next start settles

    def cut(self) -> None:
        """George is being stopped (the app's `stop`): for the rule he is silent from now on.
        The gain's hold is left alone: only the output, once it has taken the interruption,
        may let the gain go back up."""
        self._cut = True

    def _settle(self, finish_fade: bool = True) -> None:
        """With no hold, the gain goes to 1.0 at once: always if it was heading lower, and if
        `finish_fade` also when a fade back up has not finished."""
        if self._hold is not None:
            return
        if self.gain.target() != 1.0 or (finish_fade and self.gain.level() != 1.0):
            self.gain.set_target(1.0, 0)

    # --- from the rule ---

    def dip(self, level: float, fade_ms: int) -> None:
        self._hold = _Hold.DIP
        self.gain.set_target(level, fade_ms)

    def fade_out(self, fade_ms: int) -> None:
        self._hold = _Hold.FADE
        self.gain.set_target(0.0, fade_ms)

    def stopping(self) -> None:
        """George is about to be stopped: the gain stays where it is until the output has taken
        the interruption (raising it sooner could play the rest of a queued chunk out loud)."""
        self._hold = _Hold.STOPPING
        self._cut = True
        if not self._sounding:
            # Silent now (tail, or between pieces), so the fade cannot run: no sample passes
            # through the gain. At 0 at once, a chunk that slips out before the interruption
            # is silent.
            self.gain.set_target(0.0, 0)

    def stay(self) -> None:
        """Keep the dip for the rest of this reply (resume_if_false_alarm off)."""
        self._hold = _Hold.STAY
        if not self.speaking():
            self._hold = None
            self._settle()

    def resume(self, fade_ms: int) -> None:
        """Back to 1.0: faded while George sounds, at once while he is silent, and, if he is
        being stopped, once the output has stopped."""
        self._hold = None
        if self.gain.target() == 1.0 and self.gain.level() == 1.0:
            return
        if self._sounding and self._cut:
            self._hold = _Hold.STOPPING
        else:
            self.gain.set_target(1.0, fade_ms if self._sounding else 0)


class _State(Enum):
    IDLE = "idle"
    DIPPED = "dipped"  # rule 1 done, waiting for barge_in_after_ms
    DECIDING = "deciding"  # barge_in_after_ms passed in a run of silence: the detector decides
    FADING = "fading"  # rule 2: the stop-fade


class ConfirmedSpeechStart(BaseUserTurnStartStrategy):
    """Starts the user's turn on the detector's speech start, as `VADUserTurnStartStrategy`
    does, unless George is speaking. Then (the talk-over rule):

    1. dip George (if `duck_on_speech`) and send `user_speaking on`;
    2. if the speech is still going `barge_in_after_ms` later (of microphone sound, which is
       time as the microphone delivers it): fade George out over
       `stop_fade_ms`, stop him (`barge_in`: the path `stop` takes, then `interrupted {turn}`,
       sent even if he has gone quiet meanwhile), and start the turn. The recogniser's segment
       began at the detector's start, with its pre-roll, so the first word is in the turn;
    3. if it ends first: recover (`resume_if_false_alarm`), no turn, `user_speaking off`.

    "Still going" is what the detector hears at that moment: if it is in a run of silence then
    (its STOPPING state) the decision waits for its verdict, so a sound that ended a moment
    before is not taken for speech that goes on. Speech that began while George spoke stays
    under this rule if he finishes meanwhile; confirmed after he has gone quiet (or after the
    app's own `stop`), nothing is left to stop, but `interrupted` is still sent for his turn
    (R33), so the app knows the words began over him. The turn itself is Pipecat's: started with
    `report_user_turn_started` and never with Pipecat's own interruption (George is stopped where
    the app's `stop` enters, after the hearing half).
    """

    def __init__(
        self,
        settings: TalkOverSettings,
        *,
        voice: Voice,
        vad: VADAnalyzer,
        barge_in: Callable[[], Awaitable[None]],
        user_speaking: Callable[[bool], None],
        turn_open: Callable[[], bool] = lambda: False,
        discard_segment: Callable[[int], None] | None = None,
        release_segment: Callable[[int], None] | None = None,
        closing: Callable[[], bool] = lambda: False,
        clock: Clock = time.monotonic,
    ):
        super().__init__(enable_interruptions=False)
        self._settings = settings
        self._voice = voice
        self._vad = vad
        self._barge_in = barge_in
        self._user_speaking = user_speaking
        self._turn_open = turn_open
        self._discard_segment = discard_segment or (lambda _n: None)
        self._release_segment = release_segment or (lambda _n: None)
        self._closing = closing
        self._clock = clock
        self._state = _State.IDLE
        self._since = 0.0  # when the speech over George was detected (for the logs)
        # Microphone audio heard since then, and since the stop-fade began, in ms. The decision
        # and the fade are timed by the sound itself, so a late or bunched frame cannot move
        # them against what the detector heard.
        self._heard_ms = 0.0
        self._fade_from_ms = 0.0
        self._starts = 0  # detector starts seen: the recogniser numbers its segments the same
        self._segment = 0  # the segment of the speech under decision
        self.stats = {"dips": 0, "false_alarms": 0, "interruptions": 0, "quiet_starts": 0}

    @property
    def deciding(self) -> bool:
        """Whether speech over George is under decision (dipped or fading)."""
        return self._state is not _State.IDLE

    async def process_frame(self, frame: Frame):
        await super().process_frame(frame)
        if isinstance(frame, VADUserStartedSpeakingFrame):
            self._starts += 1
        if self._closing():
            if isinstance(frame, VADUserStartedSpeakingFrame):
                self._release_segment(self._starts)
            self._settle(keep=True)
            return
        if isinstance(frame, VADUserStartedSpeakingFrame):
            await self._speech_started()
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            if self._state in (_State.DIPPED, _State.DECIDING):
                self._false_alarm()
            elif self._state is _State.FADING:
                await self._commit()  # confirmed speech, stopped during the fade: go on at once
        elif isinstance(frame, InputAudioRawFrame) and self._state is not _State.IDLE:
            rate = (frame.sample_rate or 16000) * max(1, frame.num_channels)
            self._heard_ms += len(frame.audio) / 2 / rate * 1000
            if self._state is _State.DIPPED and self._heard_ms >= self._settings.barge_in_after_ms:
                self._state = _State.DECIDING
            if self._state is _State.DECIDING and self._detector_hears_speech():
                await self._confirm()
            elif (
                self._state is _State.FADING
                and self._heard_ms - self._fade_from_ms >= self._settings.stop_fade_ms
            ):
                await self._commit()

    async def cancel(self) -> None:
        """`listen off`: drop the decision and let George recover. The caller sends
        `user_speaking off`; the half-heard segment is stale by the gate's epoch."""
        if self._state is not _State.IDLE:
            self._settle(keep=True)
            self._voice.resume(self._settings.resume_fade_ms)
            logger.info("talk-over: listening switched off while deciding; George recovers")

    async def cleanup(self):
        await super().cleanup()
        self._settle(keep=True)

    def _settle(self, *, keep: bool) -> None:
        """End the decision, giving the recogniser its verdict on the segment (exactly once)."""
        if self._state is _State.IDLE:
            return
        self._state = _State.IDLE
        if keep:
            self._release_segment(self._segment)
        else:
            self._discard_segment(self._segment)

    def _detector_hears_speech(self) -> bool:
        # The analyzer's own state, updated by the frame being processed (the VAD controller
        # analyses each frame before the turn strategies see it). Private in Pipecat 1.17.0.
        return getattr(self._vad, "_vad_state", VADState.QUIET) == VADState.SPEAKING

    async def _speech_started(self) -> None:
        if self._state is not _State.IDLE:
            self._release_segment(self._starts)  # (cannot happen: a start follows a stop)
            return
        if not self._voice.speaking():
            self.stats["quiet_starts"] += 1
            self._release_segment(self._starts)  # nothing to decide about this segment
            await self.report_user_turn_started()  # rule 4: as in Task 4
            return
        self._state = _State.DIPPED
        self._since = self._clock()
        self._heard_ms = 0.0
        self._segment = self._starts
        self.stats["dips"] += 1
        if self._settings.duck_on_speech:
            self._voice.dip(self._settings.duck_volume, self._settings.duck_fade_ms)
        self._user_speaking(True)
        logger.info("talk-over: speech while George speaks; deciding")

    async def _confirm(self) -> None:
        if not self._voice.speaking():
            await self._commit()  # he has gone quiet meanwhile: nothing to stop
            return
        self._voice.fade_out(self._settings.stop_fade_ms)
        if self._settings.stop_fade_ms <= 0:
            await self._commit()
            return
        self._state = _State.FADING
        self._fade_from_ms = self._heard_ms
        heard = int(self._heard_ms)
        logger.info(f"talk-over: speech still going after {heard} ms of sound; fading George out")

    async def _commit(self) -> None:
        self._settle(keep=True)
        # The speech began over George (rules 1 to 3), so the app is always told (R33): even if
        # he has gone quiet since and nothing is left to stop, his last words may be in it.
        self.stats["interruptions"] += 1
        if self._voice.speaking():
            self._voice.stopping()
        else:
            self._voice.resume(0)  # nothing to fade: the gain goes straight back to 1.0
        await self._barge_in()
        took = int((self._clock() - self._since) * 1000)
        logger.info(f"talk-over: turn started {took} ms after the speech was detected")
        await self.report_user_turn_started()

    def _false_alarm(self) -> None:
        self.stats["false_alarms"] += 1
        open_turn = self._turn_open()
        # Never transcribed, unless it belongs to an open turn: it is no request.
        self._settle(keep=open_turn)
        if self._settings.resume_if_false_alarm:
            self._voice.resume(self._settings.resume_fade_ms)
        else:
            self._voice.stay()
        if not open_turn:
            self._user_speaking(False)
        took = int((self._clock() - self._since) * 1000)
        logger.info(f"talk-over: speech ended after {took} ms; false alarm, nothing stopped")
