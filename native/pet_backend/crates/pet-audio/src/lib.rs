mod lip_sync;

use std::collections::VecDeque;

pub use lip_sync::Pose;
use lip_sync::{LipSync, Viseme};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SampleFormat {
    Pcm16Le,
    Float32Native,
}

impl SampleFormat {
    fn bytes_per_sample(self) -> usize {
        match self {
            Self::Pcm16Le => 2,
            Self::Float32Native => 4,
        }
    }
}

struct Chunk {
    bytes: Vec<u8>,
    format: SampleFormat,
    visemes: Vec<(usize, Viseme)>,
    cursor: usize,
}

#[derive(Default)]
pub struct Playback {
    chunks: VecDeque<Chunk>,
    channels: usize,
    lip_sync: LipSync,
    playback_active: bool,
}

impl Playback {
    /// One stream layout per queue. The device adapter discards queued audio
    /// when changing sample rate or channel count.
    pub fn enqueue(
        &mut self,
        bytes: &[u8],
        format: SampleFormat,
        sample_rate: u32,
        channels: usize,
        text: Option<(&str, &str, bool)>,
    ) -> Result<bool, &'static str> {
        let frame_bytes = frame_bytes(channels, format)?;
        if sample_rate == 0 || !bytes.len().is_multiple_of(frame_bytes) {
            return Err("Invalid TTS audio frame layout");
        }
        if bytes.is_empty() {
            return Ok(false);
        }
        if !self.is_idle() && self.channels != channels {
            return Err("TTS channel count changed while audio was queued");
        }
        self.channels = channels;
        if let Some((text, language, append)) = text {
            if !append && self.is_idle() {
                self.lip_sync = LipSync::default();
            }
            self.lip_sync.prepare(text, language, append);
        }
        let frames = bytes.len() / frame_bytes;
        let visemes = match format {
            SampleFormat::Pcm16Le => self.lip_sync.allocate_stream(frames, sample_rate),
            SampleFormat::Float32Native => self.lip_sync.allocate(frames, sample_rate),
        };
        self.chunks.push_back(Chunk {
            bytes: bytes.to_vec(),
            format,
            visemes,
            cursor: 0,
        });
        self.playback_active = true;
        Ok(true)
    }

    pub fn is_idle(&self) -> bool {
        self.chunks.is_empty()
    }

    pub fn reset(&mut self) {
        *self = Self::default();
    }

    /// Fill a PortAudio float32 buffer in native byte order. Only samples
    /// copied into the requested frames advance the mouth pose.
    pub fn render(&mut self, mut output: &mut [u8], channels: usize) -> Result<(), &'static str> {
        let frame_bytes = frame_bytes(channels, SampleFormat::Float32Native)?;
        if !output.len().is_multiple_of(frame_bytes)
            || (!self.is_idle() && self.channels != channels)
        {
            return Err("Invalid TTS output layout");
        }
        while !output.is_empty() {
            let Some(chunk) = self.chunks.front_mut() else {
                break;
            };
            let sample_bytes = chunk.format.bytes_per_sample();
            let available = (chunk.bytes.len() - chunk.cursor) / sample_bytes;
            let samples = available.min(output.len() / 4);
            let end = chunk.cursor + samples * sample_bytes;
            let input = &chunk.bytes[chunk.cursor..end];
            let (written, rest) = output.split_at_mut(samples * 4);

            let mut sum_squares = 0.0_f32;
            let mut peak = 0.0_f32;
            for (sample, dest) in input
                .chunks_exact(sample_bytes)
                .zip(written.chunks_exact_mut(4))
            {
                let value = match chunk.format {
                    SampleFormat::Pcm16Le => {
                        f32::from(i16::from_le_bytes([sample[0], sample[1]])) / 32768.0
                    }
                    SampleFormat::Float32Native => f32::from_ne_bytes(sample.try_into().unwrap()),
                };
                dest.copy_from_slice(&value.to_ne_bytes());
                sum_squares += value * value;
                peak = peak.max(value.abs());
            }

            let start_frame = chunk.cursor / sample_bytes / channels;
            let frames = samples / channels;
            let probe = start_frame + frames / 2;
            let viseme_index = chunk
                .visemes
                .partition_point(|&(end_frame, _)| end_frame <= probe);
            let viseme = chunk.visemes[viseme_index].1;
            self.lip_sync
                .observe(viseme, (sum_squares / samples as f32).sqrt(), peak);

            chunk.cursor = end;
            if end == chunk.bytes.len() {
                self.chunks.pop_front();
            }
            output = rest;
        }
        output.fill(0);
        Ok(())
    }

    pub fn tick(&mut self) -> (f32, Pose, bool) {
        let (level, pose) = self.lip_sync.tick();
        if self.is_idle() && level < 0.01 {
            return (
                0.0,
                Pose::default(),
                std::mem::take(&mut self.playback_active),
            );
        }
        (level, pose, false)
    }
}

pub fn frame_bytes(channels: usize, format: SampleFormat) -> Result<usize, &'static str> {
    channels
        .checked_mul(format.bytes_per_sample())
        .filter(|&n| n > 0)
        .ok_or("Invalid TTS channel count")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stereo_callback_drains_across_chunks_and_zero_fills() {
        let mut playback = Playback::default();
        let format = SampleFormat::Pcm16Le;
        assert!(playback
            .enqueue(&[0, 128, 0, 64], format, 24_000, 2, None)
            .unwrap());
        assert!(playback
            .enqueue(&[0, 0, 0, 192], format, 24_000, 2, None)
            .unwrap());
        let mut output = [0xff; 24];
        assert!(playback.render(&mut output[..12], 2).is_err());
        assert!(playback.render(&mut output, 1).is_err());
        playback.render(&mut output, 2).unwrap();
        let expected = [-1.0_f32, 0.5, 0.0, -0.5, 0.0, 0.0];
        assert_eq!(output.as_slice(), expected.map(f32::to_ne_bytes).concat());
        assert!(playback.is_idle());
        assert!(playback.chunks.is_empty());
    }

    #[test]
    fn silence_and_invalid_frames_do_not_leave_active_mouth_state() {
        let mut playback = Playback::default();
        let format = SampleFormat::Pcm16Le;
        assert!(playback.enqueue(&[0], format, 24_000, 1, None).is_err());
        assert!(playback.is_idle());
        playback
            .enqueue(&[0, 0], format, 24_000, 1, Some(("you", "English", false)))
            .unwrap();
        playback.render(&mut [0; 4], 1).unwrap();
        let (level, Pose { open, form }, finished) = playback.tick();
        assert_eq!((level, open, form, finished), (0.0, 0.0, 0.0, true));
        assert!(!playback.tick().2);
    }

    #[test]
    fn a_new_utterance_starts_with_a_closed_mouth_before_its_first_callback() {
        let mut playback = Playback::default();
        let format = SampleFormat::Pcm16Le;
        playback
            .enqueue(&[0, 64], format, 24_000, 1, Some(("you", "English", false)))
            .unwrap();
        playback.render(&mut [0; 4], 1).unwrap();
        assert!(playback.tick().1.form < 0.0);
        playback
            .enqueue(&[0, 0], format, 24_000, 1, Some(("bee", "English", false)))
            .unwrap();
        let (_, Pose { open, form }, finished) = playback.tick();
        assert_eq!((open, form, finished), (0.0, 0.0, false));
    }
}
