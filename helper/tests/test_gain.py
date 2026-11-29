"""The gain on George's voice: a per-sample linear ramp toward a target, continuous across calls."""

import itertools
import struct

from jarvis_voice_helper.gain import Gain

RATE = 24000


def pcm(samples) -> bytes:
    return struct.pack(f"<{len(samples)}h", *samples)


def unpack(audio: bytes) -> list[int]:
    return list(struct.unpack(f"<{len(audio) // 2}h", audio))


def test_a_80_ms_fade_reaches_its_target_after_1920_samples_and_is_monotonic():
    gain = Gain(RATE)
    gain.set_target(0.3, 80)
    out = unpack(gain.apply(pcm([10000] * 3000)))
    assert all(a >= b for a, b in itertools.pairwise(out))  # never rises
    assert out[0] < 10000  # the fade starts at once
    assert out[1918] > 3000  # not there before its 1,920th sample
    assert out[1919] == 3000  # there at its 1,920th
    assert set(out[1919:]) == {3000}  # and stays
    assert gain.level() == 0.3


def test_a_fade_split_across_three_calls_equals_one_call():
    audio = pcm([(i * 37) % 20000 - 10000 for i in range(2400)])
    one = Gain(RATE)
    one.set_target(0.3, 80)
    whole = one.apply(audio)
    split = Gain(RATE)
    split.set_target(0.3, 80)
    parts = split.apply(audio[: 1001 * 2]) + split.apply(audio[1001 * 2 : 1700 * 2])
    parts += split.apply(audio[1700 * 2 :])
    assert parts == whole
    assert split.level() == one.level() == 0.3


def test_fade_ms_zero_jumps():
    gain = Gain(RATE)
    gain.set_target(0.0, 0)
    assert gain.level() == 0.0
    assert unpack(gain.apply(pcm([20000, -20000, 5]))) == [0, 0, 0]
    gain.set_target(1.0, 0)
    assert gain.level() == 1.0
    assert unpack(gain.apply(pcm([20000, -20000, 5]))) == [20000, -20000, 5]


def test_silence_in_gives_silence_out():
    gain = Gain(RATE)
    gain.set_target(0.3, 80)
    assert gain.apply(bytes(4000)) == bytes(4000)
    gain.set_target(1.0, 250)
    assert gain.apply(bytes(4000)) == bytes(4000)


def test_full_scale_input_never_wraps():
    full = pcm([32767, -32768] * 1000)
    gain = Gain(RATE)
    assert gain.apply(full) == full  # at 1.0 the samples are untouched
    gain.set_target(0.5, 40)
    gain.apply(full)
    gain.set_target(1.0, 40)  # back up: the ramp never overshoots 1.0
    out = unpack(gain.apply(full))
    assert max(out) <= 32767 and min(out) >= -32768
    assert all((v >= 0) == (i % 2 == 0) for i, v in enumerate(out))  # no sign flips
    assert out[-2:] == [32767, -32768]


def test_a_new_target_starts_from_where_the_last_fade_got_to():
    gain = Gain(RATE)
    gain.set_target(0.0, 100)  # 2,400 samples
    gain.apply(pcm([10000] * 1200))  # half way: 0.5
    assert abs(gain.level() - 0.5) < 1e-9
    gain.set_target(1.0, 50)  # 1,200 samples from 0.5
    out = unpack(gain.apply(pcm([10000] * 1300)))
    assert all(a <= b for a, b in itertools.pairwise(out))
    assert out[1199] == 10000 and gain.level() == 1.0


def test_levels_outside_zero_to_one_are_clamped():
    gain = Gain(RATE)
    gain.set_target(2.0, 0)
    assert gain.level() == 1.0
    gain.set_target(-1.0, 0)
    assert gain.level() == 0.0
    assert gain.apply(b"") == b""
