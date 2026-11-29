//! The JARVIS window: wires the Rust parts together and relays events to the UI.

mod announce;
mod approvals;
mod board;
mod key;
mod logfile;
mod node_config;
mod server_mode;
#[cfg(windows)]
mod voice_mode;

use chrono::Timelike;
use jarvis_brain::ClaudeBrain;
use jarvis_core::action::Registry;
use jarvis_core::brain::Brain;
use jarvis_core::coordinator::{Event, Mode};
use jarvis_core::runtime::{runtime, Handle, Ui, UiEvent};
use jarvis_core::Speaks;
use jarvis_helper::hearing::{HearingRouter, Update};
use jarvis_helper::supervisor::{Supervisor, VoiceSlot};
use jarvis_helper::HelperVoice;
use jarvis_modules::{HttpFetch, LiveTvModule, NewsModule, ScreenModule, SourcesConfig};
use serde::Serialize;
use std::path::PathBuf;
use std::sync::{Arc, Mutex, OnceLock};
use std::time::Duration;
use tauri::{AppHandle, Emitter, Manager, State};

const USER_NAME: &str = "Manj";
const NEWS_REFRESH: Duration = Duration::from_secs(5 * 60);

/// The voice supervisor (Windows; `None` elsewhere). It fills the `VoiceSlot` (the voice
/// helper, or the built-in George voice); while the slot is empty, speech is a caption only on
/// Windows and the UI's stand-in voice elsewhere.
type VoiceSupervisor = Option<Arc<Supervisor>>;

/// Where a line to be said goes.
#[derive(Debug, PartialEq, Eq, Clone, Copy)]
enum SpeechRoute {
    /// The voice in the slot.
    Voice,
    /// The page's stand-in voice (`jarvis://speak`), off Windows only.
    StandIn,
    /// Nothing speaks; the caption shows the line.
    CaptionOnly,
}

/// No Windows voice on Windows: with no voice ready, a line is a caption only there.
fn speech_route(has_voice: bool) -> SpeechRoute {
    if has_voice {
        SpeechRoute::Voice
    } else if cfg!(windows) {
        SpeechRoute::CaptionOnly
    } else {
        SpeechRoute::StandIn
    }
}

/// Say `text` through the slot's voice, or as `speech_route` decides when there is none.
/// The caller has already shown the caption.
fn speak_or_caption(app: &AppHandle, voice: &VoiceSlot, text: &str) -> tauri::Result<()> {
    let ready = voice.lock().ok().and_then(|slot| slot.clone());
    match speech_route(ready.is_some()) {
        SpeechRoute::Voice => {
            if let Some(v) = ready {
                v.speak(text);
            }
            Ok(())
        }
        SpeechRoute::StandIn => app.emit("jarvis://speak", text),
        SpeechRoute::CaptionOnly => Ok(()),
    }
}

/// The microphone and the ears, once their models are ready.
struct Listening {
    ears: jarvis_ears::Ears,
    mic: jarvis_ears::capture::Mic,
}

impl Listening {
    /// Apply what the hearing router changed for the mic and the ears. The mic is on whenever
    /// something listens (the ears for a command or for the wake word, or the voice helper);
    /// off while nothing does, such as when the mic was turned off ("stop listening").
    fn apply(&self, u: Update) {
        if let Some(on) = u.mic {
            self.mic.set_active(on);
        }
        if let Some(on) = u.ears_command {
            self.ears.set_listening(on);
        }
        if let Some(on) = u.ears_wake {
            self.ears.set_wake(on);
        }
    }
}

/// Who hears (R28): the app's ears or the voice helper. The router decides; this applies what
/// it changed, under one lock, so changes from the runtime (JARVIS's mode), the ears and the
/// helper (ready, closed, stopped) are applied in the order they were made.
struct HearingHub {
    state: Mutex<HearingState>,
    /// The coordinator, for `Event::TalkOver` and what the helper heard. Set in `setup` before
    /// anything that can change the router is spawned.
    jarvis: OnceLock<Handle>,
    /// What a spoken approval needs. Set in `setup` with `jarvis`.
    #[cfg(windows)]
    heard: OnceLock<HeardCtx>,
}

