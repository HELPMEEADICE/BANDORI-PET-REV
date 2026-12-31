mod settings;
use pet_llm::{runtime, Cancel, Decoder, Delta, Event, Output, Request, Stream};
use pet_python_json::{from_python, to_python};
use pyo3::{
    exceptions::{PyRuntimeError, PyValueError},
    prelude::*,
};
use serde_json::{json, Value};
use std::{collections::HashMap, sync::Mutex, time::Duration};

#[pyclass(frozen)]
struct Handle {
    #[pyo3(get)]
    id: u64,
    cancel: Cancel,
    stream: Mutex<Option<Stream>>,
}

fn metadata(out: &Output) -> Value {
    json!({"calls":out.calls.values().map(|c|c.chat_json()).collect::<Vec<_>>(),
        "usage":out.usage,"id":out.response_id,"finish_reason":out.finish_reason,"complete":out.complete})
}
type Batch = Vec<(String, String)>;
fn pairs(d: Vec<Delta>) -> Batch {
    d.into_iter().map(|d| (d.text, d.reasoning)).collect()
}

#[pymethods]
impl Handle {
    fn close(&self) {
        self.cancel.cancel()
    }
    fn receive(&self, py: Python<'_>) -> PyResult<(&'static str, Py<PyAny>)> {
        let event = py
            .detach(|| {
                let mut rx = self.stream.try_lock().map_err(|_| "Concurrent receive")?;
                let Some(stream) = rx.as_mut() else {
                    return Ok(None);
                };
                Ok::<_, String>(runtime()?.block_on(stream.recv()))
            })
            .map_err(PyRuntimeError::new_err)?;
        if self.cancel.cancelled() && event.is_some() {
            // Cancellation can race the return from detach after Rust dequeued a delta.
            self.stream
                .lock()
                .map_err(|_| PyRuntimeError::new_err("LLM stream unavailable"))?
                .take();
            return Ok(("cancelled", py.None()));
        }
        Ok(match event {
            Some(Event::Deltas(d)) => ("delta", pairs(d).into_pyobject(py)?.into_any().unbind()),
            Some(Event::Finished(out)) => ("finished", to_python(py, metadata(&out))?),
            Some(Event::Json(v)) => ("json", to_python(py, v)?),
            Some(Event::Http(code, hint)) => {
                ("http", (code, hint).into_pyobject(py)?.into_any().unbind())
            }
            Some(Event::Error(msg)) => return Err(PyRuntimeError::new_err(msg)),
            Some(Event::Cancelled) => ("cancelled", py.None()),
            None => ("end", py.None()),
        })
    }
}

#[pyfunction]
fn start(
    py: Python<'_>,
    url: &str,
    headers: HashMap<String, String>,
    body: &Bound<'_, PyAny>,
    timeout: f64,
) -> PyResult<Handle> {
    let body = if body.is_none() {
        None
    } else {
        Some(from_python(body)?)
    };
    if !(0.001..=86400.).contains(&timeout) {
        return Err(PyValueError::new_err("Invalid timeout"));
    }
    let stream = py
        .detach(move || {
            let mut req = Request::new(url, body)?;
            req.headers = headers;
            req.first = Duration::from_secs_f64(timeout);
            req.idle = req.first;
            if !req.stream {
                req.total = req.first;
            }
            req.start()
        })
        .map_err(PyRuntimeError::new_err)?;
    Ok(Handle {
        id: stream.id,
        cancel: stream.cancel.clone(),
        stream: Mutex::new(Some(stream)),
    })
}

/// Replay injected byte streams through the same protocol implementation.
#[pyclass]
#[derive(Default)]
struct Replay(Decoder);
#[pymethods]
impl Replay {
    #[new]
    fn new() -> Self {
        Self::default()
    }
    #[pyo3(signature=(data,finish,snapshot=false))]
    fn feed(
        &mut self,
        py: Python<'_>,
        data: &[u8],
        finish: bool,
        snapshot: bool,
    ) -> PyResult<(Batch, Py<PyAny>)> {
        let batch = py
            .detach(|| {
                let mut d = self.0.feed(data)?;
                if finish {
                    d.extend(self.0.finish()?);
                }
                Ok::<_, String>(pairs(d))
            })
            .map_err(PyRuntimeError::new_err)?;
        let meta = if finish || snapshot {
            to_python(py, metadata(&self.0.output))?
        } else {
            py.None()
        };
        Ok((batch, meta))
    }
}
#[pyfunction]
fn responses_input(py: Python<'_>, messages: &Bound<'_, PyAny>) -> PyResult<(String, Py<PyAny>)> {
    let Value::Array(messages) = from_python(messages)? else {
        return Err(PyValueError::new_err("Expected messages"));
    };
    let (rules, items) = py.detach(|| pet_llm::responses_input(messages));
    Ok((rules, to_python(py, Value::Array(items))?))
}

#[pyfunction]
fn api_url(url: &str, mode: &str) -> PyResult<String> {
    pet_llm::api_url(url, mode)
        .map(|u| u.into())
        .map_err(PyValueError::new_err)
}
#[pymodule]
fn _pet_llm(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("BACKEND", "rust-pet-llm")?;
    settings::register(m)?;
    m.add_function(wrap_pyfunction!(start, m)?)?;
    m.add_function(wrap_pyfunction!(api_url, m)?)?;
    m.add_function(wrap_pyfunction!(responses_input, m)?)?;
    m.add_class::<Handle>()?;
    m.add_class::<Replay>()
}
