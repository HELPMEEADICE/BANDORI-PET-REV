use std::path::PathBuf;

use pet_config::{merge_app_document, AppConfigSnapshots, AppConfigTransaction};
use pyo3::{
    exceptions::{PyOSError, PyValueError},
    prelude::*,
    types::{PyBool, PyDict, PyString},
};

#[pyfunction]
fn save<'py>(
    py: Python<'py>,
    path: PathBuf,
    defaults: &Bound<'py, PyDict>,
    pending: &Bound<'py, PyDict>,
    loaded: &Bound<'py, PyDict>,
    loaded_from_file: bool,
) -> PyResult<Bound<'py, PyDict>> {
    let json = PyModule::import(py, "json")?;
    let transaction = py.detach(|| AppConfigTransaction::begin(&path))?;
    let bytes = py.detach(|| transaction.read_current(loaded_from_file))?;

    // Use the application's original JSON codec and comparison semantics.
    // In particular, existing Python configs may contain large integers or
    // non-finite floats, and Python treats 1 and 1.0 alike during a merge.
    let current = if let Some(bytes) = &bytes {
        let raw =
            std::str::from_utf8(bytes).map_err(|error| PyValueError::new_err(error.to_string()))?;
        json.call_method1("loads", (raw,))?
            .cast_into::<PyDict>()
            .map_err(|_| PyValueError::new_err("config root must be a JSON object"))?
    } else {
        loaded.clone()
    };
    let defaults = defaults
        .iter()
        .map(|(key, value)| Ok((key.extract::<String>()?, value)))
        .collect::<PyResult<Vec<_>>>()?;
    let merged = merge_app_document(
        defaults,
        AppConfigSnapshots {
            pending,
            loaded,
            current: &current,
        },
        |dict, key| dict.get_item(key),
        |left, right| left.eq(right),
        |value| value.is_truthy(),
        |value| PyBool::new(py, value).to_owned().into_any(),
    )?;
    let document = PyDict::new(py);
    for (key, value) in merged {
        document.set_item(key, value)?;
    }
    let options = PyDict::new(py);
    options.set_item("indent", 2)?;
    options.set_item("ensure_ascii", false)?;
    let text = json.call_method("dumps", (&document,), Some(&options))?;
    let encoded = text.cast::<PyString>()?.to_str()?;
    #[cfg(windows)]
    let encoded = encoded.replace('\n', "\r\n");
    py.detach(|| transaction.commit(encoded.as_bytes()))
        .map_err(|error| PyOSError::new_err(error.to_string()))?;
    Ok(document)
}

#[pymodule]
fn _pet_config(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("BACKEND", "rust-pet-config")?;
    module.add_function(wrap_pyfunction!(save, module)?)
}
