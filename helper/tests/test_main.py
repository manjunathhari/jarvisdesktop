import asyncio
import io
import json
import os
import subprocess
import sys
import time

import pytest

from jarvis_voice_helper import protocol
from jarvis_voice_helper.main import run
from jarvis_voice_helper.protocol import (
    Hello,
    ModelMissing,
    NoOutputDevice,
    Say,
    Settings,
    Shutdown,
    Stop,
)

SETTINGS = Settings("bm_george", 1.0, "/m/k.onnx", "/m/v.bin", None)
HELLO = protocol.encode(Hello(protocol=2, settings=SETTINGS))


class FakeReader:
    def __init__(self, lines):
        self._lines = list(lines)

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for line in self._lines:
            yield line + "\n"


class FakeSpeaker:
    def __init__(self, on_speaking, start_error=None):
        self.on_speaking = on_speaking
        self.start_error = start_error
        self.events = []
        self.said = []
        self.failed = asyncio.Event()
        self.failure = "PipelineEnded"

    async def start(self, settings):
        self.events.append("start")
        if self.start_error:
            raise self.start_error

    async def say(self, turn, text):
        self.said.append((turn, text))
        self.on_speaking(True, turn)
        self.on_speaking(False, turn)

    async def stop(self):
        self.events.append("stop")

    async def wait_failure(self):
        await self.failed.wait()
        return self.failure

    async def close(self):
        self.events.append("close")


async def drive(lines, start_error=None):
    out, holder = [], []

    def factory(on_speaking, **_hearing):
        sp = FakeSpeaker(on_speaking, start_error)
        holder.append(sp)
        return sp

    code = await run(FakeReader(lines), lambda line: out.append(json.loads(line)), factory)
    return code, out, (holder[0] if holder else None)


async def test_ready_follows_hello_then_say_reaches_the_speaker():
    code, out, sp = await drive([HELLO, protocol.encode(Say(1, "Hello.")), '{"type":"shutdown"}'])
    assert code == 0
    assert sp.said == [(1, "Hello.")]
    assert [m["type"] for m in out] == ["ready", "speaking", "speaking"]
    assert out[0] == {
        "type": "ready",
        "protocol": 2,
        "helper_version": "2.0.0",
        "voice": "bm_george",
        "listens": False,
    }
    assert out[1] == {"type": "speaking", "on": True, "turn": 1}
    assert sp.events == ["start", "close"]


async def test_first_line_not_hello_exits_2_with_bad_hello():
    code, out, sp = await drive([protocol.encode(Say(1, "hi"))])
    assert code == 2 and [m["code"] for m in out] == ["bad_hello"] and sp is None


async def test_wrong_protocol_number_or_empty_input_is_bad_hello():
    for number in (1, 3):
        bad = protocol.encode(Hello(protocol=number, settings=SETTINGS))
        code, out, _ = await drive([bad])
        assert code == 2 and out[0]["code"] == "bad_hello"
    code, out, _ = await drive([])
    assert code == 2 and out[0]["code"] == "bad_hello"


async def test_hello_missing_settings_is_bad_hello():
    code, out, _ = await drive(['{"type":"hello","protocol":2}'])
    assert code == 2 and out[0]["code"] == "bad_hello"


async def test_stdin_end_of_file_closes_the_speaker_and_exits_0():
    code, out, sp = await drive([HELLO])
    assert code == 0 and sp.events == ["start", "close"] and [m["type"] for m in out] == ["ready"]


async def test_blank_say_is_dropped():
    code, _, sp = await drive([HELLO, protocol.encode(Say(1, "   "))])
    assert code == 0 and sp.said == []


async def test_stop_reaches_the_speaker_and_junk_lines_are_ignored():
    code, out, sp = await drive([HELLO, "{oops", '{"type":"later"}', protocol.encode(Stop())])
    assert code == 0 and sp.events == ["start", "stop", "close"]
    assert [m["type"] for m in out] == ["ready"]


