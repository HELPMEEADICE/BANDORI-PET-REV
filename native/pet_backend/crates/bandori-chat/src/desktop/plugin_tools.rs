//! Each desktop generation gets its own request channel. Dropping it on
//! cancellation prevents queued calls or late completions crossing sessions.
use super::*;
use std::{
    collections::HashMap,
    sync::{
        atomic::{AtomicU64, Ordering},
        Arc,
    },
};

type Completion = mpsc::Sender<Result<Value>>;
struct Call {
    id: String,
    plugin: String,
    arguments: Value,
    done: Completion,
    deadline: Instant,
}
pub(super) struct Requests {
    queue: Receiver<Call>,
    pending: HashMap<u64, (Instant, Completion)>,
}
impl Desktop {
    pub(super) fn desktop_service(&mut self) -> ChatService {
        self.calls = None;
        if self.plugin_tools.is_empty() {
            return self.view.svc.clone();
        }
        let (tx, queue) = mpsc::sync_channel(8);
        self.calls = Some(Requests {
            queue,
            pending: HashMap::new(),
        });
        let plugins = self
            .plugin_tools
            .iter()
            .filter_map(|p| {
                Some((
                    p["id"].as_str()?.to_owned(),
                    p["plugin_id"].as_str()?.to_owned(),
                ))
            })
            .collect::<HashMap<_, _>>();
        self.view.svc.with_plugin_tools(
            self.plugin_tools.clone(),
            Arc::new(move |id, args| {
                let plugin = plugins.get(id).ok_or("未找到托管工具")?.clone();
                let (done, rx) = mpsc::channel();
                let wait = Duration::from_secs(10);
                tx.try_send(Call {
                    id: id.into(),
                    plugin,
                    arguments: args,
                    done,
                    deadline: Instant::now() + wait,
                })
                .map_err(|_| "托管工具不可用")?;
                rx.recv_timeout(wait).map_err(|_| "托管工具已取消或超时")?
            }),
        )
    }
    pub(super) fn tool_result(&mut self, id: u64, result: Result<Value>) {
        if let Some((deadline, done)) = self.calls.as_mut().and_then(|c| c.pending.remove(&id)) {
            if deadline > Instant::now() {
                let _ = done.send(result);
            }
        }
    }
    pub(super) fn dispatch_tools(&mut self) {
        static SEQ: AtomicU64 = AtomicU64::new(1);
        let Some(calls) = &mut self.calls else { return };
        let now = Instant::now();
        calls.pending.retain(|_, (deadline, _)| *deadline > now);
        for call in calls.queue.try_iter() {
            if call.deadline <= now
                || !self
                    .plugin_tools
                    .iter()
                    .any(|p| p["id"] == call.id && p["plugin_id"] == call.plugin)
            {
                let _ = call.done.send(Err("托管工具已失效".into()));
                continue;
            }
            let request = SEQ.fetch_add(1, Ordering::Relaxed);
            match self.host.invoke_tool(
                request,
                &call.id,
                &call.plugin,
                self.view.svc.user_key(),
                call.arguments,
            ) {
                Ok(()) => {
                    calls.pending.insert(request, (call.deadline, call.done));
                }
                Err(e) => {
                    let _ = call.done.send(Err(e));
                }
            }
        }
    }
}
