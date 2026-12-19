//! Qwen continuous text input. The first delivered packet commits the
//! transport: an HTTP retry after that point would repeat spoken words.
use crate::{config::string, Result};
use base64::{engine::general_purpose::STANDARD, Engine};
use futures_util::{SinkExt, StreamExt};
use pet_audio::PlaybackPacket;
use serde_json::{json, Value};
use std::time::Duration;
use tokio::{
    sync::mpsc::{unbounded_channel, UnboundedReceiver, UnboundedSender},
    time::timeout,
};
use tokio_tungstenite::{tungstenite::Message, MaybeTlsStream, WebSocketStream};

type Socket = WebSocketStream<MaybeTlsStream<tokio::net::TcpStream>>;
const SESSION_LIMIT: usize = 4096;
const PROBE: Duration = Duration::from_secs(2);

pub struct SpeechInput(UnboundedSender<Part>);
enum Part {
    Append(String),
    Finish(String),
}
impl SpeechInput {
    pub fn append(&self, text: &str) {
        if !text.is_empty() {
            let _ = self.0.send(Part::Append(text.into()));
        }
    }
    /// Supply the final, cleaned message for an HTTP-only TTS backend.
    pub fn finish(&self, text: &str) {
        let _ = self.0.send(Part::Finish(text.into()));
    }
}

pub(crate) struct Source {
    rx: UnboundedReceiver<Part>,
    done: bool,
    accumulated: String,
}

pub(crate) fn input() -> (SpeechInput, Source) {
    let (tx, rx) = unbounded_channel();
    (
        SpeechInput(tx),
        Source {
            rx,
            done: false,
            accumulated: String::new(),
        },
    )
}

impl Source {
    async fn next(&mut self) -> Result<Option<String>> {
        if self.done {
            return Ok(None);
        }
        match self.rx.recv().await {
            Some(Part::Append(delta)) => {
                self.accumulated.push_str(&delta);
                Ok(Some(delta))
            }
            Some(Part::Finish(final_text)) => {
                self.done = true;
                let rest = final_text
                    .strip_prefix(&self.accumulated)
                    .filter(|s| !s.is_empty())
                    .map(String::from);
                if !final_text.is_empty() {
                    self.accumulated = final_text;
                }
                Ok(rest)
            }
            None => Err("语音输入已关闭".into()),
        }
    }
    pub async fn full_text(&mut self) -> Result<&str> {
        while self.next().await?.is_some() {}
        Ok(&self.accumulated)
    }
}

pub(crate) struct Qwen {
    pub model: String,
    pub voice: String,
    pub continuous: bool,
}
impl Qwen {
    pub async fn probe(client: &reqwest::Client, base: &str, name: &str) -> Option<Self> {
        let health = client
            .get(format!("{base}/healthz"))
            .timeout(PROBE)
            .send()
            .await
            .ok()?
            .error_for_status()
            .ok()?
            .json::<Value>()
            .await
            .ok()?;
        let model = string(&health["model"]);
        let default_voice = string(&health["default_voice"]);
        if model.is_empty() || default_voice.is_empty() {
            return None;
        }
        let mut voice = default_voice.to_string();
        if let Ok(resp) = client
            .get(format!("{base}/v1/voices"))
            .timeout(PROBE)
            .send()
            .await
        {
            let list = resp.json::<Value>().await.unwrap_or_default();
            let candidates = list["data"]
                .as_array()
                .into_iter()
                .flatten()
                .filter(|item| {
                    !string(&item["voice"]).is_empty()
                        && item["supported_models"]
                            .as_array()
                            .is_none_or(|a| a.is_empty() || a.iter().any(|v| v == model))
                });
            if let Some(found) = candidates
                .clone()
                .find(|item| item["voice"] == name)
                .or_else(|| {
                    candidates
                        .into_iter()
                        .find(|item| item["speaker_name"] == name)
                })
            {
                voice = string(&found["voice"]).into();
            }
        }
        Some(Self {
            model: model.into(),
            voice,
            continuous: health["capabilities"]["continuous_text_to_audio"] == true,
        })
    }

