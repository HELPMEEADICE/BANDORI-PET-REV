use crate::portaudio::{Stream, PA_CONTINUE};
use crate::{Playback, PlaybackPacket, Pose};
use std::ffi::{c_int, c_ulong, c_void};
use std::mem::MaybeUninit;
use std::path::Path;
use std::slice;
use std::sync::{Arc, Mutex};

struct OutputContext {
    playback: Arc<Mutex<Playback>>,
    channels: usize,
}

struct OutputStream {
    stream: Stream<OutputContext>,
    layout: (u32, usize),
}

#[derive(Default)]
pub struct DevicePlayback {
    output: Option<OutputStream>,
    playback: Arc<Mutex<Playback>>,
}

impl DevicePlayback {
    pub fn layout(&self) -> Option<(u32, usize)> {
        self.output.as_ref().map(|output| output.layout)
    }

    /// Start the device with the first packet already queued. Subsequent
    /// packets with the same layout reuse the stream and mouth state.
    ///
    /// # Safety
    /// When opening a stream, `library` must identify the initialized
    /// PortAudio library. It must stay initialized for the stream's life.
    pub unsafe fn enqueue(
        &mut self,
        packet: PlaybackPacket,
        lip_sync: Option<(&str, &str, bool)>,
        library: Option<&Path>,
    ) -> Result<bool, String> {
        if packet.is_empty() {
            return Ok(false);
        }
        let layout = packet.layout();
        if let Some(output) = &self.output {
            if output.layout != layout {
                return Err("The TTS output layout changed without resetting the stream".into());
            }
            return Ok(self
                .playback
                .lock()
                .unwrap()
                .enqueue_packet(packet, lip_sync)?);
        }
        let (rate, channels) = layout;
        let device_channels = c_int::try_from(channels).map_err(|_| "Invalid TTS channel count")?;
        let library = library.ok_or("No PortAudio library for the TTS output device")?;
        let context = OutputContext {
            playback: Arc::clone(&self.playback),
            channels,
        };
        // SAFETY: The caller supplies PortAudio, and the callback reads this
        // stream's OutputContext and writes interleaved float32 output.
        let mut stream =
            unsafe { Stream::open(library, rate, 0, device_channels, None, render, context) }?;
        self.playback
            .lock()
            .unwrap()
            .enqueue_packet(packet, lip_sync)?;
        if let Err(error) = stream.start() {
            self.discard(stream);
            return Err(error);
        }
        self.output = Some(OutputStream { stream, layout });
        Ok(true)
    }

    pub fn is_idle(&self) -> bool {
        self.playback.lock().unwrap().is_idle()
    }

    pub fn tick(&self) -> Result<(f32, Pose, bool), String> {
        if let Some(output) = &self.output {
            if !output.stream.is_active()? {
                return Err("The TTS output device stopped during playback".into());
            }
        }
        Ok(self.playback.lock().unwrap().tick())
    }

    pub fn reset(&mut self) {
        if let Some(output) = self.output.take() {
            self.discard(output.stream);
        }
    }

    fn discard(&mut self, stream: Stream<OutputContext>) {
        self.playback.lock().unwrap().reset();
        if stream.into_context().is_err() {
            // A host that failed to close may still hold the old callback.
            // Give later streams a fresh queue to keep their samples separate.
            self.playback = Arc::default();
        }
    }
}

impl Drop for DevicePlayback {
    fn drop(&mut self) {
        self.reset();
    }
}

unsafe extern "C" fn render(
    _input: *const c_void,
    output: *mut c_void,
    frames: c_ulong,
    _time: *const c_void,
    _status: c_ulong,
    context: *mut c_void,
) -> c_int {
    if output.is_null() || frames == 0 {
        return PA_CONTINUE;
    }
    // SAFETY: The PortAudio stream preserves the context, and lends a writable
    // output buffer for exactly `frames` * `channels` float32 samples.
    let context = unsafe { &*context.cast::<OutputContext>() };
    let output = unsafe {
        slice::from_raw_parts_mut(
            output.cast::<MaybeUninit<f32>>(),
            frames as usize * context.channels,
        )
    };
    if let Ok(mut playback) = context.playback.try_lock() {
        if playback.render_device(output, context.channels).is_ok() {
            return PA_CONTINUE;
        }
    }
    // Keep the audio callback responsive if a producer holds the queue lock.
    // Its pending audio stays queued for the next device period.
    output.fill(MaybeUninit::new(0.0));
    PA_CONTINUE
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::ptr;

    fn render_test<const N: usize>(context: &mut OutputContext) -> [f32; N] {
        let mut output = [MaybeUninit::<f32>::uninit(); N];
        // SAFETY: The test supplies the same buffer layout as PortAudio.
        unsafe {
            render(
                ptr::null(),
                output.as_mut_ptr().cast(),
                (N / context.channels) as c_ulong,
                ptr::null(),
                0,
                ptr::from_mut(context).cast(),
            );
        }
        output.map(|sample| unsafe { sample.assume_init() })
    }

    #[test]
    fn device_callback_preserves_visemes_across_streaming_pcm_packets() {
        let mut context = OutputContext {
            playback: Arc::default(),
            channels: 1,
        };
        let pcm = [0, 16].repeat(1200);
        for lip in [Some(("bo", "English", false)), None, None] {
            let packet = PlaybackPacket::pcm16(&pcm, 24000, 1).unwrap();
            context
                .playback
                .lock()
                .unwrap()
                .enqueue_packet(packet, lip)
                .unwrap();
        }
        let mut poses = Vec::new();
        for _ in 0..3 {
            assert_eq!(render_test::<1200>(&mut context), [0.125; 1200]);
            poses.push(context.playback.lock().unwrap().tick().1);
        }
        assert_eq!(poses[0].form, 0.0);
        assert_eq!(poses[1].form, 0.0);
        assert!(poses[2].form < -0.5);
        context.playback.lock().unwrap().reset();
        assert_eq!(render_test::<1200>(&mut context), [0.0; 1200]);
        let (level, pose, finished) = context.playback.lock().unwrap().tick();
        assert_eq!(
            (level, pose.open, pose.form, finished),
            (0.0, 0.0, 0.0, false)
        );
    }

    #[test]
    fn device_callback_leaves_pending_stereo_samples_when_queue_is_busy() {
        let mut context = OutputContext {
            playback: Arc::default(),
            channels: 2,
        };
        let packet = PlaybackPacket::decoded(crate::DecodedAudio {
            sample_rate: 48000,
            channels: 2,
            samples: vec![-1.0, 0.5],
        })
        .unwrap();
        let playback = Arc::clone(&context.playback);
        let mut guard = playback.lock().unwrap();
        guard.enqueue_packet(packet, None).unwrap();
        assert_eq!(render_test::<4>(&mut context), [0.0; 4]);
        assert!(!guard.is_idle());
        drop(guard);
        assert_eq!(render_test::<4>(&mut context), [-1.0, 0.5, 0.0, 0.0]);
        assert!(playback.lock().unwrap().is_idle());
    }
}
