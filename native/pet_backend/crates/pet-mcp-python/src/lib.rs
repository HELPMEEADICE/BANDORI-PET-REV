use pet_mcp::{
    codec, http,
    protocol::Id,
    runtime::{self, host},
    CancellationToken, Client, Config, Error,
};
use pet_python_json::{from_python, to_python};
use pyo3::{
    exceptions::{
        PyFileNotFoundError, PyInterruptedError, PyOSError, PyRuntimeError, PyTimeoutError,
        PyValueError,
    },
    prelude::*,
    types::PyBytes,
};
use std::{path::PathBuf, sync::Arc, time::Duration};

#[pyfunction]
fn bundled_server(
    py: Python<'_>,
    command: String,
    script: PathBuf,
    cwd: PathBuf,
    assets: PathBuf,
) -> Option<&'static str> {
    py.detach(move || pet_mcp::bundled_server(&command, &script, &cwd, &assets))
}

#[pyfunction]
fn tool_scope(value: &Bound<'_, PyAny>) -> PyResult<Option<Vec<String>>> {
    let value = from_python(value)?;
    Ok(pet_mcp::tool_scope(Some(&value))
        .map(|names| names.into_iter().map(str::to_owned).collect()))
}

#[pyfunction]
fn valid_endpoint(url: &str) -> bool {
    http::endpoint(url).is_ok()
}

fn exception(py: Python<'_>, e: Error) -> PyErr {
    match e {
        Error::Timeout(_) => PyTimeoutError::new_err(e.to_string()),
        Error::Cancelled => PyInterruptedError::new_err(e.to_string()),
        Error::Spawn(std::io::ErrorKind::NotFound) => PyFileNotFoundError::new_err(e.to_string()),
        Error::Network | Error::Http(_) | Error::Spawn(_) => PyOSError::new_err(e.to_string()),
        Error::Rpc(value) => match to_python(py, value) {
            Ok(v) => PyRuntimeError::new_err(v),
            Err(e) => e,
        },
        _ => PyRuntimeError::new_err(e.to_string()),
    }
}

#[pyclass(frozen)]
#[derive(Default)]
struct Cancel(CancellationToken);
#[pymethods]
impl Cancel {
    #[new]
    fn new() -> Self {
        Self::default()
    }
    fn cancel(&self) {
        self.0.cancel();
    }
}

#[pyclass(frozen)]
struct Handle(Arc<Client>);

#[pymethods]
impl Handle {
    #[new]
    fn new(py: Python<'_>, server: &Bound<'_, PyAny>, shared: bool) -> PyResult<Self> {
        let value = from_python(server)?;
        let config: Config = serde_json::from_value(value)
            .map_err(|_| PyValueError::new_err("Invalid MCP configuration"))?;
        py.detach(|| host()?.pool.acquire(config, shared))
            .map(Self)
            .map_err(|e| exception(py, e))
    }

    #[getter]
    fn alive(&self) -> bool {
        self.0.alive()
    }

    fn close(&self, py: Python<'_>) -> PyResult<()> {
        let rt = &host().map_err(|e| exception(py, e))?.runtime;
        py.detach(|| rt.block_on(self.0.close()));
        Ok(())
    }

    #[pyo3(signature=(method,params,event=None))]
    fn request(
        &self,
        py: Python<'_>,
        method: &str,
        params: &Bound<'_, PyAny>,
        event: Option<&Bound<'_, PyAny>>,
    ) -> PyResult<Py<PyAny>> {
        let method = match method {
            "initialize" => "initialize",
            "tools/list" => "tools/list",
            "tools/call" => "tools/call",
            _ => return Err(PyValueError::new_err("Unsupported MCP method")),
        };
        let params = from_python(params)?;
        let rt = &host().map_err(|e| exception(py, e))?.runtime;
        let native = event.and_then(|v| v.cast::<Cancel>().ok());
        let token = native.map(|v| v.get().0.clone()).unwrap_or_default();
        let mut future = std::pin::pin!(self.0.request(method, params, &token));
        let result = if let Some(event) = event.filter(|_| native.is_none()) {
            // For foreign threading.Event objects keep one pinned future on the
            // caller. Never send the event or Python callbacks to worker threads.
            loop {
                if event.call_method0("is_set")?.is_truthy()? {
                    token.cancel();
                }
                let step = py.detach(|| {
                    rt.block_on(async {
                        tokio::time::timeout(Duration::from_millis(2), &mut future)
                            .await
                            .ok()
                    })
                });
                if let Some(done) = step {
                    break done;
                }
            }
        } else {
            py.detach(|| rt.block_on(future))
        };
        to_python(py, result.map_err(|e| exception(py, e))?)
    }
}

#[pyfunction]
fn close_all(py: Python<'_>) {
    py.detach(runtime::close_all);
}

#[pyfunction]
fn extract_stdio<'py>(py: Python<'py>, data: &[u8]) -> PyResult<(Py<PyAny>, Bound<'py, PyBytes>)> {
    let mut d = codec::Decoder::default();
    let message = py
        .detach(|| {
            d.feed(data)?;
            d.next_message()
        })
        .map_err(|e| exception(py, e))?;
    Ok((
        to_python(py, message.unwrap_or_default())?,
        PyBytes::new(py, d.remaining()),
    ))
}

#[pyfunction]
#[pyo3(signature=(data,expected=None))]
fn parse_http(
    py: Python<'_>,
    data: &str,
    expected: Option<&Bound<'_, PyAny>>,
) -> PyResult<Py<PyAny>> {
    let id: Option<Id> = expected
        .map(|v| {
            serde_json::from_value(from_python(v)?)
                .map_err(|_| PyValueError::new_err("Invalid MCP request ID"))
        })
        .transpose()?;
    let message = py
        .detach(|| {
            let mut body = http::Body::default();
            match body.feed(data.as_bytes(), id.as_ref())? {
                Some(m) => Ok(m),
                None => body.finish(id.as_ref()),
            }
        })
        .map_err(|e| PyValueError::new_err(e.to_string()))?;
    to_python(py, message)
}

#[pymodule]
fn _pet_mcp(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("BACKEND", "rust-pet-mcp")?;
    m.add_class::<Handle>()?;
    m.add_class::<Cancel>()?;
    m.add_function(wrap_pyfunction!(close_all, m)?)?;
    m.add_function(wrap_pyfunction!(extract_stdio, m)?)?;
    m.add_function(wrap_pyfunction!(parse_http, m)?)?;
    m.add_function(wrap_pyfunction!(bundled_server, m)?)?;
    m.add_function(wrap_pyfunction!(tool_scope, m)?)?;
    m.add_function(wrap_pyfunction!(valid_endpoint, m)?)?;
    Ok(())
}
