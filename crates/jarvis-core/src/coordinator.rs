//! The loop that joins Ears, Brain, Voice, Modules and Screen.
//!
//! `step` is pure: it takes an event and returns effects for the runtime to
//! carry out. No I/O happens here, so every transition is unit-testable.

use crate::action::{Action, ModuleOutput};
use crate::brain::{Role, Turn};
use crate::screen::{PanelUpdate, ScreenState, ScreenView};
use serde::Serialize;
use std::collections::HashMap;
use std::time::Duration;

pub const LISTEN_TIMEOUT: Duration = Duration::from_secs(10);
/// How long JARVIS keeps listening after a reply before the mic goes off (owner, 25 Nov: 30 s).
pub const FOLLOW_UP_WINDOW: Duration = Duration::from_secs(30);
const MAX_HISTORY: usize = 6;
/// How many channels to try in a row when live video refuses to play.
pub const MAX_VIDEO_SKIPS: u8 = 4;
/// How many of George's latest spoken words are kept to recognise his own voice.
pub const OWN_VOICE_MEMORY_WORDS: usize = 600;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Mode {
    Idle,
    Listening,
    Thinking,
    FollowUp,
    MicOff,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Timer {
    Listen,
    FollowUp,
}

#[derive(Debug, Clone, PartialEq)]
pub enum Event {
    /// "Hey Jarvis" heard. `hour` is local time 0–23, for the greeting.
    Wake {
        hour: u32,
    },
    /// Screen tapped.
    Tap {
        hour: u32,
    },
    /// What the user said.
    Utterance(String),
    /// What the user typed. An utterance, except that it also wakes Jarvis after "stop
    /// listening": someone who types a request wants it taken.
    Typed(String),
    /// A piece of the brain's reply. Every brain event carries the turn of the `Think` it
    /// answers; one whose turn is not the current one is ignored.
    BrainSpeech {
        turn: u64,
        text: String,
    },
    BrainAction {
        turn: u64,
        action: Action,
    },
    BrainDone {
        turn: u64,
    },
    BrainFailed {
        turn: u64,
    },
    /// An action finished. `turn` is the one its `Dispatch` carried.
    ActionDone {
        output: ModuleOutput,
        depth: u8,
        turn: u64,
    },
    ActionFailed {
        turn: u64,
        message: String,
    },
    Timeout {
        timer: Timer,
        id: u64,
    },
    /// The live video player reported that the channel won't play here.
    VideoFailed,
    /// George was stopped because someone spoke over him (the voice helper's `interrupted`).
    Interrupted,
    /// George said this outside the coordinator (an announcement, an approval answer). Kept
    /// only so that its echo is recognised; nothing else changes.
    SpokeLocally(String),
    /// Whether talk-over is on (`Coordinator::set_talk_over`): the app sends `true` while a
    /// voice helper that listens is the voice and `mic_open_while_speaking` is set, `false`
    /// when that stops. Nothing else changes: no effect, mode, timer or turn, and the own-voice
    /// check stays as it was.
    TalkOver(bool),
}

#[derive(Debug, Clone, PartialEq)]
pub enum Effect {
    Speak(String),
    StopSpeaking,
    Think {
        /// Numbered from 1; every event of this brain task carries it back.
        turn: u64,
        utterance: String,
        screen_summary: String,
        history: Vec<Turn>,
    },
    Dispatch {
        action: Action,
        depth: u8,
        /// The turn the action belongs to; its result carries it back.
        turn: u64,
    },
    Screen(ScreenView),
    SetTimer {
        timer: Timer,
        id: u64,
        after: Duration,
    },
    Mic(bool),
    Status(Mode),
    /// What JARVIS heard, for the caption line.
    Heard(String),
    /// Close JARVIS.
    Quit,
    /// Words heard straight after an interruption were George's own and were dropped. No
    /// text: the app only counts these.
    OwnVoiceDropped,
}

/// Commands handled on the PC without the brain: instant and offline.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LocalCommand {
    StopTalking,
    ClearScreen,
    StopListening,
    Quit,
}

fn normalise(text: &str) -> String {
    let lowered: String = text
        .to_lowercase()
        .chars()
        .map(|c| {
            if c.is_alphanumeric() || c == ' ' || c == '\'' {
                c
            } else {
                ' '
            }
        })
        .collect();
    let mut words: Vec<&str> = lowered.split_whitespace().collect();
    if words.first() == Some(&"hey") && words.get(1) == Some(&"jarvis") {
        words.drain(..2);
    } else if words.first() == Some(&"jarvis") {
        words.remove(0);
    }
    if words.last() == Some(&"please") {
        words.pop();
    }
    if words.last() == Some(&"jarvis") {
        words.pop();
    }
    words.join(" ")
}

pub fn local_command(text: &str) -> Option<LocalCommand> {
    match normalise(text).as_str() {
        "stop" | "stop talking" | "quiet" | "be quiet" | "enough" | "that's enough"
        | "thats enough" => Some(LocalCommand::StopTalking),
        "clear" | "clear the screen" | "clear screen" | "clear everything" | "clear all" => {
            Some(LocalCommand::ClearScreen)
        }
        "stop listening" | "go to sleep" | "mute" | "mute yourself" | "mic off"
        | "microphone off" => Some(LocalCommand::StopListening),
        "shut down" | "shutdown" | "exit" | "quit" | "goodbye" | "close yourself" | "turn off" => {
            Some(LocalCommand::Quit)
        }
        _ => None,
    }
}

pub fn greeting(hour: u32, name: &str) -> String {
    let part = match hour {
        5..=11 => "morning",
        12..=16 => "afternoon",
        _ => "evening",
    };
    format!("Good {part}, {name}. How can I help?")
}

/// The words of `text` for [`is_own_voice`]: lower-cased; apostrophes (`'` and `’`) deleted, so
/// "it's" is the word "its"; every other character that is not a letter or a digit (any
/// script) splits words, so "twenty-one" is "twenty" "one" and "3.5" is "3" "5".
fn voice_words(text: &str) -> Vec<String> {
    text.to_lowercase()
        .chars()
        .filter(|c| *c != '\'' && *c != '\u{2019}')
        .map(|c| if c.is_alphanumeric() { c } else { ' ' })
        .collect::<String>()
        .split_whitespace()
        .map(str::to_string)
        .collect()
}

/// Whether `heard` is George's own `spoken` words picked up by the microphone. Words as
/// [`voice_words`] makes them.
/// - No words: false.
/// - One word: true when that word occurs anywhere in `spoken` (R23(b)).
/// - Two or more (n): true when some run of at most n + 2 consecutive words of `spoken` has
///   an in-order match (longest common subsequence) with `heard` of at least 70% of its n
///   words (R23(a)). An echo is a near-verbatim stretch of what he said; a real request only
///   shares scattered common words with it.
///
/// Cost: words are compared as small integer ids, and a run is only tried where it starts
/// with a word of `heard` (a best run can always be moved to start at its first matched
/// word, so this changes no result). At most words(spoken) × (n + 2) × n integer comparisons
/// and one row of n + 1 counters: about 2.2 million for 600 words of `spoken` and 60 of
/// `heard`, and usually far fewer.
pub fn is_own_voice(heard: &str, spoken: &str) -> bool {
    let heard = voice_words(heard);
    let spoken = voice_words(spoken);
    match heard.len() {
        0 => false,
        1 => spoken.contains(&heard[0]),
        n => {
            // Each distinct heard word gets an id; a spoken word not heard gets none.
            let mut ids: HashMap<&str, u32> = HashMap::new();
            let heard: Vec<u32> = heard
                .iter()
                .map(|w| {
                    let next = ids.len() as u32;
                    *ids.entry(w.as_str()).or_insert(next)
                })
                .collect();
            let spoken: Vec<Option<u32>> = spoken
                .iter()
                .map(|w| ids.get(w.as_str()).copied())
                .collect();
            let span = n + 2;
            let mut row = vec![0usize; n + 1];
            (0..spoken.len())
                .filter(|&start| spoken[start].is_some())
                .any(|start| {
                    let window = &spoken[start..(start + span).min(spoken.len())];
                    lcs(window, &heard, &mut row) * 10 >= n * 7
                })
        }
    }
}

/// Longest common subsequence of a run of spoken word ids (`None` matches nothing) and the
/// heard ids; `row` is scratch of `heard.len() + 1`.
fn lcs(window: &[Option<u32>], heard: &[u32], row: &mut [usize]) -> usize {
    row.fill(0);
    for x in window {
        let mut diagonal = 0;
        for (j, y) in heard.iter().enumerate() {
            let above = row[j + 1];
            row[j + 1] = if *x == Some(*y) {
                diagonal + 1
            } else {
                above.max(row[j])
            };
            diagonal = above;
        }
    }
    row[heard.len()]
}

pub struct Coordinator {
    user_name: String,
    mode: Mode,
    screen: ScreenState,
    history: Vec<Turn>,
    reply_so_far: String,
    retried: bool,
    timer_id: u64,
    video_skips: u8,
    /// The current turn: issued when a `Think` is emitted, current until the next `Think` or
    /// until `Event::Interrupted` (any mode) or a talk-over utterance retires it. 0 when there is
    /// none; 0 never matches a brain event.
    turn: u64,
    /// The last turn number issued.
    turns_issued: u64,
    /// The text of every `Effect::Speak` since the last accepted request or wake, capped to the
    /// last `OWN_VOICE_MEMORY_WORDS` words. Never logged: `Coordinator` has no `Debug`.
    last_spoken: String,
    /// Set by `Event::Interrupted`: the next utterance is checked against `last_spoken`.
    /// Cleared by that utterance, a wake, a tap, a typed line or a timeout to `Idle`.
    own_voice_armed: bool,
    talk_over: bool,
    /// Set by the first wake or tap: George greets once per run (one `Coordinator` per run),
    /// and later wakes go straight to listening without a word.
    greeted: bool,
}

