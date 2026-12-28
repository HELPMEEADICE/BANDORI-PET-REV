use super::*;
use pet_plugin_package as pkg;
use std::collections::BTreeMap;

#[pyfunction]
fn stage(
    py: Python<'_>,
    source: PathBuf,
    payload: PathBuf,
    trusted: Vec<String>,
    app: &str,
    platform: &str,
    arch: &str,
) -> PyResult<Py<PyAny>> {
    to_python(
        py,
        py.detach(|| pkg::stage(&source, &payload, &trusted, app, platform, arch))
            .map_err(invalid)?,
    )
}
#[pyfunction]
fn discover(
    py: Python<'_>,
    root: PathBuf,
    app: &str,
    platform: &str,
    arch: &str,
) -> PyResult<Py<PyAny>> {
    to_python(
        py,
        Value::Array(
            py.detach(|| pkg::discover(&root, app, platform, arch))
                .map_err(invalid)?,
        ),
    )
}
#[pyfunction]
fn verify_archive(py: Python<'_>, data: &[u8], trusted: Vec<String>) -> PyResult<Py<PyAny>> {
    to_python(py, py.detach(|| pkg::verify_archive(data, &trusted)))
}
#[pyfunction]
fn signed_document<'py>(
    py: Python<'py>,
    files: BTreeMap<String, Vec<u8>>,
    publisher: &str,
) -> PyResult<Bound<'py, PyBytes>> {
    let data = py
        .detach(move || pkg::signed_document(files, publisher))
        .map_err(invalid)?;
    Ok(PyBytes::new(py, &data))
}
#[pyfunction]
fn fingerprint(data: &[u8]) -> String {
    pkg::fingerprint(data)
}
#[pyfunction]
fn sha256_directory(py: Python<'_>, root: PathBuf) -> PyResult<String> {
    py.detach(|| pkg::sha256_directory(&root)).map_err(invalid)
}
#[pyfunction]
fn sha256_file(py: Python<'_>, path: PathBuf) -> PyResult<String> {
    py.detach(|| pkg::sha256_file(&path)).map_err(invalid)
}
#[pyfunction]
fn safe_relative_name(name: &str) -> PyResult<String> {
    pkg::safe_relative_name(name).map_err(invalid)
}
#[pyfunction]
fn scan(
    py: Python<'_>,
    root: PathBuf,
    manifest: &Bound<'_, PyAny>,
    signed: bool,
) -> PyResult<Py<PyAny>> {
    let manifest = from_python(manifest)?;
    to_python(
        py,
        py.detach(|| pkg::scan(&root, &manifest, signed))
            .map_err(invalid)?,
    )
}
#[pyfunction]
fn report(
    py: Python<'_>,
    manifest: &Bound<'_, PyAny>,
    findings: &Bound<'_, PyList>,
    signature: &Bound<'_, PyAny>,
    hash: &str,
) -> PyResult<Py<PyAny>> {
    let findings = findings
        .iter()
        .map(|v| from_python(&v))
        .collect::<PyResult<_>>()?;
    let manifest = from_python(manifest)?;
    let signature = from_python(signature)?;
    to_python(
        py,
        py.detach(|| pkg::report(&manifest, findings, signature, hash)),
    )
}
#[pyfunction]
fn permission_changes(
    py: Python<'_>,
    old: &Bound<'_, PyAny>,
    new: &Bound<'_, PyAny>,
) -> PyResult<Py<PyAny>> {
    to_python(
        py,
        pkg::permission_changes(&from_python(old)?, &from_python(new)?),
    )
}
#[pyfunction]
fn update_descriptor(py: Python<'_>, data: &[u8], id: &str, current: &str) -> PyResult<Py<PyAny>> {
    to_python(
        py,
        py.detach(|| pkg::update_descriptor(data, id, current))
            .map_err(invalid)?,
    )
}

#[pyclass(module = "bandori_core._pet_plugin", frozen)]
struct Installer {
    state: PathBuf,
    packages: PathBuf,
    staging: PathBuf,
    data: PathBuf,
}
impl Installer {
    fn store(&self) -> pkg::Store<'_> {
        pkg::Store {
            state: &self.state,
            packages: &self.packages,
        }
    }
    fn edit(&self, py: Python<'_>, id: &str, action: pkg::Action) -> PyResult<Py<PyAny>> {
        to_python(
            py,
            py.detach(|| pkg::edit_record(&self.state, id, action))
                .map_err(invalid)?,
        )
    }
}
#[pymethods]
impl Installer {
    #[new]
    fn new(state: PathBuf, packages: PathBuf, staging: PathBuf, data: PathBuf) -> Self {
        Self {
            state,
            packages,
            staging,
            data,
        }
    }
    fn commit(
        &self,
        py: Python<'_>,
        preview: &Bound<'_, PyAny>,
        seal: &str,
        enable: Option<bool>,
        trust: bool,
        downgrade: bool,
    ) -> PyResult<Py<PyAny>> {
        let preview = from_python(preview)?;
        to_python(
            py,
            py.detach(|| {
                self.store()
                    .install(&self.staging, preview, seal, enable, trust, downgrade)
            })
            .map_err(invalid)?,
        )
    }
    fn uninstall(&self, py: Python<'_>, id: &str, delete_data: bool) -> PyResult<()> {
        py.detach(|| self.store().uninstall(&self.data, id, delete_data))
            .map_err(invalid)
    }
    fn set_enabled(&self, py: Python<'_>, id: &str, enabled: bool) -> PyResult<Py<PyAny>> {
        self.edit(py, id, pkg::Action::Enable(enabled))
    }
    fn set_permissions(
        &self,
        py: Python<'_>,
        id: &str,
        grants: &Bound<'_, PyAny>,
    ) -> PyResult<Py<PyAny>> {
        self.edit(py, id, pkg::Action::Grant(from_python(grants)?))
    }
    fn rollback(&self, py: Python<'_>, id: &str) -> PyResult<Py<PyAny>> {
        self.edit(py, id, pkg::Action::Rollback)
    }
    fn list_installed(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        let state = py
            .detach(|| pet_plugin_core::load_state(&self.state))
            .map_err(invalid)?;
        to_python(py, pkg::list_installed(&state["plugins"]))
    }
}
#[pyfunction]
fn python_findings(
    py: Python<'_>,
    path: &str,
    managed: bool,
    facts: Vec<pkg::Fact>,
) -> PyResult<Py<PyAny>> {
    to_python(
        py,
        Value::Array(
            py.detach(|| pkg::python_findings(path, managed, facts))
                .map_err(invalid)?,
        ),
    )
}
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(python_findings, m)?)?;
    m.add_class::<Installer>()?;
    m.add_function(wrap_pyfunction!(stage, m)?)?;
    m.add_function(wrap_pyfunction!(discover, m)?)?;
    m.add_function(wrap_pyfunction!(verify_archive, m)?)?;
    m.add_function(wrap_pyfunction!(signed_document, m)?)?;
    m.add_function(wrap_pyfunction!(fingerprint, m)?)?;
    m.add_function(wrap_pyfunction!(sha256_file, m)?)?;
    m.add_function(wrap_pyfunction!(sha256_directory, m)?)?;
    m.add_function(wrap_pyfunction!(safe_relative_name, m)?)?;
    m.add_function(wrap_pyfunction!(scan, m)?)?;
    m.add_function(wrap_pyfunction!(report, m)?)?;
    m.add_function(wrap_pyfunction!(permission_changes, m)?)?;
    m.add_function(wrap_pyfunction!(update_descriptor, m)?)?;
    Ok(())
}
