use std::path::Path;

/// Identify only the two legacy commands belonging to this installation.
/// Configured cwd and explicit arguments remain part of the approval. Resolve
/// the parent since an installed app may omit the Python launcher entirely.
pub fn bundled_server(
    command: &str,
    script: &Path,
    cwd: &Path,
    assets: &Path,
) -> Option<&'static str> {
    let interpreter = Path::new(command).file_name()?.to_str()?;
    if !matches!(
        interpreter,
        "python" | "python3" | "python.exe" | "pythonw.exe" | "python3.exe"
    ) {
        return None;
    }
    let name = match script.file_name()?.to_str()? {
        "filesystem_mcp_server.py" => "filesystem-mcp-server",
        "bandori_mcp_server.py" => "bandori-mcp-server",
        _ => return None,
    };
    let path = if cwd.as_os_str().is_empty() {
        assets
    } else {
        cwd
    }
    .join(script);
    let parent = path.parent()?.canonicalize().ok()?;
    (parent == assets.canonicalize().ok()? && !path.is_symlink()).then_some(name)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn maps_the_same_installed_launcher_with_explicit_or_default_cwd() {
        let installation = tempfile::tempdir().unwrap();
        let root = installation.path();
        let script = Path::new("bandori_mcp_server.py");
        for cwd in [root, Path::new("")] {
            assert_eq!(
                bundled_server("python", script, cwd, root),
                Some("bandori-mcp-server")
            );
        }
        let other = tempfile::tempdir().unwrap();
        assert_eq!(bundled_server("python3", script, other.path(), root), None);
        assert_eq!(bundled_server("python3", Path::new("-m"), root, root), None);
        assert_eq!(bundled_server("custom", script, root, root), None);
        assert_eq!(
            bundled_server("python", &root.join(script), other.path(), root),
            Some("bandori-mcp-server")
        );
    }

    #[cfg(unix)]
    #[test]
    fn does_not_redirect_a_user_selected_symlink() {
        let temp = tempfile::tempdir().unwrap();
        let script = temp.path().join("filesystem_mcp_server.py");
        std::os::unix::fs::symlink("external.py", &script).unwrap();
        assert_eq!(
            bundled_server("python", &script, temp.path(), temp.path()),
            None
        );
    }
}
