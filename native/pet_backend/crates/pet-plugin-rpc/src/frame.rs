use crate::{validate, Error, MAX_MESSAGE_BYTES};
use serde_json::Value;
use std::io::{self, Read, Write};

fn size(header: [u8; 4], limit: usize) -> Result<usize, Error> {
    let n = u32::from_be_bytes(header) as usize;
    if (1..=limit).contains(&n) {
        Ok(n)
    } else {
        Err(Error::Size)
    }
}

/// Blocking worker transport. Retain encoded bytes for deferred guest calls.
pub fn read_frame(stream: &mut impl Read) -> Result<Vec<u8>, Error> {
    let mut header = [0; 4];
    stream.read_exact(&mut header)?;
    let mut payload = vec![0; size(header, MAX_MESSAGE_BYTES)?];
    stream.read_exact(&mut payload)?;
    Ok(payload)
}

pub fn write_frame(stream: &mut impl Write, message: &Value) -> Result<(), Error> {
    stream.write_all(&encode_message(message)?)?;
    Ok(())
}

/// Decode a payload without the four-byte header. Never include payloads in errors.
pub fn decode(payload: &[u8]) -> Result<Value, Error> {
    if payload.is_empty() || payload.len() > MAX_MESSAGE_BYTES {
        return Err(Error::Size);
    }
    let message = serde_json::from_slice(payload).map_err(|e| Error::Json {
        line: e.line(),
        column: e.column(),
    })?;
    validate(&message)?;
    Ok(message)
}

#[derive(Default)]
pub struct FrameEncoder(Vec<u8>);

struct Limited<'a>(&'a mut Vec<u8>);

impl Write for Limited<'_> {
    fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
        if bytes.len() > (4 + MAX_MESSAGE_BYTES) - self.0.len() {
            return Err(io::Error::other(Error::Oversized));
        }
        self.0.extend_from_slice(bytes);
        Ok(bytes.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

impl FrameEncoder {
    /// Reuse the frame allocation for sequential writes to a single stream.
    pub fn encode(&mut self, message: &Value) -> Result<&[u8], Error> {
        self.0.clear();
        self.0.extend_from_slice(&[0; 4]);
        serde_json::to_writer(Limited(&mut self.0), message).map_err(|_| Error::Oversized)?;
        let n = (self.0.len() - 4) as u32;
        self.0[..4].copy_from_slice(&n.to_be_bytes());
        Ok(&self.0)
    }
}

pub fn encode_message(message: &Value) -> Result<Vec<u8>, Error> {
    let mut encoder = FrameEncoder::default();
    encoder.encode(message)?;
    Ok(encoder.0)
}

/// One incremental stream. A framing violation permanently poisons the decoder.
/// Complete payloads are parsed directly; only split frames need a scratch copy.
pub struct FrameDecoder {
    limit: usize,
    header: [u8; 4],
    filled: usize,
    remaining: usize,
    scratch: Vec<u8>,
    failed: bool,
}

impl Default for FrameDecoder {
    fn default() -> Self {
        Self::new(MAX_MESSAGE_BYTES)
    }
}

impl FrameDecoder {
    pub fn new(limit: usize) -> Self {
        Self {
            limit: limit.min(MAX_MESSAGE_BYTES),
            header: [0; 4],
            filled: 0,
            remaining: 0,
            scratch: Vec::new(),
            failed: false,
        }
    }

    pub fn feed(&mut self, mut data: &[u8]) -> Result<Vec<Value>, Error> {
        if self.failed {
            return Err(Error::Disconnected);
        }
        self.failed = true;
        let mut messages = Vec::new();
        while !data.is_empty() {
            if self.remaining == 0 {
                let n = data.len().min(4 - self.filled);
                self.header[self.filled..self.filled + n].copy_from_slice(&data[..n]);
                self.filled += n;
                data = &data[n..];
                if self.filled < 4 {
                    break;
                }
                self.remaining = size(self.header, self.limit)?;
                self.filled = 0;
            }
            let n = self.remaining.min(data.len());
            let (chunk, tail) = data.split_at(n);
            data = tail;
            self.remaining -= n;
            if self.remaining == 0 && self.scratch.is_empty() {
                messages.push(decode(chunk)?);
            } else {
                self.scratch.extend_from_slice(chunk);
                if self.remaining == 0 {
                    messages.push(decode(&self.scratch)?);
                    self.scratch.clear();
                }
            }
        }
        self.failed = false;
        Ok(messages)
    }

    pub fn finish(&self) -> Result<(), Error> {
        if self.failed {
            Err(Error::Disconnected)
        } else if self.filled > 0 || self.remaining > 0 {
            Err(Error::Truncated)
        } else {
            Ok(())
        }
    }
}
