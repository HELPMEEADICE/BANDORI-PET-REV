//! MCP stdio is newline-delimited UTF-8. Also accept legacy Content-Length
//! frames, counting bytes rather than characters and retaining partial headers.
use crate::{Error, Result};
use bytes::{Buf, BytesMut};
use memchr::memchr;
use serde_json::Value;

pub const MAX_MESSAGE: usize = 64 * 1024 * 1024;
const MAX_HEADER: usize = 8 * 1024;
const LENGTH: &[u8] = b"content-length:";

// Leave room for the read containing the frame terminator and the start of
// another message. Callers drain next_message between reads.
pub(crate) fn append(buf: &mut BytesMut, bytes: &[u8]) -> Result<()> {
    const CAP: usize = MAX_MESSAGE + MAX_HEADER + 128 * 1024;
    if bytes.len() > CAP - buf.len() {
        return Err(Error::Protocol("MCP receive buffer limit exceeded"));
    }
    buf.extend_from_slice(bytes);
    Ok(())
}

pub fn parse_json(bytes: &[u8]) -> Result<Value> {
    if bytes.len() > MAX_MESSAGE {
        return Err(Error::Protocol("MCP message too large"));
    }
    serde_json::from_slice(bytes).map_err(|_| Error::Protocol("Invalid MCP JSON"))
}

#[derive(Default)]
pub struct Decoder {
    buf: BytesMut,
    scan: usize,
    line_start: usize,
    length: Option<usize>,
    body_start: Option<usize>,
}

/// The server replies to invalid JSON frames. The client tolerates stray
/// non-JSON lines from third-party servers as long as framing is intact.
pub enum Frame {
    Message(Value),
    InvalidJson,
}

impl Decoder {
    pub fn feed(&mut self, bytes: &[u8]) -> Result<()> {
        append(&mut self.buf, bytes)
    }

    pub fn remaining(&self) -> &[u8] {
        &self.buf
    }

    fn advance(&mut self, n: usize) {
        self.buf.advance(n);
        // Do not retain a large allocation across the lifetime of a client.
        if self.buf.is_empty() && n + self.buf.capacity() > 1024 * 1024 {
            self.buf = BytesMut::new();
        }
        self.scan = 0;
        self.line_start = 0;
        self.length = None;
        self.body_start = None;
    }

    /// Skip invalid JSON only when the next frame boundary is known.
    /// A malformed length makes it unsafe to resynchronize the stream.
    pub fn next_message(&mut self) -> Result<Option<Value>> {
        loop {
            match self.next_frame()? {
                Some(Frame::Message(value)) => return Ok(Some(value)),
                Some(Frame::InvalidJson) => continue,
                None => return Ok(None),
            }
        }
    }

    pub fn next_frame(&mut self) -> Result<Option<Frame>> {
        loop {
            if let (Some(start), Some(len)) = (self.body_start, self.length) {
                let end = start + len;
                let Some(payload) = self.buf.get(start..end) else {
                    return Ok(None);
                };
                let message = parse_frame(payload);
                self.advance(end);
                if let Some(message) = message {
                    return Ok(Some(message));
                }
                continue;
            }

            let header = self.length.is_some()
                || self
                    .buf
                    .get(..LENGTH.len())
                    .is_some_and(|key| key.eq_ignore_ascii_case(LENGTH));
            let lf = memchr(b'\n', &self.buf[self.scan..]).map(|n| self.scan + n);
            let end = lf.unwrap_or(self.buf.len());
            if header && end >= MAX_HEADER {
                return Err(Error::Protocol("MCP header too large"));
            }
            let line = &self.buf[self.line_start..end];
            let line = line.strip_suffix(b"\r").unwrap_or(line);
            if line.len() > MAX_MESSAGE {
                return Err(Error::Protocol("MCP message too large"));
            }
            if lf.is_none() {
                self.scan = end;
                return Ok(None);
            }
            if header {
                if line.is_empty() {
                    self.body_start = Some(end + 1);
                } else {
                    let Some(colon) = memchr(b':', line) else {
                        return Err(Error::Protocol("Invalid MCP header"));
                    };
                    if line[..colon]
                        .trim_ascii()
                        .eq_ignore_ascii_case(b"content-length")
                    {
                        if self.length.is_some() {
                            return Err(Error::Protocol("Duplicate MCP Content-Length"));
                        }
                        self.length = Some(parse_length(line[colon + 1..].trim_ascii())?);
                    }
                }
                self.line_start = end + 1;
                self.scan = self.line_start;
            } else {
                let message = parse_frame(line);
                self.advance(end + 1);
                if let Some(message) = message {
                    return Ok(Some(message));
                }
            }
        }
    }

