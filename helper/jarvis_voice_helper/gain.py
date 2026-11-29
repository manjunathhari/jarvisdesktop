"""The gain on George's voice, applied to the samples just before they reach the sound device.

Pure: no Pipecat, no clock. The fade advances by the samples it is given, so a fade of
`fade_ms` lasts exactly that much sound whatever the chunk sizes, and continues across calls.
"""

import array
import sys


class Gain:
    """A linear ramp per sample toward a target level in [0, 1], 16-bit mono PCM in and out."""

    def __init__(self, sample_rate: int):
        self._rate = sample_rate
        self._level = 1.0
        self._start = 1.0  # the level the current fade began at
        self._target = 1.0
        self._steps = 0  # samples the current fade lasts
        self._done = 0  # samples of it applied so far

    def level(self) -> float:
        """The level the next sample would be scaled by, before its own step."""
        return self._level

    def target(self) -> float:
        return self._target

    def set_target(self, level: float, fade_ms: int) -> None:
        """Fade from wherever the gain is now to `level` over `fade_ms` of sound (0: at once)."""
        level = min(1.0, max(0.0, float(level)))
        steps = max(0, round(self._rate * fade_ms / 1000))
        self._start, self._target, self._done = self._level, level, 0
        self._steps = steps
        if steps == 0:
            self._level = level

    def apply(self, pcm16: bytes) -> bytes:
        """Scale 16-bit little-endian mono PCM, advancing the fade one step per sample."""
        count = len(pcm16) // 2
        if count == 0:
            return pcm16
        ramping = self._done < self._steps
        if not ramping and self._level == 1.0:
            return pcm16
        if not ramping and self._level == 0.0:
            return bytes(count * 2) + pcm16[count * 2 :]
        samples = array.array("h")
        samples.frombytes(pcm16[: count * 2])
        if sys.byteorder == "big":
            samples.byteswap()
        level = self._level
        start, span, steps, done = self._start, self._target - self._start, self._steps, self._done
        for i in range(count):
            if done < steps:
                done += 1
                level = self._target if done == steps else start + span * done / steps
            value = round(samples[i] * level)
            samples[i] = 32767 if value > 32767 else -32768 if value < -32768 else value
        self._level, self._done = level, done
        if sys.byteorder == "big":
            samples.byteswap()
        return samples.tobytes() + pcm16[count * 2 :]
