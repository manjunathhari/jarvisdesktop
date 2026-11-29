//! Carries out the coordinator's effects: calls the brain, runs actions,
//! starts timers, and tells the UI what to show and say.

use crate::action::{ActionError, Registry};
use crate::brain::{Brain, BrainEvent, BrainRequest};
use crate::coordinator::{Coordinator, Effect, Event, Mode};

use crate::screen::ScreenView;
use std::future::Future;
use std::sync::Arc;
use std::time::Duration;
use tokio::sync::mpsc;

/// The brain must produce its first event (speech or action) within this time of the request.
pub const BRAIN_FIRST_EVENT_TIMEOUT: Duration = Duration::from_secs(8);
/// The whole reply (until `think` returns) must finish within this time of the request,
/// measured from the same start as [`BRAIN_FIRST_EVENT_TIMEOUT`].
pub const BRAIN_TIMEOUT: Duration = Duration::from_secs(30);
pub const NO_KEY_REPLY: &str =
    "I don't have my Anthropic key yet, so for now I can only do simple things, \
                                like clearing the screen.";

/// Everything the UI needs to hear about.
#[derive(Debug, Clone, PartialEq)]
pub enum UiEvent {
    Screen(ScreenView),
    Speak(String),
    StopSpeaking,
    Heard(String),
    Status(Mode),
    Mic(bool),
    /// Close the app (after the goodbye has had a moment to play).
    Quit,
    /// George's own words were heard and dropped (no text: the app counts these).
    OwnVoiceDropped,
}

pub trait Ui: Send + Sync + 'static {
    fn emit(&self, ev: UiEvent);
}

#[derive(Clone)]
pub struct Handle {
    tx: mpsc::UnboundedSender<Event>,
}

impl Handle {
    pub fn send(&self, ev: Event) {
        let _ = self.tx.send(ev);
    }
}

/// Build the runtime. Spawn the returned future on a tokio runtime; use the
/// handle to feed it taps, wake words and utterances.
pub fn runtime(
    user_name: &str,
    brain: Option<Arc<dyn Brain>>,
    registry: Arc<Registry>,
    ui: Arc<dyn Ui>,
) -> (Handle, impl Future<Output = ()> + Send + 'static) {
    let (tx, rx) = mpsc::unbounded_channel::<Event>();
    let handle = Handle { tx: tx.clone() };
    let coordinator = Coordinator::new(user_name);
    let fut = run(rx, tx, coordinator, brain, registry, ui);
    (handle, fut)
}

