//! Rust audio adapter. Use the packaged PortAudio and libsndfile binaries
//! directly, without initializing a Python interpreter or Qt event loop.
use crate::{
    config::string,
    model::{client, network_error, runtime},
    CancelToken, ChatService, Result,
};
use libloading::Library;
use pet_audio::{DevicePlayback, PlaybackPacket, SndFileApi};
use reqwest::multipart;
use serde_json::{json, Value};
use std::{
    path::{Path, PathBuf},
    sync::{
        atomic::Ordering,
        mpsc::{self, Receiver, Sender},
        OnceLock,
    },
    time::Duration,
};

#[derive(Debug, Clone)]
pub enum VoiceEvent {
    Recording,
    Transcribed(String),
    Playing,
    Done,
    Cancelled,
    Error(String),
}

fn library(assets: &Path, device: bool) -> Result<(Library, PathBuf)> {
    let exe = std::env::current_exe().map_err(|e| e.to_string())?;
    let mut paths = Vec::new();
    for root in [assets, exe.parent().unwrap_or(assets)] {
        for dir in [root.to_owned(), root.join("lib")] {
            paths.push(dir.join(if device {
                "_sounddevice_data/portaudio-binaries"
            } else {
                "_soundfile_data"
            }));
            paths.push(dir);
        }
    }
    #[cfg(target_os = "windows")]
    let names: &[&str] = if device {
        &[
            "libportaudio64bit.dll",
            "libportaudioarm64.dll",
            "portaudio.dll",
        ]
    } else {
        &[
            "libsndfile_x64.dll",
            "libsndfile_arm64.dll",
            "libsndfile-1.dll",
        ]
    };
    #[cfg(target_os = "macos")]
    let names: &[&str] = if device {
        &["libportaudio.dylib", "libportaudio.2.dylib"]
    } else {
        &[
            "libsndfile_arm64.dylib",
            "libsndfile_x86_64.dylib",
            "libsndfile.1.dylib",
        ]
    };
    #[cfg(all(unix, not(target_os = "macos")))]
    let names: &[&str] = if device {
        &["libportaudio.so.2"]
    } else {
        &[
            "libsndfile_x86_64.so",
            "libsndfile_aarch64.so",
            "libsndfile.so.1",
        ]
    };
    #[cfg(unix)]
    paths.push(PathBuf::new());
    for dir in paths {
        for name in names {
            let path = dir.join(name);
            if !dir.as_os_str().is_empty() && !path.is_file() {
                continue;
            }
            // SAFETY: Only fixed library names in trusted application resource
            // locations (or the Unix dynamic linker's lookup path) are loaded.
            if let Ok(lib) = unsafe { Library::new(&path) } {
                return Ok((lib, path));
            }
        }
    }
    Err(format!("找不到音频运行库 {}", names[0]))
}

fn portaudio(assets: &Path) -> Result<&'static Path> {
    // Keep PortAudio initialized across devices and serialize the first startup.
    static PA: OnceLock<Result<(Library, PathBuf)>> = OnceLock::new();
    PA.get_or_init(|| {
        let (lib, path) = library(assets, true)?;
        // SAFETY: Pa_Initialize takes no arguments and returns a PaError.
        // The library handle stays alive for the remainder of this process.
        let status = unsafe {
            lib.get::<unsafe extern "C" fn() -> i32>(b"Pa_Initialize\0")
                .map_err(|e| e.to_string())?()
        };
        if status != 0 {
            return Err(format!("初始化录音与播放设备失败：{status}"));
        }
        Ok((lib, path))
    })
    .as_ref()
    .map(|(_, p)| p.as_path())
    .map_err(Clone::clone)
}

fn decode(assets: &Path, data: &[u8]) -> Result<PlaybackPacket> {
    let (lib, _) = library(assets, false)?;
    let mut addr = [0usize; 5];
    for (entry, symbol) in addr.iter_mut().zip([
        "sf_open_virtual",
        "sf_readf_float",
        "sf_close",
        "sf_error",
        "sf_strerror",
    ]) {
        // SAFETY: Store libsndfile entry points in the order required by
        // SndFileApi; the library outlives this synchronous decode.
        *entry = unsafe {
            *lib.get::<*const ()>(symbol.as_bytes())
                .map_err(|e| e.to_string())? as usize
        };
    }
    // SAFETY: Symbols above match SndFileApi's declared ABI.
    let decoder = unsafe { SndFileApi::from_addresses(addr) };
    PlaybackPacket::decoded(decoder.decode(data)?).map_err(String::from)
}

