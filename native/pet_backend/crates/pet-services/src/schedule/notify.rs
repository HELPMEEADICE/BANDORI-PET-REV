use crate::context::{text, Context};
use futures_util::{stream::FuturesUnordered, StreamExt};
use serde_json::{json, Value};
use std::sync::Arc;
use tokio::{
    sync::mpsc,
    time::{timeout_at, Instant},
};

#[derive(Clone)]
pub(super) struct Permissions {
    pub profile: crate::Permit,
    model: crate::Permit,
    speech: crate::Permit,
}
impl Permissions {
    pub fn issue(routes: &crate::authority::Routes) -> Self {
        Self {
            profile: routes.profile.issue(),
            model: routes.reminder.issue(),
            speech: routes.speech.issue(),
        }
    }
}

pub(super) struct Reminder {
    pub permissions: Permissions,
    pub message: Value,
    pub cfg: Arc<Value>,
    pub deadline: Instant,
}

fn default_message(ctx: &Context, message: &Value, name: &str) -> String {
    let description = text(&message["description"]);
    let kind = text(&message["kind"]);
    let mut phase = String::new();
    let (template, purpose) = match kind {
        "alarm" => (
            ctx.tr("Reminder.fallback_alarm", "{name}：{purpose}，该准备啦。"),
            if description.is_empty() {
                ctx.tr("Reminder.fallback_alarm_default_purpose", "时间到了")
            } else {
                description.to_owned()
            },
        ),
        "pomodoro_break" | "pomodoro_focus" | "pomodoro_done" => {
            let (key, default, template) = match kind {
                "pomodoro_break" => {
                    phase = if message["phase"] == "long_break" {
                        ctx.tr("ReminderCore.phase_long_break", "长休息")
                    } else {
                        ctx.tr("ReminderCore.phase_short_break", "短休息")
                    };
                    (
                        "break",
                        "这轮专注",
                        "{name}：{purpose}结束了，进入{phase}。",
                    )
                }
                "pomodoro_focus" => ("focus", "下一轮", "{name}：休息结束，{purpose}开始专注吧。"),
                _ => ("done", "番茄钟", "{name}：{purpose}完成了，辛苦啦。"),
            };
            let purpose = if description.is_empty() {
                ctx.tr(&format!("Reminder.fallback_{key}_default_purpose"), default)
            } else {
                format!("“{description}”")
            };
            (
                ctx.tr(&format!("Reminder.fallback_{key}"), template),
                purpose,
            )
        }
        "proactive_companion" => {
            let key = text(&message["proactive_kind"]);
            let default = match key {
                "morning" => "{name}：早上好，今天也慢慢进入状态吧。要不要先想想最重要的一件事？",
                "water" => "{name}：先喝点水吧，别等口渴了才想起来。",
                "sedentary" => "{name}：坐了有一会儿了，起来伸展一下肩颈和手腕吧。",
                "evening_review" => "{name}：今天快收尾了，要不要简单复盘一下完成了什么？",
                "bedtime" => "{name}：时间不早了，差不多该把事情放一放准备休息啦。",
                _ => "{name}：来照顾一下现在的生活节奏吧。",
            };
            (
                ctx.tr(&format!("Reminder.fallback_proactive_{key}"), default),
                String::new(),
            )
        }
        _ => (
            ctx.tr("Reminder.fallback_default", "{name}：提醒时间到了。"),
            String::new(),
        ),
    };
    template
        .replace("{name}", name)
        .replace("{phase}", &phase)
        .replace("{purpose}", &purpose)
}

pub(crate) fn same_route(before: &Value, after: &Value) -> bool {
    [
        "llm_api_url",
        "llm_api_key",
        "llm_model_id",
        "llm_aux_api_url",
        "llm_aux_api_key",
        "llm_aux_model_id",
        "llm_aux_enable_thinking",
        "pov_mode",
        "pov_custom_prompt",
        "pov_role_character",
    ]
    .iter()
    .all(|&k| before[k] == after[k])
        && pet_agent::user_key(before) == pet_agent::user_key(after)
}