struct HearingState {
    router: HearingRouter,
    /// The microphone and the ears, once their models are ready.
    ears: Option<Listening>,
    /// The voice of the helper that is the voice now, whether or not it listens.
    helper: Option<Arc<HelperVoice>>,
}

impl Default for HearingHub {
    fn default() -> Self {
        HearingHub {
            // Talk-over stays off until voice.toml is read (`voice_mode::start`).
            state: Mutex::new(HearingState {
                router: HearingRouter::new(false),
                ears: None,
                helper: None,
            }),
            jarvis: OnceLock::new(),
            #[cfg(windows)]
            heard: OnceLock::new(),
        }
    }
}

impl HearingHub {
    /// Change the router's inputs with `f` and apply the update it returns, under the lock.
    /// Everything applied here only queues a message (ears, mic, helper, coordinator): nothing
    /// blocks or calls back into the hub.
    fn change(&self, f: impl FnOnce(&mut HearingState) -> Update) {
        let mut s = self.state.lock().unwrap_or_else(|p| p.into_inner());
        let u = f(&mut s);
        if let Some(l) = &s.ears {
            l.apply(u);
        }
        if let (Some(on), Some(helper)) = (u.helper_listen, &s.helper) {
            helper.listen(on);
        }
        if let (Some(on), Some(jarvis)) = (u.talk_over, self.jarvis.get()) {
            jarvis.send(Event::TalkOver(on));
        }
    }

    /// George is about to be stopped (`UiEvent::StopSpeaking`, before the voice's `stop`): if
    /// the helper is the voice and speaking now, the next `heard` may not decide an approval
    /// (R31; the router ignores a helper that does not listen). Takes only the hub's lock.
    fn stopping(&self) {
        let mut s = self.state.lock().unwrap_or_else(|p| p.into_inner());
        let speaking = s.helper.as_ref().is_some_and(|h| h.is_speaking());
        if let (true, Some(generation)) = (speaking, s.router.helper()) {
            s.router.stopped_while_speaking(generation);
        }
    }
}

/// The voice helper's side of the hub (R28, R29). The `generation` is `voice_mode`'s: the
/// router ignores every helper but the current one.
#[cfg(windows)]
impl HearingHub {
    /// The helper of `generation` is the voice now. Its `listens` is read under the lock: the
    /// link clears it before it reports `Closed`, so a helper that closes meanwhile is either
    /// seen as not listening here or removed by its `Closed` straight after.
    fn helper_ready(&self, generation: u64, voice: Arc<HelperVoice>) {
        self.change(|s| {
            let listens = voice.listens();
            s.helper = Some(voice);
            s.router.helper_ready(generation, listens)
        });
    }

    /// The helper of `generation` closed or was stopped: the ears take over at once.
    fn helper_gone(&self, generation: u64) {
        self.change(|s| {
            if s.router.helper() == Some(generation) {
                s.helper = None;
            }
            s.router.helper_gone(generation)
        });
    }

    /// The helper's `interrupted` (`current`: for the bridge's current turn), on its reader
    /// thread: a current one goes straight into the coordinator's one channel, before the
    /// `heard` that follows it on the same thread; a stale one only holds that `heard` back.
    fn interrupted(&self, generation: u64, current: bool) {
        let pass = self
            .state
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .router
            .interrupted(generation, current);
        if let (true, Some(jarvis)) = (pass, self.jarvis.get()) {
            jarvis.send(Event::Interrupted);
        }
    }

    /// The helper's `heard`, on its reader thread. The lock is released before `on_heard`.
    fn heard(&self, generation: u64, text: String) {
        let routed = self
            .state
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .router
            .heard(generation);
        if let Some(may_decide) = routed {
            on_heard(self, text, HeardBy::Helper { may_decide });
        }
    }
}

/// What `on_heard` needs to take a spoken approval.
#[cfg(windows)]
struct HeardCtx {
    app: AppHandle,
    voice: VoiceSlot,
    node: approvals::NodeSlot,
}

