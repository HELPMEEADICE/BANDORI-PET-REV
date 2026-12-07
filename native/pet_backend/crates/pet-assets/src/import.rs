//! Validate user models and publish complete character directories.

mod validate;
mod zip;

use std::collections::HashSet;
use std::fs;
use std::io;
use std::path::{Component, Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use walkdir::WalkDir;

use crate::manifest::read_json;

const CUSTOM_MARKER: &str = "_custom.json";

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum SourceKind {
    Folder,
    Vrm,
    Zip,
}

#[derive(Deserialize)]
pub(super) struct ImportRequest {
    source_kind: SourceKind,
    source: PathBuf,
    models_dir: PathBuf,
    character: String,
    costume_id: String,
}

#[derive(Serialize)]
pub(super) struct ImportedModel {
    character: String,
    costumes: Vec<String>,
}

#[derive(Debug, Serialize)]
#[serde(tag = "code", content = "params", rename_all = "snake_case")]
pub(super) enum ImportError {
    SourceMissing,
    InvalidName,
    NameExists {
        name: String,
    },
    NoModelJson,
    BadModelJson {
        detail: String,
    },
    MissingMoc,
    MissingTextures,
    MissingResource {
        resource: String,
    },
    UnsafeResourcePath {
        resource: String,
    },
    BadZip {
        #[serde(skip_serializing_if = "Option::is_none")]
        detail: Option<String>,
    },
    CopyFailed {
        detail: String,
    },
}

impl ImportError {
    fn copy(error: impl std::fmt::Display) -> Self {
        Self::CopyFailed {
            detail: error.to_string(),
        }
    }

    fn bad_zip(error: impl std::fmt::Display) -> Self {
        Self::BadZip {
            detail: Some(error.to_string()),
        }
    }
}

impl ImportRequest {
    pub(super) fn run(self) -> Result<ImportedModel, ImportError> {
        let source = &self.source;
        let label = file_name(source);
        let costumes = match self.source_kind {
            SourceKind::Folder if source.is_dir() => self.import_directory(source, &label)?,
            SourceKind::Zip if source.is_file() => {
                let extracted = tempfile::Builder::new()
                    .prefix("bandori_custom_model_")
                    .tempdir()
                    .map_err(ImportError::bad_zip)?;
                zip::extract(source, extracted.path())?;
                self.import_directory(extracted.path(), &label)?
            }
            SourceKind::Vrm if source.is_file() && is_vrm(source) => {
                let vrm = validate::vrm_files(source)?;
                self.check_destination()?;
                let id = self.costume_id("default");
                self.publish(&label, |stage| {
                    let destination = stage.join(&id);
                    fs::create_dir(&destination)?;
                    copy_file(source, &destination.join(&label))?;
                    if let Some(sidecar) = vrm.sidecar {
                        copy_file(&sidecar, &destination.join(file_name(&sidecar)))?;
                    }
                    for (relative, source) in vrm.motions {
                        let target = destination.join(relative);
                        if let Some(parent) = target.parent() {
                            fs::create_dir_all(parent)?;
                        }
                        copy_file(&source, &target)?;
                    }
                    Ok(())
                })?;
                vec![id]
            }
            _ => return Err(ImportError::SourceMissing),
        };
        Ok(ImportedModel {
            character: self.character,
            costumes,
        })
    }

    fn check_destination(&self) -> Result<(), ImportError> {
        if !is_name(&self.character) || (!self.costume_id.is_empty() && !is_name(&self.costume_id))
        {
            return Err(ImportError::InvalidName);
        }
        if self
            .models_dir
            .join(&self.character)
            .symlink_metadata()
            .is_ok()
        {
            return Err(self.name_exists());
        }
        Ok(())
    }

    fn name_exists(&self) -> ImportError {
        ImportError::NameExists {
            name: self.character.clone(),
        }
    }

    fn costume_id(&self, fallback: &str) -> String {
        if self.costume_id.is_empty() {
            fallback.to_owned()
        } else {
            self.costume_id.clone()
        }
    }

    fn import_directory(&self, source: &Path, label: &str) -> Result<Vec<String>, ImportError> {
        self.check_destination()?;
        let source = source.canonicalize().map_err(ImportError::copy)?;
        let manifests = find_manifests(&source);
        let mut costumes = Vec::with_capacity(manifests.len());
        match manifests.as_slice() {
            [] => return Err(ImportError::NoModelJson),
            [manifest] => {
                let directory = model_directory(manifest);
                let fallback = if directory == source {
                    "default".to_owned()
                } else {
                    file_name(directory)
                };
                costumes.push(self.costume_id(&fallback));
            }
            _ => {
                let mut used = HashSet::new();
                for manifest in &manifests {
                    let base = derived_costume_id(&file_name(model_directory(manifest)));
                    let mut id = base.clone();
                    let mut index = 2;
                    while !used.insert(id.clone()) {
                        id = format!("{base}_{index}");
                        index += 1;
                    }
                    costumes.push(id);
                }
            }
        }
        for manifest in &manifests {
            validate::model(manifest)?;
        }
        self.publish(label, |stage| {
            for (id, manifest) in costumes.iter().zip(&manifests) {
                if !is_name(id) {
                    return Err(io::Error::new(
                        io::ErrorKind::InvalidInput,
                        "Invalid costume directory name",
                    ));
                }
                copy_tree(model_directory(manifest), &stage.join(id))?;
            }
            Ok(())
        })?;
        Ok(costumes)
    }

    fn publish(
        &self,
        label: &str,
        populate: impl FnOnce(&Path) -> io::Result<()>,
    ) -> Result<(), ImportError> {
        fs::create_dir_all(&self.models_dir).map_err(ImportError::copy)?;
        let root = self.models_dir.canonicalize().map_err(ImportError::copy)?;
        let staging = tempfile::Builder::new()
            .prefix("_bandori_import_")
            .tempdir_in(&root)
            .map_err(ImportError::copy)?;
        let stage = staging.path().join("character");
        fs::create_dir(&stage).map_err(ImportError::copy)?;
        populate(&stage).map_err(ImportError::copy)?;

        #[derive(Serialize)]
        struct Marker<'a> {
            custom: bool,
            imported_at: u64,
            source: &'a str,
        }

        let marker = Marker {
            custom: true,
            imported_at: SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap_or_default()
                .as_secs(),
            source: label,
        };
        let marker = serde_json::to_string_pretty(&marker).map_err(ImportError::copy)?;
        #[cfg(windows)]
        let marker = marker.replace('\n', "\r\n");
        fs::write(stage.join(CUSTOM_MARKER), marker).map_err(ImportError::copy)?;
        let target = root.join(&self.character);
        rename_new_directory(&stage, &target).map_err(|error| {
            if error.kind() == io::ErrorKind::AlreadyExists || target.symlink_metadata().is_ok() {
                self.name_exists()
            } else {
                ImportError::copy(error)
            }
        })
    }
}

