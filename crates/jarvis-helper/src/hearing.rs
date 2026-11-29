//! Who listens: the app's own ears or the voice helper. A pure rule, so the one invariant that
//! matters (never both, never neither) can be checked over every input, and [`HearingRouter`],
//! the state around it that the app keeps and only calls.

use jarvis_core::coordinator::Mode;

/// What should be listening right now.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Hearing {
    /// The app's ears listen for a command.
    pub ears_command: bool,
    /// The app's ears listen for the wake word.
    pub ears_wake: bool,
    /// The helper's microphone is open (it listens for a command, or for a user talking over
    /// a reply).
    pub helper: bool,
}

/// Decide who listens.
///
/// - `want_command`: a command is wanted (the modes `Listening` and `FollowUp`).
/// - `want_wake`: the wake word is wanted.
/// - `replying`: a reply is being worked out or spoken (the mode `Thinking`).
/// - `talk_over`: the helper may be talked over (`mic_open_while_speaking`).
/// - `helper_listens`: the helper said in `ready` that it opened a microphone.
///
/// `want_command` and `replying` never hold together: they come from different modes.
pub fn route(
    want_command: bool,
    want_wake: bool,
    replying: bool,
    talk_over: bool,
    helper_listens: bool,
) -> Hearing {
    if helper_listens {
        Hearing {
            ears_command: false,
            ears_wake: want_wake,
            helper: want_command || (replying && talk_over),
        }
    } else {
        // Build 24: the app's ears do everything, and never listen during a reply.
        Hearing {
            ears_command: want_command,
            ears_wake: want_wake,
            helper: false,
        }
    }
}

/// What the app must do after a change of the router's inputs. Each `Some` is a value that
/// changed and must be applied; `None` means leave it as it is.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct Update {
    /// The app's ears listen for a command (`Ears::set_listening`).
    pub ears_command: Option<bool>,
    /// The app's ears listen for the wake word (`Ears::set_wake`).
    pub ears_wake: Option<bool>,
    /// The app's microphone is open (`Mic::set_active`).
    pub mic: Option<bool>,
    /// `listen on` / `listen off` for the current helper (`HelperVoice::listen`).
    pub helper_listen: Option<bool>,
    /// Talk-over in the coordinator (`Event::TalkOver`).
    pub talk_over: Option<bool>,
}

/// What the ears were last told (the ears exist only once their models are ready).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct Ears {
    /// The "Hey Jarvis" spotter is loaded.
    wake_word: bool,
    command: bool,
    wake: bool,
    mic: bool,
}

/// The helper that is the voice now.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct Helper {
    generation: u64,
    /// Its `ready` said `listens: true`.
    listens: bool,
    /// What its microphone gate was last told; false for a helper that has just started.
    gate: bool,
}

/// Who hears, kept in one place: the app calls it on every change of JARVIS's mode, of the
/// ears and of the helper, and applies the [`Update`] it returns. Synchronous and without I/O.
///
/// Inputs: the coordinator's mode ([`HearingRouter::set_mode`]), whether talk-over is configured
/// (`mic_open_while_speaking`, at [`HearingRouter::new`]), the ears ([`HearingRouter::ears_ready`])
/// and the helper that is the current voice ([`HearingRouter::helper_ready`] /
/// [`HearingRouter::helper_gone`], by generation). Every change re-runs [`route`].
///
/// It also routes the current helper's `interrupted` and `heard` ([`HearingRouter::interrupted`],
/// [`HearingRouter::heard`]): a helper that is not the current one never gets through, and the
/// first `heard` after an `interrupted` (current or stale) or after George was stopped while
/// speaking ([`HearingRouter::stopped_while_speaking`]) may not decide a spoken approval (R29,
/// R31).
#[derive(Debug, Clone)]
pub struct HearingRouter {
    mode: Mode,
    talk_over: bool,
    ears: Option<Ears>,
    helper: Option<Helper>,
    /// What the coordinator was last told about talk-over; it starts off.
    core_talk_over: bool,
    /// The current helper reported `interrupted` (current or stale), or George was stopped
    /// while it reported him speaking, and no `heard` has gone to the coordinator since.
    after_interruption: bool,
}

