//! Message shapes. They match `helper/jarvis_voice_helper/protocol.py`.

use serde::{Deserialize, Serialize};

pub const PROTOCOL_VERSION: u32 = 2;

/// The settings the helper needs to start its speaker (`hello.settings`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HelperSettings {
    pub voice: String,
    pub tts_speed: f32,
    pub model_path: String,
    pub voices_path: String,
    /// Serialised as `null` when absent.
    pub output_device: Option<i32>,
    /// Words in the short first piece of a reply (0 turns it off).
    pub first_chunk_max_words: u32,
    /// Left out of the hello when `None`: the helper then opens no microphone.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub listen: Option<ListenSettings>,
    pub talk_over: TalkOverSettings,
}

/// `hello.settings.listen`. The ranges are those of `voice.toml` (see `voice_config`); the
/// helper checks them again and refuses a hello that is outside them.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ListenSettings {
    pub enabled: bool,
    pub whisper_path: String,
    /// A device index like `output_device`; serialised as `null` when absent (the default).
    pub input_device: Option<i32>,
    pub vad_threshold: f32,
    pub vad_min_speech_ms: u32,
    pub vad_pre_roll_ms: u32,
    pub smart_turn: bool,
    pub end_of_turn_silence_ms: u32,
    pub max_turn_s: u32,
}

/// `hello.settings.talk_over`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TalkOverSettings {
    pub enabled: bool,
    pub duck_on_speech: bool,
    pub duck_volume: f32,
    pub duck_fade_ms: u32,
    pub barge_in_after_ms: u32,
    pub stop_fade_ms: u32,
    pub resume_if_false_alarm: bool,
    pub resume_fade_ms: u32,
}

/// App to helper.
#[derive(Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum ToHelper {
    Hello {
        protocol: u32,
        settings: HelperSettings,
    },
    Say {
        turn: u64,
        text: String,
    },
    Stop,
    /// Turn the microphone on or off (`HelperVoice::listen`, as the hearing router decides).
    Listen {
        on: bool,
    },
    Shutdown,
}

/// Helper to app. Unknown fields are ignored; an unknown `type` fails to parse and is dropped.
#[derive(Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum FromHelper {
    Ready {
        helper_version: String,
        /// Whether the helper opened the microphone; absent means no.
        #[serde(default)]
        listens: bool,
    },
    Speaking {
        on: bool,
        /// The reply (`say` turn) this is about. Absent from a helper that does not say.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        turn: Option<u64>,
    },
    /// The user started or stopped talking.
    UserSpeaking {
        on: bool,
    },
    /// What the user said: one line, never empty. Never log it.
    Heard {
        text: String,
    },
    /// The helper stopped speaking `turn` because the user talked over it.
    Interrupted {
        turn: u64,
    },
    Error {
        code: String,
        message: String,
    },
}

// By hand, not derived: a derived `Debug` would print what JARVIS is about to say if anyone
// logged a `ToHelper`. `Say` shows only its length; the others print as the derive would.
impl std::fmt::Debug for ToHelper {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Hello { protocol, settings } => f
                .debug_struct("Hello")
                .field("protocol", protocol)
                .field("settings", settings)
                .finish(),
            Self::Say { turn, text } => f
                .debug_struct("Say")
                .field("turn", turn)
                .field("chars", &text.chars().count())
                .finish(),
            Self::Stop => f.write_str("Stop"),
            Self::Listen { on } => f.debug_struct("Listen").field("on", on).finish(),
            Self::Shutdown => f.write_str("Shutdown"),
        }
    }
}

// By hand, not derived: a derived `Debug` would print what the user said if anyone logged a
// `FromHelper`. `Heard` shows only its length; the others print as the derive would.
impl std::fmt::Debug for FromHelper {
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
            Self::Speaking { on, turn: None } => {
                f.debug_struct("Speaking").field("on", on).finish()
            }
            Self::Speaking {
                on,
                turn: Some(turn),
            } => f
                .debug_struct("Speaking")
                .field("on", on)
                .field("turn", turn)
                .finish(),
            Self::UserSpeaking { on } => f.debug_struct("UserSpeaking").field("on", on).finish(),
            Self::Heard { text } => f
                .debug_struct("Heard")
                .field("chars", &text.chars().count())
                .finish(),
            Self::Interrupted { turn } => {
                f.debug_struct("Interrupted").field("turn", turn).finish()
            }
            Self::Error { code, message } => f
                .debug_struct("Error")
                .field("code", code)
                .field("message", message)
                .finish(),
        }
    }
}

