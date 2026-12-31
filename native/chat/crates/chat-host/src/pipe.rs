//! Private, newline-framed parent pipe. Never accept RPC requests or credentials
//! from the shared broadcast ring. A closed parent pipe requests a clean exit.
use super::Event;
use serde_json::{json, Value};
use std::collections::VecDeque;
use std::io::{self, BufRead, Read, Write};
use std::sync::mpsc::{self, Receiver, SyncSender, TryRecvError};
use std::time::{Duration, Instant};

const MAX_FRAME: usize = 2 * 1024 * 1024;
const MAX_EVENTS: usize = 256;

pub(crate) struct Pipe {
    read: Receiver<Value>,
    write: SyncSender<Vec<u8>>,
    pub(crate) drained: Option<Receiver<()>>,
    deferred: VecDeque<Value>,
    seq: u64,
    pub(crate) hooks: bool,
}

fn read_frames(mut reader: impl BufRead, tx: SyncSender<Value>) -> io::Result<()> {
    let mut frame = Vec::new();
    loop {
        frame.clear();
        if reader
            .by_ref()
            .take((MAX_FRAME + 1) as u64)
            .read_until(b'\n', &mut frame)?
            == 0
        {
            return Ok(());
        }
        if frame.len() > MAX_FRAME || frame.last() != Some(&b'\n') {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "invalid chat frame",
            ));
        }
        let msg = serde_json::from_slice(&frame)?;
        if tx.send(msg).is_err() {
            return Ok(());
        }
    }
}

impl Pipe {
    // A duplicate launcher exits before opening a Pipe. Flush this one frame
    // synchronously so the controller can distinguish it from failed startup.
    pub(crate) fn delegated(mut output: impl Write) -> Result<(), String> {
        output
            .write_all(b"{\"kind\":\"delegated\",\"compact\":false}\n")
            .and_then(|_| output.flush())
            .map_err(|e| e.to_string())
    }

    pub(crate) fn open() -> Self {
        let (input, read) = mpsc::sync_channel(MAX_EVENTS);
        let (write, output) = mpsc::sync_channel::<Vec<u8>>(MAX_EVENTS);
        let (finished, drained) = mpsc::sync_channel(1);
        std::thread::spawn(move || {
            if let Err(e) = read_frames(io::stdin().lock(), input) {
                eprintln!("chat parent input: {e}");
            }
        });
        std::thread::spawn(move || {
            let mut stdout = io::stdout().lock();
            for frame in output {
                if stdout
                    .write_all(&frame)
                    .and_then(|_| stdout.flush())
                    .is_err()
                {
                    break;
                }
            }
            let _ = finished.send(());
        });
        Self {
            read,
            write,
            drained: Some(drained),
            deferred: VecDeque::new(),
            seq: 0,
            hooks: false,
        }
    }

    pub(crate) fn send(&self, message: Value) -> Result<(), String> {
        let mut frame = serde_json::to_vec(&message).map_err(|e| e.to_string())?;
        frame.push(b'\n');
        if frame.len() > MAX_FRAME {
            return Err("chat frame too large".into());
        }
        self.write.try_send(frame).map_err(|e| e.to_string())
    }

    pub(crate) fn before(&mut self, payload: Value) -> Result<Option<Value>, String> {
        if !self.hooks {
            return Ok(Some(payload));
        }
        self.seq = self.seq.wrapping_add(1);
        self.send(json!({"kind":"before","id":self.seq,"payload":payload}))?;
        let deadline = Instant::now() + Duration::from_secs(3);
        loop {
            if self.deferred.len() >= MAX_EVENTS {
                return Err("chat event backlog".into());
            }
            let msg = self
                .read
                .recv_timeout(deadline.saturating_duration_since(Instant::now()))
                .map_err(|e| format!("chat.message.before: {e}"))?;
            if msg["kind"] == "before_result" {
                if msg["id"] != self.seq {
                    continue;
                }
                if msg["cancelled"] == true {
                    return Ok(None);
                }
                if msg["payload"].is_object() {
                    return Ok(Some(msg["payload"].clone()));
                }
                return Err("chat.message.before failed".into());
            }
            let shutdown = msg["kind"] == "shutdown";
            self.deferred.push_back(msg);
            if shutdown {
                return Err("shutting down".into());
            }
        }
    }

