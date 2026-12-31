use crate::{
    codec::{Decoder, MAX_MESSAGE},
    protocol::{self, Id},
    Config, Error, Result,
};
use serde_json::Value;
use std::{
    collections::HashMap,
    process::Stdio,
    sync::{Arc, Mutex},
    time::Duration,
};
use tokio::{
    io::AsyncWriteExt,
    process::Command,
    sync::{mpsc, oneshot, OwnedSemaphorePermit, Semaphore},
    time::timeout,
};
use tokio_util::sync::CancellationToken;

#[cfg(unix)]
fn exited_without_reaping(pid: u32) -> std::io::Result<bool> {
    // siginfo_t includes raw pointers on Unix. Keep it in a synchronous
    // scope so it can never cross an await in the Send supervisor future.
    loop {
        // SAFETY: waitid writes into a valid, zeroed siginfo_t. WNOWAIT
        // leaves Tokio as the sole reaper of this child.
        let mut info: libc::siginfo_t = unsafe { std::mem::zeroed() };
        let flags = libc::WEXITED | libc::WNOHANG | libc::WNOWAIT;
        if unsafe { libc::waitid(libc::P_PID, pid as libc::id_t, &mut info, flags) } == 0 {
            // SAFETY: a successful WEXITED query initializes si_pid, or the
            // zeroed field remains zero when the child is still running.
            return Ok(unsafe { info.si_pid() } != 0);
        }
        let error = std::io::Error::last_os_error();
        if error.kind() != std::io::ErrorKind::Interrupted {
            return Err(error);
        }
    }
}

/// Keep the dead server unreaped until its process group has been retired.
/// Reaping it first would make its numeric group ID eligible for reuse.
#[cfg(unix)]
async fn server_exit(child: &mut tokio::process::Child) {
    use tokio::signal::unix::{signal, SignalKind};
    let Some(pid) = child.id() else { return };
    let mut changed = signal(SignalKind::child()).ok();
    loop {
        match exited_without_reaping(pid) {
            Ok(true) => return,
            Err(_) => {
                let _ = child.wait().await;
                return;
            }
            Ok(false) => {}
        }
        match &mut changed {
            Some(stream) => {
                if stream.recv().await.is_none() {
                    changed = None;
                }
            }
            // An embedded host may not provide a signal driver. Keep the
            // process group owned even on this exceptional fallback path.
            None => tokio::time::sleep(Duration::from_millis(100)).await,
        }
    }
}

#[cfg(not(unix))]
async fn server_exit(child: &mut tokio::process::Child) {
    let _ = child.wait().await;
}

#[cfg(not(windows))]
use tokio::process::{ChildStdin, ChildStdout};

#[cfg(windows)]
use tokio::net::windows::named_pipe::NamedPipeServer;
#[cfg(windows)]
type ChildStdin = NamedPipeServer;
#[cfg(windows)]
type ChildStdout = NamedPipeServer;

// Windows anonymous pipes require a blocking worker per reader. Create both
// ends here before spawning. The child's inherited end remains synchronous,
// and the parent end uses Tokio's I/O completion port. Fail closed on any
// name collision or unexpected client, never share the name with the child.

#[cfg(windows)]
async fn overlapped(inbound: bool) -> std::io::Result<(NamedPipeServer, Stdio)> {
    use std::fs::OpenOptions;
    use tokio::net::windows::named_pipe::ServerOptions;
    let mut nonce = [0u8; 16];
    getrandom::fill(&mut nonce).map_err(|_| std::io::Error::other("Random source unavailable"))?;
    let name = format!(r"\\.\pipe\pet-mcp-{:032x}", u128::from_le_bytes(nonce));
    let end = ServerOptions::new()
        .access_inbound(inbound)
        .access_outbound(!inbound)
        .max_instances(1)
        .first_pipe_instance(true)
        .reject_remote_clients(true)
        .in_buffer_size(64 * 1024)
        .out_buffer_size(64 * 1024)
        .create(&name)?;
    let child = OpenOptions::new()
        .read(!inbound)
        .write(inbound)
        .open(&name)?;
    end.connect().await?;
    Ok((end, child.into()))
}

struct Entry {
    reply: oneshot::Sender<Result<Value>>,
    // Committed to a write. The writer will finish the full line or retire the pipe.
    issued: bool,
}

type Pending = Arc<Mutex<HashMap<Id, Entry>>>;

fn begin_write(pending: &Pending, request: &Option<Id>) -> bool {
    let Some(id) = request else { return true };
    let mut entries = pending.lock().unwrap_or_else(|e| e.into_inner());
    let Some(entry) = entries.get_mut(id) else {
        return false;
    };
    entry.issued = true;
    true
}

struct Write {
    body: Vec<u8>,
    request: Option<Id>,
    _budget: Option<OwnedSemaphorePermit>,
}

