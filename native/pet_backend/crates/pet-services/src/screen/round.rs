use super::{output, target, Code, Result};
use crate::{
    care,
    context::{number, text, Context},
    desktop,
    schedule::calendar::now,
    Event,
};
use pet_db::Database;
use pet_screen::{Backend, Frame, Scope};
use serde_json::{json, Value};
use std::sync::{Arc, OnceLock};
use tokio::{
    sync::{oneshot, watch},
    time::Instant,
};

/// Injectable boundaries allow exercising the full lifecycle without taking a
/// screenshot, reading foreground metadata, or contacting a hosted model.
#[derive(Clone, Copy)]
pub(super) struct Probe {
    pub safety: fn() -> Result<()>,
    pub state: fn() -> desktop::State,
    pub capture: fn(u32, &dyn Fn() -> Result<()>) -> Result<String>,
}
pub(super) const SYSTEM: Probe = Probe {
    safety: || desktop::safety().map(drop),
    state: desktop::state,
    capture,
};

/// Preserve Scope::Python (the old screen service's monitor selection).
/// The layout probe can block, so authorization is checked *again* immediately
/// before taking any pixels, and before doing any encoding work.
fn capture(width: u32, guard: &dyn Fn() -> Result<()>) -> Result<String> {
    let backend = Scope::Python;
    let before = backend
        .layout()
        .and_then(|layout| layout.map(pet_screen::Layout::checked).transpose())
        .map_err(|_| "capture_failed")?;
    guard()?;
    let pixels = backend
        .grab(before.as_ref())
        .map_err(|_| "capture_failed")?;
    guard()?;
    if backend
        .layout()
        .and_then(|layout| layout.map(pet_screen::Layout::checked).transpose())
        .map_err(|_| "capture_failed")?
        != before
    {
        return Err("capture_failed");
    }
    let encoded = Frame::from_rgb(before, pixels, width)
        .and_then(Frame::encode)
        .map_err(|_| "capture_failed")?;
    Ok(encoded.data_url())
}

pub(super) struct Round {
    pub ctx: Context,
    pub cfg: Arc<Value>,
    pub user: String,
    pub target: target::Target,
    pub request: u64,
    pub deadline: Instant,
    pub attempt: OnceLock<Instant>,
    pub permit: crate::Permit,
    manual: bool,
    probe: Probe,
}

impl Round {
    pub fn new(ctx: &Context, manual: bool, request: u64, deadline: Instant, probe: Probe) -> Self {
        let permit = ctx.routes.screen.issue();
        let cfg = ctx.cfg();
        let target = target::Target::select(&cfg, &ctx.facts.borrow());
        Self {
            ctx: ctx.clone(),
            permit,
            target,
            request,
            deadline,
            probe,
            user: pet_agent::user_key(&cfg),
            cfg,
            manual,
            attempt: OnceLock::new(),
        }
    }

    fn live(&self) -> Result<Arc<Value>> {
        if self.ctx.stopped() {
            return Err("cancelled");
        }
        if Instant::now() >= self.deadline {
            return Err("timeout");
        }
        let cfg = self.ctx.cfg();
        if cfg["screen_awareness_enabled"] != true {
            return Err("disabled");
        }
        if !self.permit.valid()
            || !target::same_route(&self.cfg, &cfg)
            || self.user != pet_agent::user_key(&cfg)
        {
            return Err("changed");
        }
        target::configured(&cfg)?;
        Ok(cfg)
    }

    pub fn active(&self) -> Result<()> {
        let cfg = self.live()?;
        self.target
            .check(&cfg, &self.ctx.facts.borrow(), self.ctx.voice.busy())
    }

    fn decision(&self) -> Result<String> {
        let cfg = self.live()?;
        let state = (self.probe.state)();
        let d = care::decision(
            &cfg["proactive_care_policy"],
            care::base(&cfg),
            state.category,
            now(),
            None,
            self.manual,
        );
        if d["allow"] != true {
            return Err(match text(&d["reason"]) {
                "cooldown" => "cooldown",
                "quiet_hours" => "quiet_hours",
                _ => "scene",
            });
        }
        self.active()?;
        Ok(text(&d["tone_hint"]).to_string())
    }

    fn conversation(&self, db: &Database) -> Result<Option<i64>> {
        if self.target.system {
            return Ok(None);
        }
        let latest = db
            .call(
                "get_last_conversation",
                &json!({"character":self.target.character,"user_key":self.user}),
            )
            .map_err(|_| "prepare_failed")?;
        if latest.is_null() {
            Ok(None)
        } else {
            latest["id"].as_i64().map(Some).ok_or("prepare_failed")
        }
    }

