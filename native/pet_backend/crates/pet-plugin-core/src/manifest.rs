use crate::CoreError;
use pep440_rs::{Version, VersionSpecifiers};
use serde::Serialize;
use serde_json::{json, Value};
use std::collections::BTreeMap;

fn invalid(message: impl Into<String>) -> CoreError {
    CoreError::new("invalid_manifest", message)
}

/// Preserve the v1 regular expression, including its single-character alternative.
pub fn valid_plugin_id(id: &str) -> bool {
    let edge = |b: &u8| b.is_ascii_lowercase() || b.is_ascii_digit();
    matches!(id.len(), 1 | 3..=128)
        && id.as_bytes().first().is_some_and(edge)
        && id.as_bytes().last().is_some_and(edge)
        && id.bytes().all(|b| edge(&b) || b"._-".contains(&b))
}

fn arch(value: &str) -> String {
    match value.trim().to_ascii_lowercase().as_str() {
        "amd64" | "x64" | "x86-64" => "x86_64",
        "aarch64" | "arm64e" => "arm64",
        "i386" | "i686" | "win32" => "x86",
        other => other,
    }
    .to_owned()
}

fn check(spec: &str, version: &str, label: &str) -> Result<(), CoreError> {
    let error = || invalid(format!("Invalid {label} version constraint: '{spec}'"));
    let accepted = spec.parse::<VersionSpecifiers>().map_err(|_| error())?;
    let candidate = version.parse::<Version>().map_err(|_| error())?;
    if !accepted.contains(&candidate) {
        return Err(invalid(format!(
            "Plugin requires {label} {spec}, but {version} is running"
        )));
    }
    Ok(())
}

fn text(value: &Value) -> String {
    match value {
        Value::String(s) => s.trim().to_owned(),
        Value::Number(n) if n.as_f64() != Some(0.0) => n.to_string(),
        Value::Bool(true) => "True".to_owned(),
        _ => String::new(),
    }
}

fn list(value: &Value, label: &str) -> Result<Vec<String>, CoreError> {
    if value.is_null() {
        return Ok(Vec::new());
    }
    let mut result = Vec::new();
    let mut seen = std::collections::HashSet::new();
    for item in value
        .as_array()
        .ok_or_else(|| invalid(format!("{label} must be an array")))?
    {
        let s = text(item);
        if !s.is_empty() && seen.insert(s.clone()) {
            result.push(s);
        }
    }
    Ok(result)
}

#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct Manifest {
    pub schema_version: u32,
    pub id: String,
    pub name: String,
    pub version: String,
    pub api: String,
    pub app: String,
    pub language: String,
    pub execution: String,
    pub entrypoints: BTreeMap<String, String>,
    pub permissions: Value,
    pub platforms: Vec<String>,
    pub architectures: Vec<String>,
    pub update_url: String,
    pub description: String,
    pub author: String,
    pub homepage: String,
}

impl Manifest {
    pub fn from_bytes(
        payload: &[u8],
        app_version: &str,
        platform: &str,
        architecture: &str,
    ) -> Result<Self, CoreError> {
        let data = payload.strip_prefix(b"\xef\xbb\xbf").unwrap_or(payload);
        let value = serde_json::from_slice(data)
            .map_err(|e| invalid(format!("plugin.json is not valid UTF-8 JSON: {e}")))?;
        Self::parse(value, app_version, platform, architecture)
    }

