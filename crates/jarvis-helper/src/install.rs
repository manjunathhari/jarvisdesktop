//! Putting the voice helper and its model files on the PC: the helper program (a `.tar.bz2` on
//! this repo's GitHub Releases), the two Kokoro model files and the four Whisper files. All are
//! checked against SHA-256 values pinned below: the helper before anything is unpacked, each
//! model file before it is moved into place.

use jarvis_fetch::{ensure_archive_checked, ensure_files_checked, CheckedFile, Download};
use std::path::{Path, PathBuf};

/// The Release the helper archive is published under.
pub const HELPER_TAG: &str = "voice-helper-v2";
pub const HELPER_URL: &str = "https://github.com/manjunathhari/jarvisdesktop/releases/download/voice-helper-v2/jarvis-voice-helper-win-x64.tar.bz2";
/// SHA-256 of the `voice-helper-v2` archive (`jarvis-voice-helper-win-x64.tar.bz2`). A download
/// that differs is deleted and never unpacked. A new helper version needs a new tag AND a new
/// value here.
///
/// PLACEHOLDER until Task 10 publishes the v2 archive and pins its real hash here: all zeros is
/// a valid-looking value that no file has, so the real `ensure` refuses every download and no
/// unpinned helper can be installed. Task 10 also flips `PINNED` in this file's tests.
pub const HELPER_SHA256: &str = "0000000000000000000000000000000000000000000000000000000000000000";
/// The helper installs into `models_dir/<HELPER_TAG>`, so a later helper version (a new tag)
/// is fetched instead of being hidden by an older complete folder.
pub const HELPER_DIR: &str = HELPER_TAG;
/// The archive's single top folder.
pub const HELPER_ARCHIVE_INNER: &str = "jarvis-voice-helper";
/// The entry the archive must contain.
pub const HELPER_EXE: &str = "jarvis-voice-helper.exe";

pub const KOKORO_V1_DIR: &str = "kokoro-onnx-v1_0";
const KOKORO_MODEL: &str = "kokoro-v1.0.onnx";
const KOKORO_VOICES: &str = "voices-v1.0.bin";
/// SHA-256 of `kokoro-v1.0.onnx` (325,532,387 bytes) from the kokoro-onnx `model-files-v1.0`
/// release.
pub const KOKORO_MODEL_SHA256: &str =
    "7d5df8ecf7d4b1878015a32686053fd0eebe2bc377234608764cc0ef3636a6c5";
/// SHA-256 of `voices-v1.0.bin` (28,214,398 bytes) from the same release.
pub const KOKORO_VOICES_SHA256: &str =
    "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d";
const KOKORO_FILES: &[CheckedFile] = &[
    CheckedFile {
        url: "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx",
        name: KOKORO_MODEL,
        sha256: KOKORO_MODEL_SHA256,
    },
    CheckedFile {
        url: "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin",
        name: KOKORO_VOICES,
        sha256: KOKORO_VOICES_SHA256,
    },
];

pub const WHISPER_DIR: &str = "faster-whisper-base.en";
/// The four files of the speech-recognition model (`Systran/faster-whisper-base.en`); the pins
/// are what CI recorded when it downloaded them, and the `freeze` job of
/// `.github/workflows/helper.yml` checks the same four values (a test here keeps them equal).
pub const WHISPER_FILES: &[CheckedFile] = &[
    CheckedFile {
        url: "https://huggingface.co/Systran/faster-whisper-base.en/resolve/main/config.json",
        name: "config.json",
        sha256: "f3bc3821e9fc76a27bae538e11ae5b677dcdd352b4600429ce7951d398569aeb",
    },
    CheckedFile {
        url: "https://huggingface.co/Systran/faster-whisper-base.en/resolve/main/model.bin",
        name: "model.bin",
        sha256: "2a166925539a16005f14ff328359f9b9adb9dc4fb631bb3b227526862e93e2ef",
    },
    CheckedFile {
        url: "https://huggingface.co/Systran/faster-whisper-base.en/resolve/main/tokenizer.json",
        name: "tokenizer.json",
        sha256: "929c5252409436dce1b38a75d1abbcb5e132d170d8e324e4e04ed915fa2d22df",
    },
    CheckedFile {
        url: "https://huggingface.co/Systran/faster-whisper-base.en/resolve/main/vocabulary.txt",
        name: "vocabulary.txt",
        sha256: "ff77588746d3a2595d32ab5b69ffd7b95ce2441ac57533cb66fc3eb575a115cf",
    },
];

