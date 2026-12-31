//! Shared synthesis and playback kernel. Device access stays on the caller's
//! worker thread; the current-thread runtime also drives lip-sync ticks.
use crate::{
    client, network_error,
    realtime::{self, Qwen, Source},
    string, Result,
};
#[cfg(unix)]
use libloading::Library;
use pet_audio::{DevicePlayback, PlaybackPacket, SndFileApi};
use serde_json::{json, Value};
#[cfg(unix)]
use std::path::PathBuf;
use std::{path::Path, sync::OnceLock, time::Duration};

mod streaming;

#[cfg(windows)]
mod windows_audio;
#[cfg(windows)]
pub use windows_audio::configure_chat_audio;
#[cfg(windows)]
use windows_audio::library;

#[cfg(unix)]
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

pub fn portaudio(assets: &Path) -> Result<pet_audio::AudioSession> {
    let (lib, path) = library(assets, true)?;
    // SAFETY: library() selects the trusted PortAudio binary for this platform.
    unsafe { pet_audio::AudioSession::initialize(lib, path) }
}

fn decode(assets: &Path, data: &[u8]) -> Result<PlaybackPacket> {
    PlaybackPacket::decoded(decode_audio(assets, data)?).map_err(String::from)
}

/// Decode an in-memory sound using the same trusted libsndfile as Chat.
/// No speaker is opened. The returned samples own their storage.
pub fn decode_audio(assets: &Path, data: &[u8]) -> Result<pet_audio::DecodedAudio> {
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
    decoder.decode(data)
}

fn field<'a>(v: &'a Value, key: &str, default: &'a str) -> &'a str {
    let value = string(&v[key]);
    if value.is_empty() {
        default
    } else {
        value
    }
}

pub async fn synthesize_wav(
    assets: &Path,
    cfg: &Value,
    character: &str,
    text: &str,
) -> Result<Vec<u8>> {
    let client = client()?;
    let text = spoken_text(cfg, text).await?;
    let backend = probe(&client, cfg, character).await;
    synthesize(
        &client,
        assets,
        cfg,
        character,
        &text,
        backend.as_ref(),
        None::<fn(PlaybackPacket) -> Result<()>>,
    )
    .await?
    .ok_or_else(|| "语音服务未返回 WAV 文件".to_owned())
}

fn needs_translation(cfg: &Value, language: &str) -> bool {
    cfg["tts_translate_to_selected_language"] != false
        && !matches!(language, "Chinese" | "zh" | "中文")
}