impl HearingRouter {
    /// JARVIS starts idle, with no ears and no helper yet. `talk_over` is
    /// `mic_open_while_speaking`.
    pub fn new(talk_over: bool) -> Self {
        Self {
            mode: Mode::Idle,
            talk_over,
            ears: None,
            helper: None,
            core_talk_over: false,
            after_interruption: false,
        }
    }

    /// What should listen now.
    pub fn hearing(&self) -> Hearing {
        let m = self.mode;
        route(
            matches!(m, Mode::Listening | Mode::FollowUp),
            self.ears.is_some_and(|e| e.wake_word) && m == Mode::Idle,
            m == Mode::Thinking,
            self.talk_over,
            self.helper.is_some_and(|h| h.listens),
        )
    }

    /// Whether the coordinator's talk-over should be on: a helper that listens is the voice and
    /// talk-over is configured.
    pub fn talk_over(&self) -> bool {
        self.talk_over && self.helper.is_some_and(|h| h.listens)
    }

    /// The generation of the helper that is the voice now, if any.
    pub fn helper(&self) -> Option<u64> {
        self.helper.map(|h| h.generation)
    }

    /// JARVIS's mode changed (the coordinator's `Status`).
    pub fn set_mode(&mut self, mode: Mode) -> Update {
        self.mode = mode;
        self.update()
    }

    /// Whether talk-over is configured changed (`mic_open_while_speaking`, read from
    /// `voice.toml` when the voice starts).
    pub fn set_talk_over(&mut self, configured: bool) -> Update {
        self.talk_over = configured;
        self.update()
    }

    /// The app's ears are ready (with or without the wake word). New ears are told everything.
    pub fn ears_ready(&mut self, wake_word: bool) -> Update {
        self.ears = Some(Ears {
            wake_word,
            command: false,
            wake: false,
            mic: false,
        });
        let mut u = self.update();
        if let Some(e) = self.ears {
            u.ears_command = Some(e.command);
            u.ears_wake = Some(e.wake);
            u.mic = Some(e.mic);
        }
        u
    }

    /// The helper of `generation` is the voice now (it said `ready`; `listens` is what that
    /// said). It replaces any earlier helper. A new helper's microphone gate is off, so it is
    /// told `listen on` here if JARVIS wants it to listen.
    pub fn helper_ready(&mut self, generation: u64, listens: bool) -> Update {
        self.helper = Some(Helper {
            generation,
            listens,
            gate: false,
        });
        self.after_interruption = false;
        self.update()
    }

    /// The helper of `generation` is no longer the voice (its pipe closed, or it was stopped
    /// for a restart, a fallback or the app's exit). Nothing happens if another helper is the
    /// voice now.
    pub fn helper_gone(&mut self, generation: u64) -> Update {
        if self.helper() != Some(generation) {
            return Update::default();
        }
        self.helper = None;
        self.after_interruption = false;
        self.update()
    }

    /// The helper of `generation` reported `interrupted`; `current` is the bridge's verdict on
    /// its turn (R25). Any interruption from the current helper, current or stale, holds back
    /// the next `heard` from deciding an approval (R31). True: pass it on to the coordinator
    /// (`Event::Interrupted`), which happens only for a current one from the current helper; a
    /// stale one must not retire a newer reply.
    pub fn interrupted(&mut self, generation: u64, current: bool) -> bool {
        if self.helper() != Some(generation) {
            return false;
        }
        self.after_interruption = true;
        current
    }

    /// The app is stopping George while the helper of `generation` reports him speaking (read
    /// before the stop). The helper then sends no `interrupted`, and the `heard` that follows
    /// may still be his echo: it may not decide an approval (R31). Nothing happens unless that
    /// helper is the current one and listens.
    pub fn stopped_while_speaking(&mut self, generation: u64) {
        if self
            .helper
            .is_some_and(|h| h.generation == generation && h.listens)
        {
            self.after_interruption = true;
        }
    }

