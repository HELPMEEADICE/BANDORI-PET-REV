use super::*;
use pet_plugin_core as core;

#[pyfunction]
fn manifest(
    py: Python<'_>,
    raw: &Bound<'_, PyAny>,
    app: &str,
    platform: &str,
    arch: &str,
) -> PyResult<Py<PyAny>> {
    let manifest = if let Ok(bytes) = raw.cast::<PyBytes>() {
        let payload = bytes.as_bytes();
        py.detach(|| core::Manifest::from_bytes(payload, app, platform, arch))
    } else {
        core::Manifest::parse(from_python(raw)?, app, platform, arch)
    }
    .map_err(invalid)?;
    to_python(py, serde_json::to_value(manifest).map_err(invalid)?)
}

#[pyfunction]
fn merge_patch(
    py: Python<'_>,
    target: &Bound<'_, PyAny>,
    patch: &Bound<'_, PyAny>,
) -> PyResult<Py<PyAny>> {
    to_python(
        py,
        core::merge_patch(from_python(target)?, from_python(patch)?),
    )
}

#[pyclass(module = "bandori_core._pet_plugin")]
struct EventRouter(core::EventRouter);
#[pymethods]
impl EventRouter {
    #[new]
    fn new() -> Self {
        Self(Default::default())
    }
    fn subscribe(
        &mut self,
        plugin: &str,
        id: &str,
        event: &str,
        priority: i64,
        handle: u64,
    ) -> Option<u64> {
        self.0.subscribe(plugin, id, event, priority, handle)
    }
    fn unsubscribe(&mut self, plugin: &str, id: &str) -> Option<u64> {
        self.0.unsubscribe(plugin, id)
    }
    fn remove_plugin(&mut self, plugin: &str) -> Vec<u64> {
        self.0.remove_plugin(plugin)
    }
    fn subscriptions(&self, event: &str) -> Vec<u64> {
        self.0.subscriptions(event)
    }
}

#[pyclass(module = "bandori_core._pet_plugin")]
struct ServiceRegistry(core::ServiceRegistry);
#[pymethods]
impl ServiceRegistry {
    #[new]
    fn new() -> Self {
        Self(Default::default())
    }
    fn register(
        &mut self,
        name: &str,
        permission: &str,
        owner: &str,
        priority: i64,
        handle: u64,
    ) -> Option<u64> {
        self.0.register(name, permission, owner, priority, handle)
    }
    fn unregister_owner(&mut self, owner: &str) -> Vec<u64> {
        self.0.unregister_owner(owner)
    }
    fn unregister(&mut self, name: &str, owner: &str) -> Option<u64> {
        self.0.unregister(name, owner)
    }
    fn resolve(&self, name: &str, after: Option<&str>) -> Option<u64> {
        self.0.resolve(name, after)
    }
    fn required_permissions(&self, name: &str) -> Vec<String> {
        self.0.required_permissions(name)
    }
    fn names(&self) -> Vec<String> {
        self.0.names()
    }
}

#[pyclass(module = "bandori_core._pet_plugin")]
struct ContributionRegistry(core::ContributionRegistry);
#[pymethods]
impl ContributionRegistry {
    #[new]
    fn new() -> Self {
        Self(Default::default())
    }
    fn register(
        &mut self,
        kind: &str,
        plugin_id: &str,
        item_id: &str,
        spec: &Bound<'_, PyAny>,
    ) -> PyResult<()> {
        self.0
            .register(kind, plugin_id, item_id, from_python(spec)?);
        Ok(())
    }
    fn update(
        &mut self,
        kind: &str,
        plugin_id: &str,
        item_id: &str,
        patch: &Bound<'_, PyAny>,
    ) -> PyResult<()> {
        self.0
            .update(kind, plugin_id, item_id, from_python(patch)?)
            .map_err(|e| pyo3::exceptions::PyKeyError::new_err(e.to_string()))
    }
    fn unregister(&mut self, kind: &str, plugin_id: &str, item_id: &str) {
        self.0.unregister(kind, plugin_id, item_id)
    }
    fn remove_plugin(&mut self, plugin_id: &str) {
        self.0.remove_plugin(plugin_id)
    }
    #[pyo3(signature=(kind,*,location=""))]
    fn list(&self, py: Python<'_>, kind: &str, location: &str) -> PyResult<Py<PyAny>> {
        to_python(py, Value::Array(self.0.list(kind, location)))
    }
    fn get(&self, py: Python<'_>, kind: &str, item_id: &str) -> PyResult<Py<PyAny>> {
        to_python(py, self.0.get(kind, item_id, None).unwrap_or_default())
    }
    fn get_for_plugin(
        &self,
        py: Python<'_>,
        kind: &str,
        plugin_id: &str,
        item_id: &str,
    ) -> PyResult<Py<PyAny>> {
        to_python(
            py,
            self.0
                .get(kind, item_id, Some(plugin_id))
                .unwrap_or_default(),
        )
    }
}
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(manifest, m)?)?;
    m.add_function(wrap_pyfunction!(merge_patch, m)?)?;
    m.add_class::<EventRouter>()?;
    m.add_class::<ServiceRegistry>()?;
    m.add_class::<ContributionRegistry>()
}
