//! Reminders and screen remarks share a single playback slot. A new utterance
//! replaces the previous one after its final neutral mouth pose was emitted.
use crate::context::Context;
use pet_ipc::{lip::LipFrame, Queue};
use serde_json::{json, Value};
use std::{
    sync::{
        atomic::{AtomicBool, Ordering},
        Mutex,
    },
    time::Duration,
};
use tokio::{
    sync::{oneshot, Notify},
    time::timeout,
};

const ROUTE: &[&str] = &[
    "tts_enabled",
    "tts_preset",
    "tts_api_url",
    "tts_language",
    "tts_reference_character",
    "tts_streaming",
    "tts_temperature",
    "tts_translate_to_selected_language",
    "tts_use_reference_text",
    "tts_speed_rate",
    "llm_api_url",
    "llm_api_key",
    "llm_model_id",
    "llm_aux_api_url",
    "llm_aux_api_key",
    "llm_aux_model_id",
    "llm_aux_enable_thinking",
];

struct Utterance {
    character: String,
    permit: crate::Permit,
    profile: String,
    body: String,
    config: Value,
}

#[derive(Default)]
pub(crate) struct Voice {
    latest: Mutex<Option<Utterance>>,
    changed: Notify,
    playing: AtomicBool,
}

fn body(name: &str, raw: &str) -> String {
    let clean = pet_agent::text::strip_actions(raw);
    for prefix in [
        format!("【{name}】"),
        format!("{name}："),
        format!("{name}:"),
    ] {
        if let Some(content) = clean.strip_prefix(&prefix) {
            return content.trim().to_owned();
        }
    }
    clean
}

impl Voice {
    async fn wait_pending(&self) {
        loop {
            if self.latest.lock().is_ok_and(|v| v.is_some()) {
                return;
            }
            self.changed.notified().await;
        }
    }
    pub fn busy(&self) -> bool {
        self.playing.load(Ordering::Acquire)
            || self.latest.lock().map(|v| v.is_some()).unwrap_or(true)
    }
    pub fn speak(&self, ctx: &Context, character: &str, raw: &str) {
        let (cfg, permit) = {
            let cfg = ctx.settings.borrow();
            (cfg.clone(), ctx.routes.speech.issue())
        };
        if cfg["tts_enabled"] != true || ctx.stopped() || character.contains(['\t', '\r', '\n']) {
            return;
        }
        let body = body(&ctx.display_name(character), raw);
        if body.is_empty() {
            return;
        }
        let mut config = json!({});
        for &k in ROUTE {
            config[k] = cfg[k].clone();
        }
        let next = Utterance {
            character: character.into(),
            permit,
            profile: pet_agent::user_key(&cfg),
            body,
            config,
        };
        if let Ok(mut slot) = self.latest.lock() {
            *slot = Some(next);
            self.changed.notify_one();
        } else {
            tracing::error!("speech queue unavailable");
        }
    }
}

pub(crate) fn same_route(snapshot: &Value, cfg: &Value) -> bool {
    ROUTE.iter().all(|&k| cfg[k] == snapshot[k])
}

impl Utterance {
    fn authorized(&self, cfg: &Value) -> bool {
        self.permit.valid()
            && pet_agent::user_key(cfg) == self.profile
            && same_route(&self.config, cfg)
    }
}

fn lip(ctx: &Context, character: &str) -> impl FnMut(f32, f32) + Send + 'static {
    let mut queue = if !character.is_empty() {
        ctx.lip_queue
            .get()
            .and_then(|path| match Queue::attach(path, true) {
                Ok(q) => Some(q),
                Err(_) => {
                    tracing::warn!("voice lip queue unavailable");
                    None
                }
            })
    } else {
        None
    };
    let mut frame = LipFrame::new(format!("oneshot-{}", std::process::id()), character);
    move |open, form| {
        if queue
            .as_mut()
            .is_some_and(|q| frame.publish(q, open, form).is_err())
        {
            queue = None;
            tracing::warn!("voice lip queue disconnected");
        }
    }
}

