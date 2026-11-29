# Voice slice 2: review record

Date: 28 to 29 November 2026. Branch `voice-slice-2`, head `4a3936b`, from `main` = `16b4b16`. Design: `.10x/specs/2026-11-27-voice-upgrade-design.md` (revision 3). Plan: `.10x/plans/2026-11-28-voice-slice-2.md`. Decision: `.10x/adrs/015-pipecat-voice-helper.md` and its addendum of 29 Nov 2026. The ledger of the work, with every ruling, is `.superpowers/sdd/2026-11-28-voice-slice-2/progress.md`, a working folder that is not committed; this record carries every ruling out of it.

## Bottom line
- Once JARVIS is awake, the voice helper now hears the request, knows when Manj has finished, and stops George when he is talked over. The app keeps the wake word and takes back the hearing whenever the helper cannot do it.
- All ten tasks were built and reviewed. The final whole-branch review found 1 Critical and 5 Important issues. Manj decided the Critical one himself (R32: talk-over stays on). The others were fixed, re-reviewed and passed CI.
- On loudspeakers with the default settings George will cut his own replies short, and some of his cut-off words will be sent to Claude as paid requests, until slice 3. One line in `voice.toml` (`mic_open_while_speaking = false`) stops it.
- The helper `voice-helper-v2` is published and pinned. The pull request awaits Manj's merge. No installer has been built, nothing is installed, and the live check is pending.

## Where the branch stands
- 63 commits from `main` (`16b4b16..4a3936b`): the plan, Tasks 1 to 9, the final fix wave and the helper pin.
- `main` was `16b4b16` at the start of the final review (ledger, 29 Nov 16:12) and nothing has been merged into the branch since.
- CI on the fix-wave head `61350bb`: CI run 46263301059, Voice helper run 46263301045, Server run 46263301053, all green. CI on the pin commit `4a3936b`: CI run 46281576437, green (the commit changes no helper file, so the Voice helper workflow did not run for it).
- NOT merged to `main`. NO installer built. NOT installed. The live check on Manj's PC is pending. Each needs his go-ahead.

## How it was reviewed
- Each task was built by one agent and checked by a separate, independent reviewer against the plan.
- A task with findings went through a fix loop and a scoped re-review until it was clean.
- Manj gave the word for each task in turn ("Task 1" at 21:09 on 28 Nov to "Task 10" at 16:12 on 29 Nov).
- After Task 9, one independent whole-branch review ran on `16b4b16..aef9cd6` (46 commits) using the most capable model. It read every changed production file, sampled the tests, read the Pipecat 1.17.0 source where a claim rested on it, and ran six experiments with the helper's own pipeline.
- One fix wave followed, then a scoped re-review. No second fix wave.
- Every push was checked by CI on Windows and Linux. The helper's real-speech-model self-tests run on the Windows runner (`.github/workflows/helper.yml:51`).

## Tasks and outcomes
| Task | What | Commits | What the review caught |
|---|---|---|---|
| Plan | Plan, Manj's choices, pre-flight fixes | `b424ef9` to `e9dca3b`, and `b147349` | Pre-flight found that nobody would listen during a reply (R1, R2). |
| 1 | No silent first piece | `e9dca3b..bcc2b32` | Cause found by experiment: a piece with no sounds (a bullet, a dash) costs 3 s, and three in a row muted the voice. One Important (test timing too tight for a slow runner), fixed in one round; clean. |
| 2 | A short first chunk | `bcc2b32..619228c` | Two Important: the split added an extra "finished speaking" signal, and nothing bounded the pause at the comma. Three fix rounds (R5, then R7 replacing it; R6; R8); clean. First sound 2602 ms with the split against 7120 ms without, on the build machine. |
| 3 | Protocol 2 | `b147349..954a395` | One Important: the microphone field's type (R9). One fix round; clean. |
| 4 | The helper hears | `954a395..14b0da3` | Approved; one Important (a test margin of about 45 ms), fixed in one round; clean. |
| 5 | Talk-over: dip, fade, stop, recover | `14b0da3..4aa159d` | One Important (the self-test could overrun CI's time limit printing nothing) and two gaps (R16, R17). Four fix rounds, two of them for failures seen only on Windows (the coarse timer; the order of Pipecat's tasks). Clean. |
| 6 | Freeze and self-test the listening helper | `4aa159d..652f803` | Approved, no Important. The frozen program loads the hearing libraries on Windows. |
| 7 | Turn numbers and the own-voice guard | `652f803..dccc01e` | One gap and three Important: lines the app speaks itself were not remembered, the matching rule dropped short real requests, and a one-word echo passed (R23, R24). One fix round; the new rule was checked against an independent reference on 20,033 cases with no disagreement. Clean. |
| 8 | The bridge listens; who-listens rule; downloads | `dccc01e..9fbb462` | Approved, no Important, 11 Minor. A fresh second download confirmed the speech-model pins (R26). |
| 9 | Wired into the app | `9fbb462..aef9cd6` | One Important: two rulings (R25 and R29) together let a stale interruption through to a spoken approval. Fixed by R31 in one round; clean. |
| 10 | Final review, fix wave, release, pin | `aef9cd6..61350bb`, `4a3936b` | Final review "With fixes" (below). Fix wave of 16 commits; re-review clean apart from two parked Minor findings. Release by Manj; pin in `4a3936b`. |

