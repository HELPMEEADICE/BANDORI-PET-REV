//! Binary companion audio is bound to the authenticated requesting session.
//! Neither child-supplied device IDs nor device-supplied stream IDs are used.
use super::{
    hub::{Hub, Push, Session},
    Result,
};
use base64::{engine::general_purpose::STANDARD, Engine};
use pet_audio::DecodedAudio;
use serde_json::{json, Value};
use std::{collections::HashMap, path::Path, sync::Arc, time::Duration};
use tokio::{
    sync::{mpsc, watch, OwnedSemaphorePermit},
    task::spawn_blocking,
    time::{timeout, Instant},
};
use uuid::Uuid;
const MAX_CHUNK: usize = 256 * 1024;
const MAX_AUDIO: usize = 16 * 1024 * 1024;
const ERROR: &str = "TTS_UNAVAILABLE";
const AGE: Duration = Duration::from_secs(120);
pub(super) type Decoder = fn(&Path, &[u8]) -> std::result::Result<DecodedAudio, String>;

pub(super) struct Decoded {
    pub stream: Uuid,
    pub permit: crate::Permit,
    pub sequence: u64,
    pub started: Value,
    pub pcm: Vec<u8>,
    _slot: OwnedSemaphorePermit,
}

struct Track {
    origin: Uuid,
    permit: crate::Permit,
    profile: String,
    stream: Uuid,
    sequence: u64,
    next: u64,
    data: Vec<u8>,
    created: Instant,
}

#[derive(Default)]
pub(super) struct Streams {
    /// A response and its first audio packet can be delivered in one host
    /// turn. Wait for acceptance if the frame gets polled before the reply.
    waiting: HashMap<Uuid, watch::Sender<bool>>,
    current: Option<Track>,
    // Keep the high-water mark after taking a completed frame out of the
    // queue, so an earlier acceptance or slow decoder cannot overtake it.
    latest: u64,
}

pub(super) struct Pending {
    hub: Arc<Hub>,
    track: Track,
}

impl Pending {
    pub fn new(session: &Session, sequence: u64) -> Result<Self> {
        let track = Track {
            origin: session.key,
            permit: session.hub.ctx.routes.speech.issue(),
            profile: session.client.profile.clone(),
            stream: Uuid::new_v4(),
            sequence,
            next: 0,
            data: Vec::new(),
            created: Instant::now(),
        };
        let hub = session.hub.clone();
        hub.audio
            .lock()
            .map_err(|_| ERROR)?
            .waiting
            .insert(track.stream, watch::channel(false).0);
        Ok(Self { hub, track })
    }
    pub fn token(&self) -> String {
        self.track.stream.simple().to_string()
    }
    pub fn accept(self) {
        if let Ok(mut audio) = self.hub.audio.lock() {
            if self.track.permit.valid() && audio.latest < self.track.sequence {
                audio.latest = self.track.sequence;
                audio.current = Some(Track {
                    origin: self.track.origin,
                    permit: self.track.permit.clone(),
                    profile: self.track.profile.clone(),
                    stream: self.track.stream,
                    sequence: self.track.sequence,
                    next: 0,
                    data: Vec::new(),
                    created: Instant::now(),
                });
                if let Some(signal) = audio.waiting.get(&self.track.stream) {
                    signal.send_replace(true);
                }
            }
        }
    }
}
impl Drop for Pending {
    fn drop(&mut self) {
        if let Ok(mut audio) = self.hub.audio.lock() {
            audio.waiting.remove(&self.track.stream);
        }
    }
}

impl Track {
    fn add(&mut self, frame: &Value) -> Result<bool> {
        if frame["part"].as_u64() != Some(self.next) {
            return Err(ERROR);
        }
        let encoded = frame["bytes"]
            .as_str()
            .filter(|s| s.len() <= 349_528)
            .ok_or(ERROR)?;
        let bytes = STANDARD.decode(encoded).map_err(|_| ERROR)?;
        if bytes.is_empty() || bytes.len() > MAX_CHUNK || self.data.len() + bytes.len() > MAX_AUDIO
        {
            return Err(ERROR);
        }
        self.data.extend_from_slice(&bytes);
        self.next += 1;
        if frame["last"] != true {
            return Ok(false);
        }
        if !self.data.starts_with(b"RIFF") || self.data.get(8..12) != Some(&b"WAVE"[..]) {
            return Err(ERROR);
        }
        Ok(true)
    }