    /// Runs on a bounded blocking worker. The guarded HTTP socket can invoke
    /// the synchronous check before each partial write without blocking the
    /// shared service executor on SQLite or desktop probes.
    pub async fn run(
        &self,
        progress: &watch::Sender<Code>,
        recent: Vec<String>,
    ) -> Result<(Code, String)> {
        let instruction = self.decision()?;
        (self.probe.safety)()?;
        let db = self
            .ctx
            .store
            .database()
            .await
            .map_err(|_| "prepare_failed")?;
        let conversation = self.conversation(&db)?;
        let relationship = self
            .ctx
            .agent
            .memory_context(&db, &self.cfg, &self.target.character)
            .map_err(|_| "prepare_failed")?;
        let guard = || -> Result<()> {
            if progress.is_closed() {
                return Err("cancelled");
            }
            self.decision()?;
            if self.conversation(&db)? != conversation {
                return Err("changed");
            }
            (self.probe.safety)()?;
            self.active()?;
            if progress.is_closed() {
                return Err("cancelled");
            }
            Ok(())
        };
        guard()?;
        progress.send_replace("capture");
        let width = number(&self.cfg["screen_awareness_max_screenshot_width"], 1920)
            .clamp(640, 1920) as u32;
        let image = (self.probe.capture)(width, &guard)?;
        guard()?;
        let mut cfg = (*self.cfg).clone();
        cfg["screen_application_context"] = if cfg["screen_awareness_include_process_name"] == false
            && cfg["screen_awareness_include_window_title"] != true
        {
            json!({})
        } else {
            (self.probe.state)().permitted_metadata(&cfg)
        };
        cfg["screen_recent"] = json!(recent);
        let failure = OnceLock::new();
        let main_sent = OnceLock::new();
        let reply = self
            .ctx
            .agent
            .screen(
                &cfg,
                &self.target.character,
                &relationship,
                &instruction,
                &image,
                |stage| {
                    if let Err(code) = guard() {
                        let _ = failure.set(code);
                        return Err(code.to_owned());
                    }
                    let main =
                        stage == "main" || (stage == "dispatch" && *progress.borrow() == "main");
                    if main
                        && cfg["screen_awareness_model_mode"] == "aux"
                        && main_sent.get().is_none()
                        && self.deadline.saturating_duration_since(Instant::now())
                            < std::time::Duration::from_secs(5)
                    {
                        // Capture and preparation consumed the same wall budget
                        // as both models. Do not pay for a late second request.
                        let _ = failure.set("timeout");
                        return Err("timeout".to_owned());
                    }
                    if stage == "dispatch" {
                        if main {
                            let _ = main_sent.set(());
                        }
                        self.attempt.get_or_init(Instant::now);
                    } else {
                        progress.send_if_modified(|old| {
                            if *old == stage {
                                false
                            } else {
                                *old = stage;
                                true
                            }
                        });
                    }
                    Ok(())
                },
            )
            .await
            .map_err(|err| {
                failure
                    .get()
                    .copied()
                    .unwrap_or_else(|| match err.as_str() {
                        "timeout" => "timeout",
                        "vision_unavailable" => "vision_unavailable",
                        "aux_failed" => "aux_failed",
                        _ if *progress.borrow() == "aux" => "aux_failed",
                        _ => "main_failed",
                    })
            })?;
        drop(image);
        drop(cfg);
        let text = output::clean(&reply.text)?;
        if output::duplicate(&text, &recent) {
            return Err("duplicate");
        }
        guard()?;
        progress.send_replace("presenting");
        let code = if self.target.system {
            if !self
                .ctx
                .notify_if(
                    self.ctx.display_name(&self.target.character),
                    text.clone(),
                    Some(self.permit.clone()),
                )
                .await
            {
                return Err("notification_unavailable");
            }
            "notification_submitted"
        } else {
            let (reply, result) = oneshot::channel();
            let remaining = self.deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                return Err("timeout");
            }
            let expires = chrono::Utc::now().timestamp_millis() + remaining.as_millis() as i64;
            let context = json!({"character":self.target.character,"instance":self.target.instance,
                "user_key":self.user,"conv_id":conversation,"request":self.request,"expires_ms":expires});
            if !self.ctx.send(Event::PresentScreen {
                permit: self.permit.clone(),
                context,
                text: text.clone(),
                reply,
            }) {
                return Err("presentation_failed");
            }
            let result = result.await.map_err(|_| "presentation_failed")?;
            match target::result_code(&result) {
                c @ ("presented" | "history_failed") => c,
                error => return Err(error),
            }
        };
        // Compact owns the single atomic history append. It may just have
        // created a conversation, so do not compare the previous id again.
        self.live()?;
        Ok((code, text))
    }
}