async def test_second_hello_after_ready_is_ignored():
    code, out, sp = await drive([HELLO, HELLO, protocol.encode(Shutdown())])
    assert code == 0 and [m["type"] for m in out] == ["ready"] and sp.events == ["start", "close"]


async def test_speaker_start_error_maps_to_its_exit_code():
    code, out, _ = await drive([HELLO], start_error=NoOutputDevice("no sound card"))
    assert code == 3 and [m["type"] for m in out] == ["error"]
    assert out[0]["code"] == "no_output_device"
    code, out, _ = await drive([HELLO], start_error=ModelMissing("gone"))
    assert code == 4 and out[0]["code"] == "model_missing"
    code, out, _ = await drive([HELLO], start_error=RuntimeError("boom"))
    assert code == 1 and out[0]["code"] == "internal"


async def test_awkward_text_reaches_the_speaker_unchanged():
    text = 'He said "hi".\\n New\nline \U0001f642 and\u2028separator ' + "x" * 2000
    code, _, sp = await drive([HELLO, protocol.encode(Say(1, text)), '{"type":"shutdown"}'])
    assert code == 0 and sp.said == [(1, text)]


async def test_hostile_first_line_is_bad_hello_not_a_crash(monkeypatch):
    def explode(_line):
        raise RuntimeError("parse blew up")

    monkeypatch.setattr(protocol, "parse", explode)
    code, out, sp = await drive([HELLO])
    assert code == 2 and out[0]["code"] == "bad_hello" and sp is None
    monkeypatch.undo()
    code, out, _ = await drive(['{"type":"hello","protocol":1e999,"settings":{}}'])
    assert code == 2 and out[0]["code"] == "bad_hello"


async def test_speaker_is_closed_when_start_fails():
    for error in (NoOutputDevice("x"), ModelMissing("y"), RuntimeError("z")):
        _, _, sp = await drive([HELLO], start_error=error)
        assert sp.events == ["start", "close"]


@pytest.mark.parametrize("where", ["start", "say"])
async def test_internal_error_message_is_the_class_name_only(where):
    secret = "the patient has a secret diagnosis"
    out, holder = [], []

    class Exploding(FakeSpeaker):
        async def start(self, settings):
            if where == "start":
                raise ValueError(secret)

        async def say(self, turn, text):
            raise ValueError(text)

    def factory(on_speaking, **_hearing):
        holder.append(Exploding(on_speaking))
        return holder[0]

    lines = [HELLO, protocol.encode(Say(1, secret))]
    code = await run(FakeReader(lines), lambda line: out.append(line), factory)
    assert code == 1
    error = json.loads(out[-1])
    assert error["code"] == "internal" and error["message"] == "ValueError"
    assert all(secret not in line for line in out)


async def test_speaker_failing_while_running_reports_once_and_returns_1():
    out, holder = [], []

    class Blocking:
        def __aiter__(self):
            return self._gen()

        async def _gen(self):
            yield HELLO + "\n"
            holder[0].failure = "OSError"
            holder[0].failed.set()
            await asyncio.Event().wait()

    def factory(on_speaking, **_hearing):
        holder.append(FakeSpeaker(on_speaking))
        return holder[0]

    code = await asyncio.wait_for(run(Blocking(), out.append, factory), 5)
    lines = [json.loads(x) for x in out]
    assert code == 1 and [m["type"] for m in lines] == ["ready", "error"]
    assert lines[1]["code"] == "internal" and lines[1]["message"] == "OSError"
    assert holder[0].events == ["start", "close"]


async def test_shutdown_and_end_of_file_still_return_0_without_an_error_line():
    for tail in (['{"type":"shutdown"}'], []):
        code, out, sp = await drive([HELLO, *tail])
        assert code == 0 and [m["type"] for m in out] == ["ready"]
        assert sp.events == ["start", "close"]


def test_configure_logging_silences_the_kokoro_library_below_warning():
    import logging

    from jarvis_voice_helper.main import configure_logging

    library = logging.getLogger("kokoro_onnx")
    library.setLevel(logging.DEBUG)  # as LOG_LEVEL=DEBUG would have left it at import
    configure_logging(io.StringIO())
    assert library.getEffectiveLevel() >= logging.WARNING
    assert logging.getLogger("kokoro_onnx.child").getEffectiveLevel() >= logging.WARNING


