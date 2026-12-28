use pet_config::{normalize::*, CLICK_REGIONS};
use pyo3::{
    prelude::*,
    types::{PyBool, PyDict, PyList, PyString},
};
use std::collections::HashSet;

type Dict<'py> = Bound<'py, PyDict>;

fn string(value: &Bound<'_, PyAny>) -> PyResult<String> {
    value.str()?.call_method0("strip")?.extract()
}

fn field(d: &Dict<'_>, key: &str) -> PyResult<String> {
    d.get_item(key)?
        .as_ref()
        .map(string)
        .transpose()
        .map(Option::unwrap_or_default)
}

fn first(d: &Dict<'_>, keys: &[&str], default: &str) -> PyResult<String> {
    for key in keys {
        if let Some(v) = d.get_item(key)? {
            if v.is_truthy()? {
                return string(&v);
            }
        }
    }
    Ok(default.trim().to_owned())
}

fn flag(d: &Dict<'_>, key: &str, default: bool) -> PyResult<bool> {
    d.get_item(key)?.map_or(Ok(default), |v| v.is_truthy())
}

// Python int() also accepts numeric strings and arbitrarily large integers.
fn number(d: &Dict<'_>, key: &str, default: i64) -> PyResult<i64> {
    let Some(v) = d.get_item(key)? else {
        return Ok(default);
    };
    let py = d.py();
    let n = match py.get_type::<pyo3::types::PyInt>().call1((v,)) {
        Ok(n) => n,
        Err(e)
            if e.is_instance_of::<pyo3::exceptions::PyTypeError>(py)
                || e.is_instance_of::<pyo3::exceptions::PyValueError>(py)
                || e.is_instance_of::<pyo3::exceptions::PyOverflowError>(py) =>
        {
            return Ok(default)
        }
        Err(e) => return Err(e),
    };
    Ok(if n.lt(0)? {
        -1
    } else {
        n.extract().unwrap_or(i64::MAX)
    })
}

#[pyfunction]
pub fn user<'py>(d: &Dict<'py>, fallback: &str, color: &str) -> PyResult<Dict<'py>> {
    let result = PyDict::new(d.py());
    let name = first(d, &["name", "display_name"], "")?;
    let key = user_key(&first(
        d,
        &["key", "id"],
        if fallback.is_empty() { &name } else { fallback },
    )?);
    result.set_item("key", if key.is_empty() { "__default__" } else { &key })?;
    result.set_item("name", name)?;
    let avatar = first(d, &["avatar_color"], "")?;
    result.set_item(
        "avatar_color",
        if avatar.is_empty() { color } else { &avatar },
    )?;
    result.set_item("avatar_path", first(d, &["avatar_path"], "")?)?;
    Ok(result)
}

#[pyfunction]
pub fn llm<'py>(d: &Dict<'py>) -> PyResult<Option<Dict<'py>>> {
    let name = field(d, "name")?;
    if name.is_empty() {
        return Ok(None);
    }
    let out = PyDict::new(d.py());
    out.set_item("name", name)?;
    for key in [
        "llm_api_url",
        "llm_api_key",
        "llm_model_id",
        "llm_aux_api_url",
        "llm_aux_api_key",
        "llm_aux_model_id",
    ] {
        out.set_item(key, field(d, key)?)?;
    }
    for key in ["llm_enable_thinking", "llm_aux_enable_thinking"] {
        out.set_item(
            key,
            d.get_item(key)?.filter(|v| v.is_instance_of::<PyBool>()),
        )?;
    }
    for (key, default) in [
        ("llm_aux_vision_fallback_enabled", false),
        ("llm_live2d_outfit_recognition_enabled", false),
        ("llm_web_search_enabled", false),
        ("llm_web_search_show_sources", true),
        ("llm_web_fetch_enabled", false),
        ("llm_auto_continue_enabled", false),
        ("llm_cross_chat_history_enabled", true),
        ("llm_show_reasoning", true),
    ] {
        out.set_item(key, flag(d, key, default)?)?;
    }
    let mode = d
        .get_item("llm_api_mode")?
        .map(|v| v.str()?.extract::<String>())
        .transpose()?
        .unwrap_or_default();
    out.set_item(
        "llm_api_mode",
        choice(&mode, "chat_completions", &["responses"]),
    )?;
    out.set_item(
        "llm_web_search_engine",
        engine(&field(d, "llm_web_search_engine")?),
    )?;
    let key = "llm_auto_continue_max_turns";
    out.set_item(key, number(d, key, 5)?.clamp(1, 20))?;
    for (key, default) in [
        ("llm_chat_history_message_limit", 40),
        ("llm_compact_history_message_limit", 12),
    ] {
        out.set_item(key, history_limit(number(d, key, default)?))?;
    }
    Ok(Some(out))
}

fn parts(d: &Dict<'_>, key: &str, tools: bool) -> PyResult<Vec<String>> {
    let mut out = Vec::new();
    if let Some(raw) = d.get_item(key)? {
        if let Ok(s) = raw.cast::<PyString>() {
            for part in s.to_str()?.split(if tools { ',' } else { ' ' }) {
                let part = if tools { part.trim() } else { part };
                if !part.is_empty() {
                    out.push(part.to_owned());
                }
            }
        } else if let Ok(list) = raw.cast::<PyList>() {
            for v in list {
                if v.is_truthy()? {
                    let s = if tools {
                        string(&v)?
                    } else {
                        v.str()?.extract()?
                    };
                    if !s.is_empty() {
                        out.push(s);
                    }
                }
            }
        }
    }
    Ok(out)
}