fn model_directory(path: &Path) -> &Path {
    path.parent()
        .filter(|parent| !parent.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."))
}

fn file_name(path: &Path) -> String {
    path.file_name()
        .unwrap_or_default()
        .to_string_lossy()
        .into_owned()
}

fn is_name(name: &str) -> bool {
    !name.contains(['/', '\\', ':', '\0'])
        && matches!(
            Path::new(name).components().next(),
            Some(Component::Normal(_))
        )
}

fn derived_costume_id(name: &str) -> String {
    let cleaned: String = name
        .chars()
        .filter(|&ch| ch >= ' ' && ch != '\u{7f}' && !"<>:\"/\\|?*".contains(ch))
        .collect();
    let mut name = cleaned.trim().trim_matches('.');
    while let Some(rest) = name.strip_prefix('_') {
        name = rest.trim_start();
    }
    let name: String = name.chars().take(64).collect();
    let name = name.trim();
    if name.is_empty() {
        "costume".to_owned()
    } else {
        name.to_owned()
    }
}

fn is_vrm(path: &Path) -> bool {
    path.extension()
        .is_some_and(|ext| ext.eq_ignore_ascii_case("vrm"))
}

fn find_manifests(root: &Path) -> Vec<PathBuf> {
    let mut manifests: Vec<_> = WalkDir::new(root)
        .min_depth(1)
        .into_iter()
        .filter_map(Result::ok)
        .filter(|entry| {
            entry.file_type().is_file() || (entry.path_is_symlink() && entry.path().is_file())
        })
        .map(|entry| entry.into_path())
        .filter(|path| is_vrm(path) || is_live2d_manifest(path))
        .collect();
    #[cfg(windows)]
    manifests.sort_by_cached_key(|path| {
        path.components()
            .map(|part| part.as_os_str().to_string_lossy().to_lowercase())
            .collect::<Vec<_>>()
    });
    #[cfg(not(windows))]
    manifests.sort();
    manifests
}

fn is_live2d_manifest(path: &Path) -> bool {
    let name = file_name(path);
    let has_json_extension = if cfg!(windows) {
        name.to_ascii_lowercase().ends_with(".json")
    } else {
        name.ends_with(".json")
    };
    if !has_json_extension
        || matches!(
            name.as_str(),
            CUSTOM_MARKER | "outfit.json" | "band.json" | "config.json"
        )
    {
        return false;
    }
    name.eq_ignore_ascii_case("model.json")
        || name.ends_with(".model.json")
        || name.ends_with(".model3.json")
        || (path
            .canonicalize()
            .is_ok_and(|file| file.starts_with(model_directory(path)))
            && read_json(path).is_ok_and(|data| {
                data["model"].is_string() || data["FileReferences"]["Moc"].is_string()
            }))
}

fn copy_tree(source: &Path, dest: &Path) -> io::Result<()> {
    let source = source.canonicalize()?;
    if dest.starts_with(&source) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "The models directory is inside the source costume",
        ));
    }
    for entry in WalkDir::new(&source).follow_links(true) {
        let entry = entry?;
        let path = entry.path();
        let target = dest.join(path.strip_prefix(&source).expect("walk stays under source"));
        let resolved = path.canonicalize()?;
        if !resolved.starts_with(&source) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                format!("Link escapes the source costume: {}", path.display()),
            ));
        }
        if entry.file_type().is_dir() {
            fs::create_dir(&target)?;
        } else if entry.file_type().is_file() {
            copy_file(&resolved, &target)?;
        } else {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!("Unsupported model file: {}", path.display()),
            ));
        }
    }
    Ok(())
}