    /// The helper of `generation` heard something. `None`: drop it (that helper is not the
    /// current one, or it is not meant to be listening now). `Some(may_decide)`: pass it on;
    /// `may_decide` is false for the first `heard` after an `interrupted` (current or stale) or
    /// a stop while he spoke (it may be George's own word), and that `heard` clears the flag.
    pub fn heard(&mut self, generation: u64) -> Option<bool> {
        if self.helper() != Some(generation) || !self.hearing().helper {
            return None;
        }
        Some(!std::mem::take(&mut self.after_interruption))
    }

    fn update(&mut self) -> Update {
        let h = self.hearing();
        self.update_with(h)
    }

    /// Record `h` as applied and return what changed.
    fn update_with(&mut self, h: Hearing) -> Update {
        let mut u = Update::default();
        if let Some(e) = self.ears.as_mut() {
            u.ears_command = changed(&mut e.command, h.ears_command);
            u.ears_wake = changed(&mut e.wake, h.ears_wake);
            u.mic = changed(&mut e.mic, mic(h));
        }
        if let Some(helper) = self.helper.as_mut() {
            u.helper_listen = changed(&mut helper.gate, h.helper);
        }
        let talk_over = self.talk_over();
        u.talk_over = changed(&mut self.core_talk_over, talk_over);
        u
    }
}

/// The app's microphone is open whenever anything listens: both programs keep a microphone
/// open, only one of them listens for a command.
fn mic(h: Hearing) -> bool {
    h.ears_command || h.ears_wake || h.helper
}