CI for each task's last commit: Task 1, CI 46163435483 and Voice helper 46163435471; Task 2, Voice helper 46170951240; Task 3, CI 46173117716 and Voice helper 46173117728; Task 4, Voice helper 46182023030; Task 5, Voice helper 46232719102; Task 6, Voice helper 46235570964; Task 7, CI 46241570180; Task 8, CI 46243396372 and Voice helper 46243396365; Task 9, CI 46247952031. All green.

## The final review
**Verdict: "With fixes"** (`.superpowers/sdd/2026-11-28-voice-slice-2/final-review.md`). It found sound: the order in which "interrupted" and the words after it reach the core; R13 in every mode; privacy (no path for heard or reply text to any log); the who-listens rule; the shared protocol file; the supply chain.

**What it found**
- **C1 (Critical, if the microphone can hear the loudspeakers).** With the defaults, George stops himself about 0.6 s into every reply and the rest of the reply is thrown away. The cut-off fragments are 1 to 3 words, where the own-voice guard is weakest: a fragment misheard by one word passes as a request. Realistic worst case 2 to 4 paid calls per request; it always settles. `mic_open_while_speaking = false` is a complete escape.
- **I1.** A request with a pause lost its last part when that part's transcription took longer than about 0.75 s.
- **I2.** A stall of more than 0.3 s in the helper split live speech in two (confirmed by experiment).
- **I3.** The app ended a helper that said it had no microphone, although the helper could still speak.
- **I4.** Speech that began over George but was confirmed after he fell silent came with no "interrupted", so the guard was not armed and the words could decide an approval.
- **I5.** A bare "stop" said over George does nothing: anything under about 0.55 s is a cough by design.
- **Minor M1 to M15:** no limit on paid calls per minute (M1); a decision word that may not decide became a paid request (M2); a broken Pipecat part left the helper alive but mute or deaf (M3); a deaf helper is not noticed (M4); the speech-model download has no time limit (M5); timers are not held while Manj speaks (M6); the greeting plays over a request begun at once (M7); stale notes in the code (M8); unguarded Pipecat internals (M9); the reply text could print in a debug form (M10); one debug line formatted heard text (M11); the 250 ms tail is not a setting (M12); the old `voice-helper-v1` folder stays (M13); nothing stopped an installer being built with the placeholder hash (M14); R2's cost is wider than recorded (M15).

**What Manj decided (R32).** Asked at about 17:00 on 29 Nov with the accurate consequence of C1 and three options (off by default, on with a fuse, on as it is), he chose "On, as it is now".

**What the fix wave changed** (`aef9cd6..61350bb`, scope R35): I1 (`809ce29`: the turn waits up to 4 s for a late last transcript, and a sound with no words ends the wait at once); I2 (`38e2e1e`: 1.0 s); I3 (`91e4d7d`, `8c1a4ec`: a missing microphone before "ready" is not fatal); I4 (`0d28227`, R33); M2 (`c1a19e0`); M3 (`4ce069d`); M8 (`43f9633`); M9's two checks (`0e13415`); M10 (`77778fb`); M11 (`c1a19e0`); M14 (`7d593ba`); and the small deferred items: a test that proved nothing (`529dae2`), a test that could not fail (`9bb079c`), the freeze job's 45 minutes (`61350bb`), the check disarmed on the timeout to standby (`b4ac371`), and stale notes (`43f9633`). One style commit (`ac8a01a`).