@pytest.mark.needs_kokoro
@pytest.mark.skipif(
    not (os.environ.get("JARVIS_KOKORO_MODEL") and os.environ.get("JARVIS_KOKORO_VOICES")),
    reason="JARVIS_KOKORO_MODEL/VOICES not set",
)
def test_log_level_in_the_environment_cannot_make_kokoro_log_phonemes(tmp_path):
    """kokoro_onnx logs `Phonemes: ...` for every sentence when LOG_LEVEL=DEBUG; that is speech."""
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "jarvis_voice_helper",
            "--selftest",
            str(tmp_path / "out.wav"),
            "--model",
            os.environ["JARVIS_KOKORO_MODEL"],
            "--voices",
            os.environ["JARVIS_KOKORO_VOICES"],
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
        env={**os.environ, "LOG_LEVEL": "DEBUG"},
    )
    assert done.returncode == 0, done.stderr
    output = done.stderr + done.stdout
    assert "Phonemes" not in output
    # The library's own handler writes "DEBUG    [file.py:N] ..." lines; none may get out.
    assert not [line for line in output.splitlines() if line.startswith(("DEBUG", "INFO"))]


async def test_a_protocol_1_hello_is_refused_with_bad_hello():
    code, out, sp = await drive([HELLO.replace('"protocol":2', '"protocol":1')])
    assert code == 2 and [m["code"] for m in out] == ["bad_hello"] and sp is None


async def test_a_hello_with_a_setting_out_of_range_is_bad_hello():
    bad = HELLO.replace('"tts_speed":1.0', '"tts_speed":2.5')
    assert bad != HELLO
    code, out, sp = await drive([bad])
    assert code == 2 and [m["code"] for m in out] == ["bad_hello"] and sp is None


class ListeningSpeaker(FakeSpeaker):
    """A fake speaker that can hear: `listen` lines reach it, and it reports what it heard."""

    def __init__(self, on_speaking, on_heard, on_user_speaking, listens=True, problem=None):
        super().__init__(on_speaking)
        self.on_heard, self.on_user_speaking = on_heard, on_user_speaking
        self.listens, self.input_problem = listens, problem
        self.listened = []

    async def listen(self, on):
        self.listened.append(on)
        if on:
            self.on_user_speaking(True)
            self.on_heard("what time is it")
            self.on_user_speaking(False)


LISTENING = Settings(
    "bm_george",
    1.0,
    "/m/k.onnx",
    "/m/v.bin",
    None,
    listen=protocol.ListenSettings(enabled=True, whisper_path="/m/w"),
)
LISTENING_HELLO = protocol.encode(Hello(protocol=2, settings=LISTENING))


async def drive_listening(lines, **kwargs):
    out, holder = [], []

    def factory(on_speaking, *, on_heard, on_user_speaking):
        holder.append(ListeningSpeaker(on_speaking, on_heard, on_user_speaking, **kwargs))
        return holder[0]

    code = await run(FakeReader(lines), lambda line: out.append(json.loads(line)), factory)
    return code, out, holder[0]


async def test_a_listening_helper_says_so_and_sends_what_it_heard_in_order():
    on, off = '{"type":"listen","on":true}', '{"type":"listen","on":false}'
    code, out, sp = await drive_listening([LISTENING_HELLO, on, off, '{"type":"shutdown"}'])
    assert code == 0 and sp.listened == [True, False]
    assert out == [
        {
            "type": "ready",
            "protocol": 2,
            "helper_version": "2.0.0",
            "voice": "bm_george",
            "listens": True,
        },
        {"type": "user_speaking", "on": True},
        {"type": "heard", "text": "what time is it"},
        {"type": "user_speaking", "on": False},
    ]


