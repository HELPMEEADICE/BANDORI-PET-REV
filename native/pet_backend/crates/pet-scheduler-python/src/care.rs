use pet_scheduler::care::{self, Care};
use pyo3::prelude::*;
use pyo3::types::PyDict;

type Dict<'py> = Bound<'py, PyDict>;

fn child<'py>(d: &Dict<'py>, key: &str) -> PyResult<Dict<'py>> {
    Ok(d.get_item(key)?
        .and_then(|v| v.cast_into::<PyDict>().ok())
        .unwrap_or_else(|| PyDict::new(d.py())))
}

fn boolean(d: &Dict<'_>, key: &str, default: bool) -> PyResult<bool> {
    let Some(value) = d.get_item(key)? else {
        return Ok(default);
    };
    if value.is_instance_of::<pyo3::types::PyInt>()
        || value.is_instance_of::<pyo3::types::PyFloat>()
    {
        return value.is_truthy();
    }
    Ok(
        match value.str()?.to_str()?.trim().to_lowercase().as_str() {
            "true" | "1" | "on" | "enabled" | "yes" => true,
            "false" | "0" | "off" | "disabled" | "no" => false,
            _ => default,
        },
    )
}

fn string(d: &Dict<'_>, key: &str) -> PyResult<String> {
    if let Some(value) = d.get_item(key)? {
        if value.is_truthy()? {
            return Ok(value.str()?.to_str()?.to_owned());
        }
    }
    Ok(String::new())
}

#[pyfunction]
fn normalize_care<'py>(raw: &Dict<'py>, start: &str, end: &str) -> PyResult<Dict<'py>> {
    let py = raw.py();
    let builtins = py.import("builtins")?;
    let int = builtins.getattr("int")?;
    let float = builtins.getattr("float")?;
    let out = PyDict::new(py);
    let base = raw
        .get_item("global_cooldown_minutes")?
        .and_then(|v| int.call1((v,)).ok())
        .map(|v| -> PyResult<u16> {
            if v.lt(5)? {
                Ok(5)
            } else if v.gt(120)? {
                Ok(120)
            } else {
                v.extract()
            }
        })
        .transpose()?
        .unwrap_or(30);
    out.set_item("enabled", boolean(raw, "enabled", true)?)?;
    out.set_item("global_cooldown_minutes", base)?;
    out.set_item(
        "quiet_hours_enabled",
        boolean(raw, "quiet_hours_enabled", false)?,
    )?;
    out.set_item(
        "quiet_start",
        if start.is_empty() { "23:30" } else { start },
    )?;
    out.set_item("quiet_end", if end.is_empty() { "08:00" } else { end })?;
    for key in ["last_care_at", "last_screen_awareness_at"] {
        out.set_item(key, string(raw, key)?)?;
    }
    out.set_item(
        "last_skip_reason",
        string(raw, "last_skip_reason")?
            .chars()
            .take(160)
            .collect::<String>(),
    )?;
    let rules = PyDict::new(py);
    let items = child(raw, "state_rules")?;
    for state in care::STATES {
        let item = child(&items, state)?;
        let scale = item
            .get_item("cooldown_multiplier")?
            .and_then(|v| float.call1((v,)).ok())
            .and_then(|n| n.extract::<f64>().ok());
        let (mode, scale) =
            care::normalize_rule(state, &string(&item, "mode")?.trim().to_lowercase(), scale);
        let rule = PyDict::new(py);
        rule.set_item("mode", mode)?;
        rule.set_item("cooldown_multiplier", scale)?;
        for key in ["allow_screen_awareness", "allow_lifestyle_reminders"] {
            rule.set_item(key, boolean(&item, key, true)?)?;
        }
        rules.set_item(state, rule)?;
    }
    out.set_item("state_rules", rules)?;
    Ok(out)
}

type Parameters = (bool, u16, Option<(u16, u16)>, String, f64, bool, bool);
fn policy(p: &Parameters) -> Care<'_> {
    Care {
        enabled: p.0,
        base: p.1,
        quiet: p.2,
        mode: &p.3,
        multiplier: p.4,
        screen: p.5,
        lifestyle: p.6,
    }
}

#[pyfunction]
fn screen_ready(params: Parameters, minute: u16, anchor: i64, last: Option<i64>) -> i64 {
    policy(&params).screen_ready(minute, anchor, last)
}

#[pyfunction]
fn evaluate_care(
    params: Parameters,
    minute: u16,
    state: &str,
    kind: &str,
    subkind: &str,
    bypass: bool,
    elapsed: Option<f64>,
) -> (String, Option<u16>, &'static str) {
    let d = policy(&params).evaluate(minute, state, kind, subkind, bypass, elapsed);
    (d.reason, d.delay, d.tone)
}

#[pyfunction]
fn mark_care<'a>(
    last: &'a str,
    screen: &'a str,
    now: &'a str,
    kind: &str,
    skip: &str,
) -> (&'a str, &'a str, String) {
    care::mark(last, screen, now, kind, skip)
}

pub fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(normalize_care, module)?)?;
    module.add_function(wrap_pyfunction!(screen_ready, module)?)?;
    module.add_function(wrap_pyfunction!(evaluate_care, module)?)?;
    module.add_function(wrap_pyfunction!(mark_care, module)?)
}
