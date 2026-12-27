mod lip;

use lip::{LipClock, Output};
use pet_audio::{
    frame_bytes, record_microphone, DecodedAudio, Playback, PlaybackPacket, SampleFormat,
    SndFileApi,
};
use pyo3::{
    exceptions::{PyRuntimeError, PyValueError},
    prelude::*,
    sync::PyOnceLock,
    types::PyBytes,
};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex};

fn portaudio_path(py: Python<'_>) -> PyResult<PathBuf> {
    // Use the initialized library and platform-specific DLL selected by sounddevice.
    py.import("sounddevice")?.getattr("_libname")?.extract()
}

fn decode(py: Python<'_>, audio: &[u8]) -> PyResult<DecodedAudio> {
    // Resolve the symbols once from the exact libsndfile selected by soundfile
    // on this platform. The retained CFFI handle keeps it loaded. The decoding
    // calls and virtual file operations both run in Rust with the GIL released.
    static DECODER: PyOnceLock<(SndFileApi, Py<PyAny>)> = PyOnceLock::new();
    let (decoder, _) = DECODER.get_or_try_init(py, || -> PyResult<_> {
        let soundfile = py.import("soundfile")?;
        let ffi = soundfile.getattr("_ffi")?;
        let library = soundfile.getattr("_snd")?;
        let int = py.import("builtins")?.getattr("int")?;
        let symbols = [
            "sf_open_virtual",
            "sf_readf_float",
            "sf_close",
            "sf_error",
            "sf_strerror",
        ];
        let mut addresses = [0; 5];
        for (symbol, address) in symbols.into_iter().zip(&mut addresses) {
            let function = ffi.call_method1("addressof", (&library, symbol))?;
            let value = ffi.call_method1("cast", ("uintptr_t", function))?;
            *address = int.call1((value,))?.extract()?;
            if *address == 0 {
                return Err(PyRuntimeError::new_err(format!(
                    "Missing libsndfile symbol {symbol}"
                )));
            }
        }
        // SAFETY: The symbols come from libsndfile and the CFFI library handle
        // stays alive alongside the function table.
        Ok((
            unsafe { SndFileApi::from_addresses(addresses) },
            library.unbind(),
        ))
    })?;
    py.detach(|| decoder.decode(audio))
        .map_err(PyValueError::new_err)
}

#[pyclass(module = "bandori_core._pet_audio")]
struct NativePacket {
    packet: Option<PlaybackPacket>,
}

#[pymethods]
impl NativePacket {
    #[getter]
    fn layout(&self) -> PyResult<(u32, usize)> {
        self.packet
            .as_ref()
            .map(PlaybackPacket::layout)
            .ok_or_else(|| PyValueError::new_err("TTS packet already queued"))
    }
}

#[pyfunction]
#[pyo3(signature = (audio, pcm_sample_rate=None))]
fn prepare_playback(
    py: Python<'_>,
    audio: &[u8],
    pcm_sample_rate: Option<u32>,
) -> PyResult<Option<NativePacket>> {
    if audio.is_empty() {
        return Ok(None);
    }
    let packet = if let Some(rate) = pcm_sample_rate {
        if !audio.len().is_multiple_of(2) {
            return Err(PyValueError::new_err("Incomplete PCM16 sample"));
        }
        PlaybackPacket::pcm16(audio, rate, 1)
    } else {
        PlaybackPacket::decoded(decode(py, audio)?)
    }
    .map_err(PyValueError::new_err)?;
    Ok((!packet.is_empty()).then_some(NativePacket {
        packet: Some(packet),
    }))
}

#[pyfunction]
fn decode_pcm16<'py>(py: Python<'py>, audio: &[u8]) -> PyResult<(Bound<'py, PyBytes>, u32, usize)> {
    let DecodedAudio {
        sample_rate,
        channels,
        samples,
    } = decode(py, audio)?;
    let pcm = PyBytes::new_with(py, samples.len() * 2, |out| {
        for (sample, bytes) in samples.into_iter().zip(out.chunks_exact_mut(2)) {
            // Retain the mobile companion's truncation and full-scale convention.
            let pcm = (sample.clamp(-1.0, 1.0) * 32767.0) as i16;
            bytes.copy_from_slice(&pcm.to_le_bytes());
        }
        Ok(())
    })?;
    Ok((pcm, sample_rate, channels))
}

#[pyclass(module = "bandori_core._pet_audio")]
#[derive(Default)]
struct NativeOutput {
    output: Arc<Output>,
    clock: Option<LipClock>,
    library: Option<PathBuf>,
}

#[pymethods]
impl NativeOutput {
    #[new]
    fn new() -> Self {
        Self::default()
    }