impl Coordinator {
    pub fn new(user_name: &str) -> Self {
        Self {
            user_name: user_name.into(),
            mode: Mode::Idle,
            screen: ScreenState::new(),
            history: Vec::new(),
            reply_so_far: String::new(),
            retried: false,
            timer_id: 0,
            video_skips: 0,
            turn: 0,
            turns_issued: 0,
            last_spoken: String::new(),
            own_voice_armed: false,
            talk_over: false,
            greeted: false,
        }
    }

    /// With talk-over on, an utterance heard while thinking (not George's own words) abandons
    /// the turn and becomes the next request. Off by default.
    pub fn set_talk_over(&mut self, on: bool) {
        self.talk_over = on;
    }

    pub fn mode(&self) -> Mode {
        self.mode
    }

    pub fn screen(&self) -> &ScreenState {
        &self.screen
    }

    pub fn step(&mut self, event: Event) -> Vec<Effect> {
        let mut fx = Vec::new();
        match event {
            Event::Wake { hour } => {
                if matches!(self.mode, Mode::Idle | Mode::FollowUp) {
                    self.wake(hour, &mut fx);
                }
            }
            Event::Tap { hour } => {
                if self.mode == Mode::MicOff {
                    fx.push(Effect::Mic(true));
                }
                if self.mode != Mode::Thinking {
                    self.wake(hour, &mut fx);
                }
            }
            Event::Utterance(text) => self.on_spoken(text, &mut fx),
            Event::Typed(text) => {
                self.own_voice_armed = false;
                let stays_off = local_command(&text) == Some(LocalCommand::StopListening);
                if self.mode == Mode::MicOff && !text.trim().is_empty() && !stays_off {
                    // As a tap would, without the greeting: this is the request itself.
                    // (Typing "stop listening" while already off wakes nothing.)
                    fx.push(Effect::Mic(true));
                    self.set_mode(Mode::Idle, &mut fx);
                }
                self.on_utterance(text, &mut fx);
            }
            Event::BrainSpeech { turn, text } => {
                if self.is_current_brain_turn(turn) {
                    if !self.reply_so_far.is_empty() {
                        self.reply_so_far.push(' ');
                    }
                    self.reply_so_far.push_str(text.trim());
                    self.speak(text, &mut fx);
                }
            }
            Event::BrainAction { turn, action } => {
                if self.is_current_brain_turn(turn) {
                    fx.push(Effect::Dispatch {
                        action,
                        depth: 0,
                        turn,
                    });
                }
            }
            Event::BrainDone { turn } => {
                if self.is_current_brain_turn(turn) && self.mode == Mode::Thinking {
                    let reply = std::mem::take(&mut self.reply_so_far);
                    if !reply.is_empty() {
                        self.remember(Role::Assistant, reply);
                    }
                    self.set_mode(Mode::FollowUp, &mut fx);
                    self.start_timer(Timer::FollowUp, FOLLOW_UP_WINDOW, &mut fx);
                }
            }
            Event::BrainFailed { turn } => {
                if self.is_current_brain_turn(turn) {
                    self.reply_so_far.clear();
                    self.speak(
                        "Sorry, I can't reach my brain just now. Please try again in a moment."
                            .into(),
                        &mut fx,
                    );
                    self.set_mode(Mode::Idle, &mut fx);
                }
            }
            Event::ActionDone {
                output,
                depth,
                turn,
            } => {
                // The action happened: the screen shows it even for a talked-over turn.
                if !output.updates.is_empty() {
                    for u in output.updates {
                        self.screen.apply(u);
                    }
                    fx.push(Effect::Screen(self.screen.view()));
                }
                // But only the current turn speaks or goes on.
                if turn != self.turn {
                    return fx;
                }
                if let Some(s) = output.speech {
                    self.speak(s, &mut fx);
                }
                if depth == 0 {
                    for action in output.follow_up {
                        fx.push(Effect::Dispatch {
                            action,
                            depth: 1,
                            turn,
                        });
                    }
                }
            }
            Event::ActionFailed { turn, message } => {
                if turn == self.turn {
                    self.speak(message, &mut fx);
                }
            }
            Event::VideoFailed => {
                if self.video_skips < MAX_VIDEO_SKIPS {
                    self.video_skips += 1;
                    fx.push(Effect::Dispatch {
                        action: Action::new("next_channel", serde_json::json!({})),
                        depth: 1,
                        turn: self.turn,
                    });
                } else {
                    self.video_skips = 0;
                    self.speak(
                        "None of the live channels will play right now.".into(),
                        &mut fx,
                    );
                    fx.push(Effect::Dispatch {
                        action: Action::new("close_panel", serde_json::json!({ "which": "video" })),
                        depth: 1,
                        turn: self.turn,
                    });
                }
            }
            Event::Timeout { timer, id } => {
                let live = id == self.timer_id
                    && matches!(
                        (timer, self.mode),
                        (Timer::Listen, Mode::Listening) | (Timer::FollowUp, Mode::FollowUp)
                    );
                if live {
                    // Nothing was said after an interruption: no later words are checked
                    // against what George said before it (a wake also disarms).
                    self.own_voice_armed = false;
                    self.set_mode(Mode::Idle, &mut fx);
                }
            }
            // Only remembered, so its echo is recognised: no effect, and no mode, timer, turn,
            // reset or disarm (R24).
            Event::SpokeLocally(text) => self.remember_spoken(&text),
            Event::TalkOver(on) => self.set_talk_over(on),
            Event::Interrupted => {
                // Always: the voice helper moves on to its next turn on this stop.
                self.own_voice_armed = true;
                // Talked over: nothing more of that reply is said, in any mode (R21(b)). Its
                // late action results still update the screen (`ActionDone`).
                self.turn = 0;
                match self.mode {
                    Mode::Thinking => self.abandon_turn(&mut fx),
                    Mode::Listening => {
                        fx.push(Effect::StopSpeaking);
                        self.start_timer(Timer::Listen, LISTEN_TIMEOUT, &mut fx);
                    }
                    Mode::FollowUp => {
                        fx.push(Effect::StopSpeaking);
                        self.start_timer(Timer::FollowUp, FOLLOW_UP_WINDOW, &mut fx);
                    }
                    Mode::Idle | Mode::MicOff => fx.push(Effect::StopSpeaking),
                }
            }
        }
        fx
    }

    fn wake(&mut self, hour: u32, fx: &mut Vec<Effect>) {
        self.retried = false;
        self.own_voice_armed = false;
        self.last_spoken.clear();
        if !self.greeted {
            self.greeted = true;
            self.speak(greeting(hour, &self.user_name), fx);
        }
        self.set_mode(Mode::Listening, fx);
        self.start_timer(Timer::Listen, LISTEN_TIMEOUT, fx);
    }

    /// A brain event counts only for the current turn; turn 0 never does.
    fn is_current_brain_turn(&self, turn: u64) -> bool {
        turn != 0 && turn == self.turn
    }

    /// Every `Effect::Speak` goes through here, so `last_spoken` misses nothing George says.
    fn speak(&mut self, text: String, fx: &mut Vec<Effect>) {
        self.remember_spoken(&text);
        fx.push(Effect::Speak(text));
    }

    /// Append to `last_spoken`, keeping its last `OWN_VOICE_MEMORY_WORDS` words.
    fn remember_spoken(&mut self, text: &str) {
        if !self.last_spoken.is_empty() {
            self.last_spoken.push(' ');
        }
        self.last_spoken.push_str(text.trim());
        let words = self.last_spoken.split_whitespace().count();
        if words > OWN_VOICE_MEMORY_WORDS {
            self.last_spoken = self
                .last_spoken
                .split_whitespace()
                .skip(words - OWN_VOICE_MEMORY_WORDS)
                .collect::<Vec<_>>()
                .join(" ");
        }
    }

    /// The talked-over turn is dropped: its number retired, its reply forgotten, George
    /// stopped, and the words that follow taken as the next request.
    fn abandon_turn(&mut self, fx: &mut Vec<Effect>) {
        self.turn = 0;
        self.reply_so_far.clear();
        fx.push(Effect::StopSpeaking);
        self.set_mode(Mode::Listening, fx);
        self.start_timer(Timer::Listen, LISTEN_TIMEOUT, fx);
    }

    /// Something heard. George's own words, picked up by the microphone, never become a
    /// request: checked straight after an interruption, and (with talk-over on) while thinking.
    fn on_spoken(&mut self, text: String, fx: &mut Vec<Effect>) {
        let armed = std::mem::take(&mut self.own_voice_armed);
        if self.mode == Mode::Thinking {
            if !self.talk_over || text.trim().is_empty() {
                return;
            }
            if is_own_voice(&text, &self.last_spoken) {
                // His own sound: the turn goes on.
                fx.push(Effect::OwnVoiceDropped);
                return;
            }
            self.abandon_turn(fx);
            self.on_utterance(text, fx);
            return;
        }
        if armed && self.mode != Mode::MicOff && is_own_voice(&text, &self.last_spoken) {
            fx.push(Effect::OwnVoiceDropped);
            if matches!(self.mode, Mode::Listening | Mode::FollowUp) {
                self.set_mode(Mode::FollowUp, fx);
                self.start_timer(Timer::FollowUp, FOLLOW_UP_WINDOW, fx);
            }
            return;
        }
        self.on_utterance(text, fx);
    }