**The re-review** (`final-fix-rereview.md`): all twelve items addressed, no new Critical or Important breakage. Two Minor findings, both parked for slice 3 (R37, R38). It asked the controller to accept two further changed test expectations explicitly (R36).

## Manj's decisions
- 28 Nov, 19:40: C-1 talk-over on by default, speakers included; C-2 both programs keep the microphone open; C-3 faster-whisper `base.en`.
- 29 Nov, 13:56: "Task 8", with no word on R22, so R22 stands as ruled.
- 29 Nov, 14:23: "Task9", with no objection to the speech-model change announced in the Task 8 report (R27).
- 29 Nov, about 17:00: R32, talk-over stays on by default with no fuse.
- 29 Nov, 15:45 UTC: published pre-release `voice-helper-v2`.

## Rulings made during the build
Made by the controller unless marked. "Cost if wrong" is as the ledger gave it. Marks: **[plan]** changed the plan; **[design]** changed the approved design (revision 2); **[not yet approved]** not yet explicitly approved by Manj.

### R1. Who listens during a reply **[plan]** **[design]**
Decided: the who-listens rule takes two more inputs, "replying" and "talk-over". With a listening helper, the helper listens when a request is wanted, or during a reply when talk-over is on. The app's ears never listen during a reply. Why: the plan as written switched the helper off for most of a reply, so talk-over could never happen. Cost if wrong: one function's truth table.

### R2. Words heard while thinking **[plan]**
Decided: with talk-over on, words heard while JARVIS is still thinking abandon that reply and become the request (own-voice check first). With it off, they are ignored as before. Why: speech before George's first sound comes with no "interrupted". Cost if wrong: a stray noise heard as words in the thinking gap cancels a reply. The final review added (M15) that a hesitant speaker's own continuation does the same, costing two paid calls.

### R3. Kokoro's phonemes never logged
Decided: the helper removes `LOG_LEVEL` from its own environment at start and caps Kokoro's logger. This is the helper half of slice 1's final-review I1. Why: promised for this helper build. Cost if wrong: none.

### R4. No sentence splitting in the helper **[plan]**
Decided: the helper adds no sentence splitting. The app already sends one sentence per `say`. Why: the plan said Pipecat speaks sentence by sentence; it does not (one piece is one Kokoro call), but the app does it. Cost if wrong: a many-sentence `say` from some other path waits for the whole text (none known).

### R5. Hold back "finished speaking" inside a split sentence (replaced by R7)
Decided: between the two parts of one split sentence the helper would hold back its "finished speaking" signal, and never lose the last one. Why: the split must not add a false "finished" and "started" pair. Cost if wrong: none for the app then. **Replaced by R7.**

### R6. When the first sentence is split **[plan]**
Decided: a split is made only if the rest has at least 2 words and at most 4 times the words of the first part, so that playing the first part covers making the rest. Otherwise the sentence stays whole, as in build 24. Why: nothing bounded the pause at the comma. On Manj's PC (about 3 times faster than real time) a pause of about a fifth of the first part's length remains. Cost if wrong: some long sentences with an early comma keep the old delay.

### R7. A split is reported like two sentences (replaces R5)
Decided: the hold-back of R5 is removed. Inside a split sentence the helper reports "finished" then "started", exactly as it already does between two sentences. Why: the hold-back needed timers, merged turns and swallowed signals in edge cases, and a "speaking" signal stuck on is the worst failure; the reported pause is the truth and R6 keeps it short. Cost if wrong: during a pause at the comma the app's ears are not held off, as in a pause between sentences.

### R8. A slow-runner test flaw treated as Important
Decided: a re-reviewer's Minor (the real-voice test ends early if the second part is over 1 s late) is fixed at once. Why: it runs on the release path, and the Windows runner is slower. Cost if wrong: one small test-only round.

### R9. The microphone is chosen by device number
Decided: `input_device` is a device number or empty, the same kind as `output_device`. Why: PyAudio names devices by number; one rule for both. It corrects the controller's own instruction. Cost if wrong: one field's type; nothing sends a value yet.

### R10. Heard text hidden in debug output
Decided: the `heard` message gets a debug form that hides its text. Why: heard text must never be logged, and Task 8 passes it near logging code. Cost if wrong: none.

### R11. Part of Task 6 moved into Task 4 **[plan]**
Decided: the helper build caches the four speech-model files, prints their SHA-256, and runs the listening self-test from source, already in Task 4. Why: otherwise the whole listening chain would be built with no run against the real model until Task 6 (the build machine cannot reach huggingface.co). Cost if wrong: Task 6 has less left to do.