async fn run(
    mut rx: mpsc::UnboundedReceiver<Event>,
    tx: mpsc::UnboundedSender<Event>,
    mut coordinator: Coordinator,
    brain: Option<Arc<dyn Brain>>,
    registry: Arc<Registry>,
    ui: Arc<dyn Ui>,
) {
    while let Some(event) = rx.recv().await {
        for effect in coordinator.step(event) {
            match effect {
                Effect::Speak(s) => ui.emit(UiEvent::Speak(s)),
                Effect::StopSpeaking => ui.emit(UiEvent::StopSpeaking),
                Effect::Heard(s) => ui.emit(UiEvent::Heard(s)),
                Effect::Status(m) => ui.emit(UiEvent::Status(m)),
                Effect::Mic(on) => ui.emit(UiEvent::Mic(on)),
                Effect::Screen(v) => ui.emit(UiEvent::Screen(v)),
                Effect::Quit => ui.emit(UiEvent::Quit),
                Effect::OwnVoiceDropped => ui.emit(UiEvent::OwnVoiceDropped),
                Effect::SetTimer { timer, id, after } => {
                    let tx = tx.clone();
                    tokio::spawn(async move {
                        tokio::time::sleep(after).await;
                        let _ = tx.send(Event::Timeout { timer, id });
                    });
                }
                Effect::Dispatch {
                    action,
                    depth,
                    turn,
                } => {
                    let (tx, registry) = (tx.clone(), registry.clone());
                    let screen = coordinator.screen().clone();
                    tokio::spawn(async move {
                        let ev = match registry.dispatch(&action, &screen).await {
                            Ok(output) => Event::ActionDone {
                                output,
                                depth,
                                turn,
                            },
                            Err(e) => Event::ActionFailed {
                                turn,
                                message: plain_failure(e),
                            },
                        };
                        let _ = tx.send(ev);
                    });
                }
                Effect::Think {
                    turn,
                    utterance,
                    screen_summary,
                    history,
                } => {
                    let tx = tx.clone();
                    let Some(brain) = brain.clone() else {
                        let _ = tx.send(Event::BrainSpeech {
                            turn,
                            text: NO_KEY_REPLY.into(),
                        });
                        let _ = tx.send(Event::BrainDone { turn });
                        continue;
                    };
                    let req = BrainRequest {
                        utterance,
                        screen_summary,
                        history,
                        tools: registry.specs(),
                    };
                    tokio::spawn(async move {
                        let (btx, mut brx) = mpsc::channel::<BrainEvent>(32);
                        let started_at = tokio::time::Instant::now();
                        let (first_tx, mut first_rx) = tokio::sync::oneshot::channel::<()>();
                        let forward = async {
                            let think = brain.think(req, btx);
                            let relay = async {
                                let started = std::time::Instant::now();
                                let mut first_tx = Some(first_tx);
                                while let Some(ev) = brx.recv().await {
                                    if let Some(f) = first_tx.take() {
                                        let _ = f.send(());
                                        tracing::info!(
                                            brain_first_reply_ms =
                                                started.elapsed().as_millis() as u64,
                                            "brain"
                                        );
                                    }
                                    let _ = tx.send(match ev {
                                        BrainEvent::Speech(text) => {
                                            Event::BrainSpeech { turn, text }
                                        }
                                        BrainEvent::Action(action) => {
                                            Event::BrainAction { turn, action }
                                        }
                                    });
                                }
                            };
                            let (result, ()) = tokio::join!(think, relay);
                            result
                        };
                        tokio::pin!(forward);
                        // Stage 1: the first event must come within BRAIN_FIRST_EVENT_TIMEOUT.
                        // Stage 2: once it has, the reply may run to BRAIN_TIMEOUT in total.
                        let result = tokio::select! {
                            biased;
                            r = &mut forward => Some(r),
                            Ok(()) = &mut first_rx => {
                                tokio::time::timeout_at(started_at + BRAIN_TIMEOUT, &mut forward)
                                    .await
                                    .map_err(|_| {
                                        tracing::warn!("brain reply still running at 30 s");
                                    })
                                    .ok()
                            }
                            _ = tokio::time::sleep_until(started_at + BRAIN_FIRST_EVENT_TIMEOUT) => {
                                tracing::warn!("brain gave no reply within 8 s");
                                None
                            }
                        };
                        let done = match result {
                            Some(Ok(())) => Event::BrainDone { turn },
                            Some(Err(e)) => {
                                tracing::warn!(error = %e, "brain failed");
                                Event::BrainFailed { turn }
                            }
                            None => Event::BrainFailed { turn },
                        };
                        let _ = tx.send(done);
                    });
                }
            }
        }
    }
}

