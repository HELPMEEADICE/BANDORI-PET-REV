use crate::portaudio::{Stream, PA_COMPLETE, PA_CONTINUE};
use std::ffi::{c_int, c_ulong, c_void};
use std::path::Path;
use std::slice;
use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

const WAV_HEADER_SIZE: usize = 44;
const LEVEL_INTERVAL: Duration = Duration::from_millis(33);
const NO_LEVEL: u32 = u32::MAX;

struct Signals {
    level: AtomicU32,
    complete: AtomicBool,
}

struct CallbackData {
    wav: WavBuffer,
    signals: Arc<Signals>,
}

/// Record mono PCM16 WAV at the requested rate. `wait_for_stop` waits up to
/// the supplied duration and returns true when the caller has asked to stop.
/// `report_level` runs on the calling thread, never on the device callback.
///
/// # Safety
/// `library` must identify the initialized PortAudio library, which must stay
/// initialized for the duration of the call.
pub unsafe fn record_microphone<E>(
    library: &Path,
    sample_rate: u32,
    max_seconds: f64,
    mut wait_for_stop: impl FnMut(Duration) -> bool,
    mut report_level: impl FnMut(f32) -> Result<(), E>,
    device_error: impl Fn(String) -> E,
) -> Result<Option<Vec<u8>>, E> {
    if !(8_000..=192_000).contains(&sample_rate) || !(1.0..=300.0).contains(&max_seconds) {
        return Err(device_error("Invalid ASR recording limits".into()));
    }
    if wait_for_stop(Duration::ZERO) {
        return Ok(None);
    }
    let max_frames = (f64::from(sample_rate) * max_seconds).floor() as usize;
    let wav = WavBuffer::new(sample_rate, max_frames).map_err(&device_error)?;
    let signals = Arc::new(Signals {
        level: AtomicU32::new(NO_LEVEL),
        complete: AtomicBool::new(false),
    });
    let data = CallbackData {
        wav,
        signals: Arc::clone(&signals),
    };
    // SAFETY: The caller supplies the initialized PortAudio library, with a
    // mono input and a callback that understands CallbackData.
    let mut input =
        unsafe { Stream::open(library, sample_rate, 1, 0, None, capture_samples, data) }
            .map_err(&device_error)?;
    input.start().map_err(&device_error)?;
    let deadline = Instant::now() + Duration::from_secs_f64(max_seconds);
    loop {
        let level = signals.level.swap(NO_LEVEL, Ordering::Relaxed);
        if level != NO_LEVEL {
            report_level(f32::from_bits(level))?;
        }
        let active = input.is_active().map_err(&device_error)?;
        if signals.complete.load(Ordering::Acquire) {
            break;
        }
        if !active {
            return Err(device_error(
                "The microphone stopped during recording".into(),
            ));
        }
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() || wait_for_stop(remaining.min(LEVEL_INTERVAL)) {
            break;
        }
    }
    Ok(input.into_context().map_err(device_error)?.wav.finish())
}

unsafe extern "C" fn capture_samples(
    input: *const c_void,
    _output: *mut c_void,
    frames: c_ulong,
    _time: *const c_void,
    _status: c_ulong,
    data: *mut c_void,
) -> c_int {
    if input.is_null() || frames == 0 {
        return PA_CONTINUE;
    }
    // SAFETY: The stream retains the callback context and serializes callbacks.
    // PortAudio supplies one initialized float32 sample per input frame.
    let data = unsafe { &mut *data.cast::<CallbackData>() };
    let samples = unsafe { slice::from_raw_parts(input.cast::<f32>(), frames as usize) };
    if let Some(level) = data.wav.push(samples) {
        data.signals.level.store(level.to_bits(), Ordering::Relaxed);
    }
    if data.wav.is_full() {
        data.signals.complete.store(true, Ordering::Release);
        return PA_COMPLETE;
    }
    PA_CONTINUE
}