pub(crate) async fn run(ctx: Context, mut stop: oneshot::Receiver<()>) {
    loop {
        let next = ctx.voice.latest.lock().ok().and_then(|mut v| v.take());
        let Some(mut next) = next else {
            tokio::select! {
                biased;
                _=&mut stop=>return,
                _=ctx.voice.wait_pending()=>continue,
            }
        };
        if ctx.stopped() {
            return;
        }
        if !next.authorized(&ctx.cfg()) {
            continue;
        }
        let pose = lip(&ctx, &next.character);
        let Ok(mut job) = pet_speech::speak(
            (*ctx.assets).clone(),
            next.config.clone(),
            std::mem::take(&mut next.character),
            std::mem::take(&mut next.body),
            pose,
        ) else {
            tracing::warn!("could not start speech");
            continue;
        };
        ctx.voice.playing.store(true, Ordering::Release);
        let mut settings = ctx.settings.clone();
        let revoke = settings.wait_for(|cfg| !next.authorized(cfg));
        let mut quit = false;
        let completed = tokio::select! {
            biased;
            _=&mut stop=>{quit=true;false},
            _=revoke=>false,
            _=ctx.voice.wait_pending()=>false,
            result=job.wait()=>{
                if result.is_err(){tracing::warn!("speech unavailable");}
                true
            }
        };
        if !completed {
            job.cancel();
            if timeout(Duration::from_millis(750), job.wait())
                .await
                .is_err()
            {
                tracing::warn!("speech shutdown deadline elapsed");
            }
        }
        ctx.voice.playing.store(false, Ordering::Release);
        if quit {
            return;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn queued_and_active_speech_are_both_revoked_before_new_generation() {
        use crate::test_support::{Host, Model};
        let model = Model::bind().await;
        // Irodori sends the text in the first POST. The default model
        // legitimately issues a body-less LoRA discovery request first.
        let cfg = json!({"tts_enabled":true, "tts_api_url":model.url(),
            "tts_preset":"irodori","tts_streaming":false,"tts_translate_to_selected_language":false});
        let host = Host::new(cfg.clone(), Value::Null);
        let toggle = || {
            let mut off = cfg.clone();
            off["tts_enabled"] = json!(false);
            host.ctx.routes.reload(&host.settings, off);
            host.ctx.routes.reload(&host.settings, cfg.clone());
        };
        host.ctx.voice.speak(&host.ctx, "甲", "stale");
        toggle();
        let (stop, closing) = oneshot::channel();
        let task = tokio::spawn(run(host.ctx.clone(), closing));
        assert!(timeout(Duration::from_millis(70), model.0.accept())
            .await
            .is_err());
        assert!(!host.ctx.voice.busy());
        host.ctx.voice.speak(&host.ctx, "甲", "current");
        let active = model.request().await;
        assert_eq!(
            serde_json::from_str::<Value>(&active.data).unwrap()["text"],
            "current"
        );
        let mut cosmetic = cfg.clone();
        cosmetic["dark_theme"] = json!(true);
        host.ctx.routes.reload(&host.settings, cosmetic);
        tokio::task::yield_now().await;
        assert!(host.ctx.voice.busy());
        toggle();
        active.disconnected().await;
        stop.send(()).unwrap();
        timeout(Duration::from_secs(2), task)
            .await
            .unwrap()
            .unwrap();
        assert!(!host.ctx.voice.busy());
    }

    #[tokio::test]
    async fn replacement_and_close_cancel_network_before_final_neutral_lip_pose() {
        use crate::test_support::{Host, Model};
        let model = Model::bind().await;
        let host = Host::new(
            json!({"tts_enabled":true,"tts_api_url":model.url()}),
            Value::Null,
        );
        let path = host.ctx.data.join("mouth");
        let mut queue = Queue::create(&path, 16, 1024).unwrap();
        host.ctx.lip_queue.set(path).unwrap();
        let (stop, closing) = oneshot::channel();
        let task = tokio::spawn(run(host.ctx.clone(), closing));
        host.ctx.voice.speak(&host.ctx, "甲", "first");
        let first = model.request().await;
        host.ctx.voice.speak(&host.ctx, "乙", "second");
        first.disconnected().await;
        let second = model.request().await;
        stop.send(()).unwrap();
        timeout(Duration::from_secs(2), task)
            .await
            .unwrap()
            .unwrap();
        second.disconnected().await;
        assert!(!host.ctx.voice.busy());
        let frames = queue.read().unwrap();
        assert_eq!(frames.len(), 2);
        for (raw, target) in frames.iter().zip(["甲", "乙"]) {
            let msg: pet_ipc::Envelope = serde_json::from_str(raw).unwrap();
            assert_eq!(msg.line, format!("LIP\t{target}\t0.000\t0.000"));
            assert!(!msg.reliable);
        }
    }
    #[test]
    fn only_remove_known_display_name_prefixes() {
        assert_eq!(body("A", "【A】  喝水 [smile]"), "喝水");
        assert_eq!(body("A", "B：你好"), "B：你好");
        assert_eq!(body("A", "A: test"), "test");
    }
}