    fn bind_lips(
        &mut self,
        py: Python<'_>,
        path: PathBuf,
        sender: String,
        character: String,
    ) -> PyResult<()> {
        if sender.is_empty() || character.is_empty() || character.contains(['\r', '\n', '\t']) {
            return Err(PyValueError::new_err("Invalid TTS lip target"));
        }
        self.reset(py);
        self.clock =
            Some(py.detach(|| LipClock::start(Arc::clone(&self.output), path, sender, character))?);
        Ok(())
    }

    #[pyo3(signature = (packet, lip_sync=None))]
    fn enqueue(
        &mut self,
        py: Python<'_>,
        mut packet: PyRefMut<'_, NativePacket>,
        lip_sync: Option<(&str, &str, bool)>,
    ) -> PyResult<bool> {
        // A drained stream can close in the worker between layout() and
        // enqueue(). Keep the initialized library path for this whole binding
        // so a subsequent packet can reopen it under the device lock.
        if self.library.is_none() {
            self.library = Some(portaudio_path(py)?);
        }
        let packet = packet
            .packet
            .take()
            .ok_or_else(|| PyValueError::new_err("TTS packet already queued"))?;
        py.detach(move || {
            let mut state = self.output.state.lock().unwrap();
            // SAFETY: sounddevice holds the initialized PortAudio library.
            let queued = unsafe {
                state
                    .device
                    .enqueue(packet, lip_sync, self.library.as_deref())
            }?;
            if queued && self.clock.is_some() {
                self.output.queued(&mut state);
            }
            Ok::<_, String>(queued)
        })
        .map_err(PyRuntimeError::new_err)
    }

    fn layout(&self, py: Python<'_>) -> Option<(u32, usize)> {
        py.detach(|| self.output.state.lock().unwrap().device.layout())
    }

    fn tick(&mut self, py: Python<'_>) -> PyResult<(f32, f32, f32, bool)> {
        if self.clock.is_some() {
            return Err(PyRuntimeError::new_err("Lip playback is clocked in Rust"));
        }
        let (level, pose, finished) = py
            .detach(|| self.output.state.lock().unwrap().device.tick())
            .map_err(PyRuntimeError::new_err)?;
        Ok((level, pose.open, pose.form, finished))
    }

    fn is_idle(&self, py: Python<'_>) -> bool {
        py.detach(|| self.output.state.lock().unwrap().device.is_idle())
    }

    fn finish_input(&self, py: Python<'_>) {
        if self.clock.is_some() {
            py.detach(|| self.output.finish_input());
        }
    }

    fn reset(&mut self, py: Python<'_>) {
        py.detach(|| {
            // Join after releasing the GIL. Drop the old target before any
            // new stream can publish, including a switch to another role.
            self.clock.take();
            *self.output.state.lock().unwrap() = lip::State::default();
            self.library = None;
        });
    }
}

#[pyclass(frozen, module = "bandori_core._pet_audio")]
#[derive(Default)]
struct NativeRecorder {
    started: AtomicBool,
    stopped: Mutex<bool>,
    wake: Condvar,
}

#[pymethods]
impl NativeRecorder {
    #[new]
    fn new() -> Self {
        Self::default()
    }

    fn request_stop(&self) {
        *self.stopped.lock().unwrap() = true;
        self.wake.notify_one();
    }

    fn record<'py>(
        &self,
        py: Python<'py>,
        sample_rate: u32,
        max_seconds: f64,
        level_changed: Py<PyAny>,
    ) -> PyResult<Option<Bound<'py, PyBytes>>> {
        if self.started.swap(true, Ordering::Relaxed) {
            return Err(PyRuntimeError::new_err(
                "ASR recorder has already been used",
            ));
        }
        let library = portaudio_path(py)?;
        let wav = py.detach(|| {
            // SAFETY: sounddevice holds the initialized PortAudio library.
            unsafe {
                record_microphone(
                    &library,
                    sample_rate,
                    max_seconds,
                    |limit| {
                        let stopped = self.stopped.lock().unwrap();
                        let (stopped, _) = self
                            .wake
                            .wait_timeout_while(stopped, limit, |stopped| !*stopped)
                            .unwrap();
                        *stopped
                    },
                    |level| Python::attach(|py| level_changed.call1(py, (level,)).map(|_| ())),
                    PyRuntimeError::new_err,
                )
            }
        })?;
        wav.map(|wav| {
            PyBytes::new_with(py, wav.len(), |output| {
                output.copy_from_slice(&wav);
                Ok(())
            })
        })
        .transpose()
    }
}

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
    module.add_class::<NativeRecorder>()?;
    module.add_class::<NativePacket>()?;
    module.add_class::<NativeOutput>()?;
    module.add_function(wrap_pyfunction!(prepare_playback, module)?)?;
    module.add_function(wrap_pyfunction!(decode_pcm16, module)?)?;
    module.add_class::<NativePlayback>()
}
