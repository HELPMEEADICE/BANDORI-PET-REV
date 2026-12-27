//! One reusable v1 frame per utterance. The playback clock calls publish
//! after sampling the device, outside the real-time audio callback.
use crate::{message, Queue, Result};
use std::{fmt::Write, io};

pub struct LipFrame {
    sender: String,
    line: String,
    prefix: usize,
    encoded: Vec<u8>,
}

impl LipFrame {
    pub fn new(sender: String, character: &str) -> Self {
        let mut line = String::with_capacity(character.len() + 24);
        line.push_str("LIP\t");
        line.push_str(character);
        line.push('\t');
        Self {
            sender,
            prefix: line.len(),
            line,
            encoded: Vec::with_capacity(160),
        }
    }

    pub fn publish(&mut self, queue: &mut Queue, open: f32, form: f32) -> Result<()> {
        self.line.truncate(self.prefix);
        write!(&mut self.line, "{open:.3}\t{form:.3}").map_err(io::Error::other)?;
        message::encode_into(&mut self.encoded, &self.sender, &self.line, "", "", false)
            .map_err(io::Error::other)?;
        queue.publish(std::str::from_utf8(&self.encoded).map_err(io::Error::other)?)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pose_and_reset_reuse_buffers_and_preserve_the_unicode_v1_wire_format(
    ) -> std::result::Result<(), Box<dyn std::error::Error>> {
        let dir = tempfile::tempdir()?;
        let mut queue = Queue::create(&dir.path().join("poses"), 4, 512)?;
        let mut frame = LipFrame::new("chat-42".into(), "雪\"音");
        let storage = (frame.line.as_ptr(), frame.encoded.as_ptr());
        frame.publish(&mut queue, 0.1234, -0.625)?;
        frame.publish(&mut queue, 0., 0.)?;
        assert_eq!(storage, (frame.line.as_ptr(), frame.encoded.as_ptr()));
        let lines = queue.read()?;
        assert_eq!(lines.len(), 2);
        for (raw, expected) in lines.iter().zip(["0.123\t-0.625", "0.000\t0.000"]) {
            let msg: crate::Envelope = serde_json::from_str(raw)?;
            assert_eq!(msg.sender, "chat-42");
            assert_eq!(msg.line, format!("LIP\t雪\"音\t{expected}"));
            assert!(!msg.reliable);
        }
        Ok(())
    }
}
