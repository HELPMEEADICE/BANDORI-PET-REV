use pet_config::package::{profile_merge_plan, SECRET_KEYS};
use pyo3::{
    exceptions::PyValueError,
    prelude::*,
    types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString},
};
use std::collections::HashSet;
type Dict<'py> = Bound<'py, PyDict>;

fn typed<'py>(
    defaults: &Dict<'py>,
    key: &str,
    value: Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let error = || PyValueError::new_err(key.to_owned());
    let boolean = value.is_instance_of::<PyBool>();
    match key {
        "dark_theme" if boolean => return Ok(value),
        "llm_enable_thinking" | "llm_aux_enable_thinking" => {
            return if boolean || value.is_none() {
                Ok(value)
            } else {
                Err(error())
            }
        }
        _ => {}
    }
    let Some(default) = defaults.get_item(key)? else {
        return Ok(value);
    };
    if default.is_instance_of::<PyString>()
        || default.is_instance_of::<PyBool>()
        || default.is_instance_of::<PyList>()
        || default.is_instance_of::<PyDict>()
    {
        if !value.is_instance(&default.get_type())? {
            return Err(error());
        }
    } else if default.is_instance_of::<PyInt>() || default.is_instance_of::<PyFloat>() {
        if boolean {
            return Err(error());
        }
        // Keep exact integers for the subsequent signed/unsigned range check.
        if !value.is_instance_of::<PyInt>() {
            let converted = default.get_type().call1((value,)).map_err(|_| error())?;
            if !converted.extract::<f64>().map_err(|_| error())?.is_finite() {
                return Err(error());
            }
            return Ok(converted);
        }
    }
    Ok(value)
}

#[pyfunction]
pub fn public_profiles<'py>(
    profiles: &Bound<'py, PyAny>,
    builtin: HashSet<String>,
    defaults: Option<&Dict<'py>>,
) -> PyResult<Bound<'py, PyList>> {
    let result = PyList::empty(profiles.py());
    let Ok(items) = profiles.cast::<PyList>() else {
        return Ok(result);
    };
    for item in items.iter() {
        let invalid = || PyValueError::new_err("llm_api_profiles.name");
        let Ok(profile) = item.cast::<PyDict>() else {
            if defaults.is_some() {
                return Err(invalid());
            }
            continue;
        };
        let Some(raw) = profile.get_item("name")? else {
            if defaults.is_some() {
                return Err(invalid());
            }
            continue;
        };
        if defaults.is_some() && !raw.is_instance_of::<PyString>() {
            return Err(invalid());
        }
        let name: String = raw.str()?.call_method0("strip")?.extract()?;
        if name.is_empty() || builtin.contains(&name) {
            continue;
        }
        let out = PyDict::new(profiles.py());
        for (key, v) in profile.iter() {
            let k = key.extract::<String>()?;
            if !SECRET_KEYS.contains(&k.as_str()) {
                out.set_item(
                    key,
                    if let Some(d) = defaults {
                        typed(d, &k, v)?
                    } else {
                        v
                    },
                )?;
            }
        }
        out.set_item("name", name)?;
        result.append(out)?;
    }
    Ok(result)
}

#[pyfunction]
pub fn import_fields<'py>(
    values: &Dict<'py>,
    keys: &Bound<'py, PyAny>,
    defaults: &Dict<'py>,
    builtin: HashSet<String>,
) -> PyResult<Dict<'py>> {
    let patch = PyDict::new(values.py());
    for key in keys.try_iter()? {
        let k = key?.extract::<String>()?;
        if SECRET_KEYS.contains(&k.as_str()) {
            continue;
        }
        let Some(raw) = values.get_item(&k)? else {
            continue;
        };
        let v = typed(defaults, &k, raw)?;
        match k.as_str() {
            "llm_api_profiles" => {
                let profiles = public_profiles(&v, builtin.clone(), Some(defaults))?;
                if !profiles.is_empty() {
                    patch.set_item(k, profiles)?
                }
            }
            "llm_active_api_profile" if builtin.contains(v.extract::<String>()?.trim()) => {
                patch.set_item(k, "")?
            }
            _ => patch.set_item(k, v)?,
        }
    }
    Ok(patch)
}

#[pyfunction]
pub fn merge_import_profiles<'py>(
    current: Vec<Dict<'py>>,
    incoming: Vec<Dict<'py>>,
) -> PyResult<Vec<Dict<'py>>> {
    let names = |profiles: &[Dict<'py>]| {
        profiles
            .iter()
            .map(|p| p.as_any().get_item("name")?.extract::<String>())
            .collect::<PyResult<Vec<_>>>()
    };
    let (retained, matches) = profile_merge_plan(&names(&current)?, &names(&incoming)?);
    let mut result: Vec<_> = retained.into_iter().map(|i| current[i].clone()).collect();
    for (profile, index) in incoming.into_iter().zip(matches) {
        let out = profile.copy()?;
        for key in SECRET_KEYS {
            if out.contains(*key)? {
                out.del_item(*key)?
            }
            if let Some(i) = index {
                if let Some(secret) = current[i].get_item(*key)? {
                    if secret.is_truthy()? {
                        out.set_item(*key, secret)?
                    }
                }
            }
        }
        result.push(out);
    }
    Ok(result)
}
#[pyfunction]
pub fn package_sections<'py>(
    payload: &Bound<'py, PyAny>,
    selected: &str,
    allowed: Vec<String>,
    format: &str,
    version: u32,
) -> PyResult<Dict<'py>> {
    let package = payload
        .cast::<PyDict>()
        .map_err(|_| PyValueError::new_err("settings package must be a JSON object"))?;
    if !package
        .get_item("format")?
        .is_some_and(|v| v.extract::<String>().is_ok_and(|s| s == format))
    {
        return Err(PyValueError::new_err("unsupported settings package format"));
    }
    // Early exports omitted the version field.
    if let Some(v) = package.get_item("version")? {
        if v.is_instance_of::<PyBool>() || v.extract::<u32>().ok() != Some(version) {
            return Err(PyValueError::new_err(
                "unsupported settings package version",
            ));
        }
    }
    let out = PyDict::new(payload.py());
    if let Some(raw) = package.get_item("sections")? {
        let sections = raw.cast::<PyDict>().map_err(|_| {
            PyValueError::new_err("settings package sections must be a JSON object")
        })?;
        for (k, v) in sections.iter() {
            let key = k.extract::<String>()?;
            if allowed.contains(&key)
                && (selected == "all" || key == selected)
                && v.is_instance_of::<PyDict>()
            {
                out.set_item(k, v)?;
            }
        }
    }
    Ok(out)
}
