//! Live ASR input. The PortAudio callback only fills a bounded mono ring.
//! The recording thread converts to 16 kHz and delivers owned chunks.
use crate::portaudio::{Stream, PA_COMPLETE, PA_CONTINUE};
use std::ffi::{c_int, c_ulong, c_void};
use std::path::Path;
use std::slice;
use std::sync::atomic::{AtomicBool, AtomicU32, AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

const RATE: u32 = 16_000;
const PA_INPUT_OVERFLOW: c_ulong = 0x02;
const POLL: Duration = Duration::from_millis(30);

/// Capture normalized mono 16 kHz PCM. Both closures run on the calling
/// thread. Forward chunks to an inference worker without blocking here.
/// Returning true from `wait_for_stop` closes the stream and flushes its tail.
/// A stop before the first frame is successful with no chunks delivered.
///
/// # Safety
/// `library` must identify the initialized PortAudio library, which must stay
/// initialized for the duration of the call.
pub unsafe fn stream_microphone(
    library: &Path,
    max_seconds: f64,
    wait_for_stop: impl FnMut(Duration) -> bool,
    on_chunk: impl FnMut(Vec<f32>) -> Result<(), String>,
) -> Result<(), String> {
    // SAFETY: The caller provides the initialized PortAudio library.
    unsafe { stream_input(library, None, max_seconds, wait_for_stop, on_chunk) }
}

pub(crate) unsafe fn stream_input(
    library: &Path,
    input_device: Option<c_int>,
    max_seconds: f64,
    mut wait_for_stop: impl FnMut(Duration) -> bool,
    mut on_chunk: impl FnMut(Vec<f32>) -> Result<(), String>,
) -> Result<(), String> {
    if !(1.0..=300.0).contains(&max_seconds) {
        return Err("Invalid ASR recording duration".into());
    }
    let mut first_error = None;
    // Some host APIs expose only the hardware's native rate or stereo input.
    for channels in [1, 2] {
        for rate in [RATE, 48_000, 44_100] {
            if wait_for_stop(Duration::ZERO) {
                return Ok(());
            }
            let ring = Arc::new(Input::new(rate, channels, max_seconds));
            // SAFETY: The caller retains PortAudio. capture reads exactly the
            // channel count requested here, with this Arc<Input> as context.
            let opened = unsafe {
                Stream::open(
                    library,
                    rate,
                    channels as c_int,
                    0,
                    input_device,
                    capture,
                    ring.clone(),
                )
            };
            let mut stream = match opened {
                Ok(stream) => stream,
                Err(e) => {
                    first_error.get_or_insert(e);
                    continue;
                }
            };
            let mut converter = (rate != RATE).then(|| Downsample::new(rate));
            let mut deliver = |end| -> Result<(), String> {
                let mut samples = ring.drain()?;
                if let Some(converter) = &mut converter {
                    samples = converter.convert(&samples, end);
                }
                if !samples.is_empty() {
                    on_chunk(samples)?;
                }
                Ok(())
            };
            if wait_for_stop(Duration::ZERO) {
                return Ok(());
            }
            stream.start()?;
            let deadline = Instant::now() + Duration::from_secs_f64(max_seconds);
            loop {
                let active = stream.is_active()?;
                deliver(false)?;
                if ring.written.load(Ordering::Acquire) == ring.limit {
                    break;
                }
                if !active {
                    return Err("The microphone stopped during recording".into());
                }
                let remaining = deadline.saturating_duration_since(Instant::now());
                if remaining.is_zero() || wait_for_stop(remaining.min(POLL)) {
                    break;
                }
            }
            // Close before the final drain so no late callback can race it.
            stream.into_context()?;
            return deliver(true);
        }
    }
    Err(first_error.unwrap_or_else(|| "Cannot open the microphone".into()))
}

// One second of headroom. The producer publishes complete blocks via
// 'written', and only reuses cells the consumer released via 'read'.
struct Input {
    samples: Box<[AtomicU32]>,
    channels: usize,
    limit: usize,
    written: AtomicUsize,
    read: AtomicUsize,
    overflow: AtomicBool,
}

impl Input {
    fn new(rate: u32, channels: usize, seconds: f64) -> Self {
        Self {
            samples: (0..rate).map(|_| AtomicU32::default()).collect(),
            channels,
            limit: (seconds * f64::from(rate)) as usize,
            written: AtomicUsize::default(),
            read: AtomicUsize::default(),
            overflow: AtomicBool::default(),
        }
    }

    fn push(&self, input: &[f32]) -> c_int {
        let start = self.written.load(Ordering::Relaxed);
        let frames = (input.len() / self.channels).min(self.limit - start);
        let end = start + frames;
        if end - self.read.load(Ordering::Acquire) > self.samples.len() {
            self.overflow.store(true, Ordering::Release);
            return PA_COMPLETE;
        }
        for (i, frame) in (start..end).zip(input.chunks_exact(self.channels)) {
            let sample = frame.iter().sum::<f32>() / self.channels as f32;
            let value = if sample.is_finite() {
                sample.clamp(-1., 1.)
            } else {
                0.
            };
            self.samples[i % self.samples.len()].store(value.to_bits(), Ordering::Relaxed);
        }
        self.written.store(end, Ordering::Release);
        if end == self.limit {
            PA_COMPLETE
        } else {
            PA_CONTINUE
        }
    }

    fn drain(&self) -> Result<Vec<f32>, String> {
        if self.overflow.load(Ordering::Acquire) {
            return Err("Microphone input overflow. Please record again.".into());
        }
        let start = self.read.load(Ordering::Relaxed);
        let end = self.written.load(Ordering::Acquire);
        let chunk = (start..end)
            .map(|i| f32::from_bits(self.samples[i % self.samples.len()].load(Ordering::Relaxed)))
            .collect();
        self.read.store(end, Ordering::Release);
        Ok(chunk)
    }
}

unsafe extern "C" fn capture(
    input: *const c_void,
    _output: *mut c_void,
    frames: c_ulong,
    _time: *const c_void,
    status: c_ulong,
    context: *mut c_void,
) -> c_int {
    // SAFETY: PortAudio retains the stream context and serializes callbacks.
    let ring = unsafe { &*context.cast::<Arc<Input>>() };
    if status & PA_INPUT_OVERFLOW != 0 {
        ring.overflow.store(true, Ordering::Release);
        return PA_COMPLETE;
    }
    if input.is_null() || frames == 0 {
        return PA_CONTINUE;
    }
    // SAFETY: The stream supplies interleaved float32 samples for all frames.
    let samples =
        unsafe { slice::from_raw_parts(input.cast::<f32>(), frames as usize * ring.channels) };
    ring.push(samples)
}

// The two hardware fallback rates and 16 kHz are multiples of 100 Hz.
// Advance by an exact rational number of input frames per output sample
// and retain the filter history across callbacks, avoiding drift or clicks.
const PHASES: usize = RATE as usize / 100;
const TAPS: usize = 96;
struct Downsample {
    weights: Vec<[f32; TAPS]>,
    step: usize,
    position: usize,
    buffer: Vec<f32>,
}

impl Downsample {
    fn new(rate: u32) -> Self {
        use std::f64::consts::PI;
        // A Hann-windowed low pass at 7.2 kHz suppresses aliasing into speech.
        let weights = (0..PHASES)
            .map(|phase| {
                let mut taps = std::array::from_fn(|i| {
                    let t = (i + 1) as f64 - (TAPS / 2) as f64 - phase as f64 / PHASES as f64;
                    let x = 2. * PI * 7200. * t / f64::from(rate);
                    let sinc = if x == 0. { 1. } else { x.sin() / x };
                    (sinc * (1. + (2. * PI * t / TAPS as f64).cos())) as f32
                });
                let gain = taps.iter().sum::<f32>();
                for tap in &mut taps {
                    *tap /= gain;
                }
                taps
            })
            .collect();
        Self {
            weights,
            step: rate as usize / 100,
            position: 0,
            buffer: vec![0.; TAPS / 2 - 1],
        }
    }

    fn convert(&mut self, samples: &[f32], end: bool) -> Vec<f32> {
        self.buffer.extend_from_slice(samples);
        if end {
            self.buffer.extend([0.; TAPS / 2]);
        }
        let mut out = Vec::with_capacity(self.buffer.len() * PHASES / self.step + 1);
        while self.position / PHASES + TAPS <= self.buffer.len() {
            let window = &self.buffer[self.position / PHASES..];
            let taps = &self.weights[self.position % PHASES];
            let value = window.iter().zip(taps).map(|(x, w)| x * w).sum::<f32>();
            out.push(value.clamp(-1., 1.));
            self.position += self.step;
        }
        self.buffer.drain(..self.position / PHASES);
        self.position %= PHASES;
        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::ptr;

    #[test]
    fn ring_wraps_and_trims_last_stereo_callback_at_duration_limit() {
        let ring = Input::new(3, 2, 2.);
        assert_eq!(ring.push(&[0., 1., -1., -2.]), PA_CONTINUE);
        assert_eq!(ring.drain().unwrap(), [0.5, -1.]);
        assert_eq!(ring.push(&[f32::NAN, 0., 2., 2., 0., -0.5]), PA_CONTINUE);
        assert_eq!(ring.drain().unwrap(), [0., 1., -0.25]);
        assert_eq!(ring.push(&[0., 0., 1., 1.]), PA_COMPLETE);
        assert_eq!(ring.drain().unwrap(), [0.]);
        assert!(ring.drain().unwrap().is_empty());
    }

    #[test]
    fn both_portaudio_and_local_overflow_fail_the_recording() {
        let ring = Input::new(2, 1, 2.);
        assert_eq!(ring.push(&[0.1, 0.2]), PA_CONTINUE);
        assert_eq!(ring.push(&[0.3]), PA_COMPLETE);
        assert!(ring.drain().is_err());

        let mut mic = Arc::new(Input::new(RATE, 1, 1.));
        // SAFETY: Same Arc<Input> layout as a stream callback, with no frames.
        let status = unsafe {
            capture(
                ptr::null(),
                ptr::null_mut(),
                0,
                ptr::null(),
                PA_INPUT_OVERFLOW,
                ptr::from_mut(&mut mic).cast(),
            )
        };
        assert_eq!(status, PA_COMPLETE);
        assert!(mic.drain().is_err());
    }

    #[test]
    fn downsampling_is_independent_of_chunk_sizes_and_flushes_tail_once() {
        for rate in [44_100, 48_000] {
            let mut signal = vec![0.25; rate as usize + 1];
            *signal.last_mut().unwrap() = 1.;
            let mut converter = Downsample::new(rate);
            let mut output = Vec::new();
            for part in signal.chunks(257) {
                output.extend(converter.convert(part, false));
            }
            assert!(output.len() < RATE as usize);
            output.extend(converter.convert(&[], true));
            assert_eq!(output.len(), RATE as usize + 1);
            assert_eq!(output, Downsample::new(rate).convert(&signal, true));
            assert!(output[32..output.len() - 32]
                .iter()
                .all(|v| (v - 0.25).abs() < 0.00001));
            assert!(*output.last().unwrap() > 0.3);
            assert!(Downsample::new(rate).convert(&[], true).is_empty());
        }
    }

    #[test]
    fn high_frequency_tone_does_not_alias_into_speech() {
        for rate in [44_100, 48_000] {
            let tone: Vec<_> = (0..rate / 10)
                .map(|i| {
                    (std::f64::consts::TAU * 12_000. * f64::from(i) / f64::from(rate)).sin() as f32
                })
                .collect();
            let output = Downsample::new(rate).convert(&tone, true);
            assert!(output[32..output.len() - 32]
                .iter()
                .all(|v| v.abs() < 0.001));
        }
    }
}
