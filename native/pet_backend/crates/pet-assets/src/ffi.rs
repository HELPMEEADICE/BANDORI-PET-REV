//! Small versioned C ABI, independent of Python's version and allocator.
//! Request: UTF-8 JSON. Response: little-endian u32 JSON length, JSON metadata,
//! then concatenated resource bytes. Buffers are freed by their Rust allocator.

use std::collections::BTreeMap;
use std::io::ErrorKind;
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};

use serde::{Deserialize, Serialize};
use serde_json::json;

use crate::catalog::{CatalogMode, CatalogRoot};
use crate::import::ImportRequest;
use crate::manifest::{read_vrm_manifest, read_vrm_settings, validate_vrm, vrm_capabilities};
use crate::virtual_path::ModelPath;
use crate::{ArchiveCache, ArchiveRevision, CacheError};

static CACHE: OnceLock<Mutex<ArchiveCache>> = OnceLock::new();

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
enum Request {
    ImportModel(ImportRequest),
    Catalog {
        roots: Vec<CatalogRoot>,
        mode: CatalogMode,
    },
    Vrm {
        path: PathBuf,
        metadata: VrmMetadata,
    },
    FindManifest {
        path: PathBuf,
    },
    HasCostumes {
        path: PathBuf,
    },
    ModelMetadata {
        path: String,
    },
    Presets,
    ResolvePreset {
        #[serde(default)]
        name: String,
        character: String,
        motions: Vec<String>,
        expressions: Vec<String>,
        tags: Option<BTreeMap<String, String>>,
    },
    ResolveTag {
        tag: String,
        character: String,
        motions: Vec<String>,
        expressions: Vec<String>,
    },
    List {
        archive: String,
    },
    Scan {
        archive: String,
    },
    Revision {
        path: String,
    },
    Read {
        path: String,
        cache: bool,
    },
    ReadBatch {
        archive: String,
        members: Vec<String>,
        cache: bool,
    },
    PrefetchPaths {
        paths: Vec<String>,
    },
    Clear,
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum VrmMetadata {
    Validate,
    Manifest,
    Settings,
    Capabilities,
}

#[repr(C)]
pub struct AssetBuffer {
    data: *mut u8,
    len: usize,
}

#[derive(Serialize)]
struct Success<T> {
    ok: bool,
    value: T,
}

fn success(value: impl Serialize, body: Vec<u8>) -> Result<(Vec<u8>, Vec<u8>), CacheError> {
    // Catalogues and archive listings can be large. Serialize the typed result
    // directly into its response envelope without building intermediate JSON trees.
    serde_json::to_vec(&Success { ok: true, value })
        .map(|metadata| (metadata, body))
        .map_err(|e| CacheError::Io(e.to_string()))
}

fn dispatch(request: Request) -> Result<(Vec<u8>, Vec<u8>), CacheError> {
    let request = match request {
        Request::FindManifest { path } => {
            let manifest = crate::manifest::find_manifest(&path)
                .map(|(file, _)| crate::resources::public_path(&file));
            return success(manifest, vec![]);
        }
        Request::HasCostumes { path } => {
            let found = crate::catalog::sorted_children(&path)
                .iter()
                .any(|dir| dir.is_dir() && crate::manifest::find_manifest(dir).is_some());
            return success(found, vec![]);
        }
        Request::ImportModel(request) => return success(request.run(), vec![]),
        Request::Vrm { path, metadata } => {
            let value = match metadata {
                VrmMetadata::Validate => validate_vrm(&path).map(|()| serde_json::Value::Null),
                VrmMetadata::Manifest => read_vrm_manifest(&path),
                VrmMetadata::Settings => read_vrm_settings(&path),
                VrmMetadata::Capabilities => vrm_capabilities(&path),
            }
            .map_err(|error| CacheError::VrmMetadata {
                kind: error.kind(),
                detail: error.to_string(),
            })?;
            return success(value, vec![]);
        }
        other => other,
    };
    let path_error =
        |error: crate::virtual_path::VirtualPathError| CacheError::Path(error.to_string());
    match &request {
        Request::Presets => return success(crate::preset_bridge::presets(), vec![]),
        Request::ResolvePreset {
            name,
            character,
            motions,
            expressions,
            tags,
        } => {
            return success(
                crate::preset_bridge::resolve(name, tags.as_ref(), character, motions, expressions),
                vec![],
            );
        }
        Request::ResolveTag {
            tag,
            character,
            motions,
            expressions,
        } => {
            return success(
                crate::preset_bridge::resolve_tag(tag, character, motions, expressions),
                vec![],
            );
        }
        Request::Revision { path } => {
            let path = ModelPath::parse(path).map_err(path_error)?;
            let revision = ArchiveRevision::read(Path::new(&path.archive))?;
            return success(format!("{}:{}", revision.size, revision.mtime_ns), vec![]);
        }
        _ => {}
    }
    let mut cache = CACHE
        .get_or_init(|| Mutex::new(ArchiveCache::default()))
        .lock()
        .map_err(|e| CacheError::Io(e.to_string()))?;
    let batch = match request {
        Request::Catalog { roots, mode } => {
            let catalog = cache.catalog(&roots, mode);
            drop(cache);
            return success(catalog, vec![]);
        }
        Request::List { archive } => {
            return success(cache.list_files(Path::new(&archive))?, vec![]);
        }
        Request::Scan { archive } => {
            return success(cache.scan_model_archive(Path::new(&archive))?, vec![]);
        }
        Request::ModelMetadata { path } => return success(cache.metadata(&path)?, vec![]),
        Request::Clear => {
            cache.clear();
            return success((), vec![]);
        }
        Request::Read {
            path,
            cache: retain,
        } => {
            let path = ModelPath::parse(&path).map_err(path_error)?;
            cache.read_batch(Path::new(&path.archive), &[path.member], retain)?
        }
        Request::ReadBatch {
            archive,
            members,
            cache: retain,
        } => cache.read_batch(Path::new(&archive), &members, retain)?,
        Request::PrefetchPaths { paths } => {
            let mut archives: BTreeMap<String, Vec<String>> = BTreeMap::new();
            for spec in paths {
                let path = ModelPath::parse(&spec).map_err(path_error)?;
                archives.entry(path.archive).or_default().push(path.member);
            }
            for (archive, members) in archives {
                cache.prefetch(Path::new(&archive), &members)?;
            }
            return success((), vec![]);
        }
        Request::Revision { .. }
        | Request::FindManifest { .. }
        | Request::HasCostumes { .. }
        | Request::ImportModel(_)
        | Request::Vrm { .. }
        | Request::Presets
        | Request::ResolvePreset { .. }
        | Request::ResolveTag { .. } => unreachable!(),
    };
    let mut body = Vec::new();
    let mut members = Vec::new();
    for (member, data) in batch {
        members.push(json!({ "member": member, "size": data.len() }));
        body.extend_from_slice(&data);
    }
    success(members, body)
}

#[no_mangle]
pub extern "C" fn pet_assets_abi_version() -> u32 {
    1
}

/// # Safety
/// `data` must point to `len` readable bytes for the duration of this call.
#[no_mangle]
pub unsafe extern "C" fn pet_assets_request(data: *const u8, len: usize) -> AssetBuffer {
    let result = if data.is_null() || len > 8 * 1024 * 1024 {
        Err(CacheError::Path("invalid bridge request".into()))
    } else {
        serde_json::from_slice(std::slice::from_raw_parts(data, len))
            .map_err(|e| CacheError::Path(e.to_string()))
            .and_then(dispatch)
    };
    let (metadata, body) = match result {
        Ok(response) => response,
        Err(error) => {
            let kind = match &error {
                CacheError::Path(_) | CacheError::TooLarge(_) => "value",
                CacheError::MissingMember { .. } => "missing",
                CacheError::Io(_) => "io",
                CacheError::VrmMetadata { kind, .. } => match kind {
                    ErrorKind::InvalidData => "value",
                    ErrorKind::NotFound => "file_not_found",
                    ErrorKind::PermissionDenied => "permission_denied",
                    _ => "io",
                },
                _ => "archive",
            };
            (
                serde_json::to_vec(
                    &json!({ "ok": false, "kind": kind, "error": error.to_string() }),
                )
                .unwrap(),
                vec![],
            )
        }
    };
    let mut output = Vec::with_capacity(4 + metadata.len() + body.len());
    output.extend_from_slice(&(metadata.len() as u32).to_le_bytes());
    output.extend_from_slice(&metadata);
    output.extend_from_slice(&body);
    let mut output = output.into_boxed_slice();
    let buffer = AssetBuffer {
        data: output.as_mut_ptr(),
        len: output.len(),
    };
    std::mem::forget(output);
    buffer
}

/// # Safety
/// `buffer` must be returned by `pet_assets_request` and freed exactly once.
#[no_mangle]
pub unsafe extern "C" fn pet_assets_free(buffer: AssetBuffer) {
    if !buffer.data.is_null() {
        drop(Box::from_raw(std::ptr::slice_from_raw_parts_mut(
            buffer.data,
            buffer.len,
        )));
    }
}
