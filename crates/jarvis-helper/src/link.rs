//! The pipe link: a reader thread turns the helper's lines into events, writes go through a
//! queue to one writer thread.

use std::io::{BufRead, BufReader, Read, Write};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{mpsc, Arc, Mutex};
use std::thread;

use jarvis_core::Speaks;

use crate::protocol::{FromHelper, ToHelper};

#[derive(Clone, PartialEq)]
pub enum LinkEvent {
    Ready {
        helper_version: String,
        /// The helper opened a microphone and answers `listen`.
        listens: bool,
    },
    Speaking(bool),
    /// The user started or stopped talking.
    UserSpeaking(bool),
    /// What the user said: one line, never empty. Never log it.
    Heard(String),
    /// The helper stopped the reply `turn` because the user talked over it, and `turn` is the
    /// bridge's current turn.
    Interrupted(u64),
    /// An `interrupted` for a turn that is not the bridge's current one (R25: the app has moved
    /// on). Reported in its place in the order (R31) so that the `heard` after it is known to
    /// follow an interruption; it must not retire the app's newer reply.
    StaleInterrupted(u64),
    Error {
        code: String,
        message: String,
    },
    /// The helper's stdout ended. Emitted exactly once, last.
    Closed,
}

// By hand, not derived: a derived `Debug` would print what the user said if anyone logged a
// `LinkEvent`. `Heard` shows only its length; the others print as the derive would.
impl std::fmt::Debug for LinkEvent {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Ready {
                helper_version,
                listens,
            } => f
                .debug_struct("Ready")
                .field("helper_version", helper_version)
                .field("listens", listens)
                .finish(),
            Self::Speaking(on) => f.debug_tuple("Speaking").field(on).finish(),
            Self::UserSpeaking(on) => f.debug_tuple("UserSpeaking").field(on).finish(),
            Self::Heard(text) => f
                .debug_struct("Heard")
                .field("chars", &text.chars().count())
                .finish(),
            Self::Interrupted(turn) => f.debug_tuple("Interrupted").field(turn).finish(),
            Self::StaleInterrupted(turn) => f.debug_tuple("StaleInterrupted").field(turn).finish(),
            Self::Error { code, message } => f
                .debug_struct("Error")
                .field("code", code)
                .field("message", message)
                .finish(),
            Self::Closed => f.write_str("Closed"),
        }
    }
}

/// When this many messages are waiting unsent (the helper has stopped reading), new `say`
/// messages are dropped. `stop`, `listen` and `shutdown` are always queued.
const MAX_QUEUED_SAY: usize = 256;

/// The `error` code of a helper that cannot open its microphone. It sends it before `ready`,
/// then `ready` with `listens: false`, and still speaks.
pub const NO_INPUT_DEVICE: &str = "no_input_device";

/// Whether an `error` that comes before `ready` means the helper will not become ready (the
/// app then ends it and falls back). True for every code but `no_input_device`: that helper
/// still speaks, the app's ears keep the hearing, and its `ready` follows.
pub fn is_fatal_before_ready(code: &str) -> bool {
    code != NO_INPUT_DEVICE
}

/// The link to the helper. Callers never touch the pipe: `send` only queues a message for the
/// writer thread, which is the only thing that can block on a wedged helper.
pub struct HelperLink {
    queue: Mutex<Option<mpsc::Sender<ToHelper>>>,
    pending: Arc<AtomicUsize>,
    warned: AtomicBool,
    speaking: AtomicBool,
    listens: AtomicBool,
    closed: AtomicBool,
    turns: Mutex<Turns>,
}

/// The reply numbering both sides share: `say` carries `turn`, `stop` starts a new one.
struct Turns {
    /// The turn the next `say` carries.
    current: u64,
    /// Replies numbered below this were interrupted by the user; a `speaking on` for one of
    /// them is stale even before the app's `stop` has bumped `current`.
    interrupted_below: u64,
}

impl HelperLink {
    pub fn start(
        reader: impl Read + Send + 'static,
        writer: impl Write + Send + 'static,
        on_event: Box<dyn Fn(LinkEvent) + Send>,
    ) -> Arc<HelperLink> {
        let (tx, rx) = mpsc::channel::<ToHelper>();
        let pending = Arc::new(AtomicUsize::new(0));
        let link = Arc::new(HelperLink {
            queue: Mutex::new(Some(tx)),
            pending: pending.clone(),
            warned: AtomicBool::new(false),
            speaking: AtomicBool::new(false),
            listens: AtomicBool::new(false),
            closed: AtomicBool::new(false),
            turns: Mutex::new(Turns {
                current: 0,
                interrupted_below: 0,
            }),
        });
        thread::Builder::new()
            .name("jarvis-helper-writer".into())
            .spawn(move || write_loop(rx, writer, &pending))
            .expect("spawn helper writer thread");
        let for_thread = link.clone();
        thread::Builder::new()
            .name("jarvis-helper-reader".into())
            .spawn(move || for_thread.read_loop(reader, on_event))
            .expect("spawn helper reader thread");
        link
    }