pub(crate) struct Pipe {
    tx: mpsc::Sender<Write>,
    budget: Arc<Semaphore>,
    pending: Pending,
    stop: CancellationToken,
    done: CancellationToken,
}

impl Drop for Pipe {
    fn drop(&mut self) {
        self.stop.cancel();
    }
}

// Dropping a future (including timeout or host task cancellation) unregisters it.
// The reader removes first on success, so a late cancellation cannot double-complete.
struct Registration<'a> {
    pipe: &'a Pipe,
    id: Id,
    notify: bool,
}
impl Drop for Registration<'_> {
    fn drop(&mut self) {
        let removed = self
            .pipe
            .pending
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .remove(&self.id);
        if removed.is_some_and(|e| e.issued) && self.notify && self.pipe.alive() {
            let cancel = protocol::cancelled(
                self.id.clone(),
                "User requested cancellation or request timeout",
            );
            if let Ok(body) = encode(&cancel) {
                let _ = self.pipe.tx.try_send(Write {
                    body,
                    request: None,
                    _budget: None,
                });
            }
        }
    }
}

fn encode(value: &Value) -> Result<Vec<u8>> {
    let mut body = serde_json::to_vec(value).map_err(|_| Error::Protocol("Invalid MCP request"))?;
    if body.len() > MAX_MESSAGE {
        return Err(Error::Protocol("MCP request too large"));
    }
    body.push(b'\n');
    Ok(body)
}

impl Pipe {
    pub async fn open(cfg: &Config) -> Result<Self> {
        if cfg.command.trim().is_empty() {
            return Err(Error::Protocol("stdio MCP command is empty"));
        }
        let mut cmd = Command::new(&cfg.command);
        cmd.args(&cfg.args)
            .envs(&cfg.env)
            .kill_on_drop(true)
            .stderr(Stdio::null());
        if !cfg.cwd.is_empty() {
            cmd.current_dir(&cfg.cwd);
        }
        #[cfg(unix)]
        cmd.process_group(0);
        #[cfg(windows)]
        let (mut child, input, output) = {
            let (input, stdin) = overlapped(false)
                .await
                .map_err(|e| Error::Spawn(e.kind()))?;
            let (output, stdout) = overlapped(true).await.map_err(|e| Error::Spawn(e.kind()))?;
            let child = cmd
                .creation_flags(0x08000000)
                .stdin(stdin)
                .stdout(stdout)
                .spawn()
                .map_err(|e| Error::Spawn(e.kind()))?;
            (child, input, output)
        };
        #[cfg(not(windows))]
        let (mut child, input, output) = {
            let mut child = cmd
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .spawn()
                .map_err(|e| Error::Spawn(e.kind()))?;
            let input = child.stdin.take().ok_or(Error::Closed)?;
            let output = child.stdout.take().ok_or(Error::Closed)?;
            (child, input, output)
        };
        #[cfg(windows)]
        let job = {
            let handle = child.raw_handle().ok_or(Error::Closed)?;
            // SAFETY: child exclusively owns the live handle returned by
            // CreateProcess with the required rights throughout attachment.
            match unsafe { pet_process::windows::Job::attach(handle) } {
                Ok(job) => job,
                Err(err) => {
                    let _ = child.kill().await;
                    return Err(Error::Spawn(err.kind()));
                }
            }
        };
        let (tx, rx) = mpsc::channel(256);
        let pending = Pending::default();
        let stop = CancellationToken::new();
        let done = CancellationToken::new();
        let pipe = Self {
            tx,
            pending: pending.clone(),
            stop: stop.clone(),
            done: done.clone(),
            budget: Arc::new(Semaphore::new(2 * MAX_MESSAGE)),
        };
        let wait = cfg.timeout();
        tokio::spawn(async move {
            // This task exclusively owns the child. Keep reading through exit so
            // that responses already in the pipe can complete before EOF.
            let cause = tokio::select! {
                _ = stop.cancelled() => Error::Closed,
                // A descendant may still hold the output handle. Give already
                // buffered replies a chance to drain, then retire the client.
                _ = async {
                    server_exit(&mut child).await;
                    tokio::time::sleep(Duration::from_millis(100)).await;
                } => Error::Closed,
                err = read(output, &pending) => err.err().unwrap_or(Error::Closed),
                err = write(input, rx, &pending, wait) => err.err().unwrap_or(Error::Closed),
            };
            stop.cancel();
            #[cfg(windows)]
            drop(job);
            #[cfg(unix)]
            if let Some(pid) = child
                .id()
                .and_then(|id| i32::try_from(id).ok())
                .filter(|id| *id > 1 && exited_without_reaping(*id as u32).is_ok())
            {
                // SAFETY: the child is still unreaped and exclusively owned by
                // this task, so its PID cannot be recycled. process_group(0)
                // put the child and descendants in their own process group.
                unsafe {
                    libc::killpg(pid, libc::SIGKILL);
                }
            }
            let outstanding =
                std::mem::take(&mut *pending.lock().unwrap_or_else(|e| e.into_inner()));
            for (_, entry) in outstanding {
                let _ = entry.reply.send(Err(cause.clone()));
            }
            let _ = child.start_kill();
            let _ = timeout(Duration::from_secs(2), child.wait()).await;
            done.cancel();
        });
        Ok(pipe)
    }

