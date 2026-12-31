//! Single-owner screen awareness. Captures are never queued behind another
//! round. A probe that outlives cancellation keeps the sole worker permit
//! until it returns, but loses all network and presentation authority.
mod output;
mod round;
mod target;
#[cfg(test)]
mod tests;
mod wake;

use crate::{
    care,
    context::Context,
    schedule::calendar::{now, stamp, Clock},
    Event,
};
use chrono::TimeDelta;
use round::{Probe, Round};
use serde_json::{json, Value};
use std::{sync::Arc, time::Duration};
use tokio::{
    runtime::Handle,
    sync::{mpsc, watch, Semaphore},
    task::spawn_blocking,
    time::{sleep, sleep_until, Instant},
};

pub(crate) use target::same_route;
type Code = &'static str;
type Result<T> = std::result::Result<T, Code>;
pub(crate) struct Request {
    operation: String,
    permit: crate::Permit,
    speech: crate::Permit,
}

impl Request {
    pub fn new(operation: String, routes: &crate::authority::Routes) -> Self {
        Self {
            operation,
            permit: routes.screen.issue(),
            speech: routes.speech.issue(),
        }
    }
}

struct Status {
    operation: String,
    epoch: i64,
    request: u64,
    revision: u64,
    code: Code,
    last: Option<(u64, Code, Option<Clock>)>,
    next: Option<Clock>,
}

impl Status {
    fn publish(&mut self, ctx: &Context, code: Code) {
        self.code = code;
        let key = (self.request, code, self.next);
        if self.last == Some(key) {
            return;
        }
        self.revision += 1;
        if ctx.send(Event::ScreenStatus(json!({
            "epoch":self.epoch,"revision":self.revision,"request":self.request,
            "operation":self.operation,"code":code,"next_at":self.next.map(stamp).unwrap_or_default()
        }))) {
            self.last = Some(key);
        }
    }
}

#[derive(Default)]
struct Schedule {
    enabled: Option<Clock>,
    paid: Option<Instant>,
    retry: Option<Clock>,
    recovery: Option<Instant>,
}

impl Schedule {
    fn recover(&mut self) {
        // A model switch or another wall-clock jump must not erase the
        // post-resume delay. Manual tests still require a fresh user click.
        self.recovery = Some(Instant::now() + Duration::from_secs(60));
    }

    fn next(&mut self, cfg: &Value, wall: Clock, probe: Probe) -> Option<Clock> {
        if cfg["screen_awareness_enabled"] != true {
            self.enabled = None;
            self.retry = None;
            return None;
        }
        let start = *self.enabled.get_or_insert(wall);
        // A clock adjustment or toggling the feature must not buy another
        // automatic dispatch. Only monotonic elapsed time pays down the delay.
        let anchor = self.paid.map_or(start, |t| {
            wall - TimeDelta::seconds(t.elapsed().as_secs() as i64)
        });
        let mut ready = care::screen_ready(cfg, (probe.state)().category, wall, anchor);
        if let Some(until) = self.recovery {
            let wait = until.saturating_duration_since(Instant::now());
            if wait.is_zero() {
                self.recovery = None;
            } else {
                let seconds = wait.as_nanos().div_ceil(1_000_000_000) as i64;
                ready = ready.max(wall + TimeDelta::seconds(seconds));
            }
        }
        Some(self.retry.map_or(ready, |r| r.max(ready)))
    }

    fn wait(&self, next: Clock, wall: Clock, base: u16) -> Duration {
        let minimum = Duration::from_secs(u64::from(base) * 60);
        let eligible = self.paid.map_or_else(
            || {
                self.enabled
                    .is_some_and(|enabled| wall >= enabled + TimeDelta::minutes(i64::from(base)))
            },
            |paid| paid.elapsed() >= minimum,
        );
        let cap = if eligible
            && self.recovery.is_none()
            && self.retry.is_none_or(|retry| retry <= wall)
        {
            2
        } else {
            30
        };
        Duration::from_secs((next - wall).num_seconds().clamp(1, cap) as u64)
    }
}