    fn read_loop(&self, reader: impl Read, on_event: Box<dyn Fn(LinkEvent) + Send>) {
        let mut reader = BufReader::new(reader);
        let mut buf = Vec::new();
        loop {
            buf.clear();
            match reader.read_until(b'\n', &mut buf) {
                Ok(0) | Err(_) => break,
                Ok(_) => {}
            }
            let Ok(line) = std::str::from_utf8(&buf) else {
                continue;
            };
            let Some(msg) = FromHelper::parse_line(line.trim()) else {
                continue;
            };
            // One reader thread, one callback call per line, in the order the lines arrived.
            match msg {
                FromHelper::Ready {
                    helper_version,
                    listens,
                } => {
                    self.listens.store(listens, Ordering::SeqCst);
                    on_event(LinkEvent::Ready {
                        helper_version,
                        listens,
                    })
                }
                FromHelper::Speaking { on, turn } => {
                    if self.note_speaking(on, turn) {
                        on_event(LinkEvent::Speaking(on));
                    }
                }
                FromHelper::UserSpeaking { on } => on_event(LinkEvent::UserSpeaking(on)),
                // Never log this: it is what the user said.
                FromHelper::Heard { text } => on_event(LinkEvent::Heard(text)),
                FromHelper::Interrupted { turn } => {
                    if self.note_interrupted(turn) {
                        on_event(LinkEvent::Interrupted(turn));
                    } else {
                        on_event(LinkEvent::StaleInterrupted(turn));
                    }
                }
                FromHelper::Error { code, message } => on_event(LinkEvent::Error { code, message }),
            }
        }
        self.closed.store(true, Ordering::SeqCst);
        self.speaking.store(false, Ordering::SeqCst);
        self.listens.store(false, Ordering::SeqCst);
        on_event(LinkEvent::Closed);
    }

    /// Apply a `speaking` line. Returns false when it is stale and must not reach the app: a
    /// `speaking on` for a reply the app has stopped (older than the current turn) or the user
    /// has interrupted. A `speaking off` always counts: it can only make the state false.
    fn note_speaking(&self, on: bool, turn: Option<u64>) -> bool {
        let turns = self.turns.lock().unwrap_or_else(|e| e.into_inner());
        if on {
            if let Some(t) = turn {
                if t < turns.current || t < turns.interrupted_below {
                    return false;
                }
            }
        }
        self.speaking.store(on, Ordering::SeqCst);
        true
    }

    /// Apply an `interrupted` line. Returns false for any turn but the current one (it is then
    /// reported as stale and changes nothing here): the app has already stopped that reply (and
    /// may be on a newer one). An interruption ends the speech,
    /// so the bridge is no longer speaking whether or not `speaking off` follows.
    fn note_interrupted(&self, turn: u64) -> bool {
        let mut turns = self.turns.lock().unwrap_or_else(|e| e.into_inner());
        if turn != turns.current {
            return false;
        }
        turns.interrupted_below = turn.saturating_add(1);
        self.speaking.store(false, Ordering::SeqCst);
        true
    }

    /// The turn the next `say` carries.
    fn turn(&self) -> u64 {
        self.turns.lock().unwrap_or_else(|e| e.into_inner()).current
    }

    fn next_turn(&self) {
        self.turns.lock().unwrap_or_else(|e| e.into_inner()).current += 1;
    }

    /// Queue one message for the writer thread; never blocks on the pipe. After `Closed`
    /// nothing is queued. A failed write (the helper has gone) ends the writer quietly;
    /// `Closed` comes from the reader.
    pub fn send(&self, msg: &ToHelper) {
        if self.is_closed() {
            return;
        }
        if matches!(msg, ToHelper::Say { .. })
            && self.pending.load(Ordering::SeqCst) > MAX_QUEUED_SAY
        {
            if !self.warned.swap(true, Ordering::SeqCst) {
                tracing::warn!("voice helper is not reading; dropping speech until it catches up");
            }
            return;
        }
        let guard = self.queue.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(tx) = guard.as_ref() {
            self.pending.fetch_add(1, Ordering::SeqCst);
            if tx.send(msg.clone()).is_err() {
                self.pending.fetch_sub(1, Ordering::SeqCst);
            }
        }
    }

    /// Stop accepting messages. The writer sends what is queued, then drops the pipe (which
    /// closes the helper's stdin). Never blocks.
    pub fn close_writer(&self) {
        *self.queue.lock().unwrap_or_else(|e| e.into_inner()) = None;
    }

