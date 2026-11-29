//! The real bridge and `fake-helper`, driven through the `HearingRouter` the way the app drives
//! them (R28): the reader thread routes `interrupted` and `heard` itself, synchronously, into one
//! channel to the "coordinator"; everything else is applied from the test's thread.

use std::path::Path;
use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use jarvis_core::coordinator::Mode;
use jarvis_core::Speaks;
use jarvis_helper::hearing::Update;
use jarvis_helper::link::is_fatal_before_ready;
use jarvis_helper::{spawn, HearingRouter, HelperSettings, HelperVoice, LinkEvent, Running};
use jarvis_helper::{ListenSettings, TalkOverSettings};

const WAIT: Duration = Duration::from_secs(10);
const QUIET: Duration = Duration::from_millis(300);
const FAKE: &str = env!("CARGO_BIN_EXE_fake-helper");

/// What reached the "coordinator", in the order it arrived.
#[derive(Debug, Clone, PartialEq)]
enum Core {
    Interrupted,
    Utterance { text: String, may_decide: bool },
    TalkOver(bool),
}

/// The app's side: the router, the current helper's voice and what was applied to the ears.
struct App {
    router: HearingRouter,
    voice: Option<Arc<HelperVoice>>,
    ears_command: bool,
    ears_wake: bool,
    mic: bool,
    core: Sender<Core>,
}

impl App {
    /// Apply an update as the app does, while the lock is held.
    fn apply(&mut self, u: Update) {
        if let Some(v) = u.ears_command {
            self.ears_command = v;
        }
        if let Some(v) = u.ears_wake {
            self.ears_wake = v;
        }
        if let Some(v) = u.mic {
            self.mic = v;
        }
        if let (Some(on), Some(voice)) = (u.helper_listen, &self.voice) {
            voice.listen(on);
        }
        if let Some(on) = u.talk_over {
            self.core.send(Core::TalkOver(on)).unwrap();
        }
    }
}

type Shared = Arc<Mutex<App>>;

fn settings() -> HelperSettings {
    HelperSettings {
        voice: "george".into(),
        tts_speed: 1.0,
        model_path: "m".into(),
        voices_path: "v".into(),
        output_device: None,
        first_chunk_max_words: 12,
        listen: Some(ListenSettings {
            enabled: true,
            whisper_path: "w".into(),
            input_device: None,
            vad_threshold: 0.5,
            vad_min_speech_ms: 250,
            vad_pre_roll_ms: 300,
            smart_turn: true,
            end_of_turn_silence_ms: 700,
            max_turn_s: 30,
        }),
        talk_over: TalkOverSettings {
            enabled: true,
            duck_on_speech: true,
            duck_volume: 0.3,
            duck_fade_ms: 80,
            barge_in_after_ms: 300,
            stop_fade_ms: 60,
            resume_if_false_alarm: true,
            resume_fade_ms: 250,
        },
    }
}

struct Rig {
    app: Shared,
    core: Receiver<Core>,
    /// `Ready`'s `listens` (what the app's `wait_ready` sees).
    ready: Receiver<bool>,
    /// Every `Error` and `Ready`, in the order the bridge delivered them.
    startup: Receiver<LinkEvent>,
    /// The update the reader applied on `Closed`.
    closed: Receiver<Update>,
    stderr: Receiver<String>,
    running: Option<Running>,
}