/// Who heard a line.
#[cfg(windows)]
#[derive(Clone, Copy)]
enum HeardBy {
    /// The app's ears: their text is already trimmed and filtered for noise, and they never
    /// hear George.
    Ears,
    /// The voice helper. `may_decide` is false for the first line after an `interrupted`: it
    /// may be George's own word (R29).
    Helper { may_decide: bool },
}

/// Something heard, by the ears or the voice helper: a spoken approval decision, or an
/// utterance for the coordinator.
#[cfg(windows)]
fn on_heard(hub: &HearingHub, text: String, by: HeardBy) {
    let (Some(ctx), Some(jarvis)) = (hub.heard.get(), hub.jarvis.get()) else {
        return;
    };
    let (text, may_decide) = match by {
        HeardBy::Ears => (text, true),
        HeardBy::Helper { may_decide } => {
            // The ears' own filter (`Ears`), applied once to the helper's text.
            if jarvis_ears::is_noise(&text) {
                return;
            }
            (text.trim().to_string(), may_decide)
        }
    };
    tracing::debug!(chars = text.chars().count(), "heard");
    if !may_decide && approvals::is_open_decision(&ctx.node, &text) {
        // Perhaps George's own "approve" (R29): decided by nobody, and no paid request either.
        tracing::info!("spoken_decision_held_back");
        return;
    }
    if may_decide {
        let (app, voice) = (ctx.app.clone(), ctx.voice.clone());
        if approvals::take_spoken_decision(&ctx.node, &text, true, move |line| {
            speak_locally(&app, &voice, line)
        }) {
            // Taken here, so the coordinator never reports it heard.
            board::heard(&text);
            return;
        }
    }
    jarvis.send(Event::Utterance(text));
}

/// JARVIS's latest mode, for the Board's typed line.
type ModeCell = Arc<Mutex<Mode>>;

struct TauriUi {
    app: AppHandle,
    voice: VoiceSlot,
    hearing: Arc<HearingHub>,
    clock: server_mode::TurnClock,
    announcer: Arc<announce::Announcer>,
    mode: ModeCell,
}

impl Ui for TauriUi {
    fn emit(&self, ev: UiEvent) {
        let app = &self.app;
        let r = match ev {
            UiEvent::Screen(v) => app.emit("jarvis://screen", v),
            UiEvent::Speak(s) => {
                board::spoke(&s);
                // A piece with nothing to say is never sent to the helper: it starts no clock.
                if jarvis_helper::link::speakable(&s) {
                    self.clock.speaking();
                }
                let _ = app.emit("jarvis://caption", &s);
                speak_or_caption(app, &self.voice, &s)
            }
            UiEvent::StopSpeaking => {
                // Before the stop, and with no other lock held (R31).
                self.hearing.stopping();
                if let Some(v) = self.voice.lock().ok().as_deref().and_then(Option::as_ref) {
                    v.stop();
                }
                app.emit("jarvis://stop_speaking", ())
            }
            UiEvent::Heard(s) => {
                board::heard(&s);
                self.clock.heard();
                app.emit("jarvis://heard", s)
            }
            UiEvent::Status(m) => {
                if m == Mode::Idle {
                    self.clock.cancel();
                }
                if let Ok(mut cell) = self.mode.lock() {
                    *cell = m;
                }
                self.hearing.change(|s| s.router.set_mode(m));
                let r = app.emit("jarvis://status", m);
                // Results Jarvis reported on its own, held until JARVIS was free.
                for line in self.announcer.mode(m) {
                    announce_locally(app, &self.voice, &line);
                }
                r
            }
            UiEvent::Mic(on) => app.emit("jarvis://mic", on),
            UiEvent::Quit => {
                // Let "Goodbye" play before the window closes.
                let app = app.clone();
                tauri::async_runtime::spawn(async move {
                    tokio::time::sleep(Duration::from_millis(1600)).await;
                    app.exit(0);
                });
                Ok(())
            }
            UiEvent::OwnVoiceDropped => {
                // A count only: the dropped words are never logged.
                use std::sync::atomic::{AtomicU64, Ordering};
                static DROPPED: AtomicU64 = AtomicU64::new(0);
                let count = DROPPED.fetch_add(1, Ordering::Relaxed) + 1;
                tracing::info!(count, "own_voice_dropped");
                Ok(())
            }
        };
        if let Err(e) = r {
            tracing::warn!(error = %e, "emit failed");
        }
    }
}

