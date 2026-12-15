use pet_update::{Download, Error};
use pyo3::{
    exceptions::{PyRuntimeError, PyValueError},
    prelude::*,
    types::{PyDict, PyFloat, PyInt, PyList, PyTuple},
};
use std::path::PathBuf;

fn error(err: Error) -> PyErr {
    match err {
        Error::Io(e) => e.into(),
        e => PyRuntimeError::new_err(e.to_string()),
    }
}

#[pyclass(name = "Download")]
struct Writer(Option<Download>);

#[pymethods]
impl Writer {
    #[new]
    fn new(path: PathBuf, size: u64, digest: String) -> PyResult<Self> {
        Ok(Self(Some(Download::new(path, size, digest)?)))
    }

    fn append(&mut self, py: Python<'_>, chunk: &[u8]) -> PyResult<()> {
        let mut writer = self
            .0
            .take()
            .ok_or_else(|| PyRuntimeError::new_err("closed download"))?;
        py.detach(|| writer.append(chunk)).map_err(error)?;
        self.0 = Some(writer);
        Ok(())
    }

    fn finish(&mut self, py: Python<'_>) -> PyResult<()> {
        let writer = self
            .0
            .take()
            .ok_or_else(|| PyRuntimeError::new_err("closed download"))?;
        py.detach(|| writer.finish()).map_err(error)
    }

    fn abort(&mut self) {
        self.0 = None;
    }
}

#[pyfunction]
fn save_package(py: Python<'_>, path: PathBuf, bytes: &[u8]) -> PyResult<()> {
    Ok(py.detach(|| pet_update::save_package(&path, bytes))?)
}

// Python integers are arbitrary precision. Keep the SQLite signed limit
// separate from serde_json's larger non-negative range.
#[pyfunction]
fn validate_numbers(value: &Bound<'_, PyAny>, field: String, max_integer: u64) -> PyResult<()> {
    let mut pending = vec![(value.clone(), 0)];
    while let Some((item, depth)) = pending.pop() {
        if depth > 1000 {
            return Err(PyValueError::new_err(field));
        }
        if item.is_instance_of::<PyInt>() {
            if item.lt(i64::MIN)? || item.gt(max_integer)? {
                return Err(PyValueError::new_err(field));
            }
        } else if let Ok(number) = item.cast::<PyFloat>() {
            if !number.value().is_finite() {
                return Err(PyValueError::new_err(field));
            }
        } else if let Ok(dict) = item.cast::<PyDict>() {
            pending.extend(dict.iter().map(|(_, v)| (v, depth + 1)));
        } else if let Ok(list) = item.cast::<PyList>() {
            pending.extend(list.iter().map(|v| (v, depth + 1)));
        } else if let Ok(tuple) = item.cast::<PyTuple>() {
            pending.extend(tuple.iter().map(|v| (v, depth + 1)));
        }
    }
    Ok(())
}

#[pymodule]
fn _pet_update(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("BACKEND", "rust-pet-update")?;
    module.add_class::<Writer>()?;
    module.add_function(wrap_pyfunction!(validate_numbers, module)?)?;
    module.add_function(wrap_pyfunction!(save_package, module)?)
}
