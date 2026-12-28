mod normalize;
mod package;
use std::path::PathBuf;
use std::time::Duration;

use pet_config::{merge_app_document, AppConfigSnapshots, AppConfigTransaction};
use pyo3::{
    exceptions::{PyOSError, PyValueError},
    prelude::*,
    types::{PyDict, PyString},
};

#[pyclass(module = "bandori_core._pet_config")]
struct ConfigLock {
    path: PathBuf,
    file: Option<std::fs::File>,
}

#[pymethods]
impl ConfigLock {
    #[new]
    fn new(path: PathBuf) -> Self {
        Self { path, file: None }
    }

    fn __enter__(&mut self, py: Python<'_>) -> PyResult<()> {
        if self.file.is_some() {
            return Err(PyValueError::new_err("configuration lock already held"));
        }
        self.file = Some(py.detach(|| AppConfigTransaction::lock(&self.path))?);
        Ok(())
    }

    fn __exit__(
        &mut self,
        _ty: &Bound<'_, PyAny>,
        _value: &Bound<'_, PyAny>,
        _tb: &Bound<'_, PyAny>,
    ) {
        self.file = None;
    }
}

#[pyfunction]
fn cleanup_temp_files(py: Python<'_>, path: PathBuf, seconds: u64) -> usize {
    py.detach(|| pet_config::cleanup_app_temp_files(&path, Duration::from_secs(seconds)))
}

#[pyfunction]
#[pyo3(signature = (path, defaults, snapshot, care_runtime=false, patch=None, merge_profiles=None))]
fn save<'py>(
    py: Python<'py>,
    path: PathBuf,
    defaults: &Bound<'py, PyDict>,
    snapshot: (Bound<'py, PyDict>, Bound<'py, PyDict>, bool),
    care_runtime: bool,
    patch: Option<&Bound<'py, PyDict>>,
    merge_profiles: Option<&Bound<'py, PyAny>>,
) -> PyResult<Bound<'py, PyDict>> {
    let (pending, loaded, loaded_from_file) = snapshot;
    let json = PyModule::import(py, "json")?;
    let transaction = py.detach(|| AppConfigTransaction::begin(&path))?;
    // An explicit command must not overwrite unreadable concurrent settings.
    let allow_snapshot = loaded_from_file && patch.is_none();
    let bytes = py.detach(|| transaction.read_current(allow_snapshot))?;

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
            pending: &pending,
            loaded: &loaded,
            current: &current,
            patch,
        },
        |dict, key| dict.get_item(key),
        |left, right| left.eq(right),
    )?;
    let document = PyDict::new(py);
    for (key, mut value) in merged {
        if key == "llm_api_profiles" {
            if let Some(merge) = merge_profiles {
                // Resolve public imports against the actual locked document, never a pre-lock read.
                value = merge.call1((current.get_item(&key)?, value))?;
            }
        }
        if key == "proactive_care_policy" {
            if let Ok(policy) = value.cast::<PyDict>() {
                let disk = current.get_item(&key)?;
                let current_policy = disk.as_ref().and_then(|v| v.cast::<PyDict>().ok());
                let policy = if care_runtime {
                    current_policy.unwrap_or(policy).copy()?
                } else {
                    policy.copy()?
                };
                let pending_policy = pending.get_item(&key)?;
                let source = if care_runtime {
                    pending_policy
                        .as_ref()
                        .and_then(|v| v.cast::<PyDict>().ok())
                } else {
                    current_policy
                };
                for field in [
                    "last_care_at",
                    "last_screen_awareness_at",
                    "last_skip_reason",
                ] {
                    if let Some(latest) = source.map(|p| p.get_item(field)).transpose()?.flatten() {
                        policy.set_item(field, latest)?;
                    } else if policy.contains(field)? {
                        policy.del_item(field)?;
                    }
                }
                value = policy.into_any();
            }
        }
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
    module.add_class::<ConfigLock>()?;
    module.add_function(wrap_pyfunction!(cleanup_temp_files, module)?)?;
    module.add("BACKEND", "rust-pet-config")?;
    module.add(
        "CLICK_REGIONS",
        pet_config::CLICK_REGIONS.map(|r| r.key()).to_vec(),
    )?;
    module.add_function(wrap_pyfunction!(normalize::clean_user_key, module)?)?;
    module.add_function(wrap_pyfunction!(normalize::search_engine, module)?)?;
    module.add_function(wrap_pyfunction!(normalize::user, module)?)?;
    module.add_function(wrap_pyfunction!(normalize::llm, module)?)?;
    module.add_function(wrap_pyfunction!(normalize::mcp, module)?)?;
    module.add_function(wrap_pyfunction!(normalize::screen, module)?)?;
    module.add_function(wrap_pyfunction!(normalize::actions, module)?)?;
    module.add_function(wrap_pyfunction!(package::package_sections, module)?)?;
    module.add(
        "PACKAGE_SECRET_KEYS",
        pet_config::package::SECRET_KEYS.to_vec(),
    )?;
    module.add_function(wrap_pyfunction!(package::public_profiles, module)?)?;
    module.add_function(wrap_pyfunction!(package::import_fields, module)?)?;
    module.add_function(wrap_pyfunction!(package::merge_import_profiles, module)?)?;
    module.add_function(wrap_pyfunction!(save, module)?)
}