### R12. The app ignores "user speaking"
Decided: the helper's "user speaking" signal is turn-level (on at the start of a turn, off at its end), and the app ignores it in this slice. Why: the plan says the app ignores it. Cost if wrong: a future screen cue driven by it would lag by up to 3 s (5 s for a wordless noise). The final review would reopen this for the timers (M6, M7).

### R13. Late sentences of a talked-over reply are dropped by the helper
Decided: after the helper sends "interrupted" for a turn, it drops every later `say` of that turn. Why: sentences already on their way would otherwise be spoken over the person. It is safe because the app always answers an interruption with "stop", which moves the turn on. Cost if wrong: an app that never sent "stop" after "interrupted" would leave George silent for the rest of that turn.

### R14. "Still speaking" judged on what the detector hears now **[plan]**
Decided: whether the speech is "still going" 300 ms later is judged on what the speech detector hears at that moment. If it is in a short silence, the decision waits for its verdict. Why: otherwise any sound longer than about 350 ms (an "mm-hm") would stop George. Cost if wrong: a real interruption that pauses exactly at the deadline stops him up to 0.2 s later.

### R15. The dip never carries into the next reply
Decided: with `resume_if_false_alarm = false` the dip lasts for the rest of what George is saying, and his volume is back to full before his next sound after any stop or natural end. Why: the plan left it open. Cost if wrong: not stated in the ledger.

### R16. The self-test covers talk-over off as well as on **[plan]**
Decided: the listening self-test runs its plain case with talk-over off and its talk-over case with it on. Why: `mic_open_while_speaking = false` is Manj's one-line escape on loudspeakers and must stay covered by the real-model check in CI. Cost: the speech model is loaded twice in the self-test (a few seconds).

### R17. "Interrupted" may follow "finished speaking"
Decided: when the decision falls in the 250 ms tail after George's sound, "interrupted" comes after "speaking off", with no further "speaking off". The app must accept either order. Why: the tail counts as George speaking. Cost if wrong: none in the helper; an app that waited for "speaking off" after "interrupted" would hang, so the app must not.

### R18. One more small fix round on the same implementer
Decided: two Minor findings in Task 5's round 3 got a further round, on the same implementer. Why: one was a latent Windows flake of the kind that had already failed CI twice; the other was a regression the fix itself brought in (a stale piece of sound could play at full volume). Cost if wrong: one extra round.

### R19. The own-voice guard covers everything George says **[plan]**
Decided: the core remembers the text of everything George says since the last accepted request or wake (up to 600 words). An "interrupted" in any mode stops him and arms a check on the next thing heard, which is dropped if it is his own words. Typed text is never checked. In the listening or follow-up window, an interruption also restarts that window's timer. Why: the plan checked only after an interruption while thinking, so the greeting, "Sorry, I didn't catch that" and the follow-up window were open: his own words would have gone to Claude as a paid request and looped. Cost if wrong: a real request repeating most of George's recent words, straight after an interruption, is dropped once. **Changed by R21(b); its matching rule amended by R23.**

### R20. Late results of a talked-over turn
Decided: actions and their results carry the turn they belong to. For a turn no longer current, screen updates still apply (the action did happen), but its speech, follow-up actions and failure message are dropped. Why: Review Focus 3 says nothing of the old turn is spoken or acted on. Cost if wrong: an action's spoken confirmation is lost when its turn was talked over.

### R21. George's echo while thinking; being talked over ends the reply everywhere **[plan]**
Decided: (a) with talk-over on, words heard while thinking that are George's own are dropped and his reply goes on (no "interrupted" came, so he was not stopped). (b) **Changes R19:** "interrupted" retires the current turn in every mode, not only while thinking: once he has been talked over, nothing more of that reply is spoken. Screen updates of late results still apply. Why: a slow action's announcement would otherwise be spoken over the person's new words. Cost if wrong: on loudspeakers, where his own echo interrupts him, an action's spoken confirmation is lost with the rest of the reply.

