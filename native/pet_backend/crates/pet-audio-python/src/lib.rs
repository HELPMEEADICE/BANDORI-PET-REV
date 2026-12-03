use pet_audio::{frame_bytes, Playback, SampleFormat};
use pyo3::{exceptions::PyValueError, prelude::*, types::PyBytes};

#[pyclass(module = "bandori_core._pet_audio")]
#[derive(Default)]
struct NativePlayback {
    engine: Playback,
}

#[pymethods]
impl NativePlayback {
    #[new]
    fn new() -> Self {
        Self::default()
    }

    #[pyo3(signature = (audio, sample_rate, channels, pcm16, lip_sync = None))]
    fn enqueue(
        &mut self,
        audio: &[u8],
        sample_rate: u32,
        channels: usize,
        pcm16: bool,
        lip_sync: Option<(&str, &str, bool)>,
    ) -> PyResult<bool> {
        let format = if pcm16 {
            SampleFormat::Pcm16Le
        } else {
            SampleFormat::Float32Native
        };
        self.engine
            .enqueue(audio, format, sample_rate, channels, lip_sync)
            .map_err(PyValueError::new_err)
    }

    fn render<'py>(
        &mut self,
        py: Python<'py>,
        frames: usize,
        channels: usize,
    ) -> PyResult<Bound<'py, PyBytes>> {
        let frame_bytes =
            frame_bytes(channels, SampleFormat::Float32Native).map_err(PyValueError::new_err)?;
        let len = frames
            .checked_mul(frame_bytes)
            .ok_or_else(|| PyValueError::new_err("Invalid TTS output size"))?;
        PyBytes::new_with(py, len, |output| {
            self.engine
                .render(output, channels)
                .map_err(PyValueError::new_err)
        })
    }

    fn tick(&mut self) -> (f32, f32, f32, bool) {
        let (level, pose, finished) = self.engine.tick();
        (level, pose.open, pose.form, finished)
    }

    fn is_idle(&self) -> bool {
        self.engine.is_idle()
    }

    fn reset(&mut self) {
        self.engine.reset();
    }
}

#[pymodule]
fn _pet_audio(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("BACKEND", "rust-pet-audio")?;
    module.add_class::<NativePlayback>()
}
