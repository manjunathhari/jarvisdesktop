//! Who listens: the app's own ears or the voice helper. A pure rule, so the one invariant that
//! matters (never both, never neither) can be checked over every input.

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
}