fn field<'a>(v: &'a Value, key: &str, default: &'a str) -> &'a str {
    let value = string(&v[key]);
    if value.is_empty() {
        default
    } else {
        value
    }
}

fn asr_url(raw: &str) -> Result<reqwest::Url> {
    let raw = if raw.contains("://") {
        raw.to_owned()
    } else {
        format!("http://{raw}")
    };
    let mut url = reqwest::Url::parse(&raw).map_err(|_| "语音识别地址无效")?;
    match url.path().trim_end_matches('/') {
        "" => url.set_path("/v1/audio/transcriptions"),
        "/v1" | "/v1/audio" => url.set_path("/v1/audio/transcriptions"),
        _ if url.path().ends_with('/') => {
            url.set_path(&format!("{}v1/audio/transcriptions", url.path()))
        }
        _ => {}
    }
    Ok(url)
}

/// The settings window owns installation. Start only the existing managed
/// service, only for the configured local endpoint, never for custom endpoints.
async fn ensure_local_asr(root: &Path, url: &reqwest::Url) -> Result<()> {
    use std::process::Stdio;
    use tokio::{net::TcpStream, time::sleep};
    let port = std::env::var("ASR_PORT")
        .ok()
        .and_then(|s| s.parse::<u16>().ok())
        .unwrap_or(8000);
    if url.scheme() != "http"
        || !matches!(url.host_str(), Some("localhost" | "127.0.0.1" | "[::1]"))
        || url.port_or_known_default() != Some(port)
        || url.path().trim_end_matches('/') != "/v1/audio/transcriptions"
    {
        return Ok(());
    }
    let host = if url.host_str() == Some("[::1]") {
        "::1"
    } else {
        "127.0.0.1"
    };
    if TcpStream::connect((host, port)).await.is_ok() {
        return Ok(());
    }
    let dir = root.join(".runtime/asr-server");
    let python = dir.join(if cfg!(windows) {
        ".venv/Scripts/python.exe"
    } else {
        ".venv/bin/python"
    });
    let script = dir.join("server.py");
    if !python.is_file() || !script.is_file() {
        return Ok(());
    }
    let owner = std::env::var("BANDORI_PET_MAIN_PID")
        .ok()
        .and_then(|v| v.parse::<u32>().ok())
        .filter(|&id| id > 0)
        .unwrap_or_else(std::process::id);
    let mut cmd = std::process::Command::new(python);
    cmd.current_dir(&dir)
        .arg(script)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .env("ASR_OWNER_PID", owner.to_string())
        .env("ASR_HOST", host)
        .env("ASR_PORT", port.to_string());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x08000000);
    }
    let mut child = cmd.spawn().map_err(|e| format!("本地 ASR 启动失败：{e}"))?;
    // Keep the child alive for subsequent requests and reap it on Unix. Its
    // own owner monitor exits with the desktop application.
    std::thread::spawn(move || {
        let _ = child.wait();
    });
    for _ in 0..120 {
        sleep(Duration::from_millis(250)).await;
        if TcpStream::connect((host, port)).await.is_ok() {
            return Ok(());
        }
    }
    Err("本地 ASR 服务启动超时".into())
}

impl ChatService {
    pub fn record_and_transcribe(&self) -> (CancelToken, Receiver<VoiceEvent>) {
        self.voice(None)
    }
    pub fn speak(&self, character: &str, text: &str) -> (CancelToken, Receiver<VoiceEvent>) {
        self.voice(Some((character.to_string(), text.to_string())))
    }
    fn voice(&self, speech: Option<(String, String)>) -> (CancelToken, Receiver<VoiceEvent>) {
        let (tx, rx) = mpsc::channel();
        let token = CancelToken::new();
        let cancel = token.clone();
        let svc = self.clone();
        std::thread::spawn(move || {
            let result = runtime().and_then(|rt| {
                rt.block_on(async {
                    let cfg = svc.settings()?;
                    let task = async {
                        if let Some((character, text)) = speech {
                            svc.play_voice(&cfg, &character, &text, &tx).await
                        } else {
                            svc.transcribe(&cfg, &tx, &cancel).await
                        }
                    };
                    tokio::select! {biased;_=cancel.cancelled()=>Ok(()), result=task=>result}
                })
            });
            let _ = tx.send(if cancel.is_cancelled() {
                VoiceEvent::Cancelled
            } else if let Err(e) = result {
                VoiceEvent::Error(e)
            } else {
                VoiceEvent::Done
            });
        });
        (token, rx)
    }

