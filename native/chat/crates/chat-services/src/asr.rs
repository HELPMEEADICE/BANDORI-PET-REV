//! Embedded SenseVKoice. A single lazy worker per chat process owns the
//! recognizer. Capture keeps draining PortAudio while the worker runs inference.
pub(crate) mod devices;

use crate::{voice::portaudio, CancelToken, ChatService, Result, VoiceEvent};
use sensevkoice::{Language, Recognizer, RecognizerConfig, StreamEvent};
use serde_json::Value;
use std::{
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, Ordering},
        mpsc::{self, Receiver, Sender},
        OnceLock,
    },
    thread,
    time::Duration,
};

const MODEL_DIR: &str = ".runtime/asr/sensevoice-small";
const IDLE: Duration = Duration::from_secs(120);
const RATE: usize = 16_000;

struct Options {
    assets: PathBuf,
    model: PathBuf,
    language: Language,
    selection: String,
    microphone: String,
    streaming: bool,
    seconds: f64,
}

impl Options {
    fn new(assets: &Path, root: &Path, cfg: &Value) -> Self {
        let language = match cfg["asr_language"].as_str() {
            Some("zh") => Language::Zh,
            Some("en") => Language::En,
            Some("ja") => Language::Ja,
            Some("ko") => Language::Ko,
            Some("yue") => Language::Yue,
            _ => Language::Auto,
        };
        Self {
            assets: assets.into(),
            model: root.join(MODEL_DIR),
            language,
            selection: cfg["asr_device"]
                .as_str()
                .filter(|s| !s.is_empty())
                .unwrap_or("auto")
                .into(),
            microphone: cfg["asr_microphone"]
                .as_str()
                .filter(|s| !s.is_empty())
                .unwrap_or("default")
                .into(),
            streaming: cfg["asr_streaming"].as_bool().unwrap_or(true),
            seconds: cfg["asr_max_record_seconds"]
                .as_f64()
                .unwrap_or(60.)
                .clamp(3., 300.),
        }
    }
}

impl ChatService {
    pub fn record_and_transcribe(&self) -> (CancelToken, Receiver<VoiceEvent>) {
        let svc = self.clone();
        start(move || {
            let cfg = svc.settings()?;
            if cfg["asr_enabled"] != true {
                return Err("语音识别未启用".into());
            }
            let root = svc.inner.config.parent().unwrap_or(Path::new("."));
            Ok(Options::new(&svc.inner.assets, root, &cfg))
        })
    }
}

/// Enumerate input endpoints without opening a stream or loading a model.
pub fn asr_microphones(assets: &Path) -> Result<Value> {
    let microphones = portaudio(assets)?.microphones()?;
    let devices: Vec<_> = microphones
        .into_iter()
        .map(|mic| serde_json::json!({"id":mic.id,"name":mic.name}))
        .collect();
    Ok(serde_json::json!({"devices":devices}))
}

/// Settings can try unsaved recognition options without enabling chat input.
pub fn test_microphone(
    assets: &Path,
    root: &Path,
    cfg: &Value,
) -> (CancelToken, Receiver<VoiceEvent>) {
    let options = Options::new(assets, root, cfg);
    start(move || Ok(options))
}

struct Request {
    options: Box<dyn FnOnce() -> Result<Options> + Send>,
    cancel: CancelToken,
    tx: Sender<VoiceEvent>,
}

static BUSY: AtomicBool = AtomicBool::new(false);

fn start(
    options: impl FnOnce() -> Result<Options> + Send + 'static,
) -> (CancelToken, Receiver<VoiceEvent>) {
    static WORKER: OnceLock<Sender<Request>> = OnceLock::new();
    let worker = WORKER.get_or_init(|| {
        let (tx, rx) = mpsc::channel();
        thread::spawn(move || work(rx));
        tx
    });
    let (tx, rx) = mpsc::channel();
    let token = CancelToken::new();
    // Never queue a microphone start behind another compact window's recording.
    if BUSY.swap(true, Ordering::AcqRel) {
        let _ = tx.send(VoiceEvent::Error("正在使用麦克风".into()));
    } else if let Err(e) = worker.send(Request {
        options: Box::new(options),
        cancel: token.clone(),
        tx,
    }) {
        BUSY.store(false, Ordering::Release);
        let _ = e.0.tx.send(VoiceEvent::Error("语音识别线程已退出".into()));
    }
    (token, rx)
}