### R22. PC and Board actions of a talked-over reply still happen **[plan]** **[design]** **[not yet approved]**
Decided: in this slice, `pc.*` and `board.*` actions and approval cards from a talked-over reply are not stopped. They travel from the server to the PC by a path that never passes the part of the app that drops a talked-over reply. Review Focus 3 is met for what that part controls (speech, `module.*` and `screen.*` actions). Why: the plan's "Not in this slice" already says the server finishes an interrupted reply; risky PC actions still need an approval. Cost if wrong: an ordinary PC or Board action from a reply he talked over still happens; stopping it needs a PC-side refusal or the server-side cancel. Put to Manj in the Task 7 report; he gave no word on it.

### R23. What counts as George's echo **[plan]**
Decided, amending the plan's rule: (a) two or more heard words are George's own when they match, in order, at least 70% of a short run of consecutive words of what he said (a run no longer than the heard words plus 2). (b) A single heard word is his own when he said that word at all. Why: the plan's rule (scattered matches over 600 words) judged short real follow-ups to be his voice, and let a one-word echo through. Both were defects in the plan's own text, written by the controller. Cost if wrong: straight after talking over George, a request that repeats a run of his words nearly word for word, or a single word he said, is dropped once and must be repeated. Known trade-offs: a one-word answer his reply happened to contain is dropped; a two- or three-word echo with one word misheard passes (the final review's C1).

### R24. Lines the app speaks itself are remembered
Decided: a new event passes to the core every line the app speaks without it (announcements, approval lines), so the guard knows them. Why: the review found an announcement cut off by its own echo would become a request. Cost: not stated in the ledger.

### R25. A stale "interrupted" is dropped by the bridge (amended by R31)
Decided: an "interrupted" for a turn that is not the bridge's current one is not passed to the core. Why: the app has already stopped that turn and may be on a newer reply; passing it on would retire the wrong reply. Cost if wrong: none seen. **Amended by R31.**

### R26. The speech-model pins **[plan]**
Decided: the four pins are the SHA-256 values CI recorded in Task 4 (run 46180601617). Task 8 adds the check step and renews the cache key once, so the check runs against a fresh second download on a different day. Why: an independent confirmation. Cost if wrong: one red CI run. Result: all four matched (Voice helper run 46243396365).

### R27. A missing speech model does not cost the voice **[plan]** **[not yet approved]**
Decided, changing the plan's "a failure at any step returns an error": the helper and the Kokoro files are still required, but if only the speech-model files cannot be fetched or checked, the install succeeds without them. The helper speaks, says it does not listen, and the app's ears hear as in build 24. The download is tried again at the next start or "Try again". Why: losing George's new voice because a different model failed to download serves nobody. Cost if wrong: the PC runs with the helper speaking and the old ears hearing (slice 1's behaviour) until the model arrives. Manj raised no objection when it was announced (29 Nov, 14:23) but has not said yes to it.

### R28. The hearing router lives in `jarvis-helper` **[plan]**
Decided: the who-listens state and the routing of heard text sit in a small `HearingRouter` in `jarvis-helper`, which the app only calls. Why: the app crate compiles only in CI and cannot cheaply host the planned test; this is the plan's own fallback. Cost if wrong: one more type.

### R29. No spoken approval straight after an interruption **[design]**
Decided: text heard by the helper may decide an approval only if it did not follow an "interrupted". The first thing heard after an interruption goes to the core as an ordinary utterance, where the own-voice check applies. Text from the app's ears is treated as before (they never hear George). Why: it may be George's own "approve". Cost if wrong: a real "approve" said while talking over George must be repeated once he is quiet, or tapped. **Amended by R31.** (The fix wave's M2 then drops such a decision word instead of sending it to Claude.)

### R30. The app tells the core when talk-over applies
Decided: a new event tells the core whether talk-over applies: on only while a helper that listens is the voice and `mic_open_while_speaking` is true, and off as soon as that stops. Why: the core can only receive events. Cost if wrong: none seen.

### R31. Every interruption holds back the next approval (amends R25 and R29)
Decided: the bridge reports every "interrupted" to the app, marked current or stale. Any interruption from the current helper holds back the next heard line from deciding an approval. Only a current one reaches the core. Also: when the app stops George while the helper says he is speaking, the next heard line is held back the same way (the helper then sends no "interrupted"). Why: R25 and R29 together let a stale interruption pass, so George's echo could decide an approval. Cost if wrong: after typing a request or saying "stop" while George is mid-sentence, the next spoken "approve" must be repeated or tapped.

### R32. Talk-over stays on (Manj's decision)
Decided by Manj: talk-over stays on by default with no fuse. C-1 is reaffirmed, with the consequence told to him: on loudspeakers no reply is heard to the end, and cut-off words are sometimes sent to Claude as paid requests, until `mic_open_while_speaking = false` is set or slice 3 brings echo cancellation. Live-check item 8 is rewritten to measure it.

### R33. Speech begun over George always reports "interrupted" **[plan]**
Decided, amending Task 5's rule: when the speech that is confirmed began while George was speaking (or in his tail), the helper always sends "interrupted", even if nothing is left to stop. Why: the core then arms the own-voice check, and the first heard line cannot decide an approval (the final review's I4). Cost if wrong: on headphones, an answer begun before George's last word ends ("yes") is checked against his words and dropped once if he said them.

