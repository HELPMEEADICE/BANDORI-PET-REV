use super::*;
use pet_plugin_rpc as rpc;

fn error(e: rpc::Error) -> PyErr {
    ProtocolError::new_err(e.to_string())
}

#[pyfunction]
fn encode_message<'py>(
    py: Python<'py>,
    message: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyBytes>> {
    let value = convert(message, 0, &mut (16 * rpc::MAX_MESSAGE_BYTES))?;
    let frame = py
        .detach(move || rpc::encode_message(&value))
        .map_err(error)?;
    Ok(PyBytes::new(py, &frame))
}

#[pyclass(module = "bandori_core._pet_plugin")]
struct FrameDecoder {
    #[pyo3(get)]
    max_message_bytes: usize,
    decoder: rpc::FrameDecoder,
}
#[pymethods]
impl FrameDecoder {
    #[new]
    #[pyo3(signature=(max_message_bytes=rpc::MAX_MESSAGE_BYTES))]
    fn new(max_message_bytes: usize) -> Self {
        Self {
            max_message_bytes,
            decoder: rpc::FrameDecoder::new(max_message_bytes),
        }
    }
    fn feed(&mut self, py: Python<'_>, data: &[u8]) -> PyResult<Py<PyAny>> {
        let frames = py.detach(|| self.decoder.feed(data)).map_err(error)?;
        to_python(py, Value::Array(frames))
    }
    fn finish(&self) -> PyResult<()> {
        self.decoder.finish().map_err(error)
    }
}

#[pyclass(module = "bandori_core._pet_plugin")]
struct PendingRequests(rpc::PendingRequests);
#[pymethods]
impl PendingRequests {
    #[new]
    fn new() -> Self {
        Self(Default::default())
    }
    fn begin(&mut self, id: &str, timeout_ms: u64) -> PyResult<()> {
        self.0.begin(id, timeout_ms).map_err(error)
    }
    fn complete(&mut self, id: &str) -> PyResult<bool> {
        match self.0.complete(id) {
            Err(rpc::Error::Timeout) => Ok(false),
            result => result.map_err(error),
        }
    }
    fn cancel(&mut self, id: &str) {
        self.0.cancel(id);
    }
    fn disconnect(&mut self) -> Vec<String> {
        self.0.disconnect()
    }
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("MAX_MESSAGE_BYTES", rpc::MAX_MESSAGE_BYTES)?;
    m.add("PROTOCOL_VERSION", rpc::PROTOCOL_VERSION)?;
    m.add_function(wrap_pyfunction!(encode_message, m)?)?;
    m.add_class::<FrameDecoder>()?;
    m.add_class::<PendingRequests>()
}