/// Start generation `id` of the fake helper. The callback is what `voice_mode::on_event` does.
fn start(args: &[&str], id: u64) -> Rig {
    let (core_tx, core) = mpsc::channel();
    let mut app = App {
        router: HearingRouter::new(true),
        voice: None,
        ears_command: false,
        ears_wake: false,
        mic: false,
        core: core_tx,
    };
    // the ears are ready with the wake word, JARVIS is idle
    let u = app.router.ears_ready(true);
    app.apply(u);
    let app: Shared = Arc::new(Mutex::new(app));
    let (ready_tx, ready) = mpsc::channel();
    let (startup_tx, startup) = mpsc::channel();
    let (closed_tx, closed) = mpsc::channel();
    let (err_tx, stderr) = mpsc::channel();
    let shared = app.clone();
    let route = move |ev: LinkEvent| match ev {
        LinkEvent::Ready { listens, .. } => drop(ready_tx.send(listens)),
        LinkEvent::Interrupted(_) | LinkEvent::StaleInterrupted(_) => {
            let current = matches!(ev, LinkEvent::Interrupted(_));
            let mut a = shared.lock().unwrap();
            if a.router.interrupted(id, current) {
                a.core.send(Core::Interrupted).unwrap();
            }
        }
        LinkEvent::Heard(text) => {
            let mut a = shared.lock().unwrap();
            if let Some(may_decide) = a.router.heard(id) {
                a.core.send(Core::Utterance { text, may_decide }).unwrap();
            }
        }
        LinkEvent::Closed => {
            let mut a = shared.lock().unwrap();
            let u = a.router.helper_gone(id);
            a.apply(u);
            a.voice = None;
            let _ = closed_tx.send(u);
        }
        LinkEvent::Speaking(_) | LinkEvent::UserSpeaking(_) | LinkEvent::Error { .. } => {}
    };
    let on_event = Box::new(move |ev: LinkEvent| {
        if matches!(ev, LinkEvent::Ready { .. } | LinkEvent::Error { .. }) {
            let _ = startup_tx.send(ev.clone());
        }
        route(ev)
    });
    let running = spawn(
        Path::new(FAKE),
        args,
        &settings(),
        on_event,
        Box::new(move |l| drop(err_tx.send(l))),
    )
    .expect("spawn fake helper");
    Rig {
        app,
        core,
        ready,
        startup,
        closed,
        stderr,
        running: Some(running),
    }
}

impl Rig {
    /// The app's `hand_over`: the helper said `ready`, it is the voice now.
    fn hand_over(&self, id: u64) {
        let listens = self.ready.recv_timeout(WAIT).expect("ready in time");
        let voice = self.running.as_ref().unwrap().voice.clone();
        let mut a = self.app.lock().unwrap();
        a.voice = Some(voice);
        let u = a.router.helper_ready(id, listens);
        a.apply(u);
    }

    /// The coordinator's `Status`.
    fn mode(&self, m: Mode) -> Update {
        let mut a = self.app.lock().unwrap();
        let u = a.router.set_mode(m);
        a.apply(u);
        u
    }

    fn next_core(&self) -> Core {
        self.core.recv_timeout(WAIT).expect("an event for the core")
    }

    fn quiet(&self) {
        assert_eq!(self.core.recv_timeout(QUIET).ok(), None, "nothing more");
    }

    /// Wait for the fake helper to report a `listen` line on stderr.
    fn got_listen(&self, on: bool) {
        let want = format!("fake-helper got listen {}", if on { "on" } else { "off" });
        loop {
            let line = self.stderr.recv_timeout(WAIT).expect("the listen line");
            if line == want {
                return;
            }
        }
    }

    /// The app's `UiEvent::StopSpeaking`: whether the helper is speaking is read before `stop`.
    fn stop_speaking(&self) {
        let voice = self.running.as_ref().unwrap().voice.clone();
        {
            let mut a = self.app.lock().unwrap();
            let speaking = a.voice.as_ref().is_some_and(|v| v.is_speaking());
            if let (true, Some(g)) = (speaking, a.router.helper()) {
                a.router.stopped_while_speaking(g);
            }
        }
        voice.stop();
    }

    fn ears_command(&self) -> bool {
        self.app.lock().unwrap().ears_command
    }
}

