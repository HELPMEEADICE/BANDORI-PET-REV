use super::{pipe::Pipe, Args, Event};
use base64::{engine::general_purpose::STANDARD, Engine};
use pet_ipc::{Envelope, Queue};
use serde_json::{json, Value};
use std::fs::{File, OpenOptions};
use std::path::Path;
use std::time::{Duration, Instant};

type Result<T> = std::result::Result<T, String>;

pub struct Host {
    _instance: Option<File>,
    bus: Option<Bus>,
    pipe: Option<Pipe>,
    compact: bool,
    registration: String,
    interaction: Option<String>,
    last_heartbeat: Instant,
    parent: Option<std::sync::mpsc::Receiver<()>>,
}

struct Bus {
    inbound: Queue,
    reliable: Queue,
    control: Queue,
    broadcast: Queue,
    id: String,
}

impl Bus {
    fn open(args: &Args) -> Result<Option<Self>> {
        let [Some(inbound), Some(reliable), Some(broadcast), Some(control)] = &args.queues else {
            return Ok(None);
        };
        let attach = |path: &Path| Queue::attach(path, true).map_err(|e| e.to_string());
        Ok(Some(Self {
            inbound: attach(inbound)?,
            reliable: attach(reliable)?,
            control: attach(control)?,
            broadcast: attach(broadcast)?,
            id: format!(
                "{}-{}",
                if args.compact { "compact" } else { "chat" },
                std::process::id()
            ),
        }))
    }

    fn send(&mut self, line: &str) -> Result<()> {
        // Lip poses are transient. Never let an animation burst evict a
        // settings, interaction or shutdown receipt on the reliable ring.
        let reliable = !line.starts_with("LIP\t");
        let msg = Envelope {
            sender: self.id.clone(),
            line: line.into(),
            reliable,
            ..Default::default()
        };
        let queue = if reliable {
            &mut self.reliable
        } else {
            &mut self.inbound
        };
        queue
            .publish(&serde_json::to_string(&msg).map_err(|e| e.to_string())?)
            .map_err(|e| e.to_string())
    }

    fn read(&mut self, compact: bool, events: &mut Vec<Event>) -> Result<()> {
        let dropped = self.control.dropped_messages();
        let commands = self.control.read().map_err(|e| e.to_string())?;
        if dropped != self.control.dropped_messages() {
            events.push(Event::Settings);
        }
        let broadcast = self.broadcast.read().map_err(|e| e.to_string())?;
        for line in commands.into_iter().chain(broadcast) {
            let Ok(envelope) = serde_json::from_str::<Envelope>(&line) else {
                continue;
            };
            if envelope.exclude == self.id {
                continue;
            }
            let (cmd, data) = envelope
                .line
                .split_once('\t')
                .unwrap_or((&envelope.line, ""));
            match cmd {
                "SHUTDOWN" => {
                    events.clear();
                    events.push(Event::Shutdown);
                    break;
                }
                "FOCUS_CHAT" if !compact => events.push(Event::Focus(data.trim().into())),
                "SETTINGS"
                    if serde_json::from_str::<Value>(data)
                        .is_ok_and(|v| v.is_array() || v.is_object()) =>
                {
                    events.push(Event::Settings)
                }
                "POKE_USER" if !compact => {
                    if let Ok(obj) = serde_json::from_str(data) {
                        events.push(Event::Poke(obj));
                    }
                }
                "SCREEN_HISTORY" => {
                    if let Ok(obj) = serde_json::from_str(data) {
                        events.push(Event::History(obj));
                    }
                }
                _ => {}
            }
        }
        Ok(())
    }
}

fn acquire_lock(path: &Path) -> Result<Option<File>> {
    if let Some(dir) = path.parent() {
        std::fs::create_dir_all(dir).map_err(|e| e.to_string())?;
    }
    let mut options = OpenOptions::new();
    options.read(true).write(true).create(true).truncate(false);
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;
        // Qt's QLockFile checks this path before database imports. Disallow
        // delete sharing so its stale lock recovery cannot unlink a live lock.
        // Delete on handle close (including process crashes).
        const FILE_FLAG_DELETE_ON_CLOSE: u32 = 0x0400_0000;
        options
            .share_mode(0)
            .custom_flags(FILE_FLAG_DELETE_ON_CLOSE);
    }
    let lock = match options.open(path) {
        Ok(file) => file,
        #[cfg(windows)]
        Err(e) if e.raw_os_error() == Some(32) => return Ok(None),
        Err(e) => return Err(format!("cannot open chat lock {}: {e}", path.display())),
    };
    match fs2::FileExt::try_lock_exclusive(&lock) {
        Ok(()) => Ok(Some(lock)),
        Err(e) if e.raw_os_error() == fs2::lock_contended_error().raw_os_error() => Ok(None),
        Err(e) => Err(e.to_string()),
    }
}

