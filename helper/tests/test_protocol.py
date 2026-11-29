import json
from pathlib import Path

from jarvis_voice_helper import protocol
from jarvis_voice_helper.protocol import (
    Error,
    Heard,
    Hello,
    Interrupted,
    Listen,
    ListenSettings,
    Ready,
    Say,
    Settings,
    Shutdown,
    Speaking,
    Stop,
    TalkOverSettings,
    UserSpeaking,
)

SETTINGS = Settings(
    voice="bm_george",
    tts_speed=1.0,
    model_path="/m/kokoro.onnx",
    voices_path="/m/voices.bin",
    output_device=None,
)


def test_say_round_trips_awkward_text():
    text = 'He said "hi".\nNew line 🙂 ' + "x" * 2000
    line = protocol.encode(Say(turn=7, text=text))
    assert "\n" not in line and protocol.parse(line) == Say(turn=7, text=text)


def test_encode_does_not_escape_non_ascii():
    assert "🙂" in protocol.encode(Say(turn=1, text="🙂"))


def test_unknown_type_and_bad_json_are_ignored():
    assert protocol.parse('{"type":"later"}') is None and protocol.parse("{oops") is None
    assert protocol.parse("[1]") is None and protocol.parse('{"type":"say"}') is None


def test_hello_round_trips_and_unknown_fields_are_ignored():
    line = protocol.encode(Hello(protocol=2, settings=SETTINGS))
    assert json.loads(line)["settings"]["output_device"] is None
    assert protocol.parse(line) == Hello(protocol=2, settings=SETTINGS)
    extra = '{"type":"stop","future":1}'
    assert protocol.parse(extra) == Stop()


def test_hello_without_settings_parses_as_none():
    assert protocol.parse('{"type":"hello","protocol":2}') is None


def test_shutdown_parses():
    assert protocol.parse('{"type":"shutdown"}') == Shutdown()


def test_helper_to_app_messages_encode_exactly():
    assert json.loads(protocol.encode(Ready(voice="bm_george"))) == {
        "type": "ready",
        "protocol": 2,
        "helper_version": "2.0.0",
        "voice": "bm_george",
        "listens": False,
    }
    assert json.loads(protocol.encode(Speaking(on=True, turn=3))) == {
        "type": "speaking",
        "on": True,
        "turn": 3,
    }
    assert json.loads(protocol.encode(Error(code="internal", message="x"))) == {
        "type": "error",
        "code": "internal",
        "message": "x",
    }
    assert json.loads(protocol.encode(Stop())) == {"type": "stop"}
    assert json.loads(protocol.encode(Shutdown())) == {"type": "shutdown"}


def test_parse_never_raises_on_hostile_json():
    assert protocol.parse('{"type":"say","turn":1e999,"text":"x"}') is None
    assert protocol.parse('{"type":"say","turn":' + "9" * 5000 + ',"text":"x"}') is None
    assert protocol.parse("[" * 100000) is None
    assert protocol.parse('{"a":' * 100000) is None
    nested = '{"type":"say","turn":1,"text":"x","extra":' + "[" * 100000 + "]" * 100000 + "}"
    assert protocol.parse(nested) is None


def test_say_fields_are_strictly_typed():
    assert protocol.parse('{"type":"say","turn":1,"text":null}') is None
    assert protocol.parse('{"type":"say","turn":1,"text":5}') is None
    assert protocol.parse('{"type":"say","turn":true,"text":"x"}') is None
    assert protocol.parse('{"type":"say","turn":"1","text":"x"}') is None
    assert protocol.parse('{"type":"say","turn":1.5,"text":"x"}') is None
    assert protocol.parse('{"type":"say","turn":1,"text":"x"}') == Say(turn=1, text="x")


def _hello(**overrides):
    settings = {
        "voice": "bm_george",
        "tts_speed": 1.0,
        "model_path": "/m/k.onnx",
        "voices_path": "/m/v.bin",
        "output_device": None,
    }
    settings.update(overrides)
    return json.dumps({"type": "hello", "protocol": 2, "settings": settings})


def test_hello_fields_are_strictly_typed():
    assert protocol.parse(_hello()) is not None
    assert protocol.parse(_hello(tts_speed=1)) is not None
    assert protocol.parse(_hello(output_device=2)) is not None
    for bad in (
        {"voice": None},
        {"voice": 3},
        {"model_path": None},
        {"voices_path": ["x"]},
        {"tts_speed": True},
        {"tts_speed": "1.0"},
        {"tts_speed": None},
        {"tts_speed": 1e999},
        {"output_device": True},
        {"output_device": "0"},
        {"output_device": 1.5},
    ):
        assert protocol.parse(_hello(**bad)) is None, bad
    assert protocol.parse(_hello().replace('"protocol": 2', '"protocol": true')) is None


FIXTURE = Path(__file__).parent / "fixtures" / "protocol_v2.jsonl"
# Only these types are parsed by the helper; anything else must come back as None ("ignored").
APP_TO_HELPER_TYPES = {"hello", "say", "stop", "shutdown", "listen"}