    pub fn is_speaking(&self) -> bool {
        self.speaking.load(Ordering::SeqCst)
    }

    pub fn is_closed(&self) -> bool {
        self.closed.load(Ordering::SeqCst)
    }

    /// What the helper's `ready` said about its microphone; false before `ready` and once the
    /// link has closed.
    pub fn listens(&self) -> bool {
        self.listens.load(Ordering::SeqCst)
    }
}

fn write_loop(rx: mpsc::Receiver<ToHelper>, mut writer: impl Write, pending: &AtomicUsize) {
    for msg in rx {
        let Ok(mut line) = serde_json::to_string(&msg) else {
            pending.fetch_sub(1, Ordering::SeqCst);
            continue;
        };
        line.push('\n');
        let result = writer
            .write_all(line.as_bytes())
            .and_then(|_| writer.flush());
        pending.fetch_sub(1, Ordering::SeqCst);
        if result.is_err() {
            tracing::debug!("write to helper failed; writer ends");
            break;
        }
    }
}

/// A voice that lives in the helper process.
pub struct HelperVoice {
    link: Arc<HelperLink>,
}

impl HelperVoice {
    pub fn new(link: Arc<HelperLink>) -> Self {
        Self { link }
    }

    /// Turn the helper's microphone on or off. Always queued, like `stop` (it is never dropped
    /// because `say` is at its cap), and a silent no-op once the link has closed. It is sent
    /// even when `listens()` is false: a helper that does not listen ignores it, and before
    /// `ready` the line simply waits behind `hello`.
    pub fn listen(&self, on: bool) {
        if self.link.is_closed() {
            return;
        }
        self.link.send(&ToHelper::Listen { on });
    }

    /// Whether the helper said in `ready` that it opened a microphone.
    pub fn listens(&self) -> bool {
        self.link.listens()
    }
}

/// True when the text has at least one letter or digit in any script. Text without one (a dash,
/// an ellipsis, a bullet, an emoji, a zero-width space) has nothing to say: the voice makes no
/// sound of it and its queue waits a few seconds for sound that never comes. `char::is_alphanumeric`
/// here and Python's `str.isalnum` in helper/jarvis_voice_helper/text.py (`speakable`) agree except
/// for lone Indic vowel signs and circled letters, where Rust may send and Python drops (both
/// harmless); keep the two in step.
pub fn speakable(text: &str) -> bool {
    text.chars().any(char::is_alphanumeric)
}

impl Speaks for HelperVoice {
    fn speak(&self, text: &str) {
        if !speakable(text) || self.link.is_closed() {
            return;
        }
        self.link.send(&ToHelper::Say {
            turn: self.link.turn(),
            text: text.to_string(),
        });
    }

    fn stop(&self) {
        if self.link.is_closed() {
            return;
        }
        self.link.send(&ToHelper::Stop);
        self.link.next_turn();
    }