fn local_hour() -> u32 {
    chrono::Local::now().hour()
}

#[tauri::command]
fn tap(jarvis: State<'_, Handle>) {
    jarvis.send(Event::Tap { hour: local_hour() });
}

#[tauri::command]
fn say(
    text: String,
    jarvis: State<'_, Handle>,
    node: State<'_, approvals::NodeSlot>,
    voice: State<'_, VoiceSlot>,
    app: AppHandle,
) {
    say_text(text, true, &jarvis, &node, &voice, &app);
}

/// The Board's "Type instead of speaking" box. Its own command, so that the Board window can
/// be allowed this and not the main window's `say`, and with two differences:
/// - it never decides an approval (the Board shows untrusted content);
/// - it says why when the line would be dropped (the coordinator takes nothing while it is
///   thinking), so the text stays in the box. A typed line wakes Jarvis after "stop
///   listening" (`Event::Typed`).
#[tauri::command]
fn board_say(
    text: String,
    jarvis: State<'_, Handle>,
    node: State<'_, approvals::NodeSlot>,
    voice: State<'_, VoiceSlot>,
    mode: State<'_, ModeCell>,
    app: AppHandle,
) -> Result<(), String> {
    if matches!(mode.lock().map(|m| *m), Ok(Mode::Thinking)) {
        return Err("Jarvis is busy. Try again in a moment.".to_owned());
    }
    say_text(text, false, &jarvis, &node, &voice, &app);
    Ok(())
}

/// A typed line, from either window. `may_decide`: whether an approval phrase may decide.
fn say_text(
    text: String,
    may_decide: bool,
    jarvis: &Handle,
    node: &approvals::NodeSlot,
    voice: &VoiceSlot,
    app: &AppHandle,
) {
    // Typed stand-in for the microphone until Milestone B; length-capped.
    let text: String = text.chars().take(500).collect();
    // For the Board's conversation: this line, when it is heard, was typed.
    board::typed(&text);
    let (app, voice) = (app.clone(), voice.clone());
    if approvals::take_spoken_decision(node, &text, may_decide, move |line| {
        speak_locally(&app, &voice, line)
    }) {
        // Taken here, so the coordinator never reports it heard: record it ourselves.
        board::heard(&text);
        return;
    }
    // Typed, so it also wakes Jarvis after "stop listening".
    jarvis.send(Event::Typed(text));
}

/// Say a line in George's voice (or the stand-in, or as a caption only), outside the
/// coordinator.
fn speak_locally(app: &AppHandle, voice: &VoiceSlot, text: &str) {
    board::spoke(text);
    say_aloud(app, voice, text);
}

/// Say something Jarvis reports on its own (the result of earlier work, a Board headline, or
/// what went wrong). For the Board it is a line of the conversation that also ends "Jarvis is
/// working".
fn announce_locally(app: &AppHandle, voice: &VoiceSlot, text: &str) {
    board::announced(text);
    say_aloud(app, voice, text);
}

fn say_aloud(app: &AppHandle, voice: &VoiceSlot, text: &str) {
    // So the coordinator recognises this line's echo after a talk-over (R24). Before the
    // runtime's handle is managed there is no coordinator to tell.
    if let Some(jarvis) = app.try_state::<Handle>() {
        jarvis.send(Event::SpokeLocally(text.to_string()));
    }
    let _ = app.emit("jarvis://caption", text);
    let _ = speak_or_caption(app, voice, text);
}

/// The live player said this channel won't play here; try the next one.
#[tauri::command]
fn video_failed(jarvis: State<'_, Handle>) {
    jarvis.send(Event::VideoFailed);
}

/// F11: switch between JARVIS's window and full screen.
#[tauri::command]
fn toggle_fullscreen(window: tauri::WebviewWindow) -> Result<(), String> {
    let full = window.is_fullscreen().map_err(|e| e.to_string())?;
    window.set_fullscreen(!full).map_err(|e| e.to_string())
}