fn work(rx: Receiver<Request>) {
    let mut cache: Option<Engine> = None;
    loop {
        let Request {
            options,
            cancel,
            tx,
        } = match rx.recv_timeout(IDLE) {
            Ok(job) => job,
            Err(mpsc::RecvTimeoutError::Disconnected) => break,
            Err(mpsc::RecvTimeoutError::Timeout) => {
                cache = None;
                continue;
            }
        };
        let result = options().and_then(|opts| {
            if cancel.is_cancelled() {
                return Ok(String::new());
            }
            // Settings, compact chat and desktop chat are separate processes.
            // Never let one utterance drive two automatic sends.
            if !opts.model.is_dir() {
                return Err("请先在设置的「语音识别」页下载 SenseVoice Small 模型".into());
            }
            let lock = std::fs::OpenOptions::new()
                .create(true)
                .truncate(false)
                .write(true)
                .open(opts.model.join("microphone.lock"))
                .map_err(|e| format!("无法锁定语音输入：{e}"))?;
            lock.try_lock().map_err(|_| "正在使用麦克风")?;
            if !cache.as_ref().is_some_and(|e| {
                e.model == opts.model
                    && e.language == opts.language
                    && e.selection == opts.selection
            }) {
                // Free the old model before allocating another ~1 GB.
                cache = None;
                cache = Some(load(&opts)?);
            }
            let engine = cache.as_mut().unwrap();
            engine.device.report(&tx);
            capture(engine, &opts, &tx, &cancel)
        });
        BUSY.store(false, Ordering::Release);
        let end = if cancel.is_cancelled() {
            VoiceEvent::Cancelled
        } else {
            match result {
                Ok(text) if text.trim().is_empty() => VoiceEvent::Error("未识别到语音".into()),
                Ok(text) => {
                    let _ = tx.send(VoiceEvent::Transcribed(text.trim().into()));
                    VoiceEvent::Done
                }
                Err(e) => VoiceEvent::Error(e),
            }
        };
        let _ = tx.send(end);
    }
}

struct Engine {
    model: PathBuf,
    language: Language,
    selection: String,
    recognizer: Recognizer,
    device: DeviceStatus,
}

struct DeviceStatus {
    gpu: Option<String>,
    path: PathBuf,
}

impl DeviceStatus {
    fn report(&self, tx: &Sender<VoiceEvent>) {
        let label = match &self.gpu {
            Some(name) => format!("Vulkan · {name} · FP32"),
            None => "CPU · FP32".to_owned(),
        };
        // Only the backend label is persisted for settings opened after chat.
        // Recognition must keep working even if this optional write fails.
        let _ = std::fs::write(&self.path, &label);
        let _ = tx.send(VoiceEvent::Device(label));
    }

    fn update(&mut self, engine: &Recognizer, tx: &Sender<VoiceEvent>) {
        // StreamEvent omits the backend. At the pinned revision wgsl_bytes
        // counts resident Vulkan buffers only, and becomes zero if a prediction
        // switches the recognizer permanently to the native CPU encoder.
        if self.gpu.is_some()
            && engine
                .memory_pool()
                .ok()
                .flatten()
                .is_some_and(|p| p.wgsl_bytes == 0)
        {
            self.gpu = None;
            self.report(tx);
        }
    }
}

fn load(opts: &Options) -> Result<Engine> {
    for file in ["am.mvn", "tokens.txt", "model.safetensors"] {
        if !opts.model.join(file).is_file() {
            return Err("请先在设置的「语音识别」页下载 SenseVoice Small 模型".into());
        }
    }
    let gpu = devices::resolve(&opts.selection)?;
    let device = match &gpu {
        Some(gpu) => sensevkoice::Device::Vulkan(gpu.index),
        None if opts.selection == "cpu" => sensevkoice::Device::Cpu,
        None => sensevkoice::Device::Auto,
    };
    let recognizer = Recognizer::new(
        RecognizerConfig::builder()
            .model_dir(&opts.model)
            .language(opts.language)
            .device(device)
            .cpu_fallback(opts.selection == "auto"),
    )
    .map_err(|e| match &gpu {
        Some(gpu) => format!(
            "无法在 {} 上加载模型，请检查显卡驱动或更换推理设备：{e:#}",
            gpu.name
        ),
        None => format!("SenseVKoice 模型加载失败，请在设置中校验模型：{e:#}"),
    })?;
    // Only a real prediction identifies the selected adapter and exercises
    // automatic fallback. Warm up with 25 ms of silence before opening input.
    let probe = recognizer
        .transcribe_pcm(&[0.; 400], RATE as u32)
        .map_err(|e| format!("SenseVKoice：{e:#}"))?;
    let active = match gpu {
        Some(gpu) if probe.backend == "vulkan" && gpu.model == probe.device => Some(gpu.name),
        Some(_) => return Err("显卡列表已变更，请刷新推理设备后重试".into()),
        None => (probe.backend == "vulkan").then_some(probe.device),
    };
    Ok(Engine {
        model: opts.model.clone(),
        language: opts.language,
        selection: opts.selection.clone(),
        recognizer,
        device: DeviceStatus {
            gpu: active,
            path: opts.model.join("last-device.txt"),
        },
    })
}

