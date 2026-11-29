# JARVIS voice, slice 2 (the helper listens) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

*Status: written 28 Nov 2026; Manj answered the three choices the same evening (below). He said "Task 1" at 21:09: execution started. Repo `manjunathhari/jarvisdesktop`, `main` = `16b4b16` (slice 1 merged, build 24 live-checked). Branch: `voice-slice-2`.*

**Goal:** George starts speaking sooner, and once JARVIS is awake the Pipecat helper does the hearing: it hears the request, knows when Manj has finished, and when he talks over George it dips, stops and takes the new words as the next request.

**Architecture:** The helper's pipeline grows an input side: microphone, a listen gate, Silero speech detection, faster-whisper, and Pipecat's user-turn aggregator with Smart Turn v3. The place where a model would sit is a bridge that sends the heard text to the app as one JSON line. The Rust app keeps the wake word; a small router decides who listens (the app's ears in standby and whenever the helper is not available, the helper while awake). The coordinator gains turn numbers so a reply that was talked over is dropped.

**Tech Stack:** Python 3.12, uv, `pipecat-ai[kokoro,whisper]==1.17.0` (+ `[local]` in the `audio` extra), faster-whisper 1.2.x (CTranslate2, CPU, int8), Silero VAD and Smart Turn v3.2 (both ship inside the Pipecat package, run on onnxruntime, no torch), PyInstaller. Rust: `jarvis-core`, `jarvis-helper`, `jarvis-fetch`, the app crate.

**Spec:** `.10x/specs/2026-11-27-voice-upgrade-design.md` (project doc `claude/voice-upgrade-design.md`), revision 2. This plan changes three things in it, listed under "Manj's choices"; the design is updated to revision 3 in Task 10.

## Operating rule

As in slice 1: one task at a time, an independent review and its fixes after each. Work stays on the branch; pushing the branch for CI is allowed, nothing else leaves it. The helper tag (`voice-helper-v2`), the merge and the install each need Manj's go-ahead; he publishes the tag and merges himself (this session cannot push tags, and `main` needs his admin merge). If the code or Pipecat shows a step here is wrong, the mismatch is recorded as a ruling and the work continues.

## Manj's choices (28 Nov, 19:40)

- **C-1. Talk-over is on by default, speakers included.** *(Manj; the plan had proposed headphones only.)* Talk-over follows `mic_open_while_speaking`, which is `true` by default as in his settings block. There is no `on_headphones` line. He accepted that on speakers George may stop himself until slice 3 adds echo cancellation. This overrides the design's rule that talk-over on speakers ships only at zero self-interruptions; revision 3 records it. Two things follow, both in this plan:
  - **An own-voice guard (Claude's addition).** When George is cut off by his own sound, the "interrupting words" are his own. Without a guard they would go to Claude as a new request, be answered, and be heard again: a loop of paid calls. The app drops heard text that matches what George was just saying, and counts it in the log.
  - **One line turns talk-over off:** `mic_open_while_speaking = false`. Then the helper ignores sound while George speaks, as build 24 does.
- **C-2. Both programs keep the microphone open; only one listens.** *(Manj: yes.)* Windows lets two programs hold the same microphone. The app's ears and the helper each keep their own stream open and one of them ignores the sound, decided by the router. The Windows microphone light is on all the time, as it is today with the wake word.
- **C-3. The helper hears with faster-whisper `base.en`, about 140 MB.** *(Manj; the design named `small.en`.)* A smaller download and less work for the PC. It mishears more often than `small.en`, which is what the app's own ears use today, so requests heard by the helper may be less accurate than in build 24. The model is named in one place (`install.rs` and `helper.yml`), so moving to `small.en` later is a change of name and checksums. The app's own Whisper files stay, because the app still hears when the helper is unavailable.

## Global Constraints

- **Public repo:** no secrets, addresses or tailnet IPs in any committed file.
- **Sound stays on the PC (ADR-004).** The helper opens no network port and makes no network call; `HF_HUB_OFFLINE=1` is set for it and models are loaded from local paths only. All downloads are done by the app, each with a pinned SHA-256.
- **The helper never calls Claude** and holds no key.
- **Pinned versions:** Python 3.12; `pipecat-ai==1.17.0`; `helper/uv.lock` committed; CI uses `uv sync --locked`.
- **Nothing said is logged** at `info` or above, in the app or the helper: no heard text, no reply text, no phonemes. Counts and timings only. The helper's own `heard` line goes to stdout (the protocol), never to stderr.
- **Never silently mute, never silently deaf.** If the helper cannot listen, the app's ears listen as in build 24. At every moment while JARVIS is not in "mic off", exactly one of {app ears, helper} is listening for commands, or the app is listening for the wake word.
- **George's own voice never becomes a request.** Talk-over is on by default (C-1), so on speakers he may cut himself off; what he was saying must never be sent to Claude as a new request. With `mic_open_while_speaking = false` the helper is deaf while George speaks and for 250 ms after.
- **Existing behaviour is frozen** except where a task says otherwise: wake word, approvals, news wall, Board, typed input, the follow-up window (30 s) and the 10 s listen timeout behave as in build 24. Staying awake and the one-word rule are slice 3. No existing test is weakened.
- **Protocol:** UTF-8, one JSON object per line, `protocol` = 2. Stdout carries protocol lines only. Either side ignores an unknown `type` or field. A helper and an app with different protocol numbers refuse each other (`bad_hello`), and the app falls back.
- **Hearing engine:** faster-whisper `base.en`, CPU, `compute_type="int8"`, language English. Speech detection: Silero. End of turn: Smart Turn v3 when `smart_turn = true`, else fixed silence of `end_of_turn_silence_ms`.
- **Exact screen copy is unchanged** from slice 1. No new on-screen text in this slice.
- **CI:** `helper.yml` keeps its jobs and gains the listening self-test on the frozen program. `ci.yml` unchanged.
- **Live tests:** scripted, fictional phrases only.

## Review Focus

1. **Who is listening after a hand-off goes wrong.** The helper dies, restarts, or falls back to built-in George while it was the listener. The app's ears must take over at once, and must hand back when a helper is ready again. Never both, never neither. (Tasks 8, 9)
2. **George on speakers hears himself.** With talk-over on he may stop himself; his own words must be dropped, never answered, and never loop. With `mic_open_while_speaking = false` the helper must be deaf while he speaks, including the tail of the sound after `speaking off`. (Tasks 4, 5, 7, 9)
3. **A talked-over reply keeps arriving.** Later sentences, a tool action, or an approval request from the old turn reach the app after the interruption. None is spoken or acted on; the new request runs. (Task 7)
4. **Whisper inventing words from silence or noise** ("Thank you.", "you", bracketed sounds), and one-syllable sounds during talk-over. They must not become requests or stop George. (Tasks 4, 5, 9)
5. **Awkward first pieces of a reply:** nothing speakable (a symbol, an emoji, a dash, spaces), or a first sentence with an abbreviation ("Dr. Rao, ...") or a number ("3.5 cm"). No silent wait, no audible wrong split. (Tasks 1, 2)

---

## File map

| File | Change | Responsibility |
|---|---|---|
| `helper/jarvis_voice_helper/text.py` | new | `speakable`, `split_first_chunk`: pure text rules |
| `helper/jarvis_voice_helper/protocol.py` | modify | protocol 2 messages and settings |
| `helper/jarvis_voice_helper/gain.py` | new | `Gain`: the dip, stop-fade and recover ramp (pure) |
| `helper/jarvis_voice_helper/hearing.py` | new | listen gate, VAD/STT/turn set-up, the bridge, talk-over strategy |
| `helper/jarvis_voice_helper/pipeline.py` | modify | builds the two-sided pipeline; output applies `Gain` |
| `helper/jarvis_voice_helper/selftest.py` | modify | `--selftest-listen` |
| `helper/tests/fixtures/protocol_v2.jsonl` | new | one contract file read by the Python and the Rust tests |
| `crates/jarvis-core/src/coordinator.rs`, `runtime.rs` | modify | turn numbers, `Event::Interrupted`, the own-voice guard |
| `crates/jarvis-helper/src/protocol.rs`, `link.rs` | modify | protocol 2, `listen`, new events |
| `crates/jarvis-helper/src/hearing.rs` | new | `route`: who listens (pure) |
| `crates/jarvis-helper/src/install.rs`, `voice_config.rs` | modify | helper v2, Whisper files, settings for the helper |
| `app/src-tauri/src/voice_mode.rs`, `lib.rs` | modify | wiring |
| `.github/workflows/helper.yml`, `helper/jarvis-voice-helper.spec` | modify | freeze and test the listening helper |

---

### Task 1: No silent first piece

Build 24's log shows two replies whose first piece produced no audio (Pipecat: "audio context ... completed with no audio"), costing 3.4 s and 6.2 s before George's first sound. The text is hidden by design, so the cause is found by reproduction.

**Files:** Create `helper/jarvis_voice_helper/text.py`, `helper/tests/test_text.py`. Modify `helper/jarvis_voice_helper/pipeline.py`, `helper/tests/smoke_loop.py`, `crates/jarvis-helper/src/link.rs`.

**Interfaces:**
- Produces: `text.speakable(text: str) -> bool` (true when the text has at least one letter or digit in any script); Rust `jarvis_helper::link::speakable(&str) -> bool` with the same rule.
- Produces: helper log line at WARNING, numbers only: `unspoken piece: chars=<n> letters=<n> digits=<n> other=<n>` whenever Pipecat reports a context with no audio.
- Produces: the app's turn clock (`speak_to_sound_ms`) starts at the first speakable piece of a reply, not at a piece that is skipped (one edit in the app crate, applied in Task 9 and listed here so the number means the same thing after this task).

- [ ] **Step 1: Reproduce.** Write `helper/tests/test_silent_piece.py::test_which_pieces_make_no_sound` (marked `needs_kokoro`, skipped without the model files, run in CI where they are cached): through the real `PipecatSpeaker` with the null output, `say` each of `"—"`, `"…"`, `"*"`, `"**"`, `"•"`, `"🙂"`, `"\u200b"`, `"1."`, `"-"`, `"Hello."` in its own turn and record whether `speaking on` arrives within 5 s. Record the result table in the task report. Expected: the symbol-only pieces give no `speaking on`; `"Hello."` and `"1."` do.
- [ ] **Step 2: Failing tests** in `test_text.py`: `speakable` is false for `""`, `"  "`, `"—"`, `"…"`, `"**"`, `"•"`, `"🙂"`, `"\u200b"`; true for `"Hello."`, `"1."`, `"ok"`, `"नमस्ते"`, `"3.5 cm"`. Same cases as a Rust test `speakable_matches_the_helper_rule` in `link.rs`.
- [ ] **Step 3: Implement** `speakable`, and use it in two places: `HelperVoice::speak` (Rust) sends no `say` for unspeakable text; `PipecatSpeaker.say` (Python) drops it too. Neither logs the text.
- [ ] **Step 4:** Add the numbers-only WARNING for any context Pipecat still reports as silent (a loguru sink on that one Pipecat message is not allowed to read its text: count from the `say` we sent). Extend `smoke_loop.py`: a turn whose first `say` is `"—"` and second is a sentence reaches `speaking on` within 2 s of the second.
- [ ] **Step 5:** `cd helper && uv run pytest -q && uv run ruff check . && uv run ruff format --check .`; `cargo test -p jarvis-helper`. Commit `fix(helper): never send or wait on a piece with nothing to say`.

If Step 1 shows the silent pieces are something else (not symbol-only), record the finding as a ruling and fix what it shows; the test in Step 4 must still be built from the real trigger.

### Task 2: A short first chunk

**Files:** Modify `helper/jarvis_voice_helper/text.py`, `pipeline.py`, `protocol.py` (setting only), `helper/tests/test_text.py`, `test_pipeline.py`.

**Interfaces:**
- Produces: `text.split_first_chunk(text: str, max_words: int) -> tuple[str, str]`: returns `(first, rest)`; `rest` may be empty.
- Consumes: `Settings.first_chunk_max_words: int` (0 = off), added to `hello.settings` in Task 3; until then `PipecatSpeaker` takes it as a constructor argument defaulting to 12.

Rule: only the first `say` of a turn is split. If the text's first sentence has more than `max_words` words, cut after the last clause mark (`,` `;` `:` `—` `–`) that ends one of the first `max_words` words, leaves a first part of at least 3 words, and leaves a rest (of that sentence) of at least 2 words and at most 4 times the words of the first part, so that playing the first part covers making the rest (ruling R6, added in review); the mark stays with the first part. No mark meets all the conditions: no split. A comma or full stop inside a number (`3.5`, `1,200`) is not a mark, and a full stop after a one- or two-letter abbreviation (`Dr.`, `Mr.`, `St.`, `e.g.`) does not end the sentence. The two parts are spoken as consecutive pieces of the same turn.

- [ ] **Step 1: Failing tests** `test_text.py`, all with `max_words = 12`:
  - `"Right, the lighthouse keeper called Odo climbed the stairs every evening to light the lamp."` → `(text, "")`: the only mark would leave a first part of one word.
  - `"The old keeper, a patient man called Odo, climbed the long stairs every evening to light the lamp."` → `("The old keeper, a patient man called Odo,", "climbed the long stairs every evening to light the lamp.")`: the last mark within 12 words.
  - `"Dr. Rao, who built the clock over many long winters in the hills, wound it by hand each morning."` → `(text, "")`: `Dr.` does not end the sentence, `"Dr. Rao,"` has two words, and the next mark ends word 13.
  - `"It weighs 1,200 grams, which is more than anyone expected of a clock this small and old."` → `("It weighs 1,200 grams,", "which is more than anyone expected of a clock this small and old.")`: the comma in `1,200` is not a mark.
  - A sentence of 8 words → `(text, "")`. Any text with `max_words = 0` → `(text, "")`. Two short sentences → `(text, "")` (the app already sends one sentence per `say`; Pipecat itself does not cut a piece into sentences).
- [ ] **Step 2:** Run, see them fail. **Step 3:** Implement. **Step 4:** `test_pipeline.py::test_first_say_of_a_turn_is_split_and_later_ones_are_not` with a fake TTS that records the pieces it is given.
- [ ] **Step 5:** In the CI smoke test, print `first_sound_ms` for one long first sentence with the split on and off (numbers only). Commit `feat(helper): speak a short first chunk so George starts sooner`.

### Task 3: Protocol 2

**Files:** Modify `helper/jarvis_voice_helper/protocol.py`, `helper/tests/test_protocol.py`, `crates/jarvis-helper/src/protocol.rs`. Create `helper/tests/fixtures/protocol_v2.jsonl`.

**Interfaces (the contract; both sides implement exactly this):**

App to helper:
```json
{"type":"hello","protocol":2,"settings":{
  "voice":"bm_george","tts_speed":1.0,"model_path":"...","voices_path":"...","output_device":null,
  "first_chunk_max_words":12,
  "listen":{"enabled":true,"whisper_path":"...","input_device":null,
            "vad_threshold":0.5,"vad_min_speech_ms":250,"vad_pre_roll_ms":300,
            "smart_turn":true,"end_of_turn_silence_ms":700,"max_turn_s":30},
  "talk_over":{"enabled":true,"duck_on_speech":true,"duck_volume":0.3,"duck_fade_ms":80,
               "barge_in_after_ms":300,"stop_fade_ms":60,
               "resume_if_false_alarm":true,"resume_fade_ms":250}}}
{"type":"say","turn":7,"text":"..."}
{"type":"stop"}
{"type":"listen","on":true}
{"type":"shutdown"}
```
Helper to app:
```json
{"type":"ready","protocol":2,"helper_version":"2.0.0","voice":"bm_george","listens":true}
{"type":"speaking","on":true,"turn":7}
{"type":"user_speaking","on":true}
{"type":"heard","text":"..."}
{"type":"interrupted","turn":7}
{"type":"error","code":"...","message":"..."}
```
- `listen.enabled = false`, or a missing `listen` block: the helper opens no microphone and `ready.listens` is false.
- `ready.listens` is false, with an `error` code `no_input_device` sent before `ready`, when the microphone cannot be opened; the helper still speaks. New error code `whisper_missing` (exit 3) when `whisper_path` lacks its files.
- `talk_over.enabled` is `mic_open_while_speaking` from `voice.toml` (default true, C-1).
- `heard.text` is one line, trimmed, never empty. `interrupted.turn` is the turn George was speaking.
- Rust: `ToHelper::Listen { on: bool }`; `FromHelper::{UserSpeaking { on }, Heard { text }, Interrupted { turn }}`; `Ready` gains `listens: bool` (absent = false); `HelperSettings` gains `first_chunk_max_words: u32`, `listen: Option<ListenSettings>`, `talk_over: TalkOverSettings` with the fields above.

- [ ] **Step 1:** Write `protocol_v2.jsonl`: every line above plus edge cases (unknown field, unknown type, `listen` absent, `ready` without `listens`), each with a `"dir"` of `to_helper` or `from_helper` and an `"ok"` flag.
- [ ] **Step 2: Failing tests** on both sides that read the same file: Python `test_every_fixture_line_parses_or_is_refused_as_marked`, Rust `every_fixture_line_parses_or_is_refused_as_marked` (`include_str!("../../../helper/tests/fixtures/protocol_v2.jsonl")`), plus round-trip tests for each new message and `a_protocol_1_hello_is_refused_with_bad_hello`.
- [ ] **Step 3:** Implement both sides. Ranges are checked on the helper as well as in `voice_config`: a value outside its range in `hello` is `bad_hello`.
- [ ] **Step 4:** `uv run pytest -q`, `cargo test -p jarvis-helper`. Commit `feat: voice helper protocol 2 (listen, heard, interrupted)`.

### Task 4: The helper hears

**Files:** Create `helper/jarvis_voice_helper/hearing.py`, `helper/tests/test_hearing.py`. Modify `pipeline.py`, `main.py`, `selftest.py`, `helper/pyproject.toml` (`pipecat-ai[kokoro,whisper]==1.17.0`), `helper/uv.lock`.

**Interfaces:**
- Consumes: protocol 2 `Settings` (Task 3).
- Produces: `hearing.ListenGate(BaseAudioFilter)` with `set(on: bool)`: while off, `filter()` returns `b""` so no audio enters the pipeline. Starts off.
- Produces: `hearing.build_input(settings, on_heard, on_user_speaking) -> HearingParts` (the transport input params, the STT processor, the user aggregator, the bridge), used by `build_pipeline`.
- Produces: `PipecatSpeaker.listen(on: bool)`; `main.run` handles `listen` and writes `heard` / `user_speaking`.
- Produces: `--selftest-listen --model --voices --whisper`: synthesises "The lighthouse keeper climbed the stairs." with Kokoro, resamples to 16 kHz, feeds it through the same VAD, Whisper and turn pipeline from a file-backed input, and exits 0 only if the heard text contains `lighthouse` and `stairs` (case-insensitive). Prints `heard_ms` and nothing of the text.

Pipeline: `transport.input()` (16 kHz mono, `audio_in_filter=ListenGate`) → `WhisperSTTService(settings=Settings(model=<whisper_path>, language=EN), device="cpu", compute_type="int8")` → `LLMUserAggregator` from `LLMContextAggregatorPair(LLMContext(), user_params=LLMUserAggregatorParams(vad_analyzer=SileroVADAnalyzer(params=VADParams(confidence=vad_threshold, start_secs=vad_min_speech_ms/1000, stop_secs=0.2)), user_turn_strategies=..., user_mute_strategies=[SpeakingPlusTail(tail_ms=250)]))` → `Bridge` → Kokoro → output. Stop strategy: `TurnAnalyzerUserTurnStopStrategy(turn_analyzer=LocalSmartTurnAnalyzerV3(cpu_count=1))` when `smart_turn`, else `SpeechTimeoutUserTurnStopStrategy(user_speech_timeout=end_of_turn_silence_ms/1000)`. `Bridge` drops every `LLMContextFrame` (nothing downstream may treat it as a prompt). `heard` is sent from the aggregator's `on_user_turn_stopped` event with the message content, trimmed to one line; empty content sends nothing. A turn longer than `max_turn_s` is ended and sent. `vad_pre_roll_ms` is the audio kept from just before speech starts (Smart Turn's `pre_speech_ms`, and the STT's own pre-speech buffer if it has one; record which exist). In this task (and afterwards whenever `talk_over.enabled` is false) George's speech mutes the user, and the mute lasts until 250 ms after his last sound was handed to the device, because the helper reports "finished" before the sound has fully played: `hearing.SpeakingPlusTail(BaseUserMuteStrategy)` with `tail_ms = 250`, used in place of `AlwaysUserMuteStrategy`. Talk-over is Task 5.

- [ ] **Step 1: Failing tests** `test_hearing.py`, with a fake STT that turns injected `VADUserStartedSpeakingFrame` / `TranscriptionFrame` / `VADUserStoppedSpeakingFrame` into a turn (fixed-silence strategy at 50 ms so tests are fast):
  - `test_a_finished_turn_is_sent_as_one_heard_line` (two transcription frames → one `heard` with both, single line).
  - `test_nothing_is_heard_while_the_gate_is_off` (`ListenGate.filter` returns `b""`; no frames reach the STT).
  - `test_an_empty_turn_sends_nothing`.
  - `test_speech_while_george_speaks_is_ignored_without_talk_over`.
  - `test_the_mute_outlasts_george_by_the_tail` (speech starting 100 ms after `BotStoppedSpeakingFrame` is still ignored; speech starting after the tail is heard).
  - `test_the_context_frame_never_reaches_the_voice`.
  - `test_heard_text_never_reaches_stderr` (capture the log sink at DEBUG; the text is absent).
  - `test_listen_disabled_opens_no_input` (`listen.enabled=false` → `ready.listens` false; the fake input factory is never called).
  - `test_no_microphone_reports_no_input_device_and_still_speaks`.
- [ ] **Step 2:** Run, see them fail. **Step 3:** Implement. `HF_HUB_OFFLINE=1` and `HF_HUB_DISABLE_TELEMETRY=1` are set in `main()` before any import that could reach the network. A missing `whisper_path` file → `whisper_missing`.
- [ ] **Step 4:** Extend the log filter test: Pipecat's STT and aggregator messages at WARNING and above are withheld like the TTS ones (the existing rule covers every `pipecat*` logger; add a test that a `TranscriptionFrame` log line is withheld).
- [ ] **Step 5:** `uv run pytest -q`, ruff. Commit `feat(helper): microphone, speech detection, Whisper and end-of-turn`.

### Task 5: Talk-over, with dip and recover

**Files:** Create `helper/jarvis_voice_helper/gain.py`, `helper/tests/test_gain.py`. Modify `hearing.py`, `pipeline.py`, `helper/tests/test_hearing.py`.

**Interfaces:**
- Produces: `gain.Gain(sample_rate: int)` with `set_target(level: float, fade_ms: int)`, `apply(pcm16: bytes) -> bytes` (a linear ramp per sample toward the target, continuous across calls, clipped to int16), `level() -> float`.
- Produces: the local and null outputs apply one shared `Gain` in `write_audio_frame`, at the last point before the sound device (a processor earlier in the pipeline is too early: a whole sentence is already queued in the output).
- Produces: `hearing.ConfirmedSpeechStart(BaseUserTurnStartStrategy)`: the talk-over rule below.
- Produces: `interrupted {turn}` on the protocol.

Rule, active only when `talk_over.enabled`; otherwise Task 4's mute stays:
1. Speech detected while George is speaking: `Gain.set_target(duck_volume, duck_fade_ms)` (if `duck_on_speech`); send `user_speaking on`.
2. Speech still going `barge_in_after_ms` later: `Gain.set_target(0.0, stop_fade_ms)`, wait `stop_fade_ms`, start the user turn with interruption (Pipecat stops the voice and clears what was queued), send `interrupted {turn}`, then `Gain.set_target(1.0, 0)`. The audio from before the trigger is kept by the detector's own buffer plus `vad_pre_roll_ms`, so the first word is in the heard text.
3. Speech ended before `barge_in_after_ms` (a cough, "mm-hm"): `Gain.set_target(1.0, resume_fade_ms)` if `resume_if_false_alarm`; no turn; send `user_speaking off`.
4. George not speaking: the turn starts at once, as in Task 4.

- [ ] **Step 1: Failing tests** `test_gain.py`: a 80 ms fade from 1.0 to 0.3 at 24 kHz reaches 0.3 after 1,920 samples and is monotonic; a fade split across three `apply` calls equals one call; `fade_ms=0` jumps; silence in gives silence out; full-scale input never wraps.
- [ ] **Step 2: Failing tests** `test_hearing.py` (timings shortened by injecting a clock or small values, no sleeps longer than 100 ms):
  - `test_long_speech_over_george_dips_then_stops_him` (order of observed gain targets `0.3` → `0.0` → `1.0`; one `interrupted` with George's turn; the words spoken become one `heard`).
  - `test_a_cough_dips_and_recovers_and_stops_nothing` (targets `0.3` → `1.0`; no `interrupted`; no `heard`; George's queued sentences still play).
  - `test_without_talk_over_enabled_nothing_dips` (`mic_open_while_speaking = false`).
  - `test_speech_when_george_is_silent_starts_a_turn_at_once`.
  - `test_duck_off_still_interrupts`.
- [ ] **Step 3:** Implement. **Step 4:** `--selftest-listen` gains a talk-over case on the null output: while a long sentence is being spoken, the synthetic phrase is fed in; exit 0 only if `interrupted` arrives and the phrase is heard.
- [ ] **Step 5:** `uv run pytest -q`, ruff. Commit `feat(helper): talk-over with dip, stop-fade and recover`.

### Task 6: Freeze and test the listening helper in CI

**Files:** Modify `helper/jarvis-voice-helper.spec`, `.github/workflows/helper.yml`, `helper/pyproject.toml` (`version = "2.0.0"`), `helper/tests/smoke_loop.py`.

**Interfaces:**
- Produces: the frozen program passes `--selftest`, `--selftest-listen` (both cases) and the loop smoke test on windows-latest; the archive is still `jarvis-voice-helper-win-x64.tar.bz2` with `jarvis-voice-helper/jarvis-voice-helper.exe` inside.
- Produces, in the job summary: the SHA-256 of the four Whisper files and the archive size.

- [ ] **Step 1:** The spec collects what the new parts need: `faster_whisper` (its `assets`), `ctranslate2` (DLLs), `av`, `tokenizers`, and Pipecat's data files `audio/vad/data/silero_vad.onnx` and `audio/turn/smart_turn/data/smart-turn-v3.2-cpu.onnx`.
- [ ] **Step 2:** `helper.yml`: `uv sync --locked`; cache key `faster-whisper-base.en-v1` holding `config.json`, `model.bin`, `tokenizer.json`, `vocabulary.txt` from `https://huggingface.co/Systran/faster-whisper-base.en/resolve/main/`; the first run prints their SHA-256 to the summary; a step "Check the Whisper files against their pins" (same form as the Kokoro one) is added once Task 8 has the pins, and fails the job on a mismatch.
- [ ] **Step 3:** Run the frozen `--selftest-listen` with a 120 s limit; the smoke test sends `listen on`, checks no crash with the null input, and `listen off`.
- [ ] **Step 4:** Push the branch; the "Voice helper" run must be green on both systems. Record archive size and the `heard_ms` and `first_sound_ms` numbers in the task report. Commit `ci(helper): freeze and self-test the listening helper`.

If the frozen program cannot load CTranslate2 or PyAV on the Windows runner, stop and record it: the design's fallback (a private Python environment set up by the app) becomes a question for Manj, not a silent change.

### Task 7: Turn numbers in the core, so a talked-over reply is dropped

**Files:** Modify `crates/jarvis-core/src/coordinator.rs`, `crates/jarvis-core/src/runtime.rs`, and each place that builds the changed events (find with `grep -rn "BrainSpeech\|BrainAction\|BrainDone\|BrainFailed" crates app/src-tauri/src`).

**Interfaces:**
- Produces: `Effect::Think { turn: u64, utterance, screen_summary, history }`; `Event::BrainSpeech { turn, text }`, `Event::BrainAction { turn, action }`, `Event::BrainDone { turn }`, `Event::BrainFailed { turn }`. The coordinator numbers turns from 1 and ignores any brain event whose `turn` is not the current one.
- Produces: `Event::Interrupted` (George was stopped by speech; sent by the app from the helper's `interrupted`): if the mode is `Thinking`, the current turn is abandoned (its number is retired, `reply_so_far` cleared, `Effect::StopSpeaking`), and the mode becomes `Listening` with the listen timer, so the words that follow are taken as the next request. In any other mode it only pushes `Effect::StopSpeaking`.
- Produces: `Coordinator::set_talk_over(&mut self, on: bool)` (default off). With talk-over on, an `Event::Utterance` that arrives in `Thinking` is itself an interruption followed by a request: the turn is abandoned exactly as for `Interrupted`, then the utterance is handled (own-voice check first). This covers speech in the silent gap before George's first sound, where the helper sends `heard` with no `interrupted`. With talk-over off, `Event::Utterance` in `Thinking` stays ignored, as today. `Event::Typed` in `Thinking` stays ignored in both cases.
- Produces: `coordinator::is_own_voice(heard: &str, spoken: &str) -> bool` (pure): both are lower-cased and split into words with punctuation removed; true when `heard` has at least 2 words and at least 70% of its words occur in `spoken` in the same order (longest common subsequence of words ÷ words in `heard`). On `Interrupted` the coordinator keeps the abandoned turn's `reply_so_far` as `last_spoken`. The first `Event::Utterance` after an interruption that `is_own_voice(text, last_spoken)` is dropped: no `Think`, no `Heard` caption, `Effect::OwnVoiceDropped` (the app logs a count), and the mode goes to `FollowUp` with its timer. `Event::Typed` is never checked.

- [ ] **Step 1: Failing tests** in `coordinator.rs`:
  - `a_late_piece_of_an_abandoned_turn_is_not_spoken` (Think 1, `Interrupted`, then `BrainSpeech{turn:1}` → no `Speak`).
  - `a_late_action_of_an_abandoned_turn_is_not_dispatched`.
  - `a_late_done_of_an_abandoned_turn_changes_nothing` (mode stays `Listening`; history has no assistant entry for turn 1).
  - `the_words_after_an_interruption_become_the_next_request` (`Interrupted`, `Utterance("...")` → `Think{turn:2}`).
  - `an_interruption_with_no_words_returns_to_idle_after_the_listen_timeout`.
  - `interrupted_outside_thinking_only_stops_the_voice`.
  - `with_talk_over_on_an_utterance_while_thinking_abandons_the_turn_and_becomes_the_request` and `with_talk_over_off_an_utterance_while_thinking_is_ignored` (today's behaviour, unchanged).
  - `a_failure_of_an_abandoned_turn_says_nothing` (no "can't reach my brain" for turn 1).
  - `is_own_voice` table: spoken `"The old keeper climbed the long stairs every evening to light the lamp."`; heard `"climbed the long stairs every evening"` → true; `"the long stairs every evening to light"` → true; `"keeper climbed the stares every evening"` (one misheard word of six) → true; `"stop"` → false (one word); `"what time is it in Lisbon"` → false; `"tell me about the lamp"` → false (2 of 5 in order); empty `spoken` → false.
  - `georges_own_words_after_an_interruption_are_dropped_and_not_sent` (Think 1, speech pieces, `Interrupted`, `Utterance(<a stretch of the reply>)` → no `Think`, one `OwnVoiceDropped`, mode `FollowUp`).
  - `a_real_request_after_an_interruption_is_still_taken` and `own_voice_is_only_checked_straight_after_an_interruption` (the same words as an ordinary later request are sent).
- [ ] **Step 2:** In `runtime.rs`: `the_runtime_stamps_brain_events_with_the_turn_it_was_given`, and the four timeout tests still pass with turns.
- [ ] **Step 3:** Implement; update every constructor of the changed variants and every `match` on `Effect` or `Event`, the app crate's included, so the whole workspace still builds after this task (the app may handle `Effect::OwnVoiceDropped` with its log line already here). `cargo test -p jarvis-core -p jarvis-node`. The app crate compiles only in CI: list every line changed there in the report, then push for CI.
- [ ] **Step 4:** Commit `feat(core): turn numbers; an interrupted reply is dropped; George's own words are never a request`.

### Task 8: The bridge learns to listen; who-listens rule; downloads

**Files:** Modify `crates/jarvis-helper/src/link.rs`, `process.rs`, `bin/fake-helper.rs`, `install.rs`, `voice_config.rs`. Create `crates/jarvis-helper/src/hearing.rs`.

**Interfaces:**
- Produces: `LinkEvent::{Heard(String), UserSpeaking(bool), Interrupted(u64)}`; `LinkEvent::Ready { helper_version, listens }`; `HelperVoice::listen(&self, on: bool)` (always queued, like `stop`); `HelperVoice::listens(&self) -> bool`.
- Produces: `hearing::route(want_command: bool, want_wake: bool, replying: bool, talk_over: bool, helper_listens: bool) -> Hearing { ears_command: bool, ears_wake: bool, helper: bool }`. `want_command` is true in the modes `Listening` and `FollowUp`; `replying` is true in the mode `Thinking` (today nobody listens then):
  - `helper_listens` false → `{ ears_command: want_command, ears_wake: want_wake, helper: false }` (build 24 behaviour; the app's ears never listen during a reply).
  - `helper_listens` true → `{ ears_command: false, ears_wake: want_wake, helper: want_command || (replying && talk_over) }`.
- Produces: `voice_config`: no new key (24 keys, unchanged); `VoiceConfig::helper_settings(&self, files: &HelperFiles) -> HelperSettings` filling protocol 2, with `talk_over.enabled = mic_open_while_speaking`. `echo_cancellation = true` gives no warning and has no effect until slice 3.
- Produces: `install`: `HELPER_TAG = "voice-helper-v2"`, `HELPER_SHA256` (pinned in Task 10; until then a value that cannot match, so tests of the real `ensure` still refuse), `WHISPER_DIR = "faster-whisper-base.en"`, `WHISPER_FILES: &[CheckedFile]` (four files, pins from Task 6's run), `HelperFiles` gains `whisper: PathBuf`. Order: helper archive, Kokoro files, Whisper files; a failure at any step returns `Err` and nothing later is fetched.
- `fake-helper` gains `--listens`, `--hear "<text>"` (after each `listen on`, sends `user_speaking on`, `heard`, `user_speaking off`) and `--interrupt-on-say` (answers each `say` with `speaking on`, `interrupted`, `speaking off`).

- [ ] **Step 1: Failing tests:** `route` truth table (all 32 rows, named `never_both_never_neither`: never both `ears_command` and `helper`; for every row with `want_command`, exactly one of them; `helper` during a reply only with talk-over and a listening helper; `ears_command` never during a reply); `listen_is_queued_even_when_say_is_at_its_cap`; `a_heard_line_reaches_the_callback`; `heard_text_is_never_logged` (run with a capturing subscriber at TRACE; the text is absent); `ready_without_listens_means_it_does_not_listen`; `the_recommended_block_still_loads_clean` (the existing test, unchanged) and `talk_over_follows_mic_open_while_speaking` (default block → `talk_over.enabled` true; `mic_open_while_speaking = false` → false); install tests for the Whisper files (a tampered `model.bin` fails; the Kokoro files are not fetched again).
- [ ] **Step 2:** Implement. `cargo test -p jarvis-helper -p jarvis-fetch`, clippy `-D warnings`, fmt.
- [ ] **Step 3:** Commit `feat(helper): listen, heard and interrupted on the bridge; who-listens rule; Whisper files`.

### Task 9: Wire it into the app

**Files:** Modify `app/src-tauri/src/voice_mode.rs`, `app/src-tauri/src/lib.rs`. (Compiles only in CI.)

**Interfaces:**
- Consumes: Tasks 7 and 8.
- Produces: one function `on_heard(text: String)` in `lib.rs` holding today's body of the ears' `on_text` closure (noise filter `jarvis_ears::is_noise`, spoken approvals, then `Event::Utterance`), called by both the ears and the helper's `Heard` event.
- Produces: where `lib.rs` now calls `self.ears.set_listening(command); self.ears.set_wake(wake);`, it calls `hearing::route(command, wake, m == Mode::Thinking, talk_over, helper_listens)` and applies the three results: the ears as before, and `helper.listen(...)` through the supervisor's current voice; `self.mic.set_active(...)` is true whenever any of the three is. `talk_over` is `VoiceConfig::mic_open_while_speaking`, and the same value is given to `Coordinator::set_talk_over` once at start, but only while a listening helper is in use (with the app's ears doing the hearing it stays off).
- Produces: `helper_listens` is true only while the slot holds a helper whose `ready` said `listens: true`. On every supervisor status change (helper ready, helper closed, fallback, retry) the route is applied again with the coordinator's current wants, so the ears take over the moment the helper is gone and hand back when one is ready.
- Produces: `LinkEvent::Interrupted` → `Event::Interrupted`; `LinkEvent::UserSpeaking` is ignored in this slice. `Effect::OwnVoiceDropped` → one log line at info, `own_voice_dropped` with a running count for the session and no text.
- Produces: the turn clock's `heard()` is called for helper-heard text exactly as for the ears.

- [ ] **Step 1:** Implement. No new screen text. No log line carries text.
- [ ] **Step 2:** Push for CI: `clippy --workspace --all-targets -- -D warnings` and all tests green on both systems.
- [ ] **Step 3:** A Windows-only integration test in the app crate using `fake-helper --listens --hear "open the news"`: after a simulated wake, the ears' command listening is off, the helper got `listen on`, and one `Event::Utterance` arrives; when the fake helper is killed, the ears' command listening comes back within one event. (If the app crate's structure cannot host this test without a window, put the same assertions on a small `HearingRouter` struct moved into `jarvis-helper` and record the ruling.)
- [ ] **Step 4:** Commit `feat(app): the helper hears while JARVIS is awake; the ears keep the wake word and the fallback`.

### Task 10: Release and live check

- [x] **Step 1:** Whole-branch review on the most capable model, pointed at the ledger's deferred items and the Review Focus. One fix wave, scoped re-review, CI green. *(Done 29 Nov: review "With fixes"; fix wave `aef9cd6..61350bb`; re-review clean apart from two parked Minor findings (R37, R38); CI run 46263301059 and Voice helper run 46263301045 green on `61350bb`.)*
- [x] **Step 2 (Manj):** publish pre-release `voice-helper-v2` from the Releases page, Target `voice-slice-2`. The build attaches the helper. *(Done by Manj on 29 Nov: tag on `61350bb`; Voice helper run 46280234566 green; asset `jarvis-voice-helper-win-x64.tar.bz2`, 143,112,908 bytes.)*
- [x] **Step 3:** Failing test `the_helper_hash_is_pinned` updated to the new value; pin `HELPER_SHA256` from the run, checked against GitHub's asset digest and an independent download; run the real `install::ensure` end to end on the build machine. *(Done in `4a3936b`, `crates/jarvis-helper/src/install.rs:15`. The real `ensure` accepted and unpacked the archive; the Whisper files could not be fetched on the build machine, which cannot reach huggingface.co, so that part took R27's path: the helper speaks, the app's ears listen.)*
- [x] **Step 4:** Design revision 3 (C-1 to C-3 and the turn numbers), ADR-015 addendum, `status.md`, `handoff.md`, review record. Merge `main` into the branch if it has moved. *(Done 29 Nov in `cc163ef`: review record `.10x/reviews/2026-11-29-voice-slice-2.md`. `main` had not moved from `16b4b16`.)*
- [ ] **Step 5 (Manj):** merge the pull request; the installer builds.
- [ ] **Step 6: Live check on Manj's PC**, fictional phrases only. *(List amended 29 Nov 2026 after the final review (R32, R33, R34). Items 1 to 11 keep their numbers; items 12 to 15 are new.)* Default settings unless an item says otherwise. The log is `%LOCALAPPDATA%\in.mhsurgery.jarvis\logs\jarvis.<date>.log`.
  1. **First start.** The app downloads the new helper (about 143 MB) and then the speech model (about 140 MB); then the status line goes away. Note how long each download takes. Until both have finished George has no new voice, and the wake word is not yet ready either (voice first, then hearing: `app/src-tauri/src/lib.rs:881-888`). If the speech model cannot be fetched, George still speaks with the new voice and the app's own ears hear (R27).
  2. "Hey Jarvis", then a request straight away: the first word is not lost, 10 times out of 10.
  3. Ten ordinary requests: `speak_to_sound_ms` in the log is typically under 1 s and never above 2.5 s; no "unspoken piece" line (one may appear, falsely, for a piece of about 30 words or more that takes over 3 s to make; it is still spoken). Each request is heard correctly (count the mishearings: this is the check on `base.en`). Also count any request that is answered in two halves, as two replies.
  4. **A long pause in the middle of a request**, with a long second part: "Tell me about ... the history of the lighthouse at Alexandria and who built it". He waits for the end, and the one reply answers the whole sentence (the final review's I1, fixed in `809ce29`).
  5. **Spoken decisions and "stop".** With one approval card open and George quiet, "approve" decides it. Over George, "Jarvis, stop" stops him (R34). Record what each does. (The spoken decision words are "approve" and "deny", `crates/jarvis-node/src/approval.rs:139-140`; this item said "yes" before.)
  6. On headphones, ten talk-overs: he has stopped within about half a second each time, and the interrupting words come through as the next request in at least 9.
  7. On headphones, a cough and an "mm-hm": he dips and comes back.
  8. **On loudspeakers, default settings (rewritten, R32).** Talk-over stays on by Manj's decision, so George is expected to hear himself and cut his own replies short. Ask for one reply that would take about two minutes. Record: whether the reply is heard to the end; how many times he cuts himself off; the number of `own_voice_dropped` lines; and the number of requests sent to the brain for that one question (more than one means some of his own cut-off words were sent as a paid request). His own words must not be answered: each time he cuts himself off, the log should show `own_voice_dropped` and no new reply should start. With the TV on, keep it to one minute and count the same things. The escape is item 9.
  9. On loudspeakers with `mic_open_while_speaking = false` in `voice.toml`: talk and clap while he speaks; he neither stops nor reacts. On the loudspeakers he actually uses (HDMI or Bluetooth add delay), also check that the end of a long sentence is not answered as a request.
  10. End `jarvis-voice-helper.exe` while he is listening: the next spoken request is still heard (the app's ears took over), and the screen says "Voice helper unavailable. Using my built-in voice." after the second time.
  11. The log has none of the phrases spoken or heard.
  12. **A bare "stop" over George** (R34): expected to do nothing (he dips and carries on), because anything under about 0.55 s is treated as a cough. Then "Jarvis, stop": he must stop. Record what each did.
  13. **"Approve" over George** with one card open: expected, nothing is approved, the card stays open and no new reply starts; the log shows `spoken_decision_held_back`, or nothing at all if the word was too short to count as talking over him (R29, R31, R33). Then "approve" said in silence: approved.
  14. **Headset unplugged before the app starts** (the final review's I3, fixed in `8c1a4ec`): George still speaks with the new voice, the screen does not say the helper is unavailable, and requests are still heard (the app's own ears). Then unplug and plug the headset back in during a session, and note what happens: nothing yet notices a helper that has lost its microphone (known limit).
  15. **Quiet room and coughs.** After a reply, five minutes in a quiet room, with one cough during it: count requests that start by themselves. Then one request with a cough in the middle of a pause ("Send the note to the lighthouse keeper ... *cough* ... tomorrow, not today"): note whether it arrives as one request or two (R37).

  Throughout: fictional phrases only, and item 11's rule holds for every item: the log must contain none of the words spoken or heard. Only the live check runs the real app wiring (`voice_mode::on_event` and the hearing hub in the app crate), the real microphone through PyAudio's default devices, and Kokoro and Whisper together on his CPU (watch for gaps between sentences while he is talking over George).

---

## Not in this slice

- Echo cancellation (so George may still stop himself on speakers); never sleeping; "go to sleep" as standby; the one-word rule (all slice 3).
- Cancelling an interrupted reply on the server (the server still finishes it; logged as a server follow-up).
- The server saying why its brain is down (spending limit, key) instead of "I can't reach my brain": a server change, planned separately.
- Speaking with built-in George during the first download; a heartbeat for a helper that is alive but stuck; a Windows Job Object; a download idle timeout (carried from the slice 1 review; taken up in slice 3 unless the live check shows a need sooner).