    async fn open(&self, url: &str, language: &str) -> Result<Socket> {
        let (mut socket, _) = tokio_tungstenite::connect_async(url)
            .await
            .map_err(|_| "无法连接实时语音服务")?;
        let created = receive(&mut socket).await?;
        if created["type"] != "session.created"
            || created["session"]["capabilities"]["continuous_text_to_audio"] != true
        {
            return Err("不支持实时语音输入".into());
        }
        send(&mut socket,json!({"type":"session.update","session":{
            "model":self.model,"voice":self.voice,"language_type":language,"mode":"server_commit",
            "continuous":true,"response_format":"pcm","sample_rate":24000
        }})).await?;
        let updated = receive(&mut socket).await?;
        let options = &updated["session"];
        if updated["type"] != "session.updated"
            || options["continuous"] != true
            || options["response_format"] != "pcm"
            || options["sample_rate"] != 24000
        {
            return Err("实时语音服务不支持 24kHz PCM".into());
        }
        Ok(socket)
    }

    pub async fn stream(
        &self,
        base: &str,
        language: &str,
        input: &mut Source,
        mut emit: impl FnMut(PlaybackPacket, &str) -> Result<()>,
    ) -> Result<()> {
        let mut url = reqwest::Url::parse(&format!("{base}/api-ws/v1/realtime"))
            .map_err(|_| "语音地址无效")?;
        url.set_scheme(if url.scheme() == "https" { "wss" } else { "ws" })
            .map_err(|_| "语音地址无效")?;
        let mut pending = String::new();
        let mut sent = String::new();
        let mut total = 0;
        loop {
            if pending.is_empty() {
                let Some(delta) = input.next().await? else {
                    return Ok(());
                };
                pending = delta;
            }
            let mut socket = timeout(PROBE, self.open(url.as_str(), language))
                .await
                .map_err(|_| "语音握手超时")??;
            let mut remaining = SESSION_LIMIT;
            let mut finishing = false;
            loop {
                if !pending.is_empty() && remaining > 0 {
                    let limit = pending
                        .char_indices()
                        .nth(remaining)
                        .map(|(offset, _)| offset)
                        .unwrap_or(pending.len());
                    let delta = pending.drain(..limit).collect::<String>();
                    send(
                        &mut socket,
                        json!({"type":"input_text_buffer.append","text":delta}),
                    )
                    .await?;
                    sent.push_str(&delta);
                    remaining -= delta.chars().count();
                }
                if !finishing && (remaining == 0 || input.done) {
                    send(&mut socket, json!({"type":"session.finish"})).await?;
                    finishing = true;
                }
                tokio::select! {
                    next=input.next(),if !finishing=>{
                        pending=next?.unwrap_or_default();
                    }
                    event=timeout(Duration::from_secs(120),receive(&mut socket))=>{
                        let value=event.map_err(|_|"实时语音超时")??;
                        match string(&value["type"]){
                            "response.audio.delta"=>{
                                let b64=string(&value["delta"]);
                                total+=b64.len();
                                if total>64*1024*1024{return Err("实时语音数据过大".into())}
                                if !b64.is_empty(){emit(pcm(b64)?,&sent)?;}
                            }
                            "response.done" if value["response"]["status"]!="completed"=>return Err("实时语音生成不完整".into()),
                            "session.finished" if finishing=>break,
                            "session.finished"=>return Err("实时语音会话提前结束".into()),
                            _=>{}
                        }
                    }
                }
            }
        }
    }
}

pub(crate) fn pcm(b64: &str) -> Result<PlaybackPacket> {
    let bytes = STANDARD.decode(b64).map_err(|_| "无效 PCM 数据")?;
    if bytes.len() % 2 != 0 {
        return Err("PCM 样本不完整".into());
    }
    PlaybackPacket::pcm16(&bytes, 24000, 1).map_err(String::from)
}
async fn send(socket: &mut Socket, value: Value) -> Result<()> {
    timeout(
        Duration::from_secs(10),
        socket.send(Message::Text(value.to_string().into())),
    )
    .await
    .map_err(|_| "实时语音写入超时")?
    .map_err(|_| "实时语音写入失败".into())
}
async fn receive(socket: &mut Socket) -> Result<Value> {
    loop {
        match socket.next().await {
            Some(Ok(Message::Text(s))) => {
                let value: Value = serde_json::from_str(&s).map_err(|_| "无效实时语音数据")?;
                if value["type"] == "error" {
                    return Err("实时语音合成失败".into());
                }
                return Ok(value);
            }
            Some(Ok(Message::Ping(_) | Message::Pong(_))) => continue,
            _ => return Err("实时语音连接已断开".into()),
        }
    }
}
