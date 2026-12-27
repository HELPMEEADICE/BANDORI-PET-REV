//! A settings test has no conversation, database, message sender or network
//! client. Only the options, controls and text events cross the parent pipes.
use crate::{Args, Result};
use chat_services::{test_microphone, VoiceEvent};
use serde_json::{json, Value};
use std::io::{self, BufRead, Read, Write};

fn line(reader: &mut impl BufRead) -> Result<String> {
    let mut frame = String::new();
    reader
        .take(4097)
        .read_line(&mut frame)
        .map_err(|e| e.to_string())?;
    if frame.len() > 4096 || !frame.ends_with('\n') {
        return Err("invalid ASR control frame".into());
    }
    Ok(frame)
}

pub(super) fn run(args: &Args) -> Result {
    let first = line(&mut io::stdin().lock())?;
    let opts: Value = serde_json::from_str(&first).map_err(|e| e.to_string())?;
    if !opts.is_object() {
        return Err("invalid ASR options".into());
    }
    let (token, events) = test_microphone(&args.base_dir, &args.data_dir, &opts);
    let control = token.clone();
    std::thread::spawn(move || {
        let mut reader = io::stdin().lock();
        while let Ok(command) = line(&mut reader) {
            if command.trim() == "stop" {
                control.finish_recording();
            } else {
                break;
            }
        }
        // Includes explicit cancellation, malformed data and parent exit.
        control.cancel();
    });

    let mut out = io::stdout().lock();
    for event in events {
        let message = match event {
            VoiceEvent::Device(text) => json!({"kind":"device","text":text}),
            VoiceEvent::Recording => json!({"kind":"recording"}),
            VoiceEvent::Transcribing => json!({"kind":"transcribing"}),
            VoiceEvent::Partial(text) => json!({"kind":"partial","text":text}),
            VoiceEvent::Transcribed(text) => json!({"kind":"final","text":text}),
            VoiceEvent::Cancelled => json!({"kind":"cancelled"}),
            VoiceEvent::Error(text) => json!({"kind":"error","text":text}),
            VoiceEvent::Done => break,
            _ => continue,
        };
        if let Err(e) = writeln!(out, "{message}").and_then(|_| out.flush()) {
            token.cancel();
            return Err(e.to_string());
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn controls_are_bounded_and_must_be_complete() {
        assert!(line(&mut &b"stop"[..]).is_err());
        assert!(line(&mut &b""[..]).is_err());
        assert!(line(&mut format!("{}\n", "a".repeat(4096)).as_bytes()).is_err());
        let mut both = &b"stop\ncancel\n"[..];
        assert_eq!(line(&mut both).unwrap(), "stop\n");
        assert_eq!(line(&mut both).unwrap(), "cancel\n");
    }
}
