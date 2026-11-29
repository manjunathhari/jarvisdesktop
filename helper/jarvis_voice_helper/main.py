"""Helper main loop: hello handshake, then say/stop/shutdown until shutdown or end of file."""

import argparse
import asyncio
import contextlib
import logging
import os
import sys
import threading
from collections.abc import AsyncIterable, Callable
from pathlib import Path
from typing import BinaryIO

from jarvis_voice_helper import protocol
from jarvis_voice_helper.protocol import (
    BAD_HELLO,
    INTERNAL,
    MODEL_MISSING,
    NO_INPUT_DEVICE,
    NO_OUTPUT_DEVICE,
    WHISPER_MISSING,
    Error,
    Heard,
    Hello,
    Interrupted,
    Listen,
    ModelMissing,
    NoOutputDevice,
    Ready,
    Say,
    Shutdown,
    Speaker,
    Speaking,
    Stop,
    UserSpeaking,
    WhisperMissing,
)

Writer = Callable[[str], None]
# Called as factory(on_speaking, on_heard=..., on_user_speaking=...).
SpeakerFactory = Callable[..., Speaker]


def _fail(writer: Writer, code: str, message: str, exit_code: int) -> int:
    writer(protocol.encode(Error(code=code, message=message)))
    return exit_code


async def run(reader: AsyncIterable[str], writer: Writer, speaker_factory: SpeakerFactory) -> int:
    """Run the helper. `reader` yields text lines; `writer` takes one line without newline.

    The speaker's `say` should return promptly (queue the text) so `stop` stays responsive.
    """
    lines = aiter(reader)

    try:
        first = await anext(lines)
    except StopAsyncIteration:
        return _fail(writer, BAD_HELLO, "input ended before hello", 2)
    try:
        hello = protocol.parse(first.strip())
    except Exception:
        hello = None
    if not isinstance(hello, Hello) or hello.protocol != protocol.PROTOCOL_VERSION:
        return _fail(
            writer, BAD_HELLO, "first line must be a protocol 2 hello with valid settings", 2
        )

    def on_speaking(on: bool, turn: int) -> None:
        writer(protocol.encode(Speaking(on=on, turn=turn)))

    def on_heard(text: str) -> None:
        # What was said goes to stdout as protocol, never to stderr.
        writer(protocol.encode(Heard(text=text)))

    def on_user_speaking(on: bool) -> None:
        writer(protocol.encode(UserSpeaking(on=on)))

    def on_interrupted(turn: int) -> None:
        writer(protocol.encode(Interrupted(turn=turn)))

    speaker = speaker_factory(on_speaking, on_heard=on_heard, on_user_speaking=on_user_speaking)
    if hasattr(speaker, "on_interrupted"):  # a speaker that can be talked over
        speaker.on_interrupted = on_interrupted  # type: ignore[attr-defined]
    try:
        await speaker.start(hello.settings)
    except NoOutputDevice as exc:
        await _close_quietly(speaker)
        return _fail(writer, NO_OUTPUT_DEVICE, str(exc), 3)
    except WhisperMissing as exc:
        await _close_quietly(speaker)
        return _fail(writer, WHISPER_MISSING, str(exc), 3)
    except ModelMissing as exc:
        await _close_quietly(speaker)
        return _fail(writer, MODEL_MISSING, str(exc), 4)
    except Exception as exc:
        await _close_quietly(speaker)
        return _fail(writer, INTERNAL, type(exc).__name__, 1)
    listens = hello.settings.listen.enabled and bool(getattr(speaker, "listens", False))
    if hello.settings.listen.enabled and not listens:
        # Never silently deaf: the app keeps its own ears on.
        problem = getattr(speaker, "input_problem", None) or "the helper cannot listen"
        writer(protocol.encode(Error(code=NO_INPUT_DEVICE, message=problem)))
    writer(protocol.encode(Ready(voice=hello.settings.voice, listens=listens)))

    failure = asyncio.create_task(speaker.wait_failure())

    async def next_line() -> str:
        return await anext(lines)

    try:
        while True:
            pending = asyncio.create_task(next_line())
            await asyncio.wait({pending, failure}, return_when=asyncio.FIRST_COMPLETED)
            if failure.done():
                pending.cancel()
                reason = failure.result()
                await _close_quietly(speaker)
                return _fail(writer, INTERNAL, reason, 1)
            try:
                raw = pending.result()
            except StopAsyncIteration:
                break
            msg = protocol.parse(raw.strip())
            if isinstance(msg, Shutdown):
                break
            if isinstance(msg, Say) and msg.text.strip():
                await speaker.say(msg.turn, msg.text)
            elif isinstance(msg, Stop):
                await speaker.stop()
            elif isinstance(msg, Listen) and listens:
                await speaker.listen(msg.on)  # type: ignore[attr-defined]
    except Exception as exc:
        failure.cancel()
        await _close_quietly(speaker)
        return _fail(writer, INTERNAL, type(exc).__name__, 1)
    failure.cancel()
    await speaker.close()
    return 0


