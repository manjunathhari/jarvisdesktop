# JARVIS voice upgrade — design

*Revision 3, 29 Nov 2026. Revision 2 (27 Nov 2026) was **approved by Manj, 27 Nov 2026 (21:50)**, including "go to sleep" as standby. Plan for slice 1: `.10x/plans/2026-11-27-voice-slice-1.md`; plan for slice 2: `.10x/plans/2026-11-28-voice-slice-2.md`. Revision 2's code was read at `main` = `27ee333`; revision 3's at branch `voice-slice-2`, `4a3936b`. Revision 1 proposed fixing the voice inside the Rust app; Manj chose the Pipecat helper route instead (27 Nov, 21:46), so revision 2 replaced it.*

*Revision 3 records what slice 2 actually built. Manj made three choices before the build (C-1 to C-3, 28 Nov) and one decision after the final review (R32, 29 Nov). The changes marked "ruling" below were decided by the controller during the build and are for his review; only R32 is his own decision. Each ruling is written out in full in `.10x/reviews/2026-11-29-voice-slice-2.md`. Slice 2 is built and reviewed on `voice-slice-2`; it awaits Manj's merge, and its live check is pending.*

## What changed in revision 3
Bottom line: once JARVIS is awake the helper now hears, knows when Manj has finished, and stops George when he is talked over. On loudspeakers George will cut his own replies short until slice 3, by Manj's choice.
- C-1 (Manj): talk-over is on by default, loudspeakers included. This replaces the rule that talk-over on speakers ships only at zero self-interruptions.
- C-2 (Manj): the app and the helper both keep a microphone open; only one of them listens for a request.
- C-3 (Manj): the helper hears with faster-whisper `base.en` (about 140 MB), not `small.en`.
- R32 (Manj): talk-over stays on by default with no fuse, knowing that on loudspeakers George cuts his own replies short.
- Ruling R1: during a reply the helper keeps listening when talk-over is on; the app's own ears never listen during a reply.
- Ruling R28: the "who listens" state lives in a small part of `jarvis-helper` that the app only calls.
- Ruling R2: with talk-over on, words heard while JARVIS is still thinking abandon that reply and become the request.
- Ruling R19: an own-voice guard covers everything George says, in every mode.
- Ruling R21: being talked over ends the reply in every mode; George's own echo heard while thinking is dropped and the reply goes on.
- Ruling R23: an echo is a near-word-for-word stretch of what George said; a single heard word counts if he said it.
- Ruling R24: lines the app speaks itself (announcements, approval lines) are remembered by the guard too.
- Ruling R20: brain events and actions carry the core's turn number; a talked-over turn's late speech is dropped, its screen updates still apply.
- Ruling R13, R25, R31: the helper's speech carries its own turn number; a stale "interrupted" is reported but retires nothing.
- Ruling R22: the PC and Board actions and approval cards of a talked-over reply still happen in this slice.
- Ruling R29, R31, R33 (and the fix wave's M2): the first words heard after an interruption never decide an approval; a decision word there is dropped, not sent to Claude.
- Ruling R30: the app tells the core whether talk-over applies, as the helper comes and goes.
- Ruling R12: the app ignores the helper's "user speaking" signal in this slice.
- Ruling R13, R14, R15, R17, R33: talk-over as built: dip, fade, stop, the 250 ms tail, false alarms.
- Ruling R34: a bare "stop" said over George does not stop him; "Jarvis, stop" does.
- Ruling R26: the speech-model files are pinned by SHA-256, checked again on a fresh download in CI.
- Ruling R27: the speech model is optional; if it cannot be fetched the helper still speaks and the app's ears hear.
- Ruling R9: the microphone is chosen by device number, like the speaker.
- Ruling R4, R6, R7: the short first chunk, and the app (not Pipecat) sends one sentence at a time.
- Ruling R3: the helper never logs Kokoro's phonemes.
- Final-review fixes (R35): a helper with no microphone is kept as the voice; a part that can no longer work ends the helper; a pause or a stall no longer cuts a request in two.
- Ruling R37, R38 and the final review's left items: limits carried to slice 3 (below).
- Correction: the spoken approval words are "approve" and "deny", not "yes" and "no" (`crates/jarvis-node/src/approval.rs:139-140`).

## What Manj asked for
In his words: the voice must be **clean and smooth**, **fade out when talked over**, **stop when someone is talking**, and stay awake. He set the sleep timer to **0, never sleeps**. He chose **Pipecat as a helper in front of his own server**, because its talk-over and turn-taking are already proven and it leaves room for the future.

## What was wrong before slice 1 (from the code)
1. **The Windows voice can take over silently.** When George is not loaded the app speaks through the web view's `speechSynthesis`. The screen shows nothing, and the installed app writes no log file.
2. **George pauses between sentences.** One sentence is made, played to the end, and only then is the next one made.
3. **He is deaf while he talks.** The mic is off while he answers.
4. **Replies are cut at 8 seconds.** The app gives up on a reply whose last piece arrives more than 8 s after the request (`BRAIN_TIMEOUT`).
5. **The sleep clock starts too early**, when the reply text arrives, not when George finishes.

Slice 1 removed the Windows voice, added the log file and raised the 8 s cap (ADR-015). Slice 2 lets George hear while he talks. The sleep clock is slice 3.

## The route
```
Microphone -> Pipecat helper (hearing, turns, talk-over, George) -> Speakers
                    ^  |
              reply |  | your words, as text
                    |  v
               JARVIS app (screen, Board, approvals, wake word)
                    ^  |
                    |  v
               JARVIS server on Hostinger -> Claude
```
- The helper is a second program on the PC. It speaks, and while JARVIS is awake it hears. The app keeps the wake word (see "Who listens when").
- In Pipecat's pipeline the place where an AI model normally sits is filled by **a bridge to the JARVIS app**. The helper never calls Claude and holds no key.
- The server, memory, approvals, the Board and the cost cap are untouched.
- Sound never leaves the PC (ADR-004 holds). Only text goes to the server, as today.

## Goals
- George is the only voice on Windows, with no gaps or clicks inside a reply.
- When someone speaks over him he fades down, stops, and listens to what was said.
- Once awake he stays awake until told "go to sleep".
- Everything in the voice path stays free and on the PC.
- Voice engines can be swapped later by changing settings, not by rewriting the app.

## Not in this build
- Pipecat talking straight to Claude (it skips the server).
- Voice on the phone node. The helper does not run on Android; the phone's voice will be its own piece of work.
- The gapless fix inside the Rust voice. The built-in George stays as he is, as the fallback.
- Cancelling an interrupted reply on the server. The desktop drops the rest of what George would have said; the server still finishes the reply. Its PC actions, Board actions and approval cards still reach the PC and still happen (ruling R22: they never pass the part of the app that drops a talked-over reply). Logged as a server follow-up.
- Telling voices apart. "Someone" means any voice in the room.

## What would make it a failure
- George's own words being answered as a request. The own-voice guard is there for this (below).
- JARVIS going silent because the helper did not start. The app must fall back and say so on screen.
- Revision 2 also said: talk-over on speakers ships only at zero self-interruptions. **Manj overrode that (C-1, 28 Nov; reaffirmed as R32, 29 Nov).** On loudspeakers with the default settings George hears himself about 0.6 s into a reply and stops, and the rest of that reply is not spoken. Sometimes his cut-off words are misheard enough to pass the guard and are sent to Claude as a paid request (the final review's C1). The escape is one line in `voice.toml`: `mic_open_while_speaking = false`. Slice 3's echo cancellation is the real fix.

## Approaches
| | Trade-off | Decision |
|---|---|---|
| Fix the Rust voice path | One small app; same code for the phone. Talk-over and turn-taking would be new code, tuned from scratch. | Not chosen. It was Claude's recommendation. |
| **Pipecat helper in front of the server** | Proven talk-over and turn-taking, Smart Turn, engines swappable. Adds a second program, a bridge, and a separate phone voice later. | **Chosen by Manj, 27 Nov** |
| Pipecat straight to Claude | Fastest demo. Skips the server and needs a Claude key on the PC. | Dropped |

## Decisions inside the chosen route
All of these are Claude's calls unless marked.

**The helper**
- A Python program in the repo (`helper/`), on a pinned Pipecat version: `pipecat-ai[kokoro,whisper]==1.17.0` (`helper/pyproject.toml:7`). Helper version 2.0.0.
- CI builds it into a ready-to-run Windows program. The app downloads it on first start, the same way it downloads the voice models, so nothing is installed by hand and the installer stays small. The frozen program loads the hearing libraries on Windows, so the private-environment fallback was not needed (Task 6, Voice helper run 46235570964).
- The app starts the helper, watches it, and restarts it once if it dies.
- **Fallback:** if the helper cannot run, the app uses today's built-in George and shows "Voice helper unavailable". The Windows voice is removed either way.
- **A helper that cannot open the microphone is kept as the voice.** It says so with `error no_input_device`, then `ready` with `listens: false`; the app keeps it and its own ears hear (`crates/jarvis-helper/src/link.rs:75-84`, `app/src-tauri/src/voice_mode.rs:212-217`; fix `8c1a4ec`).
- **A part Pipecat marks as unusable ends the helper** (`helper/jarvis_voice_helper/pipeline.py:148`), so the app restarts it once and then falls back, instead of the helper staying alive but mute or deaf.
- `voice_engine = "pipecat"` or `"builtin"` in the settings file. This is the on/off switch Manj asked for.

**The bridge (protocol 2)**
- The app and the helper talk over the helper's own input and output pipes, one JSON message per line. No network port is opened. Both sides read one contract file, `helper/tests/fixtures/protocol_v2.jsonl`. An app and a helper with different protocol numbers refuse each other, and the app falls back.
- App to helper: `hello` (the settings, including `listen` and `talk_over`), `say` (text and its turn), `stop`, `listen` on or off, `shutdown`.
- Helper to app: `ready` (with `listens`), `speaking` on or off (with its turn), `user_speaking` on or off, `heard` (the text), `interrupted` (with the turn George was speaking), `error`.
- The microphone is chosen by device number or left to Windows' default, the same as the speaker (ruling R9).
- Spoken approvals ("approve", "deny") and "stop" arrive as heard text and are handled by the app, as with the app's own ears. A spoken decision needs exactly one open card (`crates/jarvis-node/src/approval.rs:135-147`).

**Turn numbers**
There are two counters, one in the core and one on the bridge.
- **The core's turn.** Each request sent to the brain gets a number, from 1. Every brain event (speech, action, done, failed) and every action dispatch and result carries it. An event whose turn is not the current one is ignored (ruling R20). A talked-over turn is retired: its late speech, follow-up actions and failure message are dropped, but its screen updates still apply, because the action did happen.
- **The bridge's speech turn.** Every `say` carries the bridge's turn, and the app's `stop` moves it on by one. The helper's `speaking` and `interrupted` lines carry it back. After the helper sends `interrupted` for a turn, it drops every later `say` of that turn (ruling R13; `pipeline.py:476`); this is safe because the app always answers an interruption with `stop`. An `interrupted` for a turn that is not the bridge's current one is reported to the app as stale: it holds back the next spoken approval but retires nothing (rulings R25, R31; `link.rs:174-180`, `210-218`).
- `speaking off` and `interrupted` may arrive in either order, and the app accepts both (ruling R17).

**Engines inside the helper**
- Voice: Kokoro v1.0, voice `bm_george`, through Pipecat's Kokoro service. The first sentence of a reply may be cut at a comma so he starts sooner (`first_chunk_max_words`, default 12): only when the rest has at least 2 words and no more than 4 times the words of the first part (ruling R6). The app already sends one sentence per `say`; Pipecat does not split them (ruling R4). A split is reported like a boundary between two sentences (ruling R7).
- Hearing: faster-whisper `base.en`, 8-bit, on the CPU (C-3). The app's own ears keep `small.en` for when the helper is not listening.
- Speech detection: Silero VAD.
- End of turn: Smart Turn v3, which is Pipecat's default and runs on the CPU. A fixed-silence rule is the fallback.
- **The speech-model files are pinned.** The four `base.en` files are each checked against a SHA-256 (`crates/jarvis-helper/src/install.rs:47-71`). CI checked the pins against a second, fresh download (ruling R26; Voice helper run 46243396365).
- **The speech model is optional** (ruling R27). The helper and the Kokoro files are required. If only the speech model cannot be fetched or checked, the helper still speaks with the new voice, says it does not listen, and the app's own ears hear as in build 24. The download is tried again at the next start (`install.rs:141-153`).

**Who listens when** (C-2, rulings R1, R28)
- Both programs keep a microphone open; only one listens for a request (`crates/jarvis-helper/src/hearing.rs:264-268`). The Windows microphone light is on all the time, as it is with the wake word.
- **Standby:** the app listens for the wake word. The helper's microphone gate is shut.
- **Awake (listening, or the follow-up window):** the helper hears the request. The app's ears do not listen for a request.
- **During a reply:** the helper listens only when talk-over is on. The app's ears never listen during a reply (`hearing.rs:28-49`).
- **No listening helper** (helper down, built-in George, no microphone for the helper, no speech model): the app's ears do everything, exactly as in build 24.
- The wake word stays in the app, where it caught 20 of 20.
- The app tells the core whether talk-over applies: only while a helper that listens is the voice and `mic_open_while_speaking` is true (ruling R30).
- The helper's `user_speaking` signal is sent but the app ignores it in this slice (ruling R12).

**Talk-over** (as built; `helper/jarvis_voice_helper/talkover.py:175-195`)
Talk-over is on when `mic_open_while_speaking` is true, the default (C-1, R32).
1. Speech is detected while George is speaking (after `vad_min_speech_ms`, 250 ms): he dips to 30% over 80 ms.
2. If the speech is still going 300 ms later (`barge_in_after_ms`), he fades out over 60 ms and stops, the helper sends `interrupted`, and the words become the next request. Pipecat's stop drops the rest of what he was going to say. "Still going" is judged on what the detector hears at that moment; if it is in a short silence, the decision waits for its verdict (ruling R14). The frozen program's self-test on the Windows CI runner recorded `interrupted_ms=812` and `stop_ms=851` (Voice helper run 46235570964).
3. If the speech ends first (a cough, an "mm-hm"), he comes back to full volume over 250 ms; no turn, and the sound is never transcribed. With `resume_if_false_alarm = false` the dip stays for the rest of what he is saying, and he is back at full volume before his next reply (ruling R15).
4. George not speaking: the request starts at once.
- **The tail.** For 250 ms after George's last sound the helper still counts him as speaking (`hearing.py:64`, `talkover.py:34`), because sound reaches the room after the helper hands it over. A decision in the tail cuts the rest of that reply (ruling R17).
- **Speech that began over George always reports `interrupted`**, even if he has gone quiet before it is confirmed, so the guard below is armed (ruling R33).
- Anything shorter than about 0.55 s (250 ms + 300 ms) is a cough by design. A bare "stop" said over him therefore does nothing; "Jarvis, stop" or a longer phrase stops him (ruling R34).
- With `mic_open_while_speaking = false` the helper is deaf while George speaks and for 250 ms after, as build 24's ears were, and nothing is interrupted.

**The own-voice guard** (rulings R19, R21, R23, R24; `crates/jarvis-core/src/coordinator.rs:220-250`, `467-481`, `539-563`)
On loudspeakers the helper can hear George. His words must never become a request.
- The core remembers everything George has said since the last accepted request or wake, up to the last 600 words, including the lines the app speaks itself (announcements, approval lines).
- An `interrupted`, in any mode, stops George, ends the rest of that reply, and arms a check on the next thing heard (R19, R21).
- That next thing heard is dropped if it is George's own words: one word he said, or two or more words that match at least 70% of a short stretch of what he said, in order (R23). The app logs `own_voice_dropped` with a count and no words.
- With talk-over on, something heard while JARVIS is still thinking is checked the same way: if it is his echo it is dropped and the reply goes on; if not, the reply is abandoned and the words become the request (R2, R21).
- The check is disarmed by that one utterance, a wake, a tap, a typed line, or the timeout to standby. Typed text is never checked.

**Spoken approvals after an interruption** (rulings R29, R31, R33, and the fix wave's M2)
- The first thing the helper hears after an `interrupted` (current or stale), or after the app stops George while the helper says he is speaking, may not decide an approval: it may be George's own "approve" (`hearing.rs:205-240`).
- If that line is a decision phrase with a card open, it is dropped: nothing is decided and nothing is sent to Claude. The log says `spoken_decision_held_back`, with no words (`app/src-tauri/src/lib.rs:258-262`). Said again once George is quiet, it decides as usual.
- Text heard by the app's own ears is treated as before: they never hear George.

**What is logged**
Counts and timings only, never words (`.10x/plans/2026-11-28-voice-slice-2.md`, Global Constraints).
- The helper's `heard` text goes only to the app, as a protocol line. It never goes to the helper's log. The helper's log drops Pipecat's messages below WARNING and withholds their text above it, and removes `LOG_LEVEL` so Kokoro never logs phonemes (ruling R3).
- In the app, `Heard` and the reply text have debug forms that hide the text, and the log file is capped at info. Lines added in this slice: `own_voice_dropped` (a count), `spoken_decision_held_back`, "the voice helper cannot listen; it still speaks" (a code only), the speech-model warning (the folder name only), and the helper's talk-over lines (milliseconds only).

**Echo cancellation**
- Pipecat's local mic input has none of its own. It has a slot for an input filter, and that is where a WebRTC echo canceller goes, with George's own output as the reference.
- Chosen by a test on Manj's PC in slice 3. Until then, on loudspeakers with talk-over on, George cuts his own replies short (C-1, R32).

**Staying awake** (Manj: `follow_up_window_s = 0`; slice 3)
- Once JARVIS has answered he keeps listening until someone says "go to sleep". Everything said in the room is treated as a request; each is a call to Claude against the monthly cap. Manj accepted this.
- The 10 s wait after a wake greeting stays: if nothing at all is said he returns to standby.
- **"Go to sleep" becomes standby** (the wake word still works). "Mic off", "mute" and "stop listening" remain the hard off. *(Approved with the design.)*
- A number above 0 brings the timer back, counted from when George stops speaking.
- In slice 2 the follow-up window is still 30 s and the listen wait 10 s, as in build 24.

**Other**
- The 8 s cap on a reply is raised so long answers are not cut.
- The app writes a small rolling log file (voice and helper status, errors, timings; not what was said). The helper's log goes into it.
- Timings are logged from the end of Manj's last word to George's first sound.
- ADR-015 records Python on the desktop and replaces the "all listening through sherpa-onnx" part of ADR-005. Its addendum of 29 Nov 2026 records the helper's hearing.

## Voice settings file
`voice.toml` in the app's data folder, beside `node.toml`. The app reads it at start and passes it to the helper. A missing line uses the default; a bad value is logged and replaced by the default. It has 24 keys (`crates/jarvis-helper/src/voice_config.rs:15-40`); slice 2 adds none.

| Setting | Start value | Note |
|---|---|---|
| `voice_engine` | "pipecat" | "builtin" switches the helper off. |
| `vad_threshold` | 0.5 | 0.6 if the room is noisy. |
| `vad_min_speech_ms` | 250 | |
| `vad_pre_roll_ms` | 300 | Keeps the first word of an interruption. |
| `smart_turn` | true | Pipecat decides when you have finished. *(Claude's call.)* |
| `end_of_turn_silence_ms` | 700 | Manj's value. Used only when `smart_turn` is false. |
| `max_turn_s` | 30 | |
| `duck_on_speech` / `duck_volume` / `duck_fade_ms` | true / 0.3 / 80 | |
| `barge_in_after_ms` | 300 | |
| `stop_fade_ms` | 60 | |
| `resume_if_false_alarm` / `resume_fade_ms` | true / 250 | |
| `tts_speed` | 1.0 | |
| `tts_chunk` | "sentence" | |
| `first_chunk_max_words` | 12 | Switched off (0) if the split is audible. |
| `sentence_gap_ms` | 0 | Read, no effect yet. |
| `echo_cancellation` / `mic_open_while_speaking` | true / true | `mic_open_while_speaking` is the talk-over switch (C-1). Set it to false on loudspeakers to stop George cutting himself off. `echo_cancellation` has no effect until slice 3. |
| `follow_up_window_s` | **0** *(Manj)* | 0 = never sleeps. Read, no effect until slice 3. |
| `sleep_phrase` | "go to sleep" | Sends JARVIS to standby. Read, no effect until slice 3. |
| `ignore_noise_min_words` | 2, with exceptions | One-word utterances are ignored unless they are a known command ("stop", "clear", "mute", "quit") or the answer to a pending approval ("approve", "deny"). *(Claude's call.)* Read, no effect until slice 3. |
| `sample_rate_hz` | 24000 | Accepts only 24000 (slice 1). |

## Build order
Three slices. Each is its own branch, passes CI on Windows and Linux, and ends with a live check on Manj's PC. Pushing, merging and installing each need his go-ahead.

1. **The helper speaks.** CI builds the helper; the app downloads, starts and watches it; the bridge; George speaks replies through Pipecat; status on screen, log file, fallback to built-in George, no Windows voice, the 8 s cap, the settings file. Hearing is still the Rust ears. *(Merged as PR #20, `16b4b16`; build 24 live-checked on 28 Nov.)*
2. **The helper listens.** Mic, faster-whisper `base.en`, Smart Turn, talk-over with dip and recover, the hand-over between the app's ears and the helper, spoken approvals and "stop", turn numbers, the own-voice guard, a short first chunk. *(Built and reviewed on `voice-slice-2`; awaiting Manj's merge; live check pending.)*
3. **Speakers and staying awake.** The echo test and filter, no sleep timer, "go to sleep" as standby, the one-word rule. Also carried here from slice 2:
   - a limit on paid calls per minute (a TV voice, or George's own cut-off words, can each become a request);
   - the listen and follow-up timers held while Manj is speaking, using the helper's `user_speaking`, and the greeting stopped when he starts speaking straight after the wake;
   - a heartbeat for a helper that is alive but deaf or mute;
   - a time limit on the speech-model download, and speaking with built-in George during the first download;
   - the 250 ms tail as a setting;
   - removing the old `voice-helper-v1` folder;
   - deciding whether a transcribed "stop" should stop George (R34);
   - the cough-in-a-pause split (R37) and the newer-turn cut (R38);
   - cancelling a talked-over reply on the server, so its PC and Board actions stop too (R22);
   - the follow-up timer counted from when George stops speaking.

## Live checks on Manj's PC (fictional phrases only)
- **Slice 1** (passed, build 24, 28 Nov): a six-sentence reply with no gap longer than a natural pause, no clicks, never the Windows voice; a reply longer than 8 seconds spoken to the end; the helper closed by hand, JARVIS says so on screen and built-in George still speaks.
- **Slice 2:** the list is kept in one place only: the plan's Task 10, Step 6 (`.10x/plans/2026-11-28-voice-slice-2.md`), amended on 29 Nov 2026 after the final review. It is pending.
- **Slice 3:** George speaks for 2 minutes on speakers with the live TV on: **0** self-interruptions with echo cancellation. After a reply he is still listening after 5 silent minutes; "go to sleep" sends him to standby; "Jarvis" wakes him. A wake with nothing said: back in standby after 10 s.

## Left to the builder
Exact Pipecat version and how its turn and interruption settings are used; how the helper is frozen; the message format of the bridge; which WebRTC echo canceller; where the dip and recover sit in the pipeline; test design on both sides (Python tests for the helper, Rust tests for the bridge and fallback). Slice 2 settled all of these except the echo canceller.

## Risks
- **Freezing a Python program** with these audio and model libraries for Windows can be fragile. The frozen helper now carries the hearing libraries too, and its archive grew from about 86 MB to about 143 MB (Task 4 ledger note; 143,112,908 bytes for `voice-helper-v2`).
- **Pipecat changes quickly.** The version is pinned, and upgrades are deliberate. The helper now relies on two private parts of Pipecat 1.17.0; if either is missing the helper refuses to start, loudly (`hearing.py:92-98`, `451-452`, `660-661`). See ADR-015's addendum.
- **Echo on speakers** is unsolved until slice 3. With talk-over on (C-1, R32), George cuts his own replies short on loudspeakers, and some cut-off words become paid requests. Never sleeping will make it matter more.
- **Load on the PC.** Whisper, Kokoro and Smart Turn share the CPU with the app. A stall of the helper's event loop longer than 0.3 s used to split a request in two; the setting is now 1.0 s (`hearing.py:71`).
- **Two owners of the mic.** The hand-over between the app's ears and the helper must never leave both listening or neither. The rule is tested over all 32 combinations of its inputs (`hearing.rs`, `never_both_never_neither`); only the live check runs the real app wiring.
- **Other voices cost money.** People talking in the room while he is awake become paid requests. With talk-over, a voice that goes on (the TV) can make a request of each sentence it says.
- **Accuracy of `base.en`.** It mishears more often than `small.en` (C-3); the live check counts mishearings.
- **Licences.** Kokoro's pronunciation data (espeak-ng) is GPL-3.0. Fine for personal use; to be checked, with every helper dependency (now also faster-whisper, CTranslate2 and PyAV with its FFmpeg libraries), before JARVIS is offered to other families.