async fn spoken_text(cfg: &Value, text: &str) -> Result<String> {
    let language = field(cfg, "tts_language", "Chinese");
    let mut text = clean_speech(text);
    if text.is_empty() {
        return Err("没有可朗读的文字".into());
    }
    if needs_translation(cfg, language) {
        let translation=async {
                pet_llm::Endpoint::new(cfg,true)?.generate(json!([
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

fn lip_delta<'a>(
    previous: &mut String,
    text: &'a str,
    language: &'a str,
    layout: Option<(u32, usize)>,
    next: (u32, usize),
    reset: impl FnOnce(),
) -> Option<(&'a str, &'a str, bool)> {
    if layout.is_some_and(|current| current != next) {
        reset();
        previous.clear();
    }
    if text == previous {
        return None;
    }
    let append = !previous.is_empty() && text.starts_with(previous.as_str());
    let delta = if append {
        &text[previous.len()..]
    } else {
        text
    };
    if append {
        previous.push_str(delta);
    } else {
        previous.clear();
        previous.push_str(text);
    }
    Some((delta, language, append))
}

pub async fn play_voice(
    assets: &Path,
    cfg: &Value,
    character: &str,
    source: Source,
    set_playing: impl Fn(bool),
    on_pose: &mut impl FnMut(f32, f32, f32),
) -> Result<()> {
    // Keep device work and lip-sync sampling on the worker thread. The
    // interval also advances while HTTP/WS waits for the next packet.
    // Drop the player before releasing the audio session, including on cancellation.
    let device = std::cell::OnceCell::new();
    let player = std::cell::RefCell::new(DevicePlayback::default());

    let mut ticks = tokio::time::interval(Duration::from_millis(33));
    ticks.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    let mut sample = || -> Result<()> {
        let player = player.borrow();
        if player.layout().is_some() {
            let (level, pose, _) = player.tick()?;
            set_playing(!player.is_idle());
            on_pose(level, pose.open, pose.form);
        }
        Ok(())
    };
    let mut lip_text = String::new();
    let language = field(cfg, "tts_language", "Chinese");

    let task = deliver(assets, cfg, character, source, |packet, text| {
        let mut player = player.borrow_mut();
        let lip_sync = lip_delta(
            &mut lip_text,
            text,
            language,
            player.layout(),
            packet.layout(),
            || player.reset(),
        );
        let audio = device
            .get_or_init(|| portaudio(assets))
            .as_ref()
            .map_err(Clone::clone)?;
        // SAFETY: The session owns a PortAudio reference until after player drops.
        if unsafe { player.enqueue(packet, lip_sync, Some(audio.path()))? } {
            set_playing(true);
        }
        Ok(())
    });
    tokio::pin!(task);
    loop {
        tokio::select! {
            result=&mut task=>{result?;break}
            _=ticks.tick()=>sample()?,
        }
    }
    while !player.borrow().is_idle() {
        ticks.tick().await;
        sample()?;
    }
    // A short final packet can drain before the next timer tick.
    set_playing(false);
    Ok(())
}

async fn probe(client: &reqwest::Client, cfg: &Value, character: &str) -> Option<Qwen> {
    if cfg["tts_preset"] == "irodori" {
        return None;
    }
    let base = field(cfg, "tts_api_url", "http://127.0.0.1:9880").trim_end_matches('/');
    let name = field(cfg, "tts_reference_character", character);
    Qwen::probe(client, base, name).await
}

async fn deliver(
    assets: &Path,
    cfg: &Value,
    character: &str,
    mut source: Source,
    mut play: impl FnMut(PlaybackPacket, &str) -> Result<()>,
) -> Result<()> {
    let client = client()?;
    let language = field(cfg, "tts_language", "Chinese");
    let translated = needs_translation(cfg, language);
    let backend = probe(&client, cfg, character).await;
    if let Some(qwen) = backend
        .as_ref()
        .filter(|q| q.continuous && cfg["tts_streaming"] != false && !translated)
    {
        let base = field(cfg, "tts_api_url", "http://127.0.0.1:9880").trim_end_matches('/');
        let mut committed = false;
        let streamed = qwen
            .stream(base, language, &mut source, |packet, text| {
                committed = true;
                play(packet, text)
            })
            .await;
        if committed {
            return streamed;
        }
    }
    let text = spoken_text(cfg, source.full_text().await?).await?;
    let mut cfg = std::borrow::Cow::Borrowed(cfg);
    if cfg["tts_preset"] == "irodori" {
        if let Some(emotion) = source.take_emotion() {
            cfg.to_mut()["emotion_text"] = json!(emotion);
        }
    }
    synthesize(
        &client,
        assets,
        &cfg,
        character,
        &text,
        backend.as_ref(),
        Some(|packet| play(packet, &text)),
    )
    .await?;
    Ok(())
}

fn clean_speech(text: &str) -> String {
    static TAG: OnceLock<regex::Regex> = OnceLock::new();
    TAG.get_or_init(|| regex::Regex::new(r"\[[A-Za-z0-9_.-]+\]").unwrap())
        .replace_all(text, "")
        .trim()
        .into()
}

fn reference_request(
    assets: &Path,
    cfg: &Value,
    name: &str,
    text: &str,
    language: &str,
    irodori: bool,
) -> (Value, Value) {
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
    if irodori && !string(&cfg["emotion_text"]).is_empty() {
        request["emotion_text"] = cfg["emotion_text"].clone()
    }
    (request, dialog)
}

async fn synthesize(
    client: &reqwest::Client,
    assets: &Path,
    cfg: &Value,
    character: &str,
    text: &str,
    backend: Option<&Qwen>,
    mut play: Option<impl FnMut(PlaybackPacket) -> Result<()>>,
) -> Result<Option<Vec<u8>>> {
    let base = field(cfg, "tts_api_url", "http://127.0.0.1:9880").trim_end_matches('/');
    let name = field(cfg, "tts_reference_character", character);
    if name.contains(['/', '\\', ':']) || matches!(name, "." | ".." | "") {
        return Err("无效语音角色".into());
    }
    let irodori = cfg["tts_preset"] == "irodori";
    let language = field(cfg, "tts_language", "Chinese");
    let qwen = backend.is_some();
    let (url, mut body) = if let Some(server) = backend {
        (
            format!("{base}/v1/audio/speech"),
            json!({"model":server.model,"voice":server.voice,"language_type":language,"text":text}),
        )
    } else {
        let (mut request, dialog) = reference_request(assets, cfg, name, text, language, irodori);
        if !irodori {
            if let Ok(resp) = client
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
        }
        (format!("{base}/"), request)
    };
    let remote = play.is_none();
    let route = streaming::Route::new(&url, field(cfg, "tts_preset", "qwen3"));
    let streaming =
        !remote && cfg["tts_streaming"].as_bool().unwrap_or(!irodori) && route.available();
    let mut protocol_rejected = false;
    let mut played = false;
    for stream in [true, false] {
        if stream && !streaming {
            continue;
        }
        let attempt = async {
            let mut request = body.clone();
            streaming::configure(&mut request, qwen, stream);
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
            if stream && streaming::incompatible(response.status().as_u16()) {
                protocol_rejected = true;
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
            // Some legacy servers return one complete audio file instead of
            // length-prefixed frames even when stream_mode was requested.
            let whole_file = !qwen
                && response
                    .headers()
                    .get(reqwest::header::CONTENT_TYPE)
                    .and_then(|v| v.to_str().ok())
                    .is_some_and(|kind| {
                        kind.starts_with("audio/") || kind.starts_with("application/ogg")
                    });
            if stream && !whole_file {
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
        if !stream && protocol_rejected && attempt.is_ok() {
            route.remember();
        }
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
                emit(realtime::pcm(b64)?)?;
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
mod compatibility;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn speech_cleanup() {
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

#[cfg(test)]
mod realtime_tests {
    use super::*;
    use crate::runtime;
    use futures_util::{SinkExt, StreamExt};
    use tokio::{
        io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
        net::TcpListener,
        time::timeout,
    };
    use tokio_tungstenite::{accept_async, tungstenite::Message};

    pub(super) async fn http(listener: &TcpListener, path: &str, body: Value) -> Value {
        let (socket, _) = listener.accept().await.unwrap();
        let mut reader = BufReader::new(socket);
        let mut line = String::new();
        reader.read_line(&mut line).await.unwrap();
        assert_eq!(line.split_whitespace().nth(1), Some(path));
        let mut size = 0;
        loop {
            line.clear();
            reader.read_line(&mut line).await.unwrap();
            if line.trim().is_empty() {
                break;
            }
            if let Some(len) = line.to_ascii_lowercase().strip_prefix("content-length:") {
                size = len.trim().parse::<usize>().unwrap();
            }
        }
        let mut request = vec![0; size];
        reader.read_exact(&mut request).await.unwrap();
        let body = body.to_string();
        let reply=format!("HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}",body.len());
        reader.get_mut().write_all(reply.as_bytes()).await.unwrap();
        if size == 0 {
            Value::Null
        } else {
            serde_json::from_slice(&request).unwrap()
        }
    }

    pub(super) async fn probe_requests(listener: &TcpListener) {
        http(listener,"/healthz",json!({"model":"voice","default_voice":"default","capabilities":{"continuous_text_to_audio":true}})).await;
        http(
            listener,
            "/v1/voices",
            json!({"data":[
                {"voice":"unsupported","speaker_name":"a","supported_models":["wrong"]},
                {"voice":"selected","speaker_name":"a","supported_models":["voice"]}
            ]}),
        )
        .await;
    }

    pub(super) fn wire(value: Value) -> Message {
        Message::Text(value.to_string().into())
    }
    pub(super) fn event(message: Message) -> Value {
        serde_json::from_str(message.to_text().unwrap()).unwrap()
    }

    #[test]
    fn websocket_accepts_incremental_input_splits_unicode_and_delivers_pcm() {
        runtime().unwrap().block_on(async{
            let listener=TcpListener::bind("127.0.0.1:0").await.unwrap();
            let cfg=json!({"tts_api_url":format!("http://{}",listener.local_addr().unwrap())});
            let (input,rx)=realtime::input();
            input.append("开头");
            let server=tokio::spawn(async move{
                probe_requests(&listener).await;
                let mut lengths=Vec::new();
                for session in 0..2{
                    let (socket,_)=listener.accept().await.unwrap();
                    let mut ws=accept_async(socket).await.unwrap();
                    ws.send(wire(json!({"type":"session.created","session":{"capabilities":{"continuous_text_to_audio":true}}}))).await.unwrap();
                    let opts=event(ws.next().await.unwrap().unwrap());
                    assert_eq!(opts["session"]["voice"],"selected");
                    ws.send(wire(json!({"type":"session.updated","session":opts["session"]}))).await.unwrap();
                    let mut text=String::new();
                    loop{
                        let received=event(ws.next().await.unwrap().unwrap());
                        if received["type"]=="session.finish"{break}
                        assert_eq!(received["type"],"input_text_buffer.append");
                        text.push_str(received["text"].as_str().unwrap());
                        if session==0 && text=="开头"{
                            input.append(&"猫".repeat(4095));
                            input.finish(&format!("开头{}","猫".repeat(4095)));
                        }
                    }
                    lengths.push(text.chars().count());
                    ws.send(wire(json!({"type":"response.audio.delta","delta":"AQIDBA=="}))).await.unwrap();
                    ws.send(wire(json!({"type":"session.finished"}))).await.unwrap();
                }
                assert_eq!(lengths,[4096,1]);
            });
            let mut packets=vec![];
            let test=deliver(Path::new("."),&cfg,"a",rx,|packet,text|{
                assert_eq!(packet.layout(),(24000,1));
                packets.push(text.chars().count());
                Ok(())
            });
            timeout(Duration::from_secs(6),test).await.unwrap().unwrap();
            server.await.unwrap();
            assert_eq!(packets,[4096,4097]);
        });
    }

    #[test]
    fn unsupported_websocket_reuses_clean_final_text_for_http() {
        runtime().unwrap().block_on(async {
            let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let cfg = json!({"tts_api_url":format!("http://{}",listener.local_addr().unwrap())});
            let server = tokio::spawn(async move {
                probe_requests(&listener).await;
                let (socket, _) = listener.accept().await.unwrap();
                let mut ws = accept_async(socket).await.unwrap();
                ws.send(wire(
                    json!({"type":"session.created","session":{"capabilities":{}}}),
                ))
                .await
                .unwrap();
                drop(ws);
                let payload = http(
                    &listener,
                    "/v1/audio/speech",
                    json!({"output":{"audio":{"data":"AQIDBA=="}}}),
                )
                .await;
                assert_eq!(payload["text"], "最终");
                assert_eq!(payload["voice"], "selected");
                assert_eq!(payload["stream"], true);
            });
            let (input, rx) = realtime::input();
            input.append("临时");
            input.finish("最终[smile]");
            let mut received = 0;
            let test = deliver(Path::new("."), &cfg, "a", rx, |_, text| {
                assert_eq!(text, "最终");
                received += 1;
                Ok(())
            });
            timeout(Duration::from_secs(6), test)
                .await
                .unwrap()
                .unwrap();
            server.await.unwrap();
            assert_eq!(received, 1);
        });
    }
}