/// Emergency exit (Esc key): closes immediately.
#[tauri::command]
fn quit(app: AppHandle) {
    app.exit(0);
}

/// Typing stays on until the microphone arrives (Milestone B).
#[tauri::command]
fn typed_input_enabled() -> bool {
    true
}

/// First run: the UI asks for the key once if none is stored (never in server mode, where
/// the key isn't read at all).
#[tauri::command]
fn needs_key(mode: State<'_, server_mode::Mode>) -> bool {
    !mode.server() && mode.error.is_none() && key::load().is_none()
}

/// Save the pasted key to Credential Manager, then restart so the brain picks it up.
#[tauri::command]
fn save_key(key: String, app: AppHandle) -> Result<(), String> {
    let k = key::clean_key(&key)?;
    key::save(&k)?;
    app.restart();
}

fn brain() -> Option<Arc<dyn Brain>> {
    let key = key::load()?;
    let model = std::env::var("JARVIS_MODEL").ok();
    Some(Arc::new(ClaudeBrain::new(key, model, USER_NAME)))
}

#[derive(Clone, Serialize)]
struct VoiceStatus {
    state: &'static str,
    percent: u8,
}

/// The voice's latest status, for a page that started listening late. Without a supervisor:
/// `unavailable` on Windows (no data folder), `ready` elsewhere (the stand-in voice).
#[tauri::command]
fn voice_status(supervisor: State<'_, VoiceSupervisor>) -> VoiceStatus {
    match supervisor.inner() {
        Some(s) => {
            let status = s.status();
            VoiceStatus {
                state: status.state(),
                percent: status.percent(),
            }
        }
        // Windows without a supervisor (no data folder): nothing can speak. Elsewhere the
        // stand-in voice is always there.
        None => VoiceStatus {
            state: if cfg!(windows) {
                "unavailable"
            } else {
                "ready"
            },
            percent: 0,
        },
    }
}

/// "Try again" after the voice was unavailable.
#[tauri::command]
async fn retry_voice(supervisor: State<'_, VoiceSupervisor>) -> Result<(), String> {
    let supervisor = supervisor.inner().clone();
    if let Some(s) = supervisor {
        s.retry().await;
    }
    Ok(())
}