struct WavBuffer {
    bytes: Vec<u8>,
    sample_rate: u32,
    max_bytes: usize,
}

impl WavBuffer {
    fn new(sample_rate: u32, max_frames: usize) -> Result<Self, String> {
        let max_bytes = WAV_HEADER_SIZE + max_frames * 2;
        let mut bytes = Vec::new();
        bytes
            .try_reserve_exact(max_bytes)
            .map_err(|_| "Cannot allocate the ASR recording buffer".to_owned())?;
        bytes.resize(WAV_HEADER_SIZE, 0);
        Ok(Self {
            bytes,
            sample_rate,
            max_bytes,
        })
    }

    fn push(&mut self, input: &[f32]) -> Option<f32> {
        let samples = input.len().min((self.max_bytes - self.bytes.len()) / 2);
        if samples == 0 {
            return None;
        }
        let mut sum_squares = 0.0;
        for &sample in &input[..samples] {
            sum_squares += sample * sample;
            // libsndfile's integer PCM conversion floors in the PCM16 range.
            let pcm = (sample * 32768.0).floor() as i16;
            self.bytes.extend_from_slice(&pcm.to_le_bytes());
        }
        let level = (sum_squares / samples as f32).sqrt() * 8.0;
        Some(if level.is_nan() { 0.0 } else { level.min(1.0) })
    }

    fn is_full(&self) -> bool {
        self.bytes.len() == self.max_bytes
    }

    fn finish(mut self) -> Option<Vec<u8>> {
        if self.bytes.len() == WAV_HEADER_SIZE {
            return None;
        }
        // The validated rate and duration cap the payload at 115,200,000 bytes.
        let data_size = (self.bytes.len() - WAV_HEADER_SIZE) as u32;
        self.bytes[..WAV_HEADER_SIZE].copy_from_slice(
            b"RIFF\0\0\0\0WAVEfmt \x10\0\0\0\x01\0\x01\0\0\0\0\0\0\0\0\0\x02\0\x10\0data\0\0\0\0",
        );
        self.bytes[4..8].copy_from_slice(&(data_size + 36).to_le_bytes());
        self.bytes[24..28].copy_from_slice(&self.sample_rate.to_le_bytes());
        self.bytes[28..32].copy_from_slice(&(self.sample_rate * 2).to_le_bytes());
        self.bytes[40..44].copy_from_slice(&data_size.to_le_bytes());
        Some(self.bytes)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pcm16_wav_uses_mono_requested_rate_and_trims_the_last_block() {
        let mut recording = WavBuffer::new(16_000, 5).unwrap();
        recording.push(&[-1.2, -0.6, 0.5]);
        recording.push(&[1.2, -0.5 / 32768.0, 0.25]);
        assert!(recording.is_full());
        assert_eq!(recording.push(&[1.0]), None);
        let wav = recording.finish().unwrap();
        assert_eq!(
            &wav[..44],
            b"RIFF.\0\0\0WAVEfmt \x10\0\0\0\x01\0\x01\0\x80>\0\0\0}\0\0\x02\0\x10\0data\x0a\0\0\0"
        );
        let samples = wav[44..]
            .chunks_exact(2)
            .map(|s| i16::from_le_bytes(s.try_into().unwrap()))
            .collect::<Vec<_>>();
        assert_eq!(samples, [-32768, -19661, 16384, 32767, -1]);
    }

    #[test]
    fn rms_uses_original_float_samples_and_empty_capture_has_no_wav() {
        let mut recording = WavBuffer::new(48_000, 32).unwrap();
        assert_eq!(recording.push(&[]), None);
        assert_eq!(recording.push(&[0.0625, -0.0625]), Some(0.5));
        assert_eq!(recording.push(&[0.5]), Some(1.0));
        assert_eq!(recording.push(&[f32::NAN]), Some(0.0));
        assert!(WavBuffer::new(48_000, 32).unwrap().finish().is_none());
    }
}