async def test_no_microphone_sends_no_input_device_before_ready_and_still_speaks():
    code, out, sp = await drive_listening(
        [LISTENING_HELLO, '{"type":"listen","on":true}', protocol.encode(Say(1, "Hi."))],
        listens=False,
        problem="cannot open the microphone (OSError)",
    )
    assert code == 0
    assert [m["type"] for m in out] == ["error", "ready", "speaking", "speaking"]
    assert out[0] == {
        "type": "error",
        "code": "no_input_device",
        "message": "cannot open the microphone (OSError)",
    }
    assert out[1]["listens"] is False
    assert sp.listened == []  # a helper that cannot hear is never asked to listen
    assert sp.said == [(1, "Hi.")]


async def test_listen_lines_are_ignored_when_listening_is_not_enabled():
    code, out, sp = await drive_listening([HELLO, '{"type":"listen","on":true}'], listens=False)
    assert code == 0 and [m["type"] for m in out] == ["ready"]
    assert out[0]["listens"] is False and sp.listened == []


async def test_missing_whisper_files_exit_3_with_whisper_missing():
    code, out, _ = await drive([LISTENING_HELLO], start_error=protocol.WhisperMissing("gone"))
    assert code == 3 and out == [{"type": "error", "code": "whisper_missing", "message": "gone"}]


async def test_listen_disabled_opens_no_input():
    """A real PipecatSpeaker: with listening off it never opens a microphone."""
    from test_pipeline import CollectingSink, FakeTTS

    from jarvis_voice_helper.pipeline import PipecatSpeaker

    opened, out = [], []

    def factory(on_speaking, *, on_heard, on_user_speaking):
        return PipecatSpeaker(
            on_speaking,
            on_heard=on_heard,
            on_user_speaking=on_user_speaking,
            tts_factory=lambda _s: FakeTTS(seconds=0.2),
            sink_factory=lambda _s: CollectingSink(),
            input_factory=lambda _s, _p: opened.append("input"),
        )

    off = Settings(
        "bm_george",
        1.0,
        "/m/k.onnx",
        "/m/v.bin",
        None,
        listen=protocol.ListenSettings(enabled=False),
    )
    lines = [protocol.encode(Hello(protocol=2, settings=off)), '{"type":"listen","on":true}']
    code = await run(FakeReader(lines), lambda line: out.append(json.loads(line)), factory)
    assert code == 0 and opened == []
    assert [m["type"] for m in out] == ["ready"] and out[0]["listens"] is False


async def test_no_microphone_reports_no_input_device_and_still_speaks():
    """A real PipecatSpeaker whose microphone cannot be opened."""
    from test_hearing import FakeVAD, ScriptedRecogniser
    from test_pipeline import CollectingSink, FakeTTS

    from jarvis_voice_helper import hearing
    from jarvis_voice_helper.pipeline import PipecatSpeaker

    out = []

    def no_mic(_settings, _params):
        raise protocol.NoInputDevice("cannot open the microphone (OSError)")

    def factory(on_speaking, *, on_heard, on_user_speaking):
        return PipecatSpeaker(
            on_speaking,
            on_heard=on_heard,
            on_user_speaking=on_user_speaking,
            tts_factory=lambda _s: FakeTTS(seconds=0.2),
            sink_factory=lambda _s: CollectingSink(),
            input_factory=no_mic,
            stt_factory=lambda _s, gate: hearing.gated(ScriptedRecogniser)(gate=gate),
            vad_factory=FakeVAD,
        )

    class Reader:
        def __aiter__(self):
            return self._gen()

        async def _gen(self):
            yield LISTENING_HELLO + "\n"
            yield '{"type":"listen","on":true}\n'
            yield protocol.encode(Say(1, "Still here.")) + "\n"
            while sum(m["type"] == "speaking" for m in out) < 2:
                await asyncio.sleep(0.02)

    def write(line):
        out.append(json.loads(line))

    code = await asyncio.wait_for(run(Reader(), write, factory), 20)
    assert code == 0
    assert [m["type"] for m in out] == ["error", "ready", "speaking", "speaking"]
    assert out[0]["code"] == "no_input_device" and out[1]["listens"] is False


