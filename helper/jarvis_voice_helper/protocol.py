"""JSON-lines message format between the desktop app and the voice helper."""

import json
import math
from dataclasses import asdict, dataclass
from typing import Protocol

PROTOCOL_VERSION = 2
HELPER_VERSION = "2.0.0"

BAD_HELLO = "bad_hello"
MODEL_MISSING = "model_missing"
NO_OUTPUT_DEVICE = "no_output_device"
NO_INPUT_DEVICE = "no_input_device"
WHISPER_MISSING = "whisper_missing"
INTERNAL = "internal"

DEFAULT_FIRST_CHUNK_MAX_WORDS = 12


class NoOutputDevice(Exception):
    """No usable audio output device (exit code 3)."""


class ModelMissing(Exception):
    """The speech model or voices file is missing (exit code 4)."""


class WhisperMissing(Exception):
    """The speech recognition model is missing or cannot be loaded (exit code 3)."""


class NoInputDevice(Exception):
    """No usable microphone: the helper speaks but does not listen (`ready.listens` false)."""


@dataclass(frozen=True)
class ListenSettings:
    """`hello.settings.listen`, parsed and range-checked."""

    enabled: bool = False
    whisper_path: str | None = None
    input_device: int | None = None
    vad_threshold: float = 0.5
    vad_min_speech_ms: int = 250
    vad_pre_roll_ms: int = 300
    smart_turn: bool = True
    end_of_turn_silence_ms: int = 700
    max_turn_s: int = 30


@dataclass(frozen=True)
class TalkOverSettings:
    """`hello.settings.talk_over`. A missing block means `enabled` false and these defaults."""

    enabled: bool = False
    duck_on_speech: bool = True
    duck_volume: float = 0.3
    duck_fade_ms: int = 80
    barge_in_after_ms: int = 300
    stop_fade_ms: int = 60
    resume_if_false_alarm: bool = True
    resume_fade_ms: int = 250


@dataclass(frozen=True)
class Settings:
    voice: str
    tts_speed: float
    model_path: str
    voices_path: str
    output_device: int | None
    first_chunk_max_words: int = DEFAULT_FIRST_CHUNK_MAX_WORDS
    listen: ListenSettings = ListenSettings()
    talk_over: TalkOverSettings = TalkOverSettings()


@dataclass(frozen=True)
class Hello:
    protocol: int
    settings: Settings


@dataclass(frozen=True)
class Say:
    turn: int
    text: str


@dataclass(frozen=True)
class Stop:
    pass


@dataclass(frozen=True)
class Shutdown:
    pass


@dataclass(frozen=True)
class Listen:
    on: bool


@dataclass(frozen=True)
class Ready:
    voice: str
    protocol: int = PROTOCOL_VERSION
    helper_version: str = HELPER_VERSION
    listens: bool = False


@dataclass(frozen=True)
class Speaking:
    on: bool
    turn: int


@dataclass(frozen=True)
class UserSpeaking:
    on: bool


@dataclass(frozen=True)
class Heard:
    """What the user said: one line, trimmed, never empty (the encoder refuses anything else)."""

    text: str


@dataclass(frozen=True)
class Interrupted:
    turn: int


@dataclass(frozen=True)
class Error:
    code: str
    message: str


Message = (
    Hello
    | Say
    | Stop
    | Shutdown
    | Listen
    | Ready
    | Speaking
    | UserSpeaking
    | Heard
    | Interrupted
    | Error
)

_TYPES: dict[type, str] = {
    Hello: "hello",
    Say: "say",
    Stop: "stop",
    Shutdown: "shutdown",
    Listen: "listen",
    Ready: "ready",
    Speaking: "speaking",
    UserSpeaking: "user_speaking",
    Heard: "heard",
    Interrupted: "interrupted",
    Error: "error",
}