    pub(crate) fn poll(&mut self, compact: bool, events: &mut Vec<Event>) {
        for _ in 0..MAX_EVENTS {
            let frame = match self
                .deferred
                .pop_front()
                .map(Ok)
                .unwrap_or_else(|| self.read.try_recv())
            {
                Ok(v) => v,
                Err(TryRecvError::Empty) => break,
                Err(TryRecvError::Disconnected) => {
                    events.push(Event::Shutdown);
                    break;
                }
            };
            match frame["kind"].as_str() {
                Some("shutdown") => {
                    events.push(Event::Shutdown);
                    break;
                }
                Some("focus") if !compact => {
                    let character = frame["character"].as_str().unwrap_or("").to_owned();
                    events.push(match frame.get("seq") {
                        None => Event::Focus(character),
                        Some(value) => {
                            let Some(seq) = value.as_u64().filter(|s| *s != 0) else {
                                continue;
                            };
                            Event::FocusRequest { character, seq }
                        }
                    });
                }
                Some("contributions") if !compact => {
                    self.hooks = frame["hooks"] == true;
                    if frame["items"].is_array() {
                        events.push(Event::Contributions(frame["items"].clone()));
                    }
                }
                Some("tools") if !compact => {
                    events.push(Event::PluginTools(
                        frame["items"].as_array().cloned().unwrap_or_default(),
                    ));
                }
                Some("tool_result") if !compact => {
                    if let Some(request) = frame["request"].as_u64() {
                        let result =
                            if frame.get("error").is_some() || frame.get("result").is_none() {
                                Err("托管插件工具调用失败".into())
                            } else {
                                Ok(frame["result"].clone())
                            };
                        events.push(Event::ToolResult { request, result });
                    }
                }
                Some("request") if !compact => {
                    let (Some(id), Some(source), Some(method)) = (
                        frame["id"].as_u64(),
                        frame["source"].as_str(),
                        frame["method"].as_str(),
                    ) else {
                        continue;
                    };
                    if !(source == "plugin" || source.starts_with("android:"))
                        || !frame["params"].is_object()
                    {
                        continue;
                    }
                    if let Some(expires) = frame["expires_ms"].as_u64() {
                        if expires <= now_ms() {
                            continue;
                        }
                    }
                    events.push(Event::Request {
                        id,
                        source: source.to_owned(),
                        method: method.to_owned(),
                        params: frame["params"].clone(),
                    });
                }
                Some("compact") if compact => {
                    let (Some(character), Some(command)) =
                        (frame["character"].as_str(), frame["command"].as_str())
                    else {
                        continue;
                    };
                    if character.is_empty() || !frame["data"].is_object() {
                        continue;
                    }
                    if command == "present"
                        && frame["data"]["expires_ms"].as_u64().unwrap_or(0) <= now_ms()
                    {
                        let _= self.send(json!({"kind":"compact","character":character,"command":"receipt","data":{"request":frame["data"]["request"],"code":"timeout"}}));
                        continue;
                    }
                    events.push(Event::Compact {
                        character: character.into(),
                        command: command.into(),
                        data: frame["data"].clone(),
                    });
                }
                _ => {}
            }
        }
    }
}