/// Download the listening models the first time, load them, open the mic.
#[cfg(windows)]
async fn prepare_ears(
    app: AppHandle,
    hearing: Arc<HearingHub>,
    voice: VoiceSlot,
    models_dir: PathBuf,
    jarvis: Handle,
) {
    use jarvis_ears::models::*;
    use jarvis_ears::sherpa::{KeywordWake, SileroVad, Whisper};
    use jarvis_ears::{capture::start_microphone, Ears, WakeDetector};
    use jarvis_voice::model::{ensure_archive, ensure_files, HttpDownload, ModelFile};

    let status = |state: &'static str, percent: u8| {
        let _ = app.emit("jarvis://ears_status", VoiceStatus { state, percent });
    };
    let dl = HttpDownload::default();
    let whisper_files = [
        ModelFile {
            url: WHISPER_ENCODER_URL,
            name: WHISPER_ENCODER,
        },
        ModelFile {
            url: WHISPER_DECODER_URL,
            name: WHISPER_DECODER,
        },
        ModelFile {
            url: WHISPER_TOKENS_URL,
            name: WHISPER_TOKENS,
        },
    ];
    let progress = |p: u8| status("downloading", p);
    let dirs = async {
        let w = ensure_files(&models_dir, WHISPER_DIR, &whisper_files, &dl, &progress).await?;
        let v = ensure_files(
            &models_dir,
            VAD_DIR,
            &[ModelFile {
                url: VAD_URL,
                name: VAD_FILE,
            }],
            &dl,
            &|_| {},
        )
        .await?;
        Ok::<_, String>((w, v))
    };
    let (whisper_dir, vad_dir) = match dirs.await {
        Ok(d) => d,
        Err(e) => {
            tracing::warn!(error = %e, "listening models unavailable; typing still works");
            status("unavailable", 0);
            return;
        }
    };
    status("loading", 100);
    let loaded = tokio::task::spawn_blocking(move || {
        Ok::<_, String>((
            SileroVad::load(&vad_dir.join(VAD_FILE))?,
            Whisper::load(&whisper_dir)?,
        ))
    })
    .await;
    let (vad, whisper) = match loaded {
        Ok(Ok(m)) => m,
        Ok(Err(e)) => {
            tracing::warn!(error = %e, "couldn't load the listening models");
            status("unavailable", 0);
            return;
        }
        Err(e) => {
            tracing::warn!(error = %e, "listening loader crashed");
            status("unavailable", 0);
            return;
        }
    };
    // Never listen to George.
    let speaking = Arc::new(move || {
        voice
            .lock()
            .ok()
            .and_then(|v| v.as_ref().map(|v| v.is_speaking()))
            .unwrap_or(false)
    });
    // "Hey Jarvis": optional. Without it, tapping and typing work as before.
    let wake_dir = ensure_archive(
        &models_dir,
        KWS_DIR,
        KWS_URL,
        KWS_ARCHIVE_DIR,
        KWS_FILES,
        &dl,
        &|_| {},
    )
    .await;
    let wake_detector = match wake_dir {
        Ok(dir) => match tokio::task::spawn_blocking(move || KeywordWake::load(&dir)).await {
            Ok(Ok(w)) => Some(Box::new(w) as Box<dyn WakeDetector>),
            Ok(Err(e)) => {
                tracing::warn!(error = %e, "couldn't load the wake word; tap or type instead");
                None
            }
            Err(e) => {
                tracing::warn!(error = %e, "wake-word loader crashed");
                None
            }
        },
        Err(e) => {
            tracing::warn!(error = %e, "wake-word model unavailable; tap or type instead");
            None
        }
    };
    let has_wake = wake_detector.is_some();
    let (wake_app, wake_jarvis) = (app.clone(), jarvis);
    let wake = wake_detector.map(|w| {
        let fire: Box<dyn FnMut() + Send> = Box::new(move || {
            bring_to_front(&wake_app);
            wake_jarvis.send(Event::Wake { hour: local_hour() });
        });
        (w, fire)
    });
    // A spoken "approve" / "deny" is answered in `on_heard`, not by the coordinator.
    let heard_by_ears = hearing.clone();
    let ears = Ears::start_with_wake(
        Box::new(vad),
        Box::new(whisper),
        speaking,
        Box::new(move |text| on_heard(&heard_by_ears, text, HeardBy::Ears)),
        wake,
    );
    let feed = ears.clone();
    match start_microphone(move |chunk| feed.push_audio(chunk)) {
        Ok(mic) => {
            let l = Listening { ears, mic };
            // Catch up with whatever JARVIS is doing now (idle: start listening for the phrase).
            hearing.change(|s| {
                s.ears = Some(l);
                s.router.ears_ready(has_wake)
            });
            tracing::info!(wake_word = has_wake, "listening is ready");
            status("ready", 100);
        }
        Err(e) => {
            tracing::warn!(error = %e, "no microphone; typing still works");
            status("no_mic", 0);
        }
    }
}

#[cfg(not(windows))]
async fn prepare_ears(
    _app: AppHandle,
    _hearing: Arc<HearingHub>,
    _voice: VoiceSlot,
    _models_dir: PathBuf,
    _jarvis: Handle,
) {
    let _: Option<Listening> = None;
}

/// The installer's build number, set by the Windows installer workflow (`JARVIS_BUILD`).
#[tauri::command]
fn build_label() -> String {
    match option_env!("JARVIS_BUILD") {
        Some(n) if !n.is_empty() => format!("build {n}"),
        _ => "dev build".into(),
    }
}

/// Show, restore and focus the main window.
fn bring_to_front(app: &AppHandle) {
    if let Some(w) = app.get_webview_window("main") {
        let _ = w.show();
        let _ = w.unminimize();
        let _ = w.set_focus();
    }
}