async def _close_quietly(speaker: Speaker) -> None:
    try:
        await speaker.close()
    except Exception as exc:
        print(f"close failed: {type(exc).__name__}", file=sys.stderr)


class StdinLines:
    """Lines from a binary stream, read on a background thread and handed to the event loop.

    Splits on b"\\n" only (reply text may hold U+2028, U+2029 or U+0085) and ignores lines that
    are not valid UTF-8. Reading stdin through asyncio pipes is unreliable on Windows.
    """

    def __init__(self, stream: BinaryIO):
        self._stream = stream

    def __aiter__(self):
        return self._lines()

    async def _lines(self):
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[str | None] = asyncio.Queue()

        def pump() -> None:
            try:
                for raw in iter(self._stream.readline, b""):
                    try:
                        text = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        continue
                    loop.call_soon_threadsafe(queue.put_nowait, text)
            except (OSError, ValueError):
                pass
            with contextlib.suppress(RuntimeError):  # the loop may already be closed
                loop.call_soon_threadsafe(queue.put_nowait, None)

        threading.Thread(target=pump, name="stdin-reader", daemon=True).start()
        while (line := await queue.get()) is not None:
            yield line


def make_writer(stream: BinaryIO) -> Writer:
    """A writer that sends each protocol line as UTF-8 plus a newline and flushes at once."""
    lock = threading.Lock()

    def write(line: str) -> None:
        with lock:
            try:
                stream.write(line.encode("utf-8") + b"\n")
                stream.flush()
            except (OSError, ValueError):
                pass  # the app has gone; its end of stdin follows

    return write


def protect_stdin() -> BinaryIO:
    """Give the reader thread a private copy of stdin; everything else gets the null device.

    On Windows a blocking read on a synchronous pipe makes every other operation on that pipe
    wait for it. Native libraries (numpy's runtime, for one) look at the standard input handle
    while they load, so with the reader blocked they wait for ever and the helper hangs after
    the hello. Descriptor 0 and the Win32 standard input handle therefore point at the null
    device, and only the reader holds the pipe. Do not remove this, and do not hide it by
    importing the heavy modules earlier: later native loads would still hang.
    """
    private = os.dup(0)  # not inheritable, and only the reader uses it
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    if null != 0:
        os.close(null)
    if sys.platform == "win32":
        import ctypes
        import msvcrt

        ctypes.windll.kernel32.SetStdHandle(-10, msvcrt.get_osfhandle(0))  # STD_INPUT_HANDLE
    sys.stdin = open(os.devnull, encoding="utf-8")  # noqa: SIM115 (lives as long as the process)
    return os.fdopen(private, "rb", buffering=0)


def protect_stdout() -> BinaryIO:
    """Keep the real stdout for protocol lines only; everything else is sent to stderr."""
    sys.stdout.flush()
    protocol_out = os.fdopen(os.dup(1), "wb", buffering=0)
    os.dup2(2, 1)  # C-level prints go to stderr too
    sys.stdout = sys.stderr
    return protocol_out


WARNING_NO = 30  # loguru's severity number for WARNING


_FORMAT = (
    "{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | {name}:{function}:{line} - "
    "{message}\n{exception}"
)
_WITHHELD = (
    "{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | {name}:{function}:{line} - "
    "(message withheld: it may contain spoken text)\n"
)


def _is_pipecat(record) -> bool:
    return record["name"].startswith("pipecat")


def _keep(record) -> bool:
    """Pipecat's DEBUG logs hold the spoken text, so its records below WARNING are dropped."""
    return not (_is_pipecat(record) and record["level"].no < WARNING_NO)


def _format(record) -> str:
    """Pipecat's WARNING and ERROR messages can carry the spoken text.

    Examples in 1.17.0: tts_service "not speaking [{text}]" and "produced no audio, not adding
    [{dropped_text}]" (WARNING); ai_service "exception processing {frame}" and the pipeline
    worker's "Something went wrong: {frame}" (frames and exceptions that hold the text). From
    WARNING up only where a Pipecat call came from is kept: never its message or traceback.
    """
    return _WITHHELD if _is_pipecat(record) else _FORMAT


_STDLIB_WITHHELD = "(message withheld: it may contain spoken or heard text)"


