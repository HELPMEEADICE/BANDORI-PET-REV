use crate::{invalid, paths::files, safe_relative_name, signing::META, Result};
use regex::Regex;
use serde_json::{json, Value};
use std::{collections::BTreeSet, fs::File, io::Read, path::Path, sync::LazyLock};

type Rule = (&'static str, &'static str, &'static str);
const LUA: [(&str, Rule); 6] = [
    (
        r#"\brequire\s*\(?\s*['"]ffi['"]"#,
        ("LUA_FFI", "critical", "system.native"),
    ),
    (
        r#"\brequire\s*\(?\s*['"](?:socket|http|ssl)['"]"#,
        ("LUA_NETWORK", "high", "network"),
    ),
    (
        r"\b(?:os|io|debug)\s*\.",
        ("LUA_UNSAFE_LIBRARY", "high", "system"),
    ),
    (
        r"\b(?:load|loadstring|loadfile|dofile)\s*\(",
        ("LUA_DYNAMIC_CODE", "critical", "system.dynamic_code"),
    ),
    (
        r"\bpackage\s*\.\s*loadlib\b",
        ("LUA_BINARY_MODULE", "critical", "system.native"),
    ),
    (
        r"\bpython\s*\.",
        ("LUA_PYTHON_BRIDGE", "critical", "system.dynamic_code"),
    ),
];

struct Patterns {
    secret: Regex,
    encoded: Regex,
    url: Regex,
    lua: Vec<(Regex, Rule)>,
}
impl Patterns {
    fn new() -> std::result::Result<Self, regex::Error> {
        Ok(Self {
            secret: Regex::new(
                r#"(?i)(?:api[_-]?key|access[_-]?token|secret|password)\s*[:=]\s*['"][^'"]{12,}['"]"#,
            )?,
            encoded: Regex::new(r#"['"][A-Za-z0-9+/]{180,}={0,2}['"]"#)?,
            url: Regex::new(r#"(?i)https?://[^\s'"<>]{4,}"#)?,
            lua: LUA
                .iter()
                .map(|(pattern, rule)| Regex::new(pattern).map(|re| (re, *rule)))
                .collect::<std::result::Result<_, _>>()?,
        })
    }
}
static PATTERNS: LazyLock<std::result::Result<Patterns, regex::Error>> =
    LazyLock::new(Patterns::new);

fn finding(
    rule: &str,
    severity: &str,
    message: &str,
    path: &str,
    blocking: bool,
    permission: &str,
) -> Value {
    json!({"rule":rule,"severity":severity,"message":message,"path":path,"blocking":blocking,"inferred_permission":permission})
}

fn push(findings: &mut Vec<Value>, item: Value) -> Result<()> {
    if findings.len() >= 20_000 {
        return Err(invalid("Too many plugin security findings"));
    }
    findings.push(item);
    Ok(())
}

fn text_scan(
    text: &str,
    path: &str,
    lua: bool,
    managed: bool,
    findings: &mut Vec<Value>,
) -> Result<()> {
    let p = PATTERNS
        .as_ref()
        .map_err(|_| invalid("Could not initialize plugin scanner"))?;
    if lua {
        for (index, line) in text.lines().enumerate() {
            let code = line.split("--").next().unwrap_or_default();
            for (pattern, (rule, severity, permission)) in &p.lua {
                if let Some(m) = pattern.find(code) {
                    let mut f=finding(rule,severity,&format!("Lua source directly uses {permission}; use the plugin capability API instead"),path,managed,permission);
                    f["line"] = json!(index + 1);
                    f["evidence"] = json!(m.as_str().chars().take(160).collect::<String>());
                    push(findings, f)?;
                }
            }
        }
    }
    for (re, rule, message, blocking, permission) in [
        (
            &p.secret,
            "HARDCODED_SECRET",
            "Possible hard-coded secret found in plugin source",
            false,
            "secrets",
        ),
        (
            &p.encoded,
            "OPAQUE_ENCODED_BLOB",
            "Large encoded blob prevents meaningful source review",
            managed,
            "system.dynamic_code",
        ),
    ] {
        let (mut pos, mut line) = (0, 1);
        for m in re.find_iter(text) {
            line += text[pos..m.start()].bytes().filter(|&b| b == b'\n').count();
            pos = m.start();
            let mut f = finding(rule, "high", message, path, blocking, permission);
            f["line"] = json!(line);
            f["evidence"] = json!("[redacted]");
            push(findings, f)?;
        }
    }
    if p.url.is_match(text) {
        push(
            findings,
            finding(
                "REMOTE_URL",
                "low",
                "Plugin source contains a remote URL",
                path,
                false,
                "network",
            ),
        )?;
    }
    Ok(())
}

fn executable(magic: &[u8]) -> bool {
    [
        b"MZ".as_slice(),
        b"\x7fELF",
        b"\x1bLua",
        b"\x1bLJ",
        b"\xfe\xed\xfa\xce",
        b"\xce\xfa\xed\xfe",
        b"\xfe\xed\xfa\xcf",
        b"\xcf\xfa\xed\xfe",
    ]
    .iter()
    .any(|prefix| magic.starts_with(prefix))
}

/// Scan static content, returning relative source names for the host interpreter's
/// parser and valid WASM entrypoints for the worker's ABI validator. Never executes code.
pub fn scan(root: &Path, manifest: &Value, signed: bool) -> Result<Value> {
    let mut findings = Vec::new();
    let mut sources = Vec::new();
    let mut wasm = Vec::new();
    let managed = manifest["execution"] == "managed";
    let mut binary = false;
    let severity = if managed { "critical" } else { "high" };
    for entry in files(root)? {
        let name = &entry.name;
        if signed && META.contains(&name.as_str()) {
            continue;
        }
        let ext = entry
            .path
            .extension()
            .and_then(|s| s.to_str())
            .unwrap_or_default()
            .to_ascii_lowercase();
        let mut file = File::open(&entry.path)?;
        let mut header = [0; 16];
        let size =
            usize::try_from(entry.size.min(16)).map_err(|_| invalid("Invalid magic length"))?;
        let magic = &mut header[..size];
        file.read_exact(magic)?;
        let suffix = ext.as_str();
        let native = matches!(suffix, "pyd" | "so" | "dll" | "dylib" | "exe" | "bin");
        binary |= native;
        let issue = if matches!(suffix, "pickle" | "pkl" | "marshal")
            || (managed && magic.starts_with(&[0x80]))
        {
            Some((
                "OPAQUE_SERIALIZED_PAYLOAD",
                "critical",
                "Pickle or marshal payloads are not allowed in managed plugins",
                "system.dynamic_code",
            ))
        } else if matches!(suffix, "pyc" | "pyo" | "ljbc") {
            Some((
                "OPAQUE_COMPILED_CODE",
                "critical",
                "Compiled Python/Lua code cannot be security scanned",
                "system.dynamic_code",
            ))
        } else if native {
            Some((
                "NATIVE_BINARY",
                severity,
                "Plugin contains a native executable or library",
                "system.native",
            ))
        } else if executable(magic) {
            Some((
                "NATIVE_BINARY_MAGIC",
                severity,
                "File contents identify native or compiled executable code",
                "system.native",
            ))
        } else {
            None
        };
        if let Some((rule, sev, msg, perm)) = issue {
            push(&mut findings, finding(rule, sev, msg, name, managed, perm))?;
        } else if matches!(suffix, "py" | "lua") {
            if entry.size > 16 << 20 {
                return Err(invalid("Source exceeds 16 MiB parser limit"));
            }
            let mut bytes = magic.to_vec();
            file.take(entry.size - size as u64)
                .read_to_end(&mut bytes)?;
            let bytes = bytes.strip_prefix(b"\xef\xbb\xbf").unwrap_or(&bytes);
            if let Ok(text) = std::str::from_utf8(bytes) {
                text_scan(text, name, suffix == "lua", managed, &mut findings)?;
                sources.push(entry.name);
            } else {
                push(
                    &mut findings,
                    finding(
                        "UNREADABLE_SOURCE",
                        "high",
                        "Source file is not readable UTF-8 text",
                        name,
                        managed,
                        "",
                    ),
                )?;
            }
        }
    }

    let expected = match manifest["language"].as_str() {
        Some("python") => "py",
        Some("lua") => "lua",
        Some("wasm") => "wasm",
        _ => return Err(invalid("Unsupported plugin language")),
    };
    let base = root.canonicalize()?;
    let entries = manifest["entrypoints"]
        .as_object()
        .ok_or_else(|| invalid("entrypoints must be an object"))?;
    for entry in entries.values() {
        let name = entry
            .as_str()
            .ok_or_else(|| invalid("Invalid plugin entrypoint"))?;
        let path = base.join(safe_relative_name(name)?);
        if !path.is_file() || !path.canonicalize()?.starts_with(&base) {
            push(
                &mut findings,
                finding(
                    "MISSING_ENTRYPOINT",
                    "critical",
                    &format!("Declared entrypoint does not exist: {name}"),
                    name,
                    true,
                    "",
                ),
            )?;
        } else if !path
            .extension()
            .is_some_and(|ext| ext.eq_ignore_ascii_case(expected))
        {
            push(
                &mut findings,
                finding(
                    "ENTRYPOINT_LANGUAGE_MISMATCH",
                    "critical",
                    &format!(
                        "{} entrypoint must end with .{expected}",
                        manifest["language"].as_str().unwrap_or_default()
                    ),
                    name,
                    true,
                    "",
                ),
            )?;
        } else if expected == "wasm" {
            wasm.push(name);
        }
    }
    if binary
        && !managed
        && manifest["architectures"]
            .as_array()
            .is_none_or(Vec::is_empty)
    {
        push(
            &mut findings,
            finding(
                "NATIVE_ARCHITECTURE_UNDECLARED",
                "high",
                "Native binary packages should declare compatible architectures",
                "",
                false,
                "system.native",
            ),
        )?;
    }
    Ok(json!({"findings":findings,"sources":sources,"wasm":wasm}))
}

fn collect(value: &Value, prefix: &str, declared: &mut BTreeSet<String>) {
    let join = |name: &str| {
        if prefix.is_empty() {
            name.to_owned()
        } else {
            format!("{prefix}.{name}")
        }
    };
    match value {
        Value::Object(map) => {
            for (key, child) in map {
                let name = join(key);
                if !child.is_null()
                    && child != false
                    && !child.as_array().is_some_and(Vec::is_empty)
                    && !child.as_object().is_some_and(serde_json::Map::is_empty)
                {
                    declared.insert(name.clone());
                }
                collect(child, &name, declared);
            }
        }
        Value::Array(values) => declared.extend(values.iter().filter_map(Value::as_str).map(join)),
        _ => {}
    }
}

/// Merge host syntax diagnostics with the static scan before deciding installation policy.
pub fn report(
    manifest: &Value,
    mut findings: Vec<Value>,
    signature: Value,
    package_sha256: &str,
) -> Value {
    let mut declared = BTreeSet::new();
    collect(&manifest["permissions"], "", &mut declared);
    let inferred: BTreeSet<_> = findings
        .iter()
        .filter_map(|v| v["inferred_permission"].as_str())
        .filter(|v| !v.is_empty())
        .map(str::to_owned)
        .collect();
    for permission in &inferred {
        if !declared.iter().any(|item| {
            item == permission
                || permission
                    .strip_prefix(item)
                    .is_some_and(|s| s.starts_with('.'))
                || item
                    .strip_prefix(permission)
                    .is_some_and(|s| s.starts_with('.'))
        }) {
            findings.push(finding(
                "UNDECLARED_PERMISSION",
                "medium",
                &format!("Source appears to require undeclared permission: {permission}"),
                "",
                false,
                permission,
            ));
        }
    }
    if matches!(
        signature["status"].as_str(),
        Some("invalid" | "unavailable")
    ) {
        findings.push(finding(
            "INVALID_SIGNATURE",
            "critical",
            signature["message"].as_str().unwrap_or_default(),
            "",
            true,
            "",
        ));
    }
    let levels = ["info", "low", "medium", "high", "critical"];
    let mut level = 0;
    let mut blocked = false;
    for f in &mut findings {
        if !f.is_object() {
            *f = finding(
                "INVALID_FINDING",
                "critical",
                "Invalid scan result",
                "",
                true,
                "",
            );
        }
        level = level.max(levels.iter().position(|s| f["severity"] == *s).unwrap_or(0));
        blocked |= f["blocking"] == true;
        if f["recommendation"].as_str().is_none_or(str::is_empty) {
            f["recommendation"] = json!(if f["blocking"] == true
                && manifest["execution"] == "managed"
            {
                "Remove the boundary-bypassing code or publish an explicitly native Python plugin."
            } else {
                "Review the evidence, declare the minimum required permission, and document why it is needed."
            });
        }
    }
    json!({"scanner_version":"1.1.0","package_sha256":package_sha256,"risk":levels[level],"blocked":blocked,
        "findings":findings,"inferred_permissions":inferred,"declared_permissions":manifest["permissions"],"signature":signature})
}

fn inspect(path: &Path, app: &str, platform: &str, arch: &str) -> Result<Value> {
    crate::paths::real_directory(path)?;
    let file = path.join("plugin.json");
    let metadata = file.symlink_metadata()?;
    if !metadata.is_file() || crate::paths::link(&metadata) || metadata.len() > 2 << 20 {
        return Err(invalid("Invalid plugin.json"));
    }
    let mut bytes = Vec::new();
    File::open(file)?
        .take((2 << 20) + 1)
        .read_to_end(&mut bytes)?;
    if bytes.len() > 2 << 20 {
        return Err(invalid("Invalid plugin.json"));
    }
    let manifest = pet_plugin_core::Manifest::from_bytes(&bytes, app, platform, arch)?;
    let value = json!(manifest);
    let inspection = scan(path, &value, false)?;
    Ok(json!({"path":path.to_string_lossy(),"manifest":value,"scan":inspection}))
}

/// Inspect immediate plugin directories without executing code. Workers only
/// produce static results. Directory order, never completion order, decides IDs.
pub fn discover(root: &Path, app: &str, platform: &str, arch: &str) -> Result<Vec<Value>> {
    use std::{
        sync::atomic::{AtomicUsize, Ordering},
        thread,
    };
    crate::paths::real_directory(root)?;
    let mut children = std::fs::read_dir(root)?
        .take(crate::paths::COUNT_LIMIT + 1)
        .collect::<std::io::Result<Vec<_>>>()?;
    if children.len() > crate::paths::COUNT_LIMIT {
        return Err(invalid("Too many plugin directories"));
    }
    children.sort_by_key(|entry| entry.file_name());
    let bytes = AtomicUsize::new(0);
    let batch = |entries: &[std::fs::DirEntry]| -> Result<Vec<Value>> {
        let mut results = Vec::new();
        for entry in entries {
            if entry.file_type()?.is_file() {
                continue;
            }
            let path = entry.path();
            let row = inspect(&path, app, platform, arch)
                .unwrap_or_else(|e| json!({"path":path.to_string_lossy(),"error":e.to_string()}));
            // Match the registry limit, including untrusted aggregate diagnostics.
            let size = serde_json::to_vec(&row)
                .map_err(|_| invalid("Invalid plugin inspection"))?
                .len();
            if bytes.fetch_add(size, Ordering::Relaxed) + size > 128 << 20 {
                return Err(invalid("Plugin discovery results exceed 128 MiB"));
            }
            results.push(row);
        }
        Ok(results)
    };
    let workers = if children.len() < 32 {
        1
    } else {
        thread::available_parallelism()
            .map_or(1, usize::from)
            .min(4)
    };
    let mut reports = if workers == 1 {
        batch(&children)?
    } else {
        thread::scope(|scope| -> Result<Vec<Value>> {
            let mut handles = Vec::new();
            for chunk in children.chunks(children.len().div_ceil(workers)) {
                handles.push(thread::Builder::new().spawn_scoped(scope, move || batch(chunk))?);
            }
            let mut rows = Vec::new();
            for handle in handles {
                rows.extend(
                    handle
                        .join()
                        .map_err(|_| invalid("Plugin inspection failed"))??,
                );
            }
            Ok(rows)
        })?
    };
    let mut seen = BTreeSet::new();
    for row in &mut reports {
        if let Some(id) = row["manifest"]["id"].as_str() {
            if !seen.insert(id.to_owned()) {
                *row = json!({"path":row["path"],"error":"Duplicate plugin id"});
            }
        }
    }
    Ok(reports)
}