struct Supervisor {
    ctx: Context,
    tests: mpsc::Receiver<Request>,
    resume: watch::Receiver<u64>,
    worker: Arc<Semaphore>,
    recent: output::Recent,
    schedule: Schedule,
    status: Status,
    probe: Probe,
}

impl Supervisor {
    async fn run(&mut self) {
        enum Activity {
            Config,
            Deadline,
            Test(Request),
        }
        let mut settings = self.ctx.settings.clone();
        loop {
            let (cfg, scheduled) = {
                let cfg = settings.borrow_and_update();
                (cfg.clone(), Request::new(String::new(), &self.ctx.routes))
            };
            let observed = (cfg["screen_awareness_enabled"] == true).then(self.probe.clock);
            let wall = now();
            let first = self.schedule.enabled.is_none();
            let next = self.schedule.next(&cfg, wall, self.probe);
            self.status.next = next;
            let status = if next.is_none() {
                "disabled"
            } else if first {
                "waiting"
            } else {
                self.status.code
            };
            self.status.publish(&self.ctx, status);
            let delay = next.map(|due| self.schedule.wait(due, wall, care::base(&cfg)));
            let activity = tokio::select! {
                biased;
                result=self.resume.changed()=>{
                    if result.is_err(){return;}
                    self.schedule.recover();
                    continue
                }
                result=settings.changed()=>{
                    if result.is_err(){return;}
                    if !same_route(&cfg,&settings.borrow()) {self.schedule.retry=None;}
                    Activity::Config
                }
                item=self.tests.recv()=>match item {Some(op)=>Activity::Test(op),None=>return},
                _=sleep(delay.unwrap_or_default()),if delay.is_some()=>Activity::Deadline,
            };
            if observed.is_some_and(|sample| sample.interrupted((self.probe.clock)(), delay)) {
                self.ctx.routes.resume();
                self.schedule.recover();
            }
            let operation = match activity {
                Activity::Config => continue,
                Activity::Deadline => {
                    if next.is_none_or(|n| n > now()) {
                        continue;
                    }
                    None
                }
                Activity::Test(op) => Some(op),
            };
            let manual = operation.is_some();
            if !manual {
                let wall = now();
                if self
                    .schedule
                    .next(&self.ctx.cfg(), wall, self.probe)
                    .is_none_or(|t| t > wall)
                {
                    continue;
                }
            }
            let Request {
                operation,
                permit,
                speech,
            } = operation.unwrap_or(scheduled);
            self.status.operation = operation;
            self.status.request += 1;
            if !permit.valid() {
                self.status.publish(
                    &self.ctx,
                    if self.ctx.cfg()["screen_awareness_enabled"] == true {
                        "changed"
                    } else {
                        "disabled"
                    },
                );
                continue;
            }
            self.status.publish(&self.ctx, "checking");
            let deadline = Instant::now() + Duration::from_secs(50);
            let mut round =
                Round::new(&self.ctx, manual, self.status.request, deadline, self.probe);
            // The authorization belongs to the click (or automatic deadline),
            // not the possibly newer configuration visible to this worker.
            round.permit = permit;
            if let Some(observed) = observed {
                round.started = observed;
            }
            let round = Arc::new(round);
            let mut outcome = self.execute(round.clone()).await;
            if round.interrupted() {
                self.ctx.routes.resume();
                outcome = Err("cancelled");
            }
            if let Some(&time) = round.attempt.get() {
                self.schedule.paid = Some(time);
            }
            let (code, skip) = match outcome {
                Ok(_) if !round.permit.valid() => ("changed", "changed"),
                Ok((code, message)) => {
                    self.recent
                        .accept(&round.user, &round.target.character, message.clone());
                    self.ctx.voice.speak(
                        &self.ctx,
                        &round.target.character,
                        &message,
                        &round.permit,
                        &speech,
                    );
                    (code, "")
                }
                Err(code) => (code, code),
            };
            let wall = now();
            self.schedule.retry = match code {
                "cancelled" => {
                    self.schedule.recover();
                    None
                }
                "cooldown" | "quiet_hours" | "disabled" => None,
                _ if skip.is_empty() => None,
                _ => Some(wall + TimeDelta::minutes(2)),
            };
            if !self.ctx.stopped() && code != "disabled" && round.permit.valid() {
                self.record(&round.user, wall, skip, &round.permit).await;
            }
            self.status.next = self.schedule.next(&self.ctx.cfg(), now(), self.probe);
            self.status.publish(
                &self.ctx,
                if self.status.next.is_none() {
                    "disabled"
                } else {
                    code
                },
            );
        }
    }