    fn is_speaking(&self) -> bool {
        self.link.is_speaking()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::pipe;
    use std::sync::mpsc;
    use std::time::Duration;

    const WAIT: Duration = Duration::from_secs(10);

    /// A writer whose bytes the test can read back.
    #[derive(Clone, Default)]
    struct Sink(Arc<Mutex<Vec<u8>>>);
    impl Write for Sink {
        fn write(&mut self, b: &[u8]) -> std::io::Result<usize> {
            self.0.lock().unwrap().extend_from_slice(b);
            Ok(b.len())
        }
        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }
    impl Sink {
        fn text(&self) -> String {
            String::from_utf8(self.0.lock().unwrap().clone()).unwrap()
        }
    }

    struct Rig {
        voice: HelperVoice,
        sink: Sink,
        helper_out: std::io::PipeWriter,
        events: mpsc::Receiver<LinkEvent>,
    }

    fn rig() -> Rig {
        let (r, helper_out) = pipe().unwrap();
        let sink = Sink::default();
        let (tx, events) = mpsc::channel();
        let link = HelperLink::start(r, sink.clone(), Box::new(move |e| drop(tx.send(e))));
        Rig {
            voice: HelperVoice::new(link),
            sink,
            helper_out,
            events,
        }
    }

    /// Wait (bounded) until the sink holds `n` complete lines.
    fn wait_for_lines(sink: &Sink, n: usize) {
        let deadline = std::time::Instant::now() + WAIT;
        while sink.text().matches('\n').count() < n {
            assert!(std::time::Instant::now() < deadline, "{n} lines in time");
            thread::sleep(Duration::from_millis(5));
        }
    }

    fn lines(sink: &Sink) -> Vec<serde_json::Value> {
        sink.text()
            .split_inclusive('\n')
            .map(|l| {
                assert!(l.ends_with('\n'));
                serde_json::from_str(l).unwrap()
            })
            .collect()
    }

    #[test]
    fn say_is_one_line_whatever_the_text() {
        let r = rig();
        let text = format!("a\n\"b\" 🙂{}", "x".repeat(2000));
        r.voice.speak(&text);
        wait_for_lines(&r.sink, 1);
        let out = r.sink.text();
        assert_eq!(out.matches('\n').count(), 1);
        assert!(out.ends_with('\n'));
        let v = &lines(&r.sink)[0];
        assert_eq!(v["type"], "say");
        assert_eq!(v["turn"], 0);
        assert_eq!(v["text"], text.as_str());
    }

    #[test]
    fn blank_text_is_not_sent() {
        let r = rig();
        r.voice.speak("");
        r.voice.speak("  \n\t ");
        r.voice.speak("real"); // queued after the blanks: if they had been sent they would come first
        wait_for_lines(&r.sink, 1);
        let v = lines(&r.sink);
        assert_eq!(v.len(), 1);
        assert_eq!(v[0]["text"], "real");
    }

    #[test]
    fn speaking_follows_the_helper() {
        let mut r = rig();
        writeln!(r.helper_out, r#"{{"type":"speaking","on":true,"turn":0}}"#).unwrap();
        assert_eq!(
            r.events.recv_timeout(WAIT).unwrap(),
            LinkEvent::Speaking(true)
        );
        assert!(r.voice.is_speaking());
        writeln!(r.helper_out, r#"{{"type":"speaking","on":false,"turn":0}}"#).unwrap();
        assert_eq!(
            r.events.recv_timeout(WAIT).unwrap(),
            LinkEvent::Speaking(false)
        );
        assert!(!r.voice.is_speaking());
    }

    #[test]
    fn a_closed_pipe_clears_speaking_and_reports_closed() {
        let mut r = rig();
        writeln!(r.helper_out, r#"{{"type":"speaking","on":true,"turn":0}}"#).unwrap();
        assert_eq!(
            r.events.recv_timeout(WAIT).unwrap(),
            LinkEvent::Speaking(true)
        );
        drop(r.helper_out);
        assert_eq!(r.events.recv_timeout(WAIT).unwrap(), LinkEvent::Closed);
        assert!(!r.voice.is_speaking());
        // exactly once, and speak/stop are now silent no-ops
        r.voice.speak("hello");
        r.voice.stop();
        thread::sleep(Duration::from_millis(100));
        assert_eq!(r.sink.text(), "");
        assert!(r.events.recv_timeout(Duration::from_millis(200)).is_err());
    }

    #[test]
    fn stop_bumps_the_turn() {
        let r = rig();
        r.voice.speak("one");
        r.voice.stop();
        r.voice.speak("two");
        wait_for_lines(&r.sink, 3);
        let v = lines(&r.sink);
        assert_eq!(v.len(), 3);
        assert_eq!(
            (v[0]["type"].as_str(), v[0]["turn"].as_u64()),
            (Some("say"), Some(0))
        );
        assert_eq!(v[1]["type"], "stop");
        assert_eq!(
            (v[2]["type"].as_str(), v[2]["turn"].as_u64()),
            (Some("say"), Some(1))
        );
    }

    #[test]
    fn unknown_lines_are_ignored() {
        let mut r = rig();
        r.helper_out.write_all(b"not json\n").unwrap();
        r.helper_out.write_all(b"\xff\xfe\n").unwrap();
        r.helper_out
            .write_all(b"{\"type\":\"mystery\",\"x\":1}\n")
            .unwrap();
        r.helper_out.write_all(b"[1,2]\n\n").unwrap();
        writeln!(
            r.helper_out,
            r#"{{"type":"ready","protocol":2,"helper_version":"9","voice":"v","extra":true}}"#
        )
        .unwrap();
        assert_eq!(
            r.events.recv_timeout(WAIT).unwrap(),
            LinkEvent::Ready {
                helper_version: "9".into(),
                listens: false
            }
        );
        writeln!(
            r.helper_out,
            r#"{{"type":"error","code":"c","message":"m"}}"#
        )
        .unwrap();
        assert_eq!(
            r.events.recv_timeout(WAIT).unwrap(),
            LinkEvent::Error {
                code: "c".into(),
                message: "m".into()
            }
        );
    }

    /// A writer that blocks every write until the gate opens (or 10 s pass).
    struct Gated {
        gate: Arc<(Mutex<bool>, std::sync::Condvar)>,
        sink: Sink,
    }
    impl Write for Gated {
        fn write(&mut self, b: &[u8]) -> std::io::Result<usize> {
            let (open, cv) = &*self.gate;
            let guard = open.lock().unwrap();
            let _ = cv.wait_timeout_while(guard, WAIT, |o| !*o).unwrap();
            self.sink.write(b)
        }
        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }

    #[test]
    fn speakable_matches_the_helper_rule() {
        for text in ["", "  ", "—", "…", "**", "•", "🙂", "\u{200b}", "\u{301}"] {
            assert!(!speakable(text), "{text:?} has nothing to say");
        }
        for text in ["Hello.", "1.", "ok", "नमस्ते", "3.5 cm", "— a —"] {
            assert!(speakable(text), "{text:?} can be spoken");
        }
    }

    #[test]
    fn text_with_nothing_to_say_is_never_sent() {
        let r = rig();
        r.voice.speak("—");
        r.voice.speak("🙂");
        r.voice.speak("Hello.");
        wait_for_lines(&r.sink, 1);
        let v = lines(&r.sink);
        assert_eq!(v.len(), 1);
        assert_eq!(v[0]["text"], "Hello.");
    }

    /// Write `lines`, then a sentinel error, and collect every event up to the sentinel: when
    /// this returns, the reader has handled all of `lines`.
    fn feed(r: &mut Rig, lines: &[&str]) -> Vec<LinkEvent> {
        for line in lines {
            writeln!(r.helper_out, "{line}").unwrap();
        }
        writeln!(
            r.helper_out,
            r#"{{"type":"error","code":"sentinel","message":""}}"#
        )
        .unwrap();
        let mut seen = Vec::new();
        loop {
            match r.events.recv_timeout(WAIT).expect("the sentinel in time") {
                LinkEvent::Error { code, .. } if code == "sentinel" => return seen,
                e => seen.push(e),
            }
        }
    }

    const ON0: &str = r#"{"type":"speaking","on":true,"turn":0}"#;
    const OFF0: &str = r#"{"type":"speaking","on":false,"turn":0}"#;
    const INT0: &str = r#"{"type":"interrupted","turn":0}"#;

    #[test]
    fn a_heard_line_reaches_the_callback() {
        let mut r = rig();
        let seen = feed(&mut r, &[r#"{"type":"heard","text":"what time is it"}"#]);
        assert_eq!(seen, vec![LinkEvent::Heard("what time is it".into())]);
    }

    #[test]
    fn user_speaking_reaches_the_callback() {
        let mut r = rig();
        let seen = feed(
            &mut r,
            &[
                r#"{"type":"user_speaking","on":true}"#,
                r#"{"type":"user_speaking","on":false}"#,
            ],
        );
        assert_eq!(
            seen,
            vec![
                LinkEvent::UserSpeaking(true),
                LinkEvent::UserSpeaking(false)
            ]
        );
    }

    #[test]
    fn an_empty_heard_is_not_delivered() {
        let mut r = rig();
        let seen = feed(&mut r, &[r#"{"type":"heard","text":"  "}"#]);
        assert!(seen.is_empty());
    }

    #[test]
    fn events_arrive_in_the_order_the_lines_did() {
        // The helper writes `interrupted`, then `heard`, for one interruption.
        let mut r = rig();
        r.voice.stop();
        r.voice.stop();
        r.voice.stop(); // turn 3
        let seen = feed(
            &mut r,
            &[
                r#"{"type":"user_speaking","on":true}"#,
                r#"{"type":"interrupted","turn":3}"#,
                r#"{"type":"heard","text":"stop that"}"#,
                r#"{"type":"user_speaking","on":false}"#,
            ],
        );
        assert_eq!(
            seen,
            vec![
                LinkEvent::UserSpeaking(true),
                LinkEvent::Interrupted(3),
                LinkEvent::Heard("stop that".into()),
                LinkEvent::UserSpeaking(false),
            ]
        );
    }

    #[test]
    fn interrupted_for_the_current_turn_is_current_and_an_old_one_is_stale() {
        let mut r = rig();
        // turn 0 is current: delivered as current
        assert_eq!(feed(&mut r, &[INT0]), vec![LinkEvent::Interrupted(0)]);
        // the app stops that reply: now turn 1
        r.voice.stop();
        // a repeat for turn 0, or one for a turn that never was, is stale or wrong: it never
        // looks current (R25), but it is still reported, in order (R31)
        let seen = feed(
            &mut r,
            &[
                INT0,
                r#"{"type":"interrupted","turn":2}"#,
                r#"{"type":"interrupted","turn":1}"#,
            ],
        );
        assert_eq!(
            seen,
            vec![
                LinkEvent::StaleInterrupted(0),
                LinkEvent::StaleInterrupted(2),
                LinkEvent::Interrupted(1)
            ]
        );
    }

    #[test]
    fn a_stale_interrupted_changes_nothing_in_the_bridge() {
        let mut r = rig();
        r.voice.stop(); // turn 1
        let seen = feed(
            &mut r,
            &[
                r#"{"type":"speaking","on":true,"turn":1}"#,
                INT0,
                r#"{"type":"heard","text":"approve"}"#,
            ],
        );
        assert_eq!(
            seen,
            vec![
                LinkEvent::Speaking(true),
                LinkEvent::StaleInterrupted(0),
                LinkEvent::Heard("approve".into())
            ]
        );
        assert!(
            r.voice.is_speaking(),
            "a stale interruption does not end turn 1"
        );
        // turn 1 can still be interrupted
        assert_eq!(
            feed(&mut r, &[r#"{"type":"interrupted","turn":1}"#]),
            vec![LinkEvent::Interrupted(1)]
        );
    }

    #[test]
    fn speaking_on_off_then_interrupted_ends_not_speaking() {
        let mut r = rig();
        let seen = feed(&mut r, &[ON0, INT0, OFF0]);
        assert_eq!(
            seen,
            vec![
                LinkEvent::Speaking(true),
                LinkEvent::Interrupted(0),
                LinkEvent::Speaking(false)
            ]
        );
        r.voice.stop(); // the app's answer
        assert!(!r.voice.is_speaking());
    }

    #[test]
    fn speaking_off_before_interrupted_ends_not_speaking() {
        let mut r = rig();
        let seen = feed(&mut r, &[ON0, OFF0, INT0]);
        assert_eq!(
            seen,
            vec![
                LinkEvent::Speaking(true),
                LinkEvent::Speaking(false),
                LinkEvent::Interrupted(0)
            ]
        );
        assert!(!r.voice.is_speaking());
        r.voice.stop();
        assert!(!r.voice.is_speaking());
    }

    #[test]
    fn the_app_stop_between_interrupted_and_speaking_off_still_ends_not_speaking() {
        let mut r = rig();
        let seen = feed(&mut r, &[ON0, INT0]);
        assert_eq!(
            seen,
            vec![LinkEvent::Speaking(true), LinkEvent::Interrupted(0)]
        );
        assert!(!r.voice.is_speaking(), "an interruption ends the speech");
        r.voice.stop();
        // the helper's late off for turn 0 still arrives and is harmless
        assert_eq!(feed(&mut r, &[OFF0]), vec![LinkEvent::Speaking(false)]);
        assert!(!r.voice.is_speaking());
    }

    #[test]
    fn interrupted_alone_clears_speaking_even_if_off_never_comes() {
        let mut r = rig();
        feed(&mut r, &[ON0, INT0]);
        assert!(!r.voice.is_speaking());
    }

    #[test]
    fn no_stale_speaking_on_reaches_the_app_after_the_reply_is_gone() {
        let mut r = rig();
        // interrupted but the app has not stopped yet: a late `on` for the same turn is stale
        let seen = feed(&mut r, &[INT0, ON0]);
        assert_eq!(seen, vec![LinkEvent::Interrupted(0)]);
        assert!(!r.voice.is_speaking());
        // the app's stop: turn 1. Turn 0's `on` is stale; turn 1's is not.
        r.voice.stop();
        let seen = feed(&mut r, &[ON0, r#"{"type":"speaking","on":true,"turn":1}"#]);
        assert_eq!(seen, vec![LinkEvent::Speaking(true)]);
        assert!(r.voice.is_speaking());
    }

    #[test]
    fn a_stop_alone_makes_an_older_speaking_on_stale() {
        let mut r = rig();
        r.voice.stop();
        assert!(feed(&mut r, &[ON0]).is_empty());
        assert!(!r.voice.is_speaking());
    }

    #[test]
    fn speaking_without_a_turn_still_counts() {
        let mut r = rig();
        let seen = feed(&mut r, &[r#"{"type":"speaking","on":true}"#]);
        assert_eq!(seen, vec![LinkEvent::Speaking(true)]);
        assert!(r.voice.is_speaking());
    }

    #[test]
    fn ready_without_listens_means_it_does_not_listen() {
        let mut r = rig();
        assert!(!r.voice.listens(), "false until ready");
        let seen = feed(
            &mut r,
            &[r#"{"type":"ready","protocol":2,"helper_version":"1","voice":"v"}"#],
        );
        assert_eq!(
            seen,
            vec![LinkEvent::Ready {
                helper_version: "1".into(),
                listens: false
            }]
        );
        assert!(!r.voice.listens());
    }

    #[test]
    fn ready_with_listens_is_reported_and_the_link_closing_clears_it() {
        let mut r = rig();
        let seen = feed(
            &mut r,
            &[r#"{"type":"ready","protocol":2,"helper_version":"2","voice":"v","listens":true}"#],
        );
        assert_eq!(
            seen,
            vec![LinkEvent::Ready {
                helper_version: "2".into(),
                listens: true
            }]
        );
        assert!(r.voice.listens());
        drop(r.helper_out);
        assert_eq!(r.events.recv_timeout(WAIT).unwrap(), LinkEvent::Closed);
        assert!(!r.voice.listens(), "false after the link closes");
    }

    #[test]
    fn listen_is_one_line_in_order_with_the_rest() {
        let r = rig();
        r.voice.listen(true);
        r.voice.speak("hi");
        r.voice.listen(false);
        wait_for_lines(&r.sink, 3);
        let v = lines(&r.sink);
        assert_eq!(
            (v[0]["type"].as_str(), v[0]["on"].as_bool()),
            (Some("listen"), Some(true))
        );
        assert_eq!(v[1]["type"], "say");
        assert_eq!(
            (v[2]["type"].as_str(), v[2]["on"].as_bool()),
            (Some("listen"), Some(false))
        );
    }

    #[test]
    fn listen_is_still_sent_when_the_helper_is_not_known_to_listen() {
        // Chosen: never withheld. `listens()` is false before `ready` (the line waits behind
        // `hello`) and for a helper that cannot listen (it ignores the line); the call neither
        // panics nor blocks, and the write queue drains as usual.
        let r = rig();
        assert!(!r.voice.listens());
        r.voice.listen(true);
        wait_for_lines(&r.sink, 1);
        assert_eq!(lines(&r.sink)[0]["type"], "listen");
    }

    #[test]
    fn listen_after_the_link_closed_is_a_silent_no_op() {
        let r = rig();
        drop(r.helper_out);
        assert_eq!(r.events.recv_timeout(WAIT).unwrap(), LinkEvent::Closed);
        r.voice.listen(true);
        thread::sleep(Duration::from_millis(100));
        assert_eq!(r.sink.text(), "");
    }

    #[test]
    fn listen_is_queued_even_when_say_is_at_its_cap() {
        let gate = Arc::new((Mutex::new(false), std::sync::Condvar::new()));
        let sink = Sink::default();
        let (r, _keep) = pipe().unwrap();
        let link = HelperLink::start(
            r,
            Gated {
                gate: gate.clone(),
                sink: sink.clone(),
            },
            Box::new(|_| {}),
        );
        let voice = HelperVoice::new(link);
        for _ in 0..400 {
            voice.speak("hello");
        }
        voice.listen(true);
        voice.listen(false);
        *gate.0.lock().unwrap() = true;
        gate.1.notify_all();
        let deadline = std::time::Instant::now() + WAIT;
        while std::time::Instant::now() < deadline && sink.text().matches("\"listen\"").count() < 2
        {
            thread::sleep(Duration::from_millis(10));
        }
        let v = lines(&sink);
        let says = v.iter().filter(|m| m["type"] == "say").count();
        assert_eq!(says, MAX_QUEUED_SAY + 1, "say was capped");
        let listens: Vec<_> = v.iter().filter(|m| m["type"] == "listen").collect();
        assert_eq!(listens.len(), 2, "both listen lines were queued");
        assert_eq!(listens[0]["on"], true);
        assert_eq!(listens[1]["on"], false);
    }

    #[test]
    fn the_debug_form_of_a_link_event_hides_what_was_heard() {
        let text = "open the pod bay doors";
        let ev = LinkEvent::Heard(text.into());
        for shown in [format!("{ev:?}"), format!("{ev:#?}")] {
            assert!(!shown.contains("pod bay"), "{shown}");
        }
        assert_eq!(format!("{ev:?}"), "Heard { chars: 22 }");
        // the others print as the derive would have
        assert_eq!(format!("{:?}", LinkEvent::Speaking(true)), "Speaking(true)");
        assert_eq!(
            format!("{:?}", LinkEvent::UserSpeaking(false)),
            "UserSpeaking(false)"
        );
        assert_eq!(format!("{:?}", LinkEvent::Interrupted(3)), "Interrupted(3)");
        assert_eq!(
            format!("{:?}", LinkEvent::StaleInterrupted(2)),
            "StaleInterrupted(2)"
        );
        assert_eq!(format!("{:?}", LinkEvent::Closed), "Closed");
        assert_eq!(
            format!(
                "{:?}",
                LinkEvent::Ready {
                    helper_version: "2".into(),
                    listens: true
                }
            ),
            r#"Ready { helper_version: "2", listens: true }"#
        );
        assert_eq!(
            format!(
                "{:?}",
                LinkEvent::Error {
                    code: "c".into(),
                    message: "m".into()
                }
            ),
            r#"Error { code: "c", message: "m" }"#
        );
    }

    /// A subscriber that records every span and event at every level (TRACE), with each field
    /// formatted with `Debug`, in one global list.
    mod capture {
        use std::sync::Mutex;
        use tracing::field::{Field, Visit};
        use tracing::span::{Attributes, Id, Record};
        use tracing::{Event, Metadata, Subscriber};

        pub static SEEN: Mutex<Vec<String>> = Mutex::new(Vec::new());

        struct Text(String);
        impl Visit for Text {
            fn record_debug(&mut self, field: &Field, value: &dyn std::fmt::Debug) {
                self.0.push_str(&format!("{}={:?} ", field.name(), value));
            }
        }

        pub struct Capture;
        impl Subscriber for Capture {
            fn enabled(&self, _: &Metadata<'_>) -> bool {
                true
            }
            fn new_span(&self, attrs: &Attributes<'_>) -> Id {
                let mut t = Text(String::new());
                attrs.record(&mut t);
                SEEN.lock().unwrap().push(t.0);
                Id::from_u64(1)
            }
            fn record(&self, _: &Id, values: &Record<'_>) {
                let mut t = Text(String::new());
                values.record(&mut t);
                SEEN.lock().unwrap().push(t.0);
            }
            fn record_follows_from(&self, _: &Id, _: &Id) {}
            fn event(&self, event: &Event<'_>) {
                let mut t = Text(format!("{} ", event.metadata().name()));
                event.record(&mut t);
                SEEN.lock().unwrap().push(t.0);
            }
            fn enter(&self, _: &Id) {}
            fn exit(&self, _: &Id) {}
        }
    }

    #[test]
    fn heard_text_is_never_logged() {
        // Global, because the reader and writer are threads of their own. Only this test sets it.
        tracing::subscriber::set_global_default(capture::Capture).expect("the only subscriber");
        let secret = "zebra-quartz-secret-sentence";
        let mut r = rig();
        let seen = feed(
            &mut r,
            &[
                r#"{"type":"user_speaking","on":true}"#,
                r#"{"type":"interrupted","turn":0}"#,
                &format!(r#"{{"type":"heard","text":"{secret}"}}"#),
                &format!(r#"{{"type":"heard","text":"{secret}","x":"{secret}"}}"#),
                r#"{"type":"user_speaking","on":false}"#,
            ],
        );
        assert!(seen.contains(&LinkEvent::Heard(secret.into())));
        // everything a caller could print about what came out, and about the pipe
        let _ = format!("{seen:?} {:#?}", seen);
        // the pipe closing is the reader's last path
        drop(r.helper_out);
        assert_eq!(r.events.recv_timeout(WAIT).unwrap(), LinkEvent::Closed);
        tracing::trace!(probe = "capture works");
        let log = capture::SEEN.lock().unwrap().join("\n");
        assert!(log.contains("capture works"), "the subscriber is live");
        assert!(!log.contains("zebra") && !log.contains(secret), "{log}");
        let shown = format!("{seen:?}");
        assert!(!shown.contains("zebra"), "{shown}");
    }

    #[test]
    fn the_queue_cap_drops_say_but_still_accepts_stop() {
        let gate = Arc::new((Mutex::new(false), std::sync::Condvar::new()));
        let sink = Sink::default();
        let (r, _keep) = pipe().unwrap();
        let link = HelperLink::start(
            r,
            Gated {
                gate: gate.clone(),
                sink: sink.clone(),
            },
            Box::new(|_| {}),
        );
        let voice = HelperVoice::new(link);
        for _ in 0..400 {
            voice.speak("hello"); // returns at once although the writer is blocked
        }
        voice.stop();
        *gate.0.lock().unwrap() = true;
        gate.1.notify_all();
        let deadline = std::time::Instant::now() + WAIT;
        while std::time::Instant::now() < deadline && !sink.text().contains("\"stop\"") {
            thread::sleep(Duration::from_millis(10));
        }
        let v = lines(&sink);
        let says = v.iter().filter(|m| m["type"] == "say").count();
        assert_eq!(says, MAX_QUEUED_SAY + 1);
        assert_eq!(v.last().unwrap()["type"], "stop");
    }

    #[test]
    fn a_failed_write_is_dropped_quietly() {
        struct Broken;
        impl Write for Broken {
            fn write(&mut self, _: &[u8]) -> std::io::Result<usize> {
                Err(std::io::ErrorKind::BrokenPipe.into())
            }
            fn flush(&mut self) -> std::io::Result<()> {
                Ok(())
            }
        }
        let (r, _keep) = pipe().unwrap();
        let link = HelperLink::start(r, Broken, Box::new(|_| {}));
        let voice = HelperVoice::new(link);
        voice.speak("hello");
        voice.stop();
    }

    #[test]
    fn only_a_missing_microphone_before_ready_is_not_fatal() {
        assert!(!is_fatal_before_ready("no_input_device"));
        assert!(!is_fatal_before_ready(NO_INPUT_DEVICE));
        for code in [
            "bad_hello",
            "model_missing",
            "whisper_missing",
            "no_output_device",
            "internal",
            "",
            "No_Input_Device",
        ] {
            assert!(is_fatal_before_ready(code), "{code}");
        }
    }
}
