use pet_python_json::{convert, from_python, to_python};
use pyo3::{
    exceptions::PyRuntimeError,
    prelude::*,
    types::{PyBool, PyBytes, PyDict, PyList},
};
use serde_json::Value;
use std::path::PathBuf;
mod host;
mod package;
mod registry;
mod rpc;
mod storage;
pyo3::create_exception!(_pet_plugin, PluginError, PyRuntimeError);
pyo3::create_exception!(_pet_plugin, ProtocolError, PyRuntimeError);
pyo3::create_exception!(_pet_plugin, HostError, PyRuntimeError);

fn invalid(e: impl std::fmt::Display) -> PyErr {
    PluginError::new_err(e.to_string())
}

#[pymodule]
fn _pet_plugin(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("BACKEND", "rust-pet-plugin")?;
    m.add("PluginError", m.py().get_type::<PluginError>())?;
    m.add("ProtocolError", m.py().get_type::<ProtocolError>())?;
    m.add("HostError", m.py().get_type::<HostError>())?;
    registry::register(m)?;
    storage::register(m)?;
    package::register(m)?;
    host::register(m)?;
    rpc::register(m)
}