async fn generate(ctx: &Context, reminder: &Reminder, name: &str) -> Option<pet_agent::Reply> {
    let cfg = &reminder.cfg;
    if Instant::now() >= reminder.deadline
        || !reminder.permissions.model.valid()
        || !same_route(cfg, &ctx.cfg())
        || ["api_url", "api_key", "model_id"].iter().any(|key| {
            text(&cfg[format!("llm_aux_{key}")]).is_empty()
                && text(&cfg[format!("llm_{key}")]).is_empty()
        })
    {
        return None;
    }
    let character = text(&reminder.message["character"]);
    let relationship = if !character.is_empty() {
        let profile = cfg.clone();
        let role = character.to_owned();
        let agent = ctx.agent.clone();
        ctx.store
            .with_if(&reminder.permissions.model, move |db| {
                agent
                    .memory_context(db, &profile, &role)
                    .map_err(pet_db::Error::Invalid)
            })
            .await
            .unwrap_or_default()
    } else {
        String::new()
    };
    if ctx.stopped() || !reminder.permissions.model.valid() || !same_route(cfg, &ctx.cfg()) {
        return None;
    }
    let instruction = ctx.tr("Reminder.llm_instruction", "");
    ctx.agent
        .reminder(cfg, &reminder.message, name, &relationship, &instruction)
        .await
        .ok()
}

async fn deliver(ctx: &Context, reminder: Reminder) {
    let permit = &reminder.permissions;
    if !permit.profile.valid() {
        return;
    }
    let character = text(&reminder.message["character"]);
    let name = ctx.display_name(character);
    let mut settings = ctx.settings.clone();
    let reply = tokio::select! {
        biased;
        _=settings.wait_for(|v|!permit.model.valid() || !same_route(&reminder.cfg,v))=>None,
        result=timeout_at(reminder.deadline,generate(ctx,&reminder,&name))=>result.ok().flatten(),
    };
    if ctx.stopped()
        || !permit.profile.valid()
        || pet_agent::user_key(&ctx.cfg()) != pet_agent::user_key(&reminder.cfg)
    {
        return;
    }
    let (body, action) = match reply {
        Some(r) if permit.model.valid() && !r.text.is_empty() => (
            r.text,
            r.actions
                .into_iter()
                .next()
                .unwrap_or_else(|| "surprised".into()),
        ),
        _ => (
            default_message(ctx, &reminder.message, &name),
            "surprised".into(),
        ),
    };
    let submitted = if ctx.cfg()["reminder_display_mode"] == "system" {
        ctx.notify_if(name, body.clone(), Some(permit.profile.clone()))
            .await
    } else {
        let event = json!({
            "source":"reminder","state":"done","mode":"replace_raw","title":name,
            "text":body,"action":action,"ttl_ms":18000,"anchor_to_pet":true,"character":character
        });
        ctx.reliable("REMINDER_EVENT", &event, &permit.profile)
            .await
    };
    if !submitted {
        tracing::warn!("reminder delivery failed");
    }
    if permit.profile.valid()
        && permit.speech.valid()
        && pet_agent::user_key(&ctx.cfg()) == pet_agent::user_key(&reminder.cfg)
    {
        ctx.voice
            .speak(ctx, character, &body, &permit.profile, &permit.speech);
    }
}

pub(super) async fn run(ctx: &Context, mut queue: mpsc::Receiver<Reminder>) {
    let mut work = FuturesUnordered::new();
    loop {
        tokio::select! {
            job=queue.recv(),if work.len()<4=>match job {
                Some(reminder)=>work.push(deliver(ctx,reminder)),
                None=>return,
            },
            _=work.next(),if !work.is_empty()=>(),
        }
    }
}