pub fn run() {
    // The context first: its identifier names the log folder, and logging starts before
    // any app handle exists. The guard flushes the log file when `run` returns.
    let context = tauri::generate_context!();
    let log_dir = logfile::dir_for(&context.config().identifier);
    let _log_guard = logfile::init(log_dir.as_deref());
    match &log_dir {
        Some(dir) => tracing::info!(path = %dir.display(), "log folder"),
        None => tracing::warn!("no log folder: the per-user data folder is unknown"),
    }

    tauri::Builder::default()
        // One JARVIS at a time (live check, 25 Nov): a second copy can't open the node's
        // journal, so it had no brain and blamed a missing key. Starting JARVIS again now
        // brings the running window to the front instead. Registered first, as the plugin
        // requires.
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            bring_to_front(app);
        }))
        // Only for `board_open_link` (Rust side). No window is granted the plugin's own
        // commands, and its script that takes over link clicks in every page is left out.
        .plugin(
            tauri_plugin_opener::Builder::new()
                .open_js_links_on_click(false)
                .build(),
        )
        .setup(move |app| {
            if let (Some(expected), Ok(data)) = (&log_dir, app.path().app_local_data_dir()) {
                if *expected != data.join("logs") {
                    tracing::warn!(
                        log_folder = %expected.display(),
                        app_data_logs = %data.join("logs").display(),
                        "the log folder is not under the app data folder"
                    );
                }
            }
            let cfg = SourcesConfig::default_config();
            let news = Arc::new(NewsModule::new(
                cfg.feeds.clone(),
                Arc::new(HttpFetch::new()),
            ));

            let mut registry = Registry::new();
            registry.register(Box::new(news.clone()));
            registry.register(Box::new(LiveTvModule::new(cfg.channels.clone())));
            registry.register(Box::new(ScreenModule));

            // Which brain: node.toml in the data folder (none: today's Claude brain).
            let node: approvals::NodeSlot = Arc::default();
            let data_dir = app.path().app_local_data_dir().ok();
            let config = match &data_dir {
                Some(dir) => node_config::load(dir),
                None => Ok(node_config::NodeConfig::default()),
            };
            let (brain, mode) = match config {
                Ok(c) if c.brain == node_config::BrainChoice::Server => {
                    let dir = data_dir.clone().expect("a config was read from it");
                    match server_mode::start(app.handle(), &c, &dir, &node) {
                        Ok(b) => {
                            tracing::info!("brain: the Jarvis server");
                            (
                                Some(b),
                                server_mode::Mode {
                                    brain: c.brain,
                                    error: None,
                                },
                            )
                        }
                        Err(e) => {
                            tracing::error!(error = %e, "server mode couldn't start");
                            (
                                None,
                                server_mode::Mode {
                                    brain: c.brain,
                                    error: Some(e),
                                },
                            )
                        }
                    }
                }
                Ok(c) => {
                    let b = brain();
                    if b.is_none() {
                        tracing::warn!(
                            "no Anthropic key stored yet; only local commands will work"
                        );
                    }
                    (
                        b,
                        server_mode::Mode {
                            brain: c.brain,
                            error: None,
                        },
                    )
                }
                Err(e) => {
                    // A wrong node.toml is shown, never silently replaced by another brain.
                    tracing::error!(error = %e, "node.toml");
                    let mode = server_mode::Mode {
                        brain: node_config::BrainChoice::Claude,
                        error: Some(e),
                    };
                    (None, mode)
                }
            };
            app.manage(mode);
            let voice: VoiceSlot = Arc::new(Mutex::new(None));
            let clock = server_mode::TurnClock::default();
            let hearing = Arc::new(HearingHub::default());
            // The voice supervisor, built now and started below, before the ears.
            #[cfg(windows)]
            let voice_start = data_dir.as_deref().map(|dir| {
                voice_mode::start(
                    app.handle(),
                    voice.clone(),
                    dir,
                    clock.clone(),
                    hearing.clone(),
                )
            });
            #[cfg(windows)]
            let supervisor: VoiceSupervisor = voice_start.as_ref().map(|(s, _)| s.clone());
            #[cfg(not(windows))]
            let supervisor: VoiceSupervisor = None;
            app.manage(supervisor);
            let mode: ModeCell = Arc::new(Mutex::new(Mode::Idle));
            app.manage(mode.clone());
            let announcer = Arc::new(announce::Announcer::default());
            if let Some(n) = node.lock().ok().and_then(|n| n.clone()) {
                let (app, voice) = (app.handle().clone(), voice.clone());
                tauri::async_runtime::spawn(announce::run(
                    n.subscribe_replies(),
                    announcer.clone(),
                    move |line| announce_locally(&app, &voice, line),
                ));
            }
            let ui = Arc::new(TauriUi {
                app: app.handle().clone(),
                voice: voice.clone(),
                hearing: hearing.clone(),
                clock,
                announcer: announcer.clone(),
                mode,
            });
            let (handle, fut) = runtime(USER_NAME, brain, Arc::new(registry), ui);
            // Before anything is spawned that could change who hears or hear something.
            let _ = hearing.jarvis.set(handle.clone());
            #[cfg(windows)]
            let _ = hearing.heard.set(HeardCtx {
                app: app.handle().clone(),
                voice: voice.clone(),
                node: node.clone(),
            });
            board::create(app.handle());
            // The Board (slice 1) is the server's: it opens only when the node runs, and by
            // itself only on a monitor of its own.
            let running = node.lock().ok().and_then(|n| n.clone());
            if let Some(running) = running {
                board::start_recorder(app.handle(), &running);
                board::open_at_start(app.handle());
            }
            app.manage(node);
            app.manage(voice.clone());
            tauri::async_runtime::spawn(fut);
            match app.path().app_local_data_dir() {
                Ok(dir) => {
                    let (app_handle, jarvis) = (app.handle().clone(), handle.clone());
                    let models = dir.join("models");
                    tauri::async_runtime::spawn(async move {
                        // Voice first (the helper, or George built in), then hearing; one
                        // download at a time.
                        #[cfg(windows)]
                        if let Some((supervisor, engine)) = voice_start {
                            supervisor.start(engine).await;
                        }
                        prepare_ears(app_handle, hearing, voice, models, jarvis).await;
                    });
                }
                Err(e) if cfg!(windows) => {
                    tracing::warn!(error = %e, "no data folder; JARVIS has no voice")
                }
                Err(e) => tracing::warn!(error = %e, "no data folder; using the stand-in voice"),
            }
            app.manage(handle);

            // Keep headlines warm so "bring me the news" never waits on the network.
            tauri::async_runtime::spawn(async move {
                loop {
                    let failed = news.refresh().await;
                    if !failed.is_empty() {
                        tracing::warn!(?failed, "some feeds failed");
                    }
                    tokio::time::sleep(NEWS_REFRESH).await;
                }
            });
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            tap,
            say,
            quit,
            video_failed,
            toggle_fullscreen,
            typed_input_enabled,
            needs_key,
            save_key,
            approvals::decide_approval,
            server_mode::node_status,
            server_mode::enrol,
            server_mode::forget_claude_key,
            build_label,
            board::board_snapshot,
            board::board_set_state,
            board::board_rendered,
            board::board_clear_closed,
            board::board_open,
            board::board_open_link,
            board::board_canvas_address,
            board::board_canvas_served,
            board_say,
            voice_status,
            retry_voice
        ])
        .on_window_event(board::on_window_event)
        .build(context)
        .expect("error while running JARVIS")
        .run(|app, event| {
            // Every way out (Esc, "quit", closing the window) ends here: stop the voice helper.
            // It also exits by itself when its stdin closes.
            if matches!(event, tauri::RunEvent::Exit) {
                if let Some(Some(supervisor)) = app.try_state::<VoiceSupervisor>().as_deref() {
                    supervisor.shutdown();
                }
            }
        });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_ready_voice_always_speaks() {
        assert_eq!(speech_route(true), SpeechRoute::Voice);
    }

    #[cfg(windows)]
    #[test]
    fn no_voice_means_caption_only_never_the_windows_voice() {
        assert_eq!(speech_route(false), SpeechRoute::CaptionOnly);
    }

    #[cfg(not(windows))]
    #[test]
    fn no_voice_uses_the_stand_in_off_windows() {
        assert_eq!(speech_route(false), SpeechRoute::StandIn);
    }
}
