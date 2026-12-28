use crate::{valid_plugin_id, CoreError};
use serde_json::Value;
use std::path::{Component, Path, PathBuf};
use std::{fs, io};

fn invalid() -> CoreError {
    CoreError::new("invalid_path", "Plugin data path is invalid")
}

pub(crate) fn no_redirect(path: &Path) -> Result<(), CoreError> {
    match fs::symlink_metadata(path) {
        Ok(meta) => {
            #[cfg(windows)]
            {
                use std::os::windows::fs::MetadataExt;
                if meta.file_attributes() & 0x400 != 0 {
                    return Err(invalid());
                }
            }
            if meta.is_symlink() {
                return Err(invalid());
            }
            Ok(())
        }
        Err(err) if err.kind() == io::ErrorKind::NotFound => Ok(()),
        Err(_) => Err(invalid()),
    }
}

pub(crate) fn data_root(data: &Path, plugin: &str) -> Result<PathBuf, CoreError> {
    if !valid_plugin_id(plugin) {
        return Err(invalid());
    }
    let dir = data.join(plugin);
    no_redirect(&dir)?;
    Ok(dir)
}

pub fn storage_path(data: &Path, plugin: &str) -> Result<PathBuf, CoreError> {
    let file = data_root(data, plugin)?.join("storage.json");
    no_redirect(&file)?;
    Ok(file)
}

// Resolve existing ancestors before appending a not-yet-created tail. A dangling
// link must fail rather than being mistaken for a future plain directory.
fn resolve(path: &Path) -> io::Result<PathBuf> {
    let mut base = PathBuf::new();
    if !path.is_absolute() {
        base = std::env::current_dir()?;
    }
    for part in path.components() {
        match part {
            Component::Prefix(_) | Component::RootDir => base.push(part),
            Component::CurDir => {}
            Component::ParentDir => {
                base.pop();
            }
            Component::Normal(name) => {
                #[cfg(windows)]
                if name.to_string_lossy().contains(':')
                    || name.to_string_lossy().ends_with([' ', '.'])
                {
                    return Err(io::ErrorKind::InvalidInput.into());
                }
                base.push(name);
                match fs::symlink_metadata(&base) {
                    Ok(_) => base = base.canonicalize()?,
                    Err(err) if err.kind() == io::ErrorKind::NotFound => {}
                    Err(err) => return Err(err),
                }
            }
        }
    }
    Ok(base)
}

fn expand(path: &Path) -> PathBuf {
    if let Ok(rest) = path.strip_prefix("~") {
        if let Some(home) = std::env::home_dir() {
            return home.join(rest);
        }
    }
    path.to_owned()
}

pub fn resolve_path(
    data: &Path,
    plugin: &str,
    grants: &Value,
    mode: &str,
    value: &Path,
) -> Result<PathBuf, CoreError> {
    let denied = || {
        CoreError::new(
            "permission_denied",
            format!("Path is outside approved {mode} roots"),
        )
    };
    if !matches!(mode, "read" | "write") {
        return Err(denied());
    }
    let root = data_root(data, plugin)?;
    let path = resolve(&root.join(expand(value))).map_err(|_| denied())?;
    if path.starts_with(resolve(&root).map_err(|_| denied())?) {
        return Ok(path);
    }
    if let Some(roots) = grants["filesystem"][mode].as_array() {
        for grant in roots
            .iter()
            .filter_map(Value::as_str)
            .filter(|s| !s.is_empty())
        {
            let allowed = grant.replace("$PLUGIN_DATA", &root.to_string_lossy());
            if resolve(&expand(Path::new(&allowed))).is_ok_and(|dir| path.starts_with(dir)) {
                return Ok(path);
            }
        }
    }
    Err(denied())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    #[test]
    fn boundaries() {
        let tmp = tempfile::tempdir().unwrap();
        let d = tmp.path();
        let none = json!({});
        assert!(resolve_path(d, "abc", &none, "write", Path::new("new/a")).is_ok());
        assert!(resolve_path(d, "abc", &none, "write", Path::new("../abcd/a")).is_err());
        assert!(storage_path(d, "../abc").is_err());
        let grants = json!({"filesystem":{"read":[d.join("shared")]}});
        assert!(resolve_path(d, "abc", &grants, "read", Path::new("../shared/a")).is_ok());
        assert!(resolve_path(d, "abc", &grants, "write", Path::new("../shared/a")).is_err());
    }
    #[cfg(unix)]
    #[test]
    fn directory_link_cannot_escape() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path();
        fs::create_dir(root.join("other")).unwrap();
        std::os::unix::fs::symlink(root.join("other"), root.join("abc")).unwrap();
        assert!(storage_path(root, "abc").is_err());
        assert!(resolve_path(root, "abc", &json!({}), "read", Path::new("x")).is_err());
    }
}
