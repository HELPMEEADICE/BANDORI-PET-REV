//! One writer per direction. A wake corresponds to exactly one committed ring slot.
//! Blocking file locks, pipe reads and event writes never run on the UI thread.
use std::{
    env,
    io::{self, BufRead, Write},
    path::PathBuf,
    sync::{
        mpsc::{self, Receiver, Sender},
        Arc, OnceLock,
    },
    thread,
};

static OUTPUT: OnceLock<Sender<String>> = OnceLock::new();
pub fn emit(line: String) {
    if let Some(tx) = OUTPUT.get() {
        let _ = tx.send(line);
    }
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
    let (tx, rx) = mpsc::channel();
    let wake = Arc::new(wake);
    let stop = {
        let tx = tx.clone();
        let wake = wake.clone();
        let queue = queue.clone();
        move |disconnected: bool| {
            if let Some(mut queue) = queue.lock().unwrap().take() {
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
    // QProcess closes the dedicated stdin pipe on shutdown (including SIGKILL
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
    let (output, events) = mpsc::channel::<String>();
    OUTPUT.set(output).map_err(|_| "IPC already started")?;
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
        for line in io::stdin().lock().lines().map_while(Result::ok) {
            if crate::chat::private(&line) {
                continue;
            }
            let command = if let Some(q) = queue.lock().unwrap().as_mut() {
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