fn watch_parent(pid: u32) -> Result<std::sync::mpsc::Receiver<()>> {
    let (tx, rx) = std::sync::mpsc::channel();
    #[cfg(windows)]
    let process = pet_process::windows::open(pid).map_err(|e| e.to_string())?;
    std::thread::spawn(move || {
        #[cfg(windows)]
        pet_process::windows::wait(&process);
        #[cfg(unix)]
        // SAFETY: signal 0 tests existence only; the argument parser requires a positive pid.
        while unsafe { libc::kill(pid as i32, 0) } == 0 {
            std::thread::sleep(Duration::from_secs(1));
        }
        let _ = tx.send(());
    });
    Ok(rx)
}

impl Host {
    /// None means the existing owner received the focus request.
    pub fn open(args: &Args) -> Result<Option<Self>> {
        let mut bus = Bus::open(args)?;
        let lock = if let Some(path) = &args.lock {
            if let Some(file) = acquire_lock(path)? {
                Some(file)
            } else {
                if args.compact {
                    return Err("another compact instance is already running".into());
                }
                if !args.headless {
                    let focus = if args.start_private_chat {
                        format!("FOCUS_CHAT\t{}", args.character)
                    } else {
                        "FOCUS_CHAT".to_owned()
                    };
                    bus.as_mut()
                        .ok_or("chat is already running; no focus channel")?
                        .send(&focus)?;
                }
                return Ok(None);
            }
        } else {
            None
        };
        let parent = args.parent_pid.map(watch_parent).transpose()?;
        let registration = format!(
            "REGISTER\t{}\t{}",
            if args.compact { "COMPACT" } else { "CHAT" },
            args.character
        );
        if let Some(b) = bus.as_mut() {
            b.send(&registration)?;
        }
        let pipe = args.stdio.then(Pipe::open);
        if let Some(p) = pipe.as_ref() {
            p.send(json!({"kind":"ready","compact":args.compact}))?;
        }
        Ok(Some(Self {
            _instance: lock,
            bus,
            pipe,
            compact: args.compact,
            registration,
            interaction: None,
            last_heartbeat: Instant::now(),
            parent,
        }))
    }

    pub fn poll(&mut self) -> Vec<Event> {
        if self
            .parent
            .as_ref()
            .is_some_and(|rx| !matches!(rx.try_recv(), Err(std::sync::mpsc::TryRecvError::Empty)))
        {
            return vec![Event::Shutdown];
        }
        let mut events = Vec::new();
        if let Some(bus) = &mut self.bus {
            if self.last_heartbeat.elapsed() >= Duration::from_secs(2) {
                if let Err(e) = bus.send(&self.registration) {
                    eprintln!("chat heartbeat: {e}");
                }
                if let Some(line) = &self.interaction {
                    let _ = bus.send(line);
                }
                self.last_heartbeat = Instant::now();
            }
            if let Err(e) = bus.read(self.compact, &mut events) {
                eprintln!("chat IPC read failed: {e}");
                return vec![Event::Shutdown];
            }
        }
        if let Some(p) = &mut self.pipe {
            p.poll(self.compact, &mut events);
        }
        if events.contains(&Event::Shutdown) {
            return vec![Event::Shutdown];
        }
        events
    }

    pub fn send(&mut self, line: &str) -> Result<()> {
        if line.starts_with("CHAT_INTERACTION\t") {
            if self.interaction.as_deref() == Some(line) {
                return Ok(());
            }
            self.interaction = Some(line.to_owned());
        }
        if let Some(bus) = self.bus.as_mut() {
            bus.send(line)?;
        }
        Ok(())
    }