### R34. A bare "stop" over George does nothing **[design]**
Decided: no change in this slice. A bare "stop" under about 0.55 s is a cough under the settings Manj chose (250 ms to detect speech plus 300 ms to confirm it). The phrase that works is "Jarvis, stop" or a longer one. Both are tested in the live check. Acting on a transcribed stop word is a slice 3 design question. Cost: the most natural word does not stop him.

### R35. The fix wave's scope
Decided: fix I1, I2, I3, I4 and the cheap items M2, M3, M8, M9 (two build-time checks), M10, M11, M14, plus six small deferred items. Leave for slice 3: M1 call-rate limit, M4 heartbeat, M5 download time limit, M6 and M7 (timers and the greeting), M12 tail as a setting, M13 old folder, M15. Why: each left item is new design or already planned for slice 3. Cost: listed as known limits below.

### R36. Two more test expectations changed under R33
Decided: two further test expectations changed from "no interrupted" to "interrupted for turn 6" are accepted. Why: they follow from R33's "always"; the bridge reports such an interruption as stale, because the app's own stop has already moved the turn on. Cost if wrong: re-review Minor 2 (R38).

### R37. A cough in a pause may split a request (parked for slice 3)
Decided: re-review Minor 1 is parked. In Smart Turn mode (the default), a wordless noise during a pause now ends the turn as soon as its empty transcription finishes, instead of 1.0 s later. Fix later: delay that signal to the end of the speech plus 1.0 s. Why parked: it needs a pause, a noise that the speech detector passes and Whisper rejects, a "complete" verdict, and the person going on within about 1 s. Cost if wrong: such a request is split in two (two paid calls, the second half answered alone).

### R38. A newer turn can be cut once (parked for slice 3)
Decided: re-review Minor 2 is parked. "Interrupted" carries the helper's latest turn; if the app's stop and a new `say` both land inside the roughly 360 ms decision window, the new turn's speech is cut and retired. Fix later: report the turn as it was when the decision started. Why parked: very unlikely. Cost if wrong: one fresh line (for example a wake greeting) is cut once.

## Corrections
Places where the ledger records that an earlier statement or plan step was wrong, and what replaced it.
- **The plan's who-listens rule** would have switched the helper off for most of a reply, and an utterance while thinking was ignored (pre-flight). Corrected by R1 and R2 before Task 1; the plan was updated (`e9dca3b`).
- **The plan's Task 2 rule** was tightened in wording before the build ("no mark meets both conditions"), then changed by R6.
- **The plan's Task 4** would have let the helper's conversation record grow by one message per turn for ever; the implementer was told to clear it after each `heard` (pre-flight).
- **"Pipecat already speaks sentence by sentence"** (plan, Task 2) was wrong about who does it: the app does (R4).
- **An implementer's claim** that a piece taking more than 3 s to start is lost was shown wrong by experiment: no words are lost; it gives a false "unspoken piece" warning. Live-check item 3 carries the caveat.
- **R5 was the controller's own ruling and was reversed** by R7.
- **The controller's Task 3 instruction** said the speaker and microphone fields were strings; they are device numbers (R9).
- **The plan's Task 6 Step 3** gave the frozen listening self-test a 120 s limit; it is 360 s (Task 5 fix round 1; `.github/workflows/helper.yml:167`, `186`).
- **The plan's Task 7 text** ("in any other mode it only pushes StopSpeaking"; the own-voice check only after an interruption while thinking) left George's own words open to becoming a paid request in the follow-up window (found in Task 5 preparation; R19, then R21).
- **The plan's own-voice rule** (`is_own_voice`, written by the controller) dropped short real requests and passed one-word echoes (R23).
- **The Task 7 carry-over note** said the app logged the helper's standard output at info. It logs the helper's error output (stderr), which never carries heard text; no change was needed (Task 8 pre-flight).
- **The plan's Task 8** said any failed download fails the install; R27 changed it for the speech model.
- **R25 and R29** were each sound alone but together let a stale interruption reach a spoken approval; fixed by R31.
- **Task 5's rule** "confirmed after he has gone quiet: no interrupted" was shown by the final review to deliver George's own last words as a trusted request (I4); amended by R33.
- **The count of corrected test expectations for R33:** the ruling named one corrected test; the fix wave changed three (R36 accepts the other two).
- **The acceptance of C-1** was recorded as "George may stop himself" (deferred item, Task 5). The final review showed it means he stops himself in every reply on loudspeakers, so Manj was asked again (R32), and live-check item 8 could not be run as written; it is rewritten.
- **The 0.3 s audio-idle value** chosen in Task 4 was never a ruling; the final review showed it split live speech (I2), and it is now 1.0 s.
- **Live-check item 5** said a spoken "yes" decides an approval; the decision words are "approve" and "deny" (`crates/jarvis-node/src/approval.rs:139-140`). Corrected in the amended list.

