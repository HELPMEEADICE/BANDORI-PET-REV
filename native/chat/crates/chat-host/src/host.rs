use super::{
    lip::{LipLane, LipStream},
    pipe::Pipe,
    Args, Event,
};
use base64::{engine::general_purpose::STANDARD, Engine};
use pet_ipc::{Envelope, Queue};
use serde_json::{json, Value};
use std::fs::{File, OpenOptions};
use std::path::Path;
use std::sync::{Arc, Mutex};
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
    inbound: Arc<Mutex<LipLane>>,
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
        let id = format!(
            "{}-{}",
            if args.compact { "compact" } else { "chat" },
            std::process::id()
        );
        Ok(Some(Self {
            inbound: LipLane::new(attach(inbound)?, id.clone()),
            reliable: attach(reliable)?,
            control: attach(control)?,
            broadcast: attach(broadcast)?,
            id,
        }))
    }

    fn send(&mut self, line: &str) -> Result<()> {
        // Lip poses are transient. Never let an animation burst evict a
        // settings, interaction or shutdown receipt on the reliable ring.
        if line.starts_with("LIP\t") {
            self.inbound.lock().map_err(|e| e.to_string())?.send(line)
        } else {
            self.reliable
                .publish(&pet_ipc::message::encode(&self.id, line, "", "", true))
        }
        .map_err(|e| e.to_string())
    }

    fn read(&mut self, compact: bool, events: &mut Vec<Event>) -> Result<()> {
        let dropped = self.control.dropped_messages();
        let commands = self.control.read().map_err(|e| e.to_string())?;
        if dropped != self.control.dropped_messages() {
            events.push(Event::Settings);
        }
        // All chat commands are on the control lane. In particular the desktop
        // should never lock or decode the ring carrying every pet's mouth poses.
        for line in commands {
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

    fn read_positions(&mut self, events: &mut Vec<Event>) -> Result<()> {
        for raw in self.broadcast.read().map_err(|e| e.to_string())? {
            let Ok(message) = serde_json::from_str::<Envelope>(&raw) else {
                continue;
            };
            if message.exclude == self.id {
                continue;
            }
            if let Some(data) = message.line.strip_prefix("PEER_POS\t") {
                if let Ok(value) = serde_json::from_str(data) {
                    events.push(Event::PeerPosition(value));
                }
            }
        }
        Ok(())
    }
}

// A probe briefly acquires the same exclusive lock as an owner. Serialize
// that interval with real startup so neither another probe nor a new chat
// can mistake it for a running process. One stable file per runtime directory,
// independent of session ids; unlinking it would split concurrent waiters.
fn startup_guard(path: &Path) -> Result<File> {
    let dir = path.parent().ok_or("invalid chat lock path")?;
    std::fs::create_dir_all(dir).map_err(|e| e.to_string())?;
    let gate = dir.join(".chat-startup");
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(&gate)
        .map_err(|e| format!("cannot open chat startup guard {}: {e}", gate.display()))?;
    fs2::FileExt::lock_exclusive(&file).map_err(|e| e.to_string())?;
    Ok(file)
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

fn publish_focus(control: &mut Queue, character: &str) -> Result<()> {
    let line = match character.trim() {
        "" => "FOCUS_CHAT".to_owned(),
        name => format!("FOCUS_CHAT\t{name}"),
    };
    let sender = format!("chat-focus-{}", std::process::id());
    control
        .publish(&pet_ipc::message::encode(&sender, &line, "", "", true))
        .map_err(|e| format!("cannot publish chat focus: {e}"))
}

/// Publish directly to the running desktop chat's control queue. False means
/// the caller should launch chat. True means enqueued, not a UI acknowledgement.
/// This may wait on file locks and must run off the menu's UI thread.
pub fn focus_existing(lock: &Path, control: &Path, character: &str) -> Result<bool> {
    {
        let _guard = startup_guard(lock)?;
        // Avoid creating a stale lock file when there has never been an owner.
        // On Windows a live owner's deny-sharing handle may block metadata too.
        if matches!(lock.try_exists(), Ok(false)) || acquire_lock(lock)?.is_some() {
            return Ok(false);
        }
    }
    let mut queue = Queue::attach(control, true).map_err(|e| {
        format!(
            "cannot attach chat control queue {}: {e}",
            control.display()
        )
    })?;
    publish_focus(&mut queue, character)?;
    Ok(true)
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
    /// None means another instance owns this chat session.
    pub fn open(args: &Args) -> Result<Option<Self>> {
        // Establish our control cursor before claiming ownership. From the
        // instant the lock becomes busy, even a concurrent focus is readable.
        let mut bus = Bus::open(args)?;
        let lock = if let Some(path) = &args.lock {
            let instance = {
                let _guard = (!args.compact).then(|| startup_guard(path)).transpose()?;
                acquire_lock(path)?
            };
            if let Some(file) = instance {
                Some(file)
            } else {
                if args.compact {
                    return Err("another compact instance is already running".into());
                }
                if !args.headless {
                    let bus = bus
                        .as_mut()
                        .ok_or("chat is already running; no focus channel")?;
                    publish_focus(
                        &mut bus.control,
                        if args.start_private_chat {
                            &args.character
                        } else {
                            ""
                        },
                    )?;
                }
                if args.stdio {
                    Pipe::delegated(std::io::stdout().lock())?;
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
            p.send(json!({"kind":"ready","compact":args.compact,"focus_ack":!args.compact}))?;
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

    /// Taken once by the process owner. Wait only after dropping the event
    /// loop's timer (and its sole Host), never inside a window callback.
    pub fn take_output_drain(&mut self) -> Option<std::sync::mpsc::Receiver<()>> {
        self.pipe.as_mut()?.drained.take()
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
        // Apply the latest positions after any open/close or display topology
        // changes read from the authenticated parent pipe in the same tick.
        if let Some(bus) = self.bus.as_mut().filter(|_| self.compact) {
            if let Err(e) = bus.read_positions(&mut events) {
                eprintln!("compact position read failed: {e}");
                return vec![Event::Shutdown];
            }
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

    /// The speech worker receives no UI or private-pipe handle. A weak
    /// reference prevents stalled network requests keeping the session alive.
    pub fn lip_sink(&self, character: &str) -> impl FnMut(f32, f32) + Send + 'static {
        let mut stream = self
            .bus
            .as_ref()
            .and_then(|bus| LipStream::start(&bus.inbound, character));
        move |open, form| {
            if let Some(stream) = &mut stream {
                stream.sample(open, form);
            }
        }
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

    pub fn focused(&self, seq: u64) -> Result<()> {
        self.emit(json!({"kind":"focused","seq":seq}))
    }
    pub fn closing(&self, exiting: bool, presented: Option<u64>) -> Result<()> {
        let mut message = json!({"kind":"closing","exiting":exiting});
        if let Some(seq) = presented {
            message["seq"] = json!(seq);
        }
        self.emit(message)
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
            if let Ok(mut lane) = bus.inbound.lock() {
                lane.stop();
            }
            let _ = bus.send("UNREGISTER\t");
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Barrier;

    fn session(tmp: &tempfile::TempDir) -> (Args, Vec<Queue>) {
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
        (args, queues)
    }

    #[test]
    fn ownership_focus_and_control_roundtrip() {
        let tmp = tempfile::tempdir().unwrap();
        let (args, mut queues) = session(&tmp);
        let mut host = Host::open(&args).unwrap().unwrap();
        assert!(Host::open(&args).unwrap().is_none());
        let lines = queues[1].read().unwrap();
        let messages = lines
            .iter()
            .map(|s| serde_json::from_str::<Envelope>(s).unwrap().line)
            .collect::<Vec<_>>();
        assert_eq!(messages, ["REGISTER\tCHAT\ttest"]);
        let commands = queues[3].read().unwrap();
        assert_eq!(commands.len(), 1);
        let focus: Envelope = serde_json::from_str(&commands[0]).unwrap();
        assert!(focus.reliable);
        assert_eq!(focus.line, "FOCUS_CHAT\ttest");
        assert_eq!(host.poll(), [Event::Focus("test".into())]);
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

    #[test]
    fn worker_poses_do_not_wait_for_ui_poll_or_cross_utterances() {
        let tmp = tempfile::tempdir().unwrap();
        let (args, mut queues) = session(&tmp);
        let host = Host::open(&args).unwrap().unwrap();
        let mut first = host.lip_sink("雪");
        let mut second = host.lip_sink("other");
        let mut old = std::thread::spawn(move || {
            first(0.4, -0.5);
            first
        })
        .join()
        .unwrap();
        let mut live = host.lip_sink("雪");
        live(0.6, 0.5);
        old(0.8, 0.3);
        drop(old);
        host.lip_sink("invalid\tname")(1., 1.);
        second(0.2, 0.1);
        drop(second);
        drop(host);
        live(1., 0.);
        drop(live);
        let poses = queues[0]
            .read()
            .unwrap()
            .into_iter()
            .map(|raw| {
                let envelope: Envelope = serde_json::from_str(&raw).unwrap();
                assert!(!envelope.reliable);
                assert_eq!(envelope.sender, format!("chat-{}", std::process::id()));
                envelope.line
            })
            .collect::<Vec<_>>();
        assert_eq!(
            poses,
            [
                "LIP\t雪\t0.400\t-0.500",
                "LIP\t雪\t0.000\t0.000",
                "LIP\t雪\t0.600\t0.500",
                "LIP\tother\t0.200\t0.100",
                "LIP\tother\t0.000\t0.000",
                "LIP\t雪\t0.000\t0.000",
            ]
        );
        assert_eq!(queues[1].read().unwrap().len(), 2);
    }

    #[test]
    fn only_compact_consumes_native_positions_and_public_frames_cannot_open_a_bubble() {
        let tmp = tempfile::tempdir().unwrap();
        let (mut args, mut queues) = session(&tmp);
        let mut desktop = Host::open(&args).unwrap().unwrap();
        args.compact = true;
        args.lock = Some(tmp.path().join("compact.lock"));
        let mut compact = Host::open(&args).unwrap().unwrap();
        let position = json!({"character":"雪","instance":"pet-1","x":123,"y":0,"w":80,"h":150});
        let id = compact.bus.as_ref().unwrap().id.clone();
        for (exclude, line) in [
            ("", "LIP\t雪\t0.1\t0.2".to_owned()),
            ("", "compact\topen".to_owned()),
            ("", "PEER_POS\tbad".to_owned()),
            (id.as_str(), format!("PEER_POS\t{position}")),
            ("", format!("PEER_POS\t{position}")),
        ] {
            queues[2]
                .publish(&json!({"line":line,"exclude":exclude}).to_string())
                .unwrap();
        }
        assert_eq!(compact.poll(), [Event::PeerPosition(position)]);
        assert!(compact.poll().is_empty());
        assert!(desktop.poll().is_empty());
        assert_eq!(desktop.bus.as_ref().unwrap().broadcast.cursor(), 0);
    }

    #[test]
    fn radial_focus_skips_cold_chat_and_delivers_without_an_inbound_relay() {
        let tmp = tempfile::tempdir().unwrap();
        let (args, mut queues) = session(&tmp);
        let lock = args.lock.as_deref().unwrap();
        let control = args.queues[3].as_deref().unwrap();
        let missing = tmp.path().join("missing");
        assert!(!focus_existing(lock, &missing, "雪").unwrap());
        assert!(!lock.exists());
        File::create(lock).unwrap();
        assert!(!focus_existing(lock, control, "雪").unwrap());
        assert!(queues[3].read().unwrap().is_empty());

        let mut host = Host::open(&args).unwrap().unwrap();
        assert_eq!(queues[1].read().unwrap().len(), 1);
        assert!(focus_existing(lock, &missing, "雪").is_err());
        assert!(focus_existing(lock, control, &"x".repeat(1024)).is_err());
        assert!(focus_existing(lock, control, "雪").unwrap());
        assert!(focus_existing(lock, control, "").unwrap());
        assert_eq!(
            host.poll(),
            [Event::Focus("雪".into()), Event::Focus(String::new())]
        );
        assert!(host.poll().is_empty());
        for queue in &mut queues[..3] {
            assert!(queue.read().unwrap().is_empty());
        }
        drop(host);
        assert!(!focus_existing(lock, control, "雪").unwrap());
    }

    #[test]
    fn compact_and_headless_collisions_never_raise_the_main_window() {
        let tmp = tempfile::tempdir().unwrap();
        let (mut args, mut queues) = session(&tmp);
        let mut chat = Host::open(&args).unwrap().unwrap();
        args.headless = true;
        assert!(Host::open(&args).unwrap().is_none());
        args.compact = true;
        args.headless = false;
        args.lock = Some(tmp.path().join("chat.compact.lock"));
        let mut compact = Host::open(&args).unwrap().unwrap();
        assert!(Host::open(&args).is_err());
        assert!(queues[3].read().unwrap().is_empty());
        args.compact = false;
        args.start_private_chat = false;
        args.lock = Some(tmp.path().join("chat.lock"));
        assert!(Host::open(&args).unwrap().is_none());
        assert!(compact.poll().is_empty());
        assert_eq!(chat.poll(), [Event::Focus(String::new())]);
    }

    #[test]
    fn racing_launchers_have_one_owner_and_each_duplicate_focuses_it_once() {
        let tmp = tempfile::tempdir().unwrap();
        let (args, _queues) = session(&tmp);
        let barrier = Barrier::new(5);
        std::thread::scope(|scope| {
            let launches: Vec<_> = (0..4)
                .map(|_| {
                    scope.spawn(|| {
                        barrier.wait();
                        let host = Host::open(&args);
                        // Keep the winner alive through the last direct publish.
                        barrier.wait();
                        host.unwrap().map(|mut host| host.poll())
                    })
                })
                .collect();
            barrier.wait();
            let focused = focus_existing(
                args.lock.as_deref().unwrap(),
                args.queues[3].as_deref().unwrap(),
                "radial",
            );
            barrier.wait();
            let owners: Vec<_> = launches
                .into_iter()
                .filter_map(|join| join.join().unwrap())
                .collect();
            assert_eq!(owners.len(), 1);
            let events = &owners[0];
            assert_eq!(
                events
                    .iter()
                    .filter(|e| **e == Event::Focus("test".into()))
                    .count(),
                3
            );
            let radial = usize::from(focused.unwrap());
            assert_eq!(
                events
                    .iter()
                    .filter(|e| **e == Event::Focus("radial".into()))
                    .count(),
                radial
            );
            assert_eq!(events.len(), 3 + radial);
        });
    }
}