fn now_ms() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn duplicate_launch_acknowledgement_is_flushed_before_exit() {
        let mut writer = io::BufWriter::new(Vec::new());
        Pipe::delegated(&mut writer).unwrap();
        let bytes = writer.get_ref();
        assert_eq!(bytes.last(), Some(&b'\n'));
        assert_eq!(
            serde_json::from_slice::<Value>(bytes).unwrap(),
            json!({"kind": "delegated", "compact": false})
        );
    }

    fn fixture() -> (Pipe, SyncSender<Value>, Receiver<Vec<u8>>) {
        let (tx, read) = mpsc::sync_channel(10);
        let (write, rx) = mpsc::sync_channel(10);
        (
            Pipe {
                read,
                write,
                drained: None,
                deferred: VecDeque::new(),
                seq: 0,
                hooks: true,
            },
            tx,
            rx,
        )
    }

    #[test]
    fn only_valid_private_focus_sequences_reach_the_desktop() {
        let (mut pipe, tx, _rx) = fixture();
        for seq in [json!(null), json!(0), json!(-1), json!("1"), json!(11)] {
            tx.send(json!({"kind":"focus","character":"雪","seq":seq}))
                .unwrap();
        }
        tx.send(json!({"kind":"focus","character":"old"})).unwrap();
        let mut events = Vec::new();
        pipe.poll(false, &mut events);
        assert_eq!(
            events,
            [
                Event::FocusRequest {
                    character: "雪".into(),
                    seq: 11
                },
                Event::Focus("old".into()),
            ]
        );
        tx.send(json!({"kind":"focus","seq":12})).unwrap();
        events.clear();
        pipe.poll(true, &mut events);
        assert!(events.is_empty());
    }

    #[test]
    fn before_hook_defers_unrelated_messages_and_ignores_late_reply() {
        let (mut pipe, tx, rx) = fixture();
        tx.send(json!({"kind":"focus","character":"A"})).unwrap();
        tx.send(json!({"kind":"before_result","id":0,"cancelled":true}))
            .unwrap();
        tx.send(json!({"kind":"before_result","id":1,"payload":{"text":"edited"}}))
            .unwrap();
        assert_eq!(
            pipe.before(json!({"text":"draft"})).unwrap(),
            Some(json!({"text":"edited"}))
        );
        assert_eq!(
            serde_json::from_slice::<Value>(&rx.recv().unwrap()).unwrap()["payload"]["text"],
            "draft"
        );
        let mut messages = Vec::new();
        pipe.poll(false, &mut messages);
        assert_eq!(messages, [Event::Focus("A".into())]);
        tx.send(json!({"kind":"before_result","id":2,"cancelled":true}))
            .unwrap();
        assert_eq!(pipe.before(json!({})).unwrap(), None);
    }
    #[test]
    fn stale_presentation_is_not_shown_and_eof_shuts_down() {
        let (mut pipe, tx, rx) = fixture();
        tx.send(json!({"kind":"compact","command":"present","character":"A","data":{"request":1,"expires_ms":1}})).unwrap();
        drop(tx);
        let mut messages = Vec::new();
        pipe.poll(true, &mut messages);
        assert_eq!(messages, [Event::Shutdown]);
        assert_eq!(
            serde_json::from_slice::<Value>(&rx.recv().unwrap()).unwrap()["data"]["code"],
            "timeout"
        );
    }

    #[test]
    fn tools_are_scoped_to_the_private_main_window_pipe() {
        let (mut pipe, tx, _) = fixture();
        let mut events = vec![];
        for compact in [true, false] {
            tx.send(json!({"kind":"tools","items":[{"id":"A"}]}))
                .unwrap();
            tx.send(json!({"kind":"tool_result","request":3,"result":"response"}))
                .unwrap();
            pipe.poll(compact, &mut events);
            if compact {
                assert!(events.is_empty())
            }
        }
        assert_eq!(
            events,
            [
                Event::PluginTools(vec![json!({"id":"A"})]),
                Event::ToolResult {
                    request: 3,
                    result: Ok(json!("response"))
                }
            ]
        );
    }
    #[test]
    fn frames_fail_closed_on_malformed_or_truncated_input() {
        for invalid in [
            b"invalid\n".to_vec(),
            b"{}".to_vec(),
            vec![b' '; MAX_FRAME + 1],
        ] {
            let (tx, _) = mpsc::sync_channel(1);
            assert!(read_frames(&invalid[..], tx).is_err());
        }
    }
}
