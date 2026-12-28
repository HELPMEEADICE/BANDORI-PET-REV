//! Static Python policy. The host supplies syntax facts from its own interpreter.
use crate::{invalid, Result};
use serde_json::{json, Value};

pub type Fact = (String, String, usize, Option<String>);

pub fn python_findings(path: &str, managed: bool, facts: Vec<Fact>) -> Result<Vec<Value>> {
    let mut findings = Vec::new();
    for (kind, name, line, attribute) in facts {
        let (rule, severity, permission) = match kind.as_str() {
            "import" | "from" => match name.split('.').next().unwrap_or_default() {
                "ctypes" => ("PY_NATIVE_MEMORY", "critical", "system.native"),
                "cffi" => ("PY_NATIVE_MEMORY", "critical", "system.native"),
                "subprocess" => ("PY_PROCESS", "high", "system.process"),
                "multiprocessing" => ("PY_PROCESS", "high", "system.process"),
                "socket" => ("PY_NETWORK", "high", "network"),
                "http" => ("PY_NETWORK", "high", "network"),
                "urllib" => ("PY_NETWORK", "high", "network"),
                "requests" => ("PY_NETWORK", "high", "network"),
                "os" => ("PY_OS_ACCESS", "high", "system"),
                "pathlib" => ("PY_FILESYSTEM", "high", "filesystem"),
                "shutil" => ("PY_FILESYSTEM", "high", "filesystem"),
                "tempfile" => ("PY_FILESYSTEM", "high", "filesystem"),
                "importlib" => ("PY_DYNAMIC_IMPORT", "high", "system.dynamic_code"),
                "marshal" => ("PY_OPAQUE_CODE", "critical", "system.dynamic_code"),
                "pickle" => ("PY_DESERIALIZATION", "high", "filesystem.read"),
                _ => continue,
            },
            "call" => match name.as_str() {
                "eval" => ("PY_DYNAMIC_EXEC", "critical", "system.dynamic_code"),
                "exec" => ("PY_DYNAMIC_EXEC", "critical", "system.dynamic_code"),
                "compile" => ("PY_DYNAMIC_EXEC", "critical", "system.dynamic_code"),
                "__import__" => ("PY_DYNAMIC_IMPORT", "critical", "system.dynamic_code"),
                "open" => ("PY_DIRECT_FILE", "high", "filesystem"),
                "breakpoint" => ("PY_DEBUGGER", "high", "system.debug"),
                "getattr" | "setattr" | "delattr" => match attribute.as_deref() {
                    None => ("PY_DYNAMIC_REFLECTION", "high", "system.dynamic_code"),
                    Some(attr) if attr.starts_with('_') => {
                        ("PY_PRIVATE_REFLECTION", "critical", "system.dynamic_code")
                    }
                    _ => continue,
                },
                _ => continue,
            },
            "attr" if name.starts_with("__") && name.ends_with("__") => {
                ("PY_DUNDER_REFLECTION", "high", "system.dynamic_code")
            }
            _ => continue,
        };
        if findings.len() >= 20_000 {
            return Err(invalid("Too many Python security findings"));
        }
        let evidence = match kind.as_str() {
            "import" => format!("import {name}"),
            "from" => format!("from {name} import ..."),
            "call" if rule == "PY_DYNAMIC_REFLECTION" => format!("{name}(..., dynamic_name)"),
            "call" if rule == "PY_PRIVATE_REFLECTION" => {
                format!("{name}(..., '{}')", attribute.unwrap_or_default())
            }
            "call" => format!("{name}(...)"),
            _ => name,
        };
        findings.push(json!({"rule":rule,"severity":severity,"inferred_permission":permission,
 "message":format!("Code directly uses {permission}; use the plugin capability API instead"),
 "line":line,"path":path,"evidence":evidence.chars().take(240).collect::<String>(),"blocking":managed}));
    }
    Ok(findings)
}
