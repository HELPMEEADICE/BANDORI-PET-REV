//! Native speech shared by the host, Chat and Compact. No window, database,
//! microphone or model is initialized by loading this crate.
mod realtime;
mod voice;

pub use realtime::{input, Source, SpeechInput};
#[cfg(windows)]
pub use voice::configure_chat_audio;
#[cfg(not(windows))]
pub fn configure_chat_audio(
    cmd: &mut std::process::Command,
    _assets: &std::path::Path,
    _dev: bool,
) {
    cmd.env_remove("BANDORI_CHAT_SNDFILE_DLL")
        .env_remove("BANDORI_CHAT_PORTAUDIO_DLL");
}
pub use voice::{decode_audio, play_voice, portaudio, synthesize_wav};

use serde_json::Value;
use std::{path::PathBuf, time::Duration};
use tokio::sync::{oneshot, watch, Semaphore};

pub type Result<T> = std::result::Result<T, String>;

fn string(v: &Value) -> &str {
    v.as_str().unwrap_or_default().trim()
}
fn runtime() -> Result<tokio::runtime::Runtime> {
    tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .map_err(|e| e.to_string())
}
fn client() -> Result<reqwest::Client> {
    reqwest::Client::builder()
        .redirect(reqwest::redirect::Policy::none())
        .retry(reqwest::retry::never())
        .connect_timeout(Duration::from_secs(20))
        .read_timeout(Duration::from_secs(180))
        .user_agent("BANDORI-PET-REV")
        .build()
        .map_err(|_| "语音网络客户端初始化失败".into())
}
fn network_error(e: reqwest::Error) -> String {
    e.without_url().to_string()
}

/// Single-use playback owned by the caller. Dropping a job cancels both
/// synthesis and playback. wait() resolves after the final neutral pose.
pub struct SpeechJob {
    cancel: watch::Sender<bool>,
    result: Option<oneshot::Receiver<Result<()>>>,
}
impl SpeechJob {
    pub fn cancel(&self) {
        self.cancel.send_replace(true);
    }
    pub async fn wait(&mut self) -> Result<()> {
        let result = self.result.as_mut().ok_or("语音任务已完成")?.await;
        self.result = None;
        result.map_err(|_| "语音线程异常退出")?
    }
}
impl Drop for SpeechJob {
    fn drop(&mut self) {
        self.cancel();
    }
}

/// Starts a single utterance on a bounded pool of dedicated device threads.
/// sink receives (open, form) after playback ticks, outside the audio lock.
pub fn speak(
    assets: PathBuf,
    cfg: Value,
    character: String,
    text: String,
    sink: impl FnMut(f32, f32) + Send + 'static,
) -> Result<SpeechJob> {
    speak_with_start(assets, cfg, character, text, sink, || {})
}

/// Notifies a preview UI when the first packet is accepted by the output
/// device. Failures before playback never trigger a false success message.
pub fn speak_with_start(
    assets: PathBuf,
    cfg: Value,
    character: String,
    text: String,
    mut sink: impl FnMut(f32, f32) + Send + 'static,
    started: impl FnOnce() + Send + 'static,
) -> Result<SpeechJob> {
    static SLOTS: Semaphore = Semaphore::const_new(4);
    let slot = SLOTS.try_acquire().map_err(|_| "语音任务已满")?;
    if text.trim().is_empty() || text.len() > realtime::INPUT_LIMIT {
        return Err("无效朗读内容".into());
    }
    let (cancel, mut stop) = watch::channel(false);
    let (done, rx) = oneshot::channel();
    let (input, source) = input();
    input.finish(&text);
    std::thread::Builder::new().name("pet-speech".into()).spawn(move || {
        let result = runtime().and_then(|rt| rt.block_on(async {
            let mut pose = |_,open,form| sink(open,form);
            let notify = std::cell::Cell::new(Some(started));
            let task = play_voice(&assets, &cfg, &character, source, |active| {
                if active {
                    if let Some(started) = notify.take() {
                        started();
                    }
                }
            }, &mut pose);
            tokio::select! {
                biased;
                _=stop.wait_for(|&cancel|cancel)=>Err("已取消语音合成".into()),
                result=tokio::time::timeout(Duration::from_secs(300), task)=>result.map_err(|_|"语音任务超时")?,
            }
        }));
        sink(0.,0.);
        drop(sink);
        drop(slot);
        let _ = done.send(result);
    }).map_err(|_| "无法创建语音线程")?;
    Ok(SpeechJob {
        cancel,
        result: Some(rx),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::sync::mpsc;

    #[test]
    fn cancellation_releases_waiting_request_and_resets_mouth() {
        runtime().unwrap().block_on(async {
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
            let cfg = json!({"tts_api_url":format!("http://{}",listener.local_addr().unwrap())});
            let (tx, rx) = mpsc::sync_channel(1);
            let mut job = speak(
                PathBuf::from("."),
                cfg,
                "a".into(),
                "测试".into(),
                move |a, b| {
                    let _ = tx.try_send((a, b));
                },
            )
            .unwrap();
            let _connection = tokio::time::timeout(Duration::from_secs(3), listener.accept())
                .await
                .unwrap()
                .unwrap();
            job.cancel();
            let result = tokio::time::timeout(Duration::from_secs(2), job.wait())
                .await
                .unwrap();
            assert_eq!(result.unwrap_err(), "已取消语音合成");
            assert_eq!(rx.try_recv().unwrap(), (0., 0.));
            assert!(job.wait().await.is_err());
        });
    }
}