fn capture(
    engine: &mut Engine,
    opts: &Options,
    tx: &Sender<VoiceEvent>,
    cancel: &CancelToken,
) -> Result<String> {
    if cancel.is_cancelled() || cancel.stop_recording.load(Ordering::Acquire) {
        return Ok(String::new());
    }
    // Bounded by the 300 s recording limit (19.2 MB of PCM at most).
    let (pcm, chunks) = mpsc::channel();
    let halt = AtomicBool::new(false);
    thread::scope(|scope| {
        let recording = scope.spawn(|| {
            let mut started = false;
            // Resolve the microphone per recording, independently of the model cache.
            let result = portaudio(&opts.assets).and_then(|audio| {
                audio.stream_microphone(
                    &opts.microphone,
                    opts.seconds,
                    |delay| {
                        if !started && !delay.is_zero() {
                            started = true;
                            if tx.send(VoiceEvent::Recording).is_err() {
                                cancel.cancel();
                            }
                        }
                        thread::sleep(delay);
                        halt.load(Ordering::Acquire)
                            || cancel.is_cancelled()
                            || cancel.stop_recording.load(Ordering::Acquire)
                    },
                    |chunk| pcm.send(chunk).map_err(|_| "录音已结束".to_owned()),
                )
            });
            if result.is_ok() && !cancel.is_cancelled() {
                let _ = tx.send(VoiceEvent::Transcribing);
            }
            drop(pcm);
            result
        });
        let text = recognize(engine, opts.streaming, chunks, tx, cancel);
        halt.store(true, Ordering::Release);
        let recorded = recording.join().map_err(|_| "录音线程异常退出")?;
        let text = text?;
        recorded?;
        Ok(text)
    })
}

fn recognize(
    session: &mut Engine,
    streaming: bool,
    chunks: Receiver<Vec<f32>>,
    tx: &Sender<VoiceEvent>,
    cancel: &CancelToken,
) -> Result<String> {
    let engine = &session.recognizer;
    let error = |e| format!("SenseVKoice：{e:#}");
    if !streaming {
        let samples: Vec<f32> = chunks.into_iter().flatten().collect();
        if cancel.is_cancelled() || samples.is_empty() || samples.iter().all(|s| s.abs() < 0.001) {
            return Ok(String::new());
        }
        let transcript = engine
            .transcribe_pcm(&samples, RATE as u32)
            .map_err(error)?;
        session.device.update(engine, tx);
        return Ok(transcript.text);
    }
    let mut stream = engine.stream(800).map_err(error)?;
    let mut committed = String::new();
    for chunk in chunks {
        if cancel.is_cancelled() {
            return Ok(String::new());
        }
        for event in stream.push(&chunk).map_err(error)? {
            session.device.update(engine, tx);
            let preview = accumulate(&mut committed, event);
            if !cancel.is_cancelled() && tx.send(VoiceEvent::Partial(preview)).is_err() {
                cancel.cancel();
                return Ok(String::new());
            }
        }
    }
    if !cancel.is_cancelled() {
        for event in stream.finish().map_err(error)? {
            session.device.update(engine, tx);
            accumulate(&mut committed, event);
        }
    }
    Ok(committed)
}

