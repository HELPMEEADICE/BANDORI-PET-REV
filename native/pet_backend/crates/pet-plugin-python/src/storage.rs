use super::host::error;
use super::*;
use pet_plugin_core as core;

#[pyfunction]
fn storage_path(py: Python<'_>, data: PathBuf, plugin: &str) -> PyResult<PathBuf> {
    py.detach(|| core::storage_path(&data, plugin))
        .map_err(error)
}
#[pyfunction]
fn read_storage(py: Python<'_>, data: PathBuf, plugin: &str) -> PyResult<Py<PyAny>> {
    to_python(
        py,
        py.detach(|| core::read_storage(&data, plugin))
            .map_err(error)?,
    )
}
#[pyfunction]
fn storage_call(
    py: Python<'_>,
    data: PathBuf,
    plugin: &str,
    method: &str,
    key: &str,
    value: &Bound<'_, PyAny>,
) -> PyResult<Py<PyAny>> {
    let value = from_python(value)?;
    to_python(
        py,
        py.detach(|| core::storage_call(&data, plugin, method, key, value))
            .map_err(error)?,
    )
}
#[pyfunction]
fn resolve_path(
    py: Python<'_>,
    data: PathBuf,
    plugin: &str,
    grants: &Bound<'_, PyAny>,
    mode: &str,
    value: PathBuf,
) -> PyResult<PathBuf> {
    let grants = from_python(grants)?;
    py.detach(|| core::resolve_path(&data, plugin, &grants, mode, &value))
        .map_err(error)
}

#[pyclass(module = "bandori_core._pet_plugin")]
struct TemporaryFiles(core::TemporaryFiles);
#[pymethods]
impl TemporaryFiles {
    #[new]
    fn new() -> Self {
        Self(Default::default())
    }
    fn store(
        &mut self,
        py: Python<'_>,
        data: PathBuf,
        plugin: &str,
        reference: &str,
        payload: &[u8],
    ) -> PyResult<()> {
        py.detach(|| self.0.store(&data, plugin, reference, payload))
            .map_err(error)
    }
    fn read(
        &mut self,
        py: Python<'_>,
        plugin: &str,
        reference: &str,
        offset: u64,
        size: usize,
    ) -> PyResult<(Vec<u8>, bool)> {
        py.detach(|| self.0.read(plugin, reference, offset, size))
            .map_err(error)
    }
    fn release(&mut self, plugin: &str, reference: &str) -> PyResult<()> {
        self.0.release(plugin, reference).map_err(error)
    }
    fn remove_plugin(&mut self, plugin: &str) {
        self.0.remove_plugin(plugin)
    }
}

#[pyfunction]
#[pyo3(signature=(path,id=None))]
fn load_state(py: Python<'_>, path: PathBuf, id: Option<&str>) -> PyResult<Py<PyAny>> {
    let state = py
        .detach(|| {
            let mut state = core::load_state(&path)?;
            if let Some(id) = id {
                return Ok(state["plugins"]
                    .get_mut(id)
                    .filter(|v| v.is_object())
                    .map(Value::take)
                    .unwrap_or_else(|| serde_json::json!({})));
            }
            Ok::<_, core::CoreError>(state)
        })
        .map_err(invalid)?;
    to_python(py, state)
}

// Keep the immutable snapshot in Rust for optimistic commit. The caller may
// run arbitrary Python code between snapshot and save without holding a file lock.
#[pyclass(module = "bandori_core._pet_plugin", frozen)]
struct Snapshot(Value);
#[pyfunction]
fn snapshot(py: Python<'_>, path: PathBuf) -> PyResult<(Snapshot, Py<PyAny>)> {
    let state = py.detach(|| core::load_state(&path)).map_err(invalid)?;
    let obj = to_python(py, state.clone())?;
    Ok((Snapshot(state), obj))
}
#[pyfunction]
#[pyo3(signature=(path,state,before=None))]
fn save_state(
    py: Python<'_>,
    path: PathBuf,
    state: &Bound<'_, PyAny>,
    before: Option<&Snapshot>,
) -> PyResult<()> {
    let state = from_python(state)?;
    py.detach(|| {
        let _guard = core::lock_state(&path).map_err(invalid)?;
        if let Some(old) = before {
            if old.0 != core::load_state(&path).map_err(invalid)? {
                return Err(invalid(
                    "Plugin state changed during edit; retry the operation",
                ));
            }
        }
        core::save_state(&path, state).map_err(invalid)
    })
}
#[pyfunction]
fn native_enabled(item: &Bound<'_, PyAny>) -> PyResult<bool> {
    Ok(core::native_enabled(&from_python(item)?))
}
#[pyfunction]
fn can_enable(item: &Bound<'_, PyAny>) -> PyResult<bool> {
    Ok(core::can_enable(&from_python(item)?))
}
#[pyfunction]
fn is_sensitive_key(key: &str) -> bool {
    core::is_sensitive_key(key)
}
#[pyfunction]
fn redact_secrets(py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    to_python(py, core::redact_secrets(from_python(value)?))
}
#[pyfunction]
fn restore_secrets(
    py: Python<'_>,
    candidate: &Bound<'_, PyAny>,
    original: &Bound<'_, PyAny>,
) -> PyResult<Py<PyAny>> {
    to_python(
        py,
        core::restore_secrets(from_python(candidate)?, &from_python(original)?),
    )
}
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<TemporaryFiles>()?;
    m.add_function(wrap_pyfunction!(storage_path, m)?)?;
    m.add_function(wrap_pyfunction!(read_storage, m)?)?;
    m.add_function(wrap_pyfunction!(storage_call, m)?)?;
    m.add_function(wrap_pyfunction!(resolve_path, m)?)?;
    m.add_function(wrap_pyfunction!(load_state, m)?)?;
    m.add_function(wrap_pyfunction!(save_state, m)?)?;
    m.add_function(wrap_pyfunction!(snapshot, m)?)?;
    m.add_function(wrap_pyfunction!(native_enabled, m)?)?;
    m.add_function(wrap_pyfunction!(can_enable, m)?)?;
    m.add_function(wrap_pyfunction!(is_sensitive_key, m)?)?;
    m.add_function(wrap_pyfunction!(redact_secrets, m)?)?;
    m.add_function(wrap_pyfunction!(restore_secrets, m)?)?;
    Ok(())
}