/// What the user hears when an action can't be carried out.
fn plain_failure(e: ActionError) -> String {
    match e {
        ActionError::Failed(msg) => msg,
        other => {
            tracing::warn!(error = %other, "refused action");
            "Sorry, I can't do that yet.".into()
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::action::{Action, ActionSpec, Module, ModuleOutput};
    use crate::brain::BrainError;
    use crate::screen::{Card, Panel, PanelContent, PanelUpdate, ScreenState, Slot};
    use async_trait::async_trait;
    use serde_json::json;
    use std::sync::Mutex;

    #[derive(Default)]
    struct Recorder(Mutex<Vec<UiEvent>>);
    impl Ui for Recorder {
        fn emit(&self, ev: UiEvent) {
            self.0.lock().unwrap().push(ev);
        }
    }
    impl Recorder {
        fn spoken(&self) -> Vec<String> {
            self.0
                .lock()
                .unwrap()
                .iter()
                .filter_map(|e| {
                    if let UiEvent::Speak(s) = e {
                        Some(s.clone())
                    } else {
                        None
                    }
                })
                .collect()
        }
        fn last_screen(&self) -> Option<ScreenView> {
            self.0.lock().unwrap().iter().rev().find_map(|e| match e {
                UiEvent::Screen(v) => Some(v.clone()),
                _ => None,
            })
        }
        fn last_status(&self) -> Option<Mode> {
            self.0.lock().unwrap().iter().rev().find_map(|e| match e {
                UiEvent::Status(m) => Some(*m),
                _ => None,
            })
        }
    }

    /// Replies with fixed events, optionally after a delay.
    struct ScriptBrain {
        events: Vec<BrainEvent>,
        delay: Duration,
        fail: bool,
    }
    #[async_trait]
    impl Brain for ScriptBrain {
        async fn think(
            &self,
            _: BrainRequest,
            tx: mpsc::Sender<BrainEvent>,
        ) -> Result<(), BrainError> {
            tokio::time::sleep(self.delay).await;
            if self.fail {
                return Err(BrainError::Unavailable("down".into()));
            }
            for e in &self.events {
                tx.send(e.clone()).await.ok();
            }
            Ok(())
        }
    }

    struct News;
    #[async_trait]
    impl Module for News {
        fn actions(&self) -> Vec<ActionSpec> {
            vec![ActionSpec {
                name: "show_news".into(),
                description: "d".into(),
                input_schema: json!({"type":"object","properties":{}}),
            }]
        }
        async fn handle(&self, _: &Action, _: &ScreenState) -> Result<ModuleOutput, ActionError> {
            Ok(ModuleOutput {
                updates: vec![PanelUpdate::Show(Panel {
                    slot: Slot::Secondary,
                    content: PanelContent::CardList {
                        title: "India".into(),
                        cards: vec![Card {
                            title: "Monsoon".into(),
                            source: "The Hindu".into(),
                            summary: "s".into(),
                            link: "l".into(),
                            published: None,
                        }],
                    },
                })],
                speech: Some("Here's the latest.".into()),
                follow_up: vec![],
            })
        }
    }

    fn start(brain: Option<Arc<dyn Brain>>) -> (Handle, Arc<Recorder>) {
        let mut reg = Registry::new();
        reg.register(Box::new(News));
        let ui = Arc::new(Recorder::default());
        let (h, fut) = runtime("Manj", brain, Arc::new(reg), ui.clone());
        tokio::spawn(fut);
        (h, ui)
    }

    async fn settle() {
        for _ in 0..50 {
            tokio::task::yield_now().await;
        }
    }

    #[tokio::test(start_paused = true)]
    async fn a_request_flows_from_brain_to_module_to_screen() {
        let brain = ScriptBrain {
            events: vec![BrainEvent::Action(Action::new("show_news", json!({})))],
            delay: Duration::from_millis(300),
            fail: false,
        };
        let (h, ui) = start(Some(Arc::new(brain)));
        h.send(Event::Wake { hour: 9 });
        h.send(Event::Utterance("bring me the news".into()));
        tokio::time::sleep(Duration::from_secs(1)).await;
        settle().await;

        let screen = ui.last_screen().expect("screen update");
        assert_eq!(screen.panels.len(), 1);
        assert_eq!(
            ui.spoken(),
            vec!["Good morning, Manj. How can I help?", "Here's the latest."]
        );
        assert_eq!(ui.last_status(), Some(Mode::FollowUp));
    }

    #[tokio::test(start_paused = true)]
    async fn follow_up_window_times_out_to_idle() {
        let brain = ScriptBrain {
            events: vec![],
            delay: Duration::ZERO,
            fail: false,
        };
        let (h, ui) = start(Some(Arc::new(brain)));
        h.send(Event::Utterance("hello".into()));
        // Still listening just before the window ends, idle just after (30 s, owner, 25 Nov).
        tokio::time::sleep(crate::coordinator::FOLLOW_UP_WINDOW - Duration::from_secs(1)).await;
        settle().await;
        assert_eq!(ui.last_status(), Some(Mode::FollowUp));
        tokio::time::sleep(Duration::from_secs(2)).await;
        settle().await;
        assert_eq!(ui.last_status(), Some(Mode::Idle));
    }

    #[tokio::test(start_paused = true)]
    async fn a_slow_brain_times_out_with_an_apology() {
        let brain = ScriptBrain {
            events: vec![],
            delay: Duration::from_secs(30),
            fail: false,
        };
        let (h, ui) = start(Some(Arc::new(brain)));
        h.send(Event::Utterance("news".into()));
        tokio::time::sleep(Duration::from_secs(9)).await;
        settle().await;
        assert!(
            ui.spoken()
                .iter()
                .any(|s| s.starts_with("Sorry, I can't reach my brain")),
            "{:?}",
            ui.spoken()
        );
        assert_eq!(ui.last_status(), Some(Mode::Idle));
    }

    /// Sends speeches at given offsets from the request, returns at `finish` (never if None).
    struct TimedBrain {
        speeches: Vec<(Duration, &'static str)>,
        finish: Option<Duration>,
    }
    #[async_trait]
    impl Brain for TimedBrain {
        async fn think(
            &self,
            _: BrainRequest,
            tx: mpsc::Sender<BrainEvent>,
        ) -> Result<(), BrainError> {
            let start = tokio::time::Instant::now();
            for (at, text) in &self.speeches {
                tokio::time::sleep_until(start + *at).await;
                tx.send(BrainEvent::Speech((*text).into())).await.ok();
            }
            match self.finish {
                Some(at) => {
                    tokio::time::sleep_until(start + at).await;
                    Ok(())
                }
                None => std::future::pending().await,
            }
        }
    }

    fn apologised(ui: &Recorder) -> bool {
        ui.spoken()
            .iter()
            .any(|s| s.starts_with("Sorry, I can't reach my brain"))
    }

    #[tokio::test(start_paused = true)]
    async fn a_reply_that_starts_in_time_may_run_past_8_seconds() {
        let brain = TimedBrain {
            speeches: vec![
                (Duration::from_secs(1), "First part."),
                (Duration::from_secs(9), "Second part."),
            ],
            finish: Some(Duration::from_secs(12)),
        };
        let (h, ui) = start(Some(Arc::new(brain)));
        h.send(Event::Utterance("tell me".into()));
        tokio::time::sleep(Duration::from_secs(13)).await;
        settle().await;
        assert_eq!(ui.spoken(), vec!["First part.", "Second part."]);
        assert!(!apologised(&ui));
        assert_eq!(ui.last_status(), Some(Mode::FollowUp));
    }

    #[tokio::test(start_paused = true)]
    async fn a_silent_brain_fails_at_8_seconds() {
        let brain = TimedBrain {
            speeches: vec![],
            finish: None,
        };
        let (h, ui) = start(Some(Arc::new(brain)));
        h.send(Event::Utterance("tell me".into()));
        tokio::time::sleep(Duration::from_millis(7900)).await;
        settle().await;
        assert!(!apologised(&ui), "{:?}", ui.spoken());
        tokio::time::sleep(Duration::from_millis(200)).await;
        settle().await;
        assert!(apologised(&ui), "{:?}", ui.spoken());
        assert_eq!(ui.last_status(), Some(Mode::Idle));
    }

    #[tokio::test(start_paused = true)]
    async fn a_reply_still_running_at_30_seconds_fails() {
        let brain = TimedBrain {
            speeches: vec![(Duration::from_secs(1), "Starting.")],
            finish: None,
        };
        let (h, ui) = start(Some(Arc::new(brain)));
        h.send(Event::Utterance("tell me".into()));
        tokio::time::sleep(Duration::from_secs(29)).await;
        settle().await;
        assert!(!apologised(&ui), "{:?}", ui.spoken());
        tokio::time::sleep(Duration::from_secs(2)).await;
        settle().await;
        assert!(apologised(&ui), "{:?}", ui.spoken());
        assert!(ui.spoken().contains(&"Starting.".to_string()));
    }

    #[tokio::test(start_paused = true)]
    async fn a_brain_that_finishes_without_speaking_is_not_a_failure() {
        let brain = TimedBrain {
            speeches: vec![],
            finish: Some(Duration::from_secs(2)),
        };
        let (h, ui) = start(Some(Arc::new(brain)));
        h.send(Event::Utterance("tell me".into()));
        tokio::time::sleep(Duration::from_secs(10)).await;
        settle().await;
        assert!(!apologised(&ui), "{:?}", ui.spoken());
        assert_eq!(ui.last_status(), Some(Mode::FollowUp));
    }

    #[tokio::test(start_paused = true)]
    async fn a_failing_brain_apologises() {
        let brain = ScriptBrain {
            events: vec![],
            delay: Duration::ZERO,
            fail: true,
        };
        let (h, ui) = start(Some(Arc::new(brain)));
        h.send(Event::Utterance("news".into()));
        settle().await;
        assert!(ui
            .spoken()
            .iter()
            .any(|s| s.starts_with("Sorry, I can't reach my brain")));
    }

    #[tokio::test(start_paused = true)]
    async fn without_a_key_jarvis_says_so_but_local_commands_still_work() {
        let (h, ui) = start(None);
        h.send(Event::Utterance("news".into()));
        settle().await;
        assert_eq!(ui.spoken(), vec![NO_KEY_REPLY.to_string()]);
        h.send(Event::Utterance("clear the screen".into()));
        settle().await;
        assert_eq!(ui.last_screen(), Some(ScreenView::default()));
    }

    #[tokio::test(start_paused = true)]
    async fn shut_down_reaches_the_ui() {
        let (h, ui) = start(None);
        h.send(Event::Utterance("Jarvis, shut down".into()));
        settle().await;
        assert!(ui.0.lock().unwrap().contains(&UiEvent::Quit));
    }

    #[tokio::test(start_paused = true)]
    async fn an_unknown_action_from_the_brain_is_refused_politely() {
        let brain = ScriptBrain {
            events: vec![BrainEvent::Action(Action::new("format_disk", json!({})))],
            delay: Duration::ZERO,
            fail: false,
        };
        let (h, ui) = start(Some(Arc::new(brain)));
        h.send(Event::Utterance("do something odd".into()));
        settle().await;
        assert!(
            ui.spoken()
                .contains(&"Sorry, I can't do that yet.".to_string()),
            "{:?}",
            ui.spoken()
        );
        assert!(ui.last_screen().is_none());
    }

    /// Answers each request by its utterance: events at offsets from the request, then returns
    /// at `finish` (never if None). Unknown requests return at once.
    type Script = (&'static str, Vec<(Duration, BrainEvent)>, Option<Duration>);
    struct ByRequest(Vec<Script>);
    #[async_trait]
    impl Brain for ByRequest {
        async fn think(
            &self,
            req: BrainRequest,
            tx: mpsc::Sender<BrainEvent>,
        ) -> Result<(), BrainError> {
            let start = tokio::time::Instant::now();
            let Some((_, events, finish)) = self.0.iter().find(|(u, ..)| *u == req.utterance)
            else {
                return Ok(());
            };
            for (at, ev) in events {
                tokio::time::sleep_until(start + *at).await;
                tx.send(ev.clone()).await.ok();
            }
            match finish {
                Some(at) => {
                    tokio::time::sleep_until(start + *at).await;
                    Ok(())
                }
                None => std::future::pending().await,
            }
        }
    }

    fn speech(at: u64, text: &str) -> (Duration, BrainEvent) {
        (Duration::from_secs(at), BrainEvent::Speech(text.into()))
    }

    #[tokio::test(start_paused = true)]
    async fn the_runtime_stamps_brain_events_with_the_turn_it_was_given() {
        let brain = ByRequest(vec![
            (
                "tell me a story",
                vec![speech(3, "Old reply.")],
                Some(Duration::from_secs(4)),
            ),
            (
                "what time is it",
                vec![speech(0, "New reply.")],
                Some(Duration::ZERO),
            ),
        ]);
        let (h, ui) = start(Some(Arc::new(brain)));
        h.send(Event::Utterance("tell me a story".into()));
        tokio::time::sleep(Duration::from_secs(1)).await;
        h.send(Event::Interrupted);
        h.send(Event::Utterance("what time is it".into()));
        tokio::time::sleep(Duration::from_secs(5)).await;
        settle().await;
        // Turn 1's late speech and done (at 3 s and 4 s) are its own, so they are ignored.
        assert_eq!(ui.spoken(), vec!["New reply."]);
        assert_eq!(ui.last_status(), Some(Mode::FollowUp));
    }

    #[tokio::test(start_paused = true)]
    async fn a_talked_over_brain_that_times_out_says_nothing() {
        // Stage 1: no first event by 8 s.
        let brain = ByRequest(vec![
            ("tell me a story", vec![], None),
            (
                "what time is it",
                vec![speech(0, "Nine.")],
                Some(Duration::ZERO),
            ),
        ]);
        let (h, ui) = start(Some(Arc::new(brain)));
        h.send(Event::Utterance("tell me a story".into()));
        tokio::time::sleep(Duration::from_secs(1)).await;
        h.send(Event::Interrupted);
        h.send(Event::Utterance("what time is it".into()));
        tokio::time::sleep(Duration::from_secs(10)).await;
        settle().await;
        assert!(!apologised(&ui), "{:?}", ui.spoken());
        assert_eq!(ui.spoken(), vec!["Nine."]);
        assert_eq!(ui.last_status(), Some(Mode::FollowUp));

        // Stage 2: started in time, still running at 30 s.
        let brain = ByRequest(vec![
            ("tell me a story", vec![speech(1, "Starting.")], None),
            (
                "what time is it",
                vec![speech(0, "Nine.")],
                Some(Duration::ZERO),
            ),
        ]);
        let (h, ui) = start(Some(Arc::new(brain)));
        h.send(Event::Utterance("tell me a story".into()));
        tokio::time::sleep(Duration::from_secs(2)).await;
        h.send(Event::Interrupted);
        h.send(Event::Utterance("what time is it".into()));
        tokio::time::sleep(Duration::from_secs(31)).await;
        settle().await;
        assert!(!apologised(&ui), "{:?}", ui.spoken());
        assert_eq!(ui.spoken(), vec!["Starting.", "Nine."]);
    }

    /// Like `News`, but takes 3 s.
    struct SlowNews;
    #[async_trait]
    impl Module for SlowNews {
        fn actions(&self) -> Vec<ActionSpec> {
            vec![ActionSpec {
                name: "slow_news".into(),
                description: "d".into(),
                input_schema: json!({"type":"object","properties":{}}),
            }]
        }
        async fn handle(&self, a: &Action, s: &ScreenState) -> Result<ModuleOutput, ActionError> {
            tokio::time::sleep(Duration::from_secs(3)).await;
            News.handle(a, s).await
        }
    }

    #[tokio::test(start_paused = true)]
    async fn a_late_action_of_a_talked_over_turn_updates_the_screen_but_says_nothing() {
        let brain = ByRequest(vec![(
            "bring me the news",
            vec![(
                Duration::ZERO,
                BrainEvent::Action(Action::new("slow_news", json!({}))),
            )],
            Some(Duration::from_secs(10)),
        )]);
        let mut reg = Registry::new();
        reg.register(Box::new(SlowNews));
        let ui = Arc::new(Recorder::default());
        let (h, fut) = runtime("Manj", Some(Arc::new(brain)), Arc::new(reg), ui.clone());
        tokio::spawn(fut);
        h.send(Event::Utterance("bring me the news".into()));
        tokio::time::sleep(Duration::from_secs(1)).await;
        h.send(Event::Interrupted);
        tokio::time::sleep(Duration::from_secs(5)).await;
        settle().await;
        assert_eq!(ui.last_screen().expect("screen update").panels.len(), 1);
        assert!(ui.spoken().is_empty(), "{:?}", ui.spoken());
    }

    #[tokio::test(start_paused = true)]
    async fn own_voice_dropped_reaches_the_ui() {
        let (h, ui) = start(None);
        h.send(Event::Wake { hour: 20 });
        h.send(Event::Interrupted);
        h.send(Event::Utterance("good evening manj how can i help".into()));
        settle().await;
        let events = ui.0.lock().unwrap().clone();
        assert!(events.contains(&UiEvent::OwnVoiceDropped), "{events:?}");
        assert!(!events.iter().any(|e| matches!(e, UiEvent::Heard(_))));
        assert_eq!(ui.spoken(), vec!["Good evening, Manj. How can I help?"]);
    }
}