#[pyfunction]
pub fn mcp<'py>(servers: &Bound<'py, PyList>) -> PyResult<Vec<Dict<'py>>> {
    let mut seen = HashSet::new();
    let mut result = Vec::new();
    for raw in servers {
        let Ok(d) = raw.cast::<PyDict>() else {
            continue;
        };
        let label = if flag(d, "label", false)? {
            field(d, "label")?
        } else {
            field(d, "server_label")?
        };
        if label.is_empty() || !seen.insert(label.clone()) {
            continue;
        }
        let out = PyDict::new(d.py());
        out.set_item("enabled", flag(d, "enabled", true)?)?;
        out.set_item("label", label)?;
        for key in [
            "description",
            "command",
            "cwd",
            "connector_id",
            "authorization",
        ] {
            out.set_item(key, field(d, key)?)?;
        }
        out.set_item("transport", transport(&field(d, "transport")?))?;
        out.set_item("args", parts(d, "args", false)?)?;
        out.set_item("allowed_tools", parts(d, "allowed_tools", true)?)?;
        out.set_item(
            "url",
            if flag(d, "url", false)? {
                field(d, "url")?
            } else {
                field(d, "server_url")?
            },
        )?;
        out.set_item(
            "require_approval",
            choice(
                &field(d, "require_approval")?.to_lowercase(),
                "always",
                &["never"],
            ),
        )?;
        out.set_item(
            "timeout_seconds",
            number(d, "timeout_seconds", 30)?.clamp(3, 120),
        )?;
        if d.contains("max_concurrency")? {
            out.set_item(
                "max_concurrency",
                number(d, "max_concurrency", 1)?.clamp(1, 128),
            )?;
        }
        for key in ["env", "headers"] {
            let values = PyDict::new(d.py());
            if let Some(v) = d.get_item(key)? {
                if let Ok(map) = v.cast::<PyDict>() {
                    for (k, v) in map {
                        values.set_item(k.str()?, v.str()?)?;
                    }
                    out.set_item(key, values)?;
                    continue;
                }
            }
            if key == "env" {
                out.set_item(key, values)?;
            }
        }
        result.push(out);
    }
    Ok(result)
}

#[pyfunction]
pub fn screen(d: &Dict<'_>) -> PyResult<()> {
    for (key, default, min, max) in [
        ("screen_awareness_interval_minutes", 30, 5, 120),
        ("screen_awareness_max_screenshot_width", 1920, 640, 1920),
    ] {
        if d.contains(key)? {
            d.set_item(key, number(d, key, default)?.clamp(min, max))?;
        }
    }
    for key in [
        "screen_awareness_include_process_name",
        "screen_awareness_include_window_title",
    ] {
        if d.contains(key)? {
            d.set_item(key, flag(d, key, false)?)?;
        }
    }
    let key = "screen_awareness_enabled";
    if let Some(v) = d.get_item(key)? {
        d.set_item(key, v.is_instance_of::<PyBool>() && v.is_truthy()?)?;
    }
    let key = "screen_awareness_character";
    if d.contains(key)? {
        d.set_item(key, first(d, &[key], "")?)?;
    }
    let key = "screen_awareness_character_mode";
    if d.contains(key)? {
        d.set_item(
            key,
            choice(&field(d, key)?, "random_visible", &["default", "fixed"]),
        )?;
    }
    for (key, default, alt) in [
        ("screen_awareness_model_mode", "main", "aux"),
        ("screen_awareness_display_mode", "floating", "system"),
    ] {
        if d.contains(key)? {
            d.set_item(key, choice(&field(d, key)?.to_lowercase(), default, &[alt]))?;
        }
    }
    Ok(())
}

#[pyfunction]
pub fn actions<'py>(d: &Dict<'py>) -> PyResult<Dict<'py>> {
    let out = PyDict::new(d.py());
    for key in [
        "default_motion",
        "default_expression",
        "click_motion_profile_name",
    ] {
        let value = field(d, key)?;
        if !value.is_empty() {
            out.set_item(key, value)?;
        }
    }
    let actions = PyDict::new(d.py());
    if let Some(v) = d.get_item("click_motion_actions")? {
        if let Ok(map) = v.cast::<PyDict>() {
            for (key, val) in map {
                let region = key.str()?.extract::<String>()?;
                if !CLICK_REGIONS.iter().any(|r| r.key() == region) {
                    continue;
                }
                let (motion, expression) = if let Ok(item) = val.cast::<PyDict>() {
                    (
                        first(item, &["motion"], "")?,
                        first(item, &["expression"], "")?,
                    )
                } else if val.is_truthy()? {
                    (string(&val)?, String::new())
                } else {
                    continue;
                };
                if motion.is_empty() && expression.is_empty() {
                    continue;
                }
                let item = PyDict::new(d.py());
                item.set_item("motion", motion)?;
                item.set_item("expression", expression)?;
                actions.set_item(region, item)?;
            }
        }
    }
    if !actions.is_empty() {
        out.set_item("click_motion_actions", actions)?;
    }
    Ok(out)
}
