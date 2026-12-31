//! Chat ownership and settings checks for the shared speech engine.
use crate::{model::runtime, CancelToken, ChatService, Result, SpeechInput};
pub(crate) use pet_speech::portaudio;
use std::sync::mpsc::{self, Receiver, Sender};

#[derive(Debug, Clone)]
pub enum VoiceEvent {
    Device(String),
    Recording,
    Transcribing,
    /// Replacement snapshot, including any completed segments.
    Partial(String),
    Transcribed(String),
    Playing,
    /// The device queue drained. A streaming request can still resume.
    PlaybackIdle,
    Mouth {
        level: f32,
        open: f32,
        form: f32,
    },
    Done,
    Cancelled,
    Error(String),
}

type MouthSink = Box<dyn FnMut(f32, f32) + Send>;

/// Both enqueue and the sampling timer run on the same worker thread. Report
/// transitions only, including silent samples and gaps between network packets.
fn playback_notifier(tx: &Sender<VoiceEvent>) -> impl Fn(bool) + '_ {
    let playing = std::cell::Cell::new(false);
    move |active| {
        if playing.replace(active) != active {
            let _ = tx.send(if active {
                VoiceEvent::Playing
            } else {
                VoiceEvent::PlaybackIdle
            });
        }
    }
}

impl ChatService {
    pub fn speak(&self, character: &str, text: &str) -> (CancelToken, Receiver<VoiceEvent>) {
        let (input, job) = self.speak_stream(character);
        input.finish(text);
        job
    }
    pub fn speak_stream(
        &self,
        character: &str,
    ) -> (SpeechInput, (CancelToken, Receiver<VoiceEvent>)) {
        self.start_speech(character, None)
    }

    /// Send poses directly from the playback worker. This runs after tick()
    /// releases its audio lock and never on the PortAudio render callback.
    pub fn speak_with_lips(
        &self,
        character: &str,
        sink: impl FnMut(f32, f32) + Send + 'static,
    ) -> (SpeechInput, (CancelToken, Receiver<VoiceEvent>)) {
        self.start_speech(character, Some(Box::new(sink)))
    }

    fn start_speech(
        &self,
        character: &str,
        sink: Option<MouthSink>,
    ) -> (SpeechInput, (CancelToken, Receiver<VoiceEvent>)) {
        let (input, source) = pet_speech::input();
        let character = character.to_owned();
        let mut sink = sink;
        let (tx, rx) = mpsc::channel();
        let token = CancelToken::new();
        let cancel = token.clone();
        let svc = self.clone();
        std::thread::spawn(move || {
            let mut pose = |level, open, form| {
                if let Some(sink) = sink.as_mut() {
                    sink(open, form);
                } else {
                    // Standalone consumers of the service API have no host.
                    let _ = tx.send(VoiceEvent::Mouth { level, open, form });
                }
            };
            let result = runtime().and_then(|rt| {
                rt.block_on(async {
                    let cfg = svc.settings()?;
                    let task = pet_speech::play_voice(
                        &svc.inner.assets,
                        &cfg,
                        &character,
                        source,
                        playback_notifier(&tx),
                        &mut pose,
                    );
                    tokio::select! {biased;_=cancel.cancelled()=>Ok(()), result=task=>result}
                })
            });
            pose(0., 0., 0.);
            drop(sink);
            let _ = tx.send(if cancel.is_cancelled() {
                VoiceEvent::Cancelled
            } else if let Err(e) = result {
                VoiceEvent::Error(e)
            } else {
                VoiceEvent::Done
            });
        });
        (input, (token, rx))
    }

    /// A companion receives the original WAV file, never local speaker output.
    pub fn speech_remote(
        &self,
        character: &str,
        text: &str,
    ) -> (CancelToken, Receiver<Result<Vec<u8>>>) {
        self.speech_remote_with_emotion(character, text, "")
    }
    pub fn speech_remote_with_emotion(
        &self,
        character: &str,
        text: &str,
        emotion: &str,
    ) -> (CancelToken, Receiver<Result<Vec<u8>>>) {
        let (tx, rx) = mpsc::channel();
        let svc = self.clone();
        let character = character.to_owned();
        let text = text.to_owned();
        let emotion = emotion.to_owned();
        let token = CancelToken::new();
        let cancel = token.clone();
        std::thread::spawn(move || {
            let task = async {
                let mut cfg = svc.settings()?;
                if cfg["tts_preset"] == "irodori" && !emotion.is_empty() && emotion.len() <= 4096 {
                    cfg["emotion_text"] = serde_json::json!(emotion);
                }
                let task = async {
                    let wav =
                        pet_speech::synthesize_wav(&svc.inner.assets, &cfg, &character, &text)
                            .await?;
                    svc.settings()?;
                    Ok(wav)
                };
                tokio::select! {biased;_=cancel.cancelled()=>Err("已取消语音合成".to_owned()),result=task=>result}
            };
            let result = runtime().and_then(|rt| rt.block_on(task));
            let _ = tx.send(result);
        });
        (token, rx)
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn silent_playback_reports_each_drain_and_resume_once() {
        use pet_audio::{Playback, SampleFormat};
        let (tx, rx) = mpsc::channel();
        let set_playing = playback_notifier(&tx);
        let mut queue = Playback::default();
        set_playing(!queue.is_idle());
        assert!(rx.try_recv().is_err());
        for _ in 0..2 {
            let queued = queue
                .enqueue(&[0; 4], SampleFormat::Pcm16Le, 24000, 1, None)
                .unwrap();
            assert!(queued);
            set_playing(queued);
            assert_eq!(queue.tick().0, 0.);
            set_playing(!queue.is_idle());
            assert!(matches!(rx.try_recv(), Ok(VoiceEvent::Playing)));
            assert!(rx.try_recv().is_err());
            queue.render(&mut [0; 8], 1).unwrap();
            set_playing(!queue.is_idle());
            set_playing(false);
            assert!(matches!(rx.try_recv(), Ok(VoiceEvent::PlaybackIdle)));
            assert!(rx.try_recv().is_err());
        }
    }
}