def _withholding_record_factory(make):
    """Records of stdlib loggers carry no message text: only logger name and level survive.

    faster_whisper and ctranslate2 (speech recognition) and kokoro_onnx log through stdlib
    logging, some with handlers of their own, which no handler-level filter could cover; the
    record factory is the one place every record is made.
    """

    def factory(*args, **kwargs):
        record = make(*args, **kwargs)
        record.msg, record.args = _STDLIB_WITHHELD, None
        record.exc_info = record.exc_text = record.stack_info = None
        return record

    return factory


def configure_logging(stream=None) -> None:
    """Logs go to stderr at INFO or above, and what is spoken or heard is never in them."""
    from loguru import logger

    logger.remove()
    logger.add(
        stream if stream is not None else sys.stderr, level="INFO", filter=_keep, format=_format
    )
    # kokoro_onnx has its own stdlib logger (level from LOG_LEVEL, its own stderr handler) that
    # logs phonemes at DEBUG, outside the filter above.
    logging.getLogger("kokoro_onnx").setLevel(logging.WARNING)
    # No stdlib logger (faster_whisper logs at INFO and DEBUG, kokoro_onnx at DEBUG) may emit
    # below WARNING, whatever its own level or handlers; from WARNING up the text is withheld.
    logging.disable(logging.INFO)
    if not getattr(logging.getLogRecordFactory(), "_jarvis_withholds", False):
        factory = _withholding_record_factory(logging.getLogRecordFactory())
        factory._jarvis_withholds = True  # type: ignore[attr-defined]
        logging.setLogRecordFactory(factory)


def _real_speaker_factory(output: str = "device", input_: str = "device") -> SpeakerFactory:
    def factory(
        on_speaking: Callable[[bool, int], None],
        *,
        on_heard: Callable[[str], None],
        on_user_speaking: Callable[[bool], None],
    ) -> Speaker:
        from jarvis_voice_helper.pipeline import (
            PipecatSpeaker,
            local_input,
            local_output,
            null_input,
            null_output,
        )

        return PipecatSpeaker(
            on_speaking,
            on_heard=on_heard,
            on_user_speaking=on_user_speaking,
            sink_factory=null_output if output == "null" else local_output,
            input_factory=null_input if input_ == "null" else local_input,
        )

    return factory


def main(argv: list[str] | None = None) -> int:
    # Before anything imports kokoro_onnx: it reads LOG_LEVEL at import, and at DEBUG it logs the
    # phonemes of every sentence (what is said) to stderr. The app clears it too; the helper
    # does not rely on that.
    os.environ.pop("LOG_LEVEL", None)
    # Sound stays on the PC: models load from local paths only, and nothing is fetched or
    # reported. Smart Turn would write the user's audio to disk with this set.
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    os.environ.pop("PIPECAT_SMART_TURN_LOG_DATA", None)
    parser = argparse.ArgumentParser(prog="jarvis_voice_helper")
    parser.add_argument("--selftest", metavar="PATH", help="speak a test phrase into a WAV file")
    parser.add_argument(
        "--selftest-listen",
        action="store_true",
        help="hear a synthesised test phrase through the listening pipeline (no sound device)",
    )
    parser.add_argument("--model")
    parser.add_argument("--voices")
    parser.add_argument("--whisper", help="with --selftest-listen: the Whisper model folder")
    parser.add_argument(
        "--output",
        choices=["device", "null"],
        default="device",
        help="diagnostic: 'null' discards the audio in real time instead of using the sound "
        "device (default: device)",
    )
    parser.add_argument(
        "--input",
        choices=["device", "null"],
        default="device",
        help="diagnostic: 'null' is a microphone that never produces sound (default: device)",
    )
    parser.add_argument(
        "--require-audio-lib",
        action="store_true",
        help="with --selftest: also fail if the sound library (pyaudio) cannot be imported",
    )
    args = parser.parse_args(argv)

    if args.selftest_listen:
        if not (args.model and args.voices and args.whisper):
            parser.error("--selftest-listen needs --model, --voices and --whisper")
        configure_logging()
        from jarvis_voice_helper import selftest

        return selftest.run_listen(args.model, args.voices, args.whisper)

    if args.selftest:
        if not (args.model and args.voices):
            parser.error("--selftest needs --model and --voices")
        configure_logging()
        from jarvis_voice_helper import selftest

        return selftest.run(
            Path(args.selftest), args.model, args.voices, require_audio_lib=args.require_audio_lib
        )

    private_stdin = protect_stdin()  # first, before any thread or heavy import
    protocol_out = protect_stdout()
    configure_logging()
    return asyncio.run(
        run(
            StdinLines(private_stdin),
            make_writer(protocol_out),
            _real_speaker_factory(args.output, args.input),
        )
    )
