//! Opt-in descriptions of renderer-only snapshots. The renderer owns drawing,
//! the host owns configuration, and this service owns all temporary files.
mod capture;
#[cfg(test)]
mod tests;
use crate::context::{text, Context};
use chrono::{SecondsFormat, Utc};
use serde_json::{json, Value};
use std::{
    collections::{HashMap, HashSet},
    time::Duration,
};
use tokio::{
    sync::{mpsc, oneshot},
    task::{spawn_blocking, JoinSet},
    time::timeout,
};

pub(crate) enum Input {
    Snapshot {
        character: String,
        instance: String,
        path: String,
    },
    Description {
        instance: String,
        permit: crate::Permit,
        entry: Value,
    },
}
const ENABLED: &str = "llm_live2d_outfit_recognition_enabled";
const KEY: &str = "outfit_descriptions";
const ROUTE: &[&str] = &[
    ENABLED,
    "active_user_profile",
    "llm_api_url",
    "llm_api_key",
    "llm_model_id",
    "llm_enable_thinking",
    "llm_aux_vision_fallback_enabled",
    "llm_aux_api_url",
    "llm_aux_api_key",
    "llm_aux_model_id",
    "llm_aux_enable_thinking",
];

pub(super) fn same_route(a: &Value, b: &Value) -> bool {
    ROUTE.iter().all(|&k| a[k] == b[k]) && pet_agent::user_key(a) == pet_agent::user_key(b)
}

#[derive(Clone, PartialEq, Eq, Hash)]
struct Target {
    character: String,
    costume: String,
    instance: String,
    path: String,
}
impl Target {
    fn parse(row: &Value) -> Option<Self> {
        if row["mode"] == "pixel"
            || ["character", "costume", "instance", "path"]
                .iter()
                .any(|&k| {
                    text(&row[k]).is_empty() || text(&row[k]).contains(['\t', '\r', '\n', '\0'])
                })
        {
            return None;
        }
        Some(Self {
            character: text(&row["character"]).into(),
            costume: text(&row["costume"]).into(),
            instance: text(&row["instance"]).into(),
            path: text(&row["path"]).into(),
        })
    }
    fn present(&self, facts: &Value) -> bool {
        facts["outfit_targets"].as_array().is_some_and(|rows| {
            rows.iter().any(|v| {
                v["instance"] == self.instance
                    && v["character"] == self.character
                    && v["costume"] == self.costume
                    && v["path"] == self.path
                    && v["mode"] != "pixel"
            })
        })
    }
    fn key(&self) -> String {
        format!("{}\t{}", self.character, self.costume)
    }
}

fn normalize(entry: &Value) -> Option<Value> {
    let character = text(&entry["character"]);
    let costume = text(&entry["costume"]);
    let description = pet_agent::clean_description(text(&entry["description"]));
    if character.is_empty() || costume.is_empty() || description.is_empty() {
        return None;
    }
    let limit = |key: &str, n| text(&entry[key]).chars().take(n).collect::<String>();
    Some(
        json!({"character":character,"costume":costume,"description":description,
        "costume_name":limit("costume_name",200),"model_fingerprint":limit("model_fingerprint",160),
        "generated_by":limit("generated_by",20),"updated_at":limit("updated_at",40)}),
    )
}

fn descriptions(cfg: &Value) -> Value {
    let mut all = json!({});
    for (k, v) in cfg[KEY].as_object().into_iter().flatten() {
        if k.trim().is_empty() {
            continue;
        }
        if let Some(row) = normalize(v) {
            let key = format!("{}\t{}", text(&row["character"]), text(&row["costume"]));
            all[key] = row;
        }
    }
    all
}

struct Request {
    ctx: Context,
    target: Target,
    permit: crate::Permit,
}
impl Request {
    fn authorized(&self, cfg: &Value) -> bool {
        !self.ctx.stopped() && self.permit.valid() && cfg[ENABLED] == true
    }
    async fn revoked(&self) {
        let mut settings = self.ctx.settings.clone();
        let mut facts = self.ctx.facts.clone();
        tokio::select! {
            _=settings.wait_for(|c|!self.authorized(c))=>(),
            _=facts.wait_for(|f|!self.target.present(f))=>(),
        }
    }
    async fn save(&self, entry: Value, initial: &Value) {
        let Some(entry) = normalize(&entry) else {
            return;
        };
        let key = self.target.key();
        if !text(&entry["model_fingerprint"]).is_empty() {
            let model = self.target.path.clone();
            let current = spawn_blocking(move || capture::fingerprint(&model)).await;
            if !current.is_ok_and(|value| value == entry["model_fingerprint"]) {
                return;
            }
        }
        for _ in 0..3 {
            let cfg = self.ctx.cfg();
            if !self.authorized(&cfg) || !self.target.present(&self.ctx.facts.borrow()) {
                return;
            }
            let mut rows = descriptions(&cfg);
            if rows[&key] == entry || rows[&key] != *initial {
                return;
            }
            rows[&key] = entry.clone();
            if self
                .ctx
                .patch_if(&cfg, json!({(KEY):rows}), ROUTE, &self.permit)
                .await
            {
                return;
            }
            tokio::time::sleep(Duration::from_millis(80)).await;
        }
        tracing::warn!("could not persist outfit description");
    }