    /// An empty application version requests offline inspection without compatibility checks.
    pub fn parse(
        mut raw: Value,
        app_version: &str,
        platform: &str,
        architecture: &str,
    ) -> Result<Self, CoreError> {
        if !raw.is_object() {
            return Err(invalid("plugin.json must contain a JSON object"));
        }
        let schema = match raw.get("schema_version") {
            None => Some(0),
            Some(Value::Number(n)) => n.as_f64().map(|x| x as i64),
            Some(Value::String(s)) => s.trim().parse::<i64>().ok(),
            Some(Value::Bool(b)) => Some(i64::from(*b)),
            _ => None,
        }
        .ok_or_else(|| invalid("schema_version must be an integer"))?;
        if schema != 1 {
            return Err(invalid(format!(
                "Unsupported plugin schema {schema}; expected 1"
            )));
        }
        let id = text(&raw["id"]).to_lowercase();
        if !valid_plugin_id(&id) {
            return Err(invalid("Plugin id must be 3-128 lowercase ASCII letters, digits, dots, dashes or underscores"));
        }
        let name = text(&raw["name"]);
        if name.is_empty() || name.chars().count() > 120 {
            return Err(invalid(
                "Plugin name is required and must be at most 120 characters",
            ));
        }
        let version = text(&raw["version"]);
        if version.parse::<Version>().is_err() {
            return Err(invalid(format!("Invalid plugin version: '{version}'")));
        }
        let api = text(&raw["api"]);
        let app = text(&raw["app"]);
        if api.is_empty() || app.is_empty() {
            return Err(invalid(
                "Both api and app compatibility constraints are required",
            ));
        }
        if !app_version.is_empty() {
            check(&api, "1.0", "plugin API")?;
            check(&app, app_version, "BandoriPet")?;
        }
        let language = text(&raw["language"]).to_lowercase();
        let mut execution = text(&raw["execution"]).to_lowercase();
        if execution.is_empty() {
            execution = "managed".to_owned();
        }
        if !matches!(language.as_str(), "python" | "wasm" | "lua") {
            return Err(invalid(format!(
                "Unsupported plugin language: '{language}'"
            )));
        }
        if !matches!(execution.as_str(), "managed" | "native") {
            return Err(invalid(format!(
                "Unsupported execution mode: '{execution}'"
            )));
        }
        if execution == "native" && language != "python" {
            return Err(invalid("Native plugins must use Python"));
        }
        let mut entrypoints = BTreeMap::new();
        if let Some(entries) = raw.get("entrypoints") {
            for (target, value) in entries
                .as_object()
                .ok_or_else(|| invalid("entrypoints must be an object"))?
            {
                let target = target.trim().to_lowercase();
                let path = text(value).replace('\\', "/");
                if target.is_empty() || path.is_empty() {
                    continue;
                }
                if path.starts_with('/')
                    || path.contains([':', '\0'])
                    || path.split('/').any(|part| part == "..")
                {
                    return Err(invalid(format!("Unsafe entrypoint path: '{path}'")));
                }
                entrypoints.insert(target, path);
            }
        }
        if execution == "managed" {
            if entrypoints.len() != 1 || !entrypoints.contains_key("worker") {
                return Err(invalid(
                    "Managed plugins require exactly the 'worker' entrypoint",
                ));
            }
        } else if entrypoints.is_empty()
            || entrypoints
                .keys()
                .any(|k| !matches!(k.as_str(), "chat" | "main" | "pet" | "radial" | "settings"))
        {
            return Err(invalid(
                "Native entrypoints must target one or more of: chat, main, pet, radial, settings",
            ));
        }
        let permissions = if raw.get("permissions").is_some() {
            raw["permissions"].take()
        } else {
            json!({})
        };
        if !permissions.is_object() {
            return Err(invalid("permissions must be an object"));
        }
        let platforms = list(&raw["platforms"], "platforms")?;
        if platforms
            .iter()
            .any(|v| !matches!(v.as_str(), "windows" | "linux" | "macos"))
        {
            return Err(invalid("platforms contains an unsupported platform name"));
        }
        if !app_version.is_empty()
            && !platforms.is_empty()
            && !platforms.iter().any(|v| v == platform)
        {
            return Err(invalid(format!(
                "Plugin does not support this platform ({platform})"
            )));
        }
        let architectures = list(&raw["architectures"], "architectures")?;
        let current = arch(architecture);
        if !app_version.is_empty()
            && !architectures.is_empty()
            && !architectures.iter().any(|v| arch(v) == current)
        {
            return Err(invalid(format!(
                "Plugin does not support this architecture ({current})"
            )));
        }
        Ok(Self {
            schema_version: 1,
            id,
            name,
            version,
            api,
            app,
            language,
            execution,
            entrypoints,
            permissions,
            platforms,
            architectures,
            update_url: text(&raw["update_url"]),
            description: text(&raw["description"]),
            author: text(&raw["author"]),
            homepage: text(&raw["homepage"]),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn v1_normalization_and_compatibility() {
        let mut raw = json!({"schema_version":"1","id":" Test.abc ","name":"測試","version":"1.2rc1+test","api":"~=1.0","app":">=1,<3","language":"Python","architectures":["AMD64"],"entrypoints":{"worker":"lib\\worker.py"}});
        let m = Manifest::parse(raw.clone(), "1.0", "windows", "x64").unwrap();
        assert_eq!(m.id, "test.abc");
        assert_eq!(m.entrypoints["worker"], "lib/worker.py");
        assert_eq!(m.execution, "managed");
        assert!(Manifest::parse(raw.clone(), "4", "windows", "x64").is_err());
        assert!(Manifest::parse(raw.clone(), "1", "linux", "arm64").is_err());
        for path in ["C:\\temp\\x.py", "../worker.py", "/x", "a/../x"] {
            raw["entrypoints"]["worker"] = json!(path);
            assert!(Manifest::parse(raw.clone(), "", "", "").is_err());
        }
    }
    #[test]
    fn id_grammar() {
        for valid in ["a", "a0x", "0.test-plugin_1"] {
            assert!(valid_plugin_id(valid));
        }
        for bad in ["", "a0", ".abc", "ABC", "a/b", "x..", "測試"] {
            assert!(!valid_plugin_id(bad));
        }
    }
}