    async fn transcribe(
        &self,
        cfg: &Value,
        tx: &Sender<VoiceEvent>,
        cancel: &CancelToken,
    ) -> Result<()> {
        let library = portaudio(&self.inner.assets)?;
        let rate = cfg["asr_sample_rate"]
            .as_u64()
            .unwrap_or(16000)
            .clamp(8000, 192000) as u32;
        let max = cfg["asr_max_record_seconds"]
            .as_f64()
            .unwrap_or(60.)
            .clamp(1., 300.);
        let _ = tx.send(VoiceEvent::Recording);
        // SAFETY: portaudio() initialized the library once and retains it.
        let bytes = unsafe {
            pet_audio::record_microphone(
                library,
                rate,
                max,
                |duration| {
                    std::thread::sleep(duration);
                    cancel.is_cancelled() || cancel.stop_recording.load(Ordering::Acquire)
                },
                |_| Ok(()),
                |s| s,
            )
        }?
        .ok_or("没有可提交的录音")?;
        if cancel.is_cancelled() {
            return Ok(());
        }
        let file = multipart::Part::bytes(bytes)
            .file_name("speech.wav")
            .mime_str("audio/wav")
            .map_err(network_error)?;
        let mut form = multipart::Form::new().part("file", file).text(
            "model",
            field(cfg, "asr_model_id", "whisper-large-v3").to_owned(),
        );
        if let Some(language) = cfg["asr_language"].as_str().filter(|s| !s.is_empty()) {
            form = form.text("language", language.to_owned())
        }
        let url = asr_url(field(
            cfg,
            "asr_api_url",
            "http://127.0.0.1:8000/v1/audio/transcriptions",
        ))?;
        ensure_local_asr(self.inner.config.parent().unwrap_or(Path::new(".")), &url).await?;
        let mut request = client()?
            .post(url)
            .multipart(form)
            .timeout(Duration::from_secs(
                cfg["asr_timeout_seconds"]
                    .as_u64()
                    .unwrap_or(60)
                    .clamp(5, 600),
            ));
        let key = string(&cfg["asr_api_key"]);
        if !key.is_empty() {
            request = request.bearer_auth(key)
        }
        let result = request
            .send()
            .await
            .and_then(|r| r.error_for_status())
            .map_err(network_error)?
            .json::<Value>()
            .await
            .map_err(network_error)?;
        let text = string(&result["text"]);
        if text.is_empty() {
            return Err("未识别到语音".into());
        }
        let _ = tx.send(VoiceEvent::Transcribed(text.into()));
        Ok(())
    }

    /// A companion receives the original WAV file, never local speaker output.
    pub fn speech_remote(
        &self,
        character: &str,
        text: &str,
    ) -> (CancelToken, Receiver<Result<Vec<u8>>>) {
        let (tx, rx) = mpsc::channel();
        let svc = self.clone();
        let character = character.to_owned();
        let text = text.to_owned();
        let token = CancelToken::new();
        let cancel = token.clone();
        std::thread::spawn(move || {
            let result=runtime().and_then(|rt|rt.block_on(async{
                let cfg=svc.settings()?;
                let task=async {
                    let client=client()?;
                    let text=Self::spoken_text(&client,&cfg,&text).await?;
                    let wav=synthesize(&client,&svc.inner.assets,&cfg,&character,&text,None::<fn(PlaybackPacket)->Result<()>>).await?;
                    svc.settings()?;
                    wav.ok_or_else(||"语音服务未返回 WAV 文件".to_owned())
                };
                tokio::select!{biased;_=cancel.cancelled()=>Err("已取消语音合成".to_owned()),result=task=>result}
            }));
            let _ = tx.send(result);
        });
        (token, rx)
    }

    async fn spoken_text(client: &reqwest::Client, cfg: &Value, text: &str) -> Result<String> {
        let language = field(cfg, "tts_language", "Chinese");
        let mut text = clean_speech(text);
        if text.is_empty() {
            return Err("没有可朗读的文字".into());
        }
        if cfg["tts_translate_to_selected_language"] != false
            && !matches!(language, "Chinese" | "zh" | "中文")
        {
            let translation=async {
                crate::model::Endpoint::new(cfg,true)?.generate(client,json!([
                    {"role":"system","content":format!("把用户给出的聊天台词翻译成自然的{language}，只输出译文，不要解释。保留语气，不要输出动作标签。")},
                    {"role":"user","content":text}
                ])).await
            }.await;
            let translated = clean_speech(&translation.unwrap_or_default());
            if !translated.is_empty() {
                text = translated;
            } else if cfg["tts_preset"] == "irodori" {
                return Err("Irodori 需要日语翻译，请检查辅助模型设置".into());
            }
        }
        Ok(text)
    }

