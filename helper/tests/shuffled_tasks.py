"""Run pytest with Pipecat's tasks shaken into other orders (not collected by pytest):

    uv run python tests/shuffled_tasks.py [--coarse] [--strong] [--seed N] tests/test_hearing.py

Every time a frame processor is about to take a frame from its input, process or audio queue,
and every time the recogniser starts transcribing a segment, it first yields to the event loop,
or sleeps up to 8 ms (15 ms with --strong), at random. So frames are handled by Pipecat's tasks
in different interleavings from run to run (the order within one queue is kept: only which
task goes first changes), as a loaded or slow machine might. With --coarse the Windows-like
timer of coarse_timer.py is added. The seed is printed, but the sleeps interact with the clock,
so a seed does not replay a run exactly.
"""

import os
import random
import sys

sys.path.insert(0, os.path.dirname(__file__))

args = sys.argv[1:]
coarse = "--coarse" in args
strong = "--strong" in args  # shake half the time, sleeping up to 15 ms a quarter of the time
args = [a for a in args if a not in ("--coarse", "--strong")]
YIELD, SLEEP, LONGEST = (0.5, 0.75, 0.015) if strong else (0.35, 0.45, 0.008)
seed = random.randrange(1_000_000)  # noqa: S311 (test ordering, not security)
if "--seed" in args:
    i = args.index("--seed")
    seed = int(args[i + 1])
    del args[i : i + 2]

if coarse:
    import coarse_timer

    coarse_timer.install()

import asyncio  # noqa: E402

rng = random.Random(seed)  # noqa: S311


async def shake() -> None:
    roll = rng.random()
    if roll < YIELD:
        await asyncio.sleep(0)
    elif roll < SLEEP:
        await asyncio.sleep(rng.random() * LONGEST)


from pipecat.processors import frame_processor  # noqa: E402
from pipecat.services import stt_service  # noqa: E402
from pipecat.utils import frame_queue  # noqa: E402

for cls in (frame_processor.FrameProcessorQueue, frame_queue.FrameQueue):
    original_get = cls.get

    async def get(self, _original=original_get):
        # Before taking the frame, never after: Pipecat hands a frame from a queue to its task
        # with no suspension in between, and an interruption resets the output's audio queue
        # without cancelling its task. Holding a frame already taken across a yield would play
        # it after that reset, an order Pipecat itself never produces.
        await shake()
        return await _original(self)

    cls.get = get

original_push = stt_service.SegmentedSTTService._push_segment_frames


async def push_segment_frames(self, audio):
    await shake()
    await original_push(self, audio)


stt_service.SegmentedSTTService._push_segment_frames = push_segment_frames

import pytest  # noqa: E402

print(f"shuffled_tasks: seed={seed} coarse={coarse} strong={strong}", flush=True)
sys.exit(pytest.main(args))