    async fn execute(&mut self, round: Arc<Round>) -> Result<(Code, String)> {
        round.active()?;
        let permit = self
            .worker
            .clone()
            .try_acquire_owned()
            .map_err(|_| "busy")?;
        let recent = self.recent.list(&round.user, &round.target.character);
        let (stage, mut progress) = watch::channel("checking");
        let job = round.clone();
        let mut worker = spawn_blocking(move || {
            let _permit = permit;
            Handle::current().block_on(async {
                tokio::select! {
                    biased;
                    _=stage.closed()=>Err("cancelled"),
                    result=job.run(&stage,recent)=>result,
                }
            })
        });
        let mut settings = self.ctx.settings.clone();
        let mut facts = self.ctx.facts.clone();
        let mut reporting = true;
        loop {
            tokio::select! {
                biased;
                _=self.resume.changed()=>return Err("cancelled"),
                _=sleep_until(round.deadline)=>return Err("timeout"),
                result=&mut worker=>return result.map_err(|_|"prepare_failed")?,
                r=settings.changed()=>{if r.is_err(){return Err("cancelled");}round.active()?;}
                r=facts.changed()=>{if r.is_err(){return Err("cancelled");}round.active()?;}
                r=progress.changed(),if reporting=>{
                    reporting=r.is_ok();
                    if reporting {self.status.publish(&self.ctx,*progress.borrow_and_update());}
                }
                item=self.tests.recv()=>{
                    let Some(Request {operation: op, permit, ..}) = item else {return Err("cancelled");};
                    if !permit.valid() || !round.permit.valid() {
                        self.status.operation = op;
                        self.status.last = None;
                        return Err("changed");
                    }
                    // Coalesce a second click, including ownership of its
                    // status. No second capture or network call is issued.
                    self.status.operation = op;
                    self.status.last = None;
                    self.status.publish(&self.ctx,"processing");
                }
            }
        }
    }

    async fn record(&self, user: &str, wall: Clock, skip: Code, permit: &crate::Permit) {
        for _ in 0..2 {
            let cfg = self.ctx.cfg();
            if !permit.valid()
                || cfg["screen_awareness_enabled"] != true
                || pet_agent::user_key(&cfg) != user
            {
                return;
            }
            let mut policy = cfg["proactive_care_policy"].clone();
            care::mark(&mut policy, wall, true, skip);
            if cfg["proactive_care_policy"] == policy
                || self
                    .ctx
                    .patch(&cfg, json!({"proactive_care_policy":policy}), permit)
                    .await
            {
                return;
            }
            if self.ctx.cfg()["proactive_care_policy"] == cfg["proactive_care_policy"] {
                break;
            }
        }
        if permit.valid() {
            tracing::warn!("screen care status was not persisted");
        }
    }
}

pub(super) async fn supervise(
    ctx: Context,
    tests: mpsc::Receiver<Request>,
    resume: watch::Receiver<u64>,
) {
    create(ctx, tests, resume, round::SYSTEM).run().await;
}

fn create(
    ctx: Context,
    tests: mpsc::Receiver<Request>,
    resume: watch::Receiver<u64>,
    probe: Probe,
) -> Supervisor {
    Supervisor {
        ctx,
        tests,
        resume,
        probe,
        worker: Arc::new(Semaphore::new(1)),
        recent: output::Recent::default(),
        schedule: Schedule::default(),
        status: Status {
            operation: String::new(),
            epoch: chrono::Utc::now().timestamp_nanos_opt().unwrap_or(1),
            request: 0,
            revision: 0,
            code: "waiting",
            next: None,
            last: None,
        },
    }
}