    async fn play_voice(
        &self,
        cfg: &Value,
        character: &str,
        text: &str,
        tx: &Sender<VoiceEvent>,
    ) -> Result<()> {
        let client = client()?;
        let text = Self::spoken_text(&client, cfg, text).await?;
        let language = field(cfg, "tts_language", "Chinese");
        let assets = &self.inner.assets;
        let mut player = DevicePlayback::default();
        let mut started = false;
        synthesize(
            &client,
            assets,
            cfg,
            character,
            &text,
            Some(|packet: PlaybackPacket| {
                let device = portaudio(assets)?;
                if player
                    .layout()
                    .is_some_and(|layout| layout != packet.layout())
                {
                    player.reset()
                }
                // SAFETY: The globally initialized PortAudio library owns the
                // device for the duration of playback. Drop resets pending buffers.
                unsafe { player.enqueue(packet, Some((&text, language, started)), Some(device))? };
                if !started {
                    let _ = tx.send(VoiceEvent::Playing);
                    started = true;
                }
                Ok(())
            }),
        )
        .await?;
        while !player.is_idle() {
            player.tick()?;
            tokio::time::sleep(Duration::from_millis(15)).await;
        }
        Ok(())
    }
}

fn clean_speech(text: &str) -> String {
    static TAG: OnceLock<regex::Regex> = OnceLock::new();
    TAG.get_or_init(|| regex::Regex::new(r"\[[A-Za-z0-9_.-]+\]").unwrap())
        .replace_all(text, "")
        .trim()
        .into()
}