def encode(msg: Message) -> str:
    """Encode a message as one JSON line (no trailing newline)."""
    if isinstance(msg, Heard) and (
        not msg.text or msg.text != msg.text.strip() or "\n" in msg.text or "\r" in msg.text
    ):
        raise ValueError("heard text must be one trimmed, non-empty line")
    body = {"type": _TYPES[type(msg)], **asdict(msg)}
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"))


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _str(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("expected a string")
    return value


Parsed = Hello | Say | Stop | Shutdown | Listen


def parse(line: str) -> Parsed | None:
    """Parse an app-to-helper line; None for anything unusable. Never raises.

    Field types are strict: a wrong type makes the whole line unparseable. A hello's protocol
    number is returned as sent; `main` refuses any but `PROTOCOL_VERSION`.
    """
    try:
        return _parse(line)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
        return None


def _bool(value: object) -> bool:
    if not isinstance(value, bool):
        raise TypeError("expected a boolean")
    return value


def _int_in(value: object, low: int, high: int) -> int:
    if not _is_int(value) or not low <= value <= high:  # type: ignore[operator]
        raise ValueError("integer out of range")
    return value  # type: ignore[return-value]


def _float_in(value: object, low: float, high: float) -> float:
    if not _is_number(value) or not math.isfinite(value) or not low <= value <= high:  # type: ignore[arg-type]
        raise ValueError("number out of range")
    return value  # type: ignore[return-value]


def _block(raw: dict, key: str) -> dict | None:
    """A settings sub-object: absent or null is None; anything but an object is an error."""
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise TypeError("expected an object")
    return value


def _parse_listen(raw: dict) -> ListenSettings:
    d = ListenSettings()
    block = _block(raw, "listen")
    if block is None:
        return d
    enabled = _bool(block.get("enabled", d.enabled))
    whisper = block.get("whisper_path")
    if enabled:
        if not isinstance(whisper, str) or not whisper:
            raise ValueError("whisper_path is needed when listening is on")
    elif whisper is not None:
        whisper = _str(whisper)
    device = block.get("input_device")
    if device is not None and not _is_int(device):
        raise TypeError("input_device must be a device index or null")
    return ListenSettings(
        enabled=enabled,
        whisper_path=whisper,
        input_device=device,
        vad_threshold=_float_in(block.get("vad_threshold", d.vad_threshold), 0.1, 0.9),
        vad_min_speech_ms=_int_in(block.get("vad_min_speech_ms", d.vad_min_speech_ms), 50, 2000),
        vad_pre_roll_ms=_int_in(block.get("vad_pre_roll_ms", d.vad_pre_roll_ms), 0, 1000),
        smart_turn=_bool(block.get("smart_turn", d.smart_turn)),
        end_of_turn_silence_ms=_int_in(
            block.get("end_of_turn_silence_ms", d.end_of_turn_silence_ms), 200, 3000
        ),
        max_turn_s=_int_in(block.get("max_turn_s", d.max_turn_s), 5, 120),
    )


def _parse_talk_over(raw: dict) -> TalkOverSettings:
    d = TalkOverSettings()
    block = _block(raw, "talk_over")
    if block is None:
        return d
    return TalkOverSettings(
        enabled=_bool(block.get("enabled", d.enabled)),
        duck_on_speech=_bool(block.get("duck_on_speech", d.duck_on_speech)),
        duck_volume=_float_in(block.get("duck_volume", d.duck_volume), 0.0, 1.0),
        duck_fade_ms=_int_in(block.get("duck_fade_ms", d.duck_fade_ms), 0, 1000),
        barge_in_after_ms=_int_in(block.get("barge_in_after_ms", d.barge_in_after_ms), 100, 2000),
        stop_fade_ms=_int_in(block.get("stop_fade_ms", d.stop_fade_ms), 0, 1000),
        resume_if_false_alarm=_bool(block.get("resume_if_false_alarm", d.resume_if_false_alarm)),
        resume_fade_ms=_int_in(block.get("resume_fade_ms", d.resume_fade_ms), 0, 2000),
    )


def _parse(line: str) -> Parsed | None:
    data = json.loads(line)
    if not isinstance(data, dict):
        return None
    kind = data.get("type")
    if kind == "hello":
        raw = data["settings"]
        device = raw.get("output_device")
        protocol_number = data["protocol"]
        if not _is_int(protocol_number):
            return None
        if device is not None and not _is_int(device):
            return None
        settings = Settings(
            voice=_str(raw["voice"]),
            tts_speed=_float_in(raw["tts_speed"], 0.5, 2.0),
            model_path=_str(raw["model_path"]),
            voices_path=_str(raw["voices_path"]),
            output_device=device,
            first_chunk_max_words=_int_in(
                raw.get("first_chunk_max_words", DEFAULT_FIRST_CHUNK_MAX_WORDS), 0, 50
            ),
            listen=_parse_listen(raw),
            talk_over=_parse_talk_over(raw),
        )
        return Hello(protocol=protocol_number, settings=settings)
    if kind == "say":
        turn = data["turn"]
        if not _is_int(turn):
            return None
        return Say(turn=turn, text=_str(data["text"]))
    if kind == "stop":
        return Stop()
    if kind == "shutdown":
        return Shutdown()
    if kind == "listen":
        return Listen(on=_bool(data["on"]))
    return None


class Speaker(Protocol):
    """Plays speech. Reports activity through the on_speaking callback given to its factory."""

    async def start(self, settings: Settings) -> None: ...

    async def say(self, turn: int, text: str) -> None: ...

    async def stop(self) -> None: ...

    async def wait_failure(self) -> str:
        """Return an exception class name (never text) if the speaker dies while running.

        Never returns while the speaker works, or after `close()` has been called.
        """
        ...

    async def close(self) -> None: ...