def test_main_keeps_the_helper_off_the_network(monkeypatch, tmp_path):
    from jarvis_voice_helper.main import main

    for name in ("HF_HUB_OFFLINE", "HF_HUB_DISABLE_TELEMETRY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PIPECAT_SMART_TURN_LOG_DATA", "1")  # would write the user's audio to disk
    out, model, voices = str(tmp_path / "o.wav"), str(tmp_path / "m"), str(tmp_path / "v")
    code = main(["--selftest", out, "--model", model, "--voices", voices])
    assert code == 1
    assert os.environ["HF_HUB_OFFLINE"] == "1" and os.environ["HF_HUB_DISABLE_TELEMETRY"] == "1"
    assert "PIPECAT_SMART_TURN_LOG_DATA" not in os.environ


async def test_talk_over_sends_interrupted_once_and_drops_the_rest_of_that_turn():
    """A real PipecatSpeaker, scripted microphone: the person talks over George's turn 1."""
    from test_hearing import FakeVAD, ScriptedRecogniser, tone
    from test_pipeline import CollectingSink, FakeTTS

    from jarvis_voice_helper import hearing
    from jarvis_voice_helper.pipeline import PipecatSpeaker

    out, mics = [], []

    def factory(on_speaking, *, on_heard, on_user_speaking):
        def mic(_settings, params):
            mics.append(hearing.PcmInput(params))
            return mics[0]

        return PipecatSpeaker(
            on_speaking,
            on_heard=on_heard,
            on_user_speaking=on_user_speaking,
            tts_factory=lambda _s: FakeTTS(seconds=3.0),
            sink_factory=lambda _s: CollectingSink(),
            input_factory=mic,
            stt_factory=lambda _s, gate: hearing.gated(ScriptedRecogniser)(gate=gate),
            vad_factory=FakeVAD,
        )

    settings = Settings(
        "bm_george",
        1.0,
        "/m/k.onnx",
        "/m/v.bin",
        None,
        listen=protocol.ListenSettings(
            enabled=True, whisper_path="/m/w", smart_turn=False, end_of_turn_silence_ms=200
        ),
        talk_over=protocol.TalkOverSettings(enabled=True),
    )

    def types_():
        return [m["type"] for m in out]

    async def until(predicate, timeout=10.0):
        deadline = time.monotonic() + timeout
        while not predicate():
            assert time.monotonic() < deadline, f"timed out: {types_()}"
            await asyncio.sleep(0.02)

    class Reader:
        def __aiter__(self):
            return self._gen()

        async def _gen(self):
            yield protocol.encode(Hello(protocol=2, settings=settings)) + "\n"
            yield '{"type":"listen","on":true}\n'
            yield protocol.encode(Say(1, "A long reply.")) + "\n"
            await until(lambda: "speaking" in types_())
            await asyncio.sleep(0.2)
            mics[0].play(tone(1200, 12000) + bytes(16000))
            await until(lambda: "interrupted" in types_())
            yield '{"type":"stop"}\n'
            yield protocol.encode(Say(1, "The rest of the talked-over reply.")) + "\n"
            await until(lambda: "heard" in types_())
            yield protocol.encode(Say(2, "The answer.")) + "\n"
            await until(lambda: types_().count("speaking") == 4)
            yield '{"type":"shutdown"}\n'

    code = await asyncio.wait_for(
        run(Reader(), lambda line: out.append(json.loads(line)), factory), 30
    )
    assert code == 0
    spoken = [(m["on"], m["turn"]) for m in out if m["type"] == "speaking"]
    assert spoken == [(True, 1), (False, 1), (True, 2), (False, 2)]  # turn 1's rest never played
    assert [m for m in out if m["type"] == "interrupted"] == [{"type": "interrupted", "turn": 1}]
    heard = [m["text"] for m in out if m["type"] == "heard"]
    assert heard == ["fresh words"]
    talk = [m["type"] if m["type"] != "user_speaking" else f"user_{m['on']}" for m in out]
    talk = [t for t in talk if t in ("user_True", "user_False", "interrupted", "heard")]
    assert talk == ["user_True", "interrupted", "heard", "user_False"]
