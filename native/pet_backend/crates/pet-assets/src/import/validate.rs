use std::path::{Path, PathBuf};

use serde_json::Value;

use super::{is_vrm, model_directory, ImportError};
use crate::manifest::{
    live2d_resources, read_json, read_vrm_manifest, read_vrm_sidecar, vrm_sidecar,
};

fn bad_model(error: impl std::fmt::Display) -> ImportError {
    ImportError::BadModelJson {
        detail: error.to_string(),
    }
}

pub(super) fn model(path: &Path) -> Result<(), ImportError> {
    if is_vrm(path) {
        vrm_files(path)?;
        return Ok(());
    }

    let base = model_directory(path).canonicalize().map_err(bad_model)?;
    ensure_inside(path, &base)?;
    let data = read_json(path).map_err(bad_model)?;
    if !data.is_object() {
        return Err(bad_model("not an object"));
    }
    let refs = &data["FileReferences"];
    let cubism3 = refs["Moc"].is_string();
    let (model, textures) = live2d_resources(&data, cubism3);
    let moc = model
        .as_str()
        .filter(|moc| !moc.is_empty())
        .ok_or(ImportError::MissingMoc)?;
    require_resource(&base, moc)?;
    let textures = textures
        .as_array()
        .filter(|textures| !textures.is_empty())
        .ok_or(ImportError::MissingTextures)?;
    for texture in textures {
        let texture = texture
            .as_str()
            .ok_or_else(|| ImportError::MissingResource {
                resource: match texture {
                    Value::Null => "None".to_owned(),
                    Value::Bool(true) => "True".to_owned(),
                    Value::Bool(false) => "False".to_owned(),
                    _ => texture.to_string(),
                },
            })?;
        require_resource(&base, texture)?;
    }
    if cubism3 {
        for name in ["Physics", "Pose", "DisplayInfo"] {
            if let Some(resource) = refs[name].as_str().filter(|value| !value.trim().is_empty()) {
                require_resource(&base, resource)?;
            }
        }
        let motions = refs["Motions"]
            .as_object()
            .into_iter()
            .flat_map(|groups| groups.values());
        for group in motions.chain(std::iter::once(&refs["Expressions"])) {
            for resource in group
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(|item| item["File"].as_str())
            {
                require_resource(&base, resource)?;
            }
        }
    }
    Ok(())
}

pub(super) struct VrmFiles {
    pub(super) sidecar: Option<PathBuf>,
    pub(super) motions: Vec<(PathBuf, PathBuf)>,
}

pub(super) fn vrm_files(path: &Path) -> Result<VrmFiles, ImportError> {
    let base = model_directory(path).canonicalize().map_err(bad_model)?;
    ensure_inside(path, &base)?;
    read_vrm_manifest(path).map_err(bad_model)?;

    let mut motions = Vec::new();
    let Some(sidecar) = vrm_sidecar(path) else {
        return Ok(VrmFiles {
            sidecar: None,
            motions,
        });
    };
    ensure_inside(&sidecar, &base)?;
    let settings = read_vrm_sidecar(&sidecar).map_err(bad_model)?;
    if let Some(files) = settings["motions"].as_object() {
        for resource in files.values().filter_map(Value::as_str) {
            motions.push(require_resource(&base, resource)?);
        }
    }
    Ok(VrmFiles {
        sidecar: Some(sidecar),
        motions,
    })
}

fn unsafe_resource(resource: &str) -> ImportError {
    ImportError::UnsafeResourcePath {
        resource: resource.to_owned(),
    }
}

fn ensure_inside(path: &Path, base: &Path) -> Result<(), ImportError> {
    let target = path.canonicalize().map_err(bad_model)?;
    if !target.starts_with(base) {
        return Err(unsafe_resource(&super::file_name(path)));
    }
    Ok(())
}

fn require_resource(base: &Path, resource: &str) -> Result<(PathBuf, PathBuf), ImportError> {
    let raw = resource.trim();
    let mut relative = PathBuf::new();
    for part in raw.split(['/', '\\']) {
        if matches!(part, "" | "." | "..") || part.contains([':', '\0']) {
            return Err(unsafe_resource(raw));
        }
        relative.push(part);
    }
    let target = base.join(&relative);
    let missing = || ImportError::MissingResource {
        resource: resource.to_owned(),
    };
    let target = target.canonicalize().map_err(|_| missing())?;
    if !target.starts_with(base) {
        return Err(unsafe_resource(raw));
    }
    if !target.is_file() {
        return Err(missing());
    }
    Ok((relative, target))
}
