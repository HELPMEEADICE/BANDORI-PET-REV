//! A chat click is resolved here, even if the controller event loop is busy.
//! Only the private parent pipe can configure the executable or carry service
//! RPCs. A SHOW from the mapped queue can supply geometry, never a command line.
use crate::ipc;
use serde::Deserialize;
use serde_json::{json, Value};
use std::{
    io::{BufRead, BufReader, Read, Write},
    path::PathBuf,
    process::{ChildStdin, Command, Stdio},
    sync::{mpsc, OnceLock},
    thread,
};

const MAX_FRAME: usize = 2 * 1024 * 1024;
static CONFIG: OnceLock<Result<Config, String>> = OnceLock::new();
static WORKER: OnceLock<mpsc::SyncSender<Request>> = OnceLock::new();

#[derive(Deserialize)]
struct Config {
    program: PathBuf,
    args: Vec<String>,
}

#[derive(Deserialize)]
pub(crate) struct Context {
    pet: [i32; 4],
    group_characters: Vec<String>,
    #[serde(default)]
    pub hook: bool,
}

enum Request {
    Open(String, Context),
    Frame(u64, Value),
    Ready(u64),
    Exited(u64),
}

fn error(message: &str) {
    ipc::emit(format!("CHAT_ERROR\t{}", json!({"message":message})));
}

fn submit(message: Request) {
    let sender = WORKER.get_or_init(|| {
        let (tx, rx) = mpsc::sync_channel(64);
        thread::spawn(move || {
            let mut launcher = Launcher::default();
            for request in rx {
                if let Err(message) = launcher.handle(request) {
                    error(&message);
                }
            }
        });
        tx
    });
    if sender.try_send(message).is_err() {
        error("Rust chat launcher is busy.");
    }
}

/// Called by the stdin thread, before reading any command from shared memory.
pub(crate) fn private(line: &str) -> bool {
    if let Some(raw) = line.strip_prefix("CHAT_CONFIG\t") {
        let config = serde_json::from_str(raw).map_err(|_| {
            serde_json::from_str::<Value>(raw)
                .ok()
                .and_then(|v| v["error"].as_str().map(str::to_owned))
                .unwrap_or_else(|| "Invalid Rust chat launch settings".into())
        });
        let _ = CONFIG.set(config);
    } else if let Some(raw) = line.strip_prefix("CHAT_FRAME\t") {
        if raw.len() <= MAX_FRAME + 1024 {
            if let Ok(mut data) = serde_json::from_str::<Value>(raw) {
                if let Some(generation) = data["generation"].as_u64() {
                    if data["frame"].is_object() {
                        submit(Request::Frame(generation, data["frame"].take()));
                    }
                }
            }
        }
    } else {
        return false;
    }
    true
}

pub(crate) fn open(character: &str, context: Context) {
    submit(Request::Open(character.into(), context));
}

impl Config {
    fn command(&self, id: &str, context: Context) -> Command {
        let mut cmd = Command::new(&self.program);
        cmd.args(&self.args)
            .args(["--character", id, "--start-private-chat"]);
        for (key, value) in ["--pet-x", "--pet-y", "--pet-w", "--pet-h"]
            .into_iter()
            .zip(context.pet)
        {
            cmd.arg(key).arg(value.to_string());
        }
        cmd.arg("--group-characters")
            .arg(json!(context.group_characters).to_string());
        cmd.stdin(Stdio::piped()).stdout(Stdio::piped());
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            cmd.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
        }
        cmd
    }
}

#[derive(Default)]
struct Launcher {
    generation: u64,
    input: Option<ChildStdin>,
    ready: bool,
    pending: Option<(String, Context)>,
}

impl Launcher {
    fn post(&mut self, frame: Value) -> Result<(), String> {
        let mut bytes = frame.to_string().into_bytes();
        bytes.push(b'\n');
        if bytes.len() > MAX_FRAME {
            return Err("Chat service frame too large".into());
        }
        self.input
            .as_mut()
            .ok_or("Chat has exited")?
            .write_all(&bytes)
            .map_err(|e| e.to_string())
    }

