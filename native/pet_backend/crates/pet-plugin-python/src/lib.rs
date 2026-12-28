use pyo3::{
    exceptions::{PyRecursionError, PyRuntimeError, PyValueError},
    prelude::*,
    types::{PyBool, PyBytes, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple},
};
use serde_json::Value;
use std::path::PathBuf;

fn from_python(v: &Bound<'_, PyAny>) -> PyResult<Value> {
    convert(v, 0, &mut (128 << 20))
}

fn string(v: &Bound<'_, PyAny>, remaining: &mut usize) -> PyResult<String> {
    let text = v.extract::<&str>()?;
    *remaining = remaining
        .checked_sub(text.len())
        .ok_or_else(|| PyValueError::new_err("JSON string budget exceeded"))?;
    Ok(text.to_owned())
}

// Bound expansion of cyclic graphs and repeated references before serde sees them.
fn convert(v: &Bound<'_, PyAny>, depth: usize, remaining: &mut usize) -> PyResult<Value> {
    if depth >= 128 {
        return Err(PyRecursionError::new_err("JSON nesting limit exceeded"));
    }
    *remaining = remaining
        .checked_sub(16)
        .ok_or_else(|| PyValueError::new_err("Too many JSON values"))?;

    if v.is_none() {
        return Ok(Value::Null);
    }
    if v.is_instance_of::<PyBool>() {
        return Ok(Value::Bool(v.extract()?));
    }
    if v.is_instance_of::<PyInt>() {
        return v
            .extract::<i64>()
            .map(Value::from)
            .or_else(|_| v.extract::<u64>().map(Value::from));
    }
    if v.is_instance_of::<PyFloat>() {
        let number = v.extract::<f64>()?;
        return Ok(if number.is_finite() {
            Value::from(number)
        } else {
            return Err(PyValueError::new_err(
                "Out of range float values are not JSON compliant",
            ));
        });
    }
    if v.is_instance_of::<PyString>() {
        return Ok(Value::String(string(v, remaining)?));
    }
    if let Ok(d) = v.cast::<PyDict>() {
        let mut m = serde_json::Map::new();
        for (k, v) in d.iter() {
            m.insert(string(&k, remaining)?, convert(&v, depth + 1, remaining)?);
        }
        return Ok(Value::Object(m));
    }
    if let Ok(l) = v.cast::<PyList>() {
        return l
            .iter()
            .map(|v| convert(&v, depth + 1, remaining))
            .collect::<PyResult<Vec<_>>>()
            .map(Value::Array);
    }
    if let Ok(t) = v.cast::<PyTuple>() {
        return t
            .iter()
            .map(|v| convert(&v, depth + 1, remaining))
            .collect::<PyResult<Vec<_>>>()
            .map(Value::Array);
    }
    Err(PyValueError::new_err("unsupported plugin JSON value"))
}
fn to_python(py: Python<'_>, v: Value) -> PyResult<Py<PyAny>> {
    Ok(match v {
        Value::Null => py.None(),
        Value::Bool(v) => v.into_pyobject(py)?.to_owned().into_any().unbind(),
        Value::Number(v) => {
            if let Some(i) = v.as_i64() {
                i.into_pyobject(py)?.into_any().unbind()
            } else if let Some(i) = v.as_u64() {
                i.into_pyobject(py)?.into_any().unbind()
            } else {
                v.as_f64()
                    .ok_or_else(|| PyValueError::new_err("invalid number"))?
                    .into_pyobject(py)?
                    .into_any()
                    .unbind()
            }
        }
        Value::String(v) => v.into_pyobject(py)?.into_any().unbind(),
        Value::Array(v) => {
            let values = v
                .into_iter()
                .map(|v| to_python(py, v))
                .collect::<PyResult<Vec<_>>>()?;
            PyList::new(py, values)?.into_any().unbind()
        }
        Value::Object(v) => {
            let d = PyDict::new(py);
            for (k, v) in v {
                d.set_item(k, to_python(py, v)?)?;
            }
            d.into_any().unbind()
        }
    })
}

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
