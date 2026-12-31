//! Optional Qt adapter. Online settings use the owner API instead. Keep the
//! offline actions on the same Rust implementation and cancellation path.
use pet_python_json::{from_python, to_python};
use pyo3::{
    exceptions::{PyRuntimeError, PyValueError},
    prelude::*,
};
use serde_json::{json, Value};
use std::{path::PathBuf, sync::Mutex, time::Duration};
use tokio::sync::watch;

#[pyclass(frozen)]
struct PromptStore(pet_agent::PromptStore);

#[pymethods]
impl PromptStore {
    #[new]
    fn new(assets: PathBuf) -> Self {
        Self(pet_agent::PromptStore::new(assets))
    }

    fn default_persona(&self, py: Python<'_>, character: &str) -> String {
        py.detach(|| self.0.default_persona(character))
    }

    fn markdown(&self, py: Python<'_>, character: &str) -> String {
        py.detach(|| self.0.markdown(character).as_ref().clone())
    }
}

#[pyclass(frozen)]
struct ProfileProbe {
    profile: Mutex<Option<Value>>,
    list: bool,
    closed: watch::Sender<bool>,
}

#[pymethods]
impl ProfileProbe {
    /// Creating a handle has no side effects. The Qt worker tracks it before
    /// calling wait(), so even cancellation during setup prevents dispatch.
    #[new]
    fn new(profile: &Bound<'_, PyAny>, list: bool) -> PyResult<Self> {
        let Value::Object(mut profile) = from_python(profile)? else {
            return Err(PyValueError::new_err("Expected model profile"));
        };
        profile.retain(|key, _| {
            matches!(
                key.as_str(),
                "api_url" | "api_key" | "api_mode" | "model_id" | "timeout_ms"
            )
        });
        Ok(Self {
            profile: Mutex::new(Some(Value::Object(profile))),
            list,
            closed: watch::channel(false).0,
        })
    }

    fn close(&self) {
        self.closed.send_replace(true);
    }

    fn wait(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        let Some(cfg) = self
            .profile
            .lock()
            .map_err(|_| PyRuntimeError::new_err("Profile unavailable"))?
            .take()
        else {
            return Err(PyRuntimeError::new_err("Probe already consumed"));
        };
        let mut cancel = self.closed.subscribe();
        if *cancel.borrow_and_update() {
            return Ok(py.None());
        }
        let deadline =
            Duration::from_millis(cfg["timeout_ms"].as_u64().unwrap_or(30000).clamp(1, 120000));
        let result=py.detach(|| {
            pet_llm::runtime()?.block_on(async {
                let action=async {
                    if self.list {
                        pet_agent::list_models(&cfg).await.map(|models| json!(models))
                    } else {
                        pet_agent::test_connection(&cfg).await.map(|()| Value::Bool(true))
                    }
                };
                tokio::select! {
                    biased;
                    _=cancel.changed()=>Ok(Value::Null),
                    reply=tokio::time::timeout(deadline,action)=>reply.map_err(|_|"Model probe timeout")?,
                }
            })
        });
        if *self.closed.borrow() {
            return Ok(py.None());
        }
        to_python(py, result.map_err(PyRuntimeError::new_err)?)
    }
}

pub(super) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add(
        "OPENAI_COMPAT_USER_AGENT",
        pet_llm::OPENAI_COMPAT_USER_AGENT,
    )?;
    module.add_class::<PromptStore>()?;
    module.add_class::<ProfileProbe>()
}