    fn on_utterance(&mut self, text: String, fx: &mut Vec<Effect>) {
        if matches!(self.mode, Mode::MicOff | Mode::Thinking) {
            return;
        }
        let text = text.trim().to_string();
        if text.is_empty() {
            if self.mode == Mode::Listening && !self.retried {
                self.retried = true;
                self.speak("Sorry, I didn't catch that.".into(), fx);
                self.start_timer(Timer::Listen, LISTEN_TIMEOUT, fx);
            } else {
                self.set_mode(Mode::Idle, fx);
            }
            return;
        }
        fx.push(Effect::Heard(text.clone()));
        self.video_skips = 0;
        // A request is accepted (a local command or a `Think`): what George said before it
        // is no longer what the microphone could pick up.
        self.last_spoken.clear();
        match local_command(&text) {
            Some(LocalCommand::StopTalking) => {
                fx.push(Effect::StopSpeaking);
                self.set_mode(Mode::FollowUp, fx);
                self.start_timer(Timer::FollowUp, FOLLOW_UP_WINDOW, fx);
            }
            Some(LocalCommand::ClearScreen) => {
                self.screen.apply(PanelUpdate::Clear);
                fx.push(Effect::Screen(self.screen.view()));
                self.set_mode(Mode::FollowUp, fx);
                self.start_timer(Timer::FollowUp, FOLLOW_UP_WINDOW, fx);
            }
            Some(LocalCommand::Quit) => {
                fx.push(Effect::StopSpeaking);
                let goodbye = format!("Goodbye, {}.", self.user_name);
                self.speak(goodbye, fx);
                fx.push(Effect::Quit);
            }
            Some(LocalCommand::StopListening) => {
                fx.push(Effect::StopSpeaking);
                self.speak(
                    "Microphone off. Tap the screen when you need me.".into(),
                    fx,
                );
                fx.push(Effect::Mic(false));
                self.set_mode(Mode::MicOff, fx);
            }
            None => {
                fx.push(Effect::StopSpeaking);
                self.turns_issued += 1;
                self.turn = self.turns_issued;
                fx.push(Effect::Think {
                    turn: self.turn,
                    utterance: text.clone(),
                    screen_summary: self.screen.summary(),
                    history: self.history.clone(),
                });
                self.remember(Role::User, text);
                self.reply_so_far.clear();
                self.set_mode(Mode::Thinking, fx);
            }
        }
    }

    fn remember(&mut self, role: Role, text: String) {
        self.history.push(Turn { role, text });
        if self.history.len() > MAX_HISTORY {
            let excess = self.history.len() - MAX_HISTORY;
            self.history.drain(..excess);
        }
    }

    fn set_mode(&mut self, mode: Mode, fx: &mut Vec<Effect>) {
        if self.mode != mode {
            self.mode = mode;
            fx.push(Effect::Status(mode));
        }
    }