async fn synthesize(
    client: &reqwest::Client,
    assets: &Path,
    cfg: &Value,
    character: &str,
    text: &str,
    mut play: Option<impl FnMut(PlaybackPacket) -> Result<()>>,
) -> Result<Option<Vec<u8>>> {
    let base = field(cfg, "tts_api_url", "http://127.0.0.1:9880").trim_end_matches('/');
    let name = field(cfg, "tts_reference_character", character);
    if name.contains(['/', '\\', ':']) || matches!(name, "." | ".." | "") {
        return Err("无效语音角色".into());
    }
    let irodori = cfg["tts_preset"] == "irodori";
    let language = field(cfg, "tts_language", "Chinese");
    let mut health = Value::Null;
    if !irodori {
        if let Ok(resp) = client
            .get(format!("{base}/healthz"))
            .timeout(Duration::from_secs(2))
            .send()
            .await
        {
            health = resp.json::<Value>().await.unwrap_or_default();
        }
    }
    let qwen = health["model"].is_string() && health["default_voice"].is_string();
    let (url, mut body) = if qwen {
        let mut voice = string(&health["default_voice"]).to_string();
        if let Ok(resp) = client
            .get(format!("{base}/v1/voices"))
            .timeout(Duration::from_secs(2))
            .send()
            .await
        {
            let list = resp.json::<Value>().await.unwrap_or_default();
            for item in list["data"].as_array().into_iter().flatten() {
                if item["voice"] == name || item["speaker_name"] == name {
                    voice = string(&item["voice"]).into();
                    break;
                }
            }
        }
        (
            format!("{base}/v1/audio/speech"),
            json!({"model":health["model"],"voice":voice,"language_type":language,"text":text}),
        )
    } else {
        let root = assets.join(if name.starts_with("rs_") {
            "revue_starlight_audio_reference"
        } else {
            "audio_reference"
        });
        let file = ["mp3", "wav", "flac", "ogg", "m4a"]
            .iter()
            .map(|ext| root.join(format!("{name}.{ext}")))
            .find(|p| p.is_file())
            .unwrap_or_else(|| root.join(format!("{name}.mp3")));
        let mut request = json!({"text":text,"text_language":language,"refer_wav_path":file,"cut_punc":"","temperature":cfg["tts_temperature"].as_f64().unwrap_or(0.9).clamp(0.01,2.)});
        let dialog = std::fs::read(root.join("dialog.json"))
            .ok()
            .and_then(|raw| serde_json::from_slice::<Value>(&raw).ok())
            .unwrap_or_default();
        if cfg["tts_use_reference_text"] == true
            && matches!(language, "Japanese" | "ja" | "日文")
            && !string(&dialog[name]).is_empty()
        {
            request["prompt_text"] = dialog[name].clone();
        }
        let speed = cfg["tts_speed_rate"]
            .as_f64()
            .unwrap_or(1.)
            .clamp(0.75, 1.25);
        if (speed - 1.).abs() >= 0.015 {
            request["speed_factor"] = json!(speed);
        }
        if irodori {
            if !string(&cfg["emotion_text"]).is_empty() {
                request["emotion_text"] = cfg["emotion_text"].clone()
            }
        } else if let Ok(resp) = client
            .get(format!("{base}/lora/list"))
            .timeout(Duration::from_secs(5))
            .send()
            .await
        {
            let list = resp.json::<Value>().await.unwrap_or_default();
            if let Some(loras) = list["loras"].as_object() {
                let selected = dialog["__groups"]
                    .as_object()
                    .into_iter()
                    .flat_map(|g| g.values())
                    .find(|v| {
                        v["characters"]
                            .as_array()
                            .is_some_and(|a| a.iter().any(|key| key == name))
                    })
                    .map(|v| string(&v["lora_id"]))
                    .filter(|id| !id.is_empty() && loras.contains_key(*id));
                if let Some(id) = selected {
                    request["lora_id"] = json!(id)
                } else if play.is_some() {
                    let _ = client
                        .post(format!("{base}/lora/unload"))
                        .timeout(Duration::from_secs(5))
                        .send()
                        .await;
                }
            }
        }
        (format!("{base}/"), request)
    };
    let remote = play.is_none();
    let streaming = !remote && cfg["tts_streaming"].as_bool().unwrap_or(!irodori);
    let mut played = false;
    for stream in [true, false] {
        if stream && !streaming {
            continue;
        }
        let attempt = async {
            let mut request = body.clone();
            if qwen {
                request["stream"] = json!(stream)
            } else if stream {
                request["stream_mode"] = json!("normal");
                request["media_type"] = json!("ogg");
                request["stream_format"] = json!("framed");
                request["chunk_size"] = json!(8);
            } else {
                request["stream_mode"] = json!("close");
                request["media_type"] = json!("wav");
            }
            let mut response = client
                .post(&url)
                .json(&request)
                .send()
                .await
                .map_err(network_error)?;
            if !response.status().is_success() && request.get("speed_factor").is_some() {
                request.as_object_mut().unwrap().remove("speed_factor");
                body.as_object_mut().unwrap().remove("speed_factor");
                response = client
                    .post(&url)
                    .json(&request)
                    .send()
                    .await
                    .map_err(network_error)?;
            }
            response = response.error_for_status().map_err(network_error)?;
            let mut emit = |packet: PlaybackPacket| -> Result<()> {
                if packet.is_empty() {
                    return Ok(());
                }
                // Never retry a request once any packet reached the sink.
                played = true;
                play.as_mut().ok_or("未指定播放设备")?(packet)
            };
            if stream {
                let mut pending = Vec::new();
                let mut total = 0;
                while let Some(chunk) = response.chunk().await.map_err(network_error)? {
                    total += chunk.len();
                    if total > MAX_AUDIO_BYTES {
                        return Err("语音数据超过大小限制".into());
                    }
                    pending.extend_from_slice(&chunk);
                    read_packets(assets, &mut pending, qwen, false, &mut emit)?;
                }
                read_packets(assets, &mut pending, qwen, true, &mut emit)?;
            } else {
                if qwen {
                    let result = response.json::<Value>().await.map_err(network_error)?;
                    let id = string(&result["output"]["audio"]["id"]);
                    if id.is_empty()
                        || !id
                            .bytes()
                            .all(|b| b.is_ascii_alphanumeric() || b"_-.".contains(&b))
                        || matches!(id, "." | "..")
                    {
                        return Err("缺少有效语音编号".into());
                    }
                    response = client
                        .get(format!("{base}/v1/audio/{id}"))
                        .send()
                        .await
                        .and_then(|r| r.error_for_status())
                        .map_err(network_error)?;
                }
                let mut data = Vec::new();
                while let Some(chunk) = response.chunk().await.map_err(network_error)? {
                    if data.len() + chunk.len() > MAX_AUDIO_BYTES {
                        return Err("语音数据超过大小限制".into());
                    }
                    data.extend_from_slice(&chunk);
                }
                if remote {
                    if data.len() < 44 || &data[..4] != b"RIFF" || &data[8..12] != b"WAVE" {
                        return Err("语音服务未返回 WAV 文件".into());
                    }
                    return Ok(Some(data));
                }
                emit(decode(assets, &data)?)?;
            }
            if !played {
                return Err("语音服务未返回音频".to_owned());
            }
            Ok(None)
        }
        .await;
        if !stream || played || attempt.is_ok() {
            return attempt;
        }
    }
    Err("语音服务不可用".into())
}