    fn decode(
        self,
        root: &Path,
        character: &str,
        slot: OwnedSemaphorePermit,
        decoder: Decoder,
    ) -> Result<Decoded> {
        if !self.permit.valid() {
            return Err(ERROR);
        }
        let decoded = decoder(root, &self.data).map_err(|_| ERROR)?;
        if !self.permit.valid()
            || decoded.channels == 0
            || decoded.sample_rate == 0
            || decoded.samples.is_empty()
            || decoded.samples.len() > MAX_AUDIO
        {
            return Err(ERROR);
        }
        let started = json!({"streamId":self.stream.simple().to_string(),"sampleRate":decoded.sample_rate,
            "channels":decoded.channels,"encoding":"pcm_s16le","characterId":character,"text":""});
        // Mirror the old mobile protocol's truncation and full-scale convention.
        let mut pcm = Vec::with_capacity(decoded.samples.len() * 2);
        for sample in decoded.samples {
            pcm.extend_from_slice(&((sample.clamp(-1., 1.) * 32767.) as i16).to_le_bytes());
        }
        Ok(Decoded {
            stream: self.stream,
            permit: self.permit,
            sequence: self.sequence,
            started,
            pcm,
            _slot: slot,
        })
    }
}

impl Decoded {
    pub fn frames(&self) -> impl Iterator<Item = Vec<u8>> + '_ {
        self.pcm
            .chunks(32 * 1024)
            .enumerate()
            .map(|(index, chunk)| {
                let mut frame = Vec::with_capacity(26 + chunk.len());
                frame.extend_from_slice(b"BPAT\x01\x01");
                frame.extend_from_slice(self.stream.as_bytes());
                frame.extend_from_slice(&(index as u32).to_be_bytes());
                frame.extend_from_slice(chunk);
                frame
            })
    }
}

impl Hub {
    pub fn current_audio(&self, sequence: u64) -> bool {
        self.audio
            .lock()
            .is_ok_and(|audio| audio.latest == sequence)
    }

    pub fn cancel_audio(&self, origin: Uuid) {
        if let Ok(mut audio) = self.audio.lock() {
            if audio
                .current
                .as_ref()
                .is_some_and(|track| track.origin == origin)
            {
                audio.current = None;
            }
        }
    }
    fn tts_enabled(&self, profile: &str) -> bool {
        let cfg = self.ctx.cfg();
        self.active() && cfg["tts_enabled"] == true && pet_agent::user_key(&cfg) == profile
    }
    fn valid(&self, track: &Track) -> bool {
        track.permit.valid() && track.created.elapsed() < AGE && self.tts_enabled(&track.profile)
    }

    async fn frame(&self, msg: Value, decoder: Decoder) {
        let Some(stream) = msg["stream"].as_str().and_then(|s| Uuid::parse_str(s).ok()) else {
            return;
        };
        let wait = self
            .audio
            .lock()
            .ok()
            .and_then(|state| state.waiting.get(&stream).map(watch::Sender::subscribe));
        if let Some(mut wait) = wait {
            if !*wait.borrow_and_update()
                && !matches!(
                    timeout(Duration::from_millis(3500), wait.changed()).await,
                    Ok(Ok(()))
                )
            {
                return;
            }
        }
        let (origin, profile, sequence, permit, result) = {
            let Ok(mut guard) = self.audio.lock() else {
                return;
            };
            let Some(mut track) = guard.current.take() else {
                return;
            };
            if !self.valid(&track) {
                return;
            }
            if track.stream != stream {
                guard.current = Some(track);
                return;
            }
            let result = track.add(&msg);
            if result == Ok(false) {
                guard.current = Some(track);
                return;
            }
            (
                track.origin,
                track.profile.clone(),
                track.sequence,
                track.permit.clone(),
                result.map(|_| track),
            )
        };
        let spec = self.decoded.clone().try_acquire_owned().map_err(|_| ERROR);
        let decoded = match (result, spec) {
            (Ok(track), Ok(slot)) => {
                let root = self.ctx.assets.clone();
                let character = msg["character"].as_str().unwrap_or_default().to_owned();
                spawn_blocking(move || track.decode(&root, &character, slot, decoder))
                    .await
                    .unwrap_or(Err(ERROR))
            }
            _ => Err(ERROR),
        };
        if !permit.valid() || !self.tts_enabled(&profile) || !self.current_audio(sequence) {
            return;
        }
        match decoded {
            Ok(data) => self.send(origin, Push::Speech(data)),
            Err(_) => self.send(
                origin,
                Push::Update(
                    "tts.error",
                    Arc::new(json!({"message":ERROR,"sequence":sequence})),
                    permit,
                ),
            ),
        }
    }
    pub async fn audio_loop(&self, frames: &mut mpsc::Receiver<Value>, decoder: Decoder) {
        let mut settings = self.ctx.settings.clone();
        loop {
            let expiry = {
                let Ok(mut state) = self.audio.lock() else {
                    return;
                };
                if state
                    .current
                    .as_ref()
                    .is_some_and(|track| !self.valid(track))
                {
                    state.current = None;
                }
                state.current.as_ref().map(|track| track.created + AGE)
            };
            tokio::select! {
                result=settings.changed()=>if result.is_err(){return;},
                _=tokio::time::sleep_until(expiry.unwrap_or_else(Instant::now)), if expiry.is_some()=>(),
                msg=frames.recv()=>match msg{Some(frame)=>self.frame(frame,decoder).await,None=>return},
            }
        }
    }
}