// Each hypothesis replaces the previous one for the current segment.
// Only the recognizer's final events advance the committed prefix.
fn accumulate(committed: &mut String, event: StreamEvent) -> String {
    let text = event.text.trim();
    let space = committed.ends_with(|c: char| c.is_ascii_alphanumeric())
        && text.starts_with(|c: char| c.is_ascii_alphanumeric());
    let preview = format!("{committed}{}{text}", if space { " " } else { "" });
    if event.is_final {
        committed.clone_from(&preview);
    }
    preview
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn supports_local_languages_and_caps_duration() {
        let root = Path::new(".");
        for (name, expected) in [
            ("zh", Language::Zh),
            ("ja", Language::Ja),
            ("en", Language::En),
            ("ko", Language::Ko),
            ("yue", Language::Yue),
            ("auto", Language::Auto),
            ("", Language::Auto),
            ("unknown", Language::Auto),
        ] {
            let opts = Options::new(root, root, &json!({"asr_language": name}));
            assert_eq!(opts.language, expected);
            assert_eq!(opts.selection, "auto");
            assert_eq!(opts.microphone, "default");
            assert!(opts.streaming);
            assert_eq!(opts.seconds, 60.);
        }
        let opts = Options::new(
            root,
            root,
            &json!({"asr_streaming":false, "asr_max_record_seconds": 999}),
        );
        assert!(!opts.streaming);
        assert_eq!(opts.seconds, 300.);
    }

    #[test]
    fn partial_hypotheses_replace_only_the_active_segment() {
        let mut prefix = String::new();
        for (segment, is_final, input, expected) in [
            (0, false, "你", "你"),
            (0, false, "你号", "你号"),
            (0, true, "你好", "你好"),
            (1, false, "猫", "你好猫"),
            (1, true, "世界", "你好世界"),
            (2, true, "Hello", "你好世界Hello"),
            (3, false, "word", "你好世界Hello word"),
            (3, true, "world.", "你好世界Hello world."),
        ] {
            let event = StreamEvent {
                segment,
                is_final,
                text: input.into(),
            };
            assert_eq!(accumulate(&mut prefix, event), expected);
        }
        assert_eq!(prefix, "你好世界Hello world.");
    }

    #[test]
    fn missing_model_fails_before_opening_a_device() {
        let dir = tempfile::tempdir().unwrap();
        let (_, events) = test_microphone(dir.path(), dir.path(), &json!({}));
        assert!(matches!(events.recv_timeout(Duration::from_secs(2)),
            Ok(VoiceEvent::Error(e)) if e.contains("SenseVoice Small")));
        assert!(events.recv().is_err());
    }

    #[test]
    #[ignore = "requires downloaded SenseVoice weights"]
    fn explicit_devices_run_on_the_requested_backend() {
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../..");
        let opts = Options::new(&root, &root, &json!({"asr_device":"cpu"}));
        assert!(load(&opts).unwrap().device.gpu.is_none());
        let inventory = devices::asr_devices().unwrap();
        for gpu in inventory["devices"].as_array().unwrap() {
            let opts = Options::new(&root, &root, &json!({"asr_device":gpu["id"]}));
            assert_eq!(
                load(&opts).unwrap().device.gpu.as_deref(),
                gpu["name"].as_str()
            );
        }
    }

    #[test]
    #[ignore = "requires downloaded model and upstream zh.mp3 decoded to 16 kHz mono PCM16"]
    fn upstream_clip_has_one_final_transcript_in_both_modes() {
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../..");
        let opts = Options::new(&root, &root, &json!({"asr_language":"zh"}));
        let mut engine = load(&opts).unwrap();
        eprintln!("Vulkan adapter: {:?}", engine.device.gpu);
        let pcm: Vec<_> = std::fs::read(root.join(".runtime/asr-zh-16.pcm"))
            .unwrap()
            .as_chunks::<2>()
            .0
            .iter()
            .map(|s| i16::from_le_bytes(*s) as f32 / 32768.)
            .collect();
        for streaming in [false, true] {
            let (tx, events) = mpsc::channel();
            let (send, chunks) = mpsc::channel();
            for block in pcm.chunks(480) {
                send.send(block.to_vec()).unwrap();
            }
            drop(send);
            let result =
                recognize(&mut engine, streaming, chunks, &tx, &CancelToken::new()).unwrap();
            assert_eq!(result, "开放时间早上9点至下午5点。");
            assert_eq!(
                matches!(events.try_recv(), Ok(VoiceEvent::Partial(_))),
                streaming
            );
        }
    }
}
