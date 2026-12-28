//! Incremental event-stream decoder for Streamable HTTP POST responses.
//! The caller matches IDs and can stop as soon as a response arrives.
use crate::codec::{append, parse_json, MAX_MESSAGE};
use crate::{Error, Result};
use bytes::{Buf, BytesMut};
use memchr::memchr2;
use serde_json::Value;

#[derive(Default)]
pub struct Decoder {
    buf: BytesMut,
    scan: usize,
    after_cr: bool,
    started: bool,
    data: Option<BytesMut>,
}

impl Decoder {
    pub fn feed(&mut self, bytes: &[u8]) -> Result<()> {
        append(&mut self.buf, bytes)
    }

    fn line(&mut self, mut bytes: BytesMut) -> Result<Option<Value>> {
        if !self.started {
            self.started = true;
            if bytes.starts_with(b"\xef\xbb\xbf") {
                bytes.advance(3);
            }
        }
        if bytes.is_empty() {
            // Complete malformed events and historical [DONE] markers
            // are skippable. Do not lose the next event in this read.
            return Ok(self.data.take().and_then(|data| parse_json(&data).ok()));
        }
        if bytes.starts_with(b"data:") {
            bytes.advance(5);
            if bytes.starts_with(b" ") {
                bytes.advance(1);
            }
        } else if &bytes[..] == b"data" {
            bytes.clear();
        } else {
            return Ok(None); // comment heartbeat, event, id, retry or extension
        }
        if self.data.as_ref().map_or(0, |data| data.len() + 1) + bytes.len() > MAX_MESSAGE {
            return Err(Error::Protocol("MCP SSE event too large"));
        }
        if let Some(data) = &mut self.data {
            data.extend_from_slice(b"\n");
            data.extend_from_slice(&bytes);
        } else {
            // Single-line events retain the input slice until the blank line.
            self.data = Some(bytes);
        }
        Ok(None)
    }

    pub fn next_message(&mut self) -> Result<Option<Value>> {
        while !self.buf.is_empty() {
            if std::mem::take(&mut self.after_cr) && self.buf[0] == b'\n' {
                self.buf.advance(1);
                continue;
            }
            let end = memchr2(b'\r', b'\n', &self.buf[self.scan..]).map(|n| self.scan + n);
            if end.unwrap_or(self.buf.len()) > MAX_MESSAGE + 6 {
                return Err(Error::Protocol("MCP SSE line too large"));
            }
            let Some(end) = end else {
                self.scan = self.buf.len();
                return Ok(None);
            };
            self.after_cr = self.buf[end] == b'\r';
            self.scan = 0;
            let mut line = self.buf.split_to(end + 1);
            line.truncate(end);
            if let Some(message) = self.line(line)? {
                return Ok(Some(message));
            }
        }
        Ok(None)
    }

    /// Legacy servers may close immediately after their final JSON payload
    /// without sending the blank line terminating an event.
    pub fn finish(&mut self) -> Result<Option<Value>> {
        if let Some(message) = self.next_message()? {
            return Ok(Some(message));
        }
        if !self.buf.is_empty() {
            let line = self.buf.split();
            self.scan = 0;
            if let Some(message) = self.line(line)? {
                return Ok(Some(message));
            }
        }
        self.data.take().map(|data| parse_json(&data)).transpose()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn fragmented_events_and_final_message() {
        for sep in ["\n", "\r\n", "\r"] {
            let payload = [
                "\u{feff}:keepalive",
                "retry: 1000",
                "data: [DONE]",
                "",
                "data: bad",
                "",
                "event: message",
                "data:{\"method\":\"progress\"}",
                "",
                "id: 7",
                "data: {\"id\":7,",
                "data: \"result\":\"中文 日本語🐾\"}",
                "",
                "data: {\"id\":8}",
            ]
            .join(sep);
            for size in [1, 37, 4096] {
                let mut decoder = Decoder::default();
                let mut messages = Vec::new();
                for chunk in payload.as_bytes().chunks(size) {
                    decoder.feed(chunk).unwrap();
                    while let Some(message) = decoder.next_message().unwrap() {
                        messages.push(message);
                    }
                }
                assert_eq!(
                    messages,
                    [
                        json!({"method":"progress"}),
                        json!({"id":7,"result":"中文 日本語🐾"})
                    ]
                );
                assert_eq!(decoder.finish().unwrap(), Some(json!({"id":8})));
                assert_eq!(decoder.finish().unwrap(), None);
            }
        }
    }

    #[test]
    fn event_budget_spans_all_data_fields() {
        let mut decoder = Decoder::default();
        let line = format!("data:{}\n", "x".repeat(32767));
        for _ in 0..MAX_MESSAGE / 32768 {
            decoder.feed(line.as_bytes()).unwrap();
            assert_eq!(decoder.next_message().unwrap(), None);
        }
        decoder.feed(b"data:x\n").unwrap();
        assert!(decoder.next_message().is_err());
    }

    #[test]
    fn truncated_event_is_not_a_response() {
        let mut decoder = Decoder::default();
        decoder.feed(b"data: {\"id\":7").unwrap();
        assert_eq!(decoder.next_message().unwrap(), None);
        assert!(decoder.finish().is_err());
    }
}