impl FromHelper {
    /// Parse one line; `None` for anything unusable: bad JSON, an unknown `type`, a wrong field
    /// type, or a `heard` with no text. Never logs the line (it may hold what the user said).
    pub fn parse_line(line: &str) -> Option<FromHelper> {
        match serde_json::from_str::<FromHelper>(line) {
            Ok(FromHelper::Heard { text }) if text.trim().is_empty() => None,
            Ok(msg) => Some(msg),
            Err(_) => None,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{json, Value};

    /// The one file both sides read: `helper/tests/fixtures/protocol_v2.jsonl`.
    const FIXTURE: &str = include_str!("../../../helper/tests/fixtures/protocol_v2.jsonl");

    const KNOWN_FROM_HELPER: [&str; 6] = [
        "ready",
        "speaking",
        "user_speaking",
        "heard",
        "interrupted",
        "error",
    ];

    fn entries() -> Vec<Value> {
        FIXTURE
            .lines()
            .filter(|l| !l.trim().is_empty())
            .map(|l| serde_json::from_str(l).expect("fixture line is JSON"))
            .collect()
    }

    // The app parses only from_helper lines. The to_helper lines (hello ranges and the like) are
    // validated by the helper, so this test skips them; the Python test reads them.
    #[test]
    fn every_fixture_line_parses_or_is_refused_as_marked() {
        let mut checked = 0;
        for e in entries() {
            if e["dir"] != "from_helper" {
                continue;
            }
            checked += 1;
            let why = e["why"].as_str().unwrap();
            let kind = e["msg"]["type"].as_str().unwrap();
            let parsed = FromHelper::parse_line(&e["msg"].to_string());
            if e["ok"] == true && KNOWN_FROM_HELPER.contains(&kind) {
                assert!(parsed.is_some(), "{why}");
            } else if e["ok"] == true {
                assert!(parsed.is_none(), "{why}: an unknown type is ignored");
            } else {
                assert!(parsed.is_none(), "{why}");
            }
        }
        assert!(checked >= 15, "only {checked} from_helper lines");
    }

    #[test]
    fn the_new_helper_messages_parse_to_their_variants() {
        let p = |v: Value| FromHelper::parse_line(&v.to_string());
        assert_eq!(
            p(json!({"type":"ready","protocol":2,"helper_version":"2","voice":"v","listens":true})),
            Some(FromHelper::Ready {
                helper_version: "2".into(),
                listens: true
            })
        );
        assert_eq!(
            p(json!({"type":"ready","helper_version":"2"})),
            Some(FromHelper::Ready {
                helper_version: "2".into(),
                listens: false
            })
        );
        assert_eq!(
            p(json!({"type":"user_speaking","on":true})),
            Some(FromHelper::UserSpeaking { on: true })
        );
        assert_eq!(
            p(json!({"type":"heard","text":"what time is it"})),
            Some(FromHelper::Heard {
                text: "what time is it".into()
            })
        );
        assert_eq!(
            p(json!({"type":"interrupted","turn":7})),
            Some(FromHelper::Interrupted { turn: 7 })
        );
        assert_eq!(p(json!({"type":"heard","text":""})), None);
    }

    #[test]
    fn speaking_may_carry_the_turn() {
        let p = |v: Value| FromHelper::parse_line(&v.to_string());
        assert_eq!(
            p(json!({"type":"speaking","on":true,"turn":7})),
            Some(FromHelper::Speaking {
                on: true,
                turn: Some(7)
            })
        );
        assert_eq!(
            p(json!({"type":"speaking","on":false})),
            Some(FromHelper::Speaking {
                on: false,
                turn: None
            })
        );
        assert_eq!(
            format!(
                "{:?}",
                FromHelper::Speaking {
                    on: true,
                    turn: Some(7)
                }
            ),
            "Speaking { on: true, turn: 7 }"
        );
    }

    #[test]
    fn the_debug_form_of_heard_hides_the_text() {
        let text = "open the pod bay doors";
        let shown = format!("{:?}", FromHelper::Heard { text: text.into() });
        assert!(!shown.contains("pod bay"), "{shown}");
        assert!(shown.contains("chars: 22"), "{shown}");
        let pretty = format!("{:#?}", FromHelper::Heard { text: text.into() });
        assert!(!pretty.contains("pod bay"), "{pretty}");
    }

    #[test]
    fn the_debug_form_of_say_hides_the_reply() {
        let say = ToHelper::Say {
            turn: 3,
            text: "Your appointment is at four".into(),
        };
        assert_eq!(format!("{say:?}"), "Say { turn: 3, chars: 27 }");
        assert!(!format!("{say:#?}").contains("appointment"));
        assert_eq!(format!("{:?}", ToHelper::Stop), "Stop");
        assert_eq!(format!("{:?}", ToHelper::Shutdown), "Shutdown");
        assert_eq!(
            format!("{:?}", ToHelper::Listen { on: true }),
            "Listen { on: true }"
        );
        let hello = ToHelper::Hello {
            protocol: 2,
            settings: HelperSettings {
                voice: "bm_george".into(),
                tts_speed: 1.0,
                model_path: "m".into(),
                voices_path: "v".into(),
                output_device: None,
                first_chunk_max_words: 12,
                listen: None,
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
            },
        };
        let shown = format!("{hello:?}");
        assert!(
            shown.starts_with("Hello { protocol: 2, settings: HelperSettings {"),
            "{shown}"
        );
    }

    #[test]
    fn the_debug_form_of_the_other_variants_is_unchanged() {
        let ready = FromHelper::Ready {
            helper_version: "2".into(),
            listens: true,
        };
        assert_eq!(
            format!("{ready:?}"),
            r#"Ready { helper_version: "2", listens: true }"#
        );
        assert_eq!(
            format!(
                "{:?}",
                FromHelper::Speaking {
                    on: true,
                    turn: None
                }
            ),
            "Speaking { on: true }"
        );
        assert_eq!(
            format!("{:?}", FromHelper::UserSpeaking { on: false }),
            "UserSpeaking { on: false }"
        );
        assert_eq!(
            format!("{:?}", FromHelper::Interrupted { turn: 7 }),
            "Interrupted { turn: 7 }"
        );
        assert_eq!(
            format!(
                "{:?}",
                FromHelper::Error {
                    code: "c".into(),
                    message: "m".into()
                }
            ),
            r#"Error { code: "c", message: "m" }"#
        );
    }

    fn full_settings() -> HelperSettings {
        HelperSettings {
            voice: "bm_george".into(),
            tts_speed: 1.0,
            model_path: "/m/kokoro-v1.0.onnx".into(),
            voices_path: "/m/voices-v1.0.bin".into(),
            output_device: None,
            first_chunk_max_words: 12,
            listen: Some(ListenSettings {
                enabled: true,
                whisper_path: "/m/whisper".into(),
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

    #[test]
    fn the_hello_serialises_as_the_fixture_example_says() {
        let hello = ToHelper::Hello {
            protocol: PROTOCOL_VERSION,
            settings: full_settings(),
        };
        let wire = serde_json::to_value(&hello).unwrap();
        let first = entries()
            .into_iter()
            .find(|e| e["dir"] == "to_helper")
            .unwrap();
        let mut want = first["msg"].clone();
        // f32 values (0.3, 0.5) are not exactly their f64 spelling; compare them loosely
        for (block, key) in [("talk_over", "duck_volume"), ("listen", "vad_threshold")] {
            let got = wire["settings"][block][key].as_f64().unwrap();
            let exp = want["settings"][block][key].as_f64().unwrap();
            assert!((got - exp).abs() < 1e-6, "{block}.{key}");
            want["settings"][block][key] = wire["settings"][block][key].clone();
        }
        assert_eq!(wire, want);
        assert_eq!(wire["protocol"], 2);
    }

    #[test]
    fn a_hello_without_listening_leaves_the_listen_block_out() {
        let mut settings = full_settings();
        settings.listen = None;
        settings.talk_over.enabled = false;
        let wire = serde_json::to_value(ToHelper::Hello {
            protocol: PROTOCOL_VERSION,
            settings,
        })
        .unwrap();
        assert!(wire["settings"].get("listen").is_none());
        assert_eq!(wire["settings"]["talk_over"]["enabled"], false);
    }

    #[test]
    fn listen_serialises_and_round_trips() {
        let line = serde_json::to_string(&ToHelper::Listen { on: true }).unwrap();
        assert_eq!(line, r#"{"type":"listen","on":true}"#);
        assert_eq!(
            serde_json::from_str::<ToHelper>(&line).unwrap(),
            ToHelper::Listen { on: true }
        );
    }

    #[test]
    fn this_app_speaks_protocol_2() {
        assert_eq!(PROTOCOL_VERSION, 2);
    }
}