#[test]
fn after_a_wake_the_helper_hears_and_the_ears_do_not() {
    let rig = start(&["--listens", "--hear", "open the news"], 1);
    rig.hand_over(1);
    assert_eq!(rig.next_core(), Core::TalkOver(true));
    // idle: the helper is not told to listen; the ears keep the wake word
    {
        let a = rig.app.lock().unwrap();
        assert!(a.ears_wake && !a.ears_command && a.mic);
    }
    rig.quiet();
    // "Hey Jarvis"
    let u = rig.mode(Mode::Listening);
    assert_eq!(u.helper_listen, Some(true));
    assert!(!rig.ears_command(), "the ears' command listening is off");
    rig.got_listen(true);
    assert_eq!(
        rig.next_core(),
        Core::Utterance {
            text: "open the news".into(),
            may_decide: true
        }
    );
    rig.quiet();
    // a status that changes nothing for the helper sends no second `listen`
    assert_eq!(rig.mode(Mode::FollowUp).helper_listen, None);
    assert_eq!(rig.mode(Mode::Listening).helper_listen, None);
    rig.quiet();
}

#[test]
fn the_first_heard_after_an_interruption_may_not_decide() {
    let rig = start(&["--listens", "--hear", "approve", "--interrupt-on-say"], 1);
    rig.hand_over(1);
    assert_eq!(rig.next_core(), Core::TalkOver(true));
    rig.mode(Mode::Listening);
    rig.got_listen(true);
    assert_eq!(
        rig.next_core(),
        Core::Utterance {
            text: "approve".into(),
            may_decide: true
        }
    );
    // the reply: talk-over keeps the helper listening, no new `listen` line
    assert_eq!(rig.mode(Mode::Thinking).helper_listen, None);
    let voice = rig.running.as_ref().unwrap().voice.clone();
    voice.speak("Here is the news.");
    // `interrupted` first, then the words that talked over George, never a decision
    assert_eq!(rig.next_core(), Core::Interrupted);
    assert_eq!(
        rig.next_core(),
        Core::Utterance {
            text: "approve".into(),
            may_decide: false
        }
    );
    rig.quiet();
    // the app's answer to the interruption; the coordinator is listening again
    voice.stop();
    rig.mode(Mode::Listening);
    // idle, then a new wake: the next heard may decide again
    assert_eq!(rig.mode(Mode::Idle).helper_listen, Some(false));
    rig.got_listen(false);
    assert_eq!(rig.mode(Mode::Listening).helper_listen, Some(true));
    rig.got_listen(true);
    assert_eq!(
        rig.next_core(),
        Core::Utterance {
            text: "approve".into(),
            may_decide: true
        }
    );
    rig.quiet();
}

#[test]
fn when_the_helper_dies_the_ears_take_the_command_back_within_one_event() {
    let mut rig = start(&["--listens", "--hear", "open the news"], 1);
    rig.hand_over(1);
    assert_eq!(rig.next_core(), Core::TalkOver(true));
    rig.mode(Mode::Listening);
    assert_eq!(
        rig.next_core(),
        Core::Utterance {
            text: "open the news".into(),
            may_decide: true
        }
    );
    assert!(!rig.ears_command());
    // the helper's pipe closes
    drop(rig.running.take());
    let u = rig.closed.recv_timeout(WAIT).expect("closed in time");
    assert_eq!(
        u.ears_command,
        Some(true),
        "the Closed event itself gives the ears back"
    );
    assert_eq!(u.talk_over, Some(false));
    assert!(rig.ears_command());
    assert_eq!(rig.next_core(), Core::TalkOver(false));
    rig.quiet();
}

#[test]
fn a_helper_that_does_not_listen_leaves_the_hearing_to_the_ears() {
    let rig = start(&["--hear", "never heard"], 1);
    rig.hand_over(1);
    let u = rig.mode(Mode::Listening);
    assert_eq!(
        u.helper_listen, None,
        "no `listen` line for a helper that cannot listen"
    );
    assert!(rig.ears_command());
    rig.quiet();
}

/// Wake, hear one request, then the reply.
fn into_a_reply(rig: &Rig, said: &str) {
    rig.hand_over(1);
    assert_eq!(rig.next_core(), Core::TalkOver(true));
    rig.mode(Mode::Listening);
    rig.got_listen(true);
    assert_eq!(
        rig.next_core(),
        Core::Utterance {
            text: said.into(),
            may_decide: true
        }
    );
    rig.mode(Mode::Thinking);
}