/// Store `new` in `old`; `Some(new)` if it differed.
fn changed(old: &mut bool, new: bool) -> Option<bool> {
    if *old == new {
        None
    } else {
        *old = new;
        Some(new)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// All 32 combinations of the five inputs. The modes `Listening`/`FollowUp` (command) and
    /// `Thinking` (replying) never hold together, so the two rules about a reply are checked on
    /// the rows where no command is wanted; the other rules are checked on every row.
    #[test]
    fn never_both_never_neither() {
        let mut rows = 0;
        for bits in 0u8..32 {
            let want_command = bits & 1 != 0;
            let want_wake = bits & 2 != 0;
            let replying = bits & 4 != 0;
            let talk_over = bits & 8 != 0;
            let helper_listens = bits & 16 != 0;
            let h = route(want_command, want_wake, replying, talk_over, helper_listens);
            let row = format!(
                "command={want_command} wake={want_wake} replying={replying} \
                 talk_over={talk_over} helper_listens={helper_listens} -> {h:?}"
            );
            rows += 1;
            assert!(!(h.ears_command && h.helper), "both: {row}");
            if want_command {
                assert!(h.ears_command ^ h.helper, "not exactly one: {row}");
            }
            assert_eq!(h.ears_wake, want_wake, "the wake word is the app's: {row}");
            if replying && !want_command {
                assert!(!h.ears_command, "app ears during a reply: {row}");
                assert_eq!(
                    h.helper,
                    talk_over && helper_listens,
                    "helper during a reply only with talk-over and a listening helper: {row}"
                );
            }
            if h.helper {
                assert!(
                    helper_listens,
                    "a helper that cannot listen is routed to: {row}"
                );
            }
            if !helper_listens {
                let build_24 = Hearing {
                    ears_command: want_command,
                    ears_wake: want_wake,
                    helper: false,
                };
                assert_eq!(h, build_24, "{row}");
            }
        }
        assert_eq!(rows, 32);
    }

    const MODES: [Mode; 5] = [
        Mode::Idle,
        Mode::Listening,
        Mode::Thinking,
        Mode::FollowUp,
        Mode::MicOff,
    ];

    fn ears_only(wake_word: bool) -> HearingRouter {
        let mut r = HearingRouter::new(true);
        r.ears_ready(wake_word);
        r
    }

    #[test]
    fn new_ears_are_told_everything() {
        let mut r = HearingRouter::new(true);
        assert_eq!(
            r.ears_ready(true),
            Update {
                ears_command: Some(false),
                ears_wake: Some(true),
                mic: Some(true),
                helper_listen: None,
                talk_over: None,
            }
        );
        let mut r = HearingRouter::new(true);
        r.set_mode(Mode::Listening);
        let u = r.ears_ready(false);
        assert_eq!(
            (u.ears_command, u.ears_wake, u.mic),
            (Some(true), Some(false), Some(true)),
            "ears that arrive late catch up with the mode"
        );
    }

    #[test]
    fn without_a_helper_the_ears_follow_the_mode_as_in_build_24() {
        for wake_word in [false, true] {
            for from in MODES {
                for to in MODES {
                    let mut r = ears_only(wake_word);
                    r.set_mode(from);
                    let before = r.hearing();
                    let u = r.set_mode(to);
                    // build 24's `Listening::follow`
                    let command = matches!(to, Mode::Listening | Mode::FollowUp);
                    let wake = wake_word && to == Mode::Idle;
                    let want = Hearing {
                        ears_command: command,
                        ears_wake: wake,
                        helper: false,
                    };
                    assert_eq!(r.hearing(), want, "{from:?} -> {to:?}");
                    let diff = |old: bool, new: bool| (old != new).then_some(new);
                    assert_eq!(
                        u,
                        Update {
                            ears_command: diff(before.ears_command, command),
                            ears_wake: diff(before.ears_wake, wake),
                            mic: diff(mic(before), command || wake),
                            helper_listen: None,
                            talk_over: None,
                        },
                        "{from:?} -> {to:?}"
                    );
                }
            }
        }
    }

    #[test]
    fn a_status_that_changes_nothing_applies_nothing() {
        let mut r = ears_only(true);
        r.helper_ready(1, true);
        for m in MODES {
            r.set_mode(m);
            assert_eq!(r.set_mode(m), Update::default(), "{m:?}");
        }
    }

    #[test]
    fn a_listening_helper_takes_over_the_command_and_gets_listen_on_once() {
        let mut r = ears_only(true);
        r.set_mode(Mode::Listening);
        assert_eq!(
            r.helper_ready(1, true),
            Update {
                ears_command: Some(false),
                ears_wake: None,
                mic: None, // still open: the helper listens
                helper_listen: Some(true),
                talk_over: Some(true),
            }
        );
        // Listening -> FollowUp, and Thinking with talk-over: the helper keeps listening, and
        // no `listen` line is sent again
        for m in [Mode::FollowUp, Mode::Thinking, Mode::Listening] {
            let u = r.set_mode(m);
            assert_eq!(u.helper_listen, None, "{m:?}");
            assert_eq!(u.ears_command, None, "{m:?}");
            assert_eq!(u.talk_over, None, "{m:?}");
        }
        // idle: the helper stops, the ears take the wake word
        assert_eq!(
            r.set_mode(Mode::Idle),
            Update {
                ears_command: None,
                ears_wake: Some(true),
                mic: None,
                helper_listen: Some(false),
                talk_over: None,
            }
        );
        // mic off: nothing listens, the mic closes
        assert_eq!(
            r.set_mode(Mode::MicOff),
            Update {
                ears_command: None,
                ears_wake: Some(false),
                mic: Some(false),
                helper_listen: None,
                talk_over: None,
            }
        );
    }

    #[test]
    fn without_talk_over_the_helper_is_closed_while_thinking() {
        let mut r = HearingRouter::new(false);
        r.ears_ready(true);
        r.set_mode(Mode::Listening);
        let u = r.helper_ready(1, true);
        assert_eq!(u.helper_listen, Some(true));
        assert_eq!(
            u.talk_over, None,
            "talk-over is not configured: the core stays off"
        );
        let u = r.set_mode(Mode::Thinking);
        assert_eq!(u.helper_listen, Some(false));
        assert_eq!(u.mic, Some(false));
        assert_eq!(u.ears_command, None, "the ears never listen during a reply");
        assert!(!r.talk_over());
    }

    #[test]
    fn a_helper_that_does_not_listen_changes_nothing() {
        let mut r = ears_only(true);
        r.set_mode(Mode::Listening);
        assert_eq!(r.helper_ready(1, false), Update::default());
        assert!(r.hearing().ears_command);
        assert!(!r.talk_over());
        for m in MODES {
            assert_eq!(r.set_mode(m).helper_listen, None, "{m:?}");
        }
        assert_eq!(r.helper_gone(1), Update::default());
    }

    #[test]
    fn when_the_helper_goes_the_ears_take_over_at_once_and_hand_back_to_the_next() {
        let mut r = ears_only(true);
        r.set_mode(Mode::Listening);
        r.helper_ready(1, true);
        assert_eq!(
            r.helper_gone(1),
            Update {
                ears_command: Some(true),
                ears_wake: None,
                mic: None,
                helper_listen: None, // that helper is gone: nothing to tell it
                talk_over: Some(false),
            }
        );
        assert_eq!(r.helper(), None);
        // the restarted helper starts with its gate off: it is told `listen on` again
        assert_eq!(
            r.helper_ready(2, true),
            Update {
                ears_command: Some(false),
                ears_wake: None,
                mic: None,
                helper_listen: Some(true),
                talk_over: Some(true),
            }
        );
        // a helper that replaces the current one without a `gone` first is told again too
        let u = r.helper_ready(3, true);
        assert_eq!(u.helper_listen, Some(true));
        assert_eq!((u.ears_command, u.talk_over), (None, None));
    }

    #[test]
    fn a_fallback_to_a_voice_that_does_not_listen_gives_the_ears_back() {
        let mut r = ears_only(true);
        r.set_mode(Mode::FollowUp);
        r.helper_ready(1, true);
        let u = r.helper_gone(1); // stopped for the built-in voice
        assert_eq!((u.ears_command, u.talk_over), (Some(true), Some(false)));
        assert!(r.hearing().ears_command && !r.hearing().helper);
    }

    #[test]
    fn a_stale_helper_cannot_flip_the_route() {
        let mut r = ears_only(true);
        r.set_mode(Mode::Listening);
        r.helper_ready(1, true);
        r.helper_ready(2, true);
        let before = r.hearing();
        assert_eq!(r.helper_gone(1), Update::default());
        assert_eq!(r.hearing(), before);
        assert_eq!(r.helper(), Some(2));
        assert!(!r.interrupted(1, true));
        assert_eq!(r.heard(1), None);
        assert_eq!(r.heard(2), Some(true), "the stale interrupted set nothing");
    }

    #[test]
    fn heard_with_no_interruption_may_decide() {
        let mut r = ears_only(true);
        r.set_mode(Mode::Listening);
        r.helper_ready(1, true);
        assert_eq!(r.heard(1), Some(true));
        assert_eq!(r.heard(1), Some(true));
    }

    #[test]
    fn the_first_heard_after_an_interruption_may_not_decide_and_clears_the_flag() {
        let mut r = ears_only(true);
        r.set_mode(Mode::Thinking);
        r.helper_ready(1, true);
        assert!(r.interrupted(1, true));
        assert_eq!(r.heard(1), Some(false));
        assert_eq!(r.heard(1), Some(true), "only the first one");
        // two interruptions before a heard: still just one heard is held back
        assert!(r.interrupted(1, true));
        assert!(r.interrupted(1, true));
        assert_eq!(r.heard(1), Some(false));
        assert_eq!(r.heard(1), Some(true));
    }

    #[test]
    fn a_helper_restart_clears_the_interruption() {
        let mut r = ears_only(true);
        r.set_mode(Mode::Listening);
        r.helper_ready(1, true);
        assert!(r.interrupted(1, true));
        r.helper_gone(1);
        r.helper_ready(2, true);
        assert_eq!(r.heard(2), Some(true));
        // and a replacement without a `gone` first
        assert!(r.interrupted(2, true));
        r.helper_ready(3, true);
        assert_eq!(r.heard(3), Some(true));
    }

    #[test]
    fn heard_is_dropped_while_the_helper_is_not_meant_to_listen_and_the_flag_is_kept() {
        let mut r = ears_only(true);
        r.helper_ready(1, true);
        r.set_mode(Mode::Thinking);
        assert!(r.interrupted(1, true));
        for m in [Mode::Idle, Mode::MicOff] {
            r.set_mode(m);
            assert_eq!(r.heard(1), None, "{m:?}");
        }
        r.set_mode(Mode::Listening);
        assert_eq!(
            r.heard(1),
            Some(false),
            "the held-back heard is the next one through"
        );
        // without talk-over, nothing heard while thinking gets through
        let mut r = HearingRouter::new(false);
        r.helper_ready(1, true);
        r.set_mode(Mode::Thinking);
        assert_eq!(r.heard(1), None);
    }

    #[test]
    fn a_helper_that_does_not_listen_never_gets_heard_through() {
        let mut r = ears_only(true);
        r.set_mode(Mode::Listening);
        r.helper_ready(1, false);
        assert_eq!(r.heard(1), None);
    }

    #[test]
    fn talk_over_is_on_only_with_a_listening_helper_and_the_setting() {
        for configured in [false, true] {
            for listens in [false, true] {
                let mut r = HearingRouter::new(configured);
                let u = r.helper_ready(1, listens);
                let want = configured && listens;
                assert_eq!(r.talk_over(), want);
                assert_eq!(u.talk_over, want.then_some(true));
                let u = r.helper_gone(1);
                assert!(!r.talk_over());
                assert_eq!(u.talk_over, want.then_some(false));
            }
        }
    }

    #[test]
    fn the_talk_over_setting_is_an_input_like_the_others() {
        let mut r = HearingRouter::new(false);
        r.ears_ready(true);
        r.helper_ready(1, true);
        r.set_mode(Mode::Thinking);
        assert!(!r.hearing().helper && !r.talk_over());
        let u = r.set_talk_over(true);
        assert_eq!(
            (u.helper_listen, u.talk_over, u.mic),
            (Some(true), Some(true), Some(true))
        );
        assert_eq!(r.set_talk_over(true), Update::default());
        let u = r.set_talk_over(false);
        assert_eq!((u.helper_listen, u.talk_over), (Some(false), Some(false)));
        // set before any helper: nothing to apply, and it counts once one is ready
        let mut r = HearingRouter::new(false);
        assert_eq!(r.set_talk_over(true), Update::default());
        assert_eq!(r.helper_ready(1, true).talk_over, Some(true));
    }

    /// What the app has applied, built only from the updates the router returned.
    #[derive(Debug, Default)]
    struct Applied {
        ears: Option<(bool, bool, bool)>,
        /// The current helper's generation and what its gate was told.
        helper: Option<(u64, bool)>,
        talk_over: bool,
    }

    impl Applied {
        fn apply(&mut self, u: Update) {
            if let Some((c, w, m)) = self.ears.as_mut() {
                if let Some(v) = u.ears_command {
                    *c = v;
                }
                if let Some(v) = u.ears_wake {
                    *w = v;
                }
                if let Some(v) = u.mic {
                    *m = v;
                }
            }
            if let (Some(v), Some((_, gate))) = (u.helper_listen, self.helper.as_mut()) {
                *gate = v;
            }
            if let Some(v) = u.talk_over {
                self.talk_over = v;
            }
        }
    }

    /// Random sequences of every input. After each step what the app has applied (from the
    /// updates alone) is what the router says should listen, and never both, never neither.
    #[test]
    fn whatever_happens_the_applied_state_is_the_route_and_never_both_never_neither() {
        let mut seed: u64 = 0x2545_f491_4f6c_dd1d;
        let mut next = |n: u64| {
            seed ^= seed << 13;
            seed ^= seed >> 7;
            seed ^= seed << 17;
            seed % n
        };
        for run in 0..400 {
            let mut r = HearingRouter::new(run % 2 == 0);
            let mut a = Applied::default();
            let mut generation = 0;
            for step in 0..60 {
                match next(7) {
                    0 | 1 => a.apply(r.set_mode(MODES[next(5) as usize])),
                    6 => a.apply(r.set_talk_over(next(2) == 0)),
                    2 if a.ears.is_none() => {
                        a.ears = Some((false, false, false));
                        a.apply(r.ears_ready(next(2) == 0));
                    }
                    3 => {
                        generation += 1;
                        // a new helper's gate is off
                        a.helper = Some((generation, false));
                        a.apply(r.helper_ready(generation, next(3) != 0));
                    }
                    4 => {
                        // the current helper or a stale one goes
                        let g = generation.saturating_sub(next(2));
                        let u = r.helper_gone(g);
                        if a.helper.is_some_and(|(cur, _)| cur == g) {
                            a.helper = None;
                        }
                        a.apply(u);
                    }
                    _ => {
                        r.interrupted(generation, next(2) == 0);
                        r.stopped_while_speaking(generation);
                        r.heard(generation);
                    }
                }
                let h = r.hearing();
                let ctx = format!("run {run} step {step}: {r:?} {a:?}");
                if let Some((c, w, m)) = a.ears {
                    assert_eq!((c, w), (h.ears_command, h.ears_wake), "{ctx}");
                    assert_eq!(m, h.ears_command || h.ears_wake || h.helper, "{ctx}");
                }
                let helper_gate = a.helper.is_some_and(|(_, gate)| gate);
                if r.helper().is_some() {
                    assert_eq!(helper_gate, h.helper, "{ctx}");
                }
                assert_eq!(a.talk_over, r.talk_over(), "{ctx}");
                let ears_command = a.ears.is_some_and(|(c, _, _)| c);
                assert!(!(ears_command && helper_gate), "both: {ctx}");
                let wants_command = matches!(r.mode, Mode::Listening | Mode::FollowUp);
                let helper_listens = r.helper.is_some_and(|h| h.listens);
                if wants_command && (a.ears.is_some() || helper_listens) {
                    assert!(ears_command ^ helper_gate, "not exactly one: {ctx}");
                }
                if a.talk_over {
                    assert!(r.talk_over && helper_listens, "{ctx}");
                }
            }
        }
    }

    /// The bridge marks an `interrupted` for a turn that is not its current one as stale (R25)
    /// and still reports it (R31): it is not passed on, but the `heard` after it may not decide.
    /// (Before R31 this test asserted that heard was `Some(true)`: that was the wrong rule.)
    #[test]
    fn a_stale_interrupted_from_the_bridge_holds_the_next_heard_back_and_is_not_passed_on() {
        use crate::link::{HelperLink, HelperVoice, LinkEvent};
        use jarvis_core::Speaks;
        use std::io::Write;
        use std::sync::{mpsc, Arc, Mutex};

        let router = Arc::new(Mutex::new(HearingRouter::new(true)));
        {
            let mut r = router.lock().unwrap();
            r.helper_ready(1, true);
            r.set_mode(Mode::Listening);
        }
        let (tx, seen) = mpsc::channel();
        let (out, mut helper_out) = std::io::pipe().unwrap();
        let shared = router.clone();
        let link = HelperLink::start(
            out,
            std::io::sink(),
            Box::new(move |ev| {
                let mut r = shared.lock().unwrap();
                let routed = match ev {
                    LinkEvent::Interrupted(_) => {
                        Some(format!("interrupted {}", r.interrupted(1, true)))
                    }
                    LinkEvent::StaleInterrupted(_) => {
                        Some(format!("stale interrupted {}", r.interrupted(1, false)))
                    }
                    LinkEvent::Heard(_) => Some(format!("heard {:?}", r.heard(1))),
                    _ => None,
                };
                if let Some(line) = routed {
                    drop(tx.send(line));
                }
            }),
        );
        let voice = HelperVoice::new(link);
        voice.stop(); // the app stopped turn 0: the bridge is on turn 1
        let wait = std::time::Duration::from_secs(10);
        for (line, want) in [
            (
                r#"{"type":"interrupted","turn":0}"#,
                "stale interrupted false",
            ),
            (r#"{"type":"heard","text":"approve"}"#, "heard Some(false)"),
            (r#"{"type":"heard","text":"approve"}"#, "heard Some(true)"),
            (r#"{"type":"interrupted","turn":1}"#, "interrupted true"),
            (r#"{"type":"heard","text":"approve"}"#, "heard Some(false)"),
            (r#"{"type":"heard","text":"approve"}"#, "heard Some(true)"),
        ] {
            writeln!(helper_out, "{line}").unwrap();
            assert_eq!(seen.recv_timeout(wait).unwrap(), want, "{line}");
        }
    }

    #[test]
    fn a_stale_interruption_holds_back_one_heard_and_is_not_passed_on() {
        let mut r = ears_only(true);
        r.set_mode(Mode::Thinking);
        r.helper_ready(1, true);
        assert!(!r.interrupted(1, false), "a stale one is never passed on");
        assert_eq!(r.heard(1), Some(false));
        assert_eq!(r.heard(1), Some(true), "one heard clears it");
        // a restart clears it too
        assert!(!r.interrupted(1, false));
        r.helper_gone(1);
        r.helper_ready(2, true);
        assert_eq!(r.heard(2), Some(true));
        assert!(!r.interrupted(2, false));
        r.helper_ready(3, true);
        assert_eq!(r.heard(3), Some(true));
        // from a superseded helper: nothing
        assert!(!r.interrupted(2, false));
        assert!(!r.interrupted(2, true));
        assert_eq!(r.heard(3), Some(true));
    }

    #[test]
    fn stopping_a_speaking_listening_helper_holds_back_the_next_heard() {
        let mut r = ears_only(true);
        r.set_mode(Mode::Thinking);
        r.helper_ready(1, true);
        r.stopped_while_speaking(1);
        r.set_mode(Mode::Listening);
        assert_eq!(r.heard(1), Some(false));
        assert_eq!(r.heard(1), Some(true));
        // a restart clears it
        r.stopped_while_speaking(1);
        r.helper_ready(2, true);
        assert_eq!(r.heard(2), Some(true));
    }

    #[test]
    fn stopping_changes_nothing_without_a_current_listening_helper() {
        // no helper: nothing is held back, before the helper is ready or after
        let mut r = ears_only(true);
        r.set_mode(Mode::Listening);
        let before = r.clone();
        r.stopped_while_speaking(1);
        assert!(!r.after_interruption);
        assert_eq!(format!("{r:?}"), format!("{before:?}"));
        r.helper_ready(1, true);
        assert_eq!(r.heard(1), Some(true));
        // a helper that does not listen (its heard never gets through; the flag stays clear
        // for the listening helper that follows without a restart in between)
        let mut r = ears_only(true);
        r.set_mode(Mode::Listening);
        r.helper_ready(1, false);
        let before = r.clone();
        r.stopped_while_speaking(1);
        assert!(!r.after_interruption);
        assert_eq!(format!("{r:?}"), format!("{before:?}"));
        // a superseded generation
        let mut r = ears_only(true);
        r.set_mode(Mode::Listening);
        r.helper_ready(1, true);
        r.helper_ready(2, true);
        r.stopped_while_speaking(1);
        assert_eq!(r.heard(2), Some(true));
        assert_eq!(r.heard(1), None);
    }
}
