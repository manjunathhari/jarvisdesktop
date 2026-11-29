"""Loop smoke test of the real helper program (standard library only; not collected by pytest).

    python tests/smoke_loop.py --exe <program and args...> --model M --voices V [--whisper W]

Starts the program with `--output null`, sends hello and one say, and requires ready, speaking on,
speaking off; then a turn whose first say is a lone bullet (the real voice makes no sound of it)
and whose second is a short sentence, which must reach speaking on within 2.9 s; then a clean exit 0
on shutdown, and protocol lines only on stdout. With `--whisper W` the hello also turns listening
on (and the program gets `--input null`, a microphone that never makes a sound): ready must say
listens true, and after `listen on` and about a second no `heard` or `error` line may arrive and
the program must still be running; then `listen off` and the speaking checks above. Any timeout
or wrong line kills the child, prints its stderr and stdout and exits 1.
"""

import argparse
import json
import os
import queue
import subprocess
import sys
import threading
import time

PHRASE = "Good evening, Manj. All systems are ready."
SHORT = "All good."  # quick to synthesize, so the 2 s budget below measures a delay, not the voice
LISTEN_QUIET_SECS = 1.0  # how long a silent microphone is watched after `listen on`
READY_SECS, SPEAK_SECS, EXIT_SECS = 180, 120, 30
AFTER_SKIPPED_SECS = (
    2.9  # Pipecat holds a silent piece 3 s, so a delay shows; leaves slow-runner room
)


def listening_problem(raw_lines: list[bytes], alive: bool) -> str | None:
    """The problem with a second of a silent microphone, or None. Never repeats what was heard."""
    for raw in raw_lines:
        try:
            got = json.loads(raw)
        except ValueError:
            return f"stdout line is not protocol JSON: {raw!r}"
        kind = got.get("type") if isinstance(got, dict) else None
        if kind == "heard":
            return "a heard line arrived from a silent microphone"
        if kind == "error":
            return f"an error line arrived while listening: {raw!r}"
    if not alive:
        return "the program ended while listening"
    return None


def main() -> int:
    # --exe takes everything up to the next --model or --voices (the program and its arguments).
    argv = sys.argv[1:]
    if "--exe" not in argv:
        print(__doc__, file=sys.stderr)
        return 2
    start = argv.index("--exe") + 1
    end = start
    while end < len(argv) and argv[end] not in ("--model", "--voices", "--whisper"):
        end += 1
    exe = argv[start:end]
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--voices", required=True)
    parser.add_argument("--whisper")
    args = parser.parse_args(argv[: start - 1] + argv[end:])
    args.exe = exe

    env = {**os.environ, "JARVIS_HELPER_DEBUG_STACKS": "60"}
    child = subprocess.Popen(
        [*args.exe, "--output", "null", *(["--input", "null"] if args.whisper else [])],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    lines: queue.Queue[bytes | None] = queue.Queue()
    stdout_all, stderr_all = bytearray(), bytearray()

    def read_stdout():
        for raw in iter(child.stdout.readline, b""):
            stdout_all.extend(raw)
            lines.put(raw)
        lines.put(None)

    def drain_stderr():
        while chunk := child.stderr.read(4096):
            stderr_all.extend(chunk)

    threading.Thread(target=read_stdout, daemon=True).start()
    threading.Thread(target=drain_stderr, daemon=True).start()

    def fail(why: str) -> int:
        child.kill()
        child.wait()
        time.sleep(0.2)
        print(f"SMOKE FAILED: {why}", file=sys.stderr)
        print(f"stdout: {bytes(stdout_all)!r}", file=sys.stderr)
        print(f"stderr:\n{bytes(stderr_all).decode(errors='replace')}", file=sys.stderr)
        return 1

    def send(message: dict) -> None:
        child.stdin.write(json.dumps(message).encode() + b"\n")
        child.stdin.flush()

    def expect(wanted: dict, secs: float) -> str | None:
        """Wait for a protocol line equal to `wanted` on its keys; return a problem or None."""
        deadline = time.monotonic() + secs
        while True:
            try:
                raw = lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                return f"no {wanted} within {secs} s"
            if raw is None:
                return f"stdout ended before {wanted}"
            try:
                got = json.loads(raw)
            except ValueError:
                return f"stdout line is not protocol JSON: {raw!r}"
            if not isinstance(got, dict) or "type" not in got:
                return f"stdout line is not a protocol message: {raw!r}"
            if all(got.get(k) == v for k, v in wanted.items()):
                return None
            return f"expected {wanted}, got {got}"

    hello = {
        "type": "hello",
        "protocol": 2,
        "settings": {
            "voice": "bm_george",
            "tts_speed": 1.0,
            "model_path": args.model,
            "voices_path": args.voices,
            "output_device": None,
        },
    }
    if args.whisper:
        hello["settings"]["listen"] = {"enabled": True, "whisper_path": args.whisper}
    send(hello)
    wanted_ready = {"type": "ready", "listens": True} if args.whisper else {"type": "ready"}
    if problem := expect(wanted_ready, READY_SECS):
        return fail(problem)
    if args.whisper:
        send({"type": "listen", "on": True})
        time.sleep(LISTEN_QUIET_SECS)
        arrived = []
        while not lines.empty():
            raw = lines.get()
            if raw:
                arrived.append(raw)
        if problem := listening_problem(arrived, child.poll() is None):
            return fail(f"listening: {problem}")
        send({"type": "listen", "on": False})
    send({"type": "say", "turn": 1, "text": PHRASE})
    for wanted in ({"type": "speaking", "on": True}, {"type": "speaking", "on": False}):
        if problem := expect(wanted, SPEAK_SECS):
            return fail(problem)
    send({"type": "say", "turn": 2, "text": "\u2022"})
    send({"type": "say", "turn": 2, "text": SHORT})
    if problem := expect({"type": "speaking", "on": True, "turn": 2}, AFTER_SKIPPED_SECS):
        return fail(f"after a piece with nothing to say: {problem}")
    if problem := expect({"type": "speaking", "on": False, "turn": 2}, SPEAK_SECS):
        return fail(problem)
    send({"type": "shutdown"})
    try:
        code = child.wait(timeout=EXIT_SECS)
    except subprocess.TimeoutExpired:
        return fail(f"no exit within {EXIT_SECS} s of shutdown")
    if code != 0:
        return fail(f"exit code {code}, wanted 0")
    time.sleep(0.2)
    rest = []
    while not lines.empty():
        raw = lines.get()
        if raw:
            rest.append(raw)
    for raw in rest:
        try:
            json.loads(raw)
        except ValueError:
            return fail(f"stdout line is not protocol JSON: {raw!r}")
    listened = "listening on and off with a silent microphone, " if args.whisper else ""
    print(
        f"SMOKE OK: ready, {listened}speaking on, speaking off, no wait after a skipped piece, "
        "exit 0, stdout is protocol lines only"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
