//! Lightweight inspection for loose models. Discovery never loads textures,
//! VRM vertex data, motion files, or the rendering backend.

use std::fs::{self, File};
use std::io::{self, Read};
use std::path::{Path, PathBuf};

use serde_json::{json, Map, Value};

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
                && validate_vrm(p).is_ok()
        })
        .map(|p| (p, "vrm"))
}

fn live2d_format(manifest: &Path, directory: &Path) -> Option<&'static str> {
    if !manifest.is_file() {
        return None;
    }
    let data = read_json(manifest).ok()?;
    let cubism3 = data["FileReferences"].is_object();
    let (model, textures) = live2d_resources(&data, cubism3);
    let version = &data["Version"];
    let moc3 = cubism3
        || version.as_str().is_some_and(|v| v.starts_with('3'))
        || (version.is_number() && version.to_string().starts_with('3'));
    let format = if moc3 { "moc3" } else { "moc" };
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

pub(super) fn read_json(path: &Path) -> io::Result<Value> {
    parse_json(&fs::read(path)?)
}

fn parse_json(bytes: &[u8]) -> io::Result<Value> {
    serde_json::from_slice(bytes).map_err(|error| io::Error::new(io::ErrorKind::InvalidData, error))
}

pub(super) fn live2d_resources(data: &Value, cubism3: bool) -> (&Value, &Value) {
    if cubism3 {
        let refs = &data["FileReferences"];
        (&refs["Moc"], &refs["Textures"])
    } else {
        (&data["model"], &data["textures"])
    }
}

pub(super) fn read_vrm_manifest(path: &Path) -> io::Result<Value> {
    let invalid = |message| io::Error::new(io::ErrorKind::InvalidData, message);
    let mut file = File::open(path)?;
    let size = file.metadata()?.len();
    let mut header = [0; 20];
    file.read_exact(&mut header)
        .map_err(|_| invalid("Truncated VRM header"))?;
    let field = |bytes: &[u8]| u64::from(u32::from_le_bytes(bytes.try_into().unwrap()));
    let length = field(&header[12..16]);
    if &header[..4] != b"glTF"
        || field(&header[4..8]) != 2
        || field(&header[8..12]) != size
        || &header[16..] != b"JSON"
        || length == 0
        || length > 16 * 1024 * 1024
        || length + 20 > size
    {
        return Err(invalid("Invalid VRM GLB header"));
    }

    let mut chunk = vec![0; length as usize];
    file.read_exact(&mut chunk)?;
    let data = parse_json(&chunk)?;
    let mut bin = [0; 8];
    file.read_exact(&mut bin)
        .map_err(|_| invalid("Missing VRM binary chunk"))?;
    let binary = field(&bin[..4]);
    if &bin[4..] != b"BIN\0" || size != 28 + length + binary {
        return Err(invalid("Invalid VRM binary chunk"));
    }
    if !data.is_object() {
        return Err(invalid("VRM JSON must be an object"));
    }
    let extensions = data["extensions"]
        .as_object()
        .ok_or_else(|| invalid("Invalid VRM extensions"))?;
    let has_vrm = extensions.get("VRM").is_some_and(is_vrm0)
        || extensions.get("VRMC_vrm").is_some_and(Value::is_object);
    if !has_vrm
        || !data["meshes"]
            .as_array()
            .is_some_and(|items| !items.is_empty())
        || !data["nodes"]
            .as_array()
            .is_some_and(|items| !items.is_empty())
    {
        return Err(invalid("Missing VRM humanoid or meshes"));
    }
    let invalid_buffer = || invalid("Invalid embedded VRM buffer");
    let Some([buffer]) = data["buffers"].as_array().map(Vec::as_slice) else {
        return Err(invalid_buffer());
    };
    let buffer_size = buffer["byteLength"].as_u64().ok_or_else(invalid_buffer)?;
    if !binary
        .checked_sub(buffer_size)
        .is_some_and(|delta| delta <= 3)
    {
        return Err(invalid_buffer());
    }
    if buffer.get("uri").is_some() {
        return Err(invalid("VRM buffers must be embedded"));
    }
    if data.get("images").is_some_and(|images| {
        !images
            .as_array()
            .is_some_and(|images| images.iter().all(|image| image.get("bufferView").is_some()))
    }) {
        return Err(invalid("VRM images must be embedded"));
    }
    Ok(data)
}

fn is_vrm0(extension: &Value) -> bool {
    extension.as_object().is_some_and(|vrm| !vrm.is_empty())
}

pub(super) fn vrm_sidecar(path: &Path) -> Option<PathBuf> {
    let sidecar = path.with_extension("pet.json");
    sidecar.is_file().then_some(sidecar)
}

pub(super) fn read_vrm_sidecar(sidecar: &Path) -> io::Result<Value> {
    let settings = read_json(sidecar)?;
    let invalid = |message| io::Error::new(io::ErrorKind::InvalidData, message);
    if !settings.is_object()
        || settings
            .get("motions")
            .is_some_and(|files| !files.is_object())
    {
        return Err(invalid("VRM settings/motions must be objects"));
    }
    if let Some(files) = settings.get("motions").and_then(Value::as_object) {
        if files.values().any(|file| !file.is_string()) {
            return Err(invalid("VRM motion paths must be strings"));
        }
    }
    Ok(settings)
}

pub(super) fn read_vrm_settings(path: &Path) -> io::Result<Value> {
    match vrm_sidecar(path) {
        Some(sidecar) => read_vrm_sidecar(&sidecar),
        None => Ok(Value::Object(Map::new())),
    }
}

pub(super) fn validate_vrm(path: &Path) -> io::Result<()> {
    read_vrm_manifest(path)?;
    read_vrm_settings(path)?;
    Ok(())
}

pub(super) fn vrm_capabilities(path: &Path) -> io::Result<Value> {
    let extensions = read_vrm_manifest(path)?["extensions"].take();
    let settings = read_vrm_settings(path)?;
    let mut motions: Map<String, Value> =
        ["Idle", "Wave", "LookAround", "Thinking", "Relax", "Blush"]
            .into_iter()
            .map(|name| (name.to_owned(), Value::Array(Vec::new())))
            .collect();
    if let Some(files) = settings.get("motions").and_then(Value::as_object) {
        motions.extend(files.clone());
    }

    let expressions: Vec<_> = if let Some(vrm) = extensions.get("VRM").filter(|vrm| is_vrm0(vrm)) {
        vrm["blendShapeMaster"]["blendShapeGroups"]
            .as_array()
            .into_iter()
            .flatten()
            .filter(|group| group.is_object())
            .map(|group| {
                let preset = &group["presetName"];
                let name = if preset.is_null() || preset == "unknown" {
                    &group["name"]
                } else {
                    preset
                };
                json!({ "name": name })
            })
            .collect()
    } else {
        let groups = &extensions["VRMC_vrm"]["expressions"];
        ["preset", "custom"]
            .into_iter()
            .filter_map(|kind| groups[kind].as_object())
            .flat_map(|group| group.keys().map(|name| json!({ "name": name })))
            .collect()
    };

    Ok(json!({ "motions": motions, "expressions": expressions, "extensions": extensions }))
}