    pub fn invoke_tool(
        &self,
        request: u64,
        id: &str,
        plugin_id: &str,
        user_key: &str,
        arguments: Value,
    ) -> Result<()> {
        if self.compact || self.pipe.is_none() || !arguments.is_object() {
            return Err("Managed plugin tools unavailable".into());
        }
        self.emit(
            json!({"kind":"tool_call","request":request,"id":id,"plugin_id":plugin_id,
            "user_key":user_key,"arguments":arguments}),
        )
    }
    fn emit(&self, value: Value) -> Result<()> {
        if let Some(pipe) = &self.pipe {
            pipe.send(value)?;
        }
        Ok(())
    }

    pub fn compact_reply(&self, character: &str, command: &str, data: Value) -> Result<()> {
        self.emit(json!({"kind":"compact","character":character,"command":command,"data":data}))
    }
    pub fn respond(&self, id: u64, result: Result<Value>) -> Result<()> {
        self.emit(match result {
            Ok(data) => json!({"kind":"response","id":id,"result":data}),
            Err(code) => json!({"kind":"response","id":id,"error":code}),
        })
    }
    pub fn plugin_action(&self, plugin_id: &str, id: &str, character: &str) -> Result<()> {
        self.emit(
            json!({"kind":"action","plugin_id":plugin_id,"component_id":id,"character":character}),
        )
    }
    pub fn before_message(&mut self, payload: Value) -> Result<Option<Value>> {
        match self.pipe.as_mut() {
            Some(p) => p.before(payload),
            None => Ok(Some(payload)),
        }
    }
    pub fn notify_plugin(&self, event: &str, payload: Value) -> Result<()> {
        self.emit(json!({"kind":"notify","event":event,"payload":payload}))
    }
    /// The parent binds this opaque identifier to one authenticated device.
    /// Never put speech bytes or device credentials on the shared queues.
    pub fn companion_audio(&self, stream: &str, character: &str, bytes: &[u8]) -> Result<()> {
        if bytes.is_empty() || bytes.len() > 16 * 1024 * 1024 {
            return self.emit(json!({"kind":"audio","stream":stream,"error":"TTS_UNAVAILABLE"}));
        }
        let chunks = bytes.chunks(256 * 1024);
        let count = chunks.len();
        for (part, data) in chunks.enumerate() {
            self.emit(json!({
                "kind":"audio", "stream":stream, "part":part, "last":part+1==count,
                "character":character, "bytes":STANDARD.encode(data)
            }))?;
        }
        Ok(())
    }
}

impl Drop for Host {
    fn drop(&mut self) {
        if let Some(bus) = &mut self.bus {
            let _ = bus.send("UNREGISTER\t");
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ownership_focus_and_control_roundtrip() {
        let tmp = tempfile::tempdir().unwrap();
        let mut args = Args {
            character: "test".to_string(),
            lock: Some(tmp.path().join("chat.lock")),
            start_private_chat: true,
            ..Default::default()
        };
        let mut queues = Vec::new();
        for (i, path) in args.queues.iter_mut().enumerate() {
            let name = tmp.path().join(format!("channel-{i}"));
            queues.push(Queue::create(&name, 8, 1024).unwrap());
            *path = Some(name);
        }
        let mut host = Host::open(&args).unwrap().unwrap();
        assert!(Host::open(&args).unwrap().is_none());
        let lines = queues[1].read().unwrap();
        let messages = lines
            .iter()
            .map(|s| serde_json::from_str::<Envelope>(s).unwrap().line)
            .collect::<Vec<_>>();
        assert_eq!(messages, ["REGISTER\tCHAT\ttest", "FOCUS_CHAT\ttest"]);
        host.send("LIP\ttest\t0.430\t0.200").unwrap();
        assert!(queues[1].read().unwrap().is_empty());
        let poses = queues[0].read().unwrap();
        let pose: Envelope = serde_json::from_str(&poses[0]).unwrap();
        assert!(!pose.reliable);
        assert_eq!(pose.line, "LIP\ttest\t0.430\t0.200");
        for line in [
            "FOCUS_CHAT\tnew",
            "SETTINGS\t[]",
            "SCREEN_HISTORY\t{}",
            "bad",
        ] {
            queues[3]
                .publish(&json!({"line":line}).to_string())
                .unwrap();
        }
        assert_eq!(
            host.poll(),
            [
                Event::Focus("new".into()),
                Event::Settings,
                Event::History(json!({}))
            ]
        );
        queues[3]
            .publish(&json!({"line":"SHUTDOWN"}).to_string())
            .unwrap();
        assert_eq!(host.poll(), [Event::Shutdown]);
        drop(host);
        assert!(Host::open(&args).unwrap().is_some());
    }
}