    fn start_timer(&mut self, timer: Timer, after: Duration, fx: &mut Vec<Effect>) {
        self.timer_id += 1;
        fx.push(Effect::SetTimer {
            timer,
            id: self.timer_id,
            after,
        });
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::screen::{Card, Panel, PanelContent, Slot};
    use serde_json::json;

    fn spoken(effects: &[Effect]) -> Vec<String> {
        effects
            .iter()
            .filter_map(|e| {
                if let Effect::Speak(s) = e {
                    Some(s.clone())
                } else {
                    None
                }
            })
            .collect()
    }

    fn timer_of(effects: &[Effect], want: Timer) -> Option<u64> {
        effects.iter().find_map(|e| match e {
            Effect::SetTimer { timer, id, .. } if *timer == want => Some(*id),
            _ => None,
        })
    }

    fn think_of(effects: &[Effect]) -> Option<(String, String, Vec<Turn>)> {
        effects.iter().find_map(|e| match e {
            Effect::Think {
                utterance,
                screen_summary,
                history,
                ..
            } => Some((utterance.clone(), screen_summary.clone(), history.clone())),
            _ => None,
        })
    }

    fn news_output() -> ModuleOutput {
        ModuleOutput {
            updates: vec![PanelUpdate::Show(Panel {
                slot: Slot::Secondary,
                content: PanelContent::CardList {
                    title: "India".into(),
                    cards: vec![Card {
                        title: "Monsoon arrives".into(),
                        source: "The Hindu".into(),
                        summary: "s".into(),
                        link: "l".into(),
                        published: None,
                    }],
                },
            })],
            speech: Some("Here is today's news.".into()),
            follow_up: vec![Action::new("play_live_tv", json!({}))],
        }
    }

    // ── greeting & local commands ────────────────────────────────

    #[test]
    fn greeting_depends_on_time_of_day() {
        assert_eq!(greeting(8, "Manj"), "Good morning, Manj. How can I help?");
        assert_eq!(
            greeting(14, "Manj"),
            "Good afternoon, Manj. How can I help?"
        );
        assert_eq!(greeting(20, "Manj"), "Good evening, Manj. How can I help?");
        assert_eq!(greeting(2, "Manj"), "Good evening, Manj. How can I help?");
    }

    // ── video that won't play ────────────────────────────────────

    fn dispatched(fx: &[Effect]) -> Vec<String> {
        fx.iter()
            .filter_map(|e| match e {
                Effect::Dispatch { action, .. } => Some(action.name.clone()),
                _ => None,
            })
            .collect()
    }

    #[test]
    fn a_channel_that_wont_play_is_skipped_automatically() {
        let mut c = Coordinator::new("Manj");
        let fx = c.step(Event::VideoFailed);
        assert_eq!(dispatched(&fx), vec!["next_channel"]);
        assert!(fx.contains(&Effect::Dispatch {
            action: Action::new("next_channel", json!({})),
            depth: 1,
            turn: 0
        }));
    }

    #[test]
    fn after_too_many_failures_jarvis_gives_up_and_says_so() {
        let mut c = Coordinator::new("Manj");
        for _ in 0..MAX_VIDEO_SKIPS {
            assert_eq!(
                dispatched(&c.step(Event::VideoFailed)),
                vec!["next_channel"]
            );
        }
        let fx = c.step(Event::VideoFailed);
        assert_eq!(
            spoken(&fx),
            vec!["None of the live channels will play right now."]
        );
        assert_eq!(dispatched(&fx), vec!["close_panel"]);
    }

    #[test]
    fn a_new_request_resets_the_skip_count() {
        let mut c = Coordinator::new("Manj");
        for _ in 0..MAX_VIDEO_SKIPS {
            c.step(Event::VideoFailed);
        }
        c.step(Event::Utterance("put on WION".into()));
        assert_eq!(
            dispatched(&c.step(Event::VideoFailed)),
            vec!["next_channel"]
        );
    }

    #[test]
    fn shut_down_says_goodbye_then_quits() {
        assert_eq!(local_command("Jarvis, shut down"), Some(LocalCommand::Quit));
        assert_eq!(local_command("goodbye jarvis"), Some(LocalCommand::Quit));
        assert_eq!(local_command("exit"), Some(LocalCommand::Quit));
        let mut c = Coordinator::new("Manj");
        let fx = c.step(Event::Utterance("shut down".into()));
        assert_eq!(spoken(&fx), vec!["Goodbye, Manj."]);
        assert_eq!(fx.last(), Some(&Effect::Quit));
        assert!(think_of(&fx).is_none());
    }

    #[test]
    fn local_commands_match_whole_phrases_only() {
        assert_eq!(local_command("Stop."), Some(LocalCommand::StopTalking));
        assert_eq!(
            local_command("Jarvis, clear the screen please"),
            Some(LocalCommand::ClearScreen)
        );
        assert_eq!(
            local_command("hey jarvis stop listening"),
            Some(LocalCommand::StopListening)
        );
        assert_eq!(local_command("stop the video"), None, "goes to the brain");
        assert_eq!(local_command("bring me the latest news"), None);
    }

    // ── waking ───────────────────────────────────────────────────

    #[test]
    fn wake_from_idle_greets_and_listens() {
        let mut c = Coordinator::new("Manj");
        let fx = c.step(Event::Wake { hour: 9 });
        assert_eq!(spoken(&fx), vec!["Good morning, Manj. How can I help?"]);
        assert!(fx.contains(&Effect::Status(Mode::Listening)));
        assert!(timer_of(&fx, Timer::Listen).is_some());
        assert_eq!(c.mode(), Mode::Listening);
    }

    #[test]
    fn only_the_first_wake_of_a_run_greets() {
        let mut c = Coordinator::new("Manj");
        let id = timer_of(&c.step(Event::Wake { hour: 9 }), Timer::Listen).unwrap();
        c.step(Event::Timeout {
            timer: Timer::Listen,
            id,
        });
        assert_eq!(c.mode(), Mode::Idle);
        let fx = c.step(Event::Wake { hour: 14 });
        assert!(spoken(&fx).is_empty(), "no second greeting in the same run");
        assert!(fx.contains(&Effect::Status(Mode::Listening)));
        assert!(timer_of(&fx, Timer::Listen).is_some());
        assert_eq!(c.mode(), Mode::Listening);
    }

    #[test]
    fn a_tap_counts_as_the_first_wake_too() {
        let mut c = Coordinator::new("Manj");
        let fx = c.step(Event::Tap { hour: 20 });
        assert_eq!(spoken(&fx), vec!["Good evening, Manj. How can I help?"]);
        let id = timer_of(&fx, Timer::Listen).unwrap();
        c.step(Event::Timeout {
            timer: Timer::Listen,
            id,
        });
        assert!(spoken(&c.step(Event::Wake { hour: 20 })).is_empty());
        assert!(spoken(&c.step(Event::Tap { hour: 20 })).is_empty());
    }

    #[test]
    fn a_fresh_coordinator_greets_again() {
        let mut first = Coordinator::new("Manj");
        first.step(Event::Wake { hour: 9 });
        let mut next_run = Coordinator::new("Manj");
        let fx = next_run.step(Event::Wake { hour: 9 });
        assert_eq!(spoken(&fx), vec!["Good morning, Manj. How can I help?"]);
    }

    #[test]
    fn silence_after_waking_goes_back_to_idle_quietly() {
        let mut c = Coordinator::new("Manj");
        let id = timer_of(&c.step(Event::Tap { hour: 9 }), Timer::Listen).unwrap();
        let fx = c.step(Event::Timeout {
            timer: Timer::Listen,
            id,
        });
        assert!(spoken(&fx).is_empty());
        assert_eq!(c.mode(), Mode::Idle);
    }

    // ── the main loop ────────────────────────────────────────────

    #[test]
    fn utterance_goes_to_the_brain_with_the_screen_summary() {
        let mut c = Coordinator::new("Manj");
        c.step(Event::Wake { hour: 9 });
        let fx = c.step(Event::Utterance("bring me the latest news".into()));
        let (u, summary, _) = think_of(&fx).expect("think effect");
        assert_eq!(u, "bring me the latest news");
        assert_eq!(summary, "The screen is empty.");
        assert!(fx.contains(&Effect::Heard("bring me the latest news".into())));
        assert_eq!(c.mode(), Mode::Thinking);
    }

    #[test]
    fn brain_speech_is_spoken_and_actions_dispatched() {
        let mut c = Coordinator::new("Manj");
        c.step(Event::Utterance("news".into()));
        assert_eq!(
            spoken(&c.step(Event::BrainSpeech {
                turn: 1,
                text: "Right away.".into()
            })),
            vec!["Right away."]
        );
        let a = Action::new("show_news", json!({}));
        assert_eq!(
            c.step(Event::BrainAction {
                turn: 1,
                action: a.clone()
            }),
            vec![Effect::Dispatch {
                action: a,
                depth: 0,
                turn: 1
            }]
        );
    }

    #[test]
    fn action_results_update_the_screen_speak_and_run_follow_ups_once() {
        let mut c = Coordinator::new("Manj");
        let fx = c.step(Event::ActionDone {
            output: news_output(),
            depth: 0,
            turn: 0,
        });
        assert!(fx
            .iter()
            .any(|e| matches!(e, Effect::Screen(v) if v.panels.len() == 1)));
        assert_eq!(spoken(&fx), vec!["Here is today's news."]);
        assert!(fx.contains(&Effect::Dispatch {
            action: Action::new("play_live_tv", json!({})),
            depth: 1,
            turn: 0
        }));
        assert_eq!(c.screen().card(1).unwrap().title, "Monsoon arrives");

        // A follow-up's own follow-ups are not chained further (no loops).
        let fx = c.step(Event::ActionDone {
            output: news_output(),
            depth: 1,
            turn: 0,
        });
        assert!(!fx.iter().any(|e| matches!(e, Effect::Dispatch { .. })));
    }

    #[test]
    fn after_the_reply_jarvis_keeps_listening_for_a_follow_up() {
        let mut c = Coordinator::new("Manj");
        c.step(Event::Utterance("news".into()));
        let fx = c.step(Event::BrainDone { turn: 1 });
        assert_eq!(c.mode(), Mode::FollowUp);
        let id = timer_of(&fx, Timer::FollowUp).expect("follow-up timer");

        // Follow-up works without saying "Hey Jarvis" again.
        let fx = c.step(Event::Utterance("open number one".into()));
        assert!(think_of(&fx).is_some());

        // The earlier follow-up timer is now stale and must be ignored.
        c.step(Event::BrainDone { turn: 2 });
        c.step(Event::Timeout {
            timer: Timer::FollowUp,
            id,
        });
        assert_eq!(c.mode(), Mode::FollowUp, "stale timer ignored");
    }

    #[test]
    fn follow_up_window_closes_to_idle() {
        let mut c = Coordinator::new("Manj");
        c.step(Event::Utterance("news".into()));
        let id = timer_of(&c.step(Event::BrainDone { turn: 1 }), Timer::FollowUp).unwrap();
        c.step(Event::Timeout {
            timer: Timer::FollowUp,
            id,
        });
        assert_eq!(c.mode(), Mode::Idle);
    }

    #[test]
    fn conversation_history_is_sent_with_the_next_request() {
        let mut c = Coordinator::new("Manj");
        c.step(Event::Utterance("bring me the news".into()));
        c.step(Event::BrainSpeech {
            turn: 1,
            text: "Here you are.".into(),
        });
        c.step(Event::BrainDone { turn: 1 });
        let (_, _, history) = think_of(&c.step(Event::Utterance("open two".into()))).unwrap();
        assert_eq!(
            history,
            vec![
                Turn {
                    role: Role::User,
                    text: "bring me the news".into()
                },
                Turn {
                    role: Role::Assistant,
                    text: "Here you are.".into()
                },
            ]
        );
    }

    // ── failures ─────────────────────────────────────────────────

    #[test]
    fn brain_failure_apologises_and_returns_to_idle() {
        let mut c = Coordinator::new("Manj");
        c.step(Event::Utterance("news".into()));
        let fx = c.step(Event::BrainFailed { turn: 1 });
        assert_eq!(
            spoken(&fx),
            vec!["Sorry, I can't reach my brain just now. Please try again in a moment."]
        );
        assert_eq!(c.mode(), Mode::Idle);
    }

    #[test]
    fn action_failure_is_spoken() {
        let mut c = Coordinator::new("Manj");
        let fx = c.step(Event::ActionFailed {
            turn: 0,
            message: "There's no story number nine on screen.".into(),
        });
        assert_eq!(spoken(&fx), vec!["There's no story number nine on screen."]);
    }

    #[test]
    fn empty_speech_is_retried_once_then_gives_up() {
        let mut c = Coordinator::new("Manj");
        c.step(Event::Wake { hour: 9 });
        let fx = c.step(Event::Utterance("   ".into()));
        assert_eq!(spoken(&fx), vec!["Sorry, I didn't catch that."]);
        assert_eq!(c.mode(), Mode::Listening);
        let fx = c.step(Event::Utterance("".into()));
        assert!(spoken(&fx).is_empty());
        assert_eq!(c.mode(), Mode::Idle);
    }

    // ── local commands in the loop ───────────────────────────────

    #[test]
    fn clear_the_screen_is_handled_locally() {
        let mut c = Coordinator::new("Manj");
        c.step(Event::ActionDone {
            output: news_output(),
            depth: 1,
            turn: 0,
        });
        let fx = c.step(Event::Utterance("clear the screen".into()));
        assert!(think_of(&fx).is_none(), "no brain call");
        assert!(fx
            .iter()
            .any(|e| matches!(e, Effect::Screen(v) if v.panels.is_empty())));
        assert!(c.screen().is_empty());
    }

    #[test]
    fn stop_interrupts_speech_without_the_brain() {
        let mut c = Coordinator::new("Manj");
        let fx = c.step(Event::Utterance("stop".into()));
        assert!(fx.contains(&Effect::StopSpeaking));
        assert!(think_of(&fx).is_none());
    }

    #[test]
    fn a_typed_line_wakes_jarvis_after_stop_listening() {
        let mut c = Coordinator::new("Manj");
        c.step(Event::Utterance("stop listening".into()));
        assert_eq!(c.mode(), Mode::MicOff);

        // Nothing typed: nothing happens.
        assert!(c.step(Event::Typed("   ".into())).is_empty());
        assert_eq!(c.mode(), Mode::MicOff);

        let fx = c.step(Event::Typed("  bring me the news ".into()));
        assert!(fx.contains(&Effect::Mic(true)), "typing wakes Jarvis");
        assert!(fx.contains(&Effect::Heard("bring me the news".into())));
        assert_eq!(
            think_of(&fx).map(|t| t.0).as_deref(),
            Some("bring me the news")
        );
        assert_eq!(c.mode(), Mode::Thinking);
        // It is a request, not a tap: no greeting first.
        assert!(!fx.iter().any(|f| matches!(f, Effect::Speak(_))));
    }

    #[test]
    fn typing_stop_listening_while_already_off_changes_nothing() {
        let mut c = Coordinator::new("Manj");
        c.step(Event::Utterance("stop listening".into()));
        assert!(c.step(Event::Typed("Stop listening.".into())).is_empty());
        assert_eq!(c.mode(), Mode::MicOff);
    }

    #[test]
    fn a_typed_line_is_an_ordinary_utterance_otherwise() {
        let mut c = Coordinator::new("Manj");
        let fx = c.step(Event::Typed("bring me the news".into()));
        assert!(!fx.contains(&Effect::Mic(true)));
        assert_eq!(
            think_of(&fx).map(|t| t.0).as_deref(),
            Some("bring me the news")
        );
        // While a turn is under way it is not taken, typed or spoken.
        assert!(c.step(Event::Typed("and the weather".into())).is_empty());
        assert_eq!(c.mode(), Mode::Thinking);
    }

    #[test]
    fn stop_listening_turns_the_mic_off_until_tapped() {
        let mut c = Coordinator::new("Manj");
        let fx = c.step(Event::Utterance("stop listening".into()));
        assert!(fx.contains(&Effect::Mic(false)));
        assert_eq!(c.mode(), Mode::MicOff);

        assert!(
            c.step(Event::Wake { hour: 9 }).is_empty(),
            "wake word ignored while mic is off"
        );
        assert!(c.step(Event::Utterance("news".into())).is_empty());

        let fx = c.step(Event::Tap { hour: 9 });
        assert!(fx.contains(&Effect::Mic(true)));
        assert_eq!(c.mode(), Mode::Listening);
    }

    // ── turns and interruptions ──────────────────────────────────

    const REPLY: &str = "The old keeper climbed the long stairs every evening to light the lamp.";

    /// A realistic reply of over 100 words. "what", "is", "the", "weather", "tomorrow", "open",
    /// "first" and "article" all occur in it, but scattered.
    const NEWS_REPLY: &str = "Here are this morning's top stories. The first is about the \
        monsoon, which arrived in Kerala two days early and is expected to reach Bengaluru by \
        the weekend. The weather office says heavy rain is likely along the coast, so fishermen \
        have been told to stay in harbour. In business, the rupee opened stronger against the \
        dollar after the central bank held interest rates steady. Markets open at nine fifteen, \
        and analysts expect banking shares to lead. In sport, India named an unchanged squad \
        for the second test, which starts tomorrow in Chennai. Finally, a new metro line will \
        open to the public next month, linking Whitefield to the city centre. I have put each \
        article on the screen; say a number to read one.";

    fn think_turn(fx: &[Effect]) -> Option<u64> {
        fx.iter().find_map(|e| match e {
            Effect::Think { turn, .. } => Some(*turn),
            _ => None,
        })
    }

    fn dropped(fx: &[Effect]) -> usize {
        fx.iter()
            .filter(|e| matches!(e, Effect::OwnVoiceDropped))
            .count()
    }

    fn stops(fx: &[Effect]) -> usize {
        fx.iter()
            .filter(|e| matches!(e, Effect::StopSpeaking))
            .count()
    }

    /// A coordinator in `Thinking` on turn 1, with `REPLY` spoken so far.
    fn mid_reply() -> Coordinator {
        let mut c = Coordinator::new("Manj");
        let fx = c.step(Event::Utterance("tell me a story".into()));
        assert_eq!(think_turn(&fx), Some(1));
        c.step(Event::BrainSpeech {
            turn: 1,
            text: REPLY.into(),
        });
        assert_eq!(c.mode(), Mode::Thinking);
        c
    }

    #[test]
    fn a_late_piece_of_an_abandoned_turn_is_not_spoken() {
        let mut c = mid_reply();
        let fx = c.step(Event::Interrupted);
        assert_eq!(stops(&fx), 1);
        assert_eq!(c.mode(), Mode::Listening);
        let fx = c.step(Event::BrainSpeech {
            turn: 1,
            text: "And then the light went out.".into(),
        });
        assert!(fx.is_empty(), "{fx:?}");
    }

    #[test]
    fn a_late_action_of_an_abandoned_turn_is_not_dispatched() {
        let mut c = mid_reply();
        c.step(Event::Interrupted);
        let fx = c.step(Event::BrainAction {
            turn: 1,
            action: Action::new("show_news", json!({})),
        });
        assert!(fx.is_empty(), "{fx:?}");
    }

    #[test]
    fn a_late_done_of_an_abandoned_turn_changes_nothing() {
        let mut c = mid_reply();
        c.step(Event::Interrupted);
        let fx = c.step(Event::BrainDone { turn: 1 });
        assert!(fx.is_empty(), "{fx:?}");
        assert_eq!(c.mode(), Mode::Listening);
        let (_, _, history) =
            think_of(&c.step(Event::Utterance("what time is it".into()))).unwrap();
        assert_eq!(
            history,
            vec![Turn {
                role: Role::User,
                text: "tell me a story".into()
            }],
            "no assistant entry for the abandoned turn"
        );
    }

    #[test]
    fn the_words_after_an_interruption_become_the_next_request() {
        let mut c = mid_reply();
        c.step(Event::Interrupted);
        let fx = c.step(Event::Utterance("what time is it in Lisbon".into()));
        assert_eq!(think_turn(&fx), Some(2));
        assert!(fx.contains(&Effect::Heard("what time is it in Lisbon".into())));
        assert_eq!(c.mode(), Mode::Thinking);
        // The new turn's reply is spoken as usual.
        let fx = c.step(Event::BrainSpeech {
            turn: 2,
            text: "It's nine.".into(),
        });
        assert_eq!(spoken(&fx), vec!["It's nine."]);
    }

    #[test]
    fn an_interruption_with_no_words_returns_to_idle_after_the_listen_timeout() {
        let mut c = mid_reply();
        let fx = c.step(Event::Interrupted);
        let id = timer_of(&fx, Timer::Listen).expect("listen timer");
        let fx = c.step(Event::Timeout {
            timer: Timer::Listen,
            id,
        });
        assert!(spoken(&fx).is_empty());
        assert_eq!(c.mode(), Mode::Idle);
    }

    /// A coordinator in `FollowUp` after turn 1 finished; returns it with the follow-up timer.
    fn finished_turn() -> (Coordinator, u64) {
        let mut c = Coordinator::new("Manj");
        c.step(Event::Utterance("news".into()));
        let id = timer_of(&c.step(Event::BrainDone { turn: 1 }), Timer::FollowUp).unwrap();
        assert_eq!(c.mode(), Mode::FollowUp);
        (c, id)
    }

    /// Turn 1 was retired: its late result updates the screen but says and starts nothing.
    fn assert_turn_1_retired(c: &mut Coordinator) {
        let fx = c.step(Event::ActionDone {
            output: news_output(),
            depth: 0,
            turn: 1,
        });
        assert!(
            fx.iter()
                .any(|e| matches!(e, Effect::Screen(v) if v.panels.len() == 1)),
            "{fx:?}"
        );
        assert!(spoken(&fx).is_empty(), "{fx:?}");
        assert!(dispatched(&fx).is_empty(), "{fx:?}");
        assert!(c
            .step(Event::ActionFailed {
                turn: 1,
                message: "There's no story number nine on screen.".into(),
            })
            .is_empty());
    }

    #[test]
    fn interrupted_outside_thinking_only_stops_the_voice() {
        // Idle (turn 1 finished, follow-up window closed).
        let (mut c, id) = finished_turn();
        c.step(Event::Timeout {
            timer: Timer::FollowUp,
            id,
        });
        assert_eq!(c.mode(), Mode::Idle);
        assert_eq!(c.step(Event::Interrupted), vec![Effect::StopSpeaking]);
        assert_eq!(c.mode(), Mode::Idle);
        assert_turn_1_retired(&mut c);

        // Listening (woken after turn 1): the listen timer starts again, so the words that
        // follow aren't cut off.
        let (mut c, _) = finished_turn();
        let old = timer_of(&c.step(Event::Wake { hour: 9 }), Timer::Listen).unwrap();
        assert_eq!(c.mode(), Mode::Listening);
        let fx = c.step(Event::Interrupted);
        assert_eq!(stops(&fx), 1);
        assert!(think_of(&fx).is_none() && spoken(&fx).is_empty());
        assert!(!fx.iter().any(|e| matches!(e, Effect::Status(_))));
        let new = timer_of(&fx, Timer::Listen).expect("listen timer restarted");
        assert_ne!(new, old);
        c.step(Event::Timeout {
            timer: Timer::Listen,
            id: old,
        });
        assert_eq!(c.mode(), Mode::Listening, "the old timer is stale");
        assert_turn_1_retired(&mut c);

        // FollowUp: the follow-up timer starts again.
        let (mut c, old) = finished_turn();
        let fx = c.step(Event::Interrupted);
        assert_eq!(stops(&fx), 1);
        assert!(think_of(&fx).is_none() && spoken(&fx).is_empty());
        assert!(!fx.iter().any(|e| matches!(e, Effect::Status(_))));
        let new = timer_of(&fx, Timer::FollowUp).expect("follow-up timer restarted");
        assert_ne!(new, old);
        assert_eq!(c.mode(), Mode::FollowUp);
        assert_turn_1_retired(&mut c);

        // MicOff.
        let (mut c, _) = finished_turn();
        c.step(Event::Utterance("stop listening".into()));
        assert_eq!(c.step(Event::Interrupted), vec![Effect::StopSpeaking]);
        assert_eq!(c.mode(), Mode::MicOff);
        assert_turn_1_retired(&mut c);
    }

    #[test]
    fn after_being_talked_over_in_follow_up_a_late_action_result_says_nothing() {
        let mut c = Coordinator::new("Manj");
        c.step(Event::Utterance("bring me the news".into()));
        c.step(Event::BrainSpeech {
            turn: 1,
            text: "Here you are.".into(),
        });
        c.step(Event::BrainAction {
            turn: 1,
            action: Action::new("show_news", json!({})),
        });
        c.step(Event::BrainDone { turn: 1 });
        assert_eq!(c.mode(), Mode::FollowUp);
        c.step(Event::Interrupted);
        assert_eq!(c.mode(), Mode::FollowUp);
        let fx = c.step(Event::ActionDone {
            output: news_output(),
            depth: 0,
            turn: 1,
        });
        assert!(fx
            .iter()
            .any(|e| matches!(e, Effect::Screen(v) if v.panels.len() == 1)));
        assert_eq!(c.screen().card(1).unwrap().title, "Monsoon arrives");
        assert!(spoken(&fx).is_empty(), "{fx:?}");
        assert!(dispatched(&fx).is_empty(), "{fx:?}");
        // The reply already remembered stays in history.
        let (_, _, history) = think_of(&c.step(Event::Utterance("open one".into()))).unwrap();
        assert_eq!(
            history,
            vec![
                Turn {
                    role: Role::User,
                    text: "bring me the news".into()
                },
                Turn {
                    role: Role::Assistant,
                    text: "Here you are.".into()
                },
            ]
        );
    }

    #[test]
    fn with_talk_over_on_an_utterance_while_thinking_abandons_the_turn_and_becomes_the_request() {
        let mut c = mid_reply();
        c.set_talk_over(true);
        let fx = c.step(Event::Utterance("what time is it in Lisbon".into()));
        assert!(fx.contains(&Effect::StopSpeaking));
        assert_eq!(think_turn(&fx), Some(2));
        assert_eq!(c.mode(), Mode::Thinking);
        // Turn 1 is gone.
        assert!(c
            .step(Event::BrainSpeech {
                turn: 1,
                text: "more".into()
            })
            .is_empty());
        assert!(c.step(Event::BrainDone { turn: 1 }).is_empty());
        assert_eq!(c.mode(), Mode::Thinking);
        // A typed line while thinking stays ignored with talk-over on.
        assert!(c.step(Event::Typed("and the weather".into())).is_empty());
    }

    #[test]
    fn with_talk_over_on_georges_own_words_while_thinking_are_dropped_and_the_turn_goes_on() {
        let mut c = mid_reply();
        c.set_talk_over(true);
        let fx = c.step(Event::Utterance(
            "climbed the long stairs every evening".into(),
        ));
        assert_eq!(fx, vec![Effect::OwnVoiceDropped]);
        assert_eq!(c.mode(), Mode::Thinking);
        assert_eq!(
            spoken(&c.step(Event::BrainSpeech {
                turn: 1,
                text: "The end.".into()
            })),
            vec!["The end."]
        );
    }

    #[test]
    fn with_talk_over_off_an_utterance_while_thinking_is_ignored() {
        let mut c = mid_reply();
        assert!(c
            .step(Event::Utterance("what time is it in Lisbon".into()))
            .is_empty());
        assert_eq!(c.mode(), Mode::Thinking);
        c.set_talk_over(true);
        c.set_talk_over(false);
        assert!(c
            .step(Event::Utterance("what time is it in Lisbon".into()))
            .is_empty());
        assert_eq!(
            spoken(&c.step(Event::BrainSpeech {
                turn: 1,
                text: "The end.".into()
            })),
            vec!["The end."],
            "turn 1 is still current"
        );
    }

    #[test]
    fn a_failure_of_an_abandoned_turn_says_nothing() {
        let mut c = mid_reply();
        c.step(Event::Interrupted);
        let fx = c.step(Event::BrainFailed { turn: 1 });
        assert!(fx.is_empty(), "{fx:?}");
        assert_eq!(c.mode(), Mode::Listening);
    }

    #[test]
    fn turn_zero_and_unknown_turns_never_match_a_brain_event() {
        let mut c = Coordinator::new("Manj");
        assert!(c
            .step(Event::BrainSpeech {
                turn: 0,
                text: "x".into()
            })
            .is_empty());
        assert!(c.step(Event::BrainFailed { turn: 0 }).is_empty());
        c.step(Event::Utterance("news".into()));
        assert!(c
            .step(Event::BrainSpeech {
                turn: 2,
                text: "x".into()
            })
            .is_empty());
        assert!(c.step(Event::BrainDone { turn: 0 }).is_empty());
        assert_eq!(c.mode(), Mode::Thinking);
    }

    #[test]
    fn is_own_voice_matches_georges_words_in_order() {
        let table: &[(&str, &str, bool)] = &[
            // The brief's table.
            (REPLY, "climbed the long stairs every evening", true),
            (REPLY, "the long stairs every evening to light", true),
            (REPLY, "keeper climbed the stares every evening", true),
            (REPLY, "stop", false),
            (REPLY, "what time is it in Lisbon", false),
            (REPLY, "tell me about the lamp", false),
            ("", "climbed the long stairs every evening", false),
            // Order matters: the same words reversed are not a long run in order.
            (REPLY, "evening every stairs long the climbed", false),
            // Case and punctuation are ignored.
            (REPLY, "CLIMBED, the long... stairs!", true),
            // Exactly 70%: 7 of 10 heard words in order.
            (
                REPLY,
                "keeper climbed the long stairs every evening one two three",
                true,
            ),
            // Just under: 6 of 9 is 66%.
            (
                REPLY,
                "keeper climbed the long stairs every one two three",
                false,
            ),
            // Apostrophes are deleted, not split on: "it's" is "its" (either spelling).
            ("It's twenty-one degrees.", "its twenty one degrees", true),
            ("Its twenty one degrees.", "it’s twenty-one", true),
            ("It's twenty-one degrees.", "it is twenty one", false),
            // Hyphens and other punctuation split words; digits are words.
            ("Turn left in 3.5 kilometres.", "in 3 5 kilometres", true),
            // Digits are not spelled-out numbers: "three point five" is not "3.5".
            (
                "Turn left in 3.5 kilometres.",
                "three point five kilometres",
                false,
            ),
            // Letters beyond ASCII are letters, lower-cased.
            ("Café Müller opens at nine.", "CAFÉ MÜLLER opens", true),
            // Nothing but punctuation is no words.
            (REPLY, "... !", false),
            // R23(b): one word is George's own when he said it anywhere.
            (REPLY, "lamp", true),
            (REPLY, "Lamp!", true),
            ("Goodbye for now, Manj.", "goodbye", true),
            ("", "lamp", false),
            // R23(a): the matched words must sit together. Request words scattered through a
            // long reply are not an echo...
            (NEWS_REPLY, "what is the weather tomorrow", false),
            (NEWS_REPLY, "open the first article", false),
            (NEWS_REPLY, "open the weather", false),
            (NEWS_REPLY, "tell me more", false),
            (NEWS_REPLY, "show me the news", false),
            // ...but a stretch lifted from its middle is, also with one word misheard or one
            // word missing.
            (NEWS_REPLY, "analysts expect banking shares to lead", true),
            (NEWS_REPLY, "analysts expect banking chairs to lead", true),
            (NEWS_REPLY, "analysts expect shares to lead", true),
            (NEWS_REPLY, "heavy rain is likely", true),
            // A heard longer than spoken is fine (no panic), judged the same way.
            (
                "Good evening.",
                "good evening manj how can i help you today please",
                false,
            ),
            ("Good evening, Manj.", "good evening manj", true),
        ];
        for (spoken, heard, want) in table {
            assert_eq!(
                is_own_voice(heard, spoken),
                *want,
                "heard {heard:?} in {spoken:?}"
            );
        }
    }

    #[test]
    fn georges_own_words_after_an_interruption_are_dropped_and_not_sent() {
        let mut c = Coordinator::new("Manj");
        c.step(Event::Utterance("tell me a story".into()));
        c.step(Event::BrainSpeech {
            turn: 1,
            text: "The old keeper climbed the long stairs".into(),
        });
        c.step(Event::BrainSpeech {
            turn: 1,
            text: "every evening to light the lamp.".into(),
        });
        c.step(Event::Interrupted);
        let fx = c.step(Event::Utterance(
            "the long stairs every evening to light".into(),
        ));
        assert!(think_of(&fx).is_none());
        assert!(!fx.iter().any(|e| matches!(e, Effect::Heard(_))));
        assert_eq!(dropped(&fx), 1);
        assert_eq!(c.mode(), Mode::FollowUp);
        assert!(timer_of(&fx, Timer::FollowUp).is_some());
    }

    #[test]
    fn a_real_request_after_an_interruption_is_still_taken() {
        let mut c = mid_reply();
        c.step(Event::Interrupted);
        let fx = c.step(Event::Utterance("tell me about the lamp".into()));
        assert_eq!(dropped(&fx), 0);
        assert_eq!(think_turn(&fx), Some(2));
    }

    #[test]
    fn own_voice_is_only_checked_straight_after_an_interruption() {
        let mut c = mid_reply();
        c.step(Event::BrainDone { turn: 1 });
        assert_eq!(c.mode(), Mode::FollowUp);
        // No interruption: the same words, said as a request, are taken.
        let fx = c.step(Event::Utterance(
            "climbed the long stairs every evening".into(),
        ));
        assert_eq!(dropped(&fx), 0);
        assert_eq!(think_turn(&fx), Some(2));
    }

    #[test]
    fn the_greeting_cut_off_by_itself_is_dropped() {
        let mut c = Coordinator::new("Manj");
        c.step(Event::Wake { hour: 20 });
        c.step(Event::Interrupted);
        let fx = c.step(Event::Utterance("good evening manj how can i help".into()));
        assert!(think_of(&fx).is_none());
        assert_eq!(dropped(&fx), 1);
        assert_eq!(c.mode(), Mode::FollowUp);
    }

    #[test]
    fn a_reply_still_being_spoken_after_done_is_dropped_then_a_real_request_is_taken() {
        let mut c = mid_reply();
        c.step(Event::BrainDone { turn: 1 });
        assert_eq!(c.mode(), Mode::FollowUp);
        c.step(Event::Interrupted);
        let fx = c.step(Event::Utterance("every evening to light the lamp".into()));
        assert!(think_of(&fx).is_none());
        assert_eq!(dropped(&fx), 1);
        assert_eq!(c.mode(), Mode::FollowUp);
        let fx = c.step(Event::Utterance("what time is it in Lisbon".into()));
        assert_eq!(think_turn(&fx), Some(2));
    }

    #[test]
    fn an_actions_speech_cut_off_by_itself_is_dropped() {
        let mut c = Coordinator::new("Manj");
        c.step(Event::Utterance("bring me the news".into()));
        c.step(Event::BrainAction {
            turn: 1,
            action: Action::new("show_news", json!({})),
        });
        c.step(Event::BrainDone { turn: 1 });
        let fx = c.step(Event::ActionDone {
            output: news_output(),
            depth: 0,
            turn: 1,
        });
        assert_eq!(spoken(&fx), vec!["Here is today's news."]);
        c.step(Event::Interrupted);
        let fx = c.step(Event::Utterance("here is today's news".into()));
        assert!(think_of(&fx).is_none());
        assert_eq!(dropped(&fx), 1);
    }

    #[test]
    fn an_apology_cut_off_by_itself_is_dropped() {
        let mut c = Coordinator::new("Manj");
        c.step(Event::Utterance("news".into()));
        c.step(Event::BrainFailed { turn: 1 });
        assert_eq!(c.mode(), Mode::Idle);
        c.step(Event::Interrupted);
        let fx = c.step(Event::Utterance("sorry i can't reach my brain".into()));
        assert!(think_of(&fx).is_none());
        assert_eq!(dropped(&fx), 1);
        assert_eq!(c.mode(), Mode::Idle, "idle stays idle");
    }

    #[test]
    fn one_unrelated_utterance_disarms_the_check() {
        // Every non-empty request resets what George has said, so the check being disarmed
        // shows only after an utterance that is not a request: a dropped one, or silence.
        let mut c = mid_reply();
        c.step(Event::BrainDone { turn: 1 });
        c.step(Event::Interrupted);
        assert_eq!(
            dropped(&c.step(Event::Utterance(
                "climbed the long stairs every evening".into()
            ))),
            1
        );
        // The very next utterance is not checked, even if it is George's words.
        let fx = c.step(Event::Utterance(
            "climbed the long stairs every evening".into(),
        ));
        assert_eq!(dropped(&fx), 0);
        assert_eq!(think_turn(&fx), Some(2));

        let mut c = mid_reply();
        c.step(Event::BrainDone { turn: 1 });
        c.step(Event::Interrupted);
        c.step(Event::Utterance("  ".into()));
        let fx = c.step(Event::Utterance(
            "climbed the long stairs every evening".into(),
        ));
        assert_eq!(dropped(&fx), 0);
        assert_eq!(think_turn(&fx), Some(2));
    }

    #[test]
    fn a_tap_or_a_typed_line_disarms_the_check() {
        // Tap.
        let mut c = Coordinator::new("Manj");
        c.step(Event::Wake { hour: 20 });
        c.step(Event::Interrupted);
        c.step(Event::Tap { hour: 20 });
        // The tap no longer greets (once per run), so George's words come from a line he
        // speaks afterwards: only the tap's disarm stops the echo check from dropping it.
        c.step(Event::SpokeLocally(
            "the lighthouse keeper fed the cat at dusk".into(),
        ));
        let fx = c.step(Event::Utterance(
            "the lighthouse keeper fed the cat at dusk".into(),
        ));
        assert_eq!(dropped(&fx), 0);
        assert!(think_of(&fx).is_some());

        // Typed (even an empty line).
        let mut c = mid_reply();
        c.step(Event::BrainDone { turn: 1 });
        c.step(Event::Interrupted);
        c.step(Event::Typed("  ".into()));
        let fx = c.step(Event::Utterance(
            "climbed the long stairs every evening".into(),
        ));
        assert_eq!(dropped(&fx), 0);
        assert!(think_of(&fx).is_some());
    }

    #[test]
    fn a_timeout_to_idle_disarms_the_check() {
        // Interrupted while listening, then nothing said until the listen timer ends it.
        let mut c = mid_reply();
        let id = timer_of(&c.step(Event::Interrupted), Timer::Listen).expect("listen timer");
        c.step(Event::Timeout {
            timer: Timer::Listen,
            id,
        });
        assert_eq!(c.mode(), Mode::Idle);
        // No stale arm: George's old words, heard later, are not checked (and not dropped).
        let fx = c.step(Event::Utterance(
            "climbed the long stairs every evening".into(),
        ));
        assert_eq!(dropped(&fx), 0);
        assert!(think_of(&fx).is_some());

        // The same from the follow-up window.
        let mut c = mid_reply();
        c.step(Event::BrainDone { turn: 1 });
        let id = timer_of(&c.step(Event::Interrupted), Timer::FollowUp).expect("follow-up timer");
        c.step(Event::Timeout {
            timer: Timer::FollowUp,
            id,
        });
        assert_eq!(c.mode(), Mode::Idle);
        let fx = c.step(Event::Utterance(
            "climbed the long stairs every evening".into(),
        ));
        assert_eq!(dropped(&fx), 0);
        assert!(think_of(&fx).is_some());
    }

    #[test]
    fn a_typed_line_is_never_checked_for_own_voice() {
        let mut c = mid_reply();
        c.step(Event::BrainDone { turn: 1 });
        c.step(Event::Interrupted);
        let fx = c.step(Event::Typed("climbed the long stairs every evening".into()));
        assert_eq!(dropped(&fx), 0);
        assert_eq!(think_turn(&fx), Some(2));
    }

    #[test]
    fn a_real_request_after_an_interruption_in_follow_up_is_taken() {
        let mut c = mid_reply();
        c.step(Event::BrainDone { turn: 1 });
        c.step(Event::Interrupted);
        let fx = c.step(Event::Utterance("what time is it in Lisbon".into()));
        assert_eq!(dropped(&fx), 0);
        assert!(fx.contains(&Effect::Heard("what time is it in Lisbon".into())));
        assert_eq!(think_turn(&fx), Some(2));
    }

    #[test]
    fn a_new_request_resets_what_george_has_said() {
        let mut c = mid_reply();
        c.step(Event::BrainDone { turn: 1 });
        c.step(Event::Utterance("and then".into()));
        c.step(Event::BrainSpeech {
            turn: 2,
            text: "Nothing more happened.".into(),
        });
        c.step(Event::BrainDone { turn: 2 });
        c.step(Event::Interrupted);
        // Words of the older reply are not George's latest: taken as a request.
        let fx = c.step(Event::Utterance(
            "climbed the long stairs every evening".into(),
        ));
        assert_eq!(dropped(&fx), 0);
        assert_eq!(think_turn(&fx), Some(3));
        // A local command resets it too.
        let mut c = mid_reply();
        c.step(Event::BrainDone { turn: 1 });
        c.step(Event::Utterance("clear the screen".into()));
        c.step(Event::Interrupted);
        let fx = c.step(Event::Utterance(
            "climbed the long stairs every evening".into(),
        ));
        assert_eq!(dropped(&fx), 0);
    }

    #[test]
    fn what_george_has_said_is_capped() {
        let mut c = Coordinator::new("Manj");
        c.step(Event::Utterance("tell me a long story".into()));
        c.step(Event::BrainSpeech {
            turn: 1,
            text: "Alpha bravo charlie delta echo.".into(),
        });
        let filler = vec!["word"; OWN_VOICE_MEMORY_WORDS].join(" ");
        c.step(Event::BrainSpeech {
            turn: 1,
            text: filler,
        });
        c.step(Event::BrainDone { turn: 1 });
        c.step(Event::Interrupted);
        // The first words fell out of the last 600.
        let fx = c.step(Event::Utterance("alpha bravo charlie delta echo".into()));
        assert_eq!(dropped(&fx), 0);
        assert!(think_of(&fx).is_some());

        // The last 600 words are kept.
        let mut c = Coordinator::new("Manj");
        c.step(Event::Utterance("tell me a long story".into()));
        let filler = vec!["word"; OWN_VOICE_MEMORY_WORDS - 5].join(" ");
        c.step(Event::BrainSpeech {
            turn: 1,
            text: filler,
        });
        c.step(Event::BrainSpeech {
            turn: 1,
            text: "Alpha bravo charlie delta echo.".into(),
        });
        c.step(Event::BrainDone { turn: 1 });
        c.step(Event::Interrupted);
        let fx = c.step(Event::Utterance("alpha bravo charlie delta echo".into()));
        assert_eq!(dropped(&fx), 1);
    }

    // ── actions of a talked-over turn ────────────────────────────

    #[test]
    fn a_late_action_result_of_an_abandoned_turn_updates_the_screen_but_says_nothing_and_starts_no_follow_up(
    ) {
        let mut c = mid_reply();
        c.step(Event::BrainAction {
            turn: 1,
            action: Action::new("show_news", json!({})),
        });
        c.step(Event::Interrupted);
        let fx = c.step(Event::ActionDone {
            output: news_output(),
            depth: 0,
            turn: 1,
        });
        assert!(fx
            .iter()
            .any(|e| matches!(e, Effect::Screen(v) if v.panels.len() == 1)));
        assert_eq!(c.screen().card(1).unwrap().title, "Monsoon arrives");
        assert!(spoken(&fx).is_empty(), "{fx:?}");
        assert!(dispatched(&fx).is_empty(), "{fx:?}");
    }

    #[test]
    fn a_late_action_failure_of_an_abandoned_turn_says_nothing() {
        let mut c = mid_reply();
        c.step(Event::Interrupted);
        let fx = c.step(Event::ActionFailed {
            turn: 1,
            message: "There's no story number nine on screen.".into(),
        });
        assert!(fx.is_empty(), "{fx:?}");
        // After a newer request the old turn's results are silent too.
        let mut c = mid_reply();
        c.step(Event::BrainDone { turn: 1 });
        c.step(Event::Utterance("what time is it".into()));
        let fx = c.step(Event::ActionFailed {
            turn: 1,
            message: "There's no story number nine on screen.".into(),
        });
        assert!(fx.is_empty(), "{fx:?}");
    }

    #[test]
    fn a_late_action_result_of_a_finished_turn_still_speaks() {
        let mut c = mid_reply();
        c.step(Event::BrainDone { turn: 1 });
        let fx = c.step(Event::ActionDone {
            output: news_output(),
            depth: 0,
            turn: 1,
        });
        assert_eq!(spoken(&fx), vec!["Here is today's news."]);
        assert!(fx.contains(&Effect::Dispatch {
            action: Action::new("play_live_tv", json!({})),
            depth: 1,
            turn: 1
        }));
    }

    #[test]
    fn a_video_skip_belongs_to_the_current_turn() {
        let mut c = mid_reply();
        let fx = c.step(Event::VideoFailed);
        assert!(fx.contains(&Effect::Dispatch {
            action: Action::new("next_channel", json!({})),
            depth: 1,
            turn: 1
        }));
        c.step(Event::Interrupted);
        let fx = c.step(Event::VideoFailed);
        assert!(fx.contains(&Effect::Dispatch {
            action: Action::new("next_channel", json!({})),
            depth: 1,
            turn: 0
        }));
        // With no current turn, the skip's own result still speaks.
        let fx = c.step(Event::ActionDone {
            output: news_output(),
            depth: 1,
            turn: 0,
        });
        assert_eq!(spoken(&fx), vec!["Here is today's news."]);
    }

    // ── fix round 1: words spoken outside the coordinator; R23 ───

    #[test]
    fn the_news_reply_is_long_enough() {
        assert!(voice_words(NEWS_REPLY).len() >= 100);
    }

    #[test]
    fn spoken_locally_in_follow_up_then_its_echo_is_dropped() {
        let (mut c, _) = finished_turn();
        assert!(c
            .step(Event::SpokeLocally("Moved to the Recycle Bin.".into()))
            .is_empty());
        assert_eq!(c.mode(), Mode::FollowUp);
        c.step(Event::Interrupted);
        let fx = c.step(Event::Utterance("moved to the recycle bin".into()));
        assert!(think_of(&fx).is_none(), "{fx:?}");
        assert_eq!(dropped(&fx), 1);
        assert_eq!(c.mode(), Mode::FollowUp);
    }

    #[test]
    fn spoken_locally_in_idle_then_its_echo_is_dropped() {
        let mut c = Coordinator::new("Manj");
        assert!(c
            .step(Event::SpokeLocally(
                "The Board has a new headline: monsoon arrives early.".into()
            ))
            .is_empty());
        c.step(Event::Interrupted);
        let fx = c.step(Event::Utterance(
            "a new headline monsoon arrives early".into(),
        ));
        assert!(think_of(&fx).is_none(), "{fx:?}");
        assert_eq!(dropped(&fx), 1);
        assert_eq!(c.mode(), Mode::Idle);
    }

    #[test]
    fn a_new_request_still_resets_what_was_spoken_locally() {
        let mut c = Coordinator::new("Manj");
        c.step(Event::SpokeLocally("Moved to the Recycle Bin.".into()));
        c.step(Event::Utterance("what time is it".into()));
        c.step(Event::BrainDone { turn: 1 });
        c.step(Event::Interrupted);
        let fx = c.step(Event::Utterance("moved to the recycle bin".into()));
        assert_eq!(dropped(&fx), 0);
        assert_eq!(think_turn(&fx), Some(2));
    }

    #[test]
    fn spoken_locally_never_produces_a_speak_and_changes_nothing() {
        let line = || Event::SpokeLocally("Moved to the Recycle Bin.".into());
        // Every mode: no effect at all, no mode change.
        let mut c = Coordinator::new("Manj");
        assert!(c.step(line()).is_empty());
        assert_eq!(c.mode(), Mode::Idle);
        c.step(Event::Wake { hour: 9 });
        assert!(c.step(line()).is_empty());
        assert_eq!(c.mode(), Mode::Listening);
        let (mut c, id) = finished_turn();
        assert!(c.step(line()).is_empty());
        assert_eq!(c.mode(), Mode::FollowUp);
        c.step(Event::Timeout {
            timer: Timer::FollowUp,
            id,
        });
        assert_eq!(c.mode(), Mode::Idle, "the follow-up timer was not replaced");
        let mut c = Coordinator::new("Manj");
        c.step(Event::Utterance("stop listening".into()));
        assert!(c.step(line()).is_empty());
        assert_eq!(c.mode(), Mode::MicOff);

        // Thinking: the turn stays current.
        let mut c = mid_reply();
        assert!(c.step(line()).is_empty());
        assert_eq!(c.mode(), Mode::Thinking);
        assert_eq!(
            spoken(&c.step(Event::BrainSpeech {
                turn: 1,
                text: "The end.".into()
            })),
            vec!["The end."]
        );

        // It neither disarms the check nor resets what George said before it.
        let mut c = mid_reply();
        c.step(Event::BrainDone { turn: 1 });
        c.step(Event::Interrupted);
        c.step(line());
        let fx = c.step(Event::Utterance(
            "climbed the long stairs every evening".into(),
        ));
        assert_eq!(dropped(&fx), 1);
    }

    #[test]
    fn a_one_word_echo_after_an_interruption_is_dropped() {
        let mut c = mid_reply();
        c.step(Event::BrainDone { turn: 1 });
        c.step(Event::Interrupted);
        let fx = c.step(Event::Utterance("Lamp.".into()));
        assert!(think_of(&fx).is_none(), "{fx:?}");
        assert_eq!(dropped(&fx), 1);
    }

    #[test]
    fn stop_after_an_interruption_is_still_the_command_when_george_did_not_say_it() {
        let mut c = mid_reply();
        c.step(Event::BrainDone { turn: 1 });
        c.step(Event::Interrupted);
        let fx = c.step(Event::Utterance("stop".into()));
        assert_eq!(dropped(&fx), 0);
        assert!(fx.contains(&Effect::Heard("stop".into())));
        assert!(fx.contains(&Effect::StopSpeaking));
        assert!(think_of(&fx).is_none());
        assert_eq!(c.mode(), Mode::FollowUp);
    }

    #[test]
    fn an_echoed_goodbye_that_george_said_is_dropped_and_does_not_quit() {
        let mut c = Coordinator::new("Manj");
        c.step(Event::Utterance("thanks, that's all".into()));
        c.step(Event::BrainSpeech {
            turn: 1,
            text: "Goodbye for now, Manj.".into(),
        });
        c.step(Event::BrainDone { turn: 1 });
        c.step(Event::Interrupted);
        let fx = c.step(Event::Utterance("goodbye".into()));
        assert_eq!(dropped(&fx), 1);
        assert!(!fx.contains(&Effect::Quit), "{fx:?}");
        assert!(spoken(&fx).is_empty());
    }

    #[test]
    fn without_an_interruption_one_word_goes_through_as_today() {
        let mut c = mid_reply();
        c.step(Event::BrainDone { turn: 1 });
        let fx = c.step(Event::Utterance("lamp".into()));
        assert_eq!(dropped(&fx), 0);
        assert_eq!(think_turn(&fx), Some(2));
    }

    #[test]
    fn a_follow_up_question_over_a_long_reply_is_taken() {
        for request in [
            "what is the weather tomorrow",
            "open the first article",
            "open the weather",
        ] {
            let mut c = Coordinator::new("Manj");
            c.step(Event::Utterance("bring me the news".into()));
            c.step(Event::BrainSpeech {
                turn: 1,
                text: NEWS_REPLY.into(),
            });
            c.step(Event::Interrupted);
            let fx = c.step(Event::Utterance(request.into()));
            assert_eq!(dropped(&fx), 0, "{request}");
            assert_eq!(think_turn(&fx), Some(2), "{request}");
        }
    }

    #[test]
    fn talk_over_event_turns_talk_over_on_and_off() {
        let mut c = mid_reply();
        assert!(c.step(Event::TalkOver(true)).is_empty());
        let fx = c.step(Event::Utterance("what time is it in Lisbon".into()));
        assert_eq!(
            think_turn(&fx),
            Some(2),
            "on: the utterance became the request"
        );
        let mut c = mid_reply();
        c.step(Event::TalkOver(true));
        assert!(c.step(Event::TalkOver(false)).is_empty());
        assert!(c
            .step(Event::Utterance("what time is it in Lisbon".into()))
            .is_empty());
        assert_eq!(
            spoken(&c.step(Event::BrainSpeech {
                turn: 1,
                text: "The end.".into()
            })),
            vec!["The end."],
            "off: ignored while thinking, turn 1 goes on"
        );
    }

    #[test]
    fn talk_over_event_changes_nothing_else() {
        let line = Event::TalkOver;
        for on in [true, false] {
            // Idle and listening: no effect, no mode change.
            let mut c = Coordinator::new("Manj");
            assert!(c.step(line(on)).is_empty());
            assert_eq!(c.mode(), Mode::Idle);
            c.step(Event::Wake { hour: 9 });
            assert!(c.step(line(on)).is_empty());
            assert_eq!(c.mode(), Mode::Listening);
            // Thinking: the turn stays current.
            let mut c = mid_reply();
            assert!(c.step(line(on)).is_empty());
            assert_eq!(c.mode(), Mode::Thinking);
            assert_eq!(
                spoken(&c.step(Event::BrainSpeech {
                    turn: 1,
                    text: "More.".into()
                })),
                vec!["More."]
            );
            // Follow-up: the timer is not replaced.
            let (mut c, id) = finished_turn();
            assert!(c.step(line(on)).is_empty());
            assert_eq!(c.mode(), Mode::FollowUp);
            c.step(Event::Timeout {
                timer: Timer::FollowUp,
                id,
            });
            assert_eq!(c.mode(), Mode::Idle, "the follow-up timer was not replaced");
            // Mic off stays off.
            let mut c = Coordinator::new("Manj");
            c.step(Event::Utterance("stop listening".into()));
            assert!(c.step(line(on)).is_empty());
            assert_eq!(c.mode(), Mode::MicOff);
        }
    }

    #[test]
    fn talk_over_event_does_not_disarm_the_own_voice_check() {
        let (mut c, _) = finished_turn();
        c.step(Event::SpokeLocally("Moved to the Recycle Bin.".into()));
        c.step(Event::Interrupted);
        c.step(Event::TalkOver(true));
        c.step(Event::TalkOver(false));
        let fx = c.step(Event::Utterance("moved to the recycle bin".into()));
        assert!(think_of(&fx).is_none(), "{fx:?}");
        assert_eq!(dropped(&fx), 1, "still armed after TalkOver");
    }
}