    fn handle(&mut self, request: Request) -> Result<(), String> {
        match request {
            // A simultaneous tray launch may win the lock. Don't write a
            // focus to the losing child's pipe before ownership is known.
            Request::Open(id, context) if self.input.is_some() && !self.ready => {
                self.pending = Some((id, context));
            }
            Request::Open(id, context) => self.launch(&id, context)?,
            Request::Frame(generation, frame)
                if generation == self.generation && self.input.is_some() =>
            {
                self.post(frame)?;
            }
            Request::Ready(generation) | Request::Exited(generation)
                if generation == self.generation =>
            {
                self.ready = matches!(request, Request::Ready(_));
                if !self.ready {
                    self.input = None;
                }
                if let Some((id, context)) = self.pending.take() {
                    self.launch(&id, context)?;
                }
            }
            _ => {}
        }
        Ok(())
    }

    fn launch(&mut self, id: &str, context: Context) -> Result<(), String> {
        if self.input.is_some() {
            if self.post(json!({"kind":"focus","character":id})).is_ok() {
                return Ok(());
            }
            self.input = None;
        }
        let config = CONFIG
            .get()
            .ok_or("Missing Rust chat launch settings")?
            .as_ref()
            .map_err(Clone::clone)?;
        let args = chat_host::Args::parse(config.args.iter().cloned())?;
        if !args.stdio || args.compact || args.headless || !args.extra.is_empty() {
            return Err("Invalid Rust chat mode".into());
        }
        if let (Some(lock), Some(control)) = (&args.lock, &args.queues[3]) {
            if chat_host::focus_existing(lock, control, id)? {
                return Ok(());
            }
        }
        let mut child = config
            .command(id, context)
            .spawn()
            .map_err(|e| format!("Cannot start {}: {e}", config.program.display()))?;
        self.generation += 1;
        self.ready = false;
        let generation = self.generation;
        self.input = child.stdin.take();
        let output = child.stdout.take().expect("piped chat stdout");
        thread::spawn(move || {
            if let Err(message) = forward(output, generation) {
                error(&message);
                let _ = child.kill();
            }
            match child.wait() {
                Ok(status) if !status.success() => {
                    error(&format!("Rust chat exited with {status}"))
                }
                Err(e) => error(&format!("Cannot wait for Rust chat: {e}")),
                _ => {}
            }
            if let Some(sender) = WORKER.get() {
                let _ = sender.send(Request::Exited(generation));
            }
            ipc::emit(format!("CHAT_EXIT\t{}", json!({"generation":generation})));
        });
        Ok(())
    }
}

fn forward(output: impl Read, generation: u64) -> Result<(), String> {
    let mut reader = BufReader::new(output);
    let mut buf = Vec::new();
    loop {
        buf.clear();
        let n = reader
            .by_ref()
            .take((MAX_FRAME + 1) as u64)
            .read_until(b'\n', &mut buf)
            .map_err(|e| e.to_string())?;
        if n == 0 {
            return Ok(());
        }
        if n > MAX_FRAME || buf.last() != Some(&b'\n') {
            return Err("Invalid Rust chat frame".into());
        }
        let frame: Value = serde_json::from_slice(&buf).map_err(|e| e.to_string())?;
        if frame["kind"] == "ready" && frame["compact"] == false {
            if let Some(sender) = WORKER.get() {
                let _ = sender.send(Request::Ready(generation));
            }
        }
        ipc::emit(format!(
            "CHAT_FRAME\t{}",
            json!({"generation":generation,"frame":frame})
        ));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn context_cannot_override_launch_options() {
        let config = Config {
            program: "chat".into(),
            args: vec!["--chat".into(), "--stdio".into()],
        };
        let context = serde_json::from_value(json!({
            "pet":[-1900,20,460,530],"group_characters":["あ","--compact"],
            "args":["--headless"],"program":"untrusted"
        }))
        .unwrap();
        let cmd = config.command("あ", context);
        assert_eq!(cmd.get_program(), "chat");
        let flags =
            chat_host::Args::parse(cmd.get_args().map(|s| s.to_str().unwrap().to_owned())).unwrap();
        assert!(flags.stdio && flags.start_private_chat && !flags.headless && !flags.compact);
        assert_eq!(flags.group_characters, ["あ", "--compact"]);
        assert_eq!(flags.character, "あ");
        assert_eq!(flags.pet, [-1900, 20, 460, 530]);
    }

    #[test]
    fn bounded_private_frames_and_generation_check() {
        assert!(forward(b"{\"kind\":\"ready\"}\n".as_slice(), 1).is_ok());
        assert!(forward(b"truncated".as_slice(), 1).is_err());
        assert!(forward(std::io::repeat(b'a'), 1).is_err());
        let mut launcher = Launcher {
            generation: 2,
            ..Default::default()
        };
        assert!(launcher
            .handle(Request::Frame(1, json!({"kind":"shutdown"})))
            .is_ok());
    }
}
