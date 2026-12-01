//! Lightweight inspection for loose models. Discovery never loads textures,
//! VRM vertex data, motion files, or the rendering backend.

use std::fs::{self, File};
use std::io::Read;
use std::path::{Path, PathBuf};

use serde_json::Value;

use crate::catalog::sorted_children;

pub(super) fn find_manifest(dir: &Path) -> Option<(PathBuf, &'static str)> {
    let legacy = dir.join("model.json");
    if let Some(format) = live2d_format(&legacy, dir) {
        return Some((legacy, format));
    }
    let children = sorted_children(dir);
    for path in &children {
        let name = path.file_name()?.to_string_lossy();
        #[cfg(windows)]
        let name = name.to_ascii_lowercase();
        if name.ends_with(".model3.json") && live2d_format(path, dir).is_some() {
            return Some((path.clone(), "moc3"));
        }
    }
    children
        .into_iter()
        .find(|p| {
            p.extension()
                .is_some_and(|ext| ext.eq_ignore_ascii_case("vrm"))
                && p.is_file()
                && valid_vrm(p)
        })
        .map(|p| (p, "vrm"))
}

fn live2d_format(manifest: &Path, directory: &Path) -> Option<&'static str> {
    if !manifest.is_file() {
        return None;
    }
    let data: Value = serde_json::from_slice(&fs::read(manifest).ok()?).ok()?;
    let (model, textures, format) = match data["FileReferences"].as_object() {
        Some(refs) => (refs.get("Moc")?, refs.get("Textures")?, "moc3"),
        None => {
            let version = &data["Version"];
            let moc3 = version.as_str().is_some_and(|v| v.starts_with('3'))
                || (version.is_number() && version.to_string().starts_with('3'));
            (
                &data["model"],
                &data["textures"],
                if moc3 { "moc3" } else { "moc" },
            )
        }
    };
    let exists = |resource: &Value| {
        let Some(raw) = resource.as_str().map(str::trim) else {
            return false;
        };
        let path = raw.replace('\\', "/");
        let bytes = path.as_bytes();
        if path.is_empty()
            || path.starts_with('/')
            || (bytes.len() >= 3 && bytes[0].is_ascii_alphabetic() && &bytes[1..3] == b":/")
        {
            return false;
        }
        directory.join(path).is_file()
    };
    let textures = textures.as_array()?;
    (exists(model) && !textures.is_empty() && textures.iter().all(exists)).then_some(format)
}

fn valid_vrm(path: &Path) -> bool {
    fn inspect(path: &Path) -> Option<bool> {
        let mut file = File::open(path).ok()?;
        let size = file.metadata().ok()?.len();
        let mut header = [0; 20];
        file.read_exact(&mut header).ok()?;
        let field = |bytes: &[u8]| u32::from_le_bytes(bytes.try_into().unwrap());
        let length = field(&header[12..16]);
        if &header[..4] != b"glTF"
            || field(&header[4..8]) != 2
            || u64::from(field(&header[8..12])) != size
            || &header[16..] != b"JSON"
            || length == 0
            || length > 16 * 1024 * 1024
            || u64::from(length) + 28 > size
        {
            return None;
        }
        let mut chunk = vec![0; length as usize];
        file.read_exact(&mut chunk).ok()?;
        let data: Value = serde_json::from_slice(&chunk).ok()?;
        let mut bin = [0; 8];
        file.read_exact(&mut bin).ok()?;
        let binary = u64::from(field(&bin[..4]));
        if &bin[4..] != b"BIN\0" || size != 28 + u64::from(length) + binary {
            return None;
        }
        let buffers = data["buffers"].as_array()?;
        let [buffer] = buffers.as_slice() else {
            return None;
        };
        let buffer_size = buffer["byteLength"].as_u64()?;
        let vrm = &data["extensions"]["VRM"];
        let has_vrm = vrm.as_object().is_some_and(|v| !v.is_empty())
            || data["extensions"]["VRMC_vrm"].is_object();
        let embedded = match data.get("images") {
            Some(images) => images
                .as_array()?
                .iter()
                .all(|image| image.get("bufferView").is_some()),
            None => true,
        };
        Some(
            has_vrm
                && !data["meshes"].as_array()?.is_empty()
                && !data["nodes"].as_array()?.is_empty()
                && buffer.get("uri").is_none()
                && binary.checked_sub(buffer_size)? <= 3
                && embedded,
        )
    }
    inspect(path).unwrap_or(false)
}
