mod decode;
mod lip_sync;
mod output;
mod portaudio;
mod recording;
mod streaming;

use std::collections::VecDeque;
use std::mem::MaybeUninit;

pub use decode::{DecodedAudio, SndFileApi};
pub use lip_sync::Pose;
use lip_sync::{LipSync, Viseme};
pub use output::DevicePlayback;
pub use portaudio::{AudioSession, Microphone};
pub use recording::record_microphone;
pub use streaming::stream_microphone;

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

enum Samples {
    Bytes(Vec<u8>, SampleFormat),
    Floats(Vec<f32>),
}

impl Samples {
    fn len(&self) -> usize {
        match self {
            Self::Bytes(bytes, format) => bytes.len() / format.bytes_per_sample(),
            Self::Floats(samples) => samples.len(),
        }
    }

    fn visit(&self, start: usize, end: usize, mut visit: impl FnMut(usize, f32)) {
        match self {
            Self::Bytes(bytes, SampleFormat::Pcm16Le) => {
                for (index, sample) in bytes[start * 2..end * 2].chunks_exact(2).enumerate() {
                    let value = f32::from(i16::from_le_bytes([sample[0], sample[1]])) / 32768.0;
                    visit(index, value);
                }
            }
            Self::Bytes(bytes, SampleFormat::Float32Native) => {
                for (index, sample) in bytes[start * 4..end * 4].chunks_exact(4).enumerate() {
                    visit(index, f32::from_ne_bytes(sample.try_into().unwrap()));
                }
            }
            Self::Floats(samples) => {
                for (index, &value) in samples[start..end].iter().enumerate() {
                    visit(index, value);
                }
            }
        }
    }
}

pub struct PlaybackPacket {
    samples: Samples,
    sample_rate: u32,
    channels: usize,
}

impl PlaybackPacket {
    pub fn pcm16(bytes: &[u8], sample_rate: u32, channels: usize) -> Result<Self, &'static str> {
        Self::from_bytes(bytes, SampleFormat::Pcm16Le, sample_rate, channels)
    }

    fn from_bytes(
        bytes: &[u8],
        format: SampleFormat,
        sample_rate: u32,
        channels: usize,
    ) -> Result<Self, &'static str> {
        if sample_rate == 0 || !bytes.len().is_multiple_of(frame_bytes(channels, format)?) {
            return Err("Invalid TTS audio frame layout");
        }
        Ok(Self {
            samples: Samples::Bytes(bytes.to_vec(), format),
            sample_rate,
            channels,
        })
    }

    pub fn decoded(audio: DecodedAudio) -> Result<Self, &'static str> {
        if audio.sample_rate == 0
            || audio.channels == 0
            || !audio.samples.len().is_multiple_of(audio.channels)
        {
            return Err("Invalid TTS audio frame layout");
        }
        Ok(Self {
            samples: Samples::Floats(audio.samples),
            sample_rate: audio.sample_rate,
            channels: audio.channels,
        })
    }

    pub fn layout(&self) -> (u32, usize) {
        (self.sample_rate, self.channels)
    }

    pub fn is_empty(&self) -> bool {
        self.samples.len() == 0
    }
}

struct Chunk {
    samples: Samples,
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
        self.enqueue_packet(
            PlaybackPacket::from_bytes(bytes, format, sample_rate, channels)?,
            text,
        )
    }

    fn enqueue_packet(
        &mut self,
        packet: PlaybackPacket,
        text: Option<(&str, &str, bool)>,
    ) -> Result<bool, &'static str> {
        if packet.is_empty() {
            return Ok(false);
        }
        let (sample_rate, channels) = packet.layout();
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
        let frames = packet.samples.len() / channels;
        let visemes = match packet.samples {
            Samples::Bytes(_, SampleFormat::Pcm16Le) => {
                self.lip_sync.allocate_stream(frames, sample_rate)
            }
            _ => self.lip_sync.allocate(frames, sample_rate),
        };
        self.chunks.push_back(Chunk {
            samples: packet.samples,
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

    /// Render float32 samples in native byte order for the byte-buffer API.
    pub fn render(&mut self, output: &mut [u8], channels: usize) -> Result<(), &'static str> {
        if !output.len().is_multiple_of(4) {
            return Err("Invalid TTS output layout");
        }
        self.render_samples(output.len() / 4, channels, |index, value| {
            let offset = index * 4;
            output[offset..offset + 4].copy_from_slice(&value.to_ne_bytes());
        })
    }

    fn render_device(
        &mut self,
        output: &mut [MaybeUninit<f32>],
        channels: usize,
    ) -> Result<(), &'static str> {
        self.render_samples(output.len(), channels, |index, value| {
            output[index].write(value);
        })
    }

    fn render_samples(
        &mut self,
        output_len: usize,
        channels: usize,
        mut write: impl FnMut(usize, f32),
    ) -> Result<(), &'static str> {
        if channels == 0
            || !output_len.is_multiple_of(channels)
            || (!self.is_idle() && self.channels != channels)
        {
            return Err("Invalid TTS output layout");
        }
        let mut written = 0;
        while written < output_len {
            let Some(chunk) = self.chunks.front_mut() else {
                break;
            };
            let samples = (chunk.samples.len() - chunk.cursor).min(output_len - written);

            let mut sum_squares = 0.0_f32;
            let mut peak = 0.0_f32;
            chunk
                .samples
                .visit(chunk.cursor, chunk.cursor + samples, |index, value| {
                    write(written + index, value);
                    sum_squares += value * value;
                    peak = peak.max(value.abs());
                });

            let start_frame = chunk.cursor / channels;
            let frames = samples / channels;
            let probe = start_frame + frames / 2;
            let viseme_index = chunk
                .visemes
                .partition_point(|&(end_frame, _)| end_frame <= probe);
            let viseme = chunk.visemes[viseme_index].1;
            self.lip_sync
                .observe(viseme, (sum_squares / samples as f32).sqrt(), peak);

            chunk.cursor += samples;
            if chunk.cursor == chunk.samples.len() {
                self.chunks.pop_front();
            }
            written += samples;
        }
        for index in written..output_len {
            write(index, 0.0);
        }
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