    pub fn finish(&mut self) -> Result<Option<Value>> {
        let message = self.next_message()?;
        if message.is_none() && !self.buf.is_empty() {
            return Err(Error::Protocol("Truncated MCP stdio frame"));
        }
        Ok(message)
    }
}

fn parse_frame(raw: &[u8]) -> Option<Frame> {
    if raw.trim_ascii().is_empty() {
        return None;
    }
    Some(parse_json(raw).map_or(Frame::InvalidJson, Frame::Message))
}

fn parse_length(raw: &[u8]) -> Result<usize> {
    if !raw.iter().all(u8::is_ascii_digit) {
        return Err(Error::Protocol("Invalid MCP Content-Length"));
    }
    std::str::from_utf8(raw)
        .ok()
        .and_then(|s| s.parse::<usize>().ok())
        .filter(|&len| len <= MAX_MESSAGE)
        .ok_or(Error::Protocol("Invalid MCP Content-Length"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn mixed_frames_survive_fragmentation_and_corrupt_json() {
        let message = json!({"id":1,"result":"日本語 🐾 中文".repeat(512)});
        let body = message.to_string();
        let bytes = format!(
            " \r\n\nnot JSON\n{body}\r\nContent-Length: 0\n\ncontent-length: 2\r\n\r\nxxContent-Length: {}\r\nX: y\r\n\r\n{body}{body}\n",
            body.len()
        );
        for size in [1, 37, 4096, bytes.len(), 0] {
            let mut decoder = Decoder::default();
            let mut remaining = bytes.as_bytes();
            let mut count = 0;
            let mut seed = 47_u32;
            while !remaining.is_empty() {
                seed = seed.wrapping_mul(1664525).wrapping_add(1013904223);
                let n = if size == 0 {
                    (seed % 997 + 1) as usize
                } else {
                    size
                };
                let (chunk, tail) = remaining.split_at(n.min(remaining.len()));
                decoder.feed(chunk).unwrap();
                while let Some(value) = decoder.next_message().unwrap() {
                    assert_eq!(message, value);
                    count += 1;
                }
                remaining = tail;
            }
            assert_eq!(count, 3);
            assert_eq!(decoder.finish().unwrap(), None);
        }
    }

    #[test]
    fn incomplete_frames_are_retained_until_eof() {
        for bytes in [
            b"Content-Length: 2\n".as_slice(),
            b"content-length: 2\r\n\r\n{",
            b"{",
        ] {
            let mut decoder = Decoder::default();
            decoder.feed(bytes).unwrap();
            assert_eq!(decoder.next_message().unwrap(), None);
            assert_eq!(decoder.remaining(), bytes);
            assert!(decoder.finish().is_err());
        }
    }

    #[test]
    fn invalid_lengths_are_fatal() {
        for length in [
            "",
            "-1",
            "+2",
            "1.0",
            "67108865",
            "99999999999999999999999",
            "2\nContent-Length: 2",
        ] {
            let mut decoder = Decoder::default();
            decoder
                .feed(format!("Content-Length: {length}\n\n{{}}").as_bytes())
                .unwrap();
            assert!(decoder.next_message().is_err());
        }
        assert_eq!(parse_length(b"67108864").unwrap(), MAX_MESSAGE);
        let mut decoder = Decoder::default();
        decoder.feed(b"Content-Length: 2\nX: ").unwrap();
        decoder.feed(&[b'a'; MAX_HEADER]).unwrap();
        assert!(decoder.next_message().is_err());
    }

    #[test]
    fn long_unterminated_line_cannot_grow_without_bound() {
        let mut decoder = Decoder::default();
        let chunk = [b'a'; 16384];
        for _ in 0..MAX_MESSAGE / chunk.len() {
            decoder.feed(&chunk).unwrap();
            assert_eq!(decoder.next_message().unwrap(), None);
        }
        decoder.feed(b"x").unwrap();
        assert!(decoder.next_message().is_err());
    }
}