/// Where everything the helper needs is on disk.
#[derive(Debug, Clone, PartialEq)]
pub struct HelperFiles {
    pub exe: PathBuf,
    pub model: PathBuf,
    pub voices: PathBuf,
    /// The folder holding the Whisper files; `None` when they could not be fetched or verified
    /// this time (the helper then speaks but does not listen, and the app's ears do).
    pub whisper: Option<PathBuf>,
}

/// Install the helper (verified against [`HELPER_SHA256`]), the Kokoro files and the Whisper
/// files (each verified against its pin) into `models_dir`, in that order. The helper and the
/// Kokoro files are required: the first of them that fails returns `Err` and nothing after it
/// is fetched. The Whisper files are not: if they fail, one warning is logged and the result
/// has `whisper: None` (the folder keeps only verified files and no completeness marker, so it
/// is never taken for complete); every later call tries them again. `percent` reports
/// whichever download is running, so it goes 0-100 once for each of the three (the helper, the
/// Kokoro files, the Whisper files); a download that is already installed reports nothing.
pub async fn ensure(
    models_dir: &Path,
    dl: &dyn Download,
    percent: &(dyn Fn(u8) + Send + Sync),
) -> Result<HelperFiles, String> {
    ensure_with(models_dir, dl, percent, HELPER_SHA256).await
}

/// [`ensure`] with the expected helper hash supplied, so tests can use their own fake archive.
/// If the helper fails its check, the voice files are not downloaded.
pub async fn ensure_with(
    models_dir: &Path,
    dl: &dyn Download,
    percent: &(dyn Fn(u8) + Send + Sync),
    helper_sha256: &str,
) -> Result<HelperFiles, String> {
    ensure_inner(
        models_dir,
        dl,
        percent,
        helper_sha256,
        KOKORO_FILES,
        WHISPER_FILES,
    )
    .await
}

