use pet_config::{normalize::*, CLICK_REGIONS};
use pyo3::types::PySet;
use pyo3::{
    prelude::*,
    types::{PyBool, PyDict, PyList, PyString},
};

type Dict<'py> = Bound<'py, PyDict>;

// Keep free text as Python strings. JSON may contain lone surrogate escapes
// which cannot be converted to UTF-8. Only finite-choice fields need Rust str.
type Text<'py> = Bound<'py, PyString>;

fn string<'py>(value: &Bound<'py, PyAny>) -> PyResult<Text<'py>> {
    Ok(value
        .str()?
        .call_method0("strip")?
        .cast_into::<PyString>()?)
}

fn field<'py>(d: &Dict<'py>, key: &str) -> PyResult<Text<'py>> {
    match d.get_item(key)? {
        Some(v) => string(&v),
        None => Ok(PyString::new(d.py(), "")),
    }
}

fn first<'py>(d: &Dict<'py>, keys: &[&str]) -> PyResult<Text<'py>> {
    for key in keys {
        if let Some(v) = d.get_item(key)? {
            if v.is_truthy()? {
                return string(&v);
            }
        }
    }
    Ok(PyString::new(d.py(), ""))
}

#[pyfunction]
pub fn clean_user_key(value: &Text<'_>) -> String {
    user_key(&value.to_string_lossy())
}

#[pyfunction]
pub fn search_engine(value: &Text<'_>) -> &'static str {
    engine(value.to_string_lossy().trim())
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
    let name = first(d, &["name", "display_name"])?;
    let key = if flag(d, "key", false)? || flag(d, "id", false)? {
        clean_user_key(&first(d, &["key", "id"])?)
    } else if fallback.is_empty() {
        clean_user_key(&name)
    } else {
        user_key(fallback)
    };
    result.set_item("key", if key.is_empty() { "__default__" } else { &key })?;
    result.set_item("name", name)?;
    let avatar = first(d, &["avatar_color"])?;
    result.set_item(
        "avatar_color",
        if avatar.is_truthy()? {
            avatar
        } else {
            PyString::new(d.py(), color)
        },
    )?;
    result.set_item("avatar_path", first(d, &["avatar_path"])?)?;
    Ok(result)
}

#[pyfunction]
pub fn llm<'py>(d: &Dict<'py>) -> PyResult<Option<Dict<'py>>> {
    let name = field(d, "name")?;
    if !name.is_truthy()? {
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
        .map(|v| v.str().map(|s| s.to_string_lossy().into_owned()))
        .transpose()?
        .unwrap_or_default();
    out.set_item(
        "llm_api_mode",
        choice(&mode, "chat_completions", &["responses"]),
    )?;
    out.set_item(
        "llm_web_search_engine",
        engine(&field(d, "llm_web_search_engine")?.to_string_lossy()),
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

fn parts<'py>(d: &Dict<'py>, key: &str, tools: bool) -> PyResult<Vec<Text<'py>>> {
    let mut out = Vec::new();
    let Some(raw) = d.get_item(key)? else {
        return Ok(out);
    };
    let values = if let Ok(s) = raw.cast::<PyString>() {
        s.call_method1("split", (if tools { "," } else { " " },))?
    } else {
        raw
    };
    if let Ok(list) = values.cast::<PyList>() {
        for v in list {
            if v.is_truthy()? {
                let s = if tools { string(&v)? } else { v.str()? };
                if s.is_truthy()? {
                    out.push(s);
                }
            }
        }
    }
    Ok(out)
}

fn valid_mcp_permissions(server: &Dict<'_>) -> PyResult<bool> {
    // Normalization converts free text for display, but an invalid allowlist
    // must never turn into an enabled server with [] (all tools authorized).
    if let Some(enabled) = server.get_item("enabled")? {
        if !enabled.is_instance_of::<PyBool>() {
            return Ok(false);
        }
    }
    if let Some(kind) = server.get_item("transport")? {
        let Ok(kind) = kind.cast::<PyString>() else {
            return Ok(false);
        };
        if !matches!(
            kind.to_string_lossy().trim().to_ascii_lowercase().as_str(),
            "stdio" | "http" | "native"
        ) {
            return Ok(false);
        }
    }
    let Some(scope) = server.get_item("allowed_tools")? else {
        return Ok(true);
    };
    if let Ok(text) = scope.cast::<PyString>() {
        let text = text.to_string_lossy();
        return Ok(text.trim().is_empty() || text.split(',').any(|s| !s.trim().is_empty()));
    }
    let Ok(names) = scope.cast::<PyList>() else {
        return Ok(false);
    };
    for name in names {
        if !name.is_instance_of::<PyString>() || !string(&name)?.is_truthy()? {
            return Ok(false);
        }
    }
    Ok(true)
}

#[pyfunction]
pub fn mcp<'py>(servers: &Bound<'py, PyList>) -> PyResult<Vec<Dict<'py>>> {
    let seen = PySet::empty(servers.py())?;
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
        if !label.is_truthy()? || seen.contains(&label)? {
            continue;
        }
        seen.add(&label)?;
        let out = PyDict::new(d.py());
        let valid = valid_mcp_permissions(d)?;
        out.set_item("enabled", valid && flag(d, "enabled", true)?)?;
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
        out.set_item(
            "transport",
            transport(&field(d, "transport")?.to_string_lossy()),
        )?;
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
            if valid {
                choice(
                    &field(d, "require_approval")?
                        .to_string_lossy()
                        .to_lowercase(),
                    "always",
                    &["never"],
                )
            } else {
                "always"
            },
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
    for (key, default, min, max) in SCREEN_LIMITS {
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
        d.set_item(key, first(d, &[key])?)?;
    }
    for key in SCREEN_CHOICES {
        if d.contains(key)? {
            d.set_item(key, screen_choice(key, &field(d, key)?.to_string_lossy()))?;
        }
    }
    Ok(())
}

#[pyfunction]
#[pyo3(signature = (d, motions=None, expressions=None))]
pub fn actions<'py>(
    d: &Dict<'py>,
    motions: Option<&Bound<'py, PySet>>,
    expressions: Option<&Bound<'py, PySet>>,
) -> PyResult<Dict<'py>> {
    let out = PyDict::new(d.py());
    for key in [
        "default_motion",
        "default_expression",
        "click_motion_profile_name",
    ] {
        let value = field(d, key)?;
        if value.is_truthy()? {
            out.set_item(key, value)?;
        }
    }
    let actions = PyDict::new(d.py());
    if let Some(v) = d.get_item("click_motion_actions")? {
        if let Ok(map) = v.cast::<PyDict>() {
            for (key, val) in map {
                let region = key.str()?.to_string_lossy().into_owned();
                if !CLICK_REGIONS.iter().any(|r| r.key() == region) {
                    continue;
                }
                let (mut motion, mut expression) = if let Ok(item) = val.cast::<PyDict>() {
                    (first(item, &["motion"])?, first(item, &["expression"])?)
                } else if val.is_truthy()? {
                    (string(&val)?, PyString::new(d.py(), ""))
                } else {
                    continue;
                };
                if let Some(allowed) = motions {
                    if !allowed.contains(&motion)?
                        && !matches!(motion.to_str(), Ok("__random__" | "__none__"))
                    {
                        motion = PyString::new(d.py(), "");
                    }
                }
                if let Some(allowed) = expressions {
                    if !allowed.contains(&expression)? {
                        expression = PyString::new(d.py(), "");
                    }
                }
                if !motion.is_truthy()? && !expression.is_truthy()? {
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