def _fixture():
    return [json.loads(line) for line in FIXTURE.read_text(encoding="utf-8").splitlines() if line]


def _accepted(msg):
    """What the helper does with a line: a hello of another protocol is refused by `main`."""
    parsed = protocol.parse(json.dumps(msg))
    if isinstance(parsed, Hello) and parsed.protocol != protocol.PROTOCOL_VERSION:
        return None
    return parsed


def test_every_fixture_line_parses_or_is_refused_as_marked():
    entries = _fixture()
    assert len(entries) > 100
    # The helper only parses app-to-helper lines; from_helper lines are what it sends, and are
    # checked by the encoder tests below (and parsed by the Rust test over the same file).
    for entry in (e for e in entries if e["dir"] == "to_helper"):
        parsed = _accepted(entry["msg"])
        if entry["ok"] and entry["msg"]["type"] in APP_TO_HELPER_TYPES:
            assert parsed is not None, entry["why"]
        elif entry["ok"]:
            assert parsed is None, entry["why"]  # an unknown type is ignored
        else:
            assert parsed is None, entry["why"]


def test_fixture_hello_values_reach_the_settings():
    entries = {e["why"]: e["msg"] for e in _fixture() if e["dir"] == "to_helper"}
    full = protocol.parse(json.dumps(entries["brief example: full hello"]))
    assert full == Hello(
        protocol=2,
        settings=Settings(
            "bm_george",
            1.0,
            "/m/kokoro-v1.0.onnx",
            "/m/voices-v1.0.bin",
            None,
            first_chunk_max_words=12,
            listen=ListenSettings(enabled=True, whisper_path="/m/whisper"),
            talk_over=TalkOverSettings(enabled=True),
        ),
    )
    small = protocol.parse(json.dumps(entries["hello with only the required fields"]))
    assert small.settings.first_chunk_max_words == 12
    assert small.settings.listen == ListenSettings(enabled=False)
    assert small.settings.talk_over == TalkOverSettings(enabled=False)
    off = protocol.parse(json.dumps(entries["hello with talk_over absent (talk-over off)"]))
    assert off.settings.talk_over.enabled is False and off.settings.listen.enabled is True


def test_a_protocol_1_hello_is_refused_with_bad_hello():
    # protocol.parse still reads it (so `main` can say why); main refuses it. See test_main.py.
    assert _accepted(json.loads(_hello().replace('"protocol": 2', '"protocol": 1'))) is None


def test_hello_ranges_are_inclusive_and_checked():
    ok = [{"tts_speed": 0.5}, {"tts_speed": 2.0}, {"first_chunk_max_words": 0}]
    for good in ok:
        assert protocol.parse(_hello(**good)) is not None, good
    for bad in ({"tts_speed": 0.49}, {"tts_speed": 2.01}, {"first_chunk_max_words": 51}):
        assert protocol.parse(_hello(**bad)) is None, bad


def test_new_helper_to_app_messages_round_trip():
    assert json.loads(protocol.encode(UserSpeaking(on=True))) == {
        "type": "user_speaking",
        "on": True,
    }
    assert json.loads(protocol.encode(Heard(text="what is the time"))) == {
        "type": "heard",
        "text": "what is the time",
    }
    assert json.loads(protocol.encode(Interrupted(turn=7))) == {"type": "interrupted", "turn": 7}
    ready = json.loads(protocol.encode(Ready(voice="bm_george", listens=True)))
    assert ready["listens"] is True and ready["protocol"] == 2


def test_the_encoded_helper_messages_match_their_fixture_lines():
    # Each encoder's output must be a line the app accepts (the Rust test parses these lines).
    by_why = {e["why"]: e["msg"] for e in _fixture() if e["dir"] == "from_helper"}
    assert json.loads(protocol.encode(UserSpeaking(on=True))) == by_why["user_speaking on"]
    assert json.loads(protocol.encode(Heard(text="what is the time"))) == by_why["heard"]
    assert json.loads(protocol.encode(Interrupted(turn=7))) == by_why["interrupted"]
    assert json.loads(protocol.encode(Speaking(on=True, turn=7))) == by_why["speaking on"]
    ready = Ready(voice="bm_george", helper_version="2.0.0", listens=True)
    assert json.loads(protocol.encode(ready)) == by_why["brief example: ready with listens true"]


def test_heard_text_is_one_trimmed_non_empty_line():
    import pytest

    for bad in ("", "   ", " x", "x ", "a\nb"):
        with pytest.raises(ValueError):
            protocol.encode(Heard(text=bad))


def test_listen_parses_strictly():
    assert protocol.parse('{"type":"listen","on":true}') == Listen(on=True)
    assert protocol.parse('{"type":"listen","on":false,"x":1}') == Listen(on=False)
    assert protocol.parse('{"type":"listen","on":"true"}') is None
    assert protocol.parse('{"type":"listen"}') is None
    assert json.loads(protocol.encode(Listen(on=True))) == {"type": "listen", "on": True}


def test_helper_version_matches_pyproject():
    import tomllib
    from pathlib import Path

    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    declared = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"]
    assert protocol.HELPER_VERSION == declared == "2.0.0"