/// [`ensure_with`] with the model files supplied too, so tests can pin their own fake bytes.
async fn ensure_inner(
    models_dir: &Path,
    dl: &dyn Download,
    percent: &(dyn Fn(u8) + Send + Sync),
    helper_sha256: &str,
    kokoro: &[CheckedFile],
    whisper: &[CheckedFile],
) -> Result<HelperFiles, String> {
    let helper_dir = ensure_archive_checked(
        models_dir,
        HELPER_DIR,
        HELPER_URL,
        HELPER_ARCHIVE_INNER,
        &[HELPER_EXE],
        helper_sha256,
        dl,
        percent,
    )
    .await?;
    let voice_dir = ensure_files_checked(models_dir, KOKORO_V1_DIR, kokoro, dl, percent).await?;
    let whisper_dir =
        match ensure_files_checked(models_dir, WHISPER_DIR, whisper, dl, percent).await {
            Ok(dir) => Some(dir),
            Err(e) => {
                // The folder's name only: never the path, which holds the user's name.
                tracing::warn!(
                    folder = WHISPER_DIR,
                    error = %e,
                    "the speech-recognition files are unavailable; the voice helper will not listen"
                );
                None
            }
        };
    Ok(HelperFiles {
        exe: helper_dir.join(HELPER_EXE),
        model: voice_dir.join(KOKORO_MODEL),
        voices: voice_dir.join(KOKORO_VOICES),
        whisper: whisper_dir,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use async_trait::async_trait;
    use jarvis_fetch::Progress;
    use sha2::{Digest, Sha256};
    use std::sync::atomic::Ordering;
    use std::sync::Mutex;

    fn helper_archive() -> Vec<u8> {
        let mut tar = tar::Builder::new(Vec::new());
        let body = b"MZ fake exe";
        let mut h = tar::Header::new_gnu();
        h.set_size(body.len() as u64);
        h.set_mode(0o755);
        tar.append_data(
            &mut h,
            format!("{HELPER_ARCHIVE_INNER}/{HELPER_EXE}"),
            &body[..],
        )
        .unwrap();
        let tar_bytes = tar.into_inner().unwrap();
        let mut enc = bzip2::write::BzEncoder::new(Vec::new(), bzip2::Compression::fast());
        std::io::Write::write_all(&mut enc, &tar_bytes).unwrap();
        enc.finish().unwrap()
    }

    fn hex(bytes: &[u8]) -> String {
        Sha256::digest(bytes)
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect()
    }

    /// The two real Kokoro entries, with pins that match what `Fake` serves (the URL text).
    fn fake_kokoro() -> Vec<CheckedFile> {
        matching_fake(KOKORO_FILES)
    }

    /// The four real Whisper entries, pinned the same way.
    fn fake_whisper() -> Vec<CheckedFile> {
        matching_fake(WHISPER_FILES)
    }

    fn matching_fake(files: &[CheckedFile]) -> Vec<CheckedFile> {
        files
            .iter()
            .map(|f| CheckedFile {
                sha256: Box::leak(hex(f.url.as_bytes()).into_boxed_str()),
                ..*f
            })
            .collect()
    }

    /// Serves the helper archive for `HELPER_URL` and the URL text for every other URL,
    /// remembering what was requested.
    struct Fake {
        archive: Vec<u8>,
        requested: Mutex<Vec<String>>,
    }
    impl Fake {
        fn new() -> Self {
            Self {
                archive: helper_archive(),
                requested: Mutex::new(Vec::new()),
            }
        }
        fn requests(&self) -> Vec<String> {
            self.requested.lock().unwrap().clone()
        }
    }
    #[async_trait]
    impl Download for Fake {
        async fn download(
            &self,
            url: &str,
            dest: &Path,
            progress: Progress<'_>,
        ) -> Result<(), String> {
            self.requested.lock().unwrap().push(url.to_string());
            let bytes = if url == HELPER_URL {
                self.archive.clone()
            } else {
                url.as_bytes().to_vec()
            };
            progress(bytes.len() as u64, Some(bytes.len() as u64));
            std::fs::write(dest, bytes).map_err(|e| e.to_string())
        }
    }

    #[tokio::test]
    async fn ensure_returns_the_three_paths_and_downloads_once() {
        let tmp = tempfile::tempdir().unwrap();
        let dl = Fake::new();
        let hash = hex(&dl.archive);
        let first = ensure_inner(
            tmp.path(),
            &dl,
            &|_| {},
            &hash,
            &fake_kokoro(),
            &fake_whisper(),
        )
        .await
        .unwrap();
        assert!(first.exe.is_file() && first.exe.ends_with(HELPER_EXE));
        assert!(first.model.is_file() && first.voices.is_file());
        let whisper = first.whisper.clone().expect("the Whisper files");
        assert!(whisper.ends_with(WHISPER_DIR));
        for f in WHISPER_FILES {
            assert!(whisper.join(f.name).is_file(), "{}", f.name);
        }
        assert_eq!(
            dl.requests().len(),
            7,
            "helper, two voice files, four Whisper files"
        );

        let second = ensure_inner(
            tmp.path(),
            &dl,
            &|_| {},
            &hash,
            &fake_kokoro(),
            &fake_whisper(),
        )
        .await
        .unwrap();
        assert_eq!(second, first);
        assert_eq!(dl.requests().len(), 7, "the second call downloads nothing");
    }

    #[tokio::test]
    async fn a_helper_that_fails_its_check_stops_before_the_voice_files() {
        let tmp = tempfile::tempdir().unwrap();
        let dl = Fake::new();
        let err = ensure_inner(
            tmp.path(),
            &dl,
            &|_| {},
            &"1".repeat(64),
            &fake_kokoro(),
            &fake_whisper(),
        )
        .await
        .unwrap_err();
        assert!(err.contains("integrity check"), "{err}");
        assert_eq!(dl.requests(), vec![HELPER_URL.to_string()]);
        assert!(!tmp.path().join(WHISPER_DIR).exists());
    }

    #[tokio::test]
    async fn a_download_that_does_not_match_the_real_pin_never_installs() {
        // The fake archive's hash is not the real pin, so the real `ensure` must refuse it.
        assert_ne!(hex(&Fake::new().archive), HELPER_SHA256);
        let tmp = tempfile::tempdir().unwrap();
        let dl = Fake::new();
        let err = ensure(tmp.path(), &dl, &|_| {}).await.unwrap_err();
        assert_eq!(
            err,
            format!("the {HELPER_DIR} download failed its integrity check")
        );
        assert!(!tmp.path().join(HELPER_DIR).exists());
    }

    /// Task 10 publishes the v2 archive: set `PINNED` to true and `PUBLISHED` to its SHA-256
    /// (the same value as `HELPER_SHA256`), and this test then demands the real value.
    const PINNED: bool = false;
    const PUBLISHED: &str = "";

    #[test]
    fn the_helper_hash_is_a_placeholder_until_task_10_pins_it() {
        assert_eq!(HELPER_SHA256.len(), 64);
        assert!(HELPER_SHA256
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)));
        if PINNED {
            assert_eq!(HELPER_SHA256, PUBLISHED);
            assert_ne!(HELPER_SHA256, "0".repeat(64), "pinned means a real hash");
        } else {
            assert_eq!(
                HELPER_SHA256,
                "0".repeat(64),
                "not pinned yet: all zeros, which no file has"
            );
        }
    }

    #[test]
    fn the_helper_is_the_v2_release() {
        assert_eq!(HELPER_TAG, "voice-helper-v2");
        assert_eq!(HELPER_DIR, "voice-helper-v2");
    }

    #[test]
    fn the_kokoro_pins_are_real() {
        for pin in [KOKORO_MODEL_SHA256, KOKORO_VOICES_SHA256] {
            assert_eq!(pin.len(), 64);
            assert!(pin
                .bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)));
            assert_ne!(pin, "0".repeat(64));
        }
        let pairs: Vec<_> = KOKORO_FILES.iter().map(|f| (f.name, f.sha256)).collect();
        assert_eq!(
            pairs,
            vec![
                ("kokoro-v1.0.onnx", KOKORO_MODEL_SHA256),
                ("voices-v1.0.bin", KOKORO_VOICES_SHA256),
            ]
        );
    }

    #[tokio::test]
    async fn a_tampered_voice_file_fails_the_install() {
        let tmp = tempfile::tempdir().unwrap();
        let dl = Fake::new();
        let mut kokoro = fake_kokoro();
        // The voices file's pin is for different bytes than the fake serves.
        kokoro[1].sha256 = Box::leak(hex(b"something else").into_boxed_str());
        let err = ensure_inner(
            tmp.path(),
            &dl,
            &|_| {},
            &hex(&dl.archive),
            &kokoro,
            &fake_whisper(),
        )
        .await
        .unwrap_err();
        assert_eq!(
            err,
            format!("the {KOKORO_V1_DIR} download failed its integrity check")
        );
        assert!(!tmp.path().join(KOKORO_V1_DIR).join(".complete").exists());
    }

    #[test]
    fn the_whisper_pins_are_real_and_name_the_four_files() {
        for f in WHISPER_FILES {
            assert_eq!(f.sha256.len(), 64, "{}", f.name);
            assert!(f
                .sha256
                .bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)));
            assert_ne!(f.sha256, "0".repeat(64));
            assert_eq!(
                f.url,
                format!(
                    "https://huggingface.co/Systran/faster-whisper-base.en/resolve/main/{}",
                    f.name
                )
            );
        }
        let names: Vec<_> = WHISPER_FILES.iter().map(|f| f.name).collect();
        assert_eq!(
            names,
            [
                "config.json",
                "model.bin",
                "tokenizer.json",
                "vocabulary.txt"
            ]
        );
        assert_eq!(WHISPER_DIR, "faster-whisper-base.en");
    }

    /// The workflow's `freeze` job checks the same four values against what Hugging Face
    /// serves; if either side is edited alone, this fails.
    #[test]
    fn the_whisper_pins_are_the_ones_in_the_workflow() {
        const WORKFLOW: &str = include_str!("../../../.github/workflows/helper.yml");
        for f in WHISPER_FILES {
            let line = format!("{}  {}", f.sha256, f.name);
            assert!(WORKFLOW.contains(&line), "helper.yml lacks `{line}`");
        }
        assert!(WORKFLOW.contains("faster-whisper-base.en-v2"));
    }

    #[tokio::test]
    async fn a_machine_with_the_helper_and_kokoro_fetches_only_the_whisper_files() {
        let tmp = tempfile::tempdir().unwrap();
        let dl = Fake::new();
        let hash = hex(&dl.archive);
        // an earlier build: helper and Kokoro installed, no Whisper
        ensure_inner(
            tmp.path(),
            &dl,
            &|_| {},
            &hash,
            &fake_kokoro(),
            &fake_whisper(),
        )
        .await
        .unwrap();
        std::fs::remove_dir_all(tmp.path().join(WHISPER_DIR)).unwrap();
        let before = dl.requests().len();
        let files = ensure_inner(
            tmp.path(),
            &dl,
            &|_| {},
            &hash,
            &fake_kokoro(),
            &fake_whisper(),
        )
        .await
        .unwrap();
        let fetched: Vec<_> = dl.requests().split_off(before);
        let want: Vec<_> = WHISPER_FILES.iter().map(|f| f.url.to_string()).collect();
        assert_eq!(fetched, want, "only the four Whisper files, in order");
        assert!(files.whisper.unwrap().join("model.bin").is_file());
    }

    #[tokio::test]
    async fn a_tampered_whisper_model_leaves_the_voice_installed_without_whisper() {
        let tmp = tempfile::tempdir().unwrap();
        let dl = Fake::new();
        let hash = hex(&dl.archive);
        let mut whisper = fake_whisper();
        // model.bin's pin is for different bytes than the fake serves
        whisper[1].sha256 = Box::leak(hex(b"something else").into_boxed_str());
        let files = ensure_inner(tmp.path(), &dl, &|_| {}, &hash, &fake_kokoro(), &whisper)
            .await
            .expect("the helper and Kokoro are enough to speak");
        assert_eq!(
            files.whisper, None,
            "no Whisper: the helper will not listen"
        );
        assert!(files.exe.is_file() && files.exe.ends_with(HELPER_EXE));
        assert!(files.model.is_file() && files.voices.is_file());
        assert!(!tmp.path().join(WHISPER_DIR).join(".complete").exists());
        assert!(!tmp.path().join(WHISPER_DIR).join("model.bin").exists());
        assert!(
            !dl.requests().contains(&WHISPER_FILES[2].url.to_string()),
            "nothing after the failed file is fetched"
        );

        // a second try with honest pins: the helper and the Kokoro files are not fetched again
        let before = dl.requests().len();
        let files = ensure_inner(
            tmp.path(),
            &dl,
            &|_| {},
            &hash,
            &fake_kokoro(),
            &fake_whisper(),
        )
        .await
        .unwrap();
        assert_eq!(files.whisper, Some(tmp.path().join(WHISPER_DIR)));
        let again = dl.requests().split_off(before);
        assert!(!again.contains(&HELPER_URL.to_string()));
        assert!(again
            .iter()
            .all(|u| WHISPER_FILES.iter().any(|f| f.url == u)));
        assert!(
            !again.contains(&WHISPER_FILES[0].url.to_string()),
            "config.json passed its check last time and is kept"
        );
    }

    /// Serves everything as `Fake` does, except that the Whisper downloads fail while `broken`.
    struct NoWhisper {
        inner: Fake,
        broken: std::sync::atomic::AtomicBool,
    }
    #[async_trait]
    impl Download for NoWhisper {
        async fn download(
            &self,
            url: &str,
            dest: &Path,
            progress: Progress<'_>,
        ) -> Result<(), String> {
            if url.contains("huggingface.co") && self.broken.load(Ordering::SeqCst) {
                self.inner.requested.lock().unwrap().push(url.to_string());
                return Err("download failed: HTTP 503".into());
            }
            self.inner.download(url, dest, progress).await
        }
    }

    #[tokio::test]
    async fn a_whisper_download_that_fails_is_tried_again_on_the_next_run() {
        let tmp = tempfile::tempdir().unwrap();
        let dl = NoWhisper {
            inner: Fake::new(),
            broken: std::sync::atomic::AtomicBool::new(true),
        };
        let hash = hex(&dl.inner.archive);
        let files = ensure_inner(
            tmp.path(),
            &dl,
            &|_| {},
            &hash,
            &fake_kokoro(),
            &fake_whisper(),
        )
        .await
        .expect("Ok without Whisper");
        assert_eq!(files.whisper, None);
        assert!(files.exe.is_file() && files.model.is_file() && files.voices.is_file());
        assert!(!tmp.path().join(WHISPER_DIR).join(".complete").exists());
        for f in WHISPER_FILES {
            assert!(
                !tmp.path().join(WHISPER_DIR).join(f.name).exists(),
                "{}",
                f.name
            );
        }

        // the network is back: the next run fetches the Whisper files, and only those
        dl.broken.store(false, Ordering::SeqCst);
        let before = dl.inner.requests().len();
        let files = ensure_inner(
            tmp.path(),
            &dl,
            &|_| {},
            &hash,
            &fake_kokoro(),
            &fake_whisper(),
        )
        .await
        .unwrap();
        assert_eq!(files.whisper, Some(tmp.path().join(WHISPER_DIR)));
        let fetched = dl.inner.requests().split_off(before);
        let want: Vec<_> = WHISPER_FILES.iter().map(|f| f.url.to_string()).collect();
        assert_eq!(fetched, want);
        assert!(tmp.path().join(WHISPER_DIR).join(".complete").exists());
    }

    #[tokio::test]
    async fn a_failed_kokoro_check_stops_before_the_whisper_files() {
        let tmp = tempfile::tempdir().unwrap();
        let dl = Fake::new();
        let mut kokoro = fake_kokoro();
        kokoro[0].sha256 = Box::leak(hex(b"something else").into_boxed_str());
        let err = ensure_inner(
            tmp.path(),
            &dl,
            &|_| {},
            &hex(&dl.archive),
            &kokoro,
            &fake_whisper(),
        )
        .await
        .unwrap_err();
        assert!(err.contains("integrity check"), "{err}");
        assert!(
            dl.requests().iter().all(|u| !u.contains("huggingface.co")),
            "no Whisper file was requested"
        );
        assert!(!tmp.path().join(WHISPER_DIR).exists());
    }

    #[tokio::test]
    async fn percent_goes_to_100_once_for_each_download_that_runs() {
        let tmp = tempfile::tempdir().unwrap();
        let dl = Fake::new();
        let hash = hex(&dl.archive);
        let seen = Mutex::new(Vec::new());
        let record = |p: u8| seen.lock().unwrap().push(p);
        ensure_inner(
            tmp.path(),
            &dl,
            &record,
            &hash,
            &fake_kokoro(),
            &fake_whisper(),
        )
        .await
        .unwrap();
        // split where the number falls: a new download starts again from a lower number
        let seen = seen.into_inner().unwrap();
        let mut runs: Vec<Vec<u8>> = Vec::new();
        for p in seen {
            match runs.last_mut() {
                Some(run) if run.last().is_some_and(|l| *l < 100 && p > *l) => run.push(p),
                _ => runs.push(vec![p]),
            }
        }
        assert_eq!(runs.len(), 3, "helper, Kokoro, Whisper: {runs:?}");
        for run in &runs {
            assert_eq!(run.last(), Some(&100), "{run:?}");
            assert!(run.windows(2).all(|w| w[0] < w[1]), "{run:?}");
        }
        // a second call reports nothing
        let again = Mutex::new(0);
        ensure_inner(
            tmp.path(),
            &dl,
            &|_| *again.lock().unwrap() += 1,
            &hash,
            &fake_kokoro(),
            &fake_whisper(),
        )
        .await
        .unwrap();
        assert_eq!(*again.lock().unwrap(), 0);
    }

    #[test]
    fn the_url_names_the_tag() {
        assert!(HELPER_URL.contains(HELPER_TAG));
    }
}
