use super::*;
use pet_plugin_core as core;

pub(super) fn error(e: core::CoreError) -> PyErr {
    HostError::new_err((e.code, e.message, e.errno))
}

#[pyclass(module = "bandori_core._pet_plugin")]
struct Lifecycle(core::Lifecycle);

#[pymethods]
impl Lifecycle {
    #[new]
    fn new() -> Self {
        Self(Default::default())
    }
    fn start(&mut self, plugin: &str) -> bool {
        self.0.start(plugin)
    }
    fn ready(&mut self, plugin: &str) -> bool {
        self.0.ready(plugin)
    }
    fn stop(&mut self, plugin: &str) -> bool {
        self.0.stop(plugin)
    }
    fn finish(&mut self, plugin: &str) -> bool {
        self.0.finish(plugin)
    }
    fn is_ready(&self, plugin: &str) -> bool {
        self.0.is_ready(plugin)
    }
}

#[pyclass(module = "bandori_core._pet_plugin")]
struct Sessions(core::Sessions);
#[pymethods]
impl Sessions {
    #[new]
    fn new() -> Self {
        Self(Default::default())
    }
    fn register(&mut self, peer: u64, role: &str, identity: &str) -> PyResult<()> {
        self.0.register(peer, role, identity).map_err(error)
    }
    fn authorize(&self, peer: u64, role: &str, method: &str) -> PyResult<String> {
        self.0.authorize(peer, role, method).map_err(error)
    }
    fn disconnect(&mut self, peer: u64) {
        self.0.disconnect(peer);
    }
    fn retire(&mut self, peer: u64) {
        self.0.retire(peer);
    }
}

#[pyfunction]
fn record_fault(faults: Vec<f64>, now: f64) -> (Vec<f64>, bool) {
    core::record_fault(faults, now)
}

struct Grant<'py>(Bound<'py, PyAny>);
impl core::GrantNode for Grant<'_> {
    fn object(&self) -> bool {
        self.0.is_instance_of::<PyDict>()
    }
    fn field(&self, name: &str) -> Option<Self> {
        self.0
            .cast::<PyDict>()
            .ok()?
            .get_item(name)
            .ok()
            .flatten()
            .map(Self)
    }
    fn enabled(&self) -> bool {
        self.0.is(PyBool::new(self.0.py(), true))
    }
    fn list(&self) -> bool {
        self.0.is_instance_of::<PyList>()
    }
    fn contains(&self, name: &str) -> bool {
        self.0.cast::<PyList>().is_ok_and(|l| {
            l.iter()
                .any(|v| v.extract::<&str>().is_ok_and(|s| s == name))
        })
    }
    fn nonempty(&self) -> bool {
        self.0.len().is_ok_and(|len| len > 0)
    }
}
#[pyfunction]
fn permission_allowed(permissions: Bound<'_, PyAny>, permission: &str) -> bool {
    core::permission_allowed(Grant(permissions), permission)
}
#[pyfunction]
fn grant_subset(granted: &Bound<'_, PyAny>, declared: &Bound<'_, PyAny>) -> PyResult<bool> {
    Ok(core::grant_subset(
        &from_python(granted)?,
        &from_python(declared)?,
    ))
}
#[pyfunction]
fn require_permission(
    plugin: &str,
    native: bool,
    grants: &Bound<'_, PyAny>,
    permission: &str,
) -> PyResult<()> {
    core::require_permission(plugin, native, Grant(grants.clone()), permission).map_err(error)
}
#[pyfunction]
fn require_event(
    plugin: &str,
    native: bool,
    grants: &Bound<'_, PyAny>,
    mode: &str,
    event: &str,
) -> PyResult<()> {
    core::require_event(plugin, native, &from_python(grants)?, mode, event).map_err(error)
}
#[pyfunction]
fn network_allowed(grants: &Bound<'_, PyAny>, url: &str) -> PyResult<bool> {
    Ok(core::network_allowed(&from_python(grants)?, url))
}
#[pyfunction]
fn origin_matches(pattern: &str, url: &str) -> bool {
    core::origin_matches(pattern, url)
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<Sessions>()?;
    m.add_class::<Lifecycle>()?;
    m.add_function(wrap_pyfunction!(record_fault, m)?)?;
    m.add_function(wrap_pyfunction!(permission_allowed, m)?)?;
    m.add_function(wrap_pyfunction!(grant_subset, m)?)?;
    m.add_function(wrap_pyfunction!(require_permission, m)?)?;
    m.add_function(wrap_pyfunction!(require_event, m)?)?;
    m.add_function(wrap_pyfunction!(network_allowed, m)?)?;
    m.add_function(wrap_pyfunction!(origin_matches, m)?)?;
    Ok(())
}