const MAX_AUDIO_BYTES: usize = 64 * 1024 * 1024;

/// Qwen HTTP deltas are JSON lines containing base64 mono PCM16. Legacy
/// servers use consecutive [big-endian u32 byte length, Ogg file] frames.
/// TCP boundaries can split the length, a JSON string, or any audio sample.
fn read_packets(
    assets: &Path,
    data: &mut Vec<u8>,
    qwen: bool,
    eof: bool,
    emit: &mut impl FnMut(PlaybackPacket) -> Result<()>,
) -> Result<()> {
    use base64::{engine::general_purpose::STANDARD, Engine};
    let mut rest = data.as_slice();
    while !rest.is_empty() {
        if qwen {
            let end = match rest.iter().position(|&b| b == b'\n') {
                Some(i) => i + 1,
                None if eof => rest.len(),
                None => break,
            };
            let line = &rest[..end];
            rest = &rest[end..];
            if line.iter().all(u8::is_ascii_whitespace) {
                continue;
            }
            let item: Value = serde_json::from_slice(line).map_err(|_| "无效 Qwen 流式音频")?;
            let b64 = string(&item["output"]["audio"]["data"]);
            if !b64.is_empty() {
                let pcm = STANDARD.decode(b64).map_err(|_| "无效 PCM 数据")?;
                if pcm.len() % 2 != 0 {
                    return Err("PCM 样本不完整".into());
                }
                emit(PlaybackPacket::pcm16(&pcm, 24000, 1)?)?;
            }
        } else {
            let Some(header) = rest.get(..4) else { break };
            let size = u32::from_be_bytes(header.try_into().unwrap()) as usize;
            if size == 0 || size > MAX_AUDIO_BYTES {
                return Err("音频帧大小无效".into());
            }
            if rest.len() < 4 + size {
                break;
            }
            emit(decode(assets, &rest[4..4 + size])?)?;
            rest = &rest[4 + size..];
        }
    }
    if eof && !rest.is_empty() {
        return Err("音频帧不完整".into());
    }
    data.drain(..data.len() - rest.len());
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn asr_paths_and_speech_cleanup() {
        for suffix in ["", "/", "/v1", "/v1/audio/", "/v1/audio/transcriptions"] {
            let url = asr_url(&format!("127.0.0.1:8000{suffix}")).unwrap();
            assert_eq!(
                url.as_str(),
                "http://127.0.0.1:8000/v1/audio/transcriptions"
            );
        }
        assert_eq!(
            asr_url("https://asr.test/custom").unwrap().path(),
            "/custom"
        );
        assert_eq!(clean_speech(" [love]你好！[DONE] "), "你好！");
    }

    #[test]
    fn fragmented_qwen_pcm_and_incomplete_audio_frames() {
        let line = br#"{"output":{"audio":{"data":"AQIDBA=="}}}"#;
        let mut pending = Vec::new();
        let mut events = Vec::new();
        let mut sink = |packet: PlaybackPacket| {
            events.push(packet.layout());
            Ok(())
        };
        for b in line.iter().chain(b"\r\n").chain(line) {
            pending.push(*b);
            read_packets(Path::new("."), &mut pending, true, false, &mut sink).unwrap();
        }
        read_packets(Path::new("."), &mut pending, true, true, &mut sink).unwrap();
        assert!(pending.is_empty());
        assert_eq!(events, [(24000, 1); 2]);
        let mut odd = br#"{"output":{"audio":{"data":"AQ=="}}}"#.to_vec();
        assert!(read_packets(Path::new("."), &mut odd, true, true, &mut |_| Ok(())).is_err());
        for mut frame in [vec![0, 0, 0], vec![0, 0, 0, 2, 1], vec![255; 4]] {
            assert!(
                read_packets(Path::new("."), &mut frame, false, true, &mut |_| Ok(())).is_err()
            );
        }
    }
}
