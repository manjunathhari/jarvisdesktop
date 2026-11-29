//! A stand-in for the voice helper, for tests. Std only.
//!
//! Flags: `--never-ready` (reads but never answers), `--die-while-speaking` (on the first `say`
//! writes `speaking` on, then exits 1 without writing off), `--never-read` (never reads stdin or
//! answers; sleeps until killed, or two minutes so a failed test cannot leave it behind).
//!
//! Protocol 2 listening, still without any audio: `--listens` (`ready` says `"listens":true`;
//! without it the helper ignores `listen`), `--hear "<text>"` (needs `--listens`; after each
//! `listen` on, writes `user_speaking` on, `heard` with the text, `user_speaking` off) and
//! `--interrupt-on-say` (answers each `say` with `speaking` on, `interrupted`, `speaking` off,
//! each carrying that `say`'s turn; with `--hear` as well, the `interrupted` is followed by
//! `user_speaking` on, `heard` with the text, `user_speaking` off, as the real helper writes the
//! words that talked over George). `--interrupt-previous` does the same with the turn before the
//! `say`'s (from the second `say` on), which the bridge holds as stale once the app has stopped
//! that turn. `--hold-speaking` answers each `say` with `speaking` on only, and each `stop` with
//! `speaking` off for that turn. Every `listen` line it reads is reported on stderr as
//! `fake-helper got listen on` / `fake-helper got listen off`, so tests can see it arrive.
//! `--no-mic` is a helper that cannot open its microphone: it answers `hello` with `error`
//! `no_input_device`, then `ready` with `"listens":false` (whatever `--listens` says), and then
//! behaves as usual, as the real helper does.

use std::io::{BufRead, Write};

/// The raw (still escaped) string value of `"key":"..."` in `line`.
fn str_field<'a>(line: &'a str, key: &str) -> Option<&'a str> {
    let pat = format!("\"{key}\":\"");
    let start = line.find(&pat)? + pat.len();
    let rest = &line[start..];
    let mut escaped = false;
    for (i, c) in rest.char_indices() {
        match (escaped, c) {
            (true, _) => escaped = false,
            (false, '\\') => escaped = true,
            (false, '"') => return Some(&rest[..i]),
            _ => {}
        }
    }
    None
}

fn num_field(line: &str, key: &str) -> Option<u64> {
    let pat = format!("\"{key}\":");
    let rest = &line[line.find(&pat)? + pat.len()..];
    let digits: String = rest.chars().take_while(char::is_ascii_digit).collect();
    digits.parse().ok()
}

/// `text` as the inside of a JSON string.
fn json_escape(text: &str) -> String {
    let mut o = String::new();
    for c in text.chars() {
        match c {
            '"' => o.push_str("\\\""),
            '\\' => o.push_str("\\\\"),
            '\n' => o.push_str("\\n"),
            c if (c as u32) < 0x20 => o.push_str(&format!("\\u{:04x}", c as u32)),
            c => o.push(c),
        }
    }
    o
}

fn out(line: &str) {
    let mut o = std::io::stdout().lock();
    let _ = writeln!(o, "{line}");
    let _ = o.flush();
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let never_ready = args.iter().any(|a| a == "--never-ready");
    let die = args.iter().any(|a| a == "--die-while-speaking");
    let no_mic = args.iter().any(|a| a == "--no-mic");
    let listens = args.iter().any(|a| a == "--listens") && !no_mic;
    let interrupt = args.iter().any(|a| a == "--interrupt-on-say");
    let interrupt_previous = args.iter().any(|a| a == "--interrupt-previous");
    let hold = args.iter().any(|a| a == "--hold-speaking");
    let mut last_turn = 0;
    let hear = args
        .iter()
        .position(|a| a == "--hear")
        .and_then(|i| args.get(i + 1))
        .map(|t| json_escape(t));
    eprintln!("fake-helper started");
    if args.iter().any(|a| a == "--never-read") {
        std::thread::sleep(std::time::Duration::from_secs(120));
        return;
    }

    for line in std::io::stdin().lock().lines() {
        let Ok(line) = line else { break };
        if line.starts_with(r#"{"type":"hello""#) && line.contains(r#""protocol":2"#) {
            if !never_ready {
                let voice = str_field(&line, "voice").unwrap_or("");
                let listens_field = match (listens, no_mic) {
                    (true, _) => r#","listens":true"#,
                    (false, true) => r#","listens":false"#,
                    (false, false) => "",
                };
                if no_mic {
                    out(r#"{"type":"error","code":"no_input_device","message":"no microphone"}"#);
                }
                out(&format!(
                    r#"{{"type":"ready","protocol":2,"helper_version":"fake","voice":"{voice}"{listens_field}}}"#
                ));
            }
        } else if line.starts_with(r#"{"type":"say""#) {
            let turn = num_field(&line, "turn").unwrap_or(0);
            last_turn = turn;
            out(&format!(r#"{{"type":"speaking","on":true,"turn":{turn}}}"#));
            if die {
                std::process::exit(1);
            }
            if hold {
                continue;
            }
            let interrupted = if interrupt {
                Some(turn)
            } else if interrupt_previous && turn > 0 {
                Some(turn - 1)
            } else {
                None
            };
            if let Some(t) = interrupted {
                out(&format!(r#"{{"type":"interrupted","turn":{t}}}"#));
            }
            out(&format!(
                r#"{{"type":"speaking","on":false,"turn":{turn}}}"#
            ));
            if let (true, true, Some(text)) = (interrupted.is_some(), listens, &hear) {
                out(r#"{"type":"user_speaking","on":true}"#);
                out(&format!(r#"{{"type":"heard","text":"{text}"}}"#));
                out(r#"{"type":"user_speaking","on":false}"#);
            }
        } else if line.starts_with(r#"{"type":"listen""#) {
            let on = line.starts_with(r#"{"type":"listen","on":true"#);
            eprintln!("fake-helper got listen {}", if on { "on" } else { "off" });
            if !on {
                continue;
            }
            if let (true, Some(text)) = (listens, &hear) {
                out(r#"{"type":"user_speaking","on":true}"#);
                out(&format!(r#"{{"type":"heard","text":"{text}"}}"#));
                out(r#"{"type":"user_speaking","on":false}"#);
            }
        } else if line.starts_with(r#"{"type":"stop""#) {
            if hold {
                out(&format!(
                    r#"{{"type":"speaking","on":false,"turn":{last_turn}}}"#
                ));
            }
        } else if line.starts_with(r#"{"type":"shutdown""#) {
            break;
        }
    }
}