    async fn recognize(
        &self,
        slot: capture::Slot,
        reply: oneshot::Receiver<()>,
    ) -> Result<(), &'static str> {
        let cfg = self.ctx.cfg();
        let aux = cfg["llm_aux_vision_fallback_enabled"] == true
            && !text(&cfg["llm_aux_model_id"]).is_empty();
        if !aux && text(&cfg["llm_model_id"]).is_empty() {
            return Ok(());
        }
        let target = self.target.clone();
        let ctx = self.ctx.clone();
        let (fingerprint, prompt, name) = spawn_blocking(move || capture::metadata(&ctx, &target))
            .await
            .map_err(|_| "model metadata worker stopped")?;
        let cached = &descriptions(&cfg)[self.target.key()];
        if cached["model_fingerprint"] == fingerprint {
            return Ok(());
        }
        let file = spawn_blocking(move || slot.reserve())
            .await
            .map_err(|_| "outfit reservation stopped")?
            .map_err(|_| "could not reserve outfit capture")?;
        let msg = json!({"command":"snapshot","path":file.path(),"character":self.target.character,"instance":self.target.instance});
        if !self
            .ctx
            .reliable("NATIVE_CONTROL", &msg, &self.permit)
            .await
        {
            return Err("outfit capture queue unavailable");
        }
        timeout(Duration::from_secs(15), reply)
            .await
            .map_err(|_| "outfit capture timed out")?
            .map_err(|_| "outfit capture cancelled")?;
        let image = spawn_blocking(move || file.data_url())
            .await
            .map_err(|_| "outfit image worker stopped")?
            .map_err(|_| "invalid outfit capture")?;
        for auxiliary in [true, false] {
            if (auxiliary && !aux) || (!auxiliary && text(&cfg["llm_model_id"]).is_empty()) {
                continue;
            }
            if !self.authorized(&cfg) || !self.target.present(&self.ctx.facts.borrow()) {
                return Ok(());
            }
            let response =
                pet_agent::vision(&cfg, auxiliary, &[&image], &prompt, Duration::from_secs(60))
                    .await;
            let Ok(description) = response else {
                continue;
            };
            let description = pet_agent::clean_description(&description);
            if description.is_empty() {
                continue;
            }
            self.save(json!({"character":self.target.character,"costume":self.target.costume,"costume_name":name,
                "description":description,"model_fingerprint":fingerprint,"generated_by":if auxiliary{"aux"}else{"main"},
                "updated_at":Utc::now().to_rfc3339_opts(SecondsFormat::Secs,false)}),cached).await;
            return Ok(());
        }
        Err("outfit vision failed")
    }
}

struct Pending {
    target: Target,
    done: oneshot::Sender<()>,
}

pub(super) async fn supervise(ctx: Context, mut inbound: mpsc::Receiver<Input>) {
    let mut settings = ctx.settings.clone();
    let mut facts = ctx.facts.clone();
    let mut permit = ctx.routes.outfit.issue();
    let mut attempted = HashSet::new();
    let mut jobs = JoinSet::new();
    let mut pending = HashMap::<String, Pending>::new();
    loop {
        let enabled = settings.borrow_and_update()[ENABLED] == true;
        let roles = facts.borrow_and_update()["outfit_targets"].clone();
        if !permit.valid() || !enabled {
            attempted.clear();
            permit = ctx.routes.outfit.issue();
        }
        let targets: Vec<_> = roles
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(Target::parse)
            .collect();
        attempted.retain(|target| targets.contains(target));
        pending.retain(|_, job| !job.done.is_closed());
        if enabled {
            for target in &targets {
                if jobs.len() >= 2 {
                    break;
                }
                if !attempted.insert(target.clone()) {
                    continue;
                }
                let slot = capture::Slot::new(&ctx.data);
                let (done, reply) = oneshot::channel();
                pending.insert(
                    slot.path().to_string_lossy().into_owned(),
                    Pending {
                        target: target.clone(),
                        done,
                    },
                );
                let req = Request {
                    ctx: ctx.clone(),
                    target: target.clone(),
                    permit: permit.clone(),
                };
                jobs.spawn(async move{
                    tokio::select!{
                        biased;
                        _=req.revoked()=>(),
                        result=req.recognize(slot,reply)=>if let Err(reason)=result{tracing::warn!("{reason}");}
                    }
                });
            }
        }
        tokio::select! {
            result=settings.changed()=>if result.is_err(){return;},
            changed=async{facts.wait_for(|f|f["outfit_targets"]!=roles).await.is_ok()},if enabled=>if !changed{return;},
            Some(result)=jobs.join_next(),if !jobs.is_empty()=>if result.is_err(){tracing::error!("outfit worker failed");},
            message=inbound.recv()=>match message{
                None=>return,
                Some(Input::Snapshot{character,instance,path})=>{
                    if pending.get(&path).is_some_and(|p|p.target.instance==instance&&p.target.character==character) {
                        if let Some(job)=pending.remove(&path){let _=job.done.send(());}
                    }
                }
                Some(Input::Description{instance,entry,permit})=>{
                    if !enabled || !permit.valid() {continue;}
                    if let Some(target)=targets.iter().find(|t|t.instance==instance && t.character==entry["character"] && t.costume==entry["costume"]) {
                        let req=Request{ctx:ctx.clone(),target:target.clone(),permit};
                        let rows=descriptions(&ctx.cfg());
                        tokio::select!{biased;_=req.revoked()=>(),_=req.save(entry,&rows[target.key()])=>()}
                    }
                }
            }
        }
    }
}