    pub fn alive(&self) -> bool {
        !self.stop.is_cancelled()
    }

    pub async fn close(&self) {
        self.stop.cancel();
        self.done.cancelled().await;
    }

    pub async fn send(&self, id: Option<Id>, payload: Value) -> Result<Value> {
        let body = encode(&payload)?;
        let permit = self
            .budget
            .clone()
            .try_acquire_many_owned(body.len() as u32)
            .map_err(|_| Error::Busy)?;
        let write = Write {
            body,
            request: id.clone(),
            _budget: Some(permit),
        };
        let Some(id) = id else {
            self.tx.send(write).await.map_err(|_| Error::Closed)?;
            return Ok(Value::Null);
        };
        let (tx, rx) = oneshot::channel();
        {
            let mut map = self.pending.lock().unwrap_or_else(|e| e.into_inner());
            if !self.alive() {
                return Err(Error::Closed);
            }
            map.insert(
                id.clone(),
                Entry {
                    reply: tx,
                    issued: false,
                },
            );
        }
        let mut guard = Registration {
            pipe: self,
            id,
            notify: false,
        };
        self.tx.send(write).await.map_err(|_| Error::Closed)?;
        guard.notify = payload["method"] != "initialize";
        drop(payload);
        rx.await.map_err(|_| Error::Closed)?
    }
}

async fn write(
    mut input: ChildStdin,
    mut rx: mpsc::Receiver<Write>,
    pending: &Pending,
    limit: Duration,
) -> Result<()> {
    while let Some(frame) = rx.recv().await {
        let mut bytes = frame.body;

        if !begin_write(pending, &frame.request) {
            continue;
        }
        // Batch only lines already queued. No batching delay on interactive calls.
        while bytes.len() < 32 * 1024 {
            let Ok(next) = rx.try_recv() else { break };
            if begin_write(pending, &next.request) {
                bytes.extend_from_slice(&next.body);
            }
        }
        // Never abandon a partially written line and continue using that pipe.
        timeout(limit, async {
            input.write_all(&bytes).await?;
            input.flush().await
        })
        .await
        .map_err(|_| Error::Closed)?
        .map_err(|_| Error::Protocol("MCP server stdin is closed"))?;
    }
    Ok(())
}

async fn read(mut output: ChildStdout, pending: &Pending) -> Result<()> {
    use tokio::io::AsyncReadExt;
    let mut buf = vec![0; 64 * 1024];
    let mut frames = Decoder::default();
    loop {
        let n = output.read(&mut buf).await.map_err(|_| Error::Closed)?;
        dispatch(&mut frames, pending, &buf[..n])?;
    }
}

fn dispatch(frames: &mut Decoder, pending: &Pending, buf: &[u8]) -> Result<()> {
    let n = buf.len();
    frames.feed(&buf[..n])?;
    while let Some(message) = if n == 0 {
        frames.finish()?
    } else {
        frames.next_message()?
    } {
        if let Some(id) = protocol::response_id(&message) {
            let reply = {
                let mut entries = pending.lock().unwrap_or_else(|e| e.into_inner());
                match entries.entry(id) {
                    std::collections::hash_map::Entry::Occupied(e) if e.get().issued => {
                        Some(e.remove())
                    }
                    _ => None,
                }
            };
            if let Some(entry) = reply {
                let _ = entry.reply.send(protocol::result(message));
            }
        }
    }
    if n == 0 {
        return Err(Error::Protocol("MCP server stdout is closed"));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[tokio::test]
    async fn cancellation_before_write_does_not_issue_a_notice_or_accept_a_guessed_id() {
        let (tx, mut rx) = mpsc::channel(2);
        let pipe = Pipe {
            tx,
            pending: Pending::default(),
            stop: CancellationToken::new(),
            done: CancellationToken::new(),
            budget: Arc::new(Semaphore::new(2048)),
        };
        let mut call = Box::pin(pipe.send(Some(Id::Number(3)), json!({"method":"tools/call"})));
        tokio::select! {
            biased;
            _ = &mut call => panic!("completed without a write"),
            _ = rx.recv() => {}
        }
        dispatch(
            &mut Decoder::default(),
            &pipe.pending,
            b"{\"jsonrpc\":\"2.0\",\"id\":3,\"result\":{}}\n",
        )
        .unwrap();
        assert_eq!(pipe.pending.lock().unwrap().len(), 1);
        drop(call);
        assert!(pipe.pending.lock().unwrap().is_empty());
        assert!(rx.try_recv().is_err());
    }
}