## Known limits carried to slice 3
Each with its cost to Manj.

**Loudspeakers and echo**
- George cuts his own replies short about 0.6 s in, with talk-over on (C1, R32): no reply is heard to the end on loudspeakers.
- Some of his cut-off words pass the guard and become paid requests (C1, R23): realistic worst case 2 to 4 calls per request.
- In a narrow window (the app's own stop, or a new request, landing in the ~0.6 s while the helper decides), his echo can reach the core unchecked: one paid request; loudspeakers only (Task 9 residual).
- A newer turn's line can be cut once (R38).
- No limit on paid calls per minute (M1): a TV voice can become a request per sentence.
- The greeting plays over a request begun at once, and on loudspeakers its echo mixes into that request (M7).
- The tail is 250 ms (build 24 used 300 ms) and is not a setting (M12): a laggy output leaks the end of each sentence even with talk-over off.
- R2's wider cost (M15): a hesitant speaker's own continuation in the thinking gap cancels his request; two paid calls.
- R23 trade-offs: a one-word answer his reply contained is dropped once; a short request quoting his phrase is dropped once.

**Stopping and talk-over**
- A bare "stop" over George does nothing (R34): he must say "Jarvis, stop".
- PC and Board actions and approval cards of a talked-over reply still happen; the server finishes the reply (R22).
- A cough in a pause can split a request in two (R37): two paid calls.
- Smart Turn keeps a cough's sound after a false alarm until the next turn: quality only (Task 5).
- In a rare lag of over 2 s inside the helper, a cough's words could join the next turn (Task 5): judged implausible.

**Timers and turns**
- Speech still going, or just finished but not yet delivered, when the 10 s or 30 s window ends is lost (Task 9; final review trace g). Build 24 delivered the second case.
- The timers are not held while Manj is speaking; the app ignores "user speaking" (M6, R12): a long request near the end of a window can be cut.
- A request still being spoken 10 s after an interruption is lost (final review trace c).
- The follow-up window is counted from the end of the reply text, not from when George stops speaking (design, slice 3).
- A turn over `max_turn_s` (30 s) hushes the microphone for up to 5 s: words said then are lost (Task 4).
- The first syllable can be lost within about 1 s of listening resuming after a listen-off in mid-turn (Task 4).

**The helper, downloads and start-up**
- A helper that is alive but deaf (microphone unplugged mid-session) is not noticed (M4): requests go unheard until it is restarted.
- The speech-model download has no time limit (M5), and on first start there is neither the new voice nor the wake word until both downloads finish (final review trace f).
- No built-in George during the first download (plan, "Not in this slice"): captions only.
- The old `voice-helper-v1` folder is never removed (M13): it stays on the disk.
- The helper ends with the app only because its input closes; a Windows Job Object would guarantee it (plan, "Not in this slice").
- If the microphone fails between the helper's check and the start of its pipeline, the helper exits and cannot speak either (Task 4); rare.
- A PC suspend during speech can trip Pipecat's 10 s write limit and restart the helper; a second time in a session means built-in George for the rest of it (re-review).
- Pieces like "①" or Arabic-Indic digits pass the "speakable" test but make no sound: a 3 s wait, no mute (Task 1).
- The app's sentence splitter ends a sentence at "Dr." (Task 2): heard as an odd pause. Three-letter abbreviations stop a valid short first chunk.
- A false "unspoken piece" warning appears for a piece of about 30 words that takes over 3 s to start; it is still spoken (Task 2).

**Code and tests** (no direct cost to Manj): the Bridge drops Pipecat frames by a deny-list, so a new frame type in a later Pipecat would pass (M9); the helper's error output is logged at info unfiltered, relying on the helper never printing text (Task 9); the app's real wiring is tested only by a re-implementation and the live check (Task 9); and the smaller test-hygiene, style and duplication items the final review marked "leave".

**Not judged by the final review:** how accurate `base.en` is on Manj's voice; whether Smart Turn's wait of about 3 s feels slow; loading the model from a folder whose path has non-English characters; the licences of faster-whisper, CTranslate2 and PyAV for a product offered to other families.

## Evidence
- **CI at the fix-wave head `61350bb`:** CI run 46263301059, Voice helper run 46263301045 (tests on Ubuntu and Windows; speech-model pins checked; listening self-tests from source and frozen, plain and talk-over; frozen smoke test), Server run 46263301053. All green.
- **Tag build:** Voice helper run 46280234566 on the tag `voice-helper-v2` (`61350bb`), green: tests on both systems, the freeze job with the real-model self-tests from source and frozen, the smoke test, and the release job, which uploaded the asset.
- **Real speech-model self-tests on the Windows runner**, as the ledger records them:
  - Task 4, run 46180601617: `heard=yes heard_ms=843 words=6 words_ok=yes`; run 46182023030: `heard_ms=1000 words_ok=yes`.
  - Task 5, run 46217965692: plain `heard_ms=827`; talk-over `interrupted=yes interruptions=1 dip_ms=437 fade_ms=734 interrupted_ms=797 stop_ms=837 heard_ms=812 words_ok=yes`.
  - Task 5, run 46229063334: plain `heard_ms=1140`; talk-over `dip_ms=437 fade_ms=734 interrupted_ms=796 stop_ms=836 heard_ms=1125 words_ok=yes`.
  - Task 5, run 46232719102: plain `heard_ms=827`; talk-over `dip_ms=437 fade_ms=733 interrupted_ms=796 stop_ms=821 heard_ms=764 words_ok=yes`.
  - Task 6, run 46235570964, the frozen program: plain `heard=yes heard_ms=1125 words_ok=yes`; talk-over `interrupted=yes interruptions=1 dip_ms=452 fade_ms=750 interrupted_ms=812 stop_ms=851 heard_ms=1032 words_ok=yes`. From source in the same run: plain `heard_ms=812`, talk-over `stop_ms=804`.
  - Task 8, run 46243396365, and the fix wave, run 46263301045: frozen and from-source listening self-tests pass.
- **The helper release:** pre-release `voice-helper-v2`, published by Manj on 29 Nov 2026, tag on `61350bb`. Asset `jarvis-voice-helper-win-x64.tar.bz2`, 143,112,908 bytes, SHA-256 `cf7bcdc6b6418ae72c4c455566d2dabc7d3c341f1efdaee95061686f86548550`, pinned in `4a3936b` (`crates/jarvis-helper/src/install.rs:15`). Three sources agree: GitHub's asset digest, the build's Pack step line, and a hash of the downloaded file.
- **End to end on the build machine:** the real `install::ensure` accepted and unpacked the published archive with the real pins. The speech-model files could not be fetched there (the machine cannot reach huggingface.co), so that part took R27's path.
- **Speech-model pins** (`install.rs:47-71`): `config.json` `f3bc3821e9fc76a27bae538e11ae5b677dcdd352b4600429ce7951d398569aeb`; `model.bin` `2a166925539a16005f14ff328359f9b9adb9dc4fb631bb3b227526862e93e2ef`; `tokenizer.json` `929c5252409436dce1b38a75d1abbcb5e132d170d8e324e4e04ed915fa2d22df`; `vocabulary.txt` `ff77588746d3a2595d32ab5b69ffd7b95ce2441ac57533cb66fc3eb575a115cf`.

## Still to do
1. Open the pull request from `voice-slice-2` to `main`.
2. Manj's review and merge. If `main` has moved, merge it into the branch first.
3. The installer build on `main` after the merge (it refuses an all-zero helper hash; the hash is pinned).
4. With Manj's go-ahead, install it on his PC.
5. The live check: the fifteen items in the plan's Task 10, Step 6, amended on 29 Nov 2026, fictional phrases only.
