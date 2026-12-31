//! One writer per direction. A wake corresponds to exactly one committed ring slot.
//! Blocking file locks, pipe reads and event writes never run on the UI thread.
use std::{
    env,
    io::{self, BufRead, Read, Write},
    path::PathBuf,
    sync::{
        atomic::{AtomicBool, Ordering},
        mpsc::{self, Receiver, SyncSender},
        Arc, OnceLock,
    },
    thread,
};

const MAX_FRAME: usize = 32768;
pub const COMMANDS: usize = 16;
const RESPONSES: usize = 128;

struct Output {
    tx: SyncSender<String>,
    wake: Arc<dyn Fn() + Send + Sync>,
    failed: AtomicBool,
}

impl Output {
    fn send(&self, line: String) {
        // Never block a native input handler. If a peer stalls, invalidate the
        // entire session so the owner cannot mistake a partial stream for success.
        if self.tx.try_send(line).is_err() && !self.failed.swap(true, Ordering::AcqRel) {
            (self.wake)();
        }
    }
}

static OUTPUT: OnceLock<Output> = OnceLock::new();

pub fn emit(line: String) {
    if let Some(output) = OUTPUT.get() {
        output.send(line);
    }
}

pub fn check() -> io::Result<()> {
    if OUTPUT
        .get()
        .is_some_and(|output| output.failed.load(Ordering::Acquire))
    {
        Err(io::Error::new(
            io::ErrorKind::BrokenPipe,
            "radial event stream unavailable",
        ))
    } else {
        Ok(())
    }
}

fn read_command(input: &mut impl BufRead) -> io::Result<Option<String>> {
    let mut frame = Vec::new();
    let n = input
        .by_ref()
        .take((MAX_FRAME + 2) as u64)
        .read_until(b'\n', &mut frame)?;
    if n == 0 {
        return Ok(None);
    }
    if frame.pop() != Some(b'\n') {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "truncated or oversized command",
        ));
    }
    if frame.last() == Some(&b'\r') {
        frame.pop();
    }
    if frame.len() > MAX_FRAME {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "oversized command",
        ));
    }
    String::from_utf8(frame)
        .map(Some)
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidData, "command is not UTF-8"))
}

pub fn start(
    wake: impl Fn() + Send + Sync + 'static,
) -> Result<Receiver<String>, Box<dyn std::error::Error>> {
    let mut args = env::args_os().skip(1);
    let mut path = None;
    let mut stdio = false;
    let mut parent = None;
    while let Some(arg) = args.next() {
        if arg == "--commands" {
            path = args.next().map(PathBuf::from);
        } else if arg == "--parent-pid" {
            parent = Some(
                args.next()
                    .ok_or("missing parent pid")?
                    .to_string_lossy()
                    .parse::<u32>()?,
            );
        } else if arg == "--stdio" {
            stdio = true;
        } else {
            return Err(format!("unknown argument: {arg:?}").into());
        }
    }
    if stdio == path.is_some() {
        return Err("expected --commands PATH or --stdio".into());
    }
    let queue = path
        .map(|p| pet_ipc::Queue::attach(&p, false))
        .transpose()?;
    let queue = Arc::new(std::sync::Mutex::new(queue));
    let (tx, rx) = mpsc::sync_channel(COMMANDS);
    let wake = Arc::new(wake);
    let stop = {
        let tx = tx.clone();
        let wake = wake.clone();
        let queue = queue.clone();
        move |disconnected: bool| {
            if let Some(mut queue) = queue
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner)
                .take()
            {
                let result = if disconnected {
                    queue.close_after_disconnect()
                } else {
                    queue.close()
                };
                if let Err(error) = result {
                    eprintln!("radial: command queue cleanup failed: {error}");
                }
            }
            let _ = tx.send("EXIT".into());
            wake();
        }
    };
    // The Rust owner closes the dedicated stdin pipe on shutdown (including SIGKILL
    // on Unix). A Windows process handle also handles inherited writer handles.
    #[cfg(windows)]
    if let Some(pid) = parent {
        let handle = pet_process::windows::open(pid)?;
        let stop = stop.clone();
        thread::spawn(move || {
            if pet_process::windows::wait(&handle) {
                stop(true)
            }
        });
    }
    #[cfg(unix)]
    if let Some(pid) = parent {
        if pid == 0 {
            return Err("invalid parent pid".into());
        }
    }
    let (output, events) = mpsc::sync_channel::<String>(RESPONSES);
    OUTPUT
        .set(Output {
            tx: output,
            wake: wake.clone(),
            failed: AtomicBool::new(false),
        })
        .map_err(|_| "IPC already started")?;
    let disconnected = stop.clone();
    thread::spawn(move || {
        let mut out = io::stdout().lock();
        for line in events {
            if writeln!(out, "{line}").and_then(|_| out.flush()).is_err() {
                disconnected(true);
                break;
            }
        }
    });
    emit("READY".into());
    thread::spawn(move || {
        let mut input = io::stdin().lock();
        loop {
            let line = match read_command(&mut input) {
                Ok(Some(line)) => line,
                Ok(None) => break,
                Err(error) => {
                    eprintln!("radial: command stream failed: {error}");
                    break;
                }
            };
            let command = if let Some(q) = queue
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner)
                .as_mut()
            {
                if line != "WAKE" {
                    continue;
                }
                let Ok(mut lines) = q.read_available(Some(1)) else {
                    break;
                };
                let Some(command) = lines.pop() else { break };
                command
            } else {
                line
            };
            if command == "EXIT" {
                stop(false);
                return;
            }
            if tx.send(command).is_err() {
                break;
            }
            wake();
        }
        stop(true);
    });
    Ok(rx)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bounded_utf8_frames_and_clean_eof() {
        let text = "愛".repeat(MAX_FRAME / 3) + &"x".repeat(MAX_FRAME % 3);
        let data = format!("{text}\r\nEXIT\n");
        let mut input = data.as_bytes();
        assert_eq!(read_command(&mut input).unwrap().unwrap(), text);
        assert_eq!(read_command(&mut input).unwrap().as_deref(), Some("EXIT"));
        assert_eq!(read_command(&mut input).unwrap(), None);
        assert!(read_command(&mut io::BufReader::new(io::repeat(b'a'))).is_err());
        assert!(read_command(&mut &b"truncated"[..]).is_err());
        assert!(read_command(&mut &b"\xff\n"[..]).is_err());
        let over = "x".repeat(MAX_FRAME + 1) + "\n";
        assert!(read_command(&mut over.as_bytes()).is_err());
    }

    #[test]
    fn full_or_disconnected_event_pipe_invalidates_session_once() {
        let (tx, events) = mpsc::sync_channel(1);
        let (notify, wake) = mpsc::channel();
        let output = Output {
            tx,
            wake: Arc::new(move || notify.send(()).unwrap()),
            failed: AtomicBool::new(false),
        };
        output.send("ACK".into());
        assert!(!output.failed.load(Ordering::Acquire));
        output.send("STATE".into());
        assert!(output.failed.load(Ordering::Acquire));
        assert_eq!(events.try_recv().unwrap(), "ACK");
        drop(events);
        output.send("ACK".into());
        assert_eq!(wake.try_iter().count(), 1);
    }
}