fn copy_file(source: &Path, target: &Path) -> io::Result<()> {
    #[cfg(not(windows))]
    let metadata = source.metadata()?;
    fs::copy(source, target)?;
    #[cfg(not(windows))]
    filetime::set_file_times(
        target,
        filetime::FileTime::from_last_access_time(&metadata),
        filetime::FileTime::from_last_modification_time(&metadata),
    )?;
    Ok(())
}

#[cfg(any(target_os = "linux", target_os = "macos"))]
fn rename_new_directory(source: &Path, target: &Path) -> io::Result<()> {
    use rustix::fs::{renameat_with, RenameFlags, CWD};
    renameat_with(CWD, source, CWD, target, RenameFlags::NOREPLACE).map_err(Into::into)
}

#[cfg(windows)]
fn rename_new_directory(source: &Path, target: &Path) -> io::Result<()> {
    use std::os::windows::ffi::OsStrExt;
    use windows_sys::Win32::Storage::FileSystem::MoveFileW;

    let wide = |path: &Path| {
        path.as_os_str()
            .encode_wide()
            .chain([0])
            .collect::<Vec<_>>()
    };
    let source = wide(source);
    let target = wide(target);
    // Both paths are canonical absolute paths held in NUL-terminated buffers.
    if unsafe { MoveFileW(source.as_ptr(), target.as_ptr()) } == 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

#[cfg(not(any(windows, target_os = "linux", target_os = "macos")))]
fn rename_new_directory(source: &Path, target: &Path) -> io::Result<()> {
    if target.symlink_metadata().is_ok() {
        return Err(io::ErrorKind::AlreadyExists.into());
    }
    fs::rename(source, target)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn publish_preserves_a_destination_created_while_staging() {
        let root = tempfile::tempdir().unwrap();
        let request = ImportRequest {
            source_kind: SourceKind::Folder,
            source: root.path().join("source"),
            models_dir: root.path().join("models"),
            character: "Existing".into(),
            costume_id: "default".into(),
        };
        let existing = request.models_dir.join(&request.character);
        let result = request.publish("source", |stage| {
            fs::write(stage.join("model.moc"), b"new data")?;
            fs::create_dir(&existing)
        });

        assert!(matches!(result, Err(ImportError::NameExists { name }) if name == "Existing"));
        assert_eq!(fs::read_dir(&existing).unwrap().count(), 0);
        assert_eq!(fs::read_dir(&request.models_dir).unwrap().count(), 1);
    }
}