#[test]
fn a_heard_after_a_stale_interruption_may_not_decide_and_nothing_is_passed_on() {
    let rig = start(
        &["--listens", "--hear", "approve", "--interrupt-previous"],
        1,
    );
    into_a_reply(&rig, "approve");
    let voice = rig.running.as_ref().unwrap().voice.clone();
    voice.speak("One."); // turn 0: no interruption
    voice.stop(); // the app moved on (a tap, a local "stop"): turn 1
    voice.speak("Two."); // the helper interrupts turn 0, which is stale now
    assert_eq!(
        rig.next_core(),
        Core::Utterance {
            text: "approve".into(),
            may_decide: false
        },
        "no Interrupted before it: a stale one is not passed on"
    );
    rig.quiet();
    // one heard cleared it
    rig.mode(Mode::Idle);
    rig.got_listen(false);
    rig.mode(Mode::Listening);
    rig.got_listen(true);
    assert_eq!(
        rig.next_core(),
        Core::Utterance {
            text: "approve".into(),
            may_decide: true
        }
    );
    rig.quiet();
}

#[test]
fn a_heard_after_the_app_stopped_george_mid_word_may_not_decide() {
    let rig = start(&["--listens", "--hear", "approve", "--hold-speaking"], 1);
    into_a_reply(&rig, "approve");
    let voice = rig.running.as_ref().unwrap().voice.clone();
    voice.speak("Shall I approve it?");
    let deadline = std::time::Instant::now() + WAIT;
    while !voice.is_speaking() {
        assert!(std::time::Instant::now() < deadline, "speaking in time");
        std::thread::sleep(Duration::from_millis(5));
    }
    rig.stop_speaking();
    rig.mode(Mode::Idle);
    rig.got_listen(false);
    rig.mode(Mode::Listening);
    rig.got_listen(true);
    assert_eq!(
        rig.next_core(),
        Core::Utterance {
            text: "approve".into(),
            may_decide: false
        }
    );
    // a stop while George is quiet holds nothing back
    rig.stop_speaking();
    rig.mode(Mode::Idle);
    rig.mode(Mode::Listening);
    assert_eq!(
        rig.next_core(),
        Core::Utterance {
            text: "approve".into(),
            may_decide: true
        }
    );
    rig.quiet();
}

#[test]
fn a_helper_that_cannot_open_its_microphone_is_kept_and_still_speaks() {
    let rig = start(&["--listens", "--no-mic", "--hold-speaking"], 1);
    // What the app's `wait_ready` sees: the error first, which is not fatal, then `ready`.
    match rig.startup.recv_timeout(WAIT).expect("the error first") {
        LinkEvent::Error { code, .. } => {
            assert_eq!(code, "no_input_device");
            assert!(!is_fatal_before_ready(&code));
        }
        other => panic!("expected the error first, got {other:?}"),
    }
    assert_eq!(
        rig.startup.recv_timeout(WAIT).expect("then ready"),
        LinkEvent::Ready {
            helper_version: "fake".into(),
            listens: false
        }
    );
    rig.hand_over(1);
    // It is the voice: it takes `say`.
    let voice = rig.running.as_ref().unwrap().voice.clone();
    assert!(!voice.listens());
    voice.speak("Good evening.");
    let deadline = std::time::Instant::now() + WAIT;
    while !voice.is_speaking() {
        assert!(std::time::Instant::now() < deadline, "speaking in time");
        std::thread::sleep(Duration::from_millis(5));
    }
    voice.stop();
    // The ears keep the hearing: the wake word now, the command after a wake.
    assert!(rig.app.lock().unwrap().ears_wake);
    let u = rig.mode(Mode::Listening);
    assert_eq!(u.helper_listen, None, "no `listen` line for it");
    assert!(rig.ears_command());
    rig.quiet();
}
